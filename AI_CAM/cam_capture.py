"""Capture from the shared preview; disk spooling keeps long recordings off the heap."""
from __future__ import annotations

import io
import tempfile
import time
from contextlib import suppress

from cam_controls import apply_setting
from cam_link import CAPTURES, CamError
from cam_live import picture_note
from cam_media import make_dir, pixel_rect, read_image, save_json, stamp, write_sheet


def snap(cam, args, live):
    from PIL import Image, ImageOps, UnidentifiedImageError

    if args.photo:
        previous = cam.initial['settings']['snapshotRes']
        if previous != 'max':
            apply_setting(cam, 'snapshot_res', 'max', cam.initial)
        try:
            jpeg = cam.get('/video/snapshot', timeout=20)
        finally:
            if previous != 'max':
                apply_setting(cam, 'snapshot_res', previous)
    else:
        with live.frames() as frames:
            _, jpeg = next(frames)
    note = None
    try:
        with Image.open(io.BytesIO(jpeg), formats=('JPEG',)) as image:
            w, h = image.size
            if args.crop or image.getexif().get(274, 1) != 1:
                ImageOps.exif_transpose(image, in_place=True)
                if args.crop:
                    box = pixel_rect(args.crop, *image.size)
                    note = picture_note('拍照裁剪', image, [box])
                    image = image.crop(box)
                w, h = image.size
                buf = io.BytesIO()
                image.save(buf, format='JPEG', quality=95)
                jpeg = buf.getbuffer()
    except UnidentifiedImageError as exc:
        raise CamError('not_an_image', f'{cam.url} did not return a JPEG') from exc
    CAPTURES.mkdir(exist_ok=True)
    path = CAPTURES / f"{'photo' if args.photo else 'snap'}-{stamp()}.jpg"
    path.write_bytes(jpeg)
    if note:
        live.show(note)
    live.last_photo = time.time()
    return f'Saved {path} ({w}x{h})', dict(path=str(path), width=w, height=h)


def _samples(n):
    if n <= 16:
        return range(n)
    return [round(i * (n - 1) / 15) for i in range(16)]


def _index(path, rows, first, **meta):
    # Only reception is observable. One wall-clock offset for the whole series,
    # so a PC clock adjustment cannot warp its inter-frame timings.
    save_json(path, dict(timebase='pc_receive', start_monotonic_s=first,
                         start_unix_s=time.time() - (time.perf_counter() - first),
                         frames=rows, **meta))


def _tile(i, offset, img):
    import cv2

    h, w = img.shape[:2]
    ratio = max(w / 480, h / 480)
    if ratio > 1:
        img = cv2.resize(img, (max(1, round(w / ratio)), max(1, round(h / ratio))), interpolation=cv2.INTER_AREA)
    return f'#{i}  +{offset:.3f}s', img


def burst(cam, args, live):
    folder = make_dir('burst')
    index, sheet = folder / 'index.json', folder / 'overview.jpg'
    rows, first = [], None
    with live.frames() as frames:
        for seen, (moment, jpg) in enumerate(frames, 1):
            if first is None:
                first = moment
            elapsed = moment - first
            if elapsed < len(rows) * args.interval:
                continue
            name = f'{len(rows):05d}_+{elapsed:.6f}s.jpg'
            (folder / name).write_bytes(jpg)
            rows.append(dict(path=name, offset_s=round(elapsed, 6)))
            if len(rows) == args.count:
                break
    tiles = []
    for i in _samples(len(rows)):
        img = read_image(folder / rows[i]['path'])
        if i == 0:
            h, w = img.shape[:2]
        tiles.append(_tile(i, rows[i]['offset_s'], img))
    write_sheet(sheet, tiles)
    _index(index, rows, first, kind='burst')
    live.last_photo = time.time()
    info = dict(folder=str(folder), index=str(index), sheet=str(sheet), count=len(rows),
                first=str(folder / rows[0]['path']), width=w, height=h,
                span_s=round(elapsed, 6), stream_fps=round((seen - 1) / elapsed, 2) if elapsed else None)
    return f'{len(rows)} frames over {elapsed:.2f}s; overview: {sheet}; index: {index}', info


def _encode(frames, count, span, prefix):
    import cv2
    import numpy as np

    if count < 2 or span <= 0:
        raise CamError('no_history', 'Not enough buffered frames yet; leave preview running')
    CAPTURES.mkdir(exist_ok=True)
    path = CAPTURES / f'{prefix}-{stamp()}.mp4'
    index = path.with_suffix('.frames.json')
    sheet = path.with_suffix('.jpg')
    fps = (count - 1) / span
    wanted = set(_samples(count))
    rows, tiles = [], []
    complete = False
    writer = None
    try:
        for i, (received, data) in enumerate(frames):
            img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                raise CamError('invalid_frame', f'Cannot decode frame {i}')
            if writer is None:
                first = received
                h, w = img.shape[:2]
                writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'mp4v'), fps, (w, h))
                if not writer.isOpened():
                    raise CamError('encoder_unavailable', 'OpenCV could not open the MP4 encoder')
            if img.shape[:2] != (h, w):
                raise CamError('stream_changed', 'Resolution changed during capture; use one resolution per clip')
            writer.write(img)
            offset = round(received - first, 6)
            rows.append(dict(offset_s=offset))
            if i in wanted:
                tiles.append(_tile(i, offset, img))
        writer.release()
        writer = None
        _index(index, rows, first, kind='video', video=path.name)
        write_sheet(sheet, tiles)
        complete = True
    finally:
        if writer is not None:
            writer.release()
        if not complete:
            for output in (path, index, sheet):
                with suppress(FileNotFoundError):
                    output.unlink()
    info = dict(path=str(path), index=str(index), sheet=str(sheet), seconds=round(span, 6),
                frames=count, fps=round(fps, 3), width=w, height=h)
    return f'Saved {span:.2f}s, {count} frames at {fps:.2f} fps: {path}; overview: {sheet}', info


def record(cam, args, live):
    CAPTURES.mkdir(exist_ok=True)
    with tempfile.TemporaryFile(dir=CAPTURES) as spool:
        sizes = []
        with live.frames() as frames:
            first, data = next(frames)
            with live.recording_session(first):
                spool.write(data)
                sizes.append((first, len(data)))
                for received, data in frames:
                    spool.write(data)
                    sizes.append((received, len(data)))
                    if received - first >= args.seconds:
                        break
        spool.seek(0)
        return _encode(((t, spool.read(n)) for t, n in sizes), len(sizes), received - first, 'video')


def replay(cam, args, live):
    frames = live.history(args.seconds)
    if len(frames) < 2:
        raise CamError('no_history', 'Not enough recent frames for the requested interval')
    return _encode(frames, len(frames), frames[-1][0] - frames[0][0], 'replay')
