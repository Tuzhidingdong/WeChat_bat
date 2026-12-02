from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode
from urllib.request import Request, urlopen


API_URL = "https://opencode.ai/inference/go/v1/models"
USER_AGENT = "wechat-control-model-governance/1.0"
PROJECT_MODEL_API_PATH = "/api/model"


class ModelCatalogError(RuntimeError):
    """Raised when neither a valid live model catalog nor a usable cache is available."""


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
        raise ValueError("Model catalog must contain a non-empty data array.")

    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"Model entry {index} is not an object.")
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError(f"Model entry {index} has no valid id.")
        if model_id in seen:
            raise ValueError(f"Duplicate model id in catalog: {model_id}")
        seen.add(model_id)
        models.append(item)
    return models


def _canonical_sha256(models: list[dict[str, Any]]) -> str:
    encoded = json.dumps(
        models, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _read_cache(cache_path: Path, metadata_path: Path) -> tuple[list[dict[str, Any]], str | None]:
    with cache_path.open("r", encoding="utf-8") as stream:
        models = _validate_models(json.load(stream))

    fetched_at: str | None = None
    try:
        with metadata_path.open("r", encoding="utf-8") as stream:
            metadata = json.load(stream)
        if isinstance(metadata, dict):
            value = metadata.get("fetched_at")
            fetched_at = value if isinstance(value, str) else None
    except (OSError, json.JSONDecodeError):
        pass
    return models, fetched_at


def load_model_catalog(
    cache_path: str | Path,
    metadata_path: str | Path | None = None,
    api_url: str = API_URL,
    timeout_seconds: int = 30,
    opener: Callable[..., Any] | None = None,
) -> ModelCatalogSnapshot:
    """Refresh the Go model directory and reuse the last valid cache on failure."""
    cache_path = Path(cache_path)
    metadata_path = Path(metadata_path) if metadata_path else cache_path.with_name(
        "go_models_cost.meta.json"
    )
    attempted_at = _utc_now()
    request = Request(
        api_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    open_request = opener or urlopen

    try:
        with open_request(request, timeout=timeout_seconds) as response:
            payload = json.load(response)

        if not isinstance(payload, dict):
            raise ValueError("Model catalog response is not a JSON object.")
        models = _validate_models(payload.get("data"))
        fetched_at = _utc_now()
        snapshot_hash = _canonical_sha256(models)

        # Preserve complete model objects and only replace the cache after validation.
        _atomic_write_json(cache_path, models)
        metadata = {
            "schema_version": 1,
            "api_url": api_url,
            "fetched_at": fetched_at,
            "last_attempt_at": attempted_at,
            "model_count": len(models),
            "snapshot_sha256": snapshot_hash,
            "source": "live",
        }
        warning = None
        try:
            _atomic_write_json(metadata_path, metadata)
        except OSError as exc:
            warning = f"Catalog refreshed, but metadata sidecar could not be written: {exc}"

        return ModelCatalogSnapshot(
            models=models,
            source="live",
            fetched_at=fetched_at,
            attempted_at=attempted_at,
            snapshot_sha256=snapshot_hash,
            warning=warning,
        )
    except Exception as live_error:
        try:
            models, cached_fetched_at = _read_cache(cache_path, metadata_path)
        except Exception as cache_error:
            raise ModelCatalogError(
                "OpenCode Go model query failed and no valid cached catalog is available. "
                f"Live error: {live_error}; cache error: {cache_error}"
            ) from live_error

        return ModelCatalogSnapshot(
            models=models,
            source="stale_cache",
            fetched_at=cached_fetched_at,
            attempted_at=attempted_at,
            snapshot_sha256=_canonical_sha256(models),
            warning=f"Live model query failed; reused last valid cache: {live_error}",
        )


_SENSITIVE_MODEL_FIELDS = {
    "apikey", "accesskey", "accesstoken", "refreshtoken", "idtoken",
    "secret", "clientsecret", "appsecret", "password", "passwd",
    "authorization", "proxyauthorization", "cookie", "setcookie",
    "credential", "credentials", "privatekey", "privatekeypem",
    "headers", "auth", "authentication", "env", "environment",
}


def _validate_project_models(value: Any) -> list[dict[str, Any]]:
    """Validate the Project Model API payload: every entry needs a provider identity."""
    if not isinstance(value, list) or not value:
        raise ValueError("OpenCode project model API must return a non-empty data array.")
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"Model entry {index} is not an object.")
        provider_id = item.get("providerID")
        model_id = item.get("id")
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


def _sanitize_model_records(models: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Strip credential-bearing fields before a model snapshot is cached or logged."""
    removed = 0

    def clean(value: Any) -> Any:
        nonlocal removed
        if isinstance(value, dict):
            safe: dict[str, Any] = {}
            for key, item in value.items():
                normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
                if normalized in _SENSITIVE_MODEL_FIELDS or normalized.endswith(
                    ("apikey", "accesstoken", "refreshtoken", "clientsecret", "appsecret",
                     "password", "credential")
                ):
                    removed += 1
                    continue
                safe[key] = clean(item)
            return safe
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return [clean(model) for model in models], removed


def _redact(value: str) -> str:
    text = re.sub(
        r"(?i)(access_token|appsecret|app_secret|cookie|authorization|token)(\s*[=:]\s*)[^&\s,;]+",
        r"\1\2[REDACTED]",
        value or "",
    )
    return re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", text)


def _project_cli_command(executable: str, arguments: list[str]) -> list[str]:
    path = Path(executable)
    if os.name == "nt" and path.suffix.lower() in {".cmd", ".bat"}:
        command_line = subprocess.list2cmdline([str(path), *arguments])
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command_line]
    return [str(path), *arguments]


def resolve_opencode_cli(cli_executable: str | None = None) -> str:
    """Resolve the OpenCode CLI executable without ever guessing an unknown path."""
    if cli_executable:
        return str(cli_executable)
    configured = os.environ.get("OPENCODE_CLI_PATH", "").strip().strip('"')
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        raise ModelCatalogError("Configured OPENCODE_CLI_PATH does not point to a file.")
    executable = shutil.which("opencode")
    if not executable:
        raise ModelCatalogError("OpenCode CLI was not found on PATH.")
    return executable


def query_project_models(
    project_root: Path,
    *,
    timeout_seconds: int = 30,
    cli_executable: str | None = None,
    cli_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> list[dict[str, Any]]:
    """Query this project's effective enabled chat models through the OpenCode CLI API."""
    executable = resolve_opencode_cli(cli_executable)
    query = urlencode({"location[directory]": str(project_root)})
    request_path = f"{PROJECT_MODEL_API_PATH}?{query}"
    arguments = ["api", "--standalone", "GET", request_path]
    root = Path(project_root)

    if cli_runner is not None:
        completed = cli_runner(executable, arguments, timeout=timeout_seconds, cwd=root)
    else:
        environment = os.environ.copy()
        environment["PWD"] = str(root)
        completed = subprocess.run(
            _project_cli_command(executable, arguments),
            cwd=str(root),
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
        raise ValueError("OpenCode project model API did not return valid JSON.") from exc
    data = payload.get("data") if isinstance(payload, dict) else payload
    return _validate_project_models(data)


def load_project_model_catalog(
    cache_path: str | Path,
    metadata_path: str | Path | None = None,
    *,
    project_root: str | Path | None = None,
    timeout_seconds: int = 30,
    cli_executable: str | None = None,
    cli_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> ModelCatalogSnapshot:
    """Refresh the Project Model API list and reuse the last valid cache on failure."""
    cache_path = Path(cache_path)
    metadata_path = Path(metadata_path) if metadata_path else cache_path.with_name(
        "project_models.meta.json"
    )
    root = Path(project_root or Path.cwd()).resolve()
    attempted_at = _utc_now()

    try:
        models = query_project_models(
            root,
            timeout_seconds=timeout_seconds,
            cli_executable=cli_executable,
            cli_runner=cli_runner,
        )
        models, redacted_fields_count = _sanitize_model_records(models)
        fetched_at = _utc_now()
        snapshot_hash = _canonical_sha256(models)

        _atomic_write_json(cache_path, models)
        metadata = {
            "schema_version": 1,
            "api_path": PROJECT_MODEL_API_PATH,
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
            warning = f"Project model catalogue refreshed, but metadata sidecar failed: {exc}"

        return ModelCatalogSnapshot(
            models=models,
            source="live",
            fetched_at=fetched_at,
            attempted_at=attempted_at,
            snapshot_sha256=snapshot_hash,
            warning=warning,
        )
    except Exception as live_error:
        try:
            with cache_path.open("r", encoding="utf-8") as stream:
                models = _validate_project_models(json.load(stream))
            models, removed_credentials = _sanitize_model_records(models)
            if removed_credentials:
                _atomic_write_json(cache_path, models)
            cached_fetched_at = None
            try:
                with metadata_path.open("r", encoding="utf-8") as stream:
                    metadata = json.load(stream)
                if isinstance(metadata, dict) and isinstance(metadata.get("fetched_at"), str):
                    cached_fetched_at = metadata["fetched_at"]
            except (OSError, json.JSONDecodeError):
                pass
        except Exception as cache_error:
            raise ModelCatalogError(
                "OpenCode project model discovery failed and no valid cached project catalogue "
                f"is available. Live error: {_redact(str(live_error))}; cache error: {_redact(str(cache_error))}"
            ) from live_error

        return ModelCatalogSnapshot(
            models=models,
            source="stale_cache",
            fetched_at=cached_fetched_at,
            attempted_at=attempted_at,
            snapshot_sha256=_canonical_sha256(models),
            warning=f"Live OpenCode project model query failed; reused last valid cache: {_redact(str(live_error))}",
        )
