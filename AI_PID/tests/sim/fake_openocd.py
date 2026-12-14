import mmap
import re
import struct
import sys
import time
from pathlib import Path


def ram_offset(ram, base, address, size):
    offset = int(address, 0) - base
    if offset < 0 or size < 0 or offset + size > len(ram):
        raise ValueError(f"target RAM access out of range: {address} ({size} bytes)")
    return offset


def execute(ram, base, command):
    if dump := re.fullmatch(r'dump_image "((?:[^"\\]|\\.)*)" (\S+) (\S+)', command):
        filename, address, length = dump.groups()
        size = int(length, 0)
        offset = ram_offset(ram, base, address, size)
        with memoryview(ram)[offset : offset + size] as data:
            Path(re.sub(r"\\(.)", r"\1", filename)).write_bytes(data)
        return
    for clause in command.split(";"):
        words = clause.split()
        if len(words) != 3 or words[0] != "mww":
            raise ValueError(f"unknown operation: {clause.strip()}")
        _, address, word = words
        offset = ram_offset(ram, base, address, 4)
        if offset % 4:
            raise ValueError(f"unaligned word write: {address}")
        struct.pack_into("<I", ram, offset, int(word, 0))
        # Let the running simulator observe the RAM between debugger writes.
        time.sleep(0.003)


def main(args):
    try:
        filename, base, *flags = args
        address = int(base, 0)
        commands = [cmd for flag, cmd in zip(flags[::2], flags[1::2], strict=True) if flag == "-c"]
        with Path(filename).open("r+b") as stream, mmap.mmap(stream.fileno(), 0) as ram:
            for command in commands[commands.index("init") + 1 : commands.index("shutdown")]:
                execute(ram, address, command)
    except (OSError, ValueError, struct.error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
