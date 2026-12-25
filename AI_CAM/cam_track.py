"""Live and offline translation tracking with optional offline stroke measurements."""
from __future__ import annotations

import argparse
import csv
import math
from array import array
from collections import Counter, deque
from contextlib import closing
from itertools import chain, combinations
from typing import NamedTuple

import cam_media
from cam_link import CamError


def _point(text):
    try:
        x, y = map(float, text.split(','))
    except ValueError:
        raise argparse.ArgumentTypeError('Use X,Y in first-frame pixels') from None
    if not all(math.isfinite(v) and v >= 0 for v in (x, y)):
        raise argparse.ArgumentTypeError('Pixel coordinates must be finite and nonnegative')
    return x, y


def register(add, number, region):
    sub = add('track', 'track first-frame patches in the live preview or a local video or burst')
    sub.add_argument('source', nargs='?', metavar='SOURCE',
                     help='local video or burst for saving positions and trajectories')
    sub.add_argument('--live', action='store_true',
                     help='show continuous tracking in the camera preview instead of saving results')
    sub.add_argument('--point', type=_point, action='append', required=True, metavar='X,Y',
                     help='target centre in pixels from top left; repeat for P1, P2, ...')
    sub.add_argument('--reference', type=_point, metavar='X,Y',
                     help='remove this landmark’s translation; offline without --axis, compare first and farthest P1 positions')
    sub.add_argument('--radius', type=number(int, 3), default=24, metavar='PX',
                     help='half-width of each square template, including visible edges (default 24)')
    sub.add_argument('--axis', choices=('x', 'y'),
                     help='measure cycles, directional jitter, crossing times and phase-aligned motion offline')


class _Hit(NamedTuple):
    xy: tuple[float, float] | None
    quality: float
    status: str


def _peak(line, i):
    """Offset of the vertex of a parabola through the peak and its neighbours."""
    if i == 0 or i == len(line) - 1:
        return 0.0
    left, centre, right = map(float, line[i - 1:i + 2])
    curvature = 2 * centre - left - right
    return (right - left) / (2 * curvature) if curvature > 0 else 0.0


class _Patch:
    def __init__(self, gray, point, radius, name, color):
        x, y = map(round, point)
        h, w = gray.shape
        if not (radius <= x < w - radius and radius <= y < h - radius):
            raise CamError('point_out_of_bounds', f'{name} at {point} needs a {radius}px margin in {w}x{h}')
        self.tile = gray[y - radius:y + radius + 1, x - radius:x + radius + 1].copy()
        if self.tile.std() < 4:
            raise CamError('low_texture', f'{name} has too little contrast; include a distinct edge with --radius')
        self.name, self.color, self.radius = name, color, radius
        self.first = self.last = point
        self.fraction = point[0] - x, point[1] - y

    def find(self, gray):
        import cv2

        h, w = gray.shape
        r = self.radius
        cx, cy = map(round, self.last)
        # Prefer continuity. Only widen the search on a weak or clipped peak;
        # never adapt the template to a possibly incorrect match.
        for travel in (r, 4 * r, max(w, h)):
            margin = r + travel + 1
            x0, y0 = max(0, cx - margin), max(0, cy - margin)
            x1, y1 = min(w, cx + margin + 1), min(h, cy + margin + 1)
            scores = cv2.matchTemplate(gray[y0:y1, x0:x1], self.tile, cv2.TM_CCOEFF_NORMED)
            _, quality, _, (u, v) = cv2.minMaxLoc(scores)
            clipped = ((u == 0 and x0 > 0) or (v == 0 and y0 > 0)
                       or (u == scores.shape[1] - 1 and x1 < w) or (v == scores.shape[0] - 1 and y1 < h))
            cutoff = 0.70 if travel == r else 0.80
            if (quality >= cutoff and not clipped) or (x0 == y0 == 0 and x1 == w and y1 == h):
                break
        if quality < cutoff:
            return _Hit(None, quality, 'weak' if quality >= 0.5 else 'lost')
        x = x0 + r + u + _peak(scores[v], u) + self.fraction[0]
        y = y0 + r + v + _peak(scores[:, u], v) + self.fraction[1]
        # Suppress the same peak's neighbourhood before testing for a rival.
        d = r // 2
        scores[max(0, v - d):v + d + 1, max(0, u - d):u + d + 1] = -2
        if scores.max() > quality - 0.05:
            return _Hit(None, quality, 'ambiguous')
        return _Hit((x, y), quality, 'matched' if travel == r else 'recovered')


class _RecordedPatch(_Patch):
    def __init__(self, gray, point, radius, name, color):
        super().__init__(gray, point, radius, name, color)
        self.visible = False
        self.counts = Counter()
        self.min_quality = 1.0
        self.offsets = array('d')

    def record(self, hit, shift, index, time_s, writer, preview, scale):
        import cv2

        self.counts[hit.status] += 1
        x = y = dx = dy = None
        if hit.xy is not None:
            x, y = hit.xy
            if self.visible:
                cv2.line(preview, _pixel(self.last, scale), _pixel(hit.xy, scale), self.color, 2, cv2.LINE_AA)
            self.last = hit.xy
            self.min_quality = min(self.min_quality, hit.quality)
            if shift is not None:
                dx, dy = x - self.first[0] - shift[0], y - self.first[1] - shift[1]
        self.visible = hit.xy is not None
        self.offsets.extend((dx, dy) if dx is not None else (math.nan, math.nan))
        writer.writerow((index, time_s, self.name, *(round(v, 4) if v is not None else None for v in (x, y, dx, dy)),
                         round(hit.quality, 5), hit.status))

    def displacement(self):
        import numpy as np

        return np.frombuffer(self.offsets, dtype=float).reshape(-1, 2)

    def summary(self):
        import numpy as np

        xy = self.displacement()
        matched = self.counts['matched'] + self.counts['recovered'] + self.counts['seed']
        return {'target': self.name, 'start_xy_px': self.first, 'matched': matched, 'statuses': dict(self.counts),
                'min_match_quality': round(self.min_quality, 4) if matched > 1 else None,
                'displacements': int(np.isfinite(xy[:, 0]).sum()),
                'min_dxy_px': np.nanmin(xy, axis=0).round(4).tolist(),
                'max_dxy_px': np.nanmax(xy, axis=0).round(4).tolist(),
                'end_dxy_px': xy[-1].round(4).tolist() if np.isfinite(xy[-1, 0]) else None}


def _pixel(xy, scale):
    return round(xy[0] * scale), round(xy[1] * scale)


def _patches(gray, args, patch_type):
    colors = ((40, 210, 255), (255, 190, 30), (120, 255, 70), (230, 90, 255), (60, 80, 255))
    targets = [patch_type(gray, point, args.radius, f'P{i + 1}', colors[i % len(colors)])
               for i, point in enumerate(args.point)]
    reference = patch_type(gray, args.reference, args.radius, 'REF', (255, 255, 255)) if args.reference else None
    patches = targets + [reference] if reference else targets
    if len({tuple(map(round, p.first)) for p in patches}) != len(patches):
        raise CamError('duplicate_point', 'Each point and reference must select a different pixel')
    return targets, reference, patches


def _locate(patches, gray):
    hits = [patch.find(gray) for patch in patches]
    # Do not reacquire an occluded mark on top of another tracked mark.
    conflicts = set()
    for i, j in combinations(range(len(hits)), 2):
        a, b = hits[i], hits[j]
        if a.xy is None or b.xy is None:
            continue
        r = patches[i].radius
        if math.dist(a.xy, b.xy) < r / 3 and math.dist(patches[i].first, patches[j].first) > r:
            if a.status == b.status:
                conflicts.update((i, j))
            else:
                conflicts.add(i if a.status == 'recovered' else j)
    for i in conflicts:
        hits[i] = _Hit(None, hits[i].quality, 'ambiguous')
    return hits


def _camera_shift(reference, hits):
    if reference is None:
        return (0, 0)
    xy = hits[-1].xy
    return None if xy is None else (xy[0] - reference.first[0], xy[1] - reference.first[1])


def live_tracker(args):
    """Seed on the first upright BGR frame; return raw positions and camera-corrected origins."""
    import cv2

    gray = reference = patches = trails = None

    def process(image_bgr):
        nonlocal gray, reference, patches, trails
        if gray is None:
            first = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
            _, reference, patches = _patches(first, args, _Patch)
            gray = first
            trails = [deque(maxlen=24) for _ in patches]
            hits = [_Hit(patch.first, 1.0, 'seed') for patch in patches]
        else:
            if image_bgr.shape[:2] != gray.shape:
                h, w = gray.shape
                raise CamError('frame_size_changed', f'Live frame does not match the initial {w}x{h}')
            cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY, dst=gray)
            hits = _locate(patches, gray)

        shift = _camera_shift(reference, hits)
        points = []
        for patch, hit, trail in zip(patches, hits, trails):
            if hit.xy is None:
                xy = None
                trail.clear()
            else:
                patch.last = hit.xy
                xy = list(hit.xy)
                trail.append(xy)
            origin = None
            if patch is not reference and shift is not None:
                origin = [patch.first[0] + shift[0], patch.first[1] + shift[1]]
            points.append({'name': patch.name, 'xy': xy, 'origin': origin, 'trail': list(trail),
                           'quality': hit.quality, 'status': hit.status})
        return points

    return process


def _compare(folder, times, target, reference, first, farthest):
    """Show the measured extreme, translating both crops onto the first reference."""
    import cv2
    import numpy as np

    distance, k, second = farthest
    delta = target.displacement()[k]
    shift = reference.displacement()[k]
    p0 = np.array(target.first)
    points = np.array([reference.first, p0, p0 + delta])
    centre = (points.min(axis=0) + points.max(axis=0)) / 2
    w, h = np.ptp(points, axis=0) + 4 * target.radius
    scale = min(4, 620 / w, 590 / h)
    width, height = max(380, round(w * scale)), max(80, round(h * scale))
    origin = np.array([width / 2, height / 2]) - centre * scale
    out = np.full((height + 85, width * 2 + 4, 3), 22, np.uint8)
    anchor, start, end = np.rint(points * scale + origin).astype(int)
    for i, (image, index, offset, at) in enumerate(((first, 0, 0, start), (second, k, shift, end))):
        x = i * (width + 4)
        header = f'#{index}  +{times[index]:.3f}s'
        cv2.putText(out, header, (x + 14, 26), cv2.FONT_HERSHEY_SIMPLEX, .68, (255, 255, 255), 1, cv2.LINE_AA)
        tile = out[38:38+height, x:x+width]
        dx, dy = origin - offset * scale
        matrix = np.array([[scale, 0, dx], [0, scale, dy]])
        cv2.warpAffine(image, matrix, (width, height), dst=tile, borderValue=(35, 35, 35))
        for pos, label, color in ((anchor, 'REF', (255, 210, 0)), (at, target.name, (0, 200, 255))):
            px, py = map(int, pos)
            cv2.drawMarker(tile, (px, py), (15, 15, 15), cv2.MARKER_CROSS, 22, 4)
            cv2.drawMarker(tile, (px, py), color, cv2.MARKER_CROSS, 22, 2)
            label_at = min(width - 52, px + 16), max(17, py - 8)
            for ink, thickness in (((10, 10, 10), 3), (color, 1)):
                cv2.putText(tile, label, label_at, cv2.FONT_HERSHEY_SIMPLEX, .55, ink, thickness, cv2.LINE_AA)
        if i and distance * scale > 1:
            cv2.arrowedLine(tile, tuple(start), tuple(end), (0, 140, 255), 2, cv2.LINE_AA, tipLength=.27)
    label = f'{target.name} - REF    dx {delta[0]:+.2f}   dy {delta[1]:+.2f} px  (right / down)    |d| {distance:.2f} px'
    cv2.putText(out, label, (14, height + 68), cv2.FONT_HERSHEY_SIMPLEX, .55, (245, 245, 245), 1, cv2.LINE_AA)
    path = folder / 'relative.png'
    cam_media.save_image(path, out)
    return {'path': str(path), 'target': target.name, 'indices': [0, k], 'times_s': [times[0], times[k]],
            'delta_xy_px': delta.round(4).tolist(), 'distance_px': round(distance, 4),
            'selection': 'First frame to farthest valid position, translated to align REF. Check states in source.'}


def _oscillation(t, residual):
    """Locate a candidate on a uniform grid; test its fit at actual sample times."""
    import numpy as np

    n = len(t)
    energy = residual @ residual
    # A pixel rounded to its nearest integer alone has variance 1/12.
    if energy <= n / 12:
        return None
    span = t[-1] - t[0]
    grid = np.interp(np.linspace(t[0], t[-1], n), t, residual)
    k = np.abs(np.fft.rfft(grid, n=8 * n)).argmax()
    hz = k * (n - 1) / (8 * n * span)
    if hz * span < 2.5 or hz * np.diff(t).max() >= 0.5:
        return None
    phase = 2 * np.pi * hz * (t - t[0])
    basis = np.column_stack((np.sin(phase), np.cos(phase)))
    coeff = np.linalg.lstsq(basis, residual, rcond=None)[0]
    # Constant velocity on the pixel grid can produce a periodic rounding
    # pattern. A fitted wave inside +/- half a pixel cannot disambiguate it.
    if math.hypot(*coeff) <= 0.5:
        return None
    error = residual - basis @ coeff
    return float(hz) if error @ error < energy / 2 else None


def _deviation(strokes):
    import numpy as np

    samples = 0
    position = speed = 0.0
    peaks, excursions = [], []
    for t, x in strokes:
        u = (t - t[0]) / (t[-1] - t[0])
        residual = x - np.polyval(np.polyfit(u, x, 3), u)
        slopes = np.diff(residual) / np.diff(t)
        position += residual @ residual
        speed += slopes @ slopes
        samples += len(x)
        excursions.append(np.ptp(residual))
        hz = _oscillation(t, residual)
        if hz is not None:
            maxima = (residual[1:-1] > residual[:-2]) & (residual[1:-1] >= residual[2:])
            peaks.append((hz, t[-1] - t[0], t[1:-1][maxima][:8]))
    if not samples:
        return None
    # A majority of strokes must agree to within one spectral bin.
    frequency, example = None, []
    if peaks:
        centre = np.median([f for f, _, _ in peaks])
        agree = [p for p in peaks if abs(p[0] - centre) * p[1] <= 1]
        if len(agree) > len(strokes) / 2:
            frequency = round(float(np.median([p[0] for p in agree])), 3)
            example = max(agree, key=lambda p: p[1])[2].round(6).tolist()
    return {'strokes': len(strokes), 'samples': samples, 'rms_px': round(math.sqrt(position / samples), 4),
            'speed_rms_px_s': round(math.sqrt(speed / (samples - len(strokes))), 4),
            'median_peak_to_peak_px': round(float(np.median(excursions)), 4),
            'oscillation_hz': frequency, 'example_residual_maxima_s': example}


def _strokes(t, x, low, high):
    import numpy as np

    # Require a substantial reversal rather than classifying jitter by the
    # instantaneous velocity sign. Crossings, unlike peaks, tolerate dwells.
    span = high - low
    turns, direction, bottom, top = [], 0, 0, 0
    for i, value in enumerate(x):
        if value < x[bottom]:
            bottom = i
        if value > x[top]:
            top = i
        if direction >= 0 and x[top] - value > span / 5:
            turns.append(top)
            direction, bottom = -1, i
        elif direction <= 0 and value - x[bottom] > span / 5:
            turns.append(bottom)
            direction, top = 1, i
    turns.append(top if direction > 0 else bottom)
    events, strokes = ([], []), ([], [])
    for a, b in zip(turns, turns[1:]):
        travel = x[b] - x[a]
        if abs(travel) < span / 2:
            continue
        sign = int(travel > 0)
        y = x[a:b + 1]
        level = (y - (low + high) / 2) * (1 if sign else -1)
        crossings = np.flatnonzero((level[:-1] <= 0) & (level[1:] > 0))
        if len(crossings):
            k = crossings[len(crossings) // 2]
            fraction = -level[k] / (level[k + 1] - level[k])
            events[sign].append(t[a + k] + fraction * (t[a + k + 1] - t[a + k]))
        progress = (y - y[0]) / travel
        start = a + np.flatnonzero(progress >= 0.05)[0]
        stop = a + np.flatnonzero(progress <= 0.95)[-1] + 1
        if stop - start >= 12:
            strokes[sign].append((t[start:stop], x[start:stop]))
    return events, strokes


def _lag(base, current, period):
    import numpy as np

    delays = []
    for earlier, later in zip(base, current):
        a, b = np.asarray(earlier), np.asarray(later)
        i = np.searchsorted(a, b)
        left = b - a[np.maximum(i - 1, 0)]
        right = b - a[np.minimum(i, len(a) - 1)]
        nearest = np.where(abs(left) < abs(right), left, right)
        valid = nearest[abs(nearest) <= period / 2]
        if len(valid) < 2:
            return None
        delays.extend(valid)
    # Circular mean avoids cancellation at the half-cycle wrap.
    phase = np.mean(np.exp(2j * np.pi * np.asarray(delays) / period))
    return round(float(np.angle(phase) * period / (2 * np.pi)), 6) if abs(phase) >= 0.9 else None


def _motion(times, targets, axis):
    import numpy as np

    t = np.frombuffer(times, dtype=float)
    if np.any(np.diff(t) <= 0):
        return {'axis': axis, 'unavailable': 'Motion rates require strictly increasing frame times.'}
    step = np.median(np.diff(t))
    names = ('left', 'right') if axis == 'x' else ('up', 'down')
    result = {'axis': axis, 'targets': {}, 'lag_reference': None,
              'method': 'Longest measured run without gaps >2 median intervals. Stroke: >= half the 5–95% span; '
                        'trim 5% travel at each end. RMS vs cubic position fit per stroke (>=12 samples); '
                        'speed RMS uses adjacent residual slopes. Includes tracking noise.',
              'cycle': 'Median like-direction midline interval. Positive lag follows the first cyclic target, '
                       'wrapped to +/- half a cycle. Null means insufficient or inconsistent evidence.',
              'frequency': 'Residual sinusoid, amplitude >0.5 px, >=2.5 cycles and >50% energy in a majority of strokes. '
                           'Source timestamps, sampling/aliasing and pixel quantization limit estimates.'}
    for patch in targets:
        data = patch.displacement()[:, 0 if axis == 'x' else 1]
        valid = np.flatnonzero(np.isfinite(data))
        cuts = np.flatnonzero((np.diff(valid) != 1) | (np.diff(t[valid]) > 2 * step)) + 1
        run = max(np.split(valid, cuts), key=len)
        start, stop = int(run[0]), int(run[-1]) + 1
        row = {'frames': [start, stop - 1], 'cycle_s': None, 'lag_s': None, names[0]: None, names[1]: None}
        result['targets'][patch.name] = row
        x = data[start:stop]
        if len(x) < 12:
            row['unavailable'] = 'Fewer than 12 consecutive measured samples'
            continue
        low, high = np.percentile(x, (5, 95))
        if high - low < 1:
            row['unavailable'] = 'Central 90% travel below one pixel'
            continue
        events, strokes = _strokes(t[start:stop], x, low, high)
        row['midline_displacement_px'] = round(float((low + high) / 2), 4)
        row['crossings_s'] = {name: [round(float(at), 6) for at in hits[:8]]
                              for name, hits in zip(names, events)}
        for name, group in zip(names, strokes):
            row[name] = _deviation(group)
        if min(map(len, events)) < 2:
            continue
        periods = np.concatenate([np.diff(e) for e in events])
        period = float(np.median(periods))
        if period < 8 * step or np.max(abs(periods - period)) > 0.2 * period:
            continue
        row['cycle_s'] = round(period, 6)
        if result['lag_reference'] is None:
            result['lag_reference'] = patch.name
            base_period, base_events = period, events
        elif abs(period - base_period) <= 0.1 * base_period:
            row['lag_s'] = _lag(base_events, events, (period + base_period) / 2)
    return result


def track(cam, args, live):
    import cv2

    with closing(cam_media.iter_frames(args.source)) as frames:
        _, first_time, frame = next(frames, (None, None, None))
        if frame is None:
            raise CamError('no_frames', 'No frames to track')
        h, w = frame.shape[:2]
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        targets, reference, patches = _patches(gray, args, _RecordedPatch)
        scale = min(1, 1280 / w, 900 / h)
        preview = cv2.resize(frame, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
        # Retain at most two decoded frames, not copies of a whole sequence.
        first_image = frame if reference and not args.axis else None
        farthest = None
        del frame, gray
        second = next(frames, None)
        if second is None:
            raise CamError('insufficient_frames', 'Tracking needs at least two frames of video or a burst')
        remaining = chain((second,), frames)
        del second
        folder = cam_media.make_dir('track')
        table, image = folder / 'tracks.csv', folder / 'trajectories.png'
        times = array('d', [first_time])
        with table.open('w', encoding='utf-8', newline='') as output:
            writer = csv.writer(output)
            writer.writerow(('frame', 'time_s', 'target', 'x', 'y', 'dx', 'dy', 'quality', 'status'))
            for patch in patches:
                patch.record(_Hit(patch.first, 1.0, 'seed'), (0, 0), 0, first_time, writer, preview, scale)
            for index, time_s, frame in remaining:
                if frame.shape[:2] != (h, w):
                    raise CamError('frame_size_changed', f'Frame {index} does not match the initial {w}x{h}')
                times.append(time_s)
                hits = _locate(patches, cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
                shift = _camera_shift(reference, hits)
                for patch, hit in zip(patches, hits):
                    # REF is the camera motion itself. Subtract it only from the targets,
                    # not from REF: the image overlays need that translation back.
                    correction = (0, 0) if patch is reference else shift
                    patch.record(hit, correction, index, time_s, writer, preview, scale)
                if first_image is not None and shift is not None and hits[0].xy is not None:
                    xy = targets[0].offsets
                    distance = math.hypot(xy[-2], xy[-1])
                    if farthest is None or distance > farthest[0]:
                        farthest = (distance, index, frame)
    for p in patches:
        x, y = _pixel(p.first, scale)
        cv2.circle(preview, (x, y), max(3, round(p.radius * scale)), p.color, 1, cv2.LINE_AA)
        if p.visible:
            cv2.drawMarker(preview, _pixel(p.last, scale), p.color, cv2.MARKER_CROSS, 12, 2)
        label = max(0, min(x + 4, preview.shape[1] - 40)), max(15, y - 6)
        for color, width in (((0, 0, 0), 3), (p.color, 1)):
            cv2.putText(preview, p.name, label, cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, width, cv2.LINE_AA)
    cam_media.save_image(image, preview)
    rows = [p.summary() for p in targets]
    details = {'source': str(args.source), 'frames': len(times), 'span_s': round(times[-1] - times[0], 6),
               'radius_px': args.radius, 'csv': str(table), 'preview': str(image), 'targets': rows,
               'reference': reference.summary() if reference else None,
               'coordinates': 'Raw pixels right/down. REF dx,dy = camera shift from frame 0. '
                              'Target dx,dy exclude this shift. Blank = unavailable. '
                              'Preview: raw paths, start rings, final crosses.',
               'quality': 'Normalized grayscale correlation, not probability. Require 0.70 locally or 0.80 '
                          'for wider recovery; weak, lost and ambiguous peaks have no coordinates.'}
    evidence = []
    if args.axis:
        details['motion'] = motion = _motion(times, targets, args.axis)
        if len(targets) > 1 and motion.get('lag_reference'):
            from cam_phase import phase_panels
            details['phase_pairs'] = phase_panels(args.source, folder, times, targets, reference, motion)
            evidence.extend(pair['path'] for pair in details['phase_pairs'].values())
    elif farthest is not None:
        details['comparison'] = _compare(folder, times, targets[0], reference, first_image, farthest)
        evidence.append(details['comparison']['path'])
    count = sum(row['displacements'] for row in rows)
    summary = (f'{len(times)} frames; {count}/{len(times) * len(targets)} target displacements including seeds. '
               f'CSV: {table}; trajectories: {image}')
    if evidence:
        summary += '; comparisons: ' + ', '.join(evidence)
    return summary, details
