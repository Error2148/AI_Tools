"""Local media I/O. Frame times are relative to the first retained frame."""
from __future__ import annotations

import json
import math
import secrets
import time
from pathlib import Path

from cam_link import CAPTURES, CamError


def stamp() -> str:
    # On Windows several commands can share one 15.625 ms wall-clock tick.
    return time.strftime('%Y%m%d-%H%M%S-') + secrets.token_hex(6)


def make_dir(prefix: str) -> Path:
    path = CAPTURES / f'{prefix}-{stamp()}'
    path.mkdir(parents=True)
    return path


def save_json(path, data):
    with Path(path).open('w', encoding='utf-8') as fp:
        json.dump(data, fp, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def read_image(path):
    import cv2
    import numpy as np

    data = np.fromfile(path, dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    if image is None:
        raise CamError('not_an_image', f'Cannot decode image: {path}')
    return image


def save_image(path, bgr):
    import cv2

    path = Path(path)
    ok, data = cv2.imencode(path.suffix, bgr)
    if not ok:
        raise CamError('encode_failed', f'Cannot encode image: {path}')
    data.tofile(path)


def pixel_rect(box, width, height):
    left, top, right, bottom = box
    return (math.floor(left * width / 100), math.floor(top * height / 100),
            math.ceil(right * width / 100), math.ceil(bottom * height / 100))


def crop(cam, args, live):
    import cv2

    image = read_image(args.source)
    h, w = image.shape[:2]
    boxes = []
    for box in args.box or [(0, 0, w, h)]:
        if not args.box or args.px:
            if not all(float(x).is_integer() for x in box) or box[2] > w or box[3] > h:
                raise CamError('invalid_box', f'Pixel edges must be integers inside {w}x{h}')
            boxes.append(tuple(map(int, box)))
        else:
            if box[2] > 100 or box[3] > 100:
                raise CamError('invalid_box', 'Coordinates are percentages (0..100); use --px for pixel edges')
            boxes.append(pixel_rect(box, w, h))
    folder = make_dir('crop')
    outputs = []
    for i, (x, y, r, b) in enumerate(boxes):
        tile = image[y:b, x:r]
        if args.rotate:
            tile = cv2.rotate(tile, {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180,
                                     270: cv2.ROTATE_90_COUNTERCLOCKWISE}[args.rotate])
        if args.scale != 1:
            th, tw = tile.shape[:2]
            dst = max(1, round(tw * args.scale)), max(1, round(th * args.scale))
            tile = cv2.resize(tile, dst, interpolation=cv2.INTER_CUBIC if args.scale > 1 else cv2.INTER_AREA)
        path = folder / f'{i:02d}.png'
        save_image(path, tile)
        outputs.append(dict(path=str(path), box=[x, y, r, b], width=tile.shape[1], height=tile.shape[0]))
    if args.box:
        from cam_preview import show_saved
        show_saved('图片裁剪', image=image, boxes=boxes)
    return 'Saved ' + ', '.join(o['path'] for o in outputs), dict(source=args.source, images=outputs)


def write_sheet(path, tiles):
    """Fit labelled images into one grid without distorting the original geometry."""
    import cv2
    import numpy as np

    columns = min(4, math.ceil(math.sqrt(len(tiles))))
    width = min(800, 1920 // columns)
    height = max(min(480, round(width * a.shape[0] / a.shape[1])) for _, a in tiles)
    sheet = np.full((math.ceil(len(tiles)/columns) * (height + 28), columns * width, 3), 24, np.uint8)
    for i, (label, a) in enumerate(tiles):
        y, x = (i // columns) * (height + 28), (i % columns) * width
        cv2.putText(sheet, label, (x + 6, y + 21), cv2.FONT_HERSHEY_SIMPLEX, 0.59,
                    (245, 245, 245), 1, cv2.LINE_AA)
        scale = min(width / a.shape[1], height / a.shape[0])
        w = max(1, round(a.shape[1] * scale))
        h = max(1, round(a.shape[0] * scale))
        left, top = x + (width - w) // 2, y + 28 + (height - h) // 2
        cv2.resize(a, (w, h), dst=sheet[top:top+h, left:left+w], interpolation=cv2.INTER_AREA)
    save_image(path, sheet)


def _index(path):
    try:
        data = json.loads(path.read_text('utf-8'))
        rows = data['frames']
        if data['kind'] not in ('burst', 'video') or not isinstance(rows, list) or not rows:
            raise ValueError
        prev = -1
        for row in rows:
            t = row['offset_s']
            if not math.isfinite(t) or t < 0 or t < prev:
                raise ValueError
            prev = t
            name = row['path'] if data['kind'] == 'burst' else data['video']
            if not name or Path(name).name != name:
                raise ValueError
        return data
    except (KeyError, ValueError, TypeError) as exc:
        raise CamError('invalid_index', f'Not an AI_CAM frame index: {path}') from exc


def iter_frames(source):
    """Yield (zero-based index, seconds, BGR) from an image, burst or recording."""
    import cv2

    path = Path(source)
    if path.is_dir():
        path = path / 'index.json'
    if not path.is_file():
        raise CamError('source_missing', f'No local file or burst index at {path}')
    if path.suffix.lower() in {'.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff', '.webp'}:
        yield 0, 0.0, read_image(path)
        return
    index = None
    if path.suffix.lower() == '.json':
        index = _index(path)
        if index['kind'] == 'burst':
            for i, row in enumerate(index['frames']):
                yield i, row['offset_s'], read_image(path.parent / row['path'])
            return
        path = path.parent / index['video']
    elif path.with_suffix('.frames.json').is_file():
        index = _index(path.with_suffix('.frames.json'))
        if index.get('video') != path.name:
            raise CamError('invalid_index', 'Recording and timestamp index names do not agree')

    cap = cv2.VideoCapture(str(path))
    try:
        if not cap.isOpened():
            raise CamError('decode_failed', f'Cannot open video: {path}')
        fps = cap.get(cv2.CAP_PROP_FPS)
        count, origin, previous = 0, None, -1
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if index is not None:
                if count >= len(index['frames']):
                    raise CamError('invalid_index', 'More decoded frames than timestamps')
                t = index['frames'][count]['offset_s']
            else:
                pts = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
                if origin is None:
                    origin = pts
                t = pts - origin
                if not math.isfinite(t) or t <= previous:
                    if not (math.isfinite(fps) and fps > 0):
                        raise CamError('no_timebase', f'No usable timestamps or frame rate: {path}')
                    t = max(count / fps, previous + 1 / fps)
            yield count, t, frame
            count += 1
            previous = t
        if count == 0:
            raise CamError('decode_failed', f'No frames decoded from {path}')
        if index is not None and count != len(index['frames']):
            raise CamError('invalid_index', 'Fewer decoded frames than timestamps')
    finally:
        cap.release()
