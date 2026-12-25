"""Measure integer PCM WAV in short windows; persist only numerical results."""
import csv
import math
import struct
from http.client import IncompleteRead
from pathlib import Path

from cam_link import CamError
from cam_media import make_dir


def register(add, number, region):
    sub = add("sound", "measure a PCM WAV file or explicitly sample the phone microphone")
    sub.add_argument("source", metavar="FILE", nargs="?", default=None, help="local mono or stereo PCM WAV")
    sub.add_argument("--seconds", type=number(float, 0.001, 86400), metavar="N",
                     help="analyze N seconds from the start (required for the phone)")
    sub.add_argument("--raw", action="store_true", help="request the phone's /audio/raw WAV stream")


def _read(stream, size):
    """Read exactly size bytes without looking ahead into the next audio window."""
    try:
        data = stream.read(size)
        if len(data) == size:
            return data
        buf = bytearray(data)
        while len(buf) < size:
            chunk = stream.read(size - len(buf))
            if not chunk:
                raise CamError("short_audio", "WAV ended before the requested bytes arrived")
            buf.extend(chunk)
        return buf
    except IncompleteRead as exc:
        raise CamError("short_audio", "Incomplete chunk in the phone audio stream") from exc


def _header(stream, phone):
    magic, size, kind = struct.unpack("<4sI4s", _read(stream, 12))
    if magic != b"RIFF" or kind != b"WAVE":
        raise CamError("invalid_wav", "Expected a little-endian RIFF/WAVE header")

    # Both RIFF and data sizes can be placeholders on the chunked phone stream.
    remaining = 65536 if phone else size - 4
    fmt = None
    while remaining >= 8:
        name, size = struct.unpack("<4sI", _read(stream, 8))
        remaining -= 8
        if name == b"data":
            if fmt is None:
                raise CamError("invalid_wav", "WAV data precedes the format chunk")
            rate, channels, bits, alignment = fmt
            if phone:
                if (rate, channels, bits) != (44100, 1, 16):
                    raise CamError("unsupported_wav", "Expected 44100 Hz mono 16-bit phone audio")
                return rate, channels, bits, None
            if size > remaining or size % alignment:
                raise CamError("invalid_wav", "WAV data size exceeds RIFF or ends inside a sample frame")
            return rate, channels, bits, size // alignment

        padded = size + size % 2
        if padded > remaining:
            raise CamError("invalid_wav", "Invalid or oversized WAV header chunk")
        remaining -= padded
        if name == b"fmt ":
            if size < 16:
                raise CamError("invalid_wav", "Incomplete WAV format chunk")
            desc = _read(stream, min(size, 40))
            padded -= len(desc)
            tag, channels, rate, _, alignment, bits = struct.unpack_from("<HHIIHH", desc)
            # WAVE_FORMAT_EXTENSIBLE with the integer PCM subtype.
            if tag == 0xFFFE and desc[24:40] == bytes.fromhex("0100000000001000800000aa00389b71"):
                tag = 1
            if tag != 1 or channels not in (1, 2) or bits not in (8, 16, 24, 32):
                raise CamError("unsupported_wav", "Use mono or stereo 8/16/24/32-bit integer PCM WAV")
            if not rate or alignment != channels * (bits // 8):
                raise CamError("invalid_wav", "Invalid WAV sample rate or block alignment")
            fmt = rate, channels, bits, alignment
        if padded:
            if phone:
                _read(stream, padded)
            else:
                stream.seek(padded, 1)
    raise CamError("invalid_wav", "Missing WAV data chunk")


def _decode(data, channels, bits):
    import numpy as np

    if bits == 24:
        octets = np.frombuffer(data, np.uint8).reshape(-1, 3)
        samples = octets[:, 2].view(np.int8).astype(np.float64)
        for i in (1, 0):
            samples *= 256
            samples += octets[:, i]
    elif bits == 8:
        samples = np.frombuffer(data, np.uint8).astype(np.float64)
        samples -= 128
    else:
        samples = np.frombuffer(data, "<i2" if bits == 16 else "<i4").astype(np.float64)
    return samples.reshape(-1, channels)


def _dbfs(value, scale):
    return round(20 * math.log10(value / scale), 3) if value else None


def _dominant(power, bin_hz):
    index = int(power.argmax())
    return round(index * bin_hz, 3) if power[index] else None


def _measure(stream, out, rate, channels, bits, frames):
    import numpy as np

    # Quarter-second windows, with bounded memory even for unusual sample rates.
    width = min(frames, max(1, round(rate / 4)), 65536)
    bin_hz = rate / width
    taper = np.hanning(width)[:, None]
    spectrum = np.zeros(width // 2 + 1)
    scale = 1 << (bits - 1)
    energy = peak = 0.0
    clipped = silent_windows = 0
    rows = csv.writer(out)
    rows.writerow(("start_s", "duration_s", "frames", "rms_dbfs", "peak_dbfs",
                   "clipped_samples", "silent", "dominant_hz"))
    for start in range(0, frames, width):
        n = min(width, frames - start)
        samples = _decode(_read(stream, n * channels * (bits // 8)), channels, bits)
        low, high = samples.min(axis=0), samples.max(axis=0)
        maximum = float(max(-low.min(), high.max()))
        rails = int(np.count_nonzero(samples == -scale) + np.count_nonzero(samples == scale - 1))
        squared = float(np.einsum("ij,ij->", samples, samples))
        energy += squared
        peak = max(peak, maximum)
        clipped += rails
        silent_windows += maximum == 0

        hz = None
        if n >= 4 and np.any(low != high):
            # Remove DC per channel. Sum powers, not waveforms: opposite stereo
            # polarities must not cancel. Zero-pad only the last partial window.
            samples -= samples.mean(axis=0)
            samples *= taper if n == width else np.hanning(n)[:, None]
            power = np.abs(np.fft.rfft(samples, n=width, axis=0))
            power *= power
            power = power.sum(axis=1)
            power[0] = 0
            spectrum += power
            hz = _dominant(power, bin_hz)
        rows.writerow((round(start / rate, 9), round(n / rate, 9), n,
                       _dbfs(math.sqrt(squared / samples.size), scale), _dbfs(maximum, scale),
                       rails, int(maximum == 0), hz))

    count = frames * channels
    return {
        "sample_rate_hz": rate, "channels": channels, "bits_per_sample": bits,
        "frames": frames, "duration_s": frames / rate, "window_frames": width,
        "windows": (frames + width - 1) // width, "fft_bin_hz": bin_hz,
        "rms_dbfs": _dbfs(math.sqrt(energy / count), scale), "peak_dbfs": _dbfs(peak, scale),
        "dominant_hz": _dominant(spectrum, bin_hz), "clipped_samples": clipped,
        "clipped_fraction": clipped / count, "silent": peak == 0, "silent_windows": silent_windows,
    }


def sound(cam, args, live) -> tuple[str, dict]:
    phone = args.source is None
    if phone and args.seconds is None:
        raise CamError("invalid_arguments", "Phone audio requires --seconds N")
    if not phone and args.raw:
        raise CamError("invalid_arguments", "--raw applies only to the phone")
    endpoint = "/audio/raw" if args.raw else "/audio"
    with (cam.open(endpoint, 5) if phone else Path(args.source).open("rb")) as stream:
        rate, channels, bits, available = _header(stream, phone)
        frames = available if args.seconds is None else round(rate * args.seconds)
        if not frames:
            raise CamError("short_audio", "No complete sample frames to analyze")
        if available is not None and frames > available:
            raise CamError("short_audio", f"Requested {frames} sample frames; WAV contains {available}")
        path = make_dir("sound") / "windows.csv"
        partial = path.with_suffix(".part")
        try:
            with partial.open("x", newline="", encoding="utf-8") as out:
                details = _measure(stream, out, rate, channels, bits, frames)
            partial.replace(path)
        finally:
            partial.unlink(missing_ok=True)

    details.update(source=endpoint if phone else args.source, csv=str(path))
    levels = "digital silence" if details["silent"] else (
        f"RMS {details['rms_dbfs']} dBFS, peak {details['peak_dbfs']} dBFS"
    )
    if details["dominant_hz"] is not None:
        levels += f", strongest AC bin {details['dominant_hz']} Hz"
    return f"{frames / rate:.6g} s, {levels}, {details['clipped_samples']} rail samples; {path}", details
