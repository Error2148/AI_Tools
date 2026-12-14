import math
import operator
import struct
import time

import numpy as np

from .transports import ProbeError as ProbeError
from .transports import open_transport

_HEADER = struct.Struct("<IIIf10I")
_U32 = 0xFFFFFFFF
_MODES = {"none": 0, "square": 1, "prbs": 2, "relay": 3}
_STATES = {2: "done", 3: "tripped", 4: "aborted"}
_TYPES = ("<f4", "<i4", "<u4", "<i4", "<u4", "<i4", "<u4")
_BITS = (0, 32, 32, 16, 16, 8, 8)


def _ceildiv(n, d):
    return (n + d - 1) // d


def _auto_decim(step, cycle, periods, capacity):
    best = _U32 + 1
    # For gcd(cycle, decim) == g, align step to multiples of decim / g.
    for g in range(1, cycle + 1):
        if cycle % g:
            continue
        count = cycle // g * periods
        max_steps = capacity // count
        if not max_steps:
            continue
        decim = _ceildiv(step, max_steps) * g
        while math.gcd(decim, cycle) != g:
            decim += g
        if decim < best:
            best = decim
    if best > _U32:
        raise ValueError("Capture cannot fit in the probe buffer")
    return best


def _float_word(value):
    if not math.isfinite(value):
        raise ValueError("Probe values must be finite")
    return struct.unpack("<I", struct.pack("<f", value))[0]


def _param_word(value, typ):
    if typ == 0:
        return _float_word(value)
    integer = round(value)
    bits = _BITS[typ]
    lower, upper = (-(1 << (bits - 1)), 1 << (bits - 1)) if typ in (1, 3, 5) else (0, 1 << bits)
    if not lower <= integer < upper:
        raise ValueError("Parameter outside its integer type range")
    return integer & _U32


class Probe:
    def __init__(self, transport, scales):
        self._transport = transport
        self._scales = scales
        (
            magic,
            version,
            _,
            tick_hz,
            _,
            self._max_param,
            buf_words,
            n_ch,
            n_param,
            self._off_cmd,
            self._off_st,
            off_ch,
            off_param,
            self._off_buf,
        ) = _HEADER.unpack(transport.read(0, _HEADER.size))
        if magic != 0x50444950 or version != 1:
            raise ProbeError("no_probe", "PID probe v1 header not found", {"magic": magic})
        end = off_param + 16 * n_param if n_param else off_ch + 16 * n_ch
        names = transport.read(off_ch, end - off_ch) if end != off_ch else b""

        def descriptors(offset, count):
            entries = []
            for i in range(count):
                name, typ = struct.unpack_from("<12sI", names, offset - off_ch + 16 * i)
                entries.append({"name": name.split(b"\0", 1)[0].decode("ascii"), "type": typ})
            return entries

        self.info = {
            "tick_hz": tick_hz,
            "buf_words": buf_words,
            "channels": descriptors(off_ch, n_ch),
            "params": descriptors(off_param, n_param),
        }
        self._channels = {entry["name"]: i for i, entry in enumerate(self.info["channels"])}
        self._params = {entry["name"]: i for i, entry in enumerate(self.info["params"])}
        self._seq = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._transport.close()

    def _status(self):
        # One read for the whole status: a debug probe pays a process start per read.
        self._last = self._transport.read(self._off_st, 32 + 4 * len(self._params))
        return struct.unpack_from("<3I", self._last)

    def _command(self, op, fields=(), param_words=()):
        if self._seq is None:
            self._seq = struct.unpack("<I", self._transport.read(self._off_st, 4))[0]
        seq = (self._seq + 1) & _U32
        fields = fields or (0,) * 18
        words = param_words or (0,) * self._max_param
        body = (op, *fields, *words)
        check = ((seq + sum(body)) & _U32) ^ 0xA5A5A5A5
        command = struct.pack(f"<{len(body) + 2}I", seq, check, *body)
        self._seq = None
        self._transport.write_cmd(self._off_cmd, command)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            status = self._status()
            if status[0] == seq:
                self._seq = seq
                if status[2]:
                    raise ProbeError(
                        "rejected",
                        "Firmware rejected the probe command",
                        {"op": op, "err": status[2]},
                    )
                return status
            time.sleep(0.005)
        raise ProbeError("timeout", "Firmware did not acknowledge the probe command", {"op": op})

    def _param_now(self):
        words = np.frombuffer(self._last, dtype="<u4", offset=32)
        return {
            entry["name"]: float(words[i].view(_TYPES[entry["type"]]))
            / self._scales.get(entry["name"], 1.0)
            for i, entry in enumerate(self.info["params"])
        }

    def params(self) -> dict[str, float]:
        self._command(3)
        return self._param_now()

    def abort(self) -> None:
        self._command(2)

    def tick_hz_measured(self, seconds: float = 1.0) -> float:
        if not math.isfinite(seconds) or seconds < 0:
            raise ProbeError("bad_args", "Measurement time must be finite and nonnegative")

        def read_ticks():
            start = time.monotonic()
            raw = self._transport.read(self._off_st + 28, 4)
            end = time.monotonic()
            return struct.unpack("<I", raw)[0], (start + end) / 2

        first, t0 = read_ticks()
        time.sleep(seconds)
        last, t1 = read_ticks()
        return ((last - first) & _U32) / (t1 - t0)

    def _prepare(self, exp):
        mode = _MODES[exp.get("mode", "none")]
        names = list(exp.get("channels", self._channels))
        if not names or len(set(names)) != len(names):
            raise ValueError("Select at least one channel, without duplicates")
        indices = [self._channels[name] for name in names]
        mask = sum(1 << i for i in indices)
        capacity = self.info["buf_words"] // len(names)
        tick_hz = self.info["tick_hz"]
        point = operator.index(exp.get("point", 0))
        if not 0 <= point <= 255:
            raise ValueError("Injection point must be in 0..255")
        scale = float(exp.get("scale", 1.0))
        hi = _float_word(float(exp.get("hi", 0.0)) * scale)
        lo = _float_word(float(exp.get("lo", 0.0)) * scale)
        settle = float(exp.get("settle_s", 0)) * tick_hz
        if not 0 <= settle <= _U32:
            raise ValueError("Invalid settle_s")
        settle = round(settle)
        order = operator.index(exp.get("prbs_order", 7)) if mode == 2 else 0
        if mode == 2 and not 5 <= order <= 11:
            raise ValueError("PRBS order must be in 5..11")
        cycle = 2 if mode == 1 else (1 << order) - 1 if mode == 2 else 1
        periodic = mode in (1, 2)
        periods = operator.index(exp.get("periods", 1)) if periodic else 0
        duration_s = float(exp["period_s"] if periodic else exp["duration_s"])
        step = round(duration_s * tick_hz / (2 if mode == 1 else 1))
        repeats = periods if periodic else 1
        if step <= 0 or repeats <= 0 or settle + step * cycle * repeats > _U32:
            raise ValueError("Experiment duration must fit the 32-bit tick window")
        decim = exp.get("decim")
        if decim is None:
            decim = _auto_decim(step, cycle, repeats, capacity)
        else:
            decim = operator.index(decim)
            if not 1 <= decim <= _U32:
                raise ValueError("Decimation must be a positive 32-bit integer")
        settle = _ceildiv(settle, decim) * decim
        if periodic:
            alignment = decim // math.gcd(cycle, decim)
            step = _ceildiv(step, alignment) * alignment
        period = step * cycle if periodic else 0
        total = settle + step * cycle * repeats
        if total > _U32:
            raise ValueError("Aligned experiment duration exceeds the 32-bit tick window")

        relay_ref = relay_fb = hyst = 0
        if mode == 3:
            relay = exp["relay"]
            relay_ref, relay_fb = self._channels[relay["ref"]], self._channels[relay["fb"]]
            hyst_value = float(relay["hyst"])
            if hyst_value < 0:
                raise ValueError("Relay hysteresis must be nonnegative")
            hyst = _float_word(hyst_value * abs(self._scales.get(relay["ref"], 1.0)))
        guard_idx, guard_lo, guard_hi = _U32, 0, 0
        if guard := exp.get("guard"):
            name = guard["ch"]
            guard_idx = self._channels[name]
            guard_scale = self._scales.get(name, 1.0)
            lower, upper = float(guard["lo"]), float(guard["hi"])
            if lower > upper:
                raise ValueError("Guard lower limit exceeds its upper limit")
            a, b = sorted((lower * guard_scale, upper * guard_scale))
            guard_lo, guard_hi = _float_word(a), _float_word(b)
        param_mask, words = 0, [0] * self._max_param
        for name, value in exp.get("params", {}).items():
            i = self._params[name]
            typ = self.info["params"][i]["type"]
            param_mask |= 1 << i
            raw = float(value) * self._scales.get(name, 1.0)
            try:
                words[i] = _param_word(raw, typ)
            except ValueError:
                raise ValueError(
                    f"param {name} would be {raw:.6g}, which its firmware variable cannot hold"
                ) from None
        fields = (
            mode,
            point,
            int(bool(exp.get("replace"))),
            hi,
            lo,
            step if periodic else 0,
            order,
            settle,
            total,
            decim,
            mask,
            relay_ref,
            relay_fb,
            hyst,
            guard_idx,
            guard_lo,
            guard_hi,
            param_mask,
        )
        resolved = dict(
            exp,
            settle_ticks=settle,
            total_ticks=total,
            period_ticks=period,
            period=step if periodic else 0,
            decim=decim,
        )
        return names, indices, fields, words, resolved, periods

    def run(self, exp: dict, progress=None) -> dict:
        try:
            names, indices, fields, words, resolved, periods = self._prepare(exp)
        except (ValueError, KeyError, OverflowError, TypeError, struct.error) as exc:
            raise ProbeError("bad_args", f"Invalid experiment: {exc}") from exc
        total = resolved["total_ticks"]
        hz = self.info["tick_hz"]
        decim = resolved["decim"]
        before = self.params()
        status = self._command(1, fields, words)
        deadline = time.monotonic() + total / hz + 5.0
        while status[1] == 1:
            if progress is not None:
                tick = struct.unpack("<I", self._transport.read(self._off_st + 12, 4))[0]
                progress(tick / total)
            if time.monotonic() >= deadline:
                raise ProbeError("timeout", "Probe window did not finish")
            time.sleep(0.005)
            status = self._status()
        state = status[1]
        if state not in _STATES:
            raise ProbeError("link_failed", "Unexpected firmware state", {"state": state})
        n_words, trip_tick, trip_val = struct.unpack_from("<IIf", self._last, 16)
        raw = self._transport.read(self._off_buf, n_words * 4) if n_words else b""
        samples = np.frombuffer(raw, dtype="<u4").reshape(-1, len(names))
        data = np.empty(samples.shape, dtype=np.float64)
        columns = {index: col for col, index in enumerate(sorted(indices))}
        for col, (name, i) in enumerate(zip(names, indices, strict=True)):
            typ = self.info["channels"][i]["type"]
            values = samples[:, columns[i]].view(_TYPES[typ])
            np.divide(values, self._scales.get(name, 1.0), out=data[:, col], dtype=np.float64)
        trip = None
        if state == 3:
            guard = exp["guard"]["ch"]
            trip = {"t": trip_tick / hz, "value": trip_val / self._scales.get(guard, 1.0)}
        after = self._param_now()
        if progress is not None and state == 2:
            progress(1.0)
        return {
            "state": _STATES[state],
            "tick_hz": hz,
            "decim": decim,
            "dt": decim / hz,
            "period_samples": resolved["period_ticks"] // decim,
            "periods": periods,
            "channels": names,
            "data": data,
            "trip": trip,
            "params_before": before,
            "params_after": after,
            "exp": resolved,
        }


def open_probe(link: dict, scales: dict[str, float] | None = None) -> Probe:
    try:
        scaling = {name: float(value) for name, value in (scales or {}).items()}
        if any(not math.isfinite(value) or value == 0 for value in scaling.values()):
            raise ValueError("Scales must be finite and nonzero")
    except (ValueError, TypeError, OverflowError, AttributeError) as exc:
        raise ProbeError("bad_args", f"Invalid scales: {exc}") from exc
    transport = open_transport(link)
    try:
        return Probe(transport, scaling)
    except BaseException:
        transport.close()
        raise
