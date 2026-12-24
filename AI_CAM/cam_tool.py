# /// script
# requires-python = ">=3.10"
# dependencies = ["opencv-python-headless>=4.8", "pillow>=10"]
# ///
"""cam-tool: control Android IP Camera from a desktop or AI agent."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time

import cam_preview
from cam_controls import apply_setting, camera, focus, set_setting, status, torch, zoom
from cam_link import CAPTURES, Camera, CamError, connect


def stamp() -> str:
    now = time.time()
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{int(now * 1000) % 1000:03d}"


def jpeg_size(jpeg: bytes) -> tuple[int, int]:
    """Width and height from the JPEG's frame header."""
    position = 2
    while position + 9 <= len(jpeg):
        marker = jpeg[position + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):  # a start-of-frame segment
            height, width = (int.from_bytes(jpeg[at : at + 2], "big") for at in (position + 5, position + 7))
            return width, height
        position += 2 + int.from_bytes(jpeg[position + 2 : position + 4], "big")
    raise CamError("not_an_image", "The JPEG has no frame header")


def snap(cam: Camera, args, live) -> tuple[str, dict]:
    if args.photo:
        previous = cam.initial["settings"]["snapshotRes"]
        if previous != "max":
            apply_setting(cam, "snapshot_res", "max")
        try:
            jpeg = cam.get("/video/snapshot", timeout=20)
        finally:
            if previous != "max":
                apply_setting(cam, "snapshot_res", previous)
    else:
        with live.frames() as frames:
            _, jpeg = next(frames)
    if not jpeg.startswith(b"\xff\xd8"):
        raise CamError("not_an_image", f"{cam.url} did not return a JPEG")
    if args.crop:
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise CamError("not_an_image", f"{cam.url} returned a JPEG that does not decode")
        height, width = image.shape[:2]
        left, top, right, bottom = args.crop  # percent; rounding outward keeps at least one pixel
        rows = slice(math.floor(top * height / 100), math.ceil(bottom * height / 100))
        columns = slice(math.floor(left * width / 100), math.ceil(right * width / 100))
        jpeg = cv2.imencode(".jpg", image[rows, columns], [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()
    CAPTURES.mkdir(exist_ok=True)
    path = CAPTURES / f"{'photo' if args.photo else 'snap'}-{stamp()}.jpg"
    width, height = jpeg_size(jpeg)
    path.write_bytes(jpeg)
    live.last_photo = time.time()
    return f"Saved {path} ({width}x{height})", {"path": str(path), "width": width, "height": height}


def burst(cam: Camera, args, live) -> tuple[str, dict]:
    import cv2
    import numpy as np

    tile_width = 480  # A four-column contact sheet fits on a 1920px display.
    folder = CAPTURES / f"burst-{stamp()}"
    folder.mkdir(parents=True)
    shots, tiles, seen, start = [], [], 0, None
    with live.frames() as frames:
        for moment, jpeg in frames:
            start = moment if start is None else start
            seen += 1
            if moment - start < len(shots) * args.interval:
                continue
            image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if image is None:  # a frame cut short in transit
                continue
            offset = moment - start
            path = folder / f"{len(shots):03d}_+{offset:.2f}s.jpg"
            path.write_bytes(jpeg)
            height = round(image.shape[0] * tile_width / image.shape[1])
            tile = cv2.resize(image, (tile_width, height), interpolation=cv2.INTER_AREA)
            tile = cv2.copyMakeBorder(tile, 28, 0, 0, 0, cv2.BORDER_CONSTANT)  # label strip above the picture
            label = f"#{len(shots)} +{offset:.2f}s"
            cv2.putText(tile, label, (6, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2, cv2.LINE_AA)
            tiles.append(tile)
            shots.append({"path": str(path), "offset_s": round(offset, 2)})
            if len(shots) == args.count:
                live.last_photo = time.time()
                break

    sheets = []
    for first in range(0, len(tiles), 16):
        group = tiles[first : first + 16]
        columns = min(4, math.ceil(math.sqrt(len(group))))
        group += [np.zeros_like(group[0])] * (-len(group) % columns)
        rows = [np.hstack(group[row : row + columns]) for row in range(0, len(group), columns)]
        path = folder / f"sheet-{len(sheets) + 1}.jpg"
        path.write_bytes(cv2.imencode(".jpg", np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes())
        sheets.append(str(path))

    span = moment - start
    details = {
        "folder": str(folder),
        "sheets": sheets,
        "frames": shots,
        "span_s": round(span, 2),
        "stream_fps": round((seen - 1) / span, 1) if span else None,
    }
    return f"{len(shots)} frames over {span:.1f} s; overview: {sheets[0]}", details


def record(cam: Camera, args, live) -> tuple[str, dict]:
    import cv2
    import numpy as np

    CAPTURES.mkdir(exist_ok=True)
    path = CAPTURES / f"video-{stamp()}.mp4"
    spool_path = path.with_suffix(".part")
    sizes, writer, written = [], None, 0
    # Frames arrive at whatever rate the phone manages, so spool them as sent and
    # encode once the real rate is known; the clip then plays at true speed.
    try:
        with spool_path.open("wb") as spool, live.frames() as frames:
            start, first = next(frames)
            with live.recording_session(start):
                spool.write(first)
                sizes.append(len(first))
                for moment, jpeg in frames:
                    spool.write(jpeg)
                    sizes.append(len(jpeg))
                    if moment - start >= args.seconds:
                        break
        span = moment - start
        fps = (len(sizes) - 1) / span
        with spool_path.open("rb") as spool:
            for size in sizes:
                image = cv2.imdecode(np.frombuffer(spool.read(size), np.uint8), cv2.IMREAD_COLOR)
                if image is None:  # a frame cut short in transit
                    continue
                if writer is None:
                    shape = image.shape
                    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, shape[1::-1])
                    if not writer.isOpened():
                        raise CamError("encoder_unavailable", "OpenCV could not open an MP4 writer")
                if image.shape == shape:
                    writer.write(image)
                    written += 1
    finally:
        spool_path.unlink(missing_ok=True)
        if writer is not None:
            writer.release()
    if not written:
        raise CamError("no_frames", "No frame of the video stream could be decoded")
    details = {
        "path": str(path),
        "seconds": round(span, 2),
        "frames": written,
        "fps": round(fps, 1),
        "width": shape[1],
        "height": shape[0],
    }
    return f"Recorded {span:.1f} s, {written} frames at {fps:.1f} fps: {path}", details


def preview(cam: Camera, args) -> tuple[str, dict]:
    return f"AI Camera: {cam.url} ({cam.link})", {"url": cam.url, "link": cam.link}


CAPTURE = {"snap": snap, "burst": burst, "record": record}
COMMANDS = {
    "status": status,
    "camera": camera,
    "torch": torch,
    "zoom": zoom,
    "focus": focus,
    "set": set_setting,
    "preview": preview,
}


class Parser(argparse.ArgumentParser):
    def error(self, message: str):
        if "--json" not in sys.argv:
            super().error(message)
        error = {"code": "invalid_arguments", "message": message}
        print(json.dumps({"status": "error", "action": "arguments", "summary": message, "error": error}))
        raise SystemExit(2)


def number(kind, low: float, high: float = math.inf):
    def parse(text: str):
        value = kind(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"{text} is outside {low}..{high}")
        return value

    return parse


def region(text: str) -> tuple[float, ...]:
    """LEFT,TOP,RIGHT,BOTTOM in percent of the frame, as --crop takes it."""
    try:
        left, top, right, bottom = edges = tuple(map(float, text.split(",")))
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text} is not LEFT,TOP,RIGHT,BOTTOM") from None
    if not (0 <= left < right <= 100 and 0 <= top < bottom <= 100):
        raise argparse.ArgumentTypeError(f"{text} needs 0 <= LEFT < RIGHT <= 100 and 0 <= TOP < BOTTOM <= 100")
    return edges


def build_parser() -> Parser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print the result as one JSON object"
    )
    shared.add_argument(
        "--host",
        default=argparse.SUPPRESS,
        metavar="IP[:PORT]",
        help="Android IP Camera HTTPS address; select and remember this device",
    )
    parser = Parser(prog="cam-tool", description=__doc__.splitlines()[0], parents=[shared])
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, parents=[shared], help=help, description=help)

    add("status", "connect and show the current settings with their allowed values")
    sub = add("snap", "save the current video frame as a JPEG")
    sub.add_argument(
        "--photo",
        action="store_true",
        help="request a full-resolution still instead of a preview frame",
    )
    sub.add_argument(
        "--crop",
        type=region,
        metavar="LEFT,TOP,RIGHT,BOTTOM",
        help="save only this region; the edges are percentages (0 to 100) of the frame's width and height",
    )
    sub = add("burst", "save frames at a fixed interval, plus labelled contact sheets")
    sub.add_argument("--count", type=number(int, 1), default=8, help="frames to keep (default 8)")
    sub.add_argument(
        "--interval",
        type=number(float, 0),
        default=0.5,
        help="seconds between kept frames; 0 keeps every frame the stream delivers (default 0.5)",
    )
    sub = add("record", "record the video stream to an MP4")
    sub.add_argument("seconds", type=number(float, 0.1), help="clip length")
    add("camera", "select a lens by role or camera ID").add_argument(
        "facing", metavar="front|back|main|tele|ultrawide|ID"
    )
    add("torch", "switch the phone's light").add_argument("state", choices=("on", "off"))
    sub = add("zoom", "set the zoom ratio within the active lens range")
    sub.add_argument("factor", type=number(float, 0.01))
    sub = add("focus", "autofocus on the frame centre, or with CM hold the focus at that distance")
    sub.add_argument("cm", nargs="?", type=number(float, 1), help="manual focus distance in centimetres")
    sub = add("set", "change a setting listed by status")
    sub.add_argument("key")
    sub.add_argument("value")
    add("preview", "open the shared AI Camera preview window")
    return parser


def failure(action, exc):
    return {"status": "error", "action": action, "summary": exc.message,
            "error": {"code": exc.code, "message": exc.message}}


def execute(cam: Camera, args, live) -> dict:
    try:
        if args.command in CAPTURE:
            summary, details = CAPTURE[args.command](cam, args, live)
        else:
            summary, details = COMMANDS[args.command](cam, args)
        return {"status": "ok", "action": args.command, "summary": summary, "details": details}
    except CamError as exc:
        return failure(args.command, exc)
    except OSError as exc:
        return failure(args.command, CamError("file_error", str(exc)))


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["--window"]:
        cam_preview.serve(execute)
        return 0
    args = build_parser().parse_args()
    try:
        cam = connect(getattr(args, "host", None))
        result = cam_preview.submit(cam, args)
    except CamError as exc:
        result = failure(args.command, exc)
    print(json.dumps(result, ensure_ascii=False) if getattr(args, "json", False) else result["summary"])
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
