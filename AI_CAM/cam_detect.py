"""Local detection with OpenCV Zoo YOLOX-S (Apache-2.0), COCO's 80 everyday classes.

First use fetches only the pinned ONNX weights. Small objects can be missed;
this is not a PCB component classifier or tracker. Counts include repeat sightings.
Source-pixel boxes use [left, top, right, bottom), excluding right and bottom.
"""

import csv
import hashlib
import json
import math
import os
import ssl
import sys
from collections import Counter
from contextlib import closing
from functools import cache
from http.client import HTTPException, HTTPSConnection
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from cam_link import CamError
from cam_media import iter_frames, make_dir, save_image

_NAME = "object_detection_yolox_2022nov.onnx"
_HOST = "media.githubusercontent.com"
_RESOURCE = f"/media/opencv/opencv_zoo/main/models/object_detection_yolox/{_NAME}"
_SIZE = 35_858_002
_SHA256 = "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"
_COCO = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich",
    "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch", "potted plant", "bed",
    "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone", "microwave", "oven",
    "toaster", "sink", "refrigerator", "book", "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush",
)


def register(add, number, region):
    sub = add("detect", "Detect 80 COCO object classes locally with YOLOX-S (first use downloads 36 MB)")
    sub.add_argument("source", nargs="?", metavar="SOURCE",
                     help="Local image, video, burst directory or index JSON; omit for one live frame")
    sub.add_argument("--live", action="store_true",
                     help="Show continuous detections in the camera preview instead of saving results")
    sub.add_argument("--confidence", type=number(float, 0, 1), default=0.5, metavar="NUMBER",
                     help="Keep scores above this threshold (0..1, default 0.5)")
    sub.add_argument("--every", type=number(float, 0, sys.float_info.max), default=0.0, metavar="SECONDS",
                     help="Use the first frame in each time interval (default 0: all frames)")


def _weights() -> bytes:
    root = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".cache")
    path = root / "AI_CAM" / "models" / _NAME
    manual = f"Place https://{_HOST}{_RESOURCE} at {path} (SHA-256 {_SHA256})."
    try:
        with path.open("rb") as stream:
            data = stream.read(_SIZE + 1)
        cached = True
    except FileNotFoundError:
        cached = False
        try:
            with closing(HTTPSConnection(_HOST, timeout=30, context=ssl.create_default_context())) as conn:
                conn.request("GET", _RESOURCE)
                with conn.getresponse() as response:
                    if response.status != 200:
                        raise HTTPException(f"HTTP {response.status}")
                    data = response.read(_SIZE + 1)
        except (OSError, HTTPException) as exc:
            raise CamError("model_unavailable", f"YOLOX download failed: {exc}. {manual}") from exc

    if len(data) != _SIZE or hashlib.sha256(data).hexdigest() != _SHA256:
        raise CamError("model_integrity", f"YOLOX size or SHA-256 mismatch. {manual}")
    if not cached:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = NamedTemporaryFile(dir=path.parent, delete=False)
        try:
            with tmp:
                tmp.write(data)
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return data


# Live and single-shot jobs can overlap. Share the calibrated model and workspace,
# but never interleave OpenCV setInput/forward or run a DirectML session in parallel.
_model_lock = Lock()


@cache
def _model():
    import cv2
    import numpy as np
    from cam_accel import Network

    net = Network(_weights())
    side = 640
    canvas = np.empty((side, side, 3), np.uint8)
    grids = []
    for stride in (8, 16, 32):
        n = side // stride
        y, x = np.indices((n, n), dtype=np.float32)
        grids.append(np.stack((x, y, np.full_like(x, stride)), axis=-1).reshape(-1, 3))
    anchors = np.concatenate(grids)

    def predict(image, threshold):
        h, w = image.shape[:2]
        # Zoo export: top-left letterbox, RGB float32 in 0..255, no normalization.
        longest = max(h, w)
        rw, rh = max(1, w * side // longest), max(1, h * side // longest)
        canvas[rh:].fill(114)
        canvas[:rh, rw:].fill(114)
        cv2.resize(image, (rw, rh), dst=canvas[:rh, :rw], interpolation=cv2.INTER_LINEAR)
        raw = net.forward(cv2.dnn.blobFromImage(canvas, swapRB=True))[0]

        rows = np.flatnonzero(raw[:, 4] > threshold)
        labels = raw[rows, 5:].argmax(axis=1)
        scores = raw[rows, 4] * raw[rows, 5 + labels]
        above = scores > threshold
        if not above.any():
            return []
        rows, labels, scores = rows[above], labels[above], scores[above]

        # Decode grid offsets and log sizes directly into source pixels. Discard pure padding.
        grid = anchors[rows]
        cell = grid[:, 2:] * (w / rw, h / rh)
        center = (raw[rows, :2] + grid[:, :2]) * cell
        half = np.exp(raw[rows, 2:4]) * cell * 0.5
        corners = np.maximum(center - half, 0)
        ends = np.minimum(center + half, (w, h))
        sizes = ends - corners
        valid = np.flatnonzero((sizes > 0).all(axis=1))
        if not valid.size:
            return []
        xywh = np.hstack((corners[valid], sizes[valid]))
        # Nearby anchors can disagree about the label of the very same box.
        # Suppress competing detections across classes as in YOLOX's demo.
        keep = cv2.dnn.NMSBoxes(xywh.tolist(), scores[valid].tolist(), threshold, 0.5)
        hits = []
        for k in keep:
            i = valid[k]
            xyxy = [int(corners[i, 0]), int(corners[i, 1]), math.ceil(ends[i, 0]), math.ceil(ends[i, 1])]
            hits.append({"label": _COCO[labels[i]], "confidence": round(float(scores[i]), 6), "xyxy": xyxy})
        return hits

    return net, predict


def detector(threshold):
    """Return an upright BGR detector. infer.backend reports its last completed inference."""
    with _model_lock:
        net, predict = _model()

    def infer(image):
        with _model_lock:
            hits = predict(image, threshold)
            infer.backend = net.backend
            return hits

    infer.backend = None
    return infer


def _annotate(image, hits):
    import cv2

    h, w = image.shape[:2]
    font, color = cv2.FONT_HERSHEY_SIMPLEX, (0, 220, 255)
    scale = max(0.45, min(h, w) / 1200)
    stroke = max(1, round(scale * 2))
    for hit in reversed(hits):
        x, y, right, bottom = hit["xyxy"]
        cv2.rectangle(image, (x, y), (right - 1, bottom - 1), color, stroke + 1)
        text = f"{hit['label']} {hit['confidence']:.1%}"
        (tw, th), baseline = cv2.getTextSize(text, font, scale, stroke)
        x, y = min(x, max(0, w - tw - 4)), max(th + 2, y - baseline - 2)
        cv2.rectangle(image, (x, y - th - 2), (x + tw + 4, y + baseline), color, -1)
        cv2.putText(image, text, (x + 2, y), font, scale, (0, 0, 0), stroke, cv2.LINE_AA)


def _live_frame(live):
    import cv2
    import numpy as np

    with live.frames() as frames:
        frame = next(frames, None)
    if frame is None:
        raise CamError("no_frames", "No live frame received")
    image = cv2.imdecode(np.frombuffer(frame[1], np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise CamError("not_an_image", "Cannot decode the live JPEG")
    return 0, 0.0, image


def detect(cam, args, live) -> tuple[str, dict]:
    source = iter_frames(args.source) if args.source is not None else iter((_live_frame(live),))
    first = next(source, None)
    if first is None:
        raise CamError("no_frames", "No frames available for detection")
    frames = chain((first,), source)
    del first
    infer = detector(args.confidence)
    folder = make_dir("detect")
    table, report = folder / "detections.csv", folder / "detections.json"
    counts = Counter()
    processed, best, last_slot = 0, -1, None
    with table.open("w", newline="", encoding="utf-8") as stream, report.open("w", encoding="utf-8") as out:
        writer = csv.writer(stream)
        writer.writerow(("index", "offset_s", "label", "confidence", "x0", "y0", "x1", "y1", "annotated"))
        out.write("[")
        for index, offset, image in frames:
            if args.every:
                slot = (offset + 1e-9) // args.every  # fixed timeline, not time since the last sampled frame
                if slot == last_slot:
                    continue
                last_slot = slot
            hits = infer(image)
            _annotate(image, hits)
            path = folder / f"frame-{index:06d}.jpg"
            save_image(path, image)
            for hit in hits:
                counts[hit["label"]] += 1
                writer.writerow((index, offset, hit["label"], hit["confidence"], *hit["xyxy"], path))
            record = {"index": index, "offset_s": offset, "width": image.shape[1], "height": image.shape[0],
                      "annotated": str(path), "detections": hits}
            out.write(",\n" if processed else "\n")
            json.dump(record, out, ensure_ascii=False, allow_nan=False)
            processed += 1
            score = hits[0]["confidence"] if hits else 0
            if score > best:
                best = score
                preview = {**record, "detections": hits[:16]}
        out.write("\n]\n")

    total = sum(counts.values())
    details = {"model": _NAME, "backend": infer.backend, "confidence": args.confidence,
               "every_s": args.every, "frames": processed,
               "detection_count": total, "counts": dict(counts), "preview": preview, "folder": str(folder),
               "csv": str(table), "json": str(report)}
    return f"{total} detections in {processed} frame(s); preview: {preview['annotated']}; all: {report}", details
