import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_GCC = Path("C:/msys64/ucrt64/bin/gcc.exe")


@pytest.fixture(scope="session")
def sim_exe():
    if not _GCC.is_file():
        pytest.skip(f"Target simulator requires GCC at {_GCC}")
    exe = _ROOT / "tests/sim/sim_target.exe"
    env = dict(os.environ, PATH=str(_GCC.parent) + os.pathsep + os.environ["PATH"])
    subprocess.run(
        [str(_GCC), "-std=c99", "-Wall", "-Wextra", "-Werror", "-O2",
         "tests/sim/sim_target.c", "-lws2_32", "-o", str(exe)],
        cwd=_ROOT, env=env, check=True, timeout=15,
    )
    return exe


@contextmanager
def _simulator(exe, ready, *args):
    with subprocess.Popen(
        [str(exe), "--seed", "7", *args], stdout=subprocess.PIPE, text=True
    ) as proc:
        try:
            startup = proc.stdout.readline().split()
            if startup[:1] != [ready]:
                pytest.fail(f"Simulator did not announce {ready}: {startup!r}")
            yield startup[1:]
        finally:
            proc.terminate()
            proc.wait(timeout=5)


@contextmanager
def _serial_link(exe, *args):
    with _simulator(exe, "PORT", "--port", "0", *args) as (port,):
        yield {"type": "serial", "port": f"socket://127.0.0.1:{port}"}


@pytest.fixture(scope="session")
def sim_link(sim_exe):
    with _serial_link(sim_exe) as link:
        yield link


@pytest.fixture(scope="session")
def realtime_link(sim_exe):
    with _serial_link(sim_exe, "--realtime") as link:
        yield link


@pytest.fixture(scope="session")
def debug_link(sim_exe, tmp_path_factory):
    memory = tmp_path_factory.mktemp("probe_ram") / "target ram.bin"
    base = "0x20000100"
    with _simulator(sim_exe, "READY", "--mem", str(memory), "--realtime"):
        yield {
            "type": "openocd",
            "exe": sys.executable,
            "args": [str(_ROOT / "tests/sim/fake_openocd.py"), str(memory), base],
            "addr": base,
        }
