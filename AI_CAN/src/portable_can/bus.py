from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import effective_connection, effective_lin_connection, load_config
from .errors import ToolError
from .frames import FULL_MASK
from .paths import resolve_user_path

if TYPE_CHECKING:
    from can import BusABC, Message

    from .backends.hhs import HhsLin


def load_connection(
    config_arg: str | None, overrides: Any
) -> tuple[dict[str, Any], Path, dict[str, Any]]:
    """Resolve the connection: ``overrides`` attributes, then environment, config, defaults."""
    config, path = load_config(config_arg)
    connection = effective_connection(config, overrides)
    if not connection.get("interface") or connection["interface"] == "None":
        raise ToolError("interface_required", "A python-can interface is required.", exit_code=2)
    for key in ("bitrate", "data_bitrate"):
        value = connection.get(key)
        if value is not None and int(value) <= 0:
            raise ToolError("bitrate_invalid", f"{key} must be a positive integer.", exit_code=2)
    return config, path, connection


def load_lin_connection(
    config_arg: str | None, overrides: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    config, _ = load_config(config_arg)
    connection = effective_lin_connection(config, overrides)
    if int(connection["bitrate"]) <= 0:
        raise ToolError("bitrate_invalid", "LIN bitrate must be a positive integer.", exit_code=2)
    return config, connection


def scan_connection(connection: dict[str, Any]) -> list[dict[str, Any]]:
    from .backends import register_hhs_backend

    register_hhs_backend()
    interface = connection["interface"]
    if interface == "hhs":
        from .backends.hhs import HhsLibrary

        try:
            return HhsLibrary(connection.get("dll_path")).scan()
        except Exception as exc:
            raise ToolError("hhs_scan_failed", f"Unable to scan HHS devices: {exc}") from exc

    import can

    try:
        return list(can.detect_available_configs(interfaces=[interface]))
    except Exception as exc:
        raise ToolError(
            "interface_scan_failed",
            f"Unable to scan python-can interface '{interface}': {exc}",
        ) from exc


def select_channel(connection: dict[str, Any], *, lin: bool = False) -> dict[str, Any]:
    """Fill in the only matching CAN (or LIN) channel when none is configured."""
    if connection.get("channel") is not None:
        return connection

    kind = "LIN" if lin else "CAN"
    devices = [
        device for device in scan_connection(connection) if (device.get("type") == "lin") == lin
    ]
    if not devices:
        raise ToolError(
            "no_device",
            f"No {kind} channel was found for interface '{connection['interface']}'.",
        )
    if len(devices) > 1:
        raise ToolError(
            "multiple_devices",
            f"Several {kind} channels were found; select a channel explicitly.",
            details={"candidates": devices},
            exit_code=2,
        )
    return {**connection, "channel": devices[0]["channel"]}


def connection_details(connection: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value for key, value in connection.items() if key != "dll_path" or value is not None
    }


def build_filters(ids: set[int]) -> list[dict[str, Any]] | None:
    """Exact-ID filters that match standard and extended frames with that numeric ID."""
    if not ids:
        return None
    return [{"can_id": arbitration_id, "can_mask": FULL_MASK} for arbitration_id in sorted(ids)]


def _check_hhs_channel(channel: Any) -> None:
    from .backends.hhs import parse_channel

    try:
        parse_channel(channel)
    except ValueError as exc:
        raise ToolError("channel_invalid", str(exc), exit_code=2) from exc


def _setup_error(exc: Any, connection: dict[str, Any]) -> ToolError:
    details = connection_details(connection)
    details["driver_function"] = exc.function
    if exc.error_code is not None:
        details["driver_result"] = exc.error_code
    if exc.cleanup_error is not None:
        details["cleanup_error"] = exc.cleanup_error
    return ToolError(exc.code, str(exc), details=details)


def open_bus(
    connection: dict[str, Any],
    *,
    listen_only: bool = False,
    filters: list[dict[str, Any]] | None = None,
):
    import can

    from .backends import register_hhs_backend
    from .backends.hhs import HhsSetupError

    register_hhs_backend()
    interface = connection["interface"]
    channel: Any = connection.get("channel")
    if interface == "hhs":
        _check_hhs_channel(channel)

    kwargs: dict[str, Any] = {
        "interface": interface,
        "channel": channel,
        "can_filters": filters,
        "ignore_config": True,
    }
    if connection.get("bitrate") is not None:
        kwargs["bitrate"] = int(connection["bitrate"])
    if connection.get("fd"):
        kwargs["fd"] = True
        if connection.get("data_bitrate") is not None:
            kwargs["data_bitrate"] = int(connection["data_bitrate"])
    if connection.get("receive_own_messages"):
        kwargs["receive_own_messages"] = True
    if interface == "hhs":
        kwargs["only_listen_mode"] = listen_only
        kwargs["termination"] = bool(connection.get("termination"))
        if connection.get("dll_path"):
            kwargs["dll_path"] = str(resolve_user_path(connection["dll_path"]))

    try:
        return can.Bus(**kwargs)
    except HhsSetupError as exc:
        raise _setup_error(exc, connection) from exc
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(
            "interface_open_failed",
            f"Unable to open {interface} channel {channel}: {exc}",
            details=connection_details(connection),
        ) from exc


def open_lin(connection: dict[str, Any], *, mode: str, power: bool = False) -> HhsLin:
    from .backends.hhs import HhsLin, HhsSetupError

    _check_hhs_channel(connection["channel"])
    dll_path = connection.get("dll_path")
    try:
        return HhsLin(
            connection["channel"],
            bitrate=int(connection["bitrate"]),
            mode=mode,
            power=power,
            dll_path=str(resolve_user_path(dll_path)) if dll_path else None,
        )
    except HhsSetupError as exc:
        raise _setup_error(exc, connection) from exc
    except Exception as exc:
        raise ToolError(
            "interface_open_failed",
            f"Unable to open HHS LIN channel {connection['channel']}: {exc}",
            details=connection_details(connection),
        ) from exc


def adapter_state(bus: Any) -> dict[str, Any] | None:
    """HHS bit timing actually applied and the adapter's current bus status."""
    from .backends.hhs import HhsBus

    if not isinstance(bus, HhsBus):
        return None
    return {"timing": bus.timing, "bus_status": bus.bus_status()}


def transmit_messages(
    bus: BusABC, messages: Iterable[Message], *, timeout: float, batch: bool = True
) -> int:
    from can import CanError

    from .backends.hhs import HhsBus, HhsTransmitError

    sent = 0
    try:
        if batch and isinstance(bus, HhsBus):
            return bus.send_many(messages, timeout=timeout)
        for message in messages:
            bus.send(message, timeout=timeout)
            sent += 1
    except HhsTransmitError as exc:
        raise ToolError(
            "send_failed",
            str(exc),
            details={
                "sent_before_error": sent + exc.confirmed,
                "driver_result": exc.native_count,
                "requested_in_failed_call": exc.requested,
                "delivery_uncertain": True,
            },
        ) from exc
    except CanError as exc:
        raise ToolError("send_failed", str(exc), details={"sent_before_error": sent}) from exc
    return sent
