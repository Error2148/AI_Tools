# /// script
# requires-python = ">=3.10"
# dependencies = ["opencv-python-headless>=4.8"]
# ///
"""cam-tool: an Android phone running the IP Webcam app, used as a camera by AI agents.

Each command finds the phone (saved address, else a scan of this machine's /24 networks),
drives IP Webcam's HTTP API, and prints one result: JSON with --json, otherwise its summary.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import ipaddress
import json
import math
import socket
import sys
import time
import urllib.parse
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config" / "cam.json"
CAPTURES = ROOT / "captures"
PORT = 8080  # IP Webcam's default
LAN = [ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
TILE = 480  # contact-sheet tile width: four across is 1920 px
# A still comes straight off the sensor; this turns it the way `orientation` turns the stream.
PHOTO_ROTATION = {"landscape": "0", "portrait": "90", "upsidedown": "180", "upsidedown_portrait": "270"}


class CamError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class Camera:
    """An IP Webcam server, reached from one of this machine's addresses.

    Binding the socket to a LAN address keeps the connection on that interface. Left to
    the default route, a system-wide VPN or TUN proxy captures it and the phone never answers.
    """

    def __init__(self, host: str, source: str | None):
        self.host, self.source, self.url = host, source, f"http://{host}"

    @contextlib.contextmanager
    def open(self, path: str, timeout: float):
        address, _, port = self.host.partition(":")
        source = (self.source, 0) if self.source else None
        connection = http.client.HTTPConnection(address, int(port), timeout=timeout, source_address=source)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            if response.status != 200:  # the phone answered: retrying cannot help
                raise CamError("http_error", f"{self.url}{path} answered HTTP {response.status}")
            yield response
        finally:
            connection.close()

    def get(self, path: str, timeout: float = 10, tries: int = 3) -> bytes:
        """GET from the phone. Android dozes Wi-Fi, so a failed connection is retried."""
        for attempt in range(tries):
            try:
                with self.open(path, timeout) as response:
                    return response.read()
            except (OSError, http.client.HTTPException) as exc:
                error = exc
                if attempt + 1 < tries:
                    time.sleep(1)
        raise CamError("camera_unreachable", f"No answer from {self.url}{path}: {error}")

    def status(self, **options) -> dict:
        """Current settings (`curvals`) and their allowed values (`avail`)."""
        try:
            status = json.loads(self.get("/status.json?show_avail=1", **options))
        except ValueError:
            status = None
        if not isinstance(status, dict) or "curvals" not in status:
            raise CamError("not_ip_webcam", f"{self.url} is not an IP Webcam server")
        return status

    def command(self, path: str) -> None:
        """Send a control request. IP Webcam answers 200 either way; success is "Ok" in the body."""
        if b"Ok" not in self.get(path):
            raise CamError("rejected", f"The phone rejected {self.url}{path}")

    def apply(self, key: str, value: str) -> None:
        """Change a setting and return once status.json reports it.

        The phone answers Ok even to a change it drops (an unlisted zoom step, a second
        video_size while the camera restarts), so only the reported value proves it took.
        """
        self.command(f"/settings/{key}?set={urllib.parse.quote(value)}")
        for _ in range(40):
            current = str(self.status()["curvals"].get(key))
            with contextlib.suppress(ValueError):
                if float(current) == float(value):
                    return
            if current == value:
                return
            time.sleep(0.25)
        raise CamError("rejected", f"The phone answered Ok but still reports {key} = {current}")

    def stream(self):
        """Yield (arrival time, JPEG bytes) for each frame of the phone's MJPEG stream."""
        try:
            with self.open("/video", 10) as response:
                buffer = bytearray()
                while chunk := response.read1(65536):
                    buffer += chunk
                    while (start := buffer.find(b"\xff\xd8")) >= 0 and (
                        end := buffer.find(b"\xff\xd9", start + 2)
                    ) >= 0:
                        yield time.monotonic(), bytes(buffer[start : end + 2])
                        del buffer[: end + 2]
        except (OSError, http.client.HTTPException) as exc:
            raise CamError(
                "stream_failed",
                f"The video stream {self.url}/video broke: {exc}. Wi-Fi dropouts and camera "
                "freezes pass within about 20 s; run the command again",
            ) from exc
        raise CamError("stream_failed", f"{self.url}/video ended the stream")


def local_addresses() -> list[str]:
    """This machine's private IPv4 addresses."""
    addresses = set()
    with contextlib.suppress(OSError):
        addresses.update(socket.gethostbyname_ex(socket.gethostname())[2])
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("10.255.255.255", 1))  # sends nothing; selects the default-route address
        addresses.add(probe.getsockname()[0])
    return sorted(a for a in addresses if any(ipaddress.ip_address(a) in net for net in LAN))


def reach(host: str) -> Camera:
    """The camera at host, via the local address that gets an answer; the nearest is tried first.

    Keeps trying for 20 s: a dozing phone or a Wi-Fi dropout answers again within that.
    """
    try:
        target = int(ipaddress.ip_address(socket.gethostbyname(host.partition(":")[0])))
    except OSError as exc:
        raise CamError("camera_unreachable", f"Cannot resolve {host}: {exc}") from exc
    nearest_first = sorted(local_addresses(), key=lambda a: (int(ipaddress.ip_address(a)) ^ target).bit_length())
    deadline = time.monotonic() + 20
    while True:
        for source in [*nearest_first, None]:  # None: the default route, for setups the list misses
            camera = Camera(host, source)
            try:
                camera.status(timeout=3, tries=1)
                return camera
            except CamError as exc:
                if exc.code != "camera_unreachable":  # something answered there: waiting cannot help
                    raise
                error = exc
        if time.monotonic() > deadline:
            raise error
        time.sleep(1)


def scan() -> tuple[list[Camera], list[str]]:
    """Look for IP Webcam servers on the /24 of each of this machine's private addresses."""
    sources = local_addresses()

    def check(candidate: tuple[str, str]) -> Camera | None:
        source, ip = candidate
        camera = Camera(f"{ip}:{PORT}", source)
        try:
            socket.create_connection((ip, PORT), timeout=0.5, source_address=(source, 0)).close()
            camera.status(timeout=3, tries=1)
        except (OSError, CamError):
            return None
        return camera

    candidates = [(source, f"{source.rsplit('.', 1)[0]}.{last}") for source in sources for last in range(1, 255)]
    with ThreadPoolExecutor(256) as pool:
        return [camera for camera in pool.map(check, candidates) if camera], sources


def connect(explicit: str | None) -> Camera:
    """Return the phone: at the given address, else the saved one, else found by a scan."""
    saved = json.loads(CONFIG.read_text("utf-8")).get("host") if CONFIG.exists() else None
    if explicit:
        host = explicit.split("://")[-1].strip("/")
        camera = reach(host if ":" in host else f"{host}:{PORT}")
    else:
        camera = None
        if saved:
            with contextlib.suppress(CamError):
                camera = reach(saved)
        if camera is None:
            found, sources = scan()
            if len(found) > 1:
                hosts = ", ".join(camera.host for camera in found)
                raise CamError("multiple_cameras", f"Found {hosts}; choose one with --host")
            if not found:
                where = ", ".join(f"{source.rsplit('.', 1)[0]}.0/24" for source in sources) or "no private network"
                if saved:
                    raise CamError(
                        "camera_unreachable",
                        f"The saved phone http://{saved} did not answer for 20 s and no other IP Webcam "
                        f"is on {where}. Run the command again; if the phone's address changed, pass --host IP:PORT",
                    )
                raise CamError(
                    "camera_not_found",
                    f"No IP Webcam server on port {PORT} of {where}. With the app open and its server "
                    "started, pass the address shown on the phone: --host IP:PORT",
                )
            camera = found[0]
    if camera.host != saved:
        CONFIG.parent.mkdir(exist_ok=True)
        CONFIG.write_text(json.dumps({"host": camera.host}), "utf-8")
    return camera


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


def allowed_value(state: dict, key: str, value: str) -> str:
    """value if the phone lists it for key, else the nearest listed number; unlisted keys take anything."""
    allowed = [str(option) for option in state.get("avail", {}).get(key, [])]
    if not allowed or value in allowed:
        return value
    try:
        return min(allowed, key=lambda option: abs(float(option) - float(value)))
    except ValueError:
        raise CamError("invalid_value", f"{key} accepts: {', '.join(allowed)}") from None


def status(cam: Camera, args) -> tuple[str, dict]:
    state = cam.status()
    details = {"url": cam.url, "settings": state["curvals"], "allowed": state.get("avail", {})}
    return f"IP Webcam at {cam.url}", details


def snap(cam: Camera, args) -> tuple[str, dict]:
    if args.photo:
        state = cam.status()
        sizes = state.get("avail", {}).get("photo_size")
        if not sizes:
            raise CamError("unsupported", "This camera reports no photo sizes")
        largest = max(sizes, key=lambda size: math.prod(map(int, size.split("x"))))
        wanted = {"photo_size": largest, "photo_rotation": PHOTO_ROTATION[state["curvals"]["orientation"]]}
        for key, value in wanted.items():
            if str(state["curvals"].get(key)) != value:
                cam.apply(key, value)
    source = "/photoaf.jpg" if args.photo else "/shot.jpg"
    jpeg = cam.get(source, timeout=30)
    if not jpeg.startswith(b"\xff\xd8"):
        raise CamError("not_an_image", f"{cam.url}{source} did not return a JPEG")
    if args.crop:
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise CamError("not_an_image", f"{cam.url}{source} returned a JPEG that does not decode")
        height, width = image.shape[:2]
        left, top, right, bottom = args.crop  # percent; rounding outward keeps at least one pixel
        rows = slice(math.floor(top * height / 100), math.ceil(bottom * height / 100))
        columns = slice(math.floor(left * width / 100), math.ceil(right * width / 100))
        jpeg = cv2.imencode(".jpg", image[rows, columns], [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()
    CAPTURES.mkdir(exist_ok=True)
    path = CAPTURES / f"{'photo' if args.photo else 'snap'}-{stamp()}.jpg"
    path.write_bytes(jpeg)
    width, height = jpeg_size(jpeg)
    return f"Saved {path} ({width}x{height})", {"path": str(path), "width": width, "height": height}


def burst(cam: Camera, args) -> tuple[str, dict]:
    import cv2
    import numpy as np

    folder = CAPTURES / f"burst-{stamp()}"
    folder.mkdir(parents=True)
    shots, tiles, seen, start = [], [], 0, None
    with contextlib.closing(cam.stream()) as frames:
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
            height = round(image.shape[0] * TILE / image.shape[1])
            tile = cv2.resize(image, (TILE, height), interpolation=cv2.INTER_AREA)
            tile = cv2.copyMakeBorder(tile, 28, 0, 0, 0, cv2.BORDER_CONSTANT)  # label strip above the picture
            label = f"#{len(shots)} +{offset:.2f}s"
            cv2.putText(tile, label, (6, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2, cv2.LINE_AA)
            tiles.append(tile)
            shots.append({"path": str(path), "offset_s": round(offset, 2)})
            if len(shots) == args.count:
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


def record(cam: Camera, args) -> tuple[str, dict]:
    import cv2
    import numpy as np

    CAPTURES.mkdir(exist_ok=True)
    path = CAPTURES / f"video-{stamp()}.mp4"
    spool_path = path.with_suffix(".part")
    sizes, start, writer, written = [], None, None, 0
    # Frames arrive at whatever rate the phone manages, so spool them as sent and
    # encode once the real rate is known; the clip then plays at true speed.
    try:
        with spool_path.open("wb") as spool, contextlib.closing(cam.stream()) as frames:
            for moment, jpeg in frames:
                start = moment if start is None else start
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


def camera(cam: Camera, args) -> tuple[str, dict]:
    cam.apply("ffc", "on" if args.facing == "front" else "off")
    cam.get("/shot.jpg")  # the camera restarts on a switch: return once it delivers frames again
    return f"Using the {args.facing} camera", {"camera": args.facing}


def torch(cam: Camera, args) -> tuple[str, dict]:
    if args.state == "on" and "on" not in cam.status().get("avail", {}).get("torch", ["on"]):
        raise CamError("unsupported", "The active camera has no torch")
    cam.command("/enabletorch" if args.state == "on" else "/disabletorch")
    return f"Torch {args.state}", {"torch": args.state}


def zoom(cam: Camera, args) -> tuple[str, dict]:
    state = cam.status()
    if not state.get("avail", {}).get("zoom"):
        raise CamError("unsupported", "This camera reports no zoom control")
    step = allowed_value(state, "zoom", str(args.factor * 100))  # device units: 100 is 1x
    cam.apply("zoom", step)
    return f"Zoom {float(step) / 100:g}x", {"zoom": float(step) / 100}


def focus(cam: Camera, args) -> tuple[str, dict]:
    state = cam.status()
    allowed, mode = state.get("avail", {}), state["curvals"].get("focusmode")
    if args.cm is None:
        if mode == "off":  # manual focus is on: hand the lens back to autofocus
            if "continuous-video" not in allowed.get("focusmode", []):
                raise CamError("unsupported", "The active camera has fixed focus")
            cam.apply("focusmode", "continuous-video")
        cam.command("/focus")
        result = "Autofocus triggered", {}
    else:
        if "off" not in allowed.get("focusmode", []) or len(allowed.get("focus_distance", [])) < 2:
            raise CamError("unsupported", "The active camera has no manual focus")
        dioptres = allowed_value(state, "focus_distance", str(100 / args.cm))  # the phone counts in 1/metres
        if mode != "off":
            cam.apply("focusmode", "off")
        cam.apply("focus_distance", dioptres)
        cm = round(100 / float(dioptres), 1) if float(dioptres) else None
        result = f"Focus fixed at {f'{cm} cm' if cm else 'infinity'}", {"focus_cm": cm}
    time.sleep(1)  # let the lens settle before the next capture
    return result


def set_setting(cam: Camera, args) -> tuple[str, dict]:
    state = cam.status()
    if args.key not in state["curvals"]:
        raise CamError("unknown_setting", f"No setting '{args.key}'; known: {', '.join(sorted(state['curvals']))}")
    value = allowed_value(state, args.key, args.value)
    cam.apply(args.key, value)
    return f"{args.key} = {value}", {args.key: value}


def preview(cam: Camera, args) -> tuple[str, dict]:
    webbrowser.open(f"{cam.url}/")
    return f"Opened {cam.url}/ in the browser", {"url": f"{cam.url}/"}


COMMANDS = {
    "status": status,
    "snap": snap,
    "burst": burst,
    "record": record,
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
        help="phone address shown in the IP Webcam app; saved for later runs",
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
        help="take a still instead: the largest photo size, autofocused, turned to match the stream",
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
    add("camera", "switch between the front and back camera").add_argument("facing", choices=("front", "back"))
    add("torch", "switch the phone's light").add_argument("state", choices=("on", "off"))
    sub = add("zoom", "zoom to a magnification, snapped to the nearest step the phone supports")
    sub.add_argument("factor", type=number(float, 1, 10), help="1 to 10")
    sub = add("focus", "autofocus on the frame centre, or with CM hold the focus at that distance")
    sub.add_argument("cm", nargs="?", type=number(float, 1), help="manual focus distance in centimetres")
    sub = add("set", "change any setting that status lists; a number snaps to the nearest value the phone lists")
    sub.add_argument("key")
    sub.add_argument("value")
    add("preview", "open the phone's live view in the browser, for aiming")
    return parser


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args()
    try:
        summary, details = COMMANDS[args.command](connect(getattr(args, "host", None)), args)
        result = {"status": "ok", "action": args.command, "summary": summary, "details": details}
    except CamError as exc:
        error = {"code": exc.code, "message": exc.message}
        result = {"status": "error", "action": args.command, "summary": exc.message, "error": error}
    print(json.dumps(result, ensure_ascii=False) if getattr(args, "json", False) else result["summary"])
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
