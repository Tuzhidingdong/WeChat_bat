from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode


API_PATH = "/api/model"


def is_valid_qualified_model_id(value: Any) -> bool:
    """Return True for provider-qualified model IDs including nested namespaces (e.g. nvidia/org/model)."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or text != value or any(ch.isspace() for ch in text):
        return False
    parts = text.split("/")
    return len(parts) >= 2 and all(part and part not in {".", ".."} for part in parts)


class ModelCatalogError(RuntimeError):
    """Raised when no fresh effective OpenCode project model list is available."""


@dataclass(frozen=True)
class ModelCatalogSnapshot:
    models: list[dict[str, Any]]
    source: str
    fetched_at: str | None
    attempted_at: str
    snapshot_sha256: str
    warning: str | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validate_models(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValueError("OpenCode model API must return a non-empty data array.")
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"Model entry {index} is not an object.")
        provider_id, model_id = item.get("providerID"), item.get("id")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError(f"Model entry {index} has no valid providerID.")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError(f"Model entry {index} has no valid id.")
        qualified_id = f"{provider_id}/{model_id}"
        if qualified_id in seen:
            raise ValueError(f"Duplicate provider-qualified model ID: {qualified_id}")
        seen.add(qualified_id)
        models.append(item)
    return models


_SENSITIVE_MODEL_FIELDS = {
    "apikey", "accesskey", "accesstoken", "refreshtoken", "idtoken",
    "secret", "clientsecret", "appsecret", "password", "passwd",
    "authorization", "proxyauthorization", "cookie", "setcookie",
    "credential", "credentials", "privatekey", "privatekeypem",
    "headers", "auth", "authentication", "env", "environment",
}


def _sanitize_model_records(models: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Remove credential-bearing fields recursively before a model snapshot is cached."""
    removed = 0

    def clean(value: Any) -> Any:
        nonlocal removed
        if isinstance(value, dict):
            safe: dict[str, Any] = {}
            for key, item in value.items():
                normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
                sensitive = (
                    normalized in _SENSITIVE_MODEL_FIELDS
                    or normalized.endswith(("apikey", "accesstoken", "refreshtoken", "clientsecret", "appsecret", "password", "credential"))
                )
                if sensitive:
                    removed += 1
                    continue
                safe[key] = clean(item)
            return safe
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return [clean(model) for model in models], removed


def _canonical_sha256(models: list[dict[str, Any]]) -> str:
    encoded = json.dumps(models, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(temp_name, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 32} and attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _read_cache(cache_path: Path, metadata_path: Path) -> tuple[list[dict[str, Any]], str | None]:
    with cache_path.open("r", encoding="utf-8") as stream:
        models = _validate_models(json.load(stream))
    models, removed_credentials = _sanitize_model_records(models)
    if removed_credentials:
        # Replace a legacy/raw cache on disk as soon as it is read; never leave
        # credential-bearing fields behind when falling back to stale metadata.
        _atomic_write_json(cache_path, models)
    fetched_at = None
    try:
        with metadata_path.open("r", encoding="utf-8") as stream:
            metadata = json.load(stream)
        if isinstance(metadata, dict) and isinstance(metadata.get("fetched_at"), str):
            fetched_at = metadata["fetched_at"]
    except (OSError, json.JSONDecodeError):
        pass
    return models, fetched_at


def _redact(value: str) -> str:
    import re
    value = re.sub(
        r"(?i)(access_token|appsecret|app_secret|cookie|authorization|token)(\s*[=:]\s*)[^&\s,;]+",
        r"\1\2[REDACTED]", value or "",
    )
    return re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", value)


def _parse_cli_semver(folder_name: str) -> tuple[int, int, int]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", folder_name or "")
    if not match:
        return (0, 0, 0)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def discover_opencode_cli() -> str | None:
    """Resolve OpenCode CLI from OPENCODE_CLI_PATH, Desktop CLI dir (latest semver), or PATH."""
    configured = os.environ.get("OPENCODE_CLI_PATH", "").strip().strip('"')
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())

    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        cli_root = Path(appdata) / "ai.opencode.desktop" / "cli"
        if cli_root.is_dir():
            candidates: list[tuple[tuple[int, int, int], float, Path]] = []
            for entry in cli_root.iterdir():
                if not entry.is_dir():
                    continue
                exe = entry / "opencode-cli.exe"
                if exe.is_file():
                    candidates.append((_parse_cli_semver(entry.name), entry.stat().st_mtime, exe))
            if candidates:
                candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
                return str(candidates[0][2].resolve())

    return shutil.which("opencode")


def _resolve_cli(cli_executable: str | None = None) -> str:
    if cli_executable:
        return str(cli_executable)
    executable = discover_opencode_cli()
    if not executable:
        raise ModelCatalogError(
            "OpenCode CLI was not found (checked OPENCODE_CLI_PATH, OpenCode Desktop CLI, and PATH)."
        )
    return executable


def _command(executable: str, arguments: list[str]) -> list[str]:
    path = Path(executable)
    if os.name == "nt" and path.suffix.lower() in {".cmd", ".bat"}:
        command_line = subprocess.list2cmdline([str(path), *arguments])
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command_line]
    return [str(path), *arguments]


def _query_project_models(
    project_root: Path,
    *,
    timeout_seconds: int,
    cli_executable: str | None = None,
    cli_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    max_attempts: int = 3,
    retry_delay_seconds: float = 1.0,
) -> list[dict[str, Any]]:
    executable = _resolve_cli(cli_executable)
    query = urlencode({"location[directory]": str(project_root)})
    request_path = f"{API_PATH}?{query}"
    last_exc: Exception | None = None
    attempts = max(1, int(max_attempts))
    for round_index in range(attempts):
        for arguments in (
            ["api", "--standalone", "GET", request_path],
            ["api", "GET", request_path],
        ):
            try:
                if cli_runner is not None:
                    completed = cli_runner(executable, arguments, timeout=timeout_seconds, cwd=project_root)
                else:
                    environment = os.environ.copy()
                    environment["PWD"] = str(project_root)
                    completed = subprocess.run(
                        _command(executable, arguments),
                        cwd=str(project_root),
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout_seconds,
                        check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
                    )
                if completed.returncode != 0:
                    detail = _redact((completed.stderr or "")[-1200:])
                    raise RuntimeError(
                        "OpenCode project model API request failed"
                        + (f": {detail}" if detail else f" (exit code {completed.returncode})")
                    )
                try:
                    payload = json.loads(completed.stdout or "")
                except json.JSONDecodeError as exc:
                    raise ValueError("OpenCode model API did not return valid JSON.") from exc
                data = payload.get("data") if isinstance(payload, dict) else payload
                return _validate_models(data)
            except Exception as exc:
                last_exc = exc
        retryable = isinstance(last_exc, (RuntimeError, subprocess.TimeoutExpired, OSError)) or (
            isinstance(last_exc, ValueError)
            and (
                "non-empty data array" in str(last_exc)
                or "did not return valid JSON" in str(last_exc)
            )
        )
        if round_index + 1 < attempts and retryable and retry_delay_seconds > 0:
            time.sleep(retry_delay_seconds)
        elif not retryable:
            break
    assert last_exc is not None
    raise last_exc


def load_model_catalog(
    cache_path: str | Path,
    metadata_path: str | Path | None = None,
    *,
    project_root: str | Path | None = None,
    timeout_seconds: int = 30,
    cli_executable: str | None = None,
    cli_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> ModelCatalogSnapshot:
    """Read this project's effective enabled chat models from OpenCode's Model API."""
    cache_path = Path(cache_path)
    metadata_path = Path(metadata_path) if metadata_path else cache_path.with_name("models.meta.json")
    root = Path(project_root or Path.cwd()).resolve()
    attempted_at = _utc_now()
    try:
        models = _query_project_models(
            root, timeout_seconds=timeout_seconds,
            cli_executable=cli_executable, cli_runner=cli_runner,
        )
        models, redacted_fields_count = _sanitize_model_records(models)
        fetched_at = _utc_now()
        snapshot_hash = _canonical_sha256(models)
        _atomic_write_json(cache_path, models)
        metadata = {
            "schema_version": 1,
            "api_path": API_PATH,
            "scope": "project_enabled_chat_models",
            "fetched_at": fetched_at,
            "last_attempt_at": attempted_at,
            "model_count": len(models),
            "redacted_fields_count": redacted_fields_count,
            "snapshot_sha256": snapshot_hash,
            "source": "live",
        }
        warning = None
        try:
            _atomic_write_json(metadata_path, metadata)
        except OSError as exc:
            warning = f"Model catalogue refreshed, but metadata sidecar could not be written: {exc}"
        return ModelCatalogSnapshot(
            models=models, source="live", fetched_at=fetched_at,
            attempted_at=attempted_at, snapshot_sha256=snapshot_hash, warning=warning,
        )
    except Exception as live_error:
        try:
            models, cached_fetched_at = _read_cache(cache_path, metadata_path)
        except Exception as cache_error:
            raise ModelCatalogError(
                "OpenCode project model discovery failed and no valid cached project catalogue is available. "
                f"Live error: {live_error}; cache error: {cache_error}"
            ) from live_error
        return ModelCatalogSnapshot(
            models=models, source="stale_cache", fetched_at=cached_fetched_at,
            attempted_at=attempted_at, snapshot_sha256=_canonical_sha256(models),
            warning=f"Live OpenCode project model query failed; reused last valid cache: {_redact(str(live_error))}",
        )
