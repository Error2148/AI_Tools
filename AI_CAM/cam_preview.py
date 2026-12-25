"""One MJPEG connection per open preview. Commands run beside the display, not in Tk."""
from __future__ import annotations

import argparse
import atexit
import base64
import contextlib
import hashlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener
from pathlib import Path

import cam_live
from cam_controls import PreviewProfile, stream_orientation
from cam_link import ROOT, Camera, CamError, connect


HISTORY_SECONDS = 5


class LiveView:
    def __init__(self):
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.analysis = None
        self.closed = False
        self.note = None
        self.orientation = None
        self.header = None
        self.camera = None
        self.buffer = deque()
        self.lost = False
        self.last_photo = None
        self.recording = None
        self.phone_recording = None
        self.consumers = set()
        self.ready = threading.Event()

    def view(self):
        with self.lock:
            frame = self.buffer[-1] if self.buffer else None
            stale = self.lost or (frame is not None and time.perf_counter() - frame[0] > 2)
            self.ready.set()
            if stale:
                frame = None
            overlay = None
            if self.analysis:
                overlay = self.analysis.display(frame)
            if self.note and time.perf_counter() >= self.note_until:
                self.note = None
            return frame, self.last_photo, self.recording or self.phone_recording, stale, overlay, self.note

    def show(self, note):
        with self.lock:
            self.note = note
            self.note_until = time.perf_counter() + 3

    def cancel_locked(self):
        if self.analysis:
            self.analysis.ready.set()
            self.analysis = None
            self.changed.notify_all()
        self.note = None

    def stop(self, *, closing=False):
        with self.lock:
            self.closed |= closing
            self.cancel_locked()

    def history(self, seconds):
        with self.lock:
            now = time.perf_counter()
            if not self.buffer or now - self.buffer[-1][0] > 2:
                raise CamError('no_history', 'No recent frames. Open preview before the event.')
            # Snapshot references only; encoding must not hold the reader lock.
            return [item for item in self.buffer if item[0] >= now - seconds]

    def _reset_locked(self, orientation):
        self.buffer.clear()
        self.orientation = orientation
        self.header = None
        self.note = None
        if self.analysis:
            if self.analysis.mode == 'track':
                # Templates and reference coordinates belong to a single shot.
                self.cancel_locked()
            else:
                self.analysis.stamp = self.analysis.result = None

    def clear_history(self, cam):
        with self.lock:
            self._reset_locked(stream_orientation(cam.initial))

    def attach(self, cam: Camera):
        with self.lock:
            old = self.camera
            orientation = stream_orientation(cam.initial)
            if old and (old.host, old.source, old.fingerprint) == (cam.host, cam.source, cam.fingerprint):
                if self.orientation != orientation:
                    self._reset_locked(orientation)
                return
            if old and old.fingerprint != cam.fingerprint:
                self.cancel_locked()
            self._reset_locked(orientation)
            self.camera, self.lost = cam, False
            self.phone_recording = None
            threading.Thread(target=self._feed, args=(cam,), daemon=True).start()
            threading.Thread(target=self._phone_status, args=(cam,), daemon=True).start()

    def _phone_status(self, cam):
        while self.camera is cam:
            try:
                active = json.loads(cam.get('/control/status', timeout=2))['recording']
            except (CamError, ValueError, KeyError):
                active = False
            with self.lock:
                if self.camera is not cam:
                    return
                self.phone_recording = (self.phone_recording or time.perf_counter()) if active else None
            time.sleep(2)

    def _feed(self, cam):
        while self.camera is cam:
            try:
                for frame in cam.mjpeg():
                    with self.lock:
                        if self.camera is not cam:
                            return
                        if self.header is None:
                            try:
                                self.header = cam_live.orientation_header(self.orientation, frame[1]) or b''
                            except OSError:
                                continue  # Wait for a complete first JPEG.
                        if self.header:
                            frame = frame[0], self.header + memoryview(frame[1])[2:]
                        self.lost = False
                        self.buffer.append(frame)
                        if self.analysis:
                            self.changed.notify()
                        while self.buffer[0][0] < frame[0] - HISTORY_SECONDS:
                            self.buffer.popleft()
                        for inbox in tuple(self.consumers):
                            try:
                                inbox.put_nowait(frame)
                            except queue.Full:
                                self.consumers.remove(inbox)
            except CamError:
                with self.lock:
                    if self.camera is not cam:
                        return
                    self.lost = True
                    self._reset_locked(self.orientation)
                    self.consumers.clear()
                time.sleep(0.5)
                if self.camera is not cam:
                    return
                try:
                    replacement = connect()
                except CamError:
                    continue
                if self.camera is cam and replacement.fingerprint == cam.fingerprint:
                    self.attach(replacement)

    @contextlib.contextmanager
    def frames(self):
        # Only active captures need an ordered queue. The window always renders the newest JPEG.
        inbox = queue.Queue(maxsize=30)
        with self.lock:
            self.consumers.add(inbox)

        def read():
            while True:
                try:
                    item = inbox.get(timeout=1)
                except queue.Empty:
                    with self.lock:
                        if inbox not in self.consumers or self.lost:
                            raise CamError('stream_failed', 'The camera stream was interrupted') from None
                    continue
                if inbox not in self.consumers:
                    raise CamError('stream_failed', 'Stream interrupted or capture could not keep up')
                yield item

        try:
            yield read()
        finally:
            with self.lock:
                self.consumers.discard(inbox)

    @contextlib.contextmanager
    def recording_session(self, start):
        with self.lock:
            if self.recording is not None:
                raise CamError('already_recording', 'AI Camera is already recording')
            self.recording = start
        try:
            yield
        finally:
            self.recording = None


# Serialize only window creation. A native local pipe (Unix socket on POSIX) exists
# for the lifetime of the window. No TCP service, no pickle or live feed over IPC.
_ID = hashlib.sha256(f'{ROOT}:4'.encode()).hexdigest()[:20]
_STATE = Path(tempfile.gettempdir()) / f'ai-cam-{_ID}.session'


@contextlib.contextmanager
def _startup_lock():
    fd = os.open(_STATE, os.O_CREAT | os.O_RDWR | getattr(os, 'O_BINARY', 0), 0o600)
    with os.fdopen(fd, 'r+b') as state:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield state


def _open_channel(start=True):
    with _startup_lock() as state:
        saved = state.read()
        if saved:
            try:
                address, key = json.loads(saved)
                return Client(address, authkey=bytes.fromhex(key))
            except (OSError, EOFError, ValueError, AuthenticationError):
                pass  # the previous window is closed
        if not start:
            return None
        child = subprocess.Popen([sys.executable, str(ROOT / 'cam_tool.py'), '--window'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                                 start_new_session=os.name != 'nt')
        with child.stdout as stdout:
            ready = stdout.readline()
        if not ready:
            raise CamError('preview_failed', 'Cannot start AI Camera. Check desktop access and Python Tk support.')
        address, key = json.loads(ready)
        state.seek(0)
        state.write(ready)
        state.truncate()
        return Client(address, authkey=bytes.fromhex(key))


def _request(channel, args, cam=None):
    with channel:
        endpoint = (cam.host, cam.source, cam.fingerprint, cam.link) if cam else None
        channel.send_bytes(json.dumps([endpoint, cam.initial if cam else None, vars(args)]).encode())
        return json.loads(channel.recv_bytes())


def show_saved(title, *, image=None, path=None, boxes=(), live=None):
    """Send only a thumbnail to an existing window. Offline work never opens one."""
    from PIL import Image

    if live is None and not _STATE.exists():
        return
    try:
        with contextlib.ExitStack() as stack:
            if live is None:
                channel = _open_channel(start=False)
                if channel is None:
                    return
                stack.enter_context(channel)
            if path is not None:
                picture = stack.enter_context(Image.open(path))
                picture.draft('RGB', (360, 300))
                note = cam_live.picture_note(title, picture)
            else:
                import cv2
                h, w = image.shape[:2]
                ratio = min(360 / w, 300 / h)
                if ratio < 1:
                    image = cv2.resize(image, (max(1, round(w * ratio)), max(1, round(h * ratio))),
                                       interpolation=cv2.INTER_AREA)
                note = cam_live.picture_note(title, Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)), boxes)
                note.update(width=w, height=h)
            if live is not None:
                live.show(note)
            else:
                note['jpeg'] = base64.b64encode(note['jpeg']).decode('ascii')
                _request(channel, argparse.Namespace(command='still', note=note))
    except (EOFError, OSError, AuthenticationError):
        # A user can close the window while an independent file analysis finishes.
        return


def submit(args) -> dict:
    host = getattr(args, 'host', None)
    try:
        # Reading an existing stream needs no discovery or extra phone requests.
        if not host and args.command in ('replay', 'snap', 'burst', 'record', 'detect', 'track', 'stop', 'preview') and not getattr(args, 'photo', False):
            channel = _open_channel(start=False)
            if channel is not None:
                result = _request(channel, args)
                if result is not None:
                    return result
        if args.command == 'replay':
            raise CamError('no_history', 'Replay needs an existing preview. Open preview before the event.')
        if args.command == 'stop':
            return dict(status='ok', action='stop', summary='No live analysis running', details=dict(analysis=None))
        cam = connect(host)
        return _request(_open_channel(), args, cam)
    except (EOFError, OSError, AuthenticationError) as exc:
        raise CamError('preview_failed', f'Lost connection to AI Camera: {exc}') from exc


def serve(execute, failure):
    from cam_window import run

    live = LiveView()
    profile = PreviewProfile()
    # atexit runs after ongoing (non-daemon) captures have finished.
    atexit.register(profile.close)
    routing = threading.Lock()
    key = os.urandom(32)
    listener = Listener(family='AF_PIPE' if os.name == 'nt' else 'AF_UNIX', authkey=key)

    def handle(channel):
        with channel:
            try:
                endpoint, initial, options = json.loads(channel.recv_bytes())
                if options['command'] == 'still':
                    note = options['note']
                    note['jpeg'] = base64.b64decode(note['jpeg'])
                    live.show(note)
                    channel.send_bytes(b'true')
                    return
                action = options['command']
                args = argparse.Namespace(**options)
                with routing:
                    if endpoint is None:
                        cam = live.camera
                        if action not in ('replay', 'stop') and live.view()[0] is None:
                            channel.send_bytes(b'null')
                            return
                    else:
                        cam = Camera(*endpoint)
                        cam.initial = initial
                        if live.camera and live.camera.fingerprint != cam.fingerprint:
                            profile.close()
                    if action in ('preview', 'snap', 'burst', 'record', 'detect', 'track'):
                        if endpoint is None and profile.cam is None:
                            cam.initial = cam.info()
                        if profile.start(cam) and live.camera is not None:
                            live.clear_history(cam)
                    if endpoint is not None:
                        live.attach(cam)
                    if action == 'set':
                        result = execute(cam, args, live)
                        if result['status'] == 'ok':
                            profile.keep(args.key)
                if action != 'set':
                    result = execute(cam, args, live)
                channel.send_bytes(json.dumps(result).encode())
            except CamError as exc:
                channel.send_bytes(json.dumps(failure(action, exc)).encode())
            except (EOFError, BrokenPipeError):
                return

    def accept():
        live.ready.wait()
        print(json.dumps([listener.address, key.hex()]), flush=True)
        while True:
            try:
                channel = listener.accept()
            except AuthenticationError:
                continue
            except OSError:
                return
            # A capture already in progress finishes even if the user closes the window.
            threading.Thread(target=handle, args=(channel,), daemon=False).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        run(live.view, live.stop)
    finally:
        live.stop(closing=True)
        listener.close()
