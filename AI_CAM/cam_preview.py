"""One MJPEG connection per open preview. Commands run beside the display, not in Tk."""
from __future__ import annotations

import argparse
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
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener
from pathlib import Path

from cam_link import ROOT, Camera, CamError, connect


class LiveView:
    def __init__(self):
        self.lock = threading.Lock()
        self.camera = None
        self.frame = None
        self.lost = False
        self.last_photo = None
        self.recording = None
        self.phone_recording = None
        self.consumers = set()
        self.ready = threading.Event()

    def view(self):
        with self.lock:
            frame = self.frame
            stale = self.lost or (frame is not None and time.monotonic() - frame[0] > 2)
            self.ready.set()
            return (None if stale else frame, self.last_photo, self.recording or self.phone_recording, stale)

    def attach(self, cam: Camera):
        with self.lock:
            old = self.camera
            if old and (old.host, old.source, old.fingerprint) == (cam.host, cam.source, cam.fingerprint):
                return
            self.camera, self.frame, self.lost = cam, None, False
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
                self.phone_recording = (self.phone_recording or time.monotonic()) if active else None
            time.sleep(2)

    def _feed(self, cam):
        while self.camera is cam:
            try:
                for frame in cam.mjpeg():
                    with self.lock:
                        if self.camera is not cam:
                            return
                        self.frame, self.lost = frame, False
                        for inbox in tuple(self.consumers):
                            try:
                                inbox.put_nowait(frame)
                            except queue.Full:
                                self.consumers.remove(inbox)
            except CamError:
                with self.lock:
                    if self.camera is not cam:
                        return
                    self.lost, self.frame = True, None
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
# for the lifetime of the window. No TCP service, no pickle or video frames over IPC.
_ID = hashlib.sha256(str(ROOT).encode()).hexdigest()[:20]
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


def _open_channel():
    with _startup_lock() as state:
        saved = state.read()
        if saved:
            try:
                address, key = json.loads(saved)
                return Client(address, authkey=bytes.fromhex(key))
            except (OSError, EOFError, ValueError, AuthenticationError):
                pass  # the previous window is closed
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


def submit(cam: Camera, args) -> dict:
    try:
        with _open_channel() as channel:
            payload = [(cam.host, cam.source, cam.fingerprint, cam.link), cam.initial, vars(args)]
            channel.send_bytes(json.dumps(payload).encode())
            return json.loads(channel.recv_bytes())
    except (EOFError, OSError, AuthenticationError) as exc:
        raise CamError('preview_failed', f'Lost connection to AI Camera: {exc}') from exc


def serve(execute):
    from cam_window import run

    live = LiveView()
    key = os.urandom(32)
    listener = Listener(family='AF_PIPE' if os.name == 'nt' else 'AF_UNIX', authkey=key)

    def handle(channel):
        with channel:
            try:
                endpoint, initial, options = json.loads(channel.recv_bytes())
                cam = Camera(*endpoint)
                cam.initial = initial
                live.attach(cam)
                result = execute(cam, argparse.Namespace(**options), live)
                channel.send_bytes(json.dumps(result).encode())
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
        run(live.view)
    finally:
        listener.close()
