from __future__ import annotations

import argparse
import math
import platform
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from . import __version__
from .analysis import FrameStats
from .backends import register_hhs_backend
from .bus import (
    adapter_state,
    build_filters,
    connection_details,
    load_connection,
    load_lin_connection,
    open_bus,
    open_lin,
    scan_connection,
    select_channel,
    transmit_messages,
)
from .config import DEFAULT_CONFIG, load_config, save_config
from .dbc import decode_log, decode_message, decode_raw, list_messages, load_database
from .errors import ToolError
from .frames import (
    FULL_MASK,
    FrameClock,
    data_text,
    format_can_id,
    frame_record,
    match_data,
    message_to_dict,
    outgoing_message,
    parse_can_id,
    parse_data_pattern,
    parse_hex_data,
    parse_id_list,
    parse_integer,
    parse_mask,
)
from .output import result, write_json
from .paths import resolve_tool_path, resolve_user_path, tool_root


def _add_output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="Config file override")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON")


def _add_connection_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--interface", help="python-can backend name")
    parser.add_argument("--channel", help="Backend-specific channel or HHS device index")
    parser.add_argument("--bitrate", type=parse_integer, help="Arbitration bitrate")
    parser.add_argument("--data-bitrate", type=parse_integer, help="CAN-FD data bitrate")
    parser.add_argument(
        "--fd",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable CAN-FD",
    )
    parser.add_argument(
        "--termination",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Switch the adapter's internal 120 ohm terminator (models with an electronic switch)",
    )
    parser.add_argument("--dll", help="HHS library override")


def _add_frame_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("id", help="CAN identifier (decimal or 0x-prefixed hex)")
    parser.add_argument("data", nargs="?", default="", help="Hex payload, e.g. 0102 or '01 02'")
    parser.add_argument("--extended", action="store_true", help="Force a 29-bit identifier")
    parser.add_argument("--classic", action="store_true", help="Send a classic frame on an FD bus")
    parser.add_argument("--remote", action="store_true", help="Send a classic RTR frame")
    parser.add_argument("--bitrate-switch", "--brs", action="store_true", help="Set the FD BRS bit")
    parser.add_argument("--dlc", type=int, help="Requested payload size for RTR, in bytes")


def _add_lin_options(
    parser: argparse.ArgumentParser, *, capture: bool = False, checksum: bool = True
) -> None:
    _add_output_options(parser)
    parser.add_argument(
        "--channel", help="HHS LIN channel: device index (Windows) or DEVICE:CHANNEL (Linux)"
    )
    parser.add_argument("--bitrate", type=parse_integer, help="LIN bitrate; default 19200")
    parser.add_argument(
        "--power", action="store_true", help="Turn on the adapter's 12 V LIN supply, if fitted"
    )
    parser.add_argument("--dll", help="HHS library override")
    if checksum:
        parser.add_argument(
            "--checksum",
            choices=("enhanced", "classic"),
            default="enhanced",
            help="LIN 2.x enhanced (default) or LIN 1.x classic checksum",
        )
    if capture:
        parser.add_argument("--duration", type=float, help="Seconds; 0 means until interrupted")
        parser.add_argument("--count", type=int, default=0, help="Stop after this many frames")
        parser.add_argument("--filter-id", action="append", help="Included IDs, comma-separated")
        parser.add_argument(
            "--max-frames", type=int, default=200, help="Stdout cap; 0 means unlimited"
        )
        parser.add_argument("--output", help="Write filtered frames as UTF-8 JSONL to a new file")


def _load_runtime(args: argparse.Namespace) -> tuple[dict[str, Any], Path, dict[str, Any]]:
    return load_connection(args.config, args)


def _prepare_connection(
    args: argparse.Namespace,
) -> tuple[dict[str, Any], Path, dict[str, Any]]:
    config, path, connection = _load_runtime(args)
    connection = select_channel(connection)
    return config, path, connection


def _emit(args: argparse.Namespace, payload: dict[str, Any], human: str | None = None) -> int:
    if args.json:
        write_json(payload)
    else:
        print(human or payload["summary"])
    return 0 if payload["status"] == "ok" else 1


def _adapter_details(bus) -> dict[str, Any]:
    state = adapter_state(bus)
    return {} if state is None else {"adapter": state}


def _config_show(args: argparse.Namespace) -> int:
    config, path = load_config(args.config)
    payload = result(
        "config",
        f"Loaded config from {path}",
        details={"path": str(path), "exists": path.exists(), "config": config},
    )
    return _emit(args, payload)


def _coerce_saved_channel(value: str | None, interface: str) -> str | int | None:
    if value is None:
        return None
    if value.lower() == "auto":
        return None
    if interface == "hhs":
        from .backends.hhs import channel_label, parse_channel

        try:
            return channel_label(parse_channel(value))
        except ValueError as exc:
            raise ToolError("channel_invalid", f"{exc} Use 'auto' to scan.", exit_code=2) from exc
    return value


def _config_set(args: argparse.Namespace) -> int:
    config, path = load_config(args.config)
    connection = config.setdefault("connection", {})
    interface = args.interface or str(connection.get("interface") or "hhs")
    changed: dict[str, Any] = {}

    for key in (
        "interface", "bitrate", "data_bitrate", "fd", "termination", "receive_own_messages",
    ):
        value = getattr(args, key, None)
        if value is not None:
            connection[key] = value
            changed[key] = value
    if args.channel is not None:
        channel = _coerce_saved_channel(args.channel, interface)
        connection["channel"] = channel
        changed["channel"] = channel
    if args.log_dir is not None:
        config.setdefault("paths", {})["log_dir"] = args.log_dir
        changed["log_dir"] = args.log_dir
    lin = config.setdefault("lin", {})
    if args.lin_channel is not None:
        channel = _coerce_saved_channel(args.lin_channel, "hhs")
        lin["channel"] = channel
        changed["lin_channel"] = channel
    if args.lin_bitrate is not None:
        lin["bitrate"] = args.lin_bitrate
        changed["lin_bitrate"] = args.lin_bitrate

    if not changed:
        raise ToolError("config_no_changes", "No config values were supplied.", exit_code=2)
    save_config(config, path)
    payload = result(
        "config",
        f"Updated config at {path}",
        details={"path": str(path), "changed": changed, "config": config},
    )
    return _emit(args, payload)


def _config_reset(args: argparse.Namespace) -> int:
    _, path = load_config(args.config)
    config = {
        section: dict(values) if isinstance(values, dict) else values
        for section, values in DEFAULT_CONFIG.items()
    }
    save_config(config, path)
    payload = result(
        "config",
        f"Reset config at {path}",
        details={"path": str(path), "config": config},
    )
    return _emit(args, payload)


def _doctor(args: argparse.Namespace) -> int:
    import importlib.metadata

    from .backends.hhs import diagnose_hhs

    config, path, connection = _load_runtime(args)
    register_hhs_backend()
    packages: dict[str, str | None] = {"portable-can-tool": __version__}
    for package in ("python-can", "cantools"):
        try:
            packages[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            packages[package] = None

    import can.interfaces

    details: dict[str, Any] = {
        "tool_root": str(tool_root()),
        "config_path": str(path),
        "config_exists": path.exists(),
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "architecture": platform.architecture()[0],
        "packages": packages,
        "hhs_backend_registered": "hhs" in can.interfaces.VALID_INTERFACES
        or "hhs" in can.interfaces.BACKENDS,
        "effective_connection": connection_details(connection),
    }

    error: dict[str, Any] | None = None
    if connection["interface"] == "hhs":
        hhs = diagnose_hhs(connection.get("dll_path"))
        details["hhs"] = hhs
        if hhs.get("error"):
            error = {
                "code": "hhs_scan_failed" if hhs["loadable"] else "hhs_library_load_failed",
                "message": hhs.get("error", "The HHS library could not be loaded."),
            }

    missing = [
        name for name, version in packages.items() if name != "portable-can-tool" and not version
    ]
    if missing and error is None:
        error = {
            "code": "dependency_missing",
            "message": f"Missing Python dependencies: {', '.join(missing)}",
        }

    if error:
        payload = result(
            "doctor", "CAN tool diagnostics found a blocking problem.", details=details, error=error
        )
        return _emit(args, payload)

    device_count = len(details.get("hhs", {}).get("devices", []))
    summary = "CAN tool is ready."
    if connection["interface"] == "hhs" and device_count == 0:
        summary = "CAN tool is installed, but no HHS device was detected."
    payload = result("doctor", summary, details=details)
    return _emit(args, payload)


def _scan(args: argparse.Namespace) -> int:
    _, path, connection = _load_runtime(args)
    devices = scan_connection(connection)
    selected = devices[0] if len(devices) == 1 else None
    if not devices:
        raise ToolError(
            "no_device",
            f"No device was found for interface '{connection['interface']}'.",
            details={"interface": connection["interface"]},
        )
    summary = f"Found {len(devices)} CAN device configuration(s)."
    payload = result(
        "scan",
        summary,
        details={
            "interface": connection["interface"],
            "devices": devices,
            "selected": selected,
            "need_selection": len(devices) > 1,
            "config_path": str(path),
        },
    )
    return _emit(args, payload)


def _load_optional_database(path: str | None):
    if not path:
        return None, None
    return load_database(path)


def _frame_text(payload: dict[str, Any]) -> str:
    flags = []
    if payload["extended"]:
        flags.append("EXT")
    if payload["fd"]:
        flags.append("FD")
    if payload["remote"]:
        flags.append("RTR")
    suffix = f" {'/'.join(flags)}" if flags else ""
    line = (
        f"[{payload['timestamp']:.6f}] {payload['id_hex']} "
        f"[{payload['dlc']}] {payload['data']}{suffix}"
    )
    decoded = payload.get("decoded")
    if decoded:
        line += f" {decoded.get('message')}: {decoded.get('signals')}"
    if payload.get("decode_error"):
        line += f" decode_error={payload['decode_error']}"
    return line


def _monitor(args: argparse.Namespace) -> int:
    from .recorder import FrameRecorder

    config, _, connection = _load_runtime(args)
    include_ids = parse_id_list(args.filter_id)
    exclude_ids = parse_id_list(args.exclude_id)
    database, database_path = _load_optional_database(args.dbc)
    duration = args.duration
    if duration is None:
        duration = float(config["defaults"].get("monitor_duration", 5.0))
    if not math.isfinite(duration) or duration < 0 or args.count < 0 or args.max_frames < 0:
        raise ToolError(
            "limit_invalid", "Duration and frame limits must be finite and nonnegative.", exit_code=2
        )
    output = resolve_user_path(args.output) if args.output else None
    if output is not None and output.suffix.lower() != ".jsonl":
        raise ToolError("logger_format_invalid", "Monitor output must end in .jsonl.", exit_code=2)

    decoded_count = 0

    def record(message):
        nonlocal decoded_count
        decoded, error = decode_message(database, message) if database is not None else (None, None)
        if decoded is not None:
            decoded_count += 1
        t = clock.relative(message)
        if args.verbose or (output is None and not args.json):
            return message_to_dict(message, t=t, decoded=decoded, decode_error=error)
        return {"event": "frame", **frame_record(message, t, decoded=decoded, decode_error=error)}

    connection = select_channel(connection)
    received = printed = unchanged = 0
    last = {}
    recorder = None
    with open_bus(connection, listen_only=not args.active, filters=build_filters(include_ids)) as bus:
        clock = FrameClock()
        start = time.monotonic()
        try:
            if output is not None:
                recorder = FrameRecorder(output, record)
            while not args.count or received < args.count:
                remaining = duration - (time.monotonic() - start) if duration else 0.5
                if remaining <= 0:
                    break
                message = bus.recv(timeout=min(remaining, 0.5))
                if message is None or message.arbitration_id in exclude_ids:
                    continue
                received += 1
                if recorder is not None:
                    recorder.write(message)
                    continue
                if args.changes_only:
                    key = (message.arbitration_id, message.is_extended_id, message.is_rx)
                    state = (
                        bytes(message.data), message.dlc, message.is_fd, message.bitrate_switch,
                        message.is_remote_frame, message.is_error_frame, message.error_state_indicator,
                    )
                    if last.get(key) == state:
                        unchanged += 1
                        continue
                    last[key] = state
                if args.max_frames and printed >= args.max_frames:
                    continue
                payload = record(message)
                if args.json:
                    write_json(payload)
                else:
                    print(_frame_text(payload))
                printed += 1
        except KeyboardInterrupt:
            pass
        finally:
            if recorder is not None:
                recorder.close()
        adapter = _adapter_details(bus)

    elapsed = time.monotonic() - start
    summary = result(
        "monitor",
        f"Received {received} frame(s) in {elapsed:.3f} seconds.",
        details={
            "frames": received,
            "printed": printed,
            "unchanged": unchanged,
            "truncated": output is None and received > printed + unchanged,
            "file": str(output) if output is not None else None,
            "decoded_frames": decoded_count,
            "duration_sec": round(elapsed, 3),
            "dbc": str(database_path) if database_path else None,
            "connection": connection_details(connection),
            **adapter,
        },
    )
    if args.json:
        summary["event"] = "summary"
    return _emit(args, summary)


def _build_outgoing_message(args: argparse.Namespace, connection: dict[str, Any]):
    return outgoing_message(
        args.id,
        args.data,
        bus_fd=connection["fd"],
        extended=True if args.extended else None,
        classic=args.classic,
        brs=args.bitrate_switch,
        remote=args.remote,
        dlc=args.dlc,
    )


def _send(args: argparse.Namespace) -> int:
    _, _, connection = _load_runtime(args)
    if (
        args.repeat < 1
        or not math.isfinite(args.interval) or args.interval < 0
        or not math.isfinite(args.timeout) or args.timeout < 0
    ):
        raise ToolError(
            "send_options_invalid", "Repeat, interval, and timeout are invalid.", exit_code=2
        )
    message = _build_outgoing_message(args, connection)
    frame = message_to_dict(message)
    if args.dry_run:
        payload = result(
            "send",
            "Validated the frame without transmitting it.",
            details={"dry_run": True, "frame": frame, "connection": connection_details(connection)},
        )
        return _emit(args, payload)

    connection = select_channel(connection)
    bus = open_bus(connection, listen_only=False)
    start = time.monotonic()
    try:
        sent = _transmit(bus, message, args.timeout, repeat=args.repeat, interval=args.interval)
        adapter = _adapter_details(bus)
    finally:
        bus.shutdown()
    elapsed = time.monotonic() - start
    payload = result(
        "send",
        f"Sent {sent} CAN frame(s).",
        details={
            "sent": sent,
            "duration_sec": round(elapsed, 3),
            "frame": frame,
            "connection": connection_details(connection),
            **adapter,
        },
    )
    return _emit(args, payload)


def _transmit(
    bus, message, timeout: float, *, repeat: int = 1, interval: float = 0.0
) -> int:
    def frames():
        for index in range(repeat):
            if index and interval:
                time.sleep(interval)
            yield message

    try:
        return transmit_messages(bus, frames(), timeout=timeout, batch=repeat > 1 and not interval)
    except ToolError as exc:
        exc.details["frame"] = message_to_dict(message)
        exc.details.update(_adapter_details(bus))
        raise


def _request(args: argparse.Namespace) -> int:
    _, _, connection = _load_runtime(args)
    if (
        not math.isfinite(args.wait) or args.wait <= 0
        or not math.isfinite(args.timeout) or args.timeout < 0
    ):
        raise ToolError(
            "request_options_invalid",
            "Wait must be positive and timeout cannot be negative.",
            exit_code=2,
        )
    request_message = _build_outgoing_message(args, connection)
    response_id = parse_can_id(args.response_id)
    response_mask = parse_mask(args.response_mask) if args.response_mask is not None else FULL_MASK
    prefix = parse_data_pattern(args.match_data_prefix)
    response_filter = [{"can_id": response_id, "can_mask": response_mask}]
    database, database_path = _load_optional_database(args.dbc)

    connection = select_channel(connection)
    bus = open_bus(connection, listen_only=False, filters=response_filter)
    start = time.monotonic()
    response = None
    try:
        _transmit(bus, request_message, args.timeout)
        deadline = time.monotonic() + args.wait
        while time.monotonic() < deadline:
            message = bus.recv(timeout=max(0.0, deadline - time.monotonic()))
            if message is None:
                break
            if not message.is_rx or message.is_remote_frame or message.is_error_frame:
                continue
            if (message.arbitration_id & response_mask) != (response_id & response_mask):
                continue
            if prefix and not match_data(message.data, prefix):
                continue
            response = message
            break
        adapter = _adapter_details(bus)
    finally:
        bus.shutdown()

    sent_frame = message_to_dict(request_message)
    if response is None:
        raise ToolError(
            "response_timeout",
            f"No matching response was received within {args.wait} seconds.",
            details={
                "request": sent_frame,
                "response_id": response_id,
                "response_mask": response_mask,
                "connection": connection_details(connection),
                **adapter,
            },
        )

    decoded = None
    decode_error = None
    if database is not None:
        decoded, decode_error = decode_message(database, response)
    response_frame = message_to_dict(response, decoded=decoded)
    if decode_error:
        response_frame["decode_error"] = decode_error
    payload = result(
        "request",
        f"Received a matching response in {time.monotonic() - start:.3f} seconds.",
        details={
            "request": sent_frame,
            "response": response_frame,
            "dbc": str(database_path) if database_path else None,
            "connection": connection_details(connection),
            **adapter,
        },
    )
    return _emit(args, payload)


def _log(args: argparse.Namespace) -> int:
    import can

    config, _, connection = _prepare_connection(args)
    include_ids = parse_id_list(args.filter_id)
    duration = args.duration
    if duration is None:
        duration = float(config["defaults"].get("monitor_duration", 5.0))
    if not math.isfinite(duration) or duration < 0 or args.count < 0:
        raise ToolError("limit_invalid", "Duration and count cannot be negative.", exit_code=2)

    if args.output:
        output_path = resolve_user_path(args.output)
    else:
        log_dir = resolve_tool_path(config.get("paths", {}).get("log_dir", "logs"))
        output_path = log_dir / time.strftime("can-%Y%m%d-%H%M%S.asc")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    bus = open_bus(connection, listen_only=not args.active, filters=build_filters(include_ids))
    try:
        logger = can.Logger(str(output_path))
    except Exception as exc:
        bus.shutdown()
        raise ToolError("logger_init_failed", f"Unable to create log file: {exc}") from exc

    start = time.monotonic()
    count = 0
    try:
        while True:
            elapsed = time.monotonic() - start
            if duration > 0 and elapsed >= duration:
                break
            if args.count and count >= args.count:
                break
            remaining = duration - elapsed if duration > 0 else 0.5
            message = bus.recv(timeout=max(0.0, min(remaining, 0.5)))
            if message is None:
                continue
            logger.on_message_received(message)
            count += 1
    except KeyboardInterrupt:
        pass
    finally:
        adapter = _adapter_details(bus)
        logger.stop()
        bus.shutdown()

    elapsed = time.monotonic() - start
    payload = result(
        "log",
        f"Recorded {count} frame(s) to {output_path}.",
        details={
            "file": str(output_path),
            "frames": count,
            "duration_sec": round(elapsed, 3),
            "connection": connection_details(connection),
            **adapter,
        },
    )
    return _emit(args, payload)


def _stats(args: argparse.Namespace) -> int:
    config, _, connection = _prepare_connection(args)
    duration = args.duration
    if duration is None:
        duration = float(config["defaults"].get("stats_duration", 5.0))
    if not math.isfinite(duration) or duration <= 0 or args.top <= 0:
        raise ToolError("stats_options_invalid", "Duration and top must be positive.", exit_code=2)
    watched = parse_id_list(args.watch)
    include_ids = parse_id_list(args.filter_id)
    stats = FrameStats(int(connection["bitrate"]), connection.get("data_bitrate"))
    bus = open_bus(connection, listen_only=not args.active, filters=build_filters(include_ids))
    start = time.monotonic()
    try:
        while time.monotonic() - start < duration:
            remaining = duration - (time.monotonic() - start)
            message = bus.recv(timeout=max(0.0, min(remaining, 0.5)))
            if message is not None:
                stats.add(message)
    except KeyboardInterrupt:
        pass
    finally:
        adapter = _adapter_details(bus)
        bus.shutdown()
    elapsed = time.monotonic() - start
    details = stats.summary(elapsed, top=args.top, watched=watched)
    details["connection"] = connection_details(connection)
    details.update(adapter)
    payload = result(
        "stats",
        (
            f"Observed {details['total_frames']} frame(s), {details['unique_ids']} ID(s), "
            f"estimated load {details['bus_load_percent']:.3f} percent."
        ),
        details=details,
    )
    return _emit(args, payload)


# Ordered by how common they are, so typical buses are found in the first few tries.
_DETECT_NOMINAL = (500_000, 1_000_000, 250_000, 125_000, 800_000, 100_000, 50_000)
_DETECT_DATA = (2_000_000, 5_000_000, 4_000_000, 8_000_000, 1_000_000)


def _listen_sample(
    connection: dict[str, Any], nominal: int, data: int, window: float
) -> dict[str, Any]:
    """Frames heard in hardware listen-only mode at one bitrate pair."""
    attempt = {
        **connection, "bitrate": nominal, "data_bitrate": data, "fd": True, "termination": False,
    }
    sample: dict[str, Any] = {"frames": 0, "fd": False, "brs": False, "ids": set()}
    with open_bus(attempt, listen_only=True) as bus:
        deadline = time.monotonic() + window
        while (remaining := deadline - time.monotonic()) > 0:
            message = bus.recv(timeout=remaining)
            if message is None or message.is_error_frame:
                continue
            sample["frames"] += 1
            sample["fd"] |= bool(message.is_fd)
            sample["brs"] |= bool(message.bitrate_switch)
            sample["ids"].add(format_can_id(message.arbitration_id, message.is_extended_id))
    return sample


def _detect_channel(connection: dict[str, Any], window: float) -> dict[str, Any]:
    """Try nominal rates in order; at each, try data rates until a bit-rate-switched frame
    decodes."""
    tries = 0
    for nominal in _DETECT_NOMINAL:
        heard = None
        for data in (rate for rate in _DETECT_DATA if rate >= nominal):
            tries += 1
            sample = _listen_sample(connection, nominal, data, window)
            if sample["brs"]:
                heard, data_bitrate = sample, data
                break
            if sample["frames"] and heard is None:
                heard, data_bitrate = sample, None
        if heard is not None:
            return {
                "channel": connection["channel"],
                "found": True,
                "bitrate": nominal,
                "data_bitrate": data_bitrate,
                "fd": heard["fd"],
                "frames": heard["frames"],
                "ids": sorted(heard["ids"])[:20],
                "tries": tries,
            }
    return {"channel": connection["channel"], "found": False, "tries": tries}


def _detect(args: argparse.Namespace) -> int:
    _, _, connection = _load_runtime(args)
    if connection["interface"] != "hhs":
        raise ToolError("detect_unsupported", "detect needs the hhs interface.", exit_code=2)
    if not math.isfinite(args.window) or args.window <= 0:
        raise ToolError("detect_options_invalid", "Window must be positive.", exit_code=2)
    if connection.get("channel") is not None:
        from .backends.hhs import channel_label, parse_channel

        try:
            channels = [channel_label(parse_channel(connection["channel"]))]
        except ValueError as exc:
            raise ToolError("channel_invalid", str(exc), exit_code=2) from exc
    else:
        channels = [
            device["channel"]
            for device in scan_connection(connection)
            if device.get("type") != "lin"
        ]
        if not channels:
            raise ToolError("no_device", "No CAN channel was found for interface 'hhs'.")

    results = []
    for channel in channels:
        try:
            results.append(_detect_channel({**connection, "channel": channel}, args.window))
        except ToolError as exc:
            results.append(
                {"channel": channel, "found": False,
                 "error": {"code": exc.code, "message": exc.message}}
            )
    found = [entry for entry in results if entry["found"]]
    if not found:
        raise ToolError(
            "no_traffic",
            "No frames were heard at the common bitrates; the bus may be silent, held by "
            "another program, or use another bitrate.",
            details={"channels": results},
        )
    best = max(found, key=lambda entry: entry["frames"])
    suggested = {key: best[key] for key in ("channel", "bitrate", "data_bitrate", "fd")}
    heard = "; ".join(
        f"channel {entry['channel']} at {entry['bitrate']}"
        + (f"/{entry['data_bitrate']}" if entry["data_bitrate"] else "")
        + (" FD" if entry["fd"] else "")
        for entry in found
    )
    payload = result(
        "detect",
        f"Heard traffic on {heard}.",
        details={"channels": results, "suggested": suggested},
    )
    return _emit(args, payload)


def _decode(args: argparse.Namespace) -> int:
    database, database_path = load_database(args.database)
    if args.list:
        messages = list_messages(database, args.signal)
        payload = result(
            "decode",
            f"Database contains {len(messages)} matching message definition(s).",
            details={"database": str(database_path), "messages": messages},
        )
        return _emit(args, payload)
    if args.id is not None or args.data is not None:
        if args.id is None or args.data is None:
            raise ToolError(
                "decode_arguments_missing", "Both --id and --data are required.", exit_code=2
            )
        arbitration_id = parse_can_id(args.id)
        data = parse_hex_data(args.data)
        decoded = decode_raw(database, arbitration_id, data)
        payload = result(
            "decode",
            f"Decoded {decoded['message']}.",
            details={
                "database": str(database_path),
                "id": arbitration_id,
                "id_hex": f"0x{arbitration_id:X}",
                "data": data.hex().upper(),
                **decoded,
            },
        )
        return _emit(args, payload)
    if args.log:
        decoded = decode_log(
            database,
            args.log,
            signal_filter=args.signal,
            limit=args.limit,
        )
        payload = result(
            "decode",
            f"Decoded {decoded['decoded_count']} frame(s) from the log.",
            details={"database": str(database_path), **decoded},
        )
        return _emit(args, payload)
    raise ToolError(
        "decode_operation_required",
        "Use --list, --id with --data, or --log.",
        exit_code=2,
    )


def _self_test(args: argparse.Namespace) -> int:
    import can

    from .session import CanSession

    channel = f"portable-can-{uuid.uuid4()}"
    with (
        CanSession(can.Bus(interface="virtual", channel=channel, ignore_config=True)) as receiver,
        CanSession(
            can.Bus(interface="virtual", channel=channel, ignore_config=True), listen_only=False
        ) as sender,
    ):
        message = sender.send(0x123, b"\x01\x02\x03", timeout=0.5)
        received = receiver.expect(0x123, timeout=0.5)
    if (
        received is None
        or received.arbitration_id != message.arbitration_id
        or received.data != message.data
    ):
        raise ToolError("self_test_failed", "The virtual CAN loopback test failed.")
    payload = result(
        "self-test",
        "Virtual CAN send and receive succeeded.",
        details={"frame": message_to_dict(received), "channel": channel},
    )
    return _emit(args, payload)


def _run(args: argparse.Namespace) -> int:
    from .scenario import execute_scenario, load_scenario, prepare_scenario
    from .session import CanSession

    _, _, connection = _load_runtime(args)
    steps, transmits = prepare_scenario(load_scenario(args.path), bus_fd=connection["fd"])
    if args.dry_run:
        details = {
            "dry_run": True,
            "step_count": len(steps),
            "transmits": transmits,
            "connection": connection_details(connection),
        }
        return _emit(args, result("run", "Validated scenario without opening a bus.", details=details))
    connection = select_channel(connection)
    bus = open_bus(connection, listen_only=not transmits)
    with CanSession(bus, fd=connection["fd"], listen_only=not transmits) as session:
        try:
            details = execute_scenario(session, steps)
        except ToolError as exc:
            exc.details.update(_adapter_details(bus))
            raise
        details.update(_adapter_details(bus))
    details["connection"] = connection_details(connection)
    return _emit(args, result("run", f"Completed {len(steps)} step(s).", details=details))


def _lin_frame(id_value: str, data_value: str) -> tuple[int, bytes]:
    from .backends.hhs import check_lin_frame

    lin_id = parse_integer(id_value)
    data = parse_hex_data(data_value)
    try:
        check_lin_frame(lin_id, data)
    except ValueError as exc:
        raise ToolError("invalid_lin_frame", str(exc), exit_code=2) from exc
    return lin_id, data


def _lin_response(text: str) -> tuple[int, bytes]:
    lin_id, separator, data = text.partition("=")
    if not separator or not data.strip():
        raise ToolError(
            "invalid_lin_frame",
            f"Slave response '{text}' must be ID=DATA, e.g. 0x10=AABB.",
            exit_code=2,
        )
    return _lin_frame(lin_id, data)


def _lin_record(frame, wall_start: float) -> dict[str, Any]:
    record: dict[str, Any] = {
        "t": round(frame.timestamp - wall_start, 6),
        "id": f"0x{frame.lin_id:02X}",
        "data": data_text(frame.data),
        "checksum": f"0x{frame.checksum:02X}",
        "checksum_type": frame.checksum_type,
    }
    if frame.is_tx:
        record["tx"] = True
    return record


def _lin_info(connection: dict[str, Any], mode: str, power: bool) -> dict[str, Any]:
    return {**connection_details(connection), "mode": mode, "power": power}


def _lin_listen(args: argparse.Namespace) -> int:
    from can import CanOperationError

    from .recorder import FrameRecorder

    config, connection = load_lin_connection(args.config, args)
    responses = [_lin_response(text) for text in getattr(args, "response", None) or []]
    include_ids = parse_id_list(args.filter_id)
    duration = args.duration
    if duration is None:
        duration = float(config["defaults"].get("monitor_duration", 5.0))
    if not math.isfinite(duration) or duration < 0 or args.count < 0 or args.max_frames < 0:
        raise ToolError(
            "limit_invalid",
            "Duration and frame limits must be finite and nonnegative.",
            exit_code=2,
        )
    output = resolve_user_path(args.output) if args.output else None
    if output is not None and output.suffix.lower() != ".jsonl":
        raise ToolError("logger_format_invalid", "LIN output must end in .jsonl.", exit_code=2)

    connection = select_channel(connection, lin=True)
    received = printed = 0
    with open_lin(connection, mode="slave", power=args.power) as lin:
        if responses:
            try:
                lin.set_slave_responses(responses, enhanced=args.checksum == "enhanced")
            except CanOperationError as exc:
                raise ToolError("lin_slave_setup_failed", str(exc)) from exc
        wall_start = time.time()
        start = time.monotonic()
        recorder = None
        try:
            if output is not None:
                recorder = FrameRecorder(
                    output, lambda frame: {"event": "frame", **_lin_record(frame, wall_start)}
                )
            while not args.count or received < args.count:
                remaining = duration - (time.monotonic() - start) if duration else 0.5
                if remaining <= 0:
                    break
                for frame in lin.receive(timeout=min(remaining, 0.5)):
                    if include_ids and frame.lin_id not in include_ids:
                        continue
                    if args.count and received >= args.count:
                        break
                    received += 1
                    if recorder is not None:
                        recorder.write(frame)
                        continue
                    if args.max_frames and printed >= args.max_frames:
                        continue
                    record = {"event": "frame", **_lin_record(frame, wall_start)}
                    if args.json:
                        write_json(record)
                    else:
                        flags = " TX" if record.get("tx") else ""
                        print(
                            f"[{record['t']:.6f}] {record['id']} {record['data']} "
                            f"{record['checksum_type']}{flags}"
                        )
                    printed += 1
        except KeyboardInterrupt:
            pass
        finally:
            if recorder is not None:
                recorder.close()
            if responses:
                lin.set_slave_responses([])

    elapsed = time.monotonic() - start
    details: dict[str, Any] = {
        "frames": received,
        "printed": printed,
        "truncated": output is None and received > printed,
        "file": str(output) if output is not None else None,
        "duration_sec": round(elapsed, 3),
        "connection": _lin_info(connection, "slave", args.power),
    }
    if responses:
        details["responses"] = [
            {"id": f"0x{lin_id:02X}", "data": data_text(data)} for lin_id, data in responses
        ]
    payload = result(
        args.action, f"Received {received} LIN frame(s) in {elapsed:.3f} seconds.", details=details
    )
    if args.json:
        payload["event"] = "summary"
    return _emit(args, payload)


def _lin_send(args: argparse.Namespace) -> int:
    from can import CanOperationError

    _, connection = load_lin_connection(args.config, args)
    lin_id, data = _lin_frame(args.id, args.data)
    if not data:
        raise ToolError(
            "invalid_lin_frame",
            "LIN send needs 1 to 8 data bytes; use 'lin request' to poll a slave.",
            exit_code=2,
        )
    if not math.isfinite(args.timeout) or args.timeout < 0:
        raise ToolError(
            "send_options_invalid", "Timeout must be finite and nonnegative.", exit_code=2
        )
    connection = select_channel(connection, lin=True)
    info = _lin_info(connection, "master", args.power)
    frame = {"id": f"0x{lin_id:02X}", "data": data_text(data), "checksum_type": args.checksum}
    with open_lin(connection, mode="master", power=args.power) as lin:
        try:
            lin.send(lin_id, data, enhanced=args.checksum == "enhanced", timeout=args.timeout)
        except CanOperationError as exc:
            raise ToolError(
                "send_failed",
                str(exc),
                details={"frame": frame, "driver_result": exc.error_code, "connection": info},
            ) from exc
    payload = result(
        "lin-send", "Sent 1 LIN frame.", details={"sent": 1, "frame": frame, "connection": info}
    )
    return _emit(args, payload)


def _lin_request(args: argparse.Namespace) -> int:
    from can import CanOperationError

    _, connection = load_lin_connection(args.config, args)
    lin_id, _ = _lin_frame(args.id, "")
    if (
        not math.isfinite(args.wait) or args.wait <= 0
        or not math.isfinite(args.timeout) or args.timeout < 0
    ):
        raise ToolError(
            "request_options_invalid",
            "Wait must be positive and timeout cannot be negative.",
            exit_code=2,
        )
    connection = select_channel(connection, lin=True)
    info = _lin_info(connection, "master", args.power)
    request = {"id": f"0x{lin_id:02X}"}
    response = None
    headers = 0
    with open_lin(connection, mode="master", power=args.power) as lin:
        wall_start = time.time()
        start = time.monotonic()
        try:
            lin.send(
                lin_id, enhanced=args.checksum == "enhanced", header_only=True, timeout=args.timeout
            )
        except CanOperationError as exc:
            raise ToolError(
                "send_failed",
                str(exc),
                details={"request": request, "driver_result": exc.error_code, "connection": info},
            ) from exc
        deadline = start + args.wait
        while response is None and (remaining := deadline - time.monotonic()) > 0:
            for frame in lin.receive(timeout=remaining):
                if frame.lin_id != lin_id or frame.is_tx:
                    continue
                if frame.checksum_type == "header":
                    headers += 1
                    continue
                response = frame
                break

    if response is None:
        raise ToolError(
            "response_timeout",
            f"No LIN slave answered ID 0x{lin_id:02X} within {args.wait} seconds.",
            details={"request": request, "headers_seen": headers, "connection": info},
        )
    details = {
        "request": request,
        "response": _lin_record(response, wall_start),
        "connection": info,
    }
    if response.checksum_type == "error":
        raise ToolError(
            "lin_checksum_error",
            "The LIN response failed its checksum; check classic versus enhanced checksum.",
            details=details,
        )
    return _emit(
        args,
        result(
            "lin-request",
            f"Received a LIN response in {time.monotonic() - start:.3f} seconds.",
            details=details,
        ),
    )


class _UsageError(Exception):
    def __init__(self, usage: str, message: str) -> None:
        self.usage = usage
        super().__init__(message)


class _JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _UsageError(self.format_usage().strip(), message)


def build_parser(*, json_errors: bool = False) -> argparse.ArgumentParser:
    parser_type = _JsonParser if json_errors else argparse.ArgumentParser
    parser = parser_type(prog="can-tool", description="Portable CAN operations")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    doctor = commands.add_parser("doctor", help="Diagnose runtime, driver, and device readiness")
    _add_output_options(doctor)
    _add_connection_options(doctor)
    doctor.set_defaults(func=_doctor)

    scan = commands.add_parser("scan", help="Scan the configured CAN interface")
    _add_output_options(scan)
    _add_connection_options(scan)
    scan.set_defaults(func=_scan)

    config = commands.add_parser("config", help="Show or update relative configuration")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_show = config_commands.add_parser("show", help="Show effective stored config")
    _add_output_options(config_show)
    config_show.set_defaults(func=_config_show)
    config_set = config_commands.add_parser("set", help="Update stored config")
    _add_output_options(config_set)
    config_set.add_argument("--interface")
    config_set.add_argument("--channel")
    config_set.add_argument("--bitrate", type=parse_integer)
    config_set.add_argument("--data-bitrate", type=parse_integer)
    config_set.add_argument("--fd", action=argparse.BooleanOptionalAction, default=None)
    config_set.add_argument(
        "--receive-own-messages",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    config_set.add_argument("--log-dir")
    config_set.add_argument("--termination", action=argparse.BooleanOptionalAction, default=None)
    config_set.add_argument("--lin-channel")
    config_set.add_argument("--lin-bitrate", type=parse_integer)
    config_set.set_defaults(func=_config_set)
    config_reset = config_commands.add_parser("reset", help="Reset config to portable defaults")
    _add_output_options(config_reset)
    config_reset.set_defaults(func=_config_reset)

    monitor = commands.add_parser("monitor", help="Receive and display CAN frames")
    _add_output_options(monitor)
    _add_connection_options(monitor)
    monitor.add_argument("--duration", type=float, help="Seconds; 0 means until interrupted")
    monitor.add_argument("--count", type=int, default=0, help="Stop after this many frames")
    monitor.add_argument("--filter-id", action="append", help="Included IDs, comma-separated")
    monitor.add_argument("--exclude-id", action="append", help="Excluded IDs, comma-separated")
    monitor.add_argument("--dbc", help="Decode frames with this database")
    monitor.add_argument("--output", help="Write all filtered frames as UTF-8 JSONL to a new file")
    monitor.add_argument("--max-frames", type=int, default=200, help="Stdout cap; 0 means unlimited")
    monitor.add_argument("--changes-only", action="store_true", help="Display only changed frames")
    monitor.add_argument("--verbose", action="store_true", help="Use full frame fields in JSONL")
    monitor.add_argument(
        "--active", action="store_true", help="Participate in ACK instead of listen-only"
    )
    monitor.set_defaults(func=_monitor)

    send = commands.add_parser("send", help="Send an explicitly requested CAN frame")
    _add_output_options(send)
    _add_connection_options(send)
    _add_frame_options(send)
    send.add_argument("--repeat", type=int, default=1)
    send.add_argument("--interval", type=float, default=0.0)
    send.add_argument("--timeout", type=float, default=1.0)
    send.add_argument("--dry-run", action="store_true")
    send.set_defaults(func=_send)

    request = commands.add_parser("request", help="Send one frame and wait for a matching response")
    _add_output_options(request)
    _add_connection_options(request)
    _add_frame_options(request)
    request.add_argument("--response-id", required=True)
    request.add_argument("--response-mask")
    request.add_argument("--match-data-prefix", default="", help="Match hex bytes; ?? is a wildcard")
    request.add_argument("--wait", type=float, default=1.0)
    request.add_argument("--timeout", type=float, default=1.0)
    request.add_argument("--dbc")
    request.set_defaults(func=_request)

    log = commands.add_parser("log", help="Record CAN traffic to a python-can log format")
    _add_output_options(log)
    _add_connection_options(log)
    log.add_argument("--output")
    log.add_argument("--duration", type=float, help="Seconds; 0 means until interrupted")
    log.add_argument("--count", type=int, default=0)
    log.add_argument("--filter-id", action="append")
    log.add_argument(
        "--active", action="store_true", help="Participate in ACK instead of listen-only"
    )
    log.set_defaults(func=_log)

    stats = commands.add_parser(
        "stats", help="Measure frame rates, ID distribution, and estimated load"
    )
    _add_output_options(stats)
    _add_connection_options(stats)
    stats.add_argument("--duration", type=float)
    stats.add_argument("--top", type=int, default=20)
    stats.add_argument("--watch", action="append")
    stats.add_argument("--filter-id", action="append")
    stats.add_argument(
        "--active", action="store_true", help="Participate in ACK instead of listen-only"
    )
    stats.set_defaults(func=_stats)

    detect = commands.add_parser(
        "detect", help="Find the wired channel and its bitrates by listening at common rates"
    )
    _add_output_options(detect)
    detect.add_argument(
        "--channel", help="Channel to check; omitted or 'auto' checks every CAN channel"
    )
    detect.add_argument("--dll", help="HHS library override")
    detect.add_argument(
        "--window", type=float, default=0.5, help="Seconds to listen at each bitrate pair"
    )
    detect.set_defaults(func=_detect)

    decode = commands.add_parser("decode", help="Decode one frame or a log with a CAN database")
    _add_output_options(decode)
    decode.add_argument("database")
    decode.add_argument("--list", action="store_true")
    decode.add_argument("--id")
    decode.add_argument("--data")
    decode.add_argument("--log")
    decode.add_argument("--signal")
    decode.add_argument("--limit", type=int, default=1000)
    decode.set_defaults(func=_decode)

    run = commands.add_parser("run", help="Execute a JSON scenario over one CAN connection")
    _add_output_options(run)
    _add_connection_options(run)
    run.add_argument("path", help="Scenario JSON file, or - for stdin")
    run.add_argument("--dry-run", action="store_true", help="Validate all steps without opening a bus")
    run.set_defaults(func=_run)

    self_test = commands.add_parser("self-test", help="Run a hardware-free virtual CAN test")
    _add_output_options(self_test)
    self_test.set_defaults(func=_self_test)

    lin = commands.add_parser("lin", help="HHS LIN: monitor, simulate a slave, or act as master")
    lin_commands = lin.add_subparsers(dest="lin_command", required=True)

    lin_monitor = lin_commands.add_parser("monitor", help="Receive LIN frames without responding")
    _add_lin_options(lin_monitor, capture=True, checksum=False)
    lin_monitor.set_defaults(func=_lin_listen, action="lin-monitor")

    lin_slave = lin_commands.add_parser(
        "slave", help="Answer LIN headers with fixed responses while receiving"
    )
    _add_lin_options(lin_slave, capture=True)
    lin_slave.add_argument(
        "--response",
        action="append",
        required=True,
        help="ID=DATA slave response, e.g. 0x10=AABB; repeat for more IDs",
    )
    lin_slave.set_defaults(func=_lin_listen, action="lin-slave")

    lin_send = lin_commands.add_parser("send", help="Send one LIN frame as master")
    _add_lin_options(lin_send)
    lin_send.add_argument("id", help="LIN ID, 0 to 0x3F")
    lin_send.add_argument("data", help="1 to 8 hex bytes, e.g. 0102 or '01 02'")
    lin_send.add_argument("--timeout", type=float, default=1.0)
    lin_send.set_defaults(func=_lin_send, action="lin-send")

    lin_request = lin_commands.add_parser(
        "request", help="Send a LIN header as master and wait for the slave response"
    )
    _add_lin_options(lin_request)
    lin_request.add_argument("id", help="LIN ID, 0 to 0x3F")
    lin_request.add_argument("--wait", type=float, default=1.0)
    lin_request.add_argument("--timeout", type=float, default=1.0)
    lin_request.set_defaults(func=_lin_request, action="lin-request")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    end = argv.index("--") if "--" in argv else len(argv)
    json_mode = "--json" in argv[:end]
    command_args = [arg for arg in argv[:end] if arg != "--json"] + argv[end:]
    parser = build_parser(json_errors=json_mode)
    action = command_args[0] if command_args and not command_args[0].startswith("-") else "cli"
    try:
        args = parser.parse_args(command_args)
    except (_UsageError, ToolError) as exc:
        if not json_mode:
            parser.error(str(exc))
        usage = exc.usage if isinstance(exc, _UsageError) else parser.format_usage().strip()
        _emit_error(action, str(exc), "usage_error", {"usage": usage}, json_mode=True)
        return 2
    args.json = json_mode
    try:
        return int(args.func(args))
    except ToolError as exc:
        action = getattr(args, "action", args.command)
        _emit_error(action, exc.message, exc.code, exc.details or None, json_mode=args.json)
        return exc.exit_code
    except KeyboardInterrupt:
        _emit_error(args.command, "Interrupted.", "interrupted", None, json_mode=args.json)
        return 130
    except Exception as exc:
        _emit_error(args.command, str(exc), "unexpected_error", None, json_mode=args.json)
        return 1


def _emit_error(
    action: str, message: str, code: str, details: dict[str, Any] | None, *, json_mode: bool
) -> None:
    if json_mode:
        payload = result(action, message, details=details, error={"code": code, "message": message})
        if action in ("monitor", "lin-monitor", "lin-slave"):
            payload["event"] = "error"
        write_json(payload)
    else:
        print(f"Error [{code}]: {message}", file=sys.stderr)
