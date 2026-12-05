from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def append_usage_record(project_root: str | Path, record: dict[str, Any]) -> Path | None:
    """Append a worker-attempt record; prompt contents and credentials are never stored."""
    try:
        root = Path(project_root)
        ledger = root / "data" / "runtime" / "opencode" / "model_usage.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(record)
        payload.setdefault(
            "timestamp",
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        line = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        descriptor = os.open(
            str(ledger), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600
        )
        try:
            os.write(descriptor, line)
        finally:
            os.close(descriptor)
        return ledger
    except Exception:
        # Telemetry must never convert a successful content task into a failure.
        return None
