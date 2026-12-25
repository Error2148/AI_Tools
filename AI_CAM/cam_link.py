"""Find Android IP Camera over tethering or LAN and speak its HTTPS API."""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import ssl
import sys
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'config' / 'cam.json'
CAPTURES = ROOT / 'captures'
PORT = 4444
LAN = tuple(ipaddress.ip_network(net) for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


class CamError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# The app generates its own certificate. Trust the first identified device; compare
# the saved fingerprint *before* sending requests on subsequent connections.
_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_TLS.check_hostname = False
_TLS.verify_mode = ssl.CERT_NONE


class Camera:
    def __init__(self, host: str, source: str | None, fingerprint: str, link: str):
        self.host, self.source = host, source
        self.fingerprint, self.link = fingerprint, link
        self.url = f'https://{host}'
        self.initial = {}

    @contextlib.contextmanager
    def open(self, path: str, timeout: float, connect_timeout: float | None = None):
        address, port = self.host.rsplit(':', 1)
        c = http.client.HTTPSConnection(address, int(port), context=_TLS, timeout=connect_timeout or timeout,
                                        source_address=(self.source, 0) if self.source else None)
        try:
            c.connect()
            fingerprint = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest()
            if self.fingerprint and fingerprint != self.fingerprint:
                raise CamError('different_camera', f'{self.url} is not the remembered phone')
            self.fingerprint = fingerprint
            c.sock.settimeout(timeout)
            c.request('GET', path, headers={'Connection': 'close'})
            r = c.getresponse()
            if r.status in (401, 403):
                raise CamError('authentication_required', f'{self.url} requires authentication (HTTP {r.status})')
            if r.status != 200:
                raise CamError('http_error', f'{self.url}{path} returned HTTP {r.status} {r.reason}')
            yield r
        except (OSError, http.client.HTTPException) as exc:
            raise CamError('camera_unreachable', f'{self.url}{path}: {exc}') from exc
        finally:
            c.close()

    def get(self, path: str, timeout: float = 5) -> bytes:
        with self.open(path, timeout) as response:
            return response.read()

    def info(self, connect_timeout: float | None = None) -> dict:
        with self.open('/info.json', 5, connect_timeout) as r:
            try:
                data = json.loads(r.read())
            except ValueError:
                data = None
        if not (isinstance(data, dict) and data.get('cameras') and 'cameraId' in data.get('settings', {})):
            raise CamError('not_android_ip_camera', f'{self.url} did not return Android IP Camera information')
        return data

    def mjpeg(self):
        """The server sends Content-Length per frame. JPEGs can contain embedded thumbnails."""
        with self.open('/video/mjpeg', 5) as r:
            if r.headers.get_content_type() != 'multipart/x-mixed-replace':
                raise CamError('stream_failed', 'Expected an MJPEG stream')
            boundary = b'--' + r.headers.get_boundary('frame').encode('ascii')
            while True:
                line = r.readline(256)
                if line in (b'\r\n', b'\n'):
                    continue
                if line.strip() != boundary:
                    raise CamError('stream_failed', 'MJPEG stream ended or lost its frame boundary')
                length = http.client.parse_headers(r).get('Content-Length', '')
                if not length.isdecimal():
                    raise CamError('stream_failed', 'Missing MJPEG frame length')
                size = int(length)
                jpeg = r.read(size)
                if len(jpeg) != size or not jpeg.startswith(b'\xff\xd8'):
                    raise CamError('stream_failed', 'Incomplete MJPEG frame')
                # CPython 3.12 on Windows: perf_counter has sub-ms precision;
                # monotonic can advance in steps of 15.625 ms.
                yield time.perf_counter(), jpeg


def _windows_adapters():
    """Read IPv4 and gateway together without spawning PowerShell on each snap."""
    import ctypes as ct

    class Address(ct.Structure):
        _fields_ = [('next', ct.c_void_p), ('ip', ct.c_char * 16), ('mask', ct.c_char * 16), ('context', ct.c_ulong)]

    class Adapter(ct.Structure):
        pass

    # Prefix of the Win32 IP_ADAPTER_INFO structure, up to GatewayList.
    Adapter._fields_ = [
        ('next', ct.POINTER(Adapter)), ('combo', ct.c_ulong), ('name', ct.c_char * 260),
        ('description', ct.c_char * 132), ('length', ct.c_uint), ('mac', ct.c_ubyte * 8),
        ('index', ct.c_ulong), ('type', ct.c_uint), ('dhcp', ct.c_uint), ('current', ct.c_void_p),
        ('address', Address), ('gateway', Address),
    ]
    size = ct.c_ulong()
    get = ct.windll.iphlpapi.GetAdaptersInfo
    get(None, ct.byref(size))
    buf = ct.create_string_buffer(size.value)
    if get(buf, ct.byref(size)):
        return
    ptr = ct.cast(buf, ct.POINTER(Adapter))
    while ptr:
        item = ptr.contents
        desc = item.description.lower()
        usb = any(tag in desc for tag in (b'rndis', b'remote ndis', b'usb ncm', b'usb tether', b'mobile remote'))
        yield item.address.ip.decode(), item.gateway.ip.decode() if usb else None
        ptr = item.next


def _adapters():
    if sys.platform == 'win32':
        yield from _windows_adapters()
    else:
        with contextlib.suppress(OSError):
            for address in socket.gethostbyname_ex(socket.gethostname())[2]:
                yield address, None
        with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(('10.255.255.255', 1))  # choose a local address without sending data
            yield probe.getsockname()[0], None


def _host(value: str) -> str:
    try:
        url = urllib.parse.urlsplit(value if '://' in value else 'https://' + value)
        if url.scheme != 'https' or not url.hostname or url.username or ':' in url.hostname:
            raise ValueError
        return f'{url.hostname}:{url.port or PORT}'
    except ValueError:
        raise CamError('invalid_arguments', 'Use --host IP[:PORT] or https://IP:PORT') from None


def _remember(saved: dict, cam: Camera):
    # Tethering assigns a new gateway when re-enabled. Never lose the Wi-Fi subnet.
    updated = {'fingerprint': cam.fingerprint}
    if cam.link == 'wifi':
        updated['host'] = cam.host
    elif saved.get('host') and saved.get('fingerprint', cam.fingerprint) == cam.fingerprint:
        updated['host'] = saved['host']
    if updated == saved:
        return
    CONFIG.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=CONFIG.parent, delete=False, encoding='utf-8') as f:
        json.dump(updated, f)
    os.replace(f.name, CONFIG)


def connect(explicit: str | None = None) -> Camera:
    saved = json.loads(CONFIG.read_text('utf-8')) if CONFIG.exists() else {}
    if not saved.get('fingerprint') and saved.get('host', '').endswith(':8080'):
        saved['host'] = _host(saved['host'].split(':')[0])
    sources = {addr: gw for addr, gw in _adapters() if addr and any(ipaddress.ip_address(addr) in net for net in LAN)}
    usb = {f'{gw}:{PORT}': addr for addr, gw in sources.items() if gw and gw != '0.0.0.0'}
    wifi = [addr for addr, gw in sources.items() if not gw]

    def candidate(host):
        address = host.split(':')[0]
        if host in usb:
            return Camera(host, usb[host], pin, 'usb')
        try:
            ip = int(ipaddress.ip_address(address))
        except ValueError:
            return Camera(host, None, pin, 'wifi')
        # Bind before connecting so a system-wide TUN proxy cannot capture LAN traffic.
        local = min(wifi, key=lambda a: int(ipaddress.ip_address(a)) ^ ip, default=None)
        return Camera(host, local, pin, 'wifi')

    pin = '' if explicit else saved.get('fingerprint', '')
    if explicit:
        cam = candidate(_host(explicit))
        cam.initial = cam.info()
        _remember(saved, cam)
        return cam

    known = list(usb)
    if saved.get('host'):
        known.append(saved['host'])
    for host in known:
        cam = candidate(host)
        try:
            cam.initial = cam.info(connect_timeout=1.8)
        except CamError as exc:
            if exc.code == 'authentication_required' and (pin or host == saved.get('host')):
                raise
            continue
        _remember(saved, cam)
        return cam

    # Limit discovery to the phone's remembered /24, or local /24s on first use.
    # A matching port alone is never a match: check certificate and the app API.
    remembered = saved.get('host', '').split(':')[0]
    addresses = list(wifi)
    with contextlib.suppress(ValueError):
        if any(ipaddress.ip_address(remembered) in net for net in LAN):
            addresses = [remembered]
    nets = {ipaddress.ip_network(addr + '/24', strict=False) for addr in addresses}
    port = saved['host'].split(':')[1] if saved.get('host') else str(PORT)

    def identify(ip):
        cam = candidate(f'{ip}:{port}')
        try:
            cam.initial = cam.info(connect_timeout=0.45)
        except CamError:
            return None
        return cam

    with ThreadPoolExecutor(48) as pool:
        found = [cam for cam in pool.map(identify, (ip for net in nets for ip in net.hosts())) if cam]
    if not found:
        raise CamError('camera_unreachable' if known else 'camera_not_found',
                       'Android IP Camera not reachable. Open the app, check USB tethering/Wi-Fi or pass --host IP:PORT')
    if len(found) > 1:
        raise CamError('multiple_cameras', 'Choose a phone with --host: ' + ', '.join(c.host for c in found))
    _remember(saved, found[0])
    return found[0]
