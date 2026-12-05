"""Deterministic safety and idempotency helpers for WeChat draft delivery."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import tempfile
from pathlib import Path
from datetime import datetime
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit


class DeliverySafetyError(RuntimeError):
    """A draft cannot be submitted safely."""


class DeliveryOutcomeUnknown(DeliverySafetyError):
    """The remote service may have accepted a draft; reconcile before retrying."""


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalized_asset_url(value: str) -> str:
    value = html.unescape(value.strip())
    if value.startswith("//"):
        value = "https:" + value
    parts = urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    # CDN query strings can be signed/rotated; host + path identifies the media object.
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, "", ""))


def extract_body_image_urls(article_html: str) -> set[str]:
    urls: set[str] = set()
    for match in re.finditer(r"<img\b([^>]*)>", article_html or "", re.IGNORECASE):
        attrs = match.group(1)
        src = re.search(r"""\bsrc\s*=\s*["']([^"']+)["']""", attrs, re.IGNORECASE)
        if src:
            normalized = _normalized_asset_url(src.group(1))
            if normalized:
                urls.add(normalized)
        srcset = re.search(r"""\bsrcset\s*=\s*["']([^"']+)["']""", attrs, re.IGNORECASE)
        if srcset:
            for candidate in srcset.group(1).split(","):
                normalized = _normalized_asset_url(candidate.strip().split()[0])
                if normalized:
                    urls.add(normalized)
    return urls


def validate_cover_is_not_in_body(
    *,
    cover_file_id: str | int,
    cover_cdn_url: str,
    article_html: str,
) -> None:
    """Reject a cover reused as an in-body image, by CDN identity or file ID."""
    if not cover_file_id or not cover_cdn_url:
        raise DeliverySafetyError("Cover requires both a WeChat file ID and CDN URL.")
    cover_url = _normalized_asset_url(cover_cdn_url)
    if not cover_url:
        raise DeliverySafetyError("Cover CDN URL is not a valid HTTP(S) URL.")
    body_urls = extract_body_image_urls(article_html)
    if cover_url in body_urls:
        raise DeliverySafetyError("Cover CDN asset is also referenced by a body <img>.")
    # Also catch a body image whose URL embeds the media file ID under another CDN path.
    file_id = str(cover_file_id).strip()
    for match in re.finditer(r"<img\b([^>]*)>", article_html or "", re.IGNORECASE):
        attrs = html.unescape(match.group(1))
        if file_id and re.search(r"(?<![A-Za-z0-9])" + re.escape(file_id) + r"(?![A-Za-z0-9])", attrs):
            raise DeliverySafetyError("Cover WeChat file ID is referenced by a body <img>.")


def build_delivery_fingerprint(account_key: str, articles: list[dict], update_appmsgid=None) -> str:
    material = {
        "account": account_key,
        "update_appmsgid": str(update_appmsgid) if update_appmsgid is not None else None,
        "articles": [
            {
                "slot": article.get("slot", index + 1),
                "title": article.get("title", ""),
                "body_sha256": sha256_text(article.get("html_body", article.get("content", ""))),
                "cover_file_id": str(article.get("file_id", "")),
                "cover_cdn_url": _normalized_asset_url(article.get("cdn_url", "")),
                "pillar_id": article.get("pillar_id", ""),
                "doi": article.get("doi", ""),
            }
            for index, article in enumerate(articles)
        ],
    }
    encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_text(encoded)


class DraftDeliveryLedger:
    """Atomic local ledger. Ambiguous submissions are never blindly repeated."""

    def __init__(self, path: str | Path = "data/runtime/draft_delivery_ledger.json"):
        self.path = Path(path)

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        try:
            descriptor = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            try:
                stale = (datetime.now().timestamp() - lock_path.stat().st_mtime) > 300
            except OSError:
                stale = False
            if stale:
                try:
                    lock_path.unlink()
                    descriptor = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except OSError as retry_exc:
                    raise DeliverySafetyError(
                        f"Draft delivery ledger is locked by another process: {lock_path}"
                    ) from retry_exc
            else:
                raise DeliverySafetyError(
                    f"Draft delivery ledger is locked by another process: {lock_path}"
                ) from exc
        try:
            os.close(descriptor)
            yield
        finally:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass

    def _read(self) -> dict:
        if not self.path.exists():
            return {"version": 1, "deliveries": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DeliverySafetyError(f"Draft delivery ledger is unreadable: {self.path}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("deliveries"), dict):
            raise DeliverySafetyError(f"Draft delivery ledger has an invalid structure: {self.path}")
        return data

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def begin(self, account_key: str, fingerprint: str, details: dict | None = None) -> dict:
        with self._locked():
            data = self._read()
            key = f"{account_key}:{fingerprint}"
            existing = data["deliveries"].get(key)
            if existing:
                state = existing.get("state")
                if state in {"SUBMITTING", "OUTCOME_UNKNOWN"}:
                    raise DeliveryOutcomeUnknown(
                        f"Previous draft submission for {account_key} has state {state}; "
                        "inspect the WeChat draft box and reconcile this delivery before retrying."
                    )
                if state in {"DRAFT_CREATED", "COLLECTION_PENDING", "COLLECTION_CONFIGURED", "DELIVERY_COMPLETE"}:
                    return {"existing": True, "record": existing, "key": key}
            record = {
                "account_key": account_key,
                "fingerprint": fingerprint,
                "state": "SUBMITTING",
                "details": details or {},
            }
            data["deliveries"][key] = record
            self._write(data)
            return {"existing": False, "record": record, "key": key}

    def find_by_appmsgid(self, account_key: str, appmsgid: str) -> dict | None:
        """Find one saved delivery by account and remote draft ID, never by title alone."""
        with self._locked():
            deliveries = self._read()["deliveries"]
            matches = [
                (key, record)
                for key, record in deliveries.items()
                if record.get("account_key") == account_key
                and str(record.get("appmsgid", "")) == str(appmsgid)
            ]
            if len(matches) > 1:
                raise DeliverySafetyError(
                    f"Multiple delivery records match account={account_key!r}, appmsgid={appmsgid!r}"
                )
            if not matches:
                return None
            key, record = matches[0]
            return {"key": key, "record": dict(record)}

    def transition(self, key: str, state: str, **fields) -> dict:
        with self._locked():
            data = self._read()
            if key not in data["deliveries"]:
                raise DeliverySafetyError(f"Unknown delivery ledger key: {key}")
            record = data["deliveries"][key]
            record.update(fields)
            record["state"] = state
            self._write(data)
            return record



def start_pipeline_run(run_dir: str | Path, account_key: str) -> dict:
    """Initialize a durable per-account run journal and record prior interruption."""
    root = Path(run_dir)
    root.mkdir(parents=True, exist_ok=True)
    state_path = root / "run_state.json"
    events_path = root / "execution_events.jsonl"
    state = {"version": 1, "account_key": account_key, "stages": {}}
    if state_path.is_file():
        try:
            previous = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(previous, dict):
                state = previous
        except (OSError, json.JSONDecodeError):
            state["previous_state_error"] = "Existing run_state.json was unreadable"
    current = state.get("current_stage")
    if current and state.get("stages", {}).get(current, {}).get("status") == "RUNNING":
        record_pipeline_checkpoint(root, current, "INTERRUPTED", {"reason": "A previous process ended before recording stage completion."})
        state = json.loads(state_path.read_text(encoding="utf-8"))
    state.update({
        "account_key": account_key,
        "status": "RUNNING",
        "started_at": datetime.now().astimezone().isoformat(),
        "current_stage": None,
    })
    _write_json_atomic(state_path, state)
    _append_event(events_path, {
        "timestamp": datetime.now().astimezone().isoformat(),
        "account_key": account_key,
        "event": "RUN_STARTED",
    })
    return state


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _append_event(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def record_pipeline_checkpoint(
    run_dir: str | Path,
    stage: str,
    status: str,
    details: dict | None = None,
) -> dict:
    """Persist stage transitions and append an auditable event record."""
    root = Path(run_dir)
    state_path = root / "run_state.json"
    events_path = root / "execution_events.jsonl"
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DeliverySafetyError(f"Cannot update unreadable run state: {state_path}") from exc
    else:
        state = {"version": 1, "stages": {}}
    timestamp = datetime.now().astimezone().isoformat()
    state.setdefault("stages", {})[stage] = {
        "status": status,
        "updated_at": timestamp,
        "details": details or {},
    }
    state["current_stage"] = stage if status == "RUNNING" else (
        None if state.get("current_stage") == stage else state.get("current_stage")
    )
    if status == "FAILED":
        state["status"] = "FAILED"
    elif status == "COMPLETED" and stage == "DRAFT_DELIVERY":
        collection_state = (details or {}).get("collection_state")
        state["status"] = (
            "COMPLETED"
            if collection_state in {"VERIFIED", "DRAFT_SELECTION_VERIFIED"}
            else "COMPLETED_WITH_PENDING_DELIVERY"
        )
        state["completed_at"] = timestamp
        state["current_stage"] = None
    elif status == "COMPLETED":
        state["status"] = "RUNNING"
        state["current_stage"] = None
    _write_json_atomic(state_path, state)
    _append_event(events_path, {
        "timestamp": timestamp,
        "stage": stage,
        "status": status,
        "details": details or {},
    })
    return state
