from __future__ import annotations

import math
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from .bus import load_connection, open_bus, select_channel, transmit_messages
from .errors import ToolError
from .frames import (
    FULL_MASK,
    match_data,
    outgoing_message,
    parse_can_id,
    parse_data_pattern,
    parse_mask,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from can import BusABC, Message


def _validate_timeout(timeout: float) -> None:
    if not math.isfinite(timeout) or timeout < 0:
        raise ToolError("timeout_invalid", "Timeout must be finite and nonnegative.", exit_code=2)


def _expect(
    recv: Callable[[float], Message | None],
    can_id: int,
    mask: int,
    prefix: tuple[int | None, ...],
    timeout: float,
) -> Message | None:
    deadline = time.monotonic() + timeout
    wanted = can_id & mask
    remaining = timeout
    while True:
        message = recv(remaining)
        if message is None:
            return None
        if (
            message.is_rx
            and not message.is_error_frame
            and not message.is_remote_frame
            and message.arbitration_id & mask == wanted
            and match_data(message.data, prefix)
        ):
            return message
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None


class CanSession:
    """Own an already-open bus. Listen-only blocks sends without reconfiguring hardware."""

    def __init__(self, bus: BusABC, *, fd: bool = False, listen_only: bool = True) -> None:
        self._bus = bus
        self._fd = fd
        self._listen_only = listen_only
        self._closed = False

    def __enter__(self) -> CanSession:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._bus.shutdown()

    def _send_message(self, message: Message, timeout: float) -> None:
        if self._listen_only:
            raise ToolError("listen_only", "Cannot send in a listen-only CAN session.")
        self._bus.send(message, timeout=timeout)

    def send(
        self,
        can_id: str | int,
        data: str | bytes = "",
        *,
        classic: bool = False,
        extended: bool | None = None,
        brs: bool = False,
        remote: bool = False,
        dlc: int | None = None,
        timeout: float = 1.0,
    ) -> Message:
        """Send and return the outgoing message."""
        _validate_timeout(timeout)
        message = outgoing_message(
            can_id,
            data,
            bus_fd=self._fd,
            classic=classic,
            extended=extended,
            brs=brs,
            remote=remote,
            dlc=dlc,
        )
        self._send_message(message, timeout)
        return message

    def send_many(self, messages: Iterable[Message], *, timeout: float = 1.0) -> int:
        """Send valid python-can messages in order; return the adapter-reported count."""
        _validate_timeout(timeout)
        if self._listen_only:
            raise ToolError("listen_only", "Cannot send in a listen-only CAN session.")
        return transmit_messages(self._bus, messages, timeout=timeout)

    def recv(self, timeout: float = 1.0) -> Message | None:
        _validate_timeout(timeout)
        return self._bus.recv(timeout=timeout)

    def expect(
        self,
        can_id: str | int,
        *,
        timeout: float = 1.0,
        mask: str | int = FULL_MASK,
        prefix: str = "",
    ) -> Message | None:
        """Receive the first matching data frame, discarding non-matches until timeout."""
        _validate_timeout(timeout)
        return _expect(
            self.recv, parse_can_id(can_id), parse_mask(mask), parse_data_pattern(prefix), timeout
        )


def open_session(
    *,
    interface: str | None = None,
    channel: str | int | None = None,
    bitrate: int | None = None,
    data_bitrate: int | None = None,
    fd: bool | None = None,
    termination: bool | None = None,
    dll: str | Path | None = None,
    config: str | Path | None = None,
    listen_only: bool = True,
    filters: list[dict[str, int | bool]] | None = None,
) -> CanSession:
    """Open a bus without writing config. Only HHS applies listen-only in hardware."""
    overrides = SimpleNamespace(
        interface=interface,
        channel=channel,
        bitrate=bitrate,
        data_bitrate=data_bitrate,
        fd=fd,
        termination=termination,
        dll=dll,
    )
    _, _, connection = load_connection(str(config) if config is not None else None, overrides)
    connection = select_channel(connection)
    bus = open_bus(connection, listen_only=listen_only, filters=filters)
    return CanSession(bus, fd=connection["fd"], listen_only=listen_only)
