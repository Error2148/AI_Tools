from __future__ import annotations

import json
import sys
from typing import Any


def result(
    action: str,
    summary: str,
    *,
    details: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "error" if error else "ok",
        "action": action,
        "summary": summary,
    }
    if details is not None:
        payload["details"] = details
    if error is not None:
        payload["error"] = error
    return payload


def write_json(payload: Any, *, stream=None) -> None:
    """Write one compact, ASCII-only JSON line (safe for any console code page)."""
    target = stream or sys.stdout
    target.write(json.dumps(payload, separators=(",", ":"), default=str) + "\n")
    target.flush()
