"""Matched-phase evidence from measured tracks and the original frames."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import closing
from math import ceil, inf


def _nearest(times, t):
    i = bisect_left(times, t)
    # Resolve half-frame ties consistently despite floating-point subtraction.
    return i - 1 if i and t - times[i - 1] <= times[i] - t + 1e-10 else i


def _window(times, a, b, direction):
    other = b.get('crossings_s', {}).get(direction)
    if not other:
        return None
    lag = b['lag_s']
    # _motion's inclusive frame bounds certify measured, gap-free runs.
    lo, hi = a['frames']
    left, right = b['frames']
    rates = [row[direction]['oscillation_hz'] for row in (a, b)
             if row.get(direction) and row[direction]['oscillation_hz']]
    period = 1 / min(rates) if rates else 0
    best, choice = (True, inf), None
    for ca in a['crossings_s'][direction]:
        cb = min(other, key=lambda t: abs(t - ca - lag))
        k = bisect_left(times, ca)
        for i in range(max(lo, k - 4), min(hi - 3, k)):
            if times[i + 4] <= ca or times[i] + lag < times[left] or times[i + 4] + lag > times[right]:
                continue
            j = _nearest(times, times[i] + lag)
            if j + 4 > right or not times[j] < cb < times[j + 4]:
                continue
            if any(_nearest(times, times[i + n] + lag) != j + n for n in range(1, 5)):
                continue
            # Keep the example centred on a crossing chosen by timing, not
            # amplitude. Five consecutive frames may show only half a vibration.
            first, second = range(i, i + 5), range(j, j + 5)
            if period and min(times[i + 4] - times[i], times[j + 4] - times[j]) < period:
                start = bisect_right(times, ca - period / 2) - 1
                stop = bisect_left(times, ca + period / 2)
                if (lo <= start < stop <= hi and times[left] <= times[start] + lag
                        and times[stop] + lag <= times[right]):
                    # Bound the sheet width, retaining real frames at both ends.
                    count = min(9, stop - start + 1)
                    picks = [start + round(n * (stop - start) / (count - 1)) for n in range(count)]
                    matches = [_nearest(times, times[k] + lag) for k in picks]
                    if len(set(matches)) == count and times[matches[0]] < cb < times[matches[-1]]:
                        first, second = picks, matches
            errors = [round(times[y] - times[x] - lag, 9) for x, y in zip(first, second)]
            span = min(times[r[-1]] - times[r[0]] for r in (first, second))
            score = (span < period, round(max(abs(times[i + 2] - ca), abs(times[j + 2] - cb),
                                              abs(cb - ca - lag), max(map(abs, errors))), 6))
            if score < best:
                best, choice = score, ((first, second), (float(ca), float(cb)), lag, errors)
    return choice


def _panel(direction, axis, times, pair, reference, window, shape, jobs):
    import cv2
    import numpy as np

    indices, crossings, lag, errors = window
    mismatch = round(crossings[1] - crossings[0] - lag, 9)
    worst = max(map(abs, errors))
    info = dict(lag_reference=pair[0].name, lag_s=lag, alignment_error_s=errors,
                max_alignment_error_s=worst, crossing_error_s=mismatch, targets={})
    xy = np.empty((2, len(errors), 2))
    for points, patch, run in zip(xy, pair, indices):
        np.add(patch.displacement()[run], patch.first, out=points)
        if reference is not None:
            points += reference.displacement()[run]

    # One scale for both rows, one fixed origin per row. Letterbox small sources.
    size = np.array(shape[1::-1])
    low, high = xy.min(axis=1), xy.max(axis=1)
    span = (high - low).max(axis=0) + 4 * pair[0].radius + 1
    unit = ceil(max(24, span[0] / 4, span[1] / 3))
    crop = np.minimum(size, (4 * unit, 3 * unit))
    zoom = min(288 / crop[0], 216 / crop[1])
    method = cv2.INTER_NEAREST if zoom > 1 else cv2.INTER_AREA
    display = np.maximum(1, np.rint(crop * zoom).astype(int))
    w, h = display
    sheet = np.full((720, 130 + 310 * len(errors), 3), (34, 25, 17), np.uint8)
    white = (250, 245, 240)

    def text(x, y, message, color=white, scale=0.62, weight=1):
        cv2.putText(sheet, message, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, color, weight, cv2.LINE_AA)

    text(18, 40, direction.upper(), white, 0.95, 2)
    text(155, 38, f'{pair[1].name} lag vs {pair[0].name}: {lag:+.4f} s     |     '
         f'Max pairing error: {worst * 1000:.2f} ms     |     Crossing error: {mismatch * 1000:+.2f} ms')
    text(18, 699, 'White ticks: fixed raw coordinate at each crossing.    Rings: raw (x, y) in pixels.    '
         'Same scale, fixed crops.    Errors relative to lag.')
    dim = 0 if axis == 'x' else 1
    for row, (patch, run, crossing) in enumerate(zip(pair, indices, crossings)):
        origin = np.rint((low[row] + high[row] + 1 - crop) / 2).astype(int).clip(0, size - crop)
        x, y = origin
        region = np.s_[y:y + crop[1], x:x + crop[0]]
        level = float(np.interp(crossing, [times[k] for k in run], xy[row, :, dim]))
        tick = round((level - origin[dim] + 0.5) * display[dim] / crop[dim] - 0.5)
        marks = np.rint((xy[row] - origin + 0.5) * display / crop - 0.5).astype(int)
        samples = []
        info['targets'][patch.name] = dict(crossing_s=crossing, line_px=round(level, 4), samples=samples)
        top = 68 + row * 308
        text(18, top + 97, patch.name, patch.color, 0.95, 2)
        text(12, top + 128, f'{axis}={level:.1f}', white, 0.52)
        for col, (index, mark) in enumerate(zip(run, marks)):
            px, py = xy[row, col]
            samples.append(dict(frame=index, time_s=times[index], xy_px=xy[row, col].round(4).tolist()))
            left = 132 + col * 310
            text(left, top + 248, f'#{index}    {times[index]:.4f} s')
            text(left, top + 274, f'({px:.1f}, {py:.1f}) px', patch.color)
            u, v = left + (288 - w) // 2, top + (216 - h) // 2
            if dim == 0:
                for edge in (v - 10, v + h + 1):
                    cv2.line(sheet, (u + tick, edge), (u + tick, edge + 8), white, 2)
            else:
                for edge in (u - 10, u + w + 1):
                    cv2.line(sheet, (edge, v + tick), (edge + 8, v + tick), white, 2)
            jobs[index].append((region, sheet[v:v + h, u:u + w], tuple(mark), patch.color, method))
    return sheet, info


def phase_panels(source, folder, times, targets, reference, motion):
    """Return one sheet per comparable direction. Signed error = second time - first time - lag."""
    name = motion.get('lag_reference')
    if not name:
        return {}
    rows = motion['targets']
    other = next((p for p in targets if p.name != name and rows[p.name]['lag_s'] is not None), None)
    if other is None:
        return {}
    pair = next(p for p in targets if p.name == name), other
    windows = {d: window for d in rows[name].get('crossings_s', {})
               if (window := _window(times, rows[name], rows[other.name], d))}
    if not windows:
        return {}

    import cv2
    import cam_media
    from cam_link import CamError

    jobs, panels, result = defaultdict(list), {}, {}
    with closing(cam_media.iter_frames(source)) as frames:
        for index, stamp, frame in frames:
            if stamp != times[index]:
                raise CamError('source_changed', 'The frame timeline changed after tracking')
            if index == 0:
                for d, window in windows.items():
                    panels[d] = _panel(d, motion['axis'], times, pair, reference, window, frame.shape, jobs)
            for region, tile, mark, color, method in jobs.pop(index, ()):
                cv2.resize(frame[region], tile.shape[1::-1], dst=tile, interpolation=method)
                cv2.circle(tile, mark, 9, (0, 0, 0), 4, cv2.LINE_AA)
                cv2.circle(tile, mark, 9, color, 2, cv2.LINE_AA)
            if not jobs:
                break
        else:
            raise CamError('source_changed', 'The source ended before the selected frames')
    for d, (sheet, info) in panels.items():
        path = folder / f'phase-{d}.png'
        cam_media.save_image(path, sheet)
        info['path'] = str(path)
        result[d] = info
    return result
