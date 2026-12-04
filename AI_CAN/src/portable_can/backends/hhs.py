from __future__ import annotations

import atexit
import ctypes
import functools
import hashlib
import logging
import os
import platform
import struct
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import groupby
from operator import attrgetter
from pathlib import Path
from threading import Lock
from typing import Any

from can import BusABC, CanProtocol, Message
from can.exceptions import (
    CanInitializationError,
    CanInterfaceNotImplementedError,
    CanOperationError,
)
from can.typechecking import CanFilters
from can.util import dlc2len, len2dlc

from ..paths import package_root

LOG = logging.getLogger(__name__)
# Windows numbers every channel as its own device index; libcanbus (Linux) takes device + channel.
_WINDOWS = platform.system() == "Windows"
_TX_BATCH_SIZE = 64
_LIN_RX_BATCH = 200
_LINUX_CHANNEL_SLOTS = 8
_LIN_SLAVE_LIMIT = 64
_CLAIM_LOCK = Lock()
_CLAIMED: set[tuple[Any, tuple[int, ...]]] = set()
_LINUX_LIBRARY_DIRS = {
    "x86_64": "linux-amd64",
    "amd64": "linux-amd64",
    "aarch64": "linux-aarch64",
    "arm64": "linux-aarch64",
    "armv7l": "linux-armhf",
}
CHANNEL_TYPES = {0: "can", 1: "canfd", 2: "lin"}
LIN_MODES = {"mixed": 0, "master": 1, "slave": 2}
_LIN_CHECKSUM_TYPES = {0: "error", 1: "classic", 2: "enhanced", 3: "header"}
_BUS_FLAGS = (
    (0x01, "error_warning"),
    (0x02, "error_passive"),
    (0x04, "bus_off"),
    (0x08, "normal"),
    (0x10, "arbitration_lost"),
    (0x20, "tx_mailbox_empty"),
    (0x40, "rx_overflow"),
    (0x80, "rx_full"),
)
_LAST_ERRORS = {
    0: None,
    1: "bit_stuffing",
    2: "form",
    3: "ack",
    4: "bit_recessive",
    5: "bit_dominant",
    6: "crc",
}


class DeviceInfo(ctypes.Structure):
    _fields_ = [
        ("hardware_type", ctypes.c_char * 32),
        ("serial_number", ctypes.c_char * 32),
        ("hardware_version", ctypes.c_char * 32),
        ("firmware_version", ctypes.c_char * 32),
        ("manufacture_date", ctypes.c_char * 32),
    ]


class CanFdConfig(ctypes.Structure):
    """Vendor ``CanFD_Config`` (API V1.3): 16-bit NomPre, so Cantype is the 20th byte."""

    _fields_ = [
        ("nominal_baudrate", ctypes.c_uint32),
        ("data_baudrate", ctypes.c_uint32),
        ("nominal_prescaler", ctypes.c_uint16),
        ("nominal_tseg1", ctypes.c_uint8),
        ("nominal_tseg2", ctypes.c_uint8),
        ("nominal_sjw", ctypes.c_uint8),
        ("data_prescaler", ctypes.c_uint8),
        ("data_tseg1", ctypes.c_uint8),
        ("data_tseg2", ctypes.c_uint8),
        ("data_sjw", ctypes.c_uint8),
        ("config", ctypes.c_uint8),
        ("model", ctypes.c_uint8),
        ("can_type", ctypes.c_uint8),
    ]


class CanFdMessage(ctypes.Structure):
    _fields_ = [
        ("arbitration_id", ctypes.c_uint32),
        ("timestamp_us", ctypes.c_uint32),
        ("frame_type", ctypes.c_uint8),
        ("dlc", ctypes.c_uint8),
        ("extended", ctypes.c_uint8),
        ("remote", ctypes.c_uint8),
        ("bus_status", ctypes.c_uint8),
        ("error_status", ctypes.c_uint8),
        ("tx_error_counter", ctypes.c_uint8),
        ("rx_error_counter", ctypes.c_uint8),
        ("data", ctypes.c_uint8 * 64),
    ]


class CanStatus(ctypes.Structure):
    _fields_ = [
        ("bus_status", ctypes.c_uint8),
        ("error_status", ctypes.c_uint8),
        ("tx_error_counter", ctypes.c_uint8),
        ("rx_error_counter", ctypes.c_uint8),
        ("timestamp_us", ctypes.c_uint32),
    ]


class LinConfig(ctypes.Structure):
    _fields_ = [
        ("baudrate", ctypes.c_uint32),
        ("mode", ctypes.c_uint8),
        ("power", ctypes.c_uint8),
        ("reserved1", ctypes.c_uint8),
        ("reserved2", ctypes.c_uint8),
    ]


class LinMessage(ctypes.Structure):
    _fields_ = [
        ("timestamp_us", ctypes.c_uint32),
        ("lin_id", ctypes.c_uint8),
        ("length", ctypes.c_uint8),
        ("checksum", ctypes.c_uint8),
        ("checksum_type", ctypes.c_uint8),
        ("frame_type", ctypes.c_uint8),
        ("reserved", ctypes.c_uint8 * 3),
        ("data", ctypes.c_uint8 * 8),
    ]


class LinSlaveMessage(ctypes.Structure):
    _fields_ = [
        ("lin_id", ctypes.c_uint8),
        ("length", ctypes.c_uint8),
        ("checksum_type", ctypes.c_uint8),
        ("reserved", ctypes.c_uint8),
        ("data", ctypes.c_uint8 * 8),
    ]


class HhsDriverError(RuntimeError):
    def __init__(self, function: str, result: int, message: str | None = None) -> None:
        self.function = function
        self.result = result
        super().__init__(message or f"{function} failed with result {result}")


class HhsSetupError(CanInitializationError):
    def __init__(
        self,
        code: str,
        function: str,
        message: str,
        result: int | None = None,
        cleanup_error: str | None = None,
    ) -> None:
        super().__init__(message, error_code=result)
        self.code = code
        self.function = function
        self.cleanup_error = cleanup_error


class HhsTransmitError(CanOperationError):
    def __init__(
        self, requested: int, native_count: int, confirmed: int, function: str = "CANFD_Transmit"
    ) -> None:
        super().__init__(
            f"{function} returned {native_count} for {requested} frame(s); "
            "delivery is uncertain, not retrying.",
            error_code=native_count,
        )
        self.requested = requested
        self.native_count = native_count
        self.confirmed = confirmed + (native_count if 0 <= native_count < requested else 0)


@dataclass(frozen=True)
class LinFrame:
    timestamp: float
    lin_id: int
    data: bytes
    checksum: int
    checksum_type: str
    is_tx: bool


def parse_channel(value: Any) -> tuple[int, ...]:
    """Windows: device index ``N``. Linux: ``DEVICE:CHANNEL``, e.g. ``0:1``."""
    parts = str(value).strip().split(":")
    if len(parts) != (1 if _WINDOWS else 2):
        raise ValueError(
            "HHS channel must be a numeric device index."
            if _WINDOWS
            else "HHS channel must be DEVICE:CHANNEL, e.g. 0:1."
        )
    try:
        port = tuple(int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(f"HHS channel '{value}' is not numeric.") from exc
    if any(not 0 <= number <= 0xFFFFFFFF for number in port):
        raise ValueError("HHS channel numbers must be nonnegative.")
    return port


def channel_label(port: tuple[int, ...]) -> int | str:
    return port[0] if len(port) == 1 else f"{port[0]}:{port[1]}"


def check_lin_frame(lin_id: int, data: bytes) -> None:
    if not 0 <= lin_id <= 0x3F:
        raise ValueError("LIN ID must be between 0 and 0x3F.")
    if len(data) > 8:
        raise ValueError("LIN data cannot exceed 8 bytes.")


def describe_status(status: CanStatus) -> dict[str, Any]:
    flags = [name for bit, name in _BUS_FLAGS if status.bus_status & bit]
    state = next(
        (name for name in ("bus_off", "error_passive", "error_warning") if name in flags),
        "normal" if "normal" in flags else "unknown",
    )
    return {
        "state": state,
        "flags": flags,
        "last_error": _LAST_ERRORS.get(status.error_status, f"code_{status.error_status}"),
        "tx_errors": status.tx_error_counter,
        "rx_errors": status.rx_error_counter,
    }


def _timing(config: CanFdConfig, fd: bool) -> dict[str, Any]:
    """Bit timing CANFD_Init wrote back; one bit is 1 + tseg1 + tseg2 time quanta."""

    def phase(bitrate: int, prescaler: int, tseg1: int, tseg2: int, sjw: int) -> dict[str, Any]:
        return {
            "bitrate": bitrate,
            "prescaler": prescaler,
            "tseg1": tseg1,
            "tseg2": tseg2,
            "sjw": sjw,
            "sample_point_percent": round(100 * (1 + tseg1) / (1 + tseg1 + tseg2), 1),
        }

    timing = {
        "nominal": phase(
            config.nominal_baudrate, config.nominal_prescaler,
            config.nominal_tseg1, config.nominal_tseg2, config.nominal_sjw,
        )
    }
    if fd:
        timing["data"] = phase(
            config.data_baudrate, config.data_prescaler,
            config.data_tseg1, config.data_tseg2, config.data_sjw,
        )
    return timing


def _native_timeout(timeout: float | None) -> int:
    if timeout is None:
        return 0xFFF
    if timeout <= 0:
        return 0
    return max(1, min(int(timeout * 1000), 0x7FFFFFFF))


def _decode_field(value: bytes) -> str:
    return value.split(b"\0", 1)[0].decode("utf-8", errors="replace")


def bundled_library_path() -> Path | None:
    vendor = package_root() / "vendor" / "hhs"
    if _WINDOWS:
        return vendor / "windows-x64" / "HCanbus.dll"
    directory = _LINUX_LIBRARY_DIRS.get(platform.machine().lower())
    return vendor / directory / "libcanbus.so" if directory else None


def _pe_architecture(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            handle.seek(0x3C)
            pe_offset = struct.unpack("<I", handle.read(4))[0]
            handle.seek(pe_offset + 4)
            machine = struct.unpack("<H", handle.read(2))[0]
    except (OSError, struct.error):
        return None
    return {0x014C: "x86", 0x8664: "x64", 0xAA64: "arm64"}.get(machine, f"0x{machine:04X}")


def resolve_library_path(explicit: str | os.PathLike[str] | None = None) -> Path | str:
    if explicit:
        return Path(explicit).expanduser().resolve()
    environment = os.environ.get("HHS_CAN_DLL")
    if environment:
        return Path(environment).expanduser().resolve()
    bundled = bundled_library_path()
    if bundled is not None and bundled.exists():
        return bundled
    return "HCanbus.dll" if _WINDOWS else "libcanbus.so"


@functools.cache
def _load_native(path: str) -> Any:
    """Load once per process. libcanbus.so expects libusb's symbols to be global already."""
    if _WINDOWS:
        return ctypes.WinDLL(path)
    libusb = Path(path).parent / "libusb-1.0.so.0" if os.path.isabs(path) else None
    ctypes.CDLL(
        str(libusb) if libusb is not None and libusb.is_file() else "libusb-1.0.so.0",
        mode=ctypes.RTLD_GLOBAL,
    )
    library = ctypes.CDLL(path)
    library.LibCANbus_Exit.restype = ctypes.c_int
    atexit.register(library.LibCANbus_Exit)
    return library


def _claim(library: Any, port: tuple[int, ...]) -> tuple[Any, tuple[int, ...]]:
    key = (getattr(library, "_handle", id(library)), port)
    with _CLAIM_LOCK:
        if key in _CLAIMED:
            raise HhsSetupError(
                "hhs_channel_in_use", "CAN_OpenDevice",
                f"HHS channel {channel_label(port)} is already open in this process.",
            )
        _CLAIMED.add(key)
    return key


def _release(key: tuple[Any, tuple[int, ...]]) -> None:
    with _CLAIM_LOCK:
        _CLAIMED.remove(key)


def _open_hint() -> str:
    hint = " Check the detected channel and whether another process holds it."
    if not _WINDOWS:
        hint += " On Linux, non-root users need the bundled hcanbus.rules udev rule."
    return hint


class HhsLibrary:
    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        library: Any | None = None,
    ) -> None:
        self.path = resolve_library_path(path)
        if library is None:
            try:
                library = _load_native(str(self.path))
            except OSError as exc:
                raise CanInterfaceNotImplementedError(
                    f"Unable to load HHS CAN library '{self.path}': {exc}"
                ) from exc
        self.library = library
        port = [ctypes.c_uint32] if _WINDOWS else [ctypes.c_uint32, ctypes.c_uint32]
        result = ctypes.c_int
        self.scan_device = self._bind("CAN_ScanDevice", [], result)
        self.channel_type = self._bind(
            "CAN_GetDevType" if _WINDOWS else "CAN_GetCHType", port, result
        )
        self.read_device_info = self._bind(
            "CAN_ReadDevInfo", [ctypes.c_uint32, ctypes.POINTER(DeviceInfo)], result
        )
        self.open_device = self._bind("CAN_OpenDevice", port, result)
        self.close_device = self._bind("CAN_CloseDevice", port, result)
        self.initialize = self._bind("CANFD_Init", [*port, ctypes.POINTER(CanFdConfig)], result)
        self.transmit = self._bind(
            "CANFD_Transmit",
            [*port, ctypes.POINTER(CanFdMessage), ctypes.c_uint32, ctypes.c_int],
            result,
        )
        self.receive = self._bind(
            "CANFD_Receive",
            [*port, ctypes.POINTER(CanFdMessage), ctypes.c_int, ctypes.c_int],
            result,
        )
        self.get_status = self._bind("CAN_GetStatus", [*port, ctypes.POINTER(CanStatus)], result)
        self.lin_open = self._bind("LIN_OpenDevice", [*port, LinConfig], result)
        self.lin_close = self._bind("LIN_CloseDevice", port, result)
        self.lin_transmit = self._bind(
            "LIN_Transmit",
            [*port, ctypes.POINTER(LinMessage), ctypes.c_uint32, ctypes.c_int],
            result,
        )
        self.lin_receive = self._bind(
            "LIN_Receive",
            [*port, ctypes.POINTER(LinMessage), ctypes.c_uint32, ctypes.c_int],
            result,
        )
        self.lin_set_slave = self._bind(
            "LIN_SetSlaveMsgs",
            [*port, ctypes.POINTER(LinSlaveMessage), ctypes.c_uint32],
            result,
        )

    def _bind(self, name: str, argtypes: list[Any], restype: Any):
        try:
            function = getattr(self.library, name)
        except AttributeError as exc:
            raise CanInterfaceNotImplementedError(
                f"The HHS library does not export {name}."
            ) from exc
        function.argtypes = argtypes
        function.restype = restype
        return function

    @staticmethod
    def checked(function: str, result: int) -> int:
        value = int(result)
        if value < 0:
            raise HhsDriverError(function, value)
        return value

    def _device_info(self, device: int) -> tuple[DeviceInfo, int]:
        info = DeviceInfo()
        result = -1
        for attempt in range(3):
            result = int(self.read_device_info(device, ctypes.byref(info)))
            if result >= 0:
                break
            if attempt < 2:
                time.sleep(0.05)
        return info, result

    def scan(self) -> list[dict[str, Any]]:
        count = self.checked("CAN_ScanDevice", self.scan_device())
        devices: list[dict[str, Any]] = []
        for device in range(count):
            info, info_result = self._device_info(device)
            ports = (
                [(device,)] if _WINDOWS
                else [(device, channel) for channel in range(_LINUX_CHANNEL_SLOTS)]
            )
            for port in ports:
                channel_type = int(self.channel_type(*port))
                if channel_type < 0:
                    continue
                entry = {
                    "interface": "hhs",
                    "channel": channel_label(port),
                    "type": CHANNEL_TYPES.get(channel_type, str(channel_type)),
                    "name": _decode_field(info.hardware_type) or "HHS CAN",
                    "serial_number": _decode_field(info.serial_number),
                    "hardware_version": _decode_field(info.hardware_version),
                    "firmware_version": _decode_field(info.firmware_version),
                    "manufacture_date": _decode_field(info.manufacture_date),
                    "fd_capable": channel_type == 1,
                    "device_type": channel_type,
                }
                if info_result < 0:
                    entry["info_error"] = f"CAN_ReadDevInfo returned {info_result}"
                devices.append(entry)
        return devices


class _TimestampNormalizer:
    def __init__(self) -> None:
        self._last_raw: int | None = None
        self._wraps = 0
        self._offset: float | None = None

    def convert(self, raw_microseconds: int) -> float:
        if self._last_raw is not None:
            if raw_microseconds < self._last_raw and self._last_raw - raw_microseconds > 0x80000000:
                self._wraps += 1
        self._last_raw = raw_microseconds
        unwrapped = raw_microseconds + (self._wraps * 0x100000000)
        seconds = unwrapped / 1_000_000.0
        if self._offset is None:
            self._offset = time.time() - seconds
        return self._offset + seconds


class HhsBus(BusABC):
    def __init__(
        self,
        channel: int | str,
        fd: bool = False,
        bitrate: int = 500_000,
        data_bitrate: int = 2_000_000,
        receive_own_messages: bool = False,
        can_filters: CanFilters | None = None,
        retry_when_send_fail: bool = True,
        auto_reconnect: bool = True,
        only_listen_mode: bool = False,
        termination: bool = False,
        dll_path: str | None = None,
        **kwargs: Any,
    ) -> None:
        try:
            self._port = parse_channel(channel)
        except ValueError as exc:
            raise CanInitializationError(str(exc)) from exc
        if bitrate <= 0 or data_bitrate <= 0:
            raise CanInitializationError("CAN bitrates must be positive integers.")

        self.channel = channel_label(self._port)
        self.fd = bool(fd)
        self.receive_own_messages = bool(receive_own_messages)
        self.timing: dict[str, Any] = {}
        self._driver = HhsLibrary(dll_path)
        self._open = False
        self._receive_queue: deque[Message] = deque()
        self._receive_buffer = (CanFdMessage * 256)()
        self._timestamp = _TimestampNormalizer()
        self._claim = _claim(self._driver.library, self._port)

        function = "CAN_ScanDevice"
        try:
            # The library only knows indices and channel types after a scan.
            self._driver.checked(function, self._driver.scan_device())
            function = "CAN_OpenDevice"
            self._driver.checked(function, self._driver.open_device(*self._port))
            self._open = True
            function = "CANFD_Init"
            flags = int(bool(termination)) | (int(bool(auto_reconnect)) << 1)
            flags |= int(bool(retry_when_send_fail)) << 2
            configuration = CanFdConfig(
                nominal_baudrate=bitrate,
                data_baudrate=data_bitrate,
                config=flags,
                model=2 if only_listen_mode else 0,
                can_type=1 if self.fd else 0,
            )
            self._driver.checked(
                function,
                self._driver.initialize(*self._port, ctypes.byref(configuration)),
            )
            self.timing = _timing(configuration, self.fd)
            function = "BusABC.__init__"
            self.channel_info = f"HHS CAN channel {self.channel}"
            self._can_protocol = CanProtocol.CAN_FD if self.fd else CanProtocol.CAN_20
            super().__init__(channel=self.channel, can_filters=can_filters, **kwargs)
        except BaseException as exc:
            cleanup_error = None
            if self._open:
                try:
                    self._close_device()
                except Exception as close_exc:
                    cleanup_error = str(close_exc)
            else:
                _release(self._claim)
            if not isinstance(exc, Exception):
                if cleanup_error:
                    LOG.error("HHS channel %s cleanup failed: %s", self.channel, cleanup_error)
                raise
            code = "hhs_init_failed" if function == "CANFD_Init" else "hhs_open_failed"
            hint = _open_hint() if code == "hhs_open_failed" else ""
            message = f"HHS channel {self.channel}: {exc}.{hint}"
            if cleanup_error:
                message += f" Cleanup failed: {cleanup_error}."
            raise HhsSetupError(
                code, function, message,
                exc.result if isinstance(exc, HhsDriverError) else None, cleanup_error,
            ) from exc

    def _check_open(self) -> None:
        if not self._open:
            raise CanOperationError("Cannot operate on a closed HHS CAN channel.")

    def bus_status(self) -> dict[str, Any]:
        """Latest adapter-reported bus state, last error code, and error counters."""
        self._check_open()
        status = CanStatus()
        self._driver.checked(
            "CAN_GetStatus", self._driver.get_status(*self._port, ctypes.byref(status))
        )
        return describe_status(status)

    def send(self, msg: Message, timeout: float | None = None) -> None:
        self._check_open()
        frame = CanFdMessage()
        self._encode_frame(frame, msg)
        self._send_frames(ctypes.byref(frame), 1, _native_timeout(timeout), 0)

    def send_many(self, messages: Iterable[Message], timeout: float | None = None) -> int:
        """Send up to 64 same-format frames per driver call, in the calling thread."""
        self._check_open()
        timeout_ms = _native_timeout(timeout)
        buffer = None
        sent = 0
        for _, group in groupby(messages, attrgetter("is_fd")):
            if buffer is None:
                buffer = (CanFdMessage * _TX_BATCH_SIZE)()
            count = 0
            for message in group:
                frame = buffer[count]
                ctypes.memset(ctypes.addressof(frame), 0, ctypes.sizeof(frame))
                self._encode_frame(frame, message)
                count += 1
                if count == len(buffer):
                    sent += self._send_frames(buffer, count, timeout_ms, sent)
                    count = 0
            if count:
                sent += self._send_frames(buffer, count, timeout_ms, sent)
        return sent

    def _encode_frame(self, frame: CanFdMessage, msg: Message) -> None:
        if msg.is_fd and not self.fd:
            raise CanOperationError("Cannot send a CAN-FD frame on a classic CAN HHS bus.")

        size = len(msg.data)
        if size > len(frame.data):
            raise CanOperationError("HHS frame payload exceeds 64 bytes.")
        frame.arbitration_id = msg.arbitration_id
        frame.frame_type = (
            (int(bool(msg.is_fd)) << 2)
            | (int(bool(msg.bitrate_switch)) << 3)
            | (int(bool(msg.error_state_indicator)) << 4)
            | (int(self.receive_own_messages) << 6)
        )
        frame.dlc = len2dlc(msg.dlc)
        frame.extended = int(bool(msg.is_extended_id))
        frame.remote = int(bool(msg.is_remote_frame))
        if size:
            frame.data[:size] = msg.data

    def _send_frames(self, frames: Any, count: int, timeout_ms: int, confirmed: int) -> int:
        result = self._driver.transmit(*self._port, frames, count, timeout_ms)
        if result != count:
            raise HhsTransmitError(count, result, confirmed)
        return count

    def _convert_frame(self, frame: CanFdMessage) -> Message | None:
        if frame.frame_type & 0b10:
            LOG.warning("HHS reported a failed transmit echo for ID 0x%X", frame.arbitration_id)
            return None
        length = dlc2len(frame.dlc)
        data = bytes(frame.data[:length]) if not frame.remote else b""
        return Message(
            timestamp=self._timestamp.convert(frame.timestamp_us),
            arbitration_id=frame.arbitration_id,
            is_extended_id=bool(frame.extended),
            is_remote_frame=bool(frame.remote),
            is_error_frame=bool(frame.error_status),
            is_fd=bool(frame.frame_type & 0b100),
            bitrate_switch=bool(frame.frame_type & 0b1000),
            error_state_indicator=bool(frame.frame_type & 0b10000),
            is_rx=not bool(frame.frame_type & 0b1),
            channel=self.channel,
            dlc=length,
            data=data,
        )

    def _recv_internal(self, timeout: float | None) -> tuple[Message | None, bool]:
        self._check_open()
        if self._receive_queue:
            return self._receive_queue.popleft(), False
        try:
            count = self._driver.checked(
                "CANFD_Receive",
                self._driver.receive(
                    *self._port,
                    self._receive_buffer,
                    len(self._receive_buffer),
                    _native_timeout(timeout),
                ),
            )
        except HhsDriverError as exc:
            raise CanOperationError(str(exc), error_code=exc.result) from exc

        for index in range(min(count, len(self._receive_buffer))):
            message = self._convert_frame(self._receive_buffer[index])
            if message is not None:
                self._receive_queue.append(message)
        return (self._receive_queue.popleft(), False) if self._receive_queue else (None, False)

    def shutdown(self) -> None:
        try:
            super().shutdown()
        finally:
            if self._open:
                try:
                    self._close_device()
                except HhsDriverError as exc:
                    raise CanOperationError(
                        f"HHS channel {self.channel}: {exc}", error_code=exc.result
                    ) from exc

    def _close_device(self) -> None:
        try:
            self._driver.checked("CAN_CloseDevice", self._driver.close_device(*self._port))
        finally:
            self._open = False
            _release(self._claim)

    @staticmethod
    def _detect_available_configs() -> list[dict[str, Any]]:
        try:
            return HhsLibrary().scan()
        except Exception as exc:
            LOG.debug("HHS device detection failed: %s", exc)
            return []


class HhsLin:
    """One open HHS LIN channel; ``mode`` is ``master``, ``slave`` or ``mixed``."""

    def __init__(
        self,
        channel: int | str,
        *,
        bitrate: int = 19_200,
        mode: str = "slave",
        power: bool = False,
        dll_path: str | None = None,
    ) -> None:
        try:
            self._port = parse_channel(channel)
        except ValueError as exc:
            raise CanInitializationError(str(exc)) from exc
        if bitrate <= 0:
            raise CanInitializationError("LIN bitrate must be a positive integer.")
        if mode not in LIN_MODES:
            raise CanInitializationError(f"LIN mode must be one of {', '.join(LIN_MODES)}.")
        self.channel = channel_label(self._port)
        self._driver = HhsLibrary(dll_path)
        self._open = False
        self._buffer = (LinMessage * _LIN_RX_BATCH)()
        self._timestamp = _TimestampNormalizer()
        self._claim = _claim(self._driver.library, self._port)

        function = "CAN_ScanDevice"
        try:
            self._driver.checked(function, self._driver.scan_device())
            function = "LIN_OpenDevice"
            config = LinConfig(baudrate=bitrate, mode=LIN_MODES[mode], power=int(bool(power)))
            self._driver.checked(function, self._driver.lin_open(*self._port, config))
        except BaseException as exc:
            _release(self._claim)
            if not isinstance(exc, HhsDriverError):
                raise
            raise HhsSetupError(
                "hhs_open_failed", function,
                f"HHS LIN channel {self.channel}: {exc}.{_open_hint()}", exc.result,
            ) from exc
        self._open = True

    def __enter__(self) -> HhsLin:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def _check_open(self) -> None:
        if not self._open:
            raise CanOperationError("Cannot operate on a closed HHS LIN channel.")

    def send(
        self,
        lin_id: int,
        data: bytes = b"",
        *,
        enhanced: bool = True,
        header_only: bool = False,
        timeout: float | None = 1.0,
    ) -> None:
        """Master transmit: header plus ``data``, or only the header to poll a slave."""
        self._check_open()
        check_lin_frame(lin_id, data)
        frame = LinMessage(
            lin_id=lin_id,
            length=len(data),
            checksum_type=2 if enhanced else 1,
            frame_type=0 if header_only else 1,
        )
        frame.data[: len(data)] = data
        result = self._driver.lin_transmit(
            *self._port, ctypes.byref(frame), 1, _native_timeout(timeout)
        )
        if result != 1:
            raise HhsTransmitError(1, result, 0, "LIN_Transmit")

    def set_slave_responses(
        self, responses: list[tuple[int, bytes]], *, enhanced: bool = True
    ) -> None:
        """Replace the whole slave response table; an empty list clears it."""
        self._check_open()
        if len(responses) > _LIN_SLAVE_LIMIT:
            raise ValueError(f"At most {_LIN_SLAVE_LIMIT} LIN slave responses are supported.")
        table = (LinSlaveMessage * max(len(responses), 1))()
        for slot, (lin_id, data) in zip(table, responses, strict=False):
            check_lin_frame(lin_id, data)
            slot.lin_id = lin_id
            slot.length = len(data)
            slot.checksum_type = 2 if enhanced else 1
            slot.data[: len(data)] = data
        try:
            self._driver.checked(
                "LIN_SetSlaveMsgs", self._driver.lin_set_slave(*self._port, table, len(responses))
            )
        except HhsDriverError as exc:
            raise CanOperationError(str(exc), error_code=exc.result) from exc

    def receive(self, timeout: float | None = 1.0) -> list[LinFrame]:
        """Frames seen on the bus; returns as soon as any arrive, empty on timeout."""
        self._check_open()
        try:
            count = self._driver.checked(
                "LIN_Receive",
                self._driver.lin_receive(
                    *self._port, self._buffer, len(self._buffer), _native_timeout(timeout)
                ),
            )
        except HhsDriverError as exc:
            raise CanOperationError(str(exc), error_code=exc.result) from exc
        frames = []
        for raw in self._buffer[: min(count, len(self._buffer))]:
            frames.append(
                LinFrame(
                    timestamp=self._timestamp.convert(raw.timestamp_us),
                    lin_id=raw.lin_id,
                    data=bytes(raw.data[: min(raw.length, 8)]),
                    checksum=raw.checksum,
                    checksum_type=_LIN_CHECKSUM_TYPES.get(
                        raw.checksum_type, f"code_{raw.checksum_type}"
                    ),
                    is_tx=bool(raw.frame_type),
                )
            )
        return frames

    def close(self) -> None:
        if not self._open:
            return
        try:
            self._driver.checked("LIN_CloseDevice", self._driver.lin_close(*self._port))
        finally:
            self._open = False
            _release(self._claim)


def diagnose_hhs(path: str | None = None) -> dict[str, Any]:
    resolved = resolve_library_path(path)
    result: dict[str, Any] = {
        "path": str(resolved),
        "platform": platform.system(),
        "process_architecture": f"{struct.calcsize('P') * 8}-bit",
        "exists": Path(resolved).exists() if isinstance(resolved, Path) else None,
        "loadable": False,
        "devices": [],
    }
    if isinstance(resolved, Path) and resolved.exists():
        if _WINDOWS:
            result["library_architecture"] = _pe_architecture(resolved)
        try:
            result["sha256"] = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except OSError:
            pass
    try:
        driver = HhsLibrary(path)
        result["loadable"] = True
        result["devices"] = driver.scan()
    except Exception as exc:
        result["error"] = str(exc)
    return result
