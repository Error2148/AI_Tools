"""Android IP Camera controls. The root query writes preferences; /info.json reads them back."""

import math
import re
from urllib.parse import urlencode

from cam_link import CamError, Camera


ORIENTATION = {"landscape": 0, "portrait": 90, "upsidedown": 180, "upsidedown_portrait": 270}


def _lenses(info: dict) -> dict:
    """Index the reported lenses by native ID and human-friendly name."""
    lenses = {lens["id"]: lens for lens in info["cameras"]}
    rear = []
    for lens in info["cameras"]:
        lenses.setdefault(lens["facing"], lens)
        mm = re.search(r"(\d+(?:[.,]\d+)?)\s*mm", lens["label"])
        if lens["facing"] == "back" and mm:
            rear.append((float(mm[1].replace(",", ".")), lens))
    if "back" in lenses:
        rear.sort(key=lambda pair: pair[0])
        # On a three-lens phone the main camera is between the wide and tele lenses.
        if len(rear) >= 3:
            lenses["back"] = rear[len(rear) // 2][1]
        lenses["main"] = lenses["back"]
        if len(rear) >= 2 and rear[0][0] != rear[-1][0]:
            if rear[0][1] is not lenses["main"]:
                lenses["ultrawide"] = rear[0][1]
            if rear[-1][1] is not lenses["main"]:
                lenses["tele"] = rear[-1][1]
    return lenses


def _selected(info: dict) -> dict:
    camera_id = info["settings"]["cameraId"]
    for lens in info["cameras"]:
        if lens["id"] == camera_id:
            return lens
    # Before a physical lens is chosen the app can store a facing or a bare logical ID.
    for lens in info["cameras"]:
        if camera_id in (lens["facing"], lens["id"].partition(":")[0]):
            return lens
    raise CamError("unsupported", "The app reports no matching active lens; select one with camera")


def stream_orientation(info: dict):
    """Use the sensor's native mounting only for an unrotated stream."""
    lens = _selected(info)
    if int(lens['lensSettings']['rotate']) == 0:
        return {90: 6, 180: 3, 270: 8}.get(lens.get('sensorOrientation'))
    return None


class PreviewProfile:
    """Temporarily improve the app's automatic low preset, not custom settings."""

    def __init__(self):
        self.cam = None
        self.manual = set()
        self.restore = {}

    def keep(self, key):
        field = {'video_size': 'resolution', 'resolution': 'resolution', 'fps': 'fps'}.get(key)
        if field:
            self.manual.add(field)
            self.restore.pop(field, None)

    def start(self, cam):
        if self.cam is not None:
            return False
        self.cam = cam
        info = cam.initial
        s = info['settings']
        if (info.get('viewOnly') or info.get('status', {}).get('record', {}).get('recording')
                or s.get('streamRes') != 'auto' or s.get('resolution') != 'low'):
            return False

        params = {}
        if 'resolution' not in self.manual and any(
                (size['w'], size['h']) == (1600, 1200) for size in _selected(info)['sizes']):
            params['resolution'] = '1600x1200'
            self.restore['resolution'] = s['resolution']
        if ('fps' not in self.manual and int(s['fps']) == 30
                and any(high == 60 for _, high in s.get('fpsRanges', ()))):
            params['fps'] = 60
            self.restore['fps'] = s['fps']
        if not params:
            return False

        cam.get('/?' + urlencode(params))
        cam.initial = cam.info()
        return True

    def close(self):
        if self.restore:
            # Changes made from the phone or another viewer take precedence.
            try:
                s = self.cam.info(connect_timeout=1)['settings']
                if s['streamRes'] != '1600x1200':
                    self.restore.pop('resolution', None)
                if int(s['fps']) != 60 or int(s['fpsMin']) > 30:
                    self.restore.pop('fps', None)
                if self.restore:
                    self.cam.get('/?' + urlencode(self.restore), timeout=2)
            except CamError:
                pass  # The phone may have already left the network.
        self.cam = None
        self.manual.clear()
        self.restore.clear()


def _values(info: dict) -> dict:
    settings = info["settings"]
    lens = _selected(info)["lensSettings"]
    degrees = int(lens["rotate"])
    return {
        "camera": settings["cameraId"],
        "resolution": settings["resolution"],  # preset used when streamRes is auto
        "video_size": settings["streamRes"],
        "fps": int(settings["fps"]),
        "fps_min": int(settings["fpsMin"]),
        "snapshot_res": settings["snapshotRes"],
        "torch": settings["torch"],
        "zoom": float(lens["zoom"]),
        "exposure": int(lens["exposure"]),
        "rotation": degrees,
        "orientation": next((name for name, angle in ORIENTATION.items() if angle == degrees), None),
        "mirror": lens["mirror"],
        "scale": float(lens["scale"]),
        "contrast": int(lens["contrast"]),
        "focus_distance": float(lens["focusDistance"]),
        "focus_lock": "on" if lens["focusLock"] == "true" else "off",
    }


def _allowed(info: dict, lenses: dict) -> dict:
    settings = info["settings"]
    lens = _selected(info)
    allowed = {
        "camera": list(lenses),
        "resolution": ["low", "medium", "high"],
        "video_size": ["auto", *(f"{s['w']}x{s['h']}" for s in lens["sizes"])],
        "fps": {"min": 1, "max": 60},
        "fps_min": {"min": 1, "max": int(settings["fps"])},
        "snapshot_res": ["max", "stream"],
        "torch": ["off", "on"] if settings["deviceHasFlash"] else ["off"],
        "rotation": {"min": 0, "max": 359},
        "orientation": list(ORIENTATION),
        "mirror": ["true", "false"],
        "scale": {"min": 0.5, "max": 2.0},
        "contrast": {"min": -50, "max": 50},
    }
    z = lens["zoom"]
    if z["min"] is not None and z["max"] is not None:
        allowed["zoom"] = {"min": float(z["min"]), "max": float(z["max"]), "step": 0.1}
    ev = settings["exposureCompensation"]
    if ev["supported"]:
        allowed["exposure"] = {"min": ev["min"], "max": ev["max"], "stepEv": ev["stepEv"]}
    cap = lens["focus"]
    if cap["lock"]:
        allowed["focus_lock"] = ["off", "on"]
        allowed["focus_distance"] = {"auto": -1}
        if cap["manual"] and (cap["minDistance"] or 0) > 0 and settings["activeCaptureApi"] != "camera1":
            allowed["focus_distance"].update(min=0, max=1)
    return allowed


def status(cam: Camera, args) -> tuple[str, dict]:
    info = cam.initial
    lenses = _lenses(info)
    allowed = _allowed(info, lenses)
    values = _values(info)
    cameras = []
    for lens in info["cameras"]:
        entry = {k: lens[k] for k in ("id", "label", "facing", "hasFlash", "zoom", "focus")}
        entry["aliases"] = [k for k, v in lenses.items() if v is lens and k != lens["id"]]
        cameras.append(entry)
    details = {
        "url": cam.url,
        "link": cam.link,
        "cameras": cameras,
        "settings": {k: v for k, v in values.items() if k in allowed and v is not None},
        "allowed": allowed,
        "effective_resolution": info["settings"]["effectiveResolution"],
        "fps_ranges": info["settings"]["fpsRanges"],
    }
    return f"Android IP Camera at {cam.url} ({cam.link}): {_selected(info)['label']}", details


def _validate(key, value, choices):
    if isinstance(choices, list):
        if value in choices:
            return value
        if key == "torch" and value == "on":
            raise CamError("unsupported", "The phone reports no flash")
    else:
        try:
            number = float(value) if key in ("zoom", "scale", "focus_distance") else int(value)
        except ValueError:
            raise CamError("invalid_value", f"{key} accepts: {choices}") from None
        if key == "focus_distance":
            if number == choices["auto"]:
                return -1  # clears both a manual distance and an autofocus lock
            if "min" not in choices:
                raise CamError("unsupported", "This camera backend cannot set a manual focus distance")
        low, high = choices["min"], choices["max"]
        if key == "zoom" and 0 < number < math.inf:
            return round(min(high, max(low, number)), 1)
        if low <= number <= high:
            return number
    raise CamError("invalid_value", f"{key} accepts: {choices}")


def apply_setting(cam: Camera, key: str, value, info: dict | None = None):
    """Apply only a listed setting. HTTP 200 alone doesn't mean the app accepted it."""
    if info is None:
        info = cam.info()
    lenses = _lenses(info)
    key = "rotation" if key == "rotate" else key
    if key == "camera":
        choices = list(lenses)
    else:
        allowed = _allowed(info, lenses)
        if key not in allowed:
            if key in _values(info):
                raise CamError("unsupported", f"The active camera does not support {key}")
            raise CamError("unknown_setting", f"No setting '{key}'; known: {', '.join(allowed)}")
        choices = allowed[key]
    value = _validate(key, value, choices)
    if key == "camera":
        value = lenses[value]["id"]
    # Re-sending lock=off clears a live manual focus even though its saved ratio stays put.
    if key == "focus_lock" and _values(info)[key] == value:
        return value
    param = {"orientation": "rotate", "rotation": "rotate", "video_size": "resolution"}.get(key, key)
    cam.get("/?" + urlencode({param: ORIENTATION[value] if key == "orientation" else value}))
    cam.initial = cam.info()
    actual = _values(cam.initial)
    if key != "camera" and actual["camera"] != info["settings"]["cameraId"]:
        raise CamError("rejected", "The active camera changed during the operation; check status")
    observed = actual[key]
    # The app stores manual distance as a single-precision float.
    if observed != value and not (isinstance(value, float) and math.isclose(observed, value, rel_tol=1e-6)):
        raise CamError("rejected", f"Requested {key} = {value}; the phone reports {observed}")
    if key == "focus_distance" and actual["focus_lock"] != "off":
        raise CamError("rejected", "The phone still reports autofocus locked")
    if key == "resolution" and actual["video_size"] != "auto":
        raise CamError("rejected", "The phone still reports an explicit video size")
    return observed


def camera(cam: Camera, args) -> tuple[str, dict]:
    camera_id = apply_setting(cam, "camera", args.facing)
    return f"Selected camera {camera_id}", {"camera": args.facing, "id": camera_id}


def torch(cam: Camera, args) -> tuple[str, dict]:
    state = apply_setting(cam, "torch", args.state)
    return f"Torch {state}", {"torch": state}


def zoom(cam: Camera, args) -> tuple[str, dict]:
    factor = apply_setting(cam, "zoom", args.factor)
    return f"Zoom {factor:g}x", {"zoom": factor}


def focus(cam: Camera, args) -> tuple[str, dict]:
    if args.cm is None or args.cm == "auto":
        apply_setting(cam, "focus_distance", -1)
        return "Continuous autofocus enabled", {"focus": "auto"}
    info = cam.info()
    near = _selected(info)["focus"]["minDistance"]
    if not near:
        raise CamError("unsupported", "This lens reports no adjustable focus distance")
    # Dioptres = 1/metres. The API takes a fraction of the lens's maximum dioptres.
    requested = min(1.0, 100 / float(args.cm) / near)
    ratio = apply_setting(cam, "focus_distance", requested, info)
    cm = round(100 / (ratio * near), 1) if ratio else None
    distance = f"{cm:g} cm" if cm is not None else "infinity"
    return f"Manual focus set to {distance}", {"focus_cm": cm, "focus_distance": ratio}


def set_setting(cam: Camera, args) -> tuple[str, dict]:
    value = apply_setting(cam, args.key, args.value)
    return f"{args.key} = {value}", {args.key: value}
