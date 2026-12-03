"""Background webcam capture thread.

Captures frames from a USB camera in a daemon thread and exposes the latest
JPEG in memory. Multiple HTTP stream clients read from the same shared frame,
so only one cv2.VideoCapture handle is ever open regardless of viewer count.

The camera captures at full resolution (MJPG, so 1080p fits USB 2.0 bandwidth
at our frame rate); the served frame is cropped to a region of interest (the
feeder) and upscaled, so distant subjects fill the view with more real pixels
than a wide shot would give. A debug frame (grid + crop box over the full
frame) is rendered on demand to help dial in the crop.
"""
from __future__ import annotations

import threading
from typing import Optional

try:
    import cv2
    _CV2_AVAILABLE = True
except ImportError:
    _CV2_AVAILABLE = False


class WebcamStream:
    def __init__(self, device: int = 0, fps: int = 10,
                 width: int = 1920, height: int = 1080,
                 fourcc: str = "MJPG", crop: Optional[list] = None,
                 output_width: int = 1280, jpeg_quality: int = 90):
        self._device = device
        self._fps = fps
        self._width = width
        self._height = height
        self._fourcc = fourcc
        self._crop = crop            # [left, top, w, h] fractions, or None
        self._output_width = output_width
        self._jpeg_quality = jpeg_quality
        self._frame: bytes | None = None       # cropped, encoded (shared stream)
        self._full: "any" = None               # latest raw full frame (for debug)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def latest_jpeg(self) -> bytes | None:
        with self._lock:
            return self._frame

    def start(self) -> None:
        if not _CV2_AVAILABLE:
            raise RuntimeError(
                "opencv-python-headless is required for webcam support: "
                "pip install opencv-python-headless"
            )
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="webcam-capture", daemon=True)
        self._thread.start()

    def stop(self, timeout: Optional[float] = None) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _open_cap(self) -> "cv2.VideoCapture":
        cap = cv2.VideoCapture(self._device)
        # FOURCC must be set before the frame size: MJPG lets the camera deliver
        # 1080p over USB 2.0 at our fps (uncompressed YUYV would cap at 5fps).
        if self._fourcc:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self._fourcc))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._height)
        cap.set(cv2.CAP_PROP_FPS, self._fps)
        return cap

    @staticmethod
    def _pixel_box(crop, w: int, h: int):
        """Fraction crop [l, t, cw, ch] -> integer (x0, y0, x1, y1), clamped."""
        l, t, cw, ch = crop
        x0 = max(0, min(w - 1, int(l * w)))
        y0 = max(0, min(h - 1, int(t * h)))
        x1 = max(x0 + 1, min(w, int((l + cw) * w)))
        y1 = max(y0 + 1, min(h, int((t + ch) * h)))
        return x0, y0, x1, y1

    def _process(self, frame):
        """Crop to the ROI and upscale to output_width; return encoded JPEG."""
        if self._crop:
            h, w = frame.shape[:2]
            x0, y0, x1, y1 = self._pixel_box(self._crop, w, h)
            frame = frame[y0:y1, x0:x1]
        if self._output_width and frame.shape[1] != self._output_width:
            scale = self._output_width / frame.shape[1]
            out_h = max(1, int(frame.shape[0] * scale))
            interp = cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA
            frame = cv2.resize(frame, (self._output_width, out_h),
                               interpolation=interp)
        ok, buf = cv2.imencode(
            '.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, self._jpeg_quality])
        return buf.tobytes() if ok else None

    def _run(self) -> None:
        interval = 1.0 / max(1, self._fps)
        cap = self._open_cap()
        failures = 0
        try:
            while not self._stop.is_set():
                ret, frame = cap.read()
                if ret:
                    failures = 0
                    jpeg = self._process(frame)
                    with self._lock:
                        self._full = frame
                        if jpeg is not None:
                            self._frame = jpeg
                else:
                    failures += 1
                    if failures >= 5:
                        # USB hiccup or camera unplugged — reopen and retry
                        cap.release()
                        self._stop.wait(2.0)
                        cap = self._open_cap()
                        failures = 0
                        continue
                self._stop.wait(interval)
        finally:
            cap.release()

    def debug_jpeg(self) -> bytes | None:
        """The full frame with a 10% grid and the current crop box drawn on it,
        so the crop fractions can be tuned by eye. Rendered on demand."""
        with self._lock:
            frame = None if self._full is None else self._full.copy()
        if frame is None:
            return None
        h, w = frame.shape[:2]
        grid = (140, 140, 140)
        # 10% grid lines with axis labels (fractions).
        for i in range(1, 10):
            x = int(w * i / 10)
            y = int(h * i / 10)
            cv2.line(frame, (x, 0), (x, h), grid, 1)
            cv2.line(frame, (0, y), (w, y), grid, 1)
            cv2.putText(frame, f".{i}", (x + 2, 18),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, grid, 1, cv2.LINE_AA)
            cv2.putText(frame, f".{i}", (2, y - 4),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, grid, 1, cv2.LINE_AA)
        # Current crop box in red, labelled with its fractions.
        if self._crop:
            x0, y0, x1, y1 = self._pixel_box(self._crop, w, h)
            cv2.rectangle(frame, (x0, y0), (x1, y1), (0, 0, 255), 3)
            label = "crop " + ",".join(f"{c:g}" for c in self._crop)
            cv2.putText(frame, label, (x0 + 4, max(20, y0 - 8)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2,
                        cv2.LINE_AA)
        ok, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return buf.tobytes() if ok else None
