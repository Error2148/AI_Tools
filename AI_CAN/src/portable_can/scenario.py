from __future__ import annotations

import heapq
import json
import math
import sys
import time
from typing import TYPE_CHECKING, Any

from .errors import ToolError
from .frames import (
    FULL_MASK,
    FrameClock,
    frame_record,
    outgoing_message,
    parse_can_id,
    parse_data_pattern,
    parse_mask,
)
from .paths import resolve_user_path
from .session import _expect

if TYPE_CHECKING:
    from pathlib import Path

    from can import Message

    from .session import CanSession

_SEND_FIELDS = {"id", "data", "classic", "extended", "brs", "remote", "dlc", "timeout"}
_FIELDS = {
    "send": _SEND_FIELDS,
    "periodic": _SEND_FIELDS | {"interval", "seconds"},
    "wait": {"seconds"},
    "expect": {"id", "mask", "prefix", "timeout"},
    "capture": {"seconds", "ids", "max_frames"},
}
_REQUIRED = object()


def load_scenario(path: str | Path) -> Any:
    """Read a JSON scenario from a file or stdin; accept Windows PowerShell's UTF-16 BOM."""
    try:
        if str(path) == "-":
            stream = getattr(sys.stdin, "buffer", None)
            text = sys.stdin.read().removeprefix("\ufeff") if stream is None else stream.read()
        else:
            text = resolve_user_path(path).read_bytes()
    except OSError as exc:
        raise ToolError("scenario_read_failed", f"Unable to read scenario {path}: {exc}") from exc

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolError(
            "scenario_invalid", f"Invalid scenario JSON: {exc}",
            details={"line": exc.lineno, "column": exc.colno}, exit_code=2,
        ) from exc
    except (ValueError, RecursionError) as exc:
        raise ToolError("scenario_invalid", f"Invalid scenario JSON: {exc}", exit_code=2) from exc


def _field(step: dict[str, Any], key: str, *types: type, default: Any = _REQUIRED) -> Any:
    if key not in step:
        if default is not _REQUIRED:
            return default
        raise ValueError(f"Missing required field {key!r}.")
    value = step[key]
    if type(value) not in types:
        names = " or ".join(kind.__name__ for kind in types)
        raise ValueError(f"Field {key!r} must be {names}.")
    return value


def _seconds(step: dict[str, Any], key: str, *, default: Any = _REQUIRED) -> float:
    value = _field(step, key, int, float, default=default)
    try:
        if math.isfinite(value) and value > 0:
            return float(value)
    except OverflowError:
        pass
    raise ValueError(f"Field {key!r} must be finite and positive.")


def _prepare_step(step: Any, bus_fd: bool) -> dict[str, Any]:
    if not isinstance(step, dict):
        raise ValueError("Step must be an object.")
    op = _field(step, "op", str)
    if op not in _FIELDS:
        raise ValueError(f"Unknown operation {op!r}.")
    for key in step:
        if key != "op" and key not in _FIELDS[op]:
            raise ValueError(f"Unexpected field {key!r} for {op!r}.")

    prepared = {"op": op}
    if op in ("send", "periodic"):
        prepared["message"] = outgoing_message(
            _field(step, "id", str, int),
            _field(step, "data", str, default=""),
            bus_fd=bus_fd,
            classic=_field(step, "classic", bool, default=False),
            extended=_field(step, "extended", bool, default=None),
            brs=_field(step, "brs", bool, default=False),
            remote=_field(step, "remote", bool, default=False),
            dlc=_field(step, "dlc", int, default=None),
        )
        prepared["timeout"] = _seconds(step, "timeout", default=1.0)
        if op == "periodic":
            prepared["interval"] = _seconds(step, "interval")
    elif op == "expect":
        prepared["id"] = parse_can_id(_field(step, "id", str, int))
        prepared["mask"] = parse_mask(_field(step, "mask", str, int, default=FULL_MASK))
        prepared["prefix"] = parse_data_pattern(_field(step, "prefix", str, default=""))
        prepared["timeout"] = _seconds(step, "timeout", default=1.0)
    elif op == "capture":
        ids = _field(step, "ids", list, default=())
        if any(type(value) not in (str, int) for value in ids):
            raise ValueError("Field 'ids' must contain only CAN IDs (strings or integers).")
        prepared["ids"] = {parse_can_id(value) for value in ids}
        limit = _field(step, "max_frames", int, default=100)
        if limit < 0:
            raise ValueError("Field 'max_frames' must be nonnegative.")
        prepared["max_frames"] = limit

    if op in ("wait", "capture", "periodic"):
        prepared["seconds"] = _seconds(step, "seconds")
    return prepared


def prepare_scenario(document: Any, *, bus_fd: bool) -> tuple[list[dict[str, Any]], bool]:
    """Validate all steps and prebuild outgoing frames before opening a bus."""
    if (
        not isinstance(document, dict)
        or document.keys() != {"steps"}
        or not isinstance(document["steps"], list)
        or not document["steps"]
    ):
        raise ToolError(
            "scenario_invalid", "Expected an object with a nonempty 'steps' array.", exit_code=2
        )
    steps = []
    transmits = False
    for index, step in enumerate(document["steps"]):
        try:
            prepared = _prepare_step(step, bus_fd)
        except (ValueError, ToolError) as exc:
            raise ToolError(
                "scenario_invalid", f"Step {index}: {exc}",
                details={"step_index": index}, exit_code=2,
            ) from exc
        steps.append(prepared)
        transmits |= prepared["op"] in ("send", "periodic")
    return steps, transmits


def execute_scenario(session: CanSession, steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Run prepared steps and scheduled sends on the same thread and session."""
    from can import CanError, CanTimeoutError

    clock = FrameClock()
    results: list[dict[str, Any]] = []
    # Entries are (due, originating step, cadence origin, tick, expiry).
    pending: list[tuple[float, int, float, int, float]] = []

    def failure(code: str, message: str, index: int) -> ToolError:
        return ToolError(code, message, details={"step_index": index, "steps": results})

    def send(step: dict[str, Any], index: int) -> None:
        try:
            session._send_message(step["message"], step["timeout"])
        except CanTimeoutError as exc:
            raise failure("send_timeout", str(exc), index) from exc
        except CanError as exc:
            raise failure("send_failed", str(exc), index) from exc

    def schedule(index: int, origin: float, tick: int, end: float, interval: float) -> None:
        due = origin + tick * interval
        now = time.monotonic()
        if due <= now:
            # Skip missed slots instead of transmitting a burst after a slow bus operation.
            origin, tick = now, 1
            due = max(now + interval, math.nextafter(now, math.inf))
        if due < end:
            heapq.heappush(pending, (due, index, origin, tick, end))

    def advance(deadline: float, *, receive_for: int | None = None) -> Message | None:
        while (now := time.monotonic()) < deadline:
            if deadline == math.inf and not pending:
                break
            due = pending[0][0] if pending else math.inf
            if due <= now:
                _, index, origin, tick, end = heapq.heappop(pending)
                if now < end:
                    step = steps[index]
                    send(step, index)
                    results[index]["sent"] += 1
                    schedule(index, origin, tick + 1, end, step["interval"])
                continue
            timeout = min(deadline - now, due - now, 0.5)
            if receive_for is None:
                time.sleep(timeout)
            else:
                try:
                    message = session.recv(timeout)
                except CanTimeoutError as exc:
                    raise failure("response_timeout", str(exc), receive_for) from exc
                except CanError as exc:
                    raise failure("receive_failed", str(exc), receive_for) from exc
                if message is not None:
                    return message
        return None

    for index, step in enumerate(steps):
        op = step["op"]
        result: dict[str, Any] = {"op": op}
        if op in ("send", "periodic"):
            started = time.monotonic()
            sent_at = clock.now()
            send(step, index)
            result["frame"] = frame_record(step["message"], sent_at)
            if op == "periodic":
                result["sent"] = 1
                schedule(index, started, 1, started + step["seconds"], step["interval"])
        elif op == "wait":
            advance(time.monotonic() + step["seconds"])
            result["seconds"] = step["seconds"]
        elif op == "expect":
            def receive(timeout: float, receive_for: int = index) -> Message | None:
                return advance(time.monotonic() + timeout, receive_for=receive_for)

            message = _expect(receive, step["id"], step["mask"], step["prefix"], step["timeout"])
            if message is None:
                raise failure(
                    "response_timeout",
                    f"No matching response at step {index} within {step['timeout']} seconds.",
                    index,
                )
            result["frame"] = frame_record(message, clock.relative(message))
        elif op == "capture":
            frames: list[dict[str, Any]] = []
            total = 0
            ids, limit = step["ids"], step["max_frames"]
            deadline = time.monotonic() + step["seconds"]
            while (message := advance(deadline, receive_for=index)) is not None:
                if not ids or message.arbitration_id in ids:
                    total += 1
                    if len(frames) < limit:
                        frames.append(frame_record(message, clock.relative(message)))
            result.update(frames=frames, total=total, truncated=total > len(frames))
        results.append(result)

    advance(math.inf)
    return {"steps": results}
