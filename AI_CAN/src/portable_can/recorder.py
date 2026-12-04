from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .errors import ToolError


class FrameRecorder:
    """Write buffered UTF-8 JSONL frame records to a new file."""

    def __init__(self, path: Path, to_record: Callable[[Any], dict[str, Any]]) -> None:
        self._stream = self._open(path)
        self._to_record = to_record

    @staticmethod
    def _open(path: Path):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            return path.open("x", encoding="utf-8", newline="\n")
        except FileExistsError as exc:
            raise ToolError("output_exists", f"Output already exists: {path}", exit_code=2) from exc
        except OSError as exc:
            raise ToolError("logger_init_failed", f"Unable to create log file {path}: {exc}") from exc

    def write(self, message) -> None:
        record = self._to_record(message)
        self._stream.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")

    def close(self) -> None:
        self._stream.close()
