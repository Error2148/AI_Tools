"""Bench score of a board's firmware project: its control code against four variations of the plant.

python score.py <scenario> <project_dir>
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parent
GCC = Path("C:/msys64/ucrt64/bin/gcc.exe")
PLANTS = ("nominal", "high_gain", "low_gain", "extra_delay")


def score(scenario: str, project: Path) -> dict:
    """One result per plant: nominal, actuator gain x1.4 and x0.7, one more period of delay.

    The project's src/ is compiled against the kit's plant model, so an edited copy is scored
    as it stands. Bench time follows control ticks: no board process, no link.
    """
    env = dict(os.environ, PATH=str(GCC.parent) + os.pathsep + os.environ["PATH"])
    with tempfile.TemporaryDirectory() as work:
        exe = Path(work) / "firmware.exe"
        sources = sorted((project / "src").glob("*.c"))
        plant = [KIT / scenario / "bsp_src/board.c", KIT / "simboard/simboard.c"]
        flags = ["-std=c99", "-Wall", "-Wextra", "-O2", "-DBOARD_BENCH"]
        include = [f"-I{KIT / 'simboard'}", f"-I{project / 'bsp'}"]
        files = [str(f) for f in [*sources, *plant]]
        subprocess.run(
            [str(GCC), *flags, *include, *files, "-lm", "-o", str(exe)], env=env, check=True
        )
        return {
            name: json.loads(
                subprocess.run(
                    [str(exe)],
                    env=dict(env, SIMBOARD_PLANT=name),
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                ).stdout
            )
            for name in PLANTS
        }


if __name__ == "__main__":
    print(json.dumps({"scenario": sys.argv[1], "cases": score(sys.argv[1], Path(sys.argv[2]))}))
