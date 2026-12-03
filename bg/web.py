"""Web dashboard. Run via run_web.py.

Routes:
  /                 the field-guide gallery (the plate-book)
  /collage          the full-colour cutout collage (generated illustrations)
  /tree             the oak — recent birds perched on a generated tree
  /api/gallery.json plate-book data as JSON (the page polls this to refresh)
  /api/collage.json collage data as JSON, incl. each bird's cutout_url
  /api/tree.json    tree data as JSON, each bird tagged with size + position
  /plate/<name>     serves a cached plate image
  /generated/<name> serves a generated transparent cutout
  /livecam          live webcam page (gated by a styled login when a password is set)
  /livecam/login    styled login form for the live cam
  /livecam/logout   clears the live-cam session
  /stream           MJPEG webcam feed (same gate as /livecam)
  /healthz          liveness check

A background PlateFetcher (see platefetcher.py) is started alongside the app so
that plates for newly-heard birds are downloaded automatically. It runs off the
request path, so requests never block on the network. Disable it with
`plates.auto_fetch: false` in config.yaml, or pass start_fetcher=False.
"""
from __future__ import annotations

import hashlib
import os
import time
from dataclasses import asdict
from datetime import timedelta
from functools import wraps

from flask import (Flask, Response, abort, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)

from . import config as cfgmod
from . import gallery as gallerymod
from . import tree_layout
from .platefetcher import PlateFetcher


def _plate_route(local_path: str) -> str:
    return "/plate/" + os.path.basename(local_path)


def _cutout_key(scientific: str) -> str:
    """Match the on-disk filename: lowercase scientific name, spaces -> '_'."""
    return scientific.strip().lower().replace(" ", "_") + ".png"


def create_app(cfg: cfgmod.Config | None = None, *,
               start_fetcher: bool | None = None) -> Flask:
    cfg = cfg or cfgmod.load()
    app = Flask(__name__)
    # Re-read templates from disk on each request. Without this, running with
    # debug=False (as run_web.py does) caches the compiled template in memory,
    # so edits to tree.html/gallery.html won't show until the process restarts.
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True

    # Live-cam credentials. Password comes from BIRDGALLERY_CAM_PASSWORD if set,
    # else webcam.auth_password in config; when neither is set the cam is open.
    _cam_user = getattr(getattr(cfg, "webcam", None), "auth_user", "bird")
    _cam_pass = os.environ.get("BIRDGALLERY_CAM_PASSWORD") \
        or getattr(getattr(cfg, "webcam", None), "auth_password", None)

    # Signed session cookies (the live-cam login) need a stable secret_key.
    # Deriving it from the cam password keeps sessions valid across restarts
    # with no extra secret to manage; BIRDGALLERY_SECRET_KEY overrides it, and a
    # random key is the last resort (sessions then reset on restart).
    app.secret_key = (
        os.environ.get("BIRDGALLERY_SECRET_KEY")
        or (hashlib.sha256(("birdgallery:" + _cam_pass).encode()).hexdigest()
            if _cam_pass else None)
        or os.urandom(32)
    )
    app.permanent_session_lifetime = timedelta(days=30)  # stay logged in ~1 month

    pdir = cfgmod.plates_dir(cfg)
    # generated cutouts live alongside the plates, in illustrations/generated/
    gdir = getattr(getattr(cfg, "plates", None), "generated_dir", None) \
        or os.path.join(pdir, "generated")
    # songs/ holds the cached xeno-canto recordings + index.json that
    # song_fetcher.py writes. Resolve it to the very folder the fetcher uses so
    # /songs serves exactly what was fetched; fall back to the same default the
    # fetcher uses if it can't be imported. Override the location for both with
    # the BIRDGALLERY_SONGS env var.
    try:
        from .song_fetcher import SONGS_DIR as _songs_dir
        sdir = str(_songs_dir.resolve())
    except Exception:
        sdir = os.path.abspath(os.environ.get("BIRDGALLERY_SONGS", "songs"))

    def collect():
        return gallerymod.build_gallery(cfg, plate_url_for=_plate_route)

    def gallery_dicts():
        """All gallery entries as dicts, each tagged with cutout_url (the
        generated illustration) or None if no cutout exists yet."""
        out = []
        for e in collect():
            d = asdict(e)
            key = _cutout_key(e.scientific_name)
            d["cutout_url"] = ("/generated/" + key
                               if os.path.exists(os.path.join(gdir, key))
                               else None)
            out.append(d)
        return out

    def collage_entries():
        """Only entries that actually have a generated cutout — the collage is
        about the illustrations."""
        return [d for d in gallery_dicts() if d["cutout_url"]]

    _bbox_cache: dict[str, tuple] = {}

    def _cutout_bbox(key: str):
        """Alpha bounding box of a generated cutout as (l, t, r, b) fractions of
        its canvas, plus the visible bird's aspect ratio (width/height in real
        pixels). The fractions let the tree size/anchor the visible bird rather
        than the padded canvas; the aspect lets it trim height for elongated
        birds so visual mass stays consistent. Cached by mtime; returns
        (None, None) if it can't be read."""
        path = os.path.join(gdir, key)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return (None, None)
        hit = _bbox_cache.get(key)
        if hit and hit[0] == mtime:
            return hit[1]
        frac, aspect = None, None
        try:
            from PIL import Image
            with Image.open(path) as im:
                im = im.convert("RGBA")
                W, H = im.size
                bbox = im.getchannel("A").point(lambda a: 255 if a > 10 else 0).getbbox()
            if bbox:
                frac = (bbox[0] / W, bbox[1] / H, bbox[2] / W, bbox[3] / H)
                vw, vh = (bbox[2] - bbox[0]), (bbox[3] - bbox[1])
                aspect = (vw / vh) if vh else None
        except Exception:
            frac, aspect = None, None
        _bbox_cache[key] = (mtime, (frac, aspect))
        return (frac, aspect)

    def tree_entries():
        """The most-recent cutouts, each annotated with its alpha bbox + aspect,
        then sized + positioned on the oak by tree_layout."""
        ents = collage_entries()
        for e in ents:
            url = e.get("cutout_url") or ""
            frac, aspect = _cutout_bbox(os.path.basename(url)) if url else (None, None)
            e["bbox"] = frac
            e["aspect"] = aspect
        return tree_layout.build_layout(ents)

    @app.route("/")
    def index():
        try:
            entries = gallery_dicts()
            error = None
        except Exception as exc:  # surface connection issues in the UI
            entries, error = [], str(exc)
        return render_template("gallery.html", entries=entries,
                               refresh=cfg.web.refresh_seconds, error=error)

    @app.route("/collage")
    def collage_view():
        try:
            entries = collage_entries()
            error = None
        except Exception as exc:
            entries, error = [], str(exc)
        return render_template("collage.html", entries=entries,
                               refresh=cfg.web.refresh_seconds, error=error)

    @app.route("/tree")
    def tree_view():
        try:
            entries = tree_entries()
            error = None
        except Exception as exc:
            entries, error = [], str(exc)
        debug = request.args.get("debug") in ("1", "true", "yes")
        return render_template("tree.html", entries=entries,
                               refresh=cfg.web.refresh_seconds, error=error,
                               tree_url="/generated/tree.png", debug=debug)

    @app.route("/api/gallery.json")
    def gallery_json():
        try:
            return jsonify({"entries": gallery_dicts(), "error": None})
        except Exception as exc:
            return jsonify({"entries": [], "error": str(exc)}), 200

    @app.route("/api/collage.json")
    def collage_json():
        try:
            return jsonify({"entries": collage_entries(), "error": None})
        except Exception as exc:
            return jsonify({"entries": [], "error": str(exc)}), 200

    @app.route("/api/tree.json")
    def tree_json():
        try:
            return jsonify({"entries": tree_entries(), "error": None})
        except Exception as exc:
            return jsonify({"entries": [], "error": str(exc)}), 200

    @app.route("/plate/<path:name>")
    def plate(name):
        # Only serve from the plates directory; basename guards traversal.
        safe = os.path.basename(name)
        if not os.path.exists(os.path.join(pdir, safe)):
            abort(404)
        return send_from_directory(pdir, safe, max_age=3600)

    @app.route("/generated/<path:name>")
    def generated(name):
        # Only serve from the generated directory; basename guards traversal.
        safe = os.path.basename(name)
        if not os.path.exists(os.path.join(gdir, safe)):
            abort(404)
        return send_from_directory(gdir, safe, max_age=3600)

    @app.route("/songs/<path:name>")
    def songs(name):
        # Cached bird songs + index.json. basename guards traversal, so the
        # _raw/ originals underneath songs/ aren't reachable from the web.
        safe = os.path.basename(name)
        if not os.path.exists(os.path.join(sdir, safe)):
            abort(404)
        return send_from_directory(sdir, safe, max_age=3600)

    # Live-cam gate. When a password is set, /livecam and /stream require a
    # session cookie dropped by the styled /livecam/login form; unauthenticated
    # requests redirect there. The cookie covers both routes, so the embedded
    # <img> feed rides along on the same origin with no second prompt. When no
    # password is set the cam is open. (_cam_user/_cam_pass resolved above.)
    def require_cam_auth(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if _cam_pass and not session.get("cam_authed"):
                return redirect(url_for("livecam_login", next=request.path))
            return view(*args, **kwargs)
        return wrapped

    @app.route("/livecam")
    @require_cam_auth
    def livecam():
        cam = app.extensions.get("webcam")
        return render_template("livecam.html", enabled=cam is not None,
                               refresh=cfg.web.refresh_seconds)

    @app.route("/livecam/login", methods=["GET", "POST"])
    def livecam_login():
        if not _cam_pass:                       # cam is open; nothing to log into
            return redirect(url_for("livecam"))
        nxt = request.values.get("next") or url_for("livecam")
        # Only same-site paths: must start with a single "/" (reject "//host"
        # and "/\host" protocol-relative URLs that browsers treat as absolute).
        if not nxt.startswith("/") or nxt.startswith(("//", "/\\")):
            nxt = url_for("livecam")
        error = None
        if request.method == "POST":
            if request.form.get("password") == _cam_pass:
                session.permanent = True
                session["cam_authed"] = True
                return redirect(nxt)
            error = "That password doesn't match. Try again."
        return render_template("login.html", cam_user=_cam_user,
                               error=error, next=nxt)

    @app.route("/livecam/logout")
    def livecam_logout():
        session.pop("cam_authed", None)
        return redirect(url_for("livecam_login"))

    @app.route("/stream")
    @require_cam_auth
    def stream():
        cam = app.extensions.get("webcam")
        if cam is None:
            abort(404)
        fps = getattr(getattr(cfg, "webcam", None), "fps", 10)
        interval = 1.0 / max(1, fps)
        # ?debug=1 streams the full frame with a grid + crop box drawn on it,
        # for dialing in the webcam.crop fractions in config.yaml.
        debug = request.args.get("debug") in ("1", "true", "yes")
        frame_source = cam.debug_jpeg if debug else (lambda: cam.latest_jpeg)

        def generate():
            while True:
                frame = frame_source()
                if frame:
                    yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n'
                           + frame + b'\r\n')
                time.sleep(interval)

        return Response(generate(),
                        mimetype='multipart/x-mixed-replace; boundary=frame')

    @app.route("/healthz")
    def healthz():
        return "ok", 200

    # Auto-fetch plates for newly-heard birds in the background.
    # getattr fallbacks keep this working even with an older config.py.
    enable = (getattr(cfg.plates, "auto_fetch", True)
              if start_fetcher is None else start_fetcher)
    if enable:
        fetcher = PlateFetcher(
            cfg, interval=getattr(cfg.plates, "auto_fetch_interval", 120))
        fetcher.start()
        app.extensions["plate_fetcher"] = fetcher  # so it can be stopped/inspected

    # Auto-fetch songs for heard birds — the audio twin of the plate fetcher,
    # also off the request path. Opt-in (it needs an XENO_CANTO_KEY): set
    # `songs.auto_fetch: true` in config.yaml. It tops up only the unresolved
    # species each pass and self-disables cleanly if the key is missing, so it's
    # safe to leave enabled. Serving /songs above is independent of this — the
    # page works with a hand-run fetch even when this stays off.
    song_enable = False if start_fetcher is False \
        else getattr(getattr(cfg, "songs", None), "auto_fetch", False)
    if song_enable:
        try:
            from .song_fetcher import run_worker
            interval = getattr(getattr(cfg, "songs", None),
                               "auto_fetch_interval", 1800)
            app.extensions["song_fetcher"] = run_worker(
                lambda: [d["scientific_name"] for d in collage_entries()],
                interval_s=interval)
        except Exception as exc:  # never let songs break app startup
            app.logger.warning("song fetcher not started: %s", exc)

    # Start live webcam capture if enabled. Uses a background thread (like
    # the plate fetcher) so only one VideoCapture handle is open, shared
    # across all concurrent /stream clients.
    webcam_enable = getattr(getattr(cfg, "webcam", None), "enabled", False)
    if webcam_enable:
        try:
            from .webcam import WebcamStream
            cam = WebcamStream(
                device=getattr(cfg.webcam, "device", 0),
                fps=getattr(cfg.webcam, "fps", 10),
                width=getattr(cfg.webcam, "width", 1920),
                height=getattr(cfg.webcam, "height", 1080),
                fourcc=getattr(cfg.webcam, "fourcc", "MJPG"),
                crop=getattr(cfg.webcam, "crop", None),
                output_width=getattr(cfg.webcam, "output_width", 1280),
                jpeg_quality=getattr(cfg.webcam, "jpeg_quality", 90),
            )
            cam.start()
            app.extensions["webcam"] = cam
        except Exception as exc:
            app.logger.warning("webcam not started: %s", exc)

    return app
