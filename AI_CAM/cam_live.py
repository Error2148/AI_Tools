"""A preview-owned analysis job. No frame queue or rendered images in the capture path."""
from __future__ import annotations

import io
import threading
import time

from cam_link import CamError


def orientation_header(orientation, jpeg):
    """CameraX can deliver sensor-native MJPEG while its still is EXIF oriented.

    Establish the convention on the first frame after a stream change. Preserve
    explicit phone rotations, portrait encodes and camera-provided metadata.
    """
    from PIL import Image

    if orientation is None:
        return None
    with Image.open(io.BytesIO(jpeg)) as picture:
        if picture.height > picture.width or 'exif' in picture.info:
            return None
    # Add a standard orientation tag without decoding/re-encoding a single
    # pixel. Pillow, OpenCV and the saved burst all see the same coordinates.
    exif = Image.Exif()
    exif[274] = orientation
    tag = exif.tobytes()
    return b'\xff\xd8\xff\xe1' + (len(tag) + 2).to_bytes(2, 'big') + tag


def picture_note(title, image, boxes=()):
    """Make a small, explicitly identified still for the preview's inset."""
    from PIL import Image

    w, h = image.size
    ratio = min(360 / w, 300 / h)
    if ratio < 1:
        image = image.resize((max(1, round(w * ratio)), max(1, round(h * ratio))),
                             Image.Resampling.BILINEAR, reducing_gap=2)
    buf = io.BytesIO()
    if image.mode != 'RGB':
        image = image.convert('RGB')
    image.save(buf, format='JPEG', quality=90)
    return dict(title=title, width=w, height=h, boxes=boxes, jpeg=buf.getvalue())


class Analysis:
    def __init__(self, mode):
        self.mode = mode
        self.ready = threading.Event()
        self.stamp = None
        self.result = None
        self.failure = None

    def display(self, current):
        # The display owns the newest JPEG. Only the marks wait for inference.
        if self.failure:
            return dict(mode=self.mode, error=self.failure.message)
        if current is None or self.stamp is None or time.perf_counter() - self.stamp > 2:
            return dict(mode=self.mode, loading=True)
        return self.result

    def run(self, live, args):
        import cv2
        import numpy as np
        from cam_detect import detector
        from cam_track import live_tracker

        try:
            if self.mode == 'detect':
                process, field = detector(args.confidence), 'detections'
            else:
                process, field = live_tracker(args), 'points'
            previous = None
            while True:
                with live.changed:
                    # A slow detector skips intermediate frames. Recording,
                    # snapshots and the rolling buffer still receive all of them.
                    available = live.changed.wait_for(
                        lambda: live.analysis is not self or (live.buffer and live.buffer[-1] is not previous),
                        timeout=None if self.ready.is_set() else 5)
                    if live.analysis is not self:
                        return
                    if not available:
                        raise CamError('stream_failed', 'No live frame arrived within 5 seconds')
                    previous = live.buffer[-1]
                image = cv2.imdecode(np.frombuffer(previous[1], np.uint8), cv2.IMREAD_COLOR)
                if image is None:
                    raise CamError('invalid_frame', 'Cannot decode the current phone frame')
                h, w = image.shape[:2]
                result = dict(mode=self.mode, width=w, height=h)
                result[field] = process(image)
                if self.mode == 'detect':
                    result['backend'] = process.backend
                del image
                with live.lock:
                    if live.analysis is not self:
                        return
                    if not live.buffer or previous[0] < live.buffer[0][0]:
                        continue  # result from before a disconnect or lens change
                    self.stamp, self.result = previous[0], result
                    self.ready.set()
        except (CamError, OSError, cv2.error) as exc:
            with live.lock:
                self.failure = exc if isinstance(exc, CamError) else CamError('analysis_failed', str(exc))
        finally:
            self.ready.set()


def start(live, args):
    job = Analysis(args.command)
    with live.changed:
        live.cancel_locked()
        if live.closed:
            raise CamError('preview_closed', 'The preview window is closed')
        live.analysis = job
    threading.Thread(target=job.run, args=(live, args), daemon=True, name=f'live-{job.mode}').start()
    job.ready.wait()
    with live.lock:
        if job.failure:
            raise job.failure
        if live.analysis is not job or job.result is None:
            raise CamError('analysis_stopped', 'Live analysis stopped before the first result')
        return f'Live {job.mode} active. Stop with cam-tool stop or Esc.', job.result
