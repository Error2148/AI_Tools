"""Extract real source frames and measure visual changes in independent regions."""
from __future__ import annotations

import csv
import math
import statistics
import sys
from bisect import bisect_left
from contextlib import closing

import cam_media
from cam_link import CamError

_TILES = 16


def register(add, number, region):
    seconds = number(float, 0, sys.float_info.max)

    def times(text):
        return tuple(seconds(value) for value in text.split(','))

    sub = add('frames', 'extract frames or inspect changes in a local video, burst folder or index JSON')
    sub.add_argument('source', metavar='SOURCE')
    mode = sub.add_mutually_exclusive_group()
    mode.add_argument('--at', type=times, metavar='S,S,...', help='nearest in-range frame to each source time')
    mode.add_argument('--every', type=number(float, 1e-9, sys.float_info.max), metavar='SECONDS',
                      help='nearest frames on a time grid starting at --start (minimum 1 ns)')
    mode.add_argument('--changes', action='store_true',
                      help='keep endpoints and both sides of each watch transition; without --watch, use crop or full frame')
    sub.add_argument('--start', type=seconds, default=0.0, metavar='S', help='inclusive source time in seconds (default 0)')
    sub.add_argument('--end', type=seconds, metavar='S', help='inclusive source time in seconds (default last frame)')
    sub.add_argument('--crop', type=region, metavar='L,T,R,B', help='output rectangle in original frame percentages')
    sub.add_argument('--watch', type=region, action='append', metavar='L,T,R,B',
                     help='measure every in-range frame here; repeat for independent regions in original frame percentages')
    sub.add_argument('--threshold', type=number(float, 0, 255), metavar='RMS',
                     help='only flag pixel differences strictly above this value (0 keeps every nonzero difference)')
    sub.epilog = (
        'Default: up to 16 samples across the time span. Ties favor the earlier frame; duplicates are saved once. '
        'Watch CSV and index JSON report mean RGB, brightness (0.299 R + 0.587 G + 0.114 B) and full-resolution '
        'RGB RMS pixel difference from the previous frame (0-255). Auto: above the lower median plus three '
        'normal-scaled median absolute deviations per region. If none qualify, the strongest nonzero pair(s) '
        'are marked peak_only candidates, not statistical outliers. Transition times are the later frame times, '
        'not exact switch times. If exact repeats reduce the noise estimate to zero, an Otsu split separates '
        'small codec changes from large jumps. Camera motion and exposure changes also affect these scores.'
    )


def _rect(box, image):
    left, top, right, bottom = cam_media.pixel_rect(box, image.shape[1], image.shape[0])
    return slice(top, bottom), slice(left, right)


def _scan(args, boxes):
    import cv2

    indices, times = [], []
    traces = [[] for _ in boxes]
    previous = None
    start = math.nextafter(args.start, -math.inf)
    end = math.nextafter(args.end, math.inf) if args.end is not None else math.inf
    last_target = max(args.at) if args.at and not boxes else math.inf
    with closing(cam_media.iter_frames(args.source)) as source:
        for index, offset, image in source:
            if offset < start:
                continue
            if offset > end:
                break
            indices.append(index)
            times.append(offset)
            if not boxes:
                if offset >= last_target:
                    break
                continue
            if previous is None:
                rectangles = [_rect(box, image) for box in boxes]
            elif previous.shape != image.shape:
                raise CamError('frame_size_changed', 'Watch measurements require a constant frame size in the selected interval')
            for watch, (rect, rows) in enumerate(zip(rectangles, traces), 1):
                roi = image[rect]
                b, g, r, _ = cv2.mean(roi)
                diff = None
                if previous is not None:
                    diff = math.sqrt(cv2.norm(roi, previous[rect], cv2.NORM_L2SQR) / roi.size)
                rows.append({'watch': watch, 'index': index, 'offset_s': offset,
                             'brightness': 0.299 * r + 0.587 * g + 0.114 * b,
                             'red': r, 'green': g, 'blue': b, 'diff_rms': diff})
            previous = image
    if not times:
        raise CamError('no_frames', 'No source frame falls in the selected time interval')
    return indices, times, traces


def _sparse_cut(differences):
    """Otsu's two-group split on unrounded RMS values, including exact repeats."""
    nonzero = sorted(d for d in differences if d > 0)
    n, total = len(differences), sum(nonzero)
    low_sum = previous = 0.0
    best, cut = -1.0, 0.0
    for i, value in enumerate(nonzero, n - len(nonzero)):
        if value != previous:
            variance = (total * i - low_sum * n) ** 2 / (i * (n - i))
            if variance > best:
                best, cut = variance, previous
        low_sum += value
        previous = value
    return cut


def _analyse(box, rows, threshold):
    differences = [row['diff_rms'] for row in rows if row['diff_rms'] is not None]
    peak = max(differences, default=None)
    rule = 'manual'
    if threshold is None:
        rule = 'median_mad'
        threshold = 0.0
        if differences:
            center = statistics.median_low(differences)
            mad = statistics.median_low(abs(d - center) for d in differences)
            threshold = center + 3 * mad / statistics.NormalDist().inv_cdf(0.75)
            if threshold == 0 < peak:
                # With a majority of identical frames, median and MAD both
                # vanish. Treating every nonzero inter-frame error as an event
                # then labels MPEG prediction noise as screen/LED transitions.
                rule, threshold = 'otsu', _sparse_cut(differences)
            elif 0 < peak <= threshold:
                # With no distinct outlier (including single-pair clips), expose the peak, not a claimed noise floor.
                rule, threshold = 'peak_only', peak
    hits = []
    for pos, row in enumerate(rows):
        diff = row['diff_rms']
        hit = diff is not None and (diff == threshold if rule == 'peak_only' else diff > threshold)
        row['previous_s'] = rows[pos - 1]['offset_s'] if pos else None
        row['transition'] = hit
        row['transition_s'] = row['offset_s'] if hit else None
        if hit:
            hits.append(pos)
    return {
        'watch': rows[0]['watch'], 'box': box, 'rule': rule, 'threshold': threshold,
        'brightness_min': min(row['brightness'] for row in rows),
        'brightness_max': max(row['brightness'] for row in rows),
        'peak_rms': peak, 'peak_s': rows[differences.index(peak) + 1]['offset_s'] if differences else None,
        'transition_count': len(hits), 'transition_times_s': [rows[i]['offset_s'] for i in hits], 'samples': rows,
    }, hits


def _nearest(times, target):
    pos = bisect_left(times, target)
    if pos and (pos == len(times) or target <= (times[pos - 1] + times[pos]) / 2):
        return pos - 1
    return pos


def _spread(items, count):
    if len(items) <= count:
        return items
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def _select(args, times, changes):
    last = len(times) - 1
    requested = {}
    if args.at:
        for target in args.at:
            requested.setdefault(_nearest(times, target), []).append(target)
        return 'at', sorted(requested), requested
    if args.every:
        # A frame owns grid ticks through the midpoint to its successor. Skip duplicate ticks
        # in one step, even for huge gaps in a burst or intervals shorter than a frame.
        picks, previous_tick = [], -1
        for i, t in enumerate(times):
            right = (t + times[i + 1]) / 2 if i < last else t
            elapsed = max(0.0, right - args.start)  # Include tick zero at the tolerated start boundary.
            tick = math.floor(math.nextafter(elapsed / args.every, math.inf))
            if tick > previous_tick:
                picks.append(i)
                previous_tick = tick
        return 'every', picks, requested
    if args.changes:
        picks = {0, last}
        for i in changes:
            picks.update((i - 1, i))
        return 'changes', sorted(picks), requested
    if len(times) <= _TILES or times[0] == times[-1]:
        picks = _spread(range(len(times)), _TILES)
    else:
        step = (times[-1] - times[0]) / (_TILES - 1)
        middle = {_nearest(times, times[0] + i * step) for i in range(1, _TILES - 1)}
        picks = sorted(middle | {0, last})
    return 'representative', picks, requested


def _extract(args, folder, indices, times, picks, requested, preview):
    import cv2

    records, tiles = [], []
    with closing(cam_media.iter_frames(args.source)) as source:
        for index, offset, image in source:
            pos = picks[len(records)]
            if index < indices[pos]:
                continue
            if index != indices[pos] or offset != times[pos]:
                break
            if not records and (args.crop or args.watch):
                from cam_preview import show_saved
                h, w = image.shape[:2]
                boxes = list(args.watch or ())
                if args.crop and args.crop not in boxes:
                    boxes.append(args.crop)
                show_saved(f'抽帧区域 · #{index}', image=image,
                           boxes=[cam_media.pixel_rect(box, w, h) for box in boxes])
            if args.crop:
                image = image[_rect(args.crop, image)]
            path = folder / f'{index:06d}.png'
            cam_media.save_image(path, image)
            record = {'index': index, 'offset_s': offset, 'path': path.name}
            if requested:
                record['requested_s'] = requested[pos]
            records.append(record)
            if pos in preview:
                h, w = image.shape[:2]
                scale = min(480 / w, 480 / h, 1)
                size = max(1, round(w * scale)), max(1, round(h * scale))
                if scale < 1:
                    tile = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
                else:
                    tile = image.copy() if args.crop else image
                tiles.append((f'#{index} +{offset:.3f}s', tile))
            if len(records) == len(picks):
                break
    if len(records) != len(picks):
        raise CamError('source_changed', 'The source timeline changed between analysis and frame extraction')
    cam_media.write_sheet(folder / 'overview.jpg', tiles)
    return records


def frames(cam, args, live):
    if args.end is not None and args.end < args.start:
        raise CamError('invalid_arguments', '--end must be at or after --start')
    boxes = args.watch or ([args.crop or (0, 0, 100, 100)] if args.changes else [])
    if args.threshold is not None and not boxes:
        raise CamError('invalid_arguments', '--threshold requires --changes or --watch')
    indices, times, traces = _scan(args, boxes)
    watches, hits = [], set()
    for box, rows in zip(boxes, traces):
        watch, positions = _analyse(box, rows, args.threshold)
        watches.append(watch)
        hits.update(positions)
    mode, picks, requested = _select(args, times, hits)
    if args.changes and len(picks) > _TILES:
        preview = {pos for i in _spread(sorted(hits), _TILES // 2) for pos in (i - 1, i)}
    else:
        preview = set(_spread(picks, _TILES))
    folder = cam_media.make_dir('frames')
    records = _extract(args, folder, indices, times, picks, requested, preview)
    details = {
        'source': args.source, 'folder': str(folder), 'index': str(folder / 'index.json'),
        'sheet': str(folder / 'overview.jpg'), 'mode': mode, 'crop': args.crop,
        'scanned': len(times), 'start_s': times[0], 'end_s': times[-1], 'saved': len(records), 'frames': records,
    }
    summary = f"Saved {len(records)} frames; overview: {details['sheet']}; index: {details['index']}"
    if args.every:
        details['every_s'] = args.every
    if watches:
        path = folder / 'watch.csv'
        with path.open('w', encoding='utf-8', newline='') as file:
            writer = csv.DictWriter(file, fieldnames=list(traces[0][0]))
            writer.writeheader()
            for group in zip(*traces):
                writer.writerows(group)
        details.update(csv=str(path), transition_count=len(hits), watches=watches)
        summary += f'; {len(hits)} candidate transitions; measurements: {path}'
    cam_media.save_json(folder / 'index.json', dict(kind='burst', **details))

    # The index and CSV are exhaustive. Bound the console result independently of clip length.
    details['frames'] = [dict(record, path=str(folder / record['path']))
                         for record in _spread(records, 4)]
    for record in details['frames']:
        if 'requested_s' in record:
            record['requested_s'] = _spread(record['requested_s'], _TILES)
    for watch in watches:
        watch['transition_times_s'] = _spread(watch['transition_times_s'], _TILES)
        del watch['samples']
    return summary, details
