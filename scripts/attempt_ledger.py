"""Attempt / Event Persistence Ledger for WeChat translation workers.

Separates Attempt (one real model dispatch) from Event (status poll, reconciliation,
outcome_unknown, completed) so that job reconciliation never inflates call counts
or double-counts token usage. Backward-compatible with existing model_usage.jsonl.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class AttemptRecord:
    attempt_id: str
    chunk_id: str
    model_id: str
    session_id: str
    worker_job_id: str
    prompt_hash: str
    source_hash: str
    attempt_kind: str
    dispatch_time: str
    terminal_time: str = ""
    remote_state: str = "submitted"
    validation_state: str = ""
    token_usage: dict[str, int] = field(default_factory=dict)
    recovery_action: str = ""


@dataclass
class EventRecord:
    event_time: str
    attempt_id: str
    worker_job_id: str
    event_type: str
    remote_state: str
    details: dict[str, Any] = field(default_factory=dict)


def deduplicate_job_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate model_usage.jsonl records by worker_job_id, keeping the terminal/richest record."""
    seen_jobs: dict[str, dict[str, Any]] = {}
    anonymous_records: list[dict[str, Any]] = []

    for rec in records:
        if not isinstance(rec, dict):
            continue
        jid = str(rec.get("job_id") or "").strip()
        if not jid:
            anonymous_records.append(rec)
            continue
        prev = seen_jobs.get(jid)
        if prev is None or (
            str(prev.get("state") or "") in {"outcome_unknown", "remote_job_reconciled"}
            and str(rec.get("state") or "") not in {"outcome_unknown", "remote_job_reconciled"}
        ):
            seen_jobs[jid] = rec

    return list(seen_jobs.values()) + anonymous_records


def aggregate_deduplicated_usage(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate model_usage.jsonl records, counting each worker_job_id at most once."""
    unique_records = deduplicate_job_records(records)
    totals = {"calls": len(unique_records), "input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    for rec in unique_records:
        u = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
        totals["input"] += int(u.get("input") or u.get("input_tokens") or 0)
        totals["output"] += int(u.get("output") or u.get("output_tokens") or 0)
        totals["reasoning"] += int(u.get("reasoning") or u.get("reasoning_tokens") or 0)
        totals["cache_read"] += int(u.get("cache_read") or u.get("cache_read_tokens") or 0)
        totals["cache_write"] += int(u.get("cache_write") or u.get("cache_write_tokens") or 0)
    return totals


def record_attempt_event(
    ledger_path: Path,
    *,
    event_id: str,
    attempt_id: str,
    chunk_id: str,
    model_id: str,
    event_type: str,
    remote_state: str,
    job_id: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    """Append a single Event record linked to an Attempt without inflating Attempt counts."""
    from datetime import datetime, timezone

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "event_id": event_id,
        "attempt_id": attempt_id,
        "chunk_id": chunk_id,
        "model_id": model_id,
        "job_id": job_id,
        "event_type": event_type,
        "remote_state": remote_state,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": details or {},
    }
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def record_attempt_start(
    ledger_path: Path,
    *,
    attempt_id: str,
    chunk_id: str,
    model_id: str,
    attempt_kind: str,
    source_hash: str,
    protection_map_hash: str = "",
    prompt_hash: str = "",
) -> None:
    """Persist a unique Attempt record before model dispatch."""
    from datetime import datetime, timezone

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "attempt_id": attempt_id,
        "chunk_id": chunk_id,
        "model_id": model_id,
        "attempt_kind": attempt_kind,
        "source_hash": source_hash,
        "protection_map_hash": protection_map_hash,
        "prompt_hash": prompt_hash,
        "dispatch_time": datetime.now(timezone.utc).isoformat(),
        "state": "starting",
    }
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
