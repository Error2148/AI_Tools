"""Experiments recorded on the simulated boards, replayed through identify and tune: the gains
must hold on each board's plant, also with a stronger, a weaker and a later actuator."""

import json
import re
import shutil
import zipfile

import pytest
from boards.score import GCC, KIT, score

from pid_tool import cli


def bench(board, project, gains):
    """Bench result of the board's stock firmware with these values in its gain variables."""
    shutil.rmtree(project, ignore_errors=True)
    shutil.copytree(KIT / board / "project" / "src", project / "src")
    shutil.copytree(KIT / board / "project" / "bsp", project / "bsp")
    source = project / "src/control.c"
    text = source.read_text(encoding="utf-8")
    for name, value in gains.items():
        text, found = re.subn(rf"(\b{name}\b[^=;]*= )[^;]+;", rf"\g<1>{value:.9g};", text, count=1)
        assert found, name
    source.write_text(text, encoding="utf-8")
    return score(board, project)


@pytest.mark.parametrize("board", ["balance_car", "laser_turret", "line_car"])
def test_gains_from_recorded_board_data_hold_on_the_bench(board, tmp_path, capsys):
    if not GCC.is_file():
        pytest.skip(f"The bench requires GCC at {GCC}")
    session = tmp_path / "session"
    with zipfile.ZipFile(KIT / board / "recorded.zip") as recorded:
        recorded.extractall(session)
    committed = json.loads((session / "state.json").read_text(encoding="utf-8"))["firmware"]
    stock = bench(board, tmp_path / "project", {})["nominal"]

    def pid(*args):
        assert cli.main(["--dir", str(session), *args]) == 0
        return json.loads(capsys.readouterr().out)["details"]

    for loop in committed:
        was = json.loads((session / f"models/{loop}.json").read_text(encoding="utf-8"))
        fit, check = ",".join(map(str, was["fit_runs"])), str(was["val_run"])
        assert pid("identify", loop, "--fit", fit, "--validate", check)["model"]["valid"], loop
        # this loop on its new gains, the others on the ones the data was recorded with
        gains = {k: v for other in committed if other != loop for k, v in committed[other].items()}
        result = bench(board, tmp_path / "project", {**gains, **pid("tune", loop)["firmware"]})
        for plant, measured in result.items():
            for name, part in measured.items():
                if isinstance(part, dict):
                    assert part["stable"], (loop, plant, name)
        for name, part in stock.items():
            if isinstance(part, dict):
                assert result["nominal"][name]["iae"] < part["iae"], (loop, name)
