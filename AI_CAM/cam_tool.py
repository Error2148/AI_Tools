# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "opencv-python-headless>=4.8",
#   "pillow>=10",
#   "onnxruntime-directml==1.24.4; sys_platform == 'win32' and platform_machine == 'AMD64' and implementation_name == 'cpython' and python_version >= '3.11' and python_version < '3.15'",
# ]
# ///
"""AI_CAM: observe a phone camera or inspect existing media locally."""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys

import cam_detect
import cam_frames
import cam_live
import cam_preview
import cam_sound
import cam_track
from cam_capture import burst, record, replay, snap
from cam_controls import camera, focus, set_setting, status, torch, zoom
from cam_link import CamError, connect
from cam_media import crop


class Parser(argparse.ArgumentParser):
    def error(self, message):
        if '--json' not in sys.argv:
            super().error(message)
        print(json.dumps(failure('arguments', CamError('invalid_arguments', message)), ensure_ascii=False))
        raise SystemExit(2)


def number(kind, low, high=math.inf):
    def parse(text):
        value = kind(text)
        if not low <= value <= high or (kind is float and not math.isfinite(value)):
            raise argparse.ArgumentTypeError(f'{text} is outside {low}..{high}')
        return value
    return parse


def box(text):
    try:
        left, top, right, bottom = edges = tuple(map(float, text.split(',')))
    except ValueError:
        raise argparse.ArgumentTypeError(f'{text} is not LEFT,TOP,RIGHT,BOTTOM') from None
    if not (0 <= left < right < math.inf and 0 <= top < bottom < math.inf):
        raise argparse.ArgumentTypeError('Expected 0 <= LEFT < RIGHT and 0 <= TOP < BOTTOM')
    return edges


def region(text):
    edges = box(text)
    if max(edges) > 100:
        raise argparse.ArgumentTypeError('Use percentages 0..100 for LEFT,TOP,RIGHT,BOTTOM')
    return edges


def build_parser():
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='one JSON response')
    shared.add_argument('--host', default=argparse.SUPPRESS, metavar='IP[:PORT]',
                        help='explicitly select and remember an Android IP Camera')
    parser = Parser(prog='cam-tool', description=__doc__, parents=[shared],
                    epilog='For custom analyses: cam-tool python SCRIPT [ARGS] or cam-tool python -c CODE')
    commands = parser.add_subparsers(dest='command', required=True)

    def add(name, help):
        return commands.add_parser(name, parents=[shared], help=help, description=help)

    sub = add('snap', 'take one fresh frame; no status call required')
    sub.add_argument('--photo', action='store_true', help='request a full-resolution photo')
    sub.add_argument('--crop', type=region, metavar='L,T,R,B', help='crop the new capture in percent')
    sub = add('burst', 'timed images + one overview + index.json with per-frame receipt times')
    sub.add_argument('--count', type=number(int, 1), default=8, help='frames to keep (default 8)')
    sub.add_argument('--interval', type=number(float, 0), default=0.5, help='seconds apart; 0 keeps every frame')
    add('record', 'capture a silent MP4 with receipt times and overview').add_argument(
        'seconds', type=number(float, 0.1))
    add('replay', 'save the last 5 seconds already buffered in the open preview').add_argument(
        'seconds', nargs='?', default=cam_preview.HISTORY_SECONDS,
        type=number(float, 0.1, cam_preview.HISTORY_SECONDS))
    sub = add('crop', 'extract regions of a saved image without taking another picture')
    sub.add_argument('source')
    sub.add_argument('--box', type=box, action='append', metavar='L,T,R,B', help='repeat for multiple regions')
    sub.add_argument('--px', action='store_true', help='use pixel edges instead of percent')
    sub.add_argument('--rotate', type=int, choices=(0, 90, 180, 270), default=0, help='clockwise after cropping')
    sub.add_argument('--scale', type=number(float, 0.01), default=1, help='output scale factor')
    for module in (cam_frames, cam_track, cam_sound, cam_detect):
        module.register(add, number, region)
    add('preview', 'open the shared window; --json includes the current live analysis')
    add('stop', 'stop live detection or tracking without closing the preview or ending recording')
    add('status', 'get lens IDs and supported settings, or diagnose connection problems')
    add('camera', 'select front, back, main, tele, ultrawide or a native ID').add_argument('facing')
    add('torch', 'switch the phone light').add_argument('state', choices=('on', 'off'))
    add('zoom', 'change lens zoom ratio').add_argument('factor', type=number(float, 0.01))
    add('focus', 'default: autofocus; or provide distance in centimetres').add_argument(
        'cm', nargs='?', type=lambda s: s if s == 'auto' else number(float, 1)(s))
    sub = add('set', 'change one setting listed in status')
    sub.add_argument('key')
    sub.add_argument('value')
    return parser


CONTROLS = dict(camera=camera, torch=torch, focus=focus, zoom=zoom, set=set_setting, status=status)
MEDIA = dict(snap=snap, burst=burst, record=record, replay=replay, crop=crop,
             frames=cam_frames.frames, track=cam_track.track, sound=cam_sound.sound, detect=cam_detect.detect)


def failure(action, exc):
    return dict(status='error', action=action, summary=exc.message, error=dict(code=exc.code, message=exc.message))


def execute(cam, args, live):
    action = args.command
    try:
        if action == 'preview':
            summary = f'AI Camera: {cam.url} ({cam.link})'
            details = dict(url=cam.url, link=cam.link, analysis=live.view()[4])
        elif action == 'stop':
            live.stop()
            summary, details = 'Live analysis off', dict(analysis=None)
        elif getattr(args, 'live', False):
            summary, details = cam_live.start(live, args)
        elif action in CONTROLS:
            summary, details = CONTROLS[action](cam, args)
            if action == 'camera' or (action == 'set' and args.key in ('camera', 'resolution', 'video_size', 'orientation', 'rotation', 'rotate')):
                live.clear_history(cam)
        elif action in ('snap', 'sound'):
            summary, details = MEDIA[action](cam, args, live)
        else:
            import cv2
            try:
                summary, details = MEDIA[action](cam, args, live)
            except cv2.error as exc:
                raise CamError('media_error', str(exc)) from exc
            if action == 'detect':
                cam_preview.show_saved('单帧识别' if live else '文件识别', path=details['preview']['annotated'], live=live)
            elif action == 'track':
                cam_preview.show_saved('文件追踪', path=details['preview'])
        return dict(status='ok', action=action, summary=summary, details=details)
    except CamError as exc:
        return failure(action, exc)
    except OSError as exc:
        return failure(action, CamError('file_error', str(exc)))


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    if sys.argv[1:] == ['--window']:
        cam_preview.serve(execute, failure)
        return 0
    if sys.argv[1:2] == ['python']:
        # Run custom code only in the caller, never inside the preview's IPC server.
        return subprocess.call([sys.executable, *sys.argv[2:]])
    parser = build_parser()
    args = parser.parse_args()
    host = getattr(args, 'host', None)
    source = getattr(args, 'source', None)
    if host and (source is not None or args.command in ('replay', 'stop')):
        parser.error('--host cannot select a phone for saved media, history or stop')
    if getattr(args, 'live', False):
        if source is not None or getattr(args, 'axis', None) or getattr(args, 'every', None):
            parser.error('--live uses current camera frames; omit SOURCE, --axis and --every')
    elif args.command == 'track' and source is None:
        parser.error('track needs a video/burst SOURCE or --live')
    try:
        if source is not None or (args.command == 'sound' and args.seconds is None):
            result = execute(None, args, None)
        elif args.command == 'sound':
            result = execute(connect(host), args, None)
        else:
            result = cam_preview.submit(args)
    except CamError as exc:
        result = failure(args.command, exc)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False) if getattr(args, 'json', False) else result['summary'])
    return 0 if result['status'] == 'ok' else 1


if __name__ == '__main__':
    sys.exit(main())
