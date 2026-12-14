import binascii
import mmap
import re
import shutil
import struct
import subprocess
import tempfile
import time
from pathlib import Path

import serial

_SYNC = b"\xa5\x5a"


class ProbeError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = {} if details is None else details


def _frame(op, payload):
    body = struct.pack("<BH", op, len(payload)) + payload
    return _SYNC + body + struct.pack("<H", binascii.crc_hqx(body, 0xFFFF))


class _Serial:
    def __init__(self, link):
        self._port = serial.serial_for_url(
            link["port"], link.get("baud", 115200), timeout=0.03, write_timeout=1.0
        )
        self._rx = bytearray()

    def close(self):
        self._port.close()

    def _reply(self):
        rx = self._rx
        while True:
            start = rx.find(_SYNC)
            if start < 0:
                del rx[: len(rx) - int(rx.endswith(_SYNC[:1]))]
                return None
            if start:
                del rx[:start]
            if len(rx) < 5:
                return None
            op, size = struct.unpack_from("<BH", rx, 2)
            if op in (0x81, 0x82, 0xFF) and size <= 1024:
                end = 5 + size
                if len(rx) < end + 2:
                    return None
                if binascii.crc_hqx(rx[2:end], 0xFFFF) == struct.unpack_from("<H", rx, end)[0]:
                    payload = bytes(rx[5:end])
                    del rx[: end + 2]
                    return op, payload
            del rx[0]

    def _request(self, op, payload, size):
        packet = _frame(op, payload)
        budget = 0.3 + 10 * (len(packet) + size + 7) / self._port.baudrate
        try:
            # An ISR may change a live RAM word during the firmware's direct TX.
            for _ in range(4):
                deadline = time.monotonic() + budget
                self._port.write(packet)
                while time.monotonic() < deadline:
                    reply = self._reply()
                    if reply is None:
                        self._rx.extend(self._port.read(self._port.in_waiting or 1))
                        continue
                    reply_op, data = reply
                    if reply_op == 0xFF and len(data) == 1:
                        raise ProbeError("bad_args", "Serial request rejected", {"error": data[0]})
                    if reply_op == (op | 0x80) and len(data) == size:
                        return data
        except (OSError, serial.SerialException) as exc:
            raise ProbeError("link_failed", f"Serial transfer failed: {exc}") from exc
        raise ProbeError("timeout", "No valid serial probe response", {"op": op})

    def read(self, offset, size):
        if size <= 1024:
            return self._request(1, struct.pack("<IH", offset, size), size)
        return b"".join(self.read(offset + i, min(1024, size - i)) for i in range(0, size, 1024))

    def write_cmd(self, offset, data):
        self._request(2, data, 1)


def _elf_address(path):
    with (
        Path(path).open("rb") as stream,
        mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as elf,
    ):
        if elf[:5] != b"\x7fELF\x01" or elf[5:6] not in (b"\x01", b"\x02"):
            raise ValueError("Expected an ELF32 file")
        endian = "<" if elf[5] == 1 else ">"
        _, kind, _, _, _, _, shoff, _, _, _, _, shsize, shnum, _ = struct.unpack_from(
            endian + "16sHHIIIIIHHHHHH", elf
        )
        if kind not in (2, 3) or not shoff or shsize < 40:
            raise ValueError("Expected a linked ELF32 file with section headers")
        section = struct.Struct(endian + "10I")
        if not shnum:
            shnum = section.unpack_from(elf, shoff)[5]
        symbol = struct.Struct(endian + "IIIBBH")
        name = b"g_pid_probe\0"
        for i in range(shnum):
            _, typ, _, _, off, length, link, _, _, stride = section.unpack_from(
                elf, shoff + i * shsize
            )
            if typ not in (2, 11) or stride < symbol.size or link >= shnum:
                continue
            strings = section.unpack_from(elf, shoff + link * shsize)
            for offset in range(off, off + length, stride):
                index, value, _, _, _, shndx = symbol.unpack_from(elf, offset)
                if shndx and index + len(name) <= strings[5]:
                    start = strings[4] + index
                    if elf[start : start + len(name)] == name:
                        return value
    raise ValueError("ELF32 symbol g_pid_probe not found")


def _address(link):
    if link.get("addr") is not None:
        addr = link["addr"]
        addr = int(addr, 0) if isinstance(addr, str) else addr
    else:
        addr = _elf_address(link["elf"])
    if not isinstance(addr, int) or not 0 <= addr <= 0xFFFFFFFC or addr % 4:
        raise ValueError("Probe address must be a 32-bit word-aligned address")
    return addr


def _jlink_argv(exe, link, script, attach):
    return [
        exe,
        "-device",
        link["device"],
        "-if",
        link.get("interface", "SWD"),
        "-speed",
        str(link.get("speed", 4000)),
        "-autoconnect",
        "1",
        "-NoGui",
        "1",
        "-ExitOnError",
        "1",
        "-JLinkScriptFile",
        str(attach),
        "-CommandFile",
        str(script),
    ]


def _jlink_script(writes):
    return [
        f"W4 {addr + 4 * i:#x} {word:08x}" for addr, words in writes for i, word in enumerate(words)
    ]


def _stlink_argv(exe, operation):
    return [exe, "-c", "port=SWD", "mode=HOTPLUG", *operation]


def _stlink_writes(writes):
    return [
        arg
        for addr, words in writes
        for arg in ("-w32", f"{addr:#x}", *(f"{word:#010x}" for word in words))
    ]


def _openocd_argv(exe, args, operation):
    return [
        exe,
        *args,
        "-c",
        "gdb_port disabled; tcl_port disabled; telnet_port disabled",
        "-c",
        "init",
        "-c",
        operation,
        "-c",
        "shutdown",
    ]


def _openocd_read(addr, size, dump):
    filename = dump.as_posix().translate(str.maketrans({c: "\\" + c for c in '\\"$[]'}))
    return f'dump_image "{filename}" {addr:#x} {size}'


def _openocd_writes(writes):
    # mww exists in every OpenOCD release; write_memory only since 0.12.
    return "; ".join(
        f"mww {addr + 4 * i:#x} {word:#010x}"
        for addr, words in writes
        for i, word in enumerate(words)
    )


def _tool_details(result):
    return {
        "argv": result.args,
        "returncode": result.returncode,
        "stderr": result.stderr.strip()[-2000:],
        "stdout": result.stdout.strip()[-2000:],
    }


def _check_tool(result):
    if result.returncode or re.search(
        r"(?im)^\s*(?:\x1b\[[0-9;]*m)*error:", result.stderr + "\n" + result.stdout
    ):
        raise ProbeError("link_failed", "Debugger command failed", _tool_details(result))


def _check_dump(data, size, result):
    if len(data) != size:
        raise ProbeError(
            "link_failed",
            "Debugger returned the wrong number of bytes",
            _tool_details(result) | {"expected": size, "actual": len(data)},
        )
    return data


class _Debugger:
    def __init__(self, link):
        self._link = link
        self._kind = link["type"]
        self._base = _address(link)
        exe = link.get("exe")
        if not exe and self._kind == "jlink":
            installed = Path("C:/Program Files/SEGGER/JLink/JLink.exe")
            exe = str(installed) if installed.is_file() else shutil.which("JLink.exe")
        elif not exe and self._kind == "stlink":
            exe = shutil.which("STM32_Programmer_CLI")
        if not exe:
            raise ProbeError("link_failed", f"Executable not found for {self._kind}")
        exe = str(exe)
        self._exe = str(Path(exe).resolve()) if Path(exe).parent != Path(".") else exe

    def close(self):
        pass

    def _batch(self, tmp, operation):
        cwd = None
        if self._kind == "jlink":
            script = tmp / "batch.jlink"
            attach = tmp / "attach.JLinkScript"
            script.write_text("\n".join([*operation, "Exit", ""]), encoding="ascii")
            attach.write_text(
                "int ConfigTargetSettings(void) {\n"
                '  if (JLINK_ExecCommand("ForceAttachTarget=1") < 0) return -1;\n'
                '  if (JLINK_ExecCommand("InhibitConnectRetries=1") < 0) return -1;\n'
                '  return JLINK_ExecCommand("SetAllowStopMode=0");\n'
                "}\n",
                encoding="ascii",
            )
            argv = _jlink_argv(self._exe, self._link, script, attach)
            cwd = tmp  # SaveBin can then take a simple relative filename.
        elif self._kind == "stlink":
            argv = _stlink_argv(self._exe, operation)
        else:
            argv = _openocd_argv(self._exe, self._link.get("args", []), operation)
        try:
            result = subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProbeError(
                "link_failed", f"Debugger process failed: {exc}", {"argv": argv}
            ) from exc
        _check_tool(result)
        return result

    def read(self, offset, size):
        addr = self._base + offset
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            dump = tmp / "probe.bin"
            if self._kind == "jlink":
                operation = [f"SaveBin {dump.name} {addr:#x} {size:#x}"]
            elif self._kind == "stlink":
                operation = ["--upload", f"{addr:#x}", str(size), str(dump)]
            else:
                operation = _openocd_read(addr, size, dump)
            result = self._batch(tmp, operation)
            data = dump.read_bytes() if dump.is_file() else b""
            return _check_dump(data, size, result)

    def write_cmd(self, offset, data):
        addr = self._base + offset
        seq, *words = struct.unpack(f"<{len(data) // 4}I", data)
        writes = [(addr + 4, words), (addr, [seq])]
        build = {"jlink": _jlink_script, "stlink": _stlink_writes, "openocd": _openocd_writes}
        with tempfile.TemporaryDirectory() as folder:
            self._batch(Path(folder), build[self._kind](writes))


def open_transport(link):
    try:
        if link["type"] == "serial":
            return _Serial(link)
        if link["type"] in ("jlink", "stlink", "openocd"):
            if link["type"] == "jlink" and "device" not in link:
                raise ValueError("J-Link requires device")
            return _Debugger(link)
        raise ValueError(f"Unknown probe link type: {link['type']}")
    except (OSError, serial.SerialException) as exc:
        raise ProbeError("link_failed", str(exc)) from exc
    except (KeyError, TypeError, ValueError, struct.error) as exc:
        raise ProbeError("bad_args", f"Invalid probe link: {exc}") from exc
