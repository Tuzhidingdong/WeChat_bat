"""Direct OpenCode CLI process adapter.

This module deliberately has no dependency on Antigravity, MCP, or a separate
Worker service. It exposes a local CLIENT interface while each Worker executes
as an ordinary OpenCode CLI subprocess.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import re
import sys
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.opencode_model_catalog import discover_opencode_cli, is_valid_qualified_model_id
from scripts.opencode_model_router import load_runtime_model_routes

MINIMUM_CLI_VERSION = (2, 2, 5)
AGENT_ID = "wechat-worker"
TRANSLATOR_AGENT_ID = "wechat-translator"


def _agent_id_for_role(role: str | None) -> str:
    return TRANSLATOR_AGENT_ID if (role or "").strip().lower() == "translator" else AGENT_ID
TERMINAL_STATES = {"completed", "failed", "interrupted"}
_JOB_ID_RE = re.compile(r"^cli-[0-9a-f]{32}$")
_VERSION_RE = re.compile(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?!\d)")
_EXPECTED_TRANSLATOR_RULES = (
    ("*", "*", "deny"),
    ("external_directory", "*", "deny"),
    ("read", "**/translation_context.json", "allow"),
    ("read", "translation_context.json", "allow"),
)
_EXPECTED_AGENT_RULES = (
    ("*", "*", "deny"),
    ("read", "*", "allow"),
    ("glob", "*", "allow"),
    ("external_directory", "*", "deny"),
    ("read", "config/accounts.json", "deny"),
    ("read", "config/browser.json", "deny"),
    ("read", "config/windows_runtime.json", "deny"),
    ("read", "**/accounts.json", "deny"),
    ("read", "**/browser.json", "deny"),
    ("read", "data/runtime/**", "deny"),
    ("read", ".git/**", "deny"),
    ("read", "data/browser-profiles/**", "deny"),
    ("read", ".env", "deny"),
    ("read", ".env.*", "deny"),
    ("read", "**/.env", "deny"),
    ("read", "**/.env.*", "deny"),
)


class OpenCodeCLIError(RuntimeError):
    """Raised when the local OpenCode CLI cannot safely execute a Worker."""


class ModelNotAuthorizedError(OpenCodeCLIError, ValueError):
    """Deterministic rejection before a CLI Job or subprocess is created."""

    code = "MODEL_NOT_AUTHORIZED_PRE_SUBMISSION"
    job_created = False
    subprocess_started = False

    def __init__(self, role: str, model_id: str, reason: str, context: dict[str, Any] | None = None):
        self.role = str(role or "").strip().lower()
        self.model_id = str(model_id or "")
        self.reason = str(reason or "model_not_in_authorized_route")
        self.authorization_context = dict(context) if isinstance(context, dict) else None
        super().__init__(
            f"{self.code}: role={self.role!r}, model_id={self.model_id!r}, reason={self.reason}; "
            "no CLI Job was created and no subprocess was started."
        )


def _worker_artifact_identity(record: dict[str, Any]) -> dict[str, str]:
    from scripts.worker_artifacts import worker_artifact_identity_from_job
    return worker_artifact_identity_from_job(record)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_ignoring_trailing_whitespace(data: bytes) -> str:
    return hashlib.sha256(data.rstrip()).hexdigest()


def release_completed_job_result_claims(
    project_root: str | Path,
    claimed_result_path: str | Path,
    *,
    archived_result_path: str | Path,
    expected_sha256: str | None = None,
) -> list[str]:
    """Repoint completed job records whose output path is being reused.

    A Reviewer quality-fail round archives ``review_report.md`` to a round-specific
    file and reuses the fixed path for the next attempt. A completed CLI Job still
    claims that fixed path, which blocks a new dispatch. This helper only releases
    jobs whose verified output is preserved in their own job directory and whose
    recovered output hash matches the archived copy. The evidence files are never
    deleted; only the ``result_path`` pointer is updated, with an audit record.
    """
    root = Path(project_root).resolve()
    claimed_key = os.path.normcase(str(Path(claimed_result_path).resolve()))
    archived = Path(archived_result_path).resolve()
    try:
        archived_bytes = archived.read_bytes()
    except OSError:
        return []
    archived_sha = _sha256(archived_bytes)
    archived_normalized_sha = _sha256_ignoring_trailing_whitespace(archived_bytes)
    if expected_sha256 and expected_sha256 not in (archived_sha, archived_normalized_sha):
        return []

    released: list[str] = []
    jobs_root = root / "data" / "runtime" / "opencode" / "cli_jobs"
    if not jobs_root.is_dir():
        return released
    for job_dir in sorted(jobs_root.iterdir()):
        if not job_dir.is_dir():
            continue
        record_path = job_dir / "job.json"
        if not record_path.is_file():
            continue
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict) or record.get("state") != "completed":
            continue
        original_result_path = str(record.get("result_path") or "")
        if os.path.normcase(str(Path(original_result_path).resolve())) != claimed_key:
            continue
        receipt_path = job_dir / "recovery_receipt.json"
        recovered_path = job_dir / "recovered_result.md"
        evidence_source = "job_local_recovery"
        if not receipt_path.is_file() or not recovered_path.is_file():
            # A quality-fail round archives the report before the supervisor has
            # written the job-local recovery copy. The completed job record
            # already carries the hash verified at completion time; use it as
            # evidence instead of skipping this otherwise verified job.
            evidence_source = "job_final_text_sha256"
            record_sha = str(record.get("final_text_sha256") or "")
            if record_sha not in (archived_sha, archived_normalized_sha):
                continue
        else:
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(receipt, dict):
                continue
            receipt_sha = str(receipt.get("output_sha256") or "")
            try:
                recovered_bytes = recovered_path.read_bytes()
            except OSError:
                continue
            recovered_sha = _sha256(recovered_bytes)
            recovered_normalized_sha = _sha256_ignoring_trailing_whitespace(recovered_bytes)
            # The archived round report and the job-local recovery copy can differ
            # by a single trailing newline. Compare both exact and normalized hashes.
            if receipt_sha not in (recovered_sha, recovered_normalized_sha):
                continue
            if archived_normalized_sha != recovered_normalized_sha:
                continue

        updated = dict(record)
        updated["original_result_path"] = original_result_path
        updated["result_path"] = str(archived)
        updated["result_path_released_at"] = _now()
        updated["result_path_release_reason"] = "quality_fail_report_archived"
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".job.json.", suffix=".tmp", dir=str(job_dir))
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(updated, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, record_path)
            temporary = None
        except OSError:
            continue
        finally:
            if temporary and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        audit = {
            "schema_version": 1,
            "release_type": "COMPLETED_JOB_RESULT_PATH_RELEASED",
            "job_id": str(record.get("job_id") or job_dir.name),
            "released_at": updated["result_path_released_at"],
            "reason": updated["result_path_release_reason"],
            "original_result_path": original_result_path,
            "archived_result_path": str(archived),
            "output_sha256": archived_sha,
            "evidence_source": evidence_source,
            "receipt_path": str(receipt_path) if evidence_source == "job_local_recovery" else None,
            "recovered_result_path": str(recovered_path) if evidence_source == "job_local_recovery" else None,
        }
        try:
            (job_dir / "result_path_release.json").write_text(
                json.dumps(audit, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        released.append(job_dir.name)
    return released


def _atomic_create_bytes(path: Path, value: bytes) -> bool:
    """Atomically create a file without replacing an existing path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
            return True
        except FileExistsError:
            return False
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass



def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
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


def _atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _redact(value: str) -> str:
    value = re.sub(
        r"(?i)(access_token|appsecret|app_secret|cookie|authorization|token)(\s*[=:]\s*)[^&\s,;]+",
        r"\1\2[REDACTED]",
        value or "",
    )
    value = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", value)
    return value


def resolve_cli() -> str | None:
    return discover_opencode_cli()


def cli_model_id(model_id: str, authorized_model_ids) -> str:
    """Accept only an exact provider-qualified ID from the shared role route."""
    value = str(model_id or "").strip()
    if not value:
        raise ValueError("Worker model_id is empty.")
    if "/" not in value:
        raise ValueError("OpenCode model ID must be provider-qualified as provider/model.")
    allowed = {str(item).strip() for item in authorized_model_ids if str(item).strip()}
    if value not in allowed:
        raise ValueError(
            f"Model '{value}' is not authorized by the current OpenCode project catalogue and role policy."
        )
    return value


def _command(executable: str, arguments: list[str]) -> list[str]:
    path = Path(executable)
    if os.name == "nt" and path.suffix.lower() in {".cmd", ".bat"}:
        command_line = subprocess.list2cmdline([str(path), *arguments])
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command_line]
    return [str(path), *arguments]


def _run_capture(
    executable: str,
    arguments: list[str],
    timeout: int = 30,
    cwd: str | Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    if extra_env:
        environment.update(extra_env)
        if "OPENCODE_CONFIG_CONTENT" in extra_env:
            # Do not let an inherited permission override weaken the verified policy.
            environment.pop("OPENCODE_PERMISSION", None)
    if cwd is not None:
        # OpenCode v2 resolves the run location from PWD before process.cwd().
        # PowerShell may preserve a stale inherited PWD, so pin it to this job.
        environment["PWD"] = str(Path(cwd).resolve())
    return subprocess.run(
        _command(executable, arguments),
        cwd=str(cwd) if cwd is not None else None,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )


def _worker_permission_config() -> dict[str, Any]:
    return {
        "$schema": "https://opencode.ai/config.json",
        "permissions": [
            {"action": action, "resource": resource, "effect": effect}
            for action, resource, effect in _EXPECTED_AGENT_RULES
        ],
    }


def _verify_effective_worker_permissions(executable: str, root: Path) -> None:
    """Verify the CLI's resolved config contains the exact deny-by-default policy.

    The resolved config can contain unrelated local settings or secrets. Never
    include its raw output in logs or exception messages.
    """
    try:
        result = _run_capture(
            executable,
            ["debug", "--standalone", "config"],
            timeout=30,
            cwd=root,
            extra_env={
                "OPENCODE_CONFIG_CONTENT": json.dumps(
                    _worker_permission_config(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            },
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OpenCodeCLIError(
            "Could not verify OpenCode's resolved read-only permission policy; Worker dispatch is blocked."
        ) from exc
    if result.returncode != 0:
        raise OpenCodeCLIError(
            "OpenCode could not resolve its effective permission configuration; Worker dispatch is blocked."
        )
    try:
        entries = json.loads(result.stdout or "")
    except json.JSONDecodeError as exc:
        raise OpenCodeCLIError(
            "OpenCode debug config did not return parseable JSON; effective permissions cannot be verified."
        ) from exc
    # v2.2.5 debug config returns Config.Entry[] in source precedence order.
    # Config.latest(entries, "permissions") selects the last document that
    # actually defines this field. A managed override therefore fails closed.
    effective_permissions = None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "document":
                continue
            info = entry.get("info")
            if isinstance(info, dict) and "permissions" in info:
                effective_permissions = info.get("permissions")
    expected = _worker_permission_config()["permissions"]
    if effective_permissions != expected:
        raise OpenCodeCLIError(
            "OpenCode's resolved permissions do not match the approved read/glob-only policy; Worker dispatch is blocked."
        )


def preflight(project_root: str | Path) -> dict[str, Any]:
    """Check CLI version, automation flags, and the project Worker Agent."""
    root = Path(project_root).resolve()
    executable = resolve_cli()
    if not executable:
        raise OpenCodeCLIError(
            "OpenCode CLI was not found on PATH. Install it or set OPENCODE_CLI_PATH."
        )

    version_result = _run_capture(executable, ["--version"])
    if version_result.returncode != 0:
        raise OpenCodeCLIError(
            "OpenCode CLI version check failed: " + _redact(version_result.stderr[-1200:])
        )
    version_match = _VERSION_RE.search(version_result.stdout + " " + version_result.stderr)
    if not version_match:
        raise OpenCodeCLIError("Could not parse the OpenCode CLI version.")
    version = tuple(int(part) for part in version_match.groups())
    if version < MINIMUM_CLI_VERSION:
        raise OpenCodeCLIError(
            f"OpenCode CLI {version_match.group(0)} is too old; "
            f"version {'.'.join(map(str, MINIMUM_CLI_VERSION))} or newer is required."
        )

    help_result = _run_capture(executable, ["run", "--help"])
    if help_result.returncode != 0:
        raise OpenCodeCLIError(
            "OpenCode run --help failed: " + _redact(help_result.stderr[-1200:])
        )
    help_text = help_result.stdout + "\n" + help_result.stderr
    required_flags = ("--format", "--model", "--agent", "--file", "--standalone")
    missing = [flag for flag in required_flags if flag not in help_text]
    if missing:
        raise OpenCodeCLIError(
            "OpenCode CLI is missing required automation flags: " + ", ".join(missing)
        )

    session_help = _run_capture(executable, ["session", "--help"])
    if session_help.returncode != 0:
        raise OpenCodeCLIError(
            "OpenCode session --help failed; session export is required for safe recovery: "
            + _redact(session_help.stderr[-1200:])
        )
    session_help_text = session_help.stdout + "\n" + session_help.stderr
    if not re.search(r"(?i)\bexport\b", session_help_text):
        raise OpenCodeCLIError(
            "OpenCode CLI does not advertise session export; safe completion recovery is unavailable."
        )
    agent_path = root / ".opencode" / "agents" / f"{AGENT_ID}.md"
    if not agent_path.is_file():
        raise OpenCodeCLIError(f"Required restricted Worker Agent is missing: {agent_path}")
    agent_policy_sha256 = _validate_worker_agent(agent_path)
    _verify_effective_worker_permissions(executable, root)

    return {
        "engine": "opencode_cli",
        "executable": str(Path(executable).resolve()) if Path(executable).exists() else executable,
        "version": version_match.group(0),
        "model_catalog": "project_effective_provider_registry",
        "agent_id": AGENT_ID,
        "agent_path": str(agent_path),
        "agent_policy_sha256": agent_policy_sha256,
        "standalone": True,
        "structured_output": "jsonl",
        "minimum_version": ".".join(map(str, MINIMUM_CLI_VERSION)),
    }


def _validate_worker_agent(agent_path: Path, agent_id: str | None = None) -> str:
    """Fail closed unless the project Agent has the exact approved policy for its role."""
    try:
        raw = agent_path.read_bytes()
        content = raw.decode("utf-8").replace(chr(13) + chr(10), chr(10))
    except (OSError, UnicodeDecodeError) as exc:
        raise OpenCodeCLIError(f"Restricted Worker Agent is unreadable: {agent_path}") from exc
    if not content.startswith("---" + chr(10)):
        raise OpenCodeCLIError("Restricted Worker Agent has no valid YAML frontmatter.")
    end = content.find(chr(10) + "---" + chr(10), 4)
    if end < 0:
        raise OpenCodeCLIError("Restricted Worker Agent has no closing YAML frontmatter marker.")
    frontmatter = content[4:end]
    if "mode: primary" not in frontmatter.splitlines():
        raise OpenCodeCLIError("Restricted Worker Agent must use mode: primary.")
    if "permissions:" not in frontmatter.splitlines():
        raise OpenCodeCLIError("Restricted Worker Agent must declare V2 permissions.")
    if frontmatter.splitlines().count("mode: primary") != 1:
        raise OpenCodeCLIError("Restricted Worker Agent must declare mode: primary exactly once.")
    if frontmatter.splitlines().count("permissions:") != 1:
        raise OpenCodeCLIError("Restricted Worker Agent must declare permissions exactly once.")
    rules = []
    current = None
    description_seen = False
    for line in frontmatter.splitlines():
        if not line.strip():
            continue
        if line.startswith("description: ") and not description_seen:
            description_seen = True
            continue
        if line in {"mode: primary", "permissions:"}:
            continue
        if line.startswith("  - action: "):
            if current is not None:
                rules.append((current.get("action"), current.get("resource"), current.get("effect")))
            current = {"action": line.split(":", 1)[1].strip().strip('"').strip("'")}
        elif current is not None and line.startswith("    resource: "):
            current["resource"] = line.split(":", 1)[1].strip().strip('"').strip("'")
        elif current is not None and line.startswith("    effect: "):
            current["effect"] = line.split(":", 1)[1].strip()
        else:
            raise OpenCodeCLIError(
                "Restricted Worker Agent contains an unapproved frontmatter field or permission entry."
            )
    if current is not None:
        rules.append((current.get("action"), current.get("resource"), current.get("effect")))
    if not description_seen:
        raise OpenCodeCLIError("Restricted Worker Agent description is missing.")
    expected_id = agent_id or (
        TRANSLATOR_AGENT_ID if agent_path.name == f"{TRANSLATOR_AGENT_ID}.md" else AGENT_ID
    )
    if expected_id == TRANSLATOR_AGENT_ID:
        if agent_path.name != f"{TRANSLATOR_AGENT_ID}.md":
            raise OpenCodeCLIError(
                f"Agent ID and path mismatch: expected {TRANSLATOR_AGENT_ID}.md, got {agent_path.name}"
            )
        if tuple(rules) != _EXPECTED_TRANSLATOR_RULES:
            raise OpenCodeCLIError(
                "Restricted Translator Agent permissions differ from the approved glossary-read-only policy; "
                "Worker dispatch is blocked."
            )
    else:
        if agent_path.name != f"{AGENT_ID}.md":
            raise OpenCodeCLIError(
                f"Agent ID and path mismatch: expected {AGENT_ID}.md, got {agent_path.name}"
            )
        if tuple(rules) != _EXPECTED_AGENT_RULES:
            raise OpenCodeCLIError(
                "Restricted Worker Agent permissions differ from the approved read/glob-only policy; "
                "Worker dispatch is blocked."
            )
    return _sha256(raw)


def _resolve_project_output_path(root: Path, value: str | Path | None, label: str) -> str | None:
    if value is None or not str(value).strip():
        return None
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise OpenCodeCLIError(
            f"Worker {label} must remain inside the project root: {resolved}"
        ) from exc
    return str(resolved)


def available() -> bool:
    return bool(resolve_cli())


def _read_events(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if not path.is_file():
        return events
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    events.append(value)
    except OSError:
        return []
    return events


def _session_id(events: list[dict[str, Any]]) -> str | None:
    for event in events:
        value = event.get("sessionID") or event.get("session_id") or event.get("sessionId")
        if isinstance(value, str) and value.startswith("ses_"):
            return value
    return None


def _last_message_id(events: list[dict[str, Any]]) -> str | None:
    last_id: str | None = None
    for event in events:
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        cand = (
            part.get("messageID")
            or part.get("message_id")
            or event.get("messageID")
            or event.get("message_id")
        )
        if isinstance(cand, str) and cand.strip():
            last_id = cand.strip()
    return last_id


def _final_text(events: list[dict[str, Any]]) -> str:
    """Reassemble all text parts from the final assistant message in CLI JSONL."""
    entries: list[tuple[str | None, str]] = []
    last_message_id: str | None = None
    for event in events:
        if event.get("type") != "text":
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        value = part.get("text")
        if not isinstance(value, str) or not value.strip():
            continue
        message_id = part.get("messageID") or part.get("message_id")
        message_id = message_id if isinstance(message_id, str) and message_id else None
        entries.append((message_id, value))
        if message_id:
            last_message_id = message_id

    if not entries:
        return ""
    if last_message_id:
        final_parts = [value for message_id, value in entries if message_id == last_message_id]
        return "\n".join(final_parts).strip()
    # Older/custom event producers may omit message IDs. Preserve the legacy
    # fallback rather than concatenating potentially unrelated assistant turns.
    return entries[-1][1].strip()


def _usage(events: list[dict[str, Any]]) -> dict[str, Any]:
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cost_usd": 0.0,
    }
    found = False
    finish_count = 0
    finished_events = [event for event in events if event.get("type") == "step_finish"]
    selected_events = finished_events or [event for event in events if event.get("type") == "result"]
    for event in selected_events:
        part = event.get("part") if isinstance(event.get("part"), dict) else event
        tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        for source, target in (
            ("input", "input_tokens"),
            ("output", "output_tokens"),
            ("reasoning", "reasoning_tokens"),
        ):
            value = tokens.get(source)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                totals[target] += int(value)
                found = True
        for source, target in (("read", "cache_read_tokens"), ("write", "cache_write_tokens")):
            value = cache.get(source)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                totals[target] += int(value)
                found = True
        cost = part.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            totals["cost_usd"] += float(cost)
            found = True
        if event.get("type") == "step_finish":
            finish_count += 1
    if not found:
        return {}
    totals["finish_event_count"] = finish_count
    return totals


def _terminal_reason(events: list[dict[str, Any]]) -> str | None:
    reasons = []
    for event in events:
        if event.get("type") == "step_finish":
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            reason = part.get("reason")
            if isinstance(reason, str):
                reasons.append(reason.casefold())
    return reasons[-1] if reasons else None



def _session_export_summary(
    executable: str,
    session_id: str | None,
    project_root: Path | None = None,
    *,
    target_message_id: str | None = None,
) -> dict[str, Any]:
    """Read authoritative final assistant state and session usage without persisting a transcript."""
    if not session_id or not session_id.startswith("ses_"):
        return {}
    try:
        exported = _run_capture(
            executable, ["session", "export", session_id], timeout=45, cwd=project_root
        )
        if exported.returncode != 0:
            return {}
        payload = json.loads(exported.stdout or "{}")
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}

    session_info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    assistant_messages = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        # OpenCode v2.2.5 SessionTransfer.Data contains SessionMessage.Info
        # records directly: {type: "assistant", content: [...], tokens, ...}.
        # Keep compatibility with the older {info: {role}, parts: [...]} form.
        info = message.get("info") if isinstance(message.get("info"), dict) else message
        message_type = info.get("role") or info.get("type") or message.get("type")
        if message_type != "assistant":
            continue
        msg_id = info.get("id") or message.get("id")
        content = message.get("content")
        parts = content if isinstance(content, list) else message.get("parts")
        if not isinstance(parts, list):
            parts = []
        text_parts = [
            part.get("text")
            for part in parts
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ]
        assistant_messages.append({
            "id": msg_id if isinstance(msg_id, str) else None,
            "text": "\n".join(text_parts).strip(),
            "finish": info.get("finish"),
            "tokens": info.get("tokens") if isinstance(info.get("tokens"), dict) else {},
            "cost": info.get("cost"),
            "error": info.get("error"),
        })

    target_message_found = False
    if target_message_id:
        matching = [m for m in assistant_messages if m.get("id") == target_message_id]
        target_message_found = bool(matching)
        last_assistant = matching[-1] if matching else {}
    else:
        target_message_found = bool(assistant_messages)
        last_assistant = assistant_messages[-1] if assistant_messages else {}
    usage = {}
    session_tokens = session_info.get("tokens")
    session_cache = session_tokens.get("cache") if isinstance(session_tokens, dict) else {}
    session_token_values = [
        session_tokens.get("input") if isinstance(session_tokens, dict) else None,
        session_tokens.get("output") if isinstance(session_tokens, dict) else None,
        session_tokens.get("reasoning") if isinstance(session_tokens, dict) else None,
        session_cache.get("read") if isinstance(session_cache, dict) else None,
        session_cache.get("write") if isinstance(session_cache, dict) else None,
    ]
    has_session_tokens = any(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in session_token_values
    )
    if isinstance(session_tokens, dict) and has_session_tokens:
        usage = {
            "input_tokens": session_tokens.get("input", 0),
            "output_tokens": session_tokens.get("output", 0),
            "reasoning_tokens": session_tokens.get("reasoning", 0),
            "cache_read_tokens": session_cache.get("read", 0) if isinstance(session_cache, dict) else 0,
            "cache_write_tokens": session_cache.get("write", 0) if isinstance(session_cache, dict) else 0,
            "usage_source": "session_export",
        }
    elif assistant_messages:
        totals = {
            "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0,
        }
        found = False
        for item in assistant_messages:
            tokens = item.get("tokens", {})
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            for source, target in (
                ("input", "input_tokens"), ("output", "output_tokens"),
                ("reasoning", "reasoning_tokens"),
            ):
                value = tokens.get(source)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[target] += int(value)
                    found = True
            for source, target in (("read", "cache_read_tokens"), ("write", "cache_write_tokens")):
                value = cache.get(source)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[target] += int(value)
                    found = True
            cost = item.get("cost")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                totals["cost_usd"] += float(cost)
                found = True
        if found:
            usage = {**totals, "usage_source": "assistant_message_export"}

    session_cost = session_info.get("cost")
    if isinstance(session_cost, (int, float)) and not isinstance(session_cost, bool):
        usage = dict(usage)
        usage["cost_usd"] = float(session_cost)
        usage["cost_source"] = "session_export"

    return {
        "session_id": session_id,
        "last_message_id": last_assistant.get("id"),
        "assistant_message_count": len(assistant_messages),
        "final_text": last_assistant.get("text") or "",
        "finish": last_assistant.get("finish"),
        "usage": usage,
        "error": last_assistant.get("error"),
        "export_verified": True,
        "target_message_found": target_message_found,
    }


def _final_event_result(
    events: list[dict[str, Any]],
) -> tuple[str, str | None, str | None]:
    """Return one ordered, terminal assistant result or an explicit ambiguity."""
    text_items: list[tuple[int, str, str | None]] = []
    terminal_items: list[tuple[int, str, str | None]] = []
    for index, event in enumerate(events):
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        if event.get("type") == "text":
            value = part.get("text")
            if isinstance(value, str) and value.strip():
                message_id = part.get("messageID") or part.get("message_id")
                text_items.append((
                    index, value,
                    message_id if isinstance(message_id, str) and message_id else None,
                ))
        elif event.get("type") == "step_finish":
            reason = part.get("reason")
            if isinstance(reason, str):
                message_id = part.get("messageID") or part.get("message_id")
                terminal_items.append((
                    index, reason.casefold(),
                    message_id if isinstance(message_id, str) and message_id else None,
                ))

    if not text_items:
        terminal = terminal_items[-1] if terminal_items else None
        return "", terminal[1] if terminal else None, None
    message_ids = {item[2] for item in text_items}
    if len(message_ids) != 1:
        return _final_text(events), _terminal_reason(events), "multiple_final_text_message_ids"
    only_message_id = next(iter(message_ids))
    if only_message_id is None and len(text_items) != 1:
        return _final_text(events), _terminal_reason(events), "text_events_without_message_identity"
    if not terminal_items:
        return _final_text(events), None, "terminal_step_finish_missing"
    terminal_index, terminal_reason, terminal_message_id = terminal_items[-1]
    last_text_index = text_items[-1][0]
    if terminal_reason not in {"stop", "complete", "completed"}:
        return _final_text(events), terminal_reason, "terminal_reason_not_successful"
    if terminal_index <= last_text_index:
        return _final_text(events), terminal_reason, "terminal_event_precedes_final_text"
    if only_message_id and terminal_message_id and terminal_message_id != only_message_id:
        return _final_text(events), terminal_reason, "terminal_message_id_mismatch"
    for index in range(terminal_index + 1, len(events)):
        if events[index].get("type") in {"text", "step_start", "step_finish", "error"}:
            return _final_text(events), terminal_reason, "events_after_terminal_step"
    final_text = _final_text(events)
    if not final_text.strip():
        return "", terminal_reason, "final_text_empty"
    return final_text, terminal_reason, None





def _long_rate_limit_retry_error(
    events: list[dict[str, Any]], max_retry_after_ms: int = 120_000
) -> str | None:
    """Detect when OpenCode CLI is sleeping on a multi-minute/multi-hour 429 retry."""
    if not events:
        return None
    last_event = events[-1]
    if last_event.get("type") != "retry":
        return None
    error = last_event.get("error")
    if not isinstance(error, dict):
        return None
    error_type = str(error.get("type") or "")
    status = error.get("status")
    retry_after_ms = last_event.get("retryAfterMs")
    if not isinstance(retry_after_ms, (int, float)):
        retry_after_ms = error.get("retryAfterMs")
    if (error_type == "provider.rate-limit" or status == 429) and isinstance(
        retry_after_ms, (int, float)
    ) and retry_after_ms > max_retry_after_ms:
        message = error.get("message") or "Rate limit exceeded."
        return _redact(
            f"Provider rate-limit exceeded ({message}; retryAfterMs={int(retry_after_ms)})."
        )[:1200]
    return None


def _terminal_event_error(events: list[dict[str, Any]]) -> str | None:
    """Detect non-retryable terminal error events emitted when OpenCode CLI hangs after failure."""
    if not events:
        return None
    last_event = events[-1]
    if last_event.get("type") != "error":
        return None
    error = last_event.get("error")
    if isinstance(error, dict):
        error_type = str(error.get("type") or "").lower()
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        status = error.get("status") or data.get("statusCode") or data.get("status")
        msg = str(data.get("message") or error.get("message") or error_type or "").strip()
        low = f"{error_type} {msg}".lower()
        is_fatal = (
            error_type in {"provider.auth", "provider.not_found", "provider.bad_request"}
            or status in {401, 403, 404}
            or any(
                marker in low
                for marker in (
                    "regionerror",
                    "not available in your country",
                    "not found",
                    "unauthorized",
                    "forbidden",
                    "invalid api key",
                    "authentication",
                )
            )
        )
        if is_fatal:
            return _redact(msg or f"Fatal provider error ({error_type or status})")[:1200]
    elif isinstance(error, str) and error.strip():
        low = error.lower()
        if any(marker in low for marker in ("regionerror", "not available in your country", "403", "401", "404")):
            return _redact(error.strip())[:1200]
    return None


def _event_error(events: list[dict[str, Any]]) -> str | None:
    for event in reversed(events):
        if event.get("type") != "error":
            continue
        error = event.get("error")
        if isinstance(error, dict):
            data = error.get("data") if isinstance(error.get("data"), dict) else {}
            message = data.get("message") or error.get("message")
            if message:
                return _redact(str(message))[:1200]
        if isinstance(error, str):
            return _redact(error)[:1200]
    return None


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            handle = open_process(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                get_exit_code = kernel32.GetExitCodeProcess
                get_exit_code.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                get_exit_code.restype = wintypes.BOOL
                if get_exit_code(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == 259  # STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ProcessLookupError, SystemError):
        return False


def _process_start_token(pid: int) -> str | None:
    """Return a stable OS process-creation token for safe PID reattachment."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            from ctypes import wintypes

            class FILETIME(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", wintypes.DWORD),
                    ("dwHighDateTime", wintypes.DWORD),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                get_times = kernel32.GetProcessTimes
                get_times.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(FILETIME),
                    ctypes.POINTER(FILETIME),
                    ctypes.POINTER(FILETIME),
                    ctypes.POINTER(FILETIME),
                ]
                get_times.restype = wintypes.BOOL
                if not get_times(
                    handle,
                    ctypes.byref(created),
                    ctypes.byref(exited),
                    ctypes.byref(kernel),
                    ctypes.byref(user),
                ):
                    return None
                ticks = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
                return f"windows:{ticks}"
            finally:
                close_handle = kernel32.CloseHandle
                close_handle.argtypes = [wintypes.HANDLE]
                close_handle.restype = wintypes.BOOL
                close_handle(handle)
        except Exception:
            return None
    if sys.platform.startswith("linux"):
        try:
            # /proc/<pid>/stat field 22 is the process start time in clock ticks.
            remainder = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1]
            fields = remainder.split()
            return f"linux:{fields[19]}" if len(fields) > 19 else None
        except (OSError, IndexError):
            return None
    try:
        import psutil  # Optional; Windows uses the native API above.
        return f"psutil:{psutil.Process(pid).create_time():.6f}"
    except Exception:
        return None


def _recorded_pid_matches(record: dict[str, Any]) -> bool:
    """A PID is trusted only when its persisted creation token still matches."""
    try:
        pid = int(record.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    expected = record.get("process_start_token")
    return bool(
        isinstance(expected, str)
        and expected
        and _pid_running(pid)
        and _process_start_token(pid) == expected
    )


def _process_command_line(pid: int) -> str | None:
    """Read a single PID's command line without trusting its PID alone."""
    if pid <= 0:
        return None
    if os.name == "nt":
        script = (
            f"$p = Get-CimInstance -ClassName Win32_Process -Filter 'ProcessId = {int(pid)}'; "
            "if ($p) { [Console]::WriteLine($p.CommandLine) }"
        )
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=8, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None
        except (OSError, subprocess.TimeoutExpired):
            return None
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            return None
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=8, check=False,
        )
        return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _job_command_line_matches(root: Path, job_id: str, command_line: str | None) -> bool:
    if not command_line:
        return False
    normalized = command_line.replace("\\", "/").casefold()
    return f"/cli_jobs/{job_id.casefold()}" in normalized


def _list_job_processes(root: Path, job_id: str) -> dict[int, str] | None:
    """Enumerate processes whose command line contains this unique local Job directory.

    None means enumeration failed; an empty mapping means enumeration succeeded and
    no process belonging to the Job was found.
    """
    fragment = f"/cli_jobs/{job_id}".casefold()
    if os.name == "nt":
        # The Job ID is validated by _job_paths() before this helper is reached.
        win_fragment = f"\\cli_jobs\\{job_id}"
        posix_fragment = f"/cli_jobs/{job_id}"
        script = (
            f"$needle = '{win_fragment}'; $needle2 = '{posix_fragment}'; "
            "$items = Get-CimInstance -ClassName Win32_Process | Where-Object { "
            "$_.ProcessId -ne $PID -and $_.CommandLine -and "
            "($_.CommandLine.IndexOf($needle, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or "
            "$_.CommandLine.IndexOf($needle2, [StringComparison]::OrdinalIgnoreCase) -ge 0) "
            "} | Select-Object @{Name='pid';Expression={$_.ProcessId}}, CommandLine; "
            "if ($items) { $items | ConvertTo-Json -Compress } else { '[]' }"
        )
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=12, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode != 0:
                return None
            payload = json.loads(result.stdout.strip() or "[]")
            if isinstance(payload, dict):
                payload = [payload]
            if not isinstance(payload, list):
                return None
            found: dict[int, str] = {}
            for item in payload:
                if not isinstance(item, dict):
                    continue
                try:
                    pid = int(item.get("pid") or item.get("ProcessId") or 0)
                except (TypeError, ValueError):
                    continue
                command_line = str(item.get("CommandLine") or "")
                if pid > 0 and _job_command_line_matches(root, job_id, command_line):
                    found[pid] = command_line
            return found
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return None

    if sys.platform.startswith("linux"):
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return None
        found: dict[int, str] = {}
        try:
            for process_dir in proc_root.iterdir():
                if not process_dir.name.isdigit():
                    continue
                try:
                    raw = (process_dir / "cmdline").read_bytes()
                except OSError:
                    continue
                command_line = raw.replace(b"\\x00", b" ").decode("utf-8", errors="replace").strip()
                normalized = command_line.replace("\\", "/").casefold()
                if fragment in normalized:
                    found[int(process_dir.name)] = command_line
            return found
        except OSError:
            return None

    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,command="],
            capture_output=True, text=True, timeout=12, check=False,
        )
        if result.returncode != 0:
            return None
        found: dict[int, str] = {}
        for line in result.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if _job_command_line_matches(root, job_id, parts[1]):
                found[pid] = parts[1]
        return found
    except (OSError, subprocess.TimeoutExpired):
        return None


def _safe_job_pid_identity(
    pid: int,
    *,
    expected_token: str | None,
    root: Path,
    job_id: str,
    observed_command_line: str | None = None,
) -> tuple[bool, str, str | None]:
    """Prove a live PID belongs to this Job using creation token or its unique Job path."""
    if not _pid_running(pid):
        return True, "process_absent", None
    current_token = _process_start_token(pid)
    command_line = observed_command_line or _process_command_line(pid)
    command_owned = _job_command_line_matches(root, job_id, command_line)
    if expected_token:
        if current_token != expected_token:
            return False, "process_creation_token_mismatch", current_token
        return True, "process_creation_token_match", current_token
    if command_owned and current_token:
        return True, "job_specific_command_line_and_creation_token", current_token
    return False, "process_ownership_unverified", current_token


def _resolved_path_key(value: str | Path | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    try:
        return str(Path(value).expanduser().resolve()).replace("\\", "/").casefold()
    except (OSError, RuntimeError, ValueError):
        return None


def _job_output_paths_conflict(
    job_record: dict[str, Any],
    *,
    expected_artifact: str | None,
    expected_result: str | None,
) -> bool:
    old_paths = {
        _resolved_path_key(job_record.get("artifact_path")),
        _resolved_path_key(job_record.get("result_path")),
    }
    old_paths.discard(None)
    new_paths = {
        _resolved_path_key(expected_artifact),
        _resolved_path_key(expected_result),
    }
    new_paths.discard(None)
    return bool(old_paths & new_paths)


def inspect_cli_job_lifecycle(
    project_root: str | Path,
    job_id: str,
    *,
    pid_running_fn: Any = None,
) -> dict[str, Any]:
    """Read-only, slot-independent observation of one local CLI Job.

    This function never writes records/artifacts and never starts, terminates,
    or exports a process/session. A state is returned only after reconciling
    job.json, its Supervisor sidecar, process identities, events and outputs.
    """
    root = Path(project_root).resolve()
    if not _JOB_ID_RE.fullmatch(str(job_id or "")):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "invalid_job_id", "job_id": job_id}
    job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
    record_path = job_dir / "job.json"
    sidecar_path = job_dir / f"{job_id}.supervisor.json"

    try:
        record_raw = record_path.read_bytes()
        record = json.loads(record_raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "job_record_missing_or_unreadable", "job_id": job_id}
    if not isinstance(record, dict) or str(record.get("job_id") or "") != job_id:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "job_record_identity_mismatch", "job_id": job_id}
    required_record_fields = (
        "role", "worker_slot", "model_id", "input_signature",
        "task_sha256", "agent_policy_sha256", "artifact_path", "result_path",
        "events_path", "state", "created_at", "pid", "supervisor_pid",
        "process_start_token", "exit_code",
    )
    if any(key not in record for key in required_record_fields):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "job_identity_fields_missing", "job_id": job_id}
    if not str(record.get("role") or "").strip() or not str(record.get("worker_slot") or "").strip():
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "job_role_or_slot_missing", "job_id": job_id}
    if not str(record.get("created_at") or "").strip():
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "job_created_at_missing", "job_id": job_id}

    try:
        sidecar_raw = sidecar_path.read_bytes()
        sidecar = json.loads(sidecar_raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {
            "state": "PROCESS_IDENTITY_UNKNOWN",
            "reason": "supervisor_sidecar_missing_or_unreadable",
            "job_id": job_id,
            "record": record,
            "record_sha256": _sha256(record_raw),
        }
    if not isinstance(sidecar, dict) or str(sidecar.get("job_id") or "") != job_id:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_job_id_mismatch", "job_id": job_id}
    if not str(sidecar.get("attempt_id") or "").strip() or not str(sidecar.get("chunk_id") or "").strip():
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_attempt_or_chunk_identity_missing", "job_id": job_id}
    sidecar_schema = sidecar.get("schema_version")
    if sidecar_schema is not None and (
        isinstance(sidecar_schema, bool) or sidecar_schema not in {2, 3}
    ):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_sidecar_schema_unsupported", "job_id": job_id}
    required_sidecar_fields = (
        "supervisor_pid", "child_pid", "child_exit_code",
        "remote_state", "local_state", "output_path", "updated_at",
    )
    if any(key not in sidecar for key in required_sidecar_fields):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_sidecar_fields_missing", "job_id": job_id}
    missing_token_fields = {
        key for key in ("supervisor_start_token", "child_start_token")
        if key not in sidecar
    }
    # v2 predates persisted per-process start tokens. Its Supervisor identity
    # may be proven by job.json; the child must still be probed independently.
    if missing_token_fields and sidecar_schema != 2:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_sidecar_fields_missing", "job_id": job_id}
    for identity_key in (
        "role", "worker_slot", "model_id", "input_signature",
        "task_sha256", "agent_policy_sha256",
    ):
        if identity_key in sidecar and sidecar.get(identity_key) not in (None, ""):
            if sidecar.get(identity_key) != record.get(identity_key):
                return {
                    "state": "PROCESS_IDENTITY_UNKNOWN",
                    "reason": f"supervisor_{identity_key}_mismatch",
                    "job_id": job_id,
                }
    if not str(sidecar.get("updated_at") or "").strip():
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_updated_at_missing", "job_id": job_id}
    if sidecar.get("remote_state") not in {"queued", "running", "completed", "failed", "cancelled", "unknown"}:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_remote_state_invalid", "job_id": job_id}
    if sidecar.get("local_state") not in {
        "submitted", "waiting", "resumable", "result_collected",
        "validation_failed", "accepted", "outcome_unknown", "terminal_failure",
    }:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_local_state_invalid", "job_id": job_id}
    child_exit_code = sidecar.get("child_exit_code")
    if child_exit_code is not None and (
        isinstance(child_exit_code, bool) or not isinstance(child_exit_code, int)
    ):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_child_exit_code_invalid", "job_id": job_id}
    if sidecar.get("remote_state") in {"completed", "failed"} and child_exit_code is None:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_terminal_state_without_child_exit_code", "job_id": job_id}
    # start_worker passes attempt_id=job_id and the Supervisor uses
    # chunk_id=attempt_id. Never borrow process evidence from another attempt.
    # Note: record["attempt_id"] may store the caller's logical attempt ID
    # (distinct from job_id), whereas the sidecar is strictly keyed by job_id.
    if str(sidecar.get("attempt_id") or "") != job_id or str(sidecar.get("chunk_id") or "") != job_id:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_attempt_chunk_job_id_mismatch", "job_id": job_id}
    record_chunk = str(record.get("chunk_id") or "").strip()
    if record_chunk and record_chunk != str(sidecar.get("chunk_id") or ""):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_chunk_id_mismatch", "job_id": job_id}

    def _positive_pid(value: Any, field: str) -> int | None:
        if value in (None, "", 0, "0"):
            return None
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"invalid_{field}")
        if parsed < 0:
            raise ValueError(f"invalid_{field}")
        return parsed or None

    try:
        record_pid = _positive_pid(record.get("pid"), "record_pid")
        record_supervisor_pid = _positive_pid(record.get("supervisor_pid"), "record_supervisor_pid")
        sidecar_supervisor_pid = _positive_pid(sidecar.get("supervisor_pid"), "sidecar_supervisor_pid")
        child_pid = _positive_pid(sidecar.get("child_pid"), "sidecar_child_pid")
    except ValueError as exc:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": str(exc), "job_id": job_id}

    if (
        record_supervisor_pid is not None
        and sidecar_supervisor_pid is not None
        and record_supervisor_pid != sidecar_supervisor_pid
    ):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "record_sidecar_supervisor_pid_conflict", "job_id": job_id}
    if record_pid is not None and sidecar_supervisor_pid is not None and record_pid != sidecar_supervisor_pid:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "record_supervisor_pid_conflict", "job_id": job_id}
    if (
        record_pid is not None
        and sidecar_supervisor_pid is not None
        and record_pid == record_supervisor_pid
        and record.get("process_start_token")
        and sidecar.get("supervisor_start_token")
        and record.get("process_start_token") != sidecar.get("supervisor_start_token")
    ):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "record_sidecar_supervisor_token_conflict", "job_id": job_id}

    events_path = job_dir / "events.jsonl"
    sidecar_output = Path(str(sidecar.get("output_path") or "")).expanduser()
    if not sidecar_output.is_absolute():
        sidecar_output = root / sidecar_output
    try:
        if sidecar_output.resolve() != events_path.resolve():
            return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_output_path_not_bound_to_job", "job_id": job_id}
    except (OSError, RuntimeError):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "supervisor_output_path_unresolvable", "job_id": job_id}
    configured_events = record.get("events_path")
    if configured_events:
        configured_path = Path(str(configured_events)).expanduser()
        if not configured_path.is_absolute():
            configured_path = root / configured_path
        try:
            if configured_path.resolve() != events_path.resolve():
                return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "events_path_not_bound_to_job_directory", "job_id": job_id}
        except (OSError, RuntimeError):
            return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "events_path_unresolvable", "job_id": job_id}
    events_raw = b""
    events: list[dict[str, Any]] = []
    events_error: str | None = None
    try:
        if not events_path.is_file():
            raise FileNotFoundError(str(events_path))
        events_raw = events_path.read_bytes()
        events_text = events_raw.decode("utf-8")
        if events_raw and not events_raw.endswith(b"\n"):
            raise ValueError("events_stream_missing_final_newline")
        for line in events_text.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("event_not_object")
            events.append(event)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        # Defer classification until after process-tree verification. A corrupt
        # stream with a proven-dead tree is ambiguous output, not DEAD_NO_OUTPUT.
        events_error = f"events_missing_or_corrupt:{type(exc).__name__}"
        events = []

    # Observe every recorded PID and every process found by this Job's unique
    # command-line directory. PID liveness alone is never ownership proof.
    try:
        listed_processes = _list_job_processes(root, job_id)
    except Exception as exc:
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"job_process_scan_error:{type(exc).__name__}", "job_id": job_id}
    if not isinstance(listed_processes, dict):
        return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "job_process_scan_unavailable", "job_id": job_id}

    is_alive = pid_running_fn or _pid_running
    expected_tokens: dict[int, str | None] = {}
    for pid, token in (
        (record_pid, record.get("process_start_token")),
        (record_supervisor_pid, record.get("supervisor_start_token")),
        (sidecar_supervisor_pid, sidecar.get("supervisor_start_token")),
        (child_pid, sidecar.get("child_start_token")),
    ):
        if pid is None:
            continue
        token_text = str(token).strip() if token is not None else None
        if pid in expected_tokens and expected_tokens[pid] and token_text and expected_tokens[pid] != token_text:
            return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"conflicting_creation_tokens:{pid}", "job_id": job_id}
        if token_text:
            expected_tokens[pid] = token_text
        else:
            expected_tokens.setdefault(pid, None)

    active_pids: list[int] = []
    observed_pids: set[int] = set()
    for pid, expected_token in expected_tokens.items():
        try:
            alive = bool(is_alive(pid))
        except Exception:
            return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"pid_liveness_unavailable:{pid}", "job_id": job_id}
        if not alive:
            if pid in listed_processes:
                return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"process_scan_pid_liveness_conflict:{pid}", "job_id": job_id}
            continue
        observed_pids.add(pid)
        try:
            current_token = _process_start_token(pid)
        except Exception:
            current_token = None
        if not current_token:
            return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"process_creation_token_unavailable:{pid}", "job_id": job_id}
        if expected_token:
            if current_token != expected_token:
                if pid in listed_processes:
                    return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"process_creation_token_mismatch:{pid}", "job_id": job_id}
                # OS recycled this PID after the historical process exited (different creation
                # token and not running this job's command line); treat the old process as gone.
                continue
        else:
            command_line = listed_processes.get(pid) or _process_command_line(pid)
            if not _job_command_line_matches(root, job_id, command_line):
                return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"process_ownership_unverified:{pid}", "job_id": job_id}
        active_pids.append(pid)

    for raw_pid, command_line in listed_processes.items():
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": "invalid_pid_from_job_process_scan", "job_id": job_id}
        if pid <= 0 or pid in observed_pids:
            continue
        try:
            alive = bool(is_alive(pid))
        except Exception:
            return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"listed_pid_liveness_unavailable:{pid}", "job_id": job_id}
        if not alive:
            continue
        current_token = _process_start_token(pid)
        if not current_token or not _job_command_line_matches(root, job_id, command_line):
            return {"state": "PROCESS_IDENTITY_UNKNOWN", "reason": f"listed_process_ownership_unverified:{pid}", "job_id": job_id}
        active_pids.append(pid)

    if active_pids:
        return {
            "state": "ACTIVE_VERIFIED",
            "reason": "job_process_tree_verified_alive",
            "job_id": job_id,
            "active_pids": sorted(set(active_pids)),
            "record": record,
            "sidecar": sidecar,
            "record_sha256": _sha256(record_raw),
            "sidecar_sha256": _sha256(sidecar_raw),
        }

    # Process tree is now confirmed absent. Only now interpret the event stream
    # and output evidence; an uncertain process scan returned above and keeps
    # the physical slot occupied.
    event_text_present = any(
        event.get("type") == "text"
        and isinstance(event.get("part"), dict)
        and isinstance(event["part"].get("text"), str)
        and event["part"].get("text", "").strip()
        for event in events
    )
    final_text, terminal_reason, final_event_error = _final_event_result(events)
    final_sha = _sha256(final_text.encode("utf-8")) if final_text.strip() else None
    recorded_hashes = {
        str(record.get(key)).strip()
        for key in ("final_text_sha256", "recovered_final_text_sha256", "artifact_receipt_sha256")
        if str(record.get(key) or "").strip()
    }
    required_final_hash = str(record.get("final_text_sha256") or "").strip()
    output_evidence = bool(final_text.strip()) or events_error is not None or bool(record.get("session_id")) or bool(record.get("requested_session_id"))
    valid_output = False
    valid_output_sha: str | None = None
    result_path_ready = False
    artifact_ready = False
    output_errors: list[str] = []
    final_event_invalid = events_error is not None

    if events_error:
        output_errors.append(events_error)
    if event_text_present:
        if final_event_error:
            final_event_invalid = True
            output_errors.append(final_event_error)
        elif not required_final_hash:
            final_event_invalid = True
            output_errors.append("job_record_final_text_sha256_missing")
        elif final_sha != required_final_hash:
            final_event_invalid = True
            output_errors.append("terminal_event_text_sha_mismatch")
        elif any(value != final_sha for value in recorded_hashes):
            final_event_invalid = True
            output_errors.append("independent_output_hash_mismatch")
        else:
            valid_output = True
            valid_output_sha = final_sha
    elif not events_error and terminal_reason in {"stop", "complete", "completed"}:
        # A successful terminal marker without its final text is evidence of
        # a lost/incomplete result, not evidence that no output ever existed.
        output_evidence = True
        final_event_invalid = True
        output_errors.append("terminal_event_without_final_text")
    result_raw_path = record.get("result_path")
    if result_raw_path:
        try:
            result_path = Path(str(result_raw_path)).expanduser()
            if not result_path.is_absolute():
                result_path = root / result_path
            result_path = result_path.resolve()
            result_path.relative_to(root)
            if result_path.exists():
                output_evidence = True
                result_bytes = result_path.read_bytes()
                result_bytes.decode("utf-8")
                result_sha = _sha256(result_bytes)
                if not final_event_invalid and result_bytes.strip() and (
                    result_sha in recorded_hashes or (final_sha and result_sha == final_sha)
                ):
                    valid_output = True
                    valid_output_sha = result_sha
                    result_path_ready = True
                else:
                    output_errors.append("result_path_exists_without_job_bound_sha")
        except (OSError, UnicodeDecodeError, ValueError, RuntimeError):
            output_evidence = True
            output_errors.append("result_path_unreadable_or_outside_project")

    artifact_raw_path = record.get("artifact_path")
    if artifact_raw_path:
        try:
            from scripts.worker_artifacts import PROTOCOL, worker_artifact_paths
            artifact_path = Path(str(artifact_raw_path)).expanduser()
            if not artifact_path.is_absolute():
                artifact_path = root / artifact_path
            artifact_path = artifact_path.resolve()
            artifact_path.relative_to(root)
            artifact_paths = worker_artifact_paths(artifact_path)
            artifact_exists = any(path.exists() for path in artifact_paths.values()) or artifact_path.exists()
            if artifact_exists:
                output_evidence = True
                staging = artifact_paths["staging"]
                ready = artifact_paths["ready"]
                receipt_path = artifact_paths["receipt"]
                if staging.is_file() and ready.is_file():
                    marker = json.loads(ready.read_text(encoding="utf-8"))
                    data = staging.read_bytes()
                    data.decode("utf-8")
                    content_sha = _sha256(data)
                    marker_ok = (
                        isinstance(marker, dict)
                        and marker.get("protocol") == PROTOCOL
                        and marker.get("schema_version") == 1
                        and marker.get("ready") is True
                        and marker.get("role") == record.get("role")
                        and marker.get("model_id") == record.get("model_id")
                        and marker.get("input_signature") == record.get("input_signature")
                        and marker.get("size_bytes") == len(data)
                        and marker.get("content_sha256") == content_sha
                        and bool(data.strip())
                    )
                    receipt_ok = False
                    if receipt_path.is_file():
                        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                        receipt_ok = (
                            isinstance(receipt, dict)
                            and receipt.get("job_id") == job_id
                            and receipt.get("protocol") == PROTOCOL
                            and receipt.get("role") == record.get("role")
                            and receipt.get("model_id") == record.get("model_id")
                            and receipt.get("input_signature") == record.get("input_signature")
                            and receipt.get("output_sha256") == content_sha
                            and receipt.get("size_bytes") == len(data)
                            and _resolved_path_key(receipt.get("output_path")) == _resolved_path_key(artifact_path)
                        )
                    content_bound_to_job = (
                        content_sha in recorded_hashes
                        or (final_sha is not None and final_sha == content_sha)
                        or receipt_ok
                    )
                    if marker_ok and content_bound_to_job and not final_event_invalid:
                        valid_output = True
                        valid_output_sha = content_sha
                        artifact_ready = True
                    else:
                        output_errors.append("artifact_marker_or_job_binding_invalid")
                else:
                    output_errors.append("partial_artifact_handoff_exists")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RuntimeError):
            output_evidence = True
            output_errors.append("artifact_handoff_unreadable_or_invalid")

    state = str(record.get("state") or "outcome_unknown")
    cancelled_by_controller = bool(record.get("cancelled_by_controller")) or (
        state in {"interrupted", "cancelled"}
        and str(record.get("error") or "").strip() == "Worker was cancelled by the local controller."
    )
    has_non_session_output_evidence = (
        bool(final_text.strip())
        or event_text_present
        or events_error is not None
        or bool(output_errors)
    )
    if valid_output:
        observed_state = "COMPLETED_RESULT_RECOVERED"
        reason = "job_bound_terminal_result_and_sha_verified"
    elif cancelled_by_controller and state in {"failed", "interrupted", "cancelled"}:
        observed_state = "TERMINAL_" + state.upper()
        reason = "controller_cancelled_job_has_no_verified_output"
    elif state == "interrupted" and str(record.get("recovery_status") or "") == "INTERRUPTED_CONFIRMED":
        observed_state = "TERMINAL_INTERRUPTED"
        reason = "previously_reconciled_interrupted_job"
    elif state in {"failed", "interrupted", "cancelled"} and not has_non_session_output_evidence:
        observed_state = "TERMINAL_" + state.upper()
        reason = "terminal_job_has_no_output_and_no_live_process"
    elif output_evidence or state == "completed" or sidecar.get("remote_state") == "completed":
        observed_state = "DEAD_OUTPUT_AMBIGUOUS"
        reason = ";".join(output_errors) if output_errors else "output_evidence_not_job_bound"
    elif state in {"failed", "interrupted", "cancelled"}:
        observed_state = "TERMINAL_" + state.upper()
        reason = "terminal_job_has_no_output_and_no_live_process"
    elif sidecar.get("remote_state") in {"failed", "cancelled"}:
        observed_state = "TERMINAL_" + str(sidecar.get("remote_state")).upper()
        reason = "supervisor_confirms_terminal_failure_without_output"
    elif _event_error(events) or _terminal_reason(events) == "error":
        observed_state = "TERMINAL_FAILED"
        reason = "job_events_confirm_terminal_error_without_output"
    elif isinstance(record.get("exit_code"), int) and not isinstance(record.get("exit_code"), bool) and record.get("exit_code") != 0:
        observed_state = "TERMINAL_FAILED"
        reason = "job_record_confirms_nonzero_exit_without_output"
    elif sidecar.get("child_exit_code") == 0 or record.get("exit_code") == 0:
        observed_state = "DEAD_OUTPUT_AMBIGUOUS"
        reason = "clean_cli_exit_without_recoverable_final_result"
    elif isinstance(sidecar.get("child_exit_code"), int):
        observed_state = "TERMINAL_FAILED"
        reason = "supervisor_child_exit_nonzero_without_output"
    else:
        observed_state = "DEAD_NO_OUTPUT"
        reason = "process_tree_absent_and_no_result_or_handoff_evidence"

    return {
        "state": observed_state,
        "reason": reason,
        "job_id": job_id,
        "record": record,
        "sidecar": sidecar,
        "record_path": str(record_path),
        "sidecar_path": str(sidecar_path),
        "events_path": str(events_path),
        "final_text": final_text,
        "terminal_reason": terminal_reason,
        "result_sha256": valid_output_sha,
        "events_sha256": _sha256(events_raw) if events_raw else None,
        "events_error": events_error,
        "artifact_ready": artifact_ready,
        "result_path_ready": result_path_ready,
        "record_sha256": _sha256(record_raw),
        "sidecar_sha256": _sha256(sidecar_raw),
    }


def mark_cli_job_interrupted(
    project_root: str | Path,
    job_id: str,
    observation: dict[str, Any],
    *,
    pid_running_fn: Any = None,
) -> dict[str, Any]:
    """Retire only an unchanged second observation after verified process-tree exit."""
    if observation.get("state") != "DEAD_NO_OUTPUT":
        return {"reconciled": False, "state": "outcome_unknown", "reason": "observation_not_dead_no_output"}
    root = Path(project_root).resolve()
    current = inspect_cli_job_lifecycle(root, job_id, pid_running_fn=pid_running_fn)
    if current.get("state") == "DEAD_OUTPUT_AMBIGUOUS":
        current = recover_cli_job_session_export(root, current)
    if (
        current.get("state") != "DEAD_NO_OUTPUT"
        or current.get("record_sha256") != observation.get("record_sha256")
        or current.get("sidecar_sha256") != observation.get("sidecar_sha256")
        or current.get("events_sha256") != observation.get("events_sha256")
    ):
        return {"reconciled": False, "state": "outcome_unknown", "reason": "job_or_events_changed_during_reconciliation"}
    record, sidecar = dict(current["record"]), dict(current["sidecar"])
    checked_at = _now()
    job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
    audit_path = job_dir / "reconciliation.json"
    if (
        str(record.get("state") or "") == "interrupted"
        and str(record.get("recovery_status") or "") == "INTERRUPTED_CONFIRMED"
        and str(sidecar.get("recovery_status") or "") == "INTERRUPTED_CONFIRMED"
        and audit_path.is_file()
    ):
        try:
            saved_existing = json.loads(audit_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {"reconciled": False, "state": "outcome_unknown", "reason": "reconciliation_audit_unreadable"}
        saved_events_sha = (
            saved_existing.get("before_sha256", {}).get("events")
            if isinstance(saved_existing.get("before_sha256"), dict)
            else None
        )
        if (
            saved_existing.get("job_id") == job_id
            and saved_existing.get("reconciliation_type") == "DEAD_JOB_NO_OUTPUT"
            and saved_existing.get("status") == "EVIDENCE_VERIFIED_RETIREMENT_DECISION"
            and saved_existing.get("final_state") == "interrupted"
            and saved_events_sha == current.get("events_sha256")
        ):
            return {
                "reconciled": True,
                "state": "interrupted",
                "reason": "already_reconciled_dead_job_no_output",
                "job_id": job_id,
                "reconciliation_path": str(audit_path.resolve()),
                "reconciled_at": str(
                    saved_existing.get("checked_at")
                    or record.get("recovery_checked_at")
                    or checked_at
                ),
            }
        return {"reconciled": False, "state": "outcome_unknown", "reason": "reconciliation_audit_identity_mismatch"}
    audit = {
        "schema_version": 1, "reconciliation_type": "DEAD_JOB_NO_OUTPUT",
        "status": "EVIDENCE_VERIFIED_RETIREMENT_DECISION", "job_id": job_id,
        "checked_at": checked_at, "original_state": str(record.get("state") or "outcome_unknown"),
        "final_state": "interrupted", "reason": "slot_wide_dead_job_no_output",
        "identity": {
            "role": record.get("role"), "worker_slot": record.get("worker_slot"),
            "model_id": record.get("model_id"), "input_signature": record.get("input_signature"),
            "task_sha256": record.get("task_sha256"), "agent_policy_sha256": record.get("agent_policy_sha256"),
            "attempt_id": record.get("attempt_id"), "session_id": record.get("session_id"),
        },
        "original_job_record": record,
        "original_supervisor_sidecar": sidecar,
        "events_path": current.get("events_path"),
        "process_evidence": {
            "recorded_pid": record.get("pid"), "recorded_process_start_token": record.get("process_start_token"),
            "recorded_supervisor_pid": record.get("supervisor_pid"),
            "sidecar_supervisor_pid": sidecar.get("supervisor_pid"), "sidecar_child_pid": sidecar.get("child_pid"),
            "process_tree_state": "CONFIRMED_ABSENT", "active_process_ids": [],
        },
        "output_evidence": {
            "final_text_present": False, "session_export_checked": bool(current.get("session_export_checked")),
            "result_path_ready": bool(current.get("result_path_ready")), "artifact_ready": bool(current.get("artifact_ready")),
            "receipt_present": False, "events_sha256": current.get("events_sha256"),
        },
        "before_sha256": {
            "job_record": current.get("record_sha256"), "supervisor_sidecar": current.get("sidecar_sha256"),
            "events": current.get("events_sha256"),
        },
    }
    encoded = (json.dumps(audit, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        fd = os.open(str(audit_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            saved = json.loads(audit_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {"reconciled": False, "state": "outcome_unknown", "reason": "reconciliation_audit_unreadable"}
        saved_events_sha = (
            saved.get("before_sha256", {}).get("events")
            if isinstance(saved.get("before_sha256"), dict)
            else None
        )
        if (
            any(saved.get(key) != audit.get(key) for key in ("job_id", "reconciliation_type", "status"))
            or saved_events_sha != current.get("events_sha256")
        ):
            return {"reconciled": False, "state": "outcome_unknown", "reason": "reconciliation_audit_identity_mismatch"}
    else:
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded); stream.flush(); os.fsync(stream.fileno())
        except OSError as exc:
            try:
                audit_path.unlink(missing_ok=True)
            except OSError:
                pass
            return {"reconciled": False, "state": "outcome_unknown", "reason": f"audit_persist_failed:{type(exc).__name__}"}
    sidecar.update({
        "remote_state": "cancelled", "local_state": "terminal_failure",
        "finished_at": checked_at, "updated_at": checked_at,
        "recovery_status": "INTERRUPTED_CONFIRMED", "recovery_reason": "slot_wide_dead_job_no_output",
        "reconciliation_path": str(audit_path.resolve()),
    })
    record.update({
        "state": "interrupted", "finished_at": checked_at,
        "error": "Supervisor and CLI process tree absent; no final text/result/ready artifact/receipt. Original evidence retained.",
        "recovery_status": "INTERRUPTED_CONFIRMED", "recovery_reason": "slot_wide_dead_job_no_output",
        "recovery_checked_at": checked_at, "reconciliation_path": str(audit_path.resolve()),
    })
    try:
        _atomic_json(Path(current["sidecar_path"]), sidecar)
        _atomic_json(Path(current["record_path"]), record)
    except OSError as exc:
        return {"reconciled": False, "state": "outcome_unknown", "reason": f"atomic_finalize_failed:{type(exc).__name__}"}
    return {
        "reconciled": True, "state": "interrupted", "reason": "slot_wide_dead_job_no_output",
        "job_id": job_id, "reconciliation_path": str(audit_path.resolve()), "reconciled_at": checked_at,
    }



def persist_observed_job_result(project_root: str | Path, observation: dict[str, Any]) -> bool:
    """Persist a hash-verified result only inside its original CLI Job directory."""
    if observation.get("state") != "COMPLETED_RESULT_RECOVERED":
        return False
    record = dict(observation.get("record") or {})
    job_id = str(observation.get("job_id") or "")
    final_text = str(observation.get("final_text") or "")
    output_sha = str(observation.get("result_sha256") or "")
    if not _JOB_ID_RE.fullmatch(job_id) or not output_sha:
        return False
    # An already existing, independently hash-bound formal handoff is directly
    # consumable. Preserve the legacy completed-result behavior; isolated
    # recovered_result.md is needed only when no such handoff exists.
    if observation.get("artifact_ready") or observation.get("result_path_ready"):
        return True
    if not final_text.strip():
        return False

    final_bytes = final_text.encode("utf-8")
    final_sha = _sha256(final_bytes)
    required_hash = str(record.get("final_text_sha256") or "").strip()
    if final_sha != output_sha or final_sha != required_hash:
        return False
    for key in ("recovered_final_text_sha256", "artifact_receipt_sha256"):
        independent_hash = str(record.get(key) or "").strip()
        if independent_hash and independent_hash != final_sha:
            return False

    root = Path(project_root).resolve()
    job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
    try:
        record_path = Path(str(observation.get("record_path") or "")).resolve()
        if record_path != (job_dir / "job.json").resolve():
            return False
        events_path = job_dir / "events.jsonl"
        events_raw = events_path.read_bytes()
        expected_events_sha = str(observation.get("events_sha256") or "")
        if not expected_events_sha or _sha256(events_raw) != expected_events_sha:
            return False
        events_text = events_raw.decode("utf-8")
        if events_raw and not events_raw.endswith(b"\n"):
            return False
        events: list[dict[str, Any]] = []
        for line in events_text.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                return False
            events.append(event)
        verified_text, terminal_reason, event_error = _final_event_result(events)
        if event_error or verified_text != final_text or terminal_reason not in {"stop", "complete", "completed"}:
            return False

        output_path = job_dir / "recovered_result.md"
        receipt_path = job_dir / "recovery_receipt.json"
        if output_path.exists():
            if output_path.read_bytes() != final_bytes:
                return False
        else:
            _atomic_create_bytes(output_path, final_bytes)
            if not output_path.is_file() or output_path.read_bytes() != final_bytes:
                return False

        receipt = {
            "schema_version": 1,
            "recovery_version": "issue47-v1",
            "recovery_kind": "legacy_sidecar_event_text",
            "job_id": job_id,
            "attempt_id": str(record.get("attempt_id") or job_id),
            "role": str(record.get("role") or ""),
            "worker_slot": str(record.get("worker_slot") or ""),
            "model_id": str(record.get("model_id") or ""),
            "input_signature": str(record.get("input_signature") or ""),
            "task_sha256": str(record.get("task_sha256") or ""),
            "agent_policy_sha256": str(record.get("agent_policy_sha256") or ""),
            "source_events_path": str(events_path.resolve()),
            "source_events_sha256": expected_events_sha,
            "recovered_result_path": str(output_path.resolve()),
            "output_size_bytes": len(final_bytes),
            "output_sha256": final_sha,
        }
        if receipt_path.exists():
            existing_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if not isinstance(existing_receipt, dict) or any(
                existing_receipt.get(key) != value for key, value in receipt.items()
            ):
                return False
        else:
            receipt_to_write = dict(receipt)
            receipt_to_write["recovered_at"] = _now()
            encoded_receipt = (
                json.dumps(receipt_to_write, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            _atomic_create_bytes(receipt_path, encoded_receipt)
            if not receipt_path.is_file():
                return False
            saved_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if not isinstance(saved_receipt, dict) or any(
                saved_receipt.get(key) != value for key, value in receipt.items()
            ):
                return False
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RuntimeError):
        return False

    observation["recovered_result_path"] = str(output_path.resolve())
    observation["recovery_receipt_path"] = str(receipt_path.resolve())
    return True

def recover_cli_job_session_export(
    project_root: str | Path,
    observation: dict[str, Any],
) -> dict[str, Any]:
    """Use Session Export only as corroboration; never promote it over Job-local evidence."""
    if observation.get("state") not in {"DEAD_NO_OUTPUT", "DEAD_OUTPUT_AMBIGUOUS"}:
        return observation
    if observation.get("events_error"):
        return observation
    root = Path(project_root).resolve()
    record = dict(observation.get("record") or {})
    job_id = str(observation.get("job_id") or "")
    events_path = Path(str(observation.get("events_path") or ""))
    try:
        events_raw = events_path.read_bytes()
        if _sha256(events_raw) != observation.get("events_sha256"):
            return observation
        events = _read_events(events_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return observation
    session_id = _session_id(events) or record.get("session_id")
    requested_session_id = record.get("requested_session_id")
    last_message_id = _last_message_id(events) or record.get("last_message_id")
    if not session_id or not last_message_id:
        return observation
    executable = resolve_cli()
    if not executable:
        return observation
    try:
        exported = _session_export_summary(
            executable,
            str(session_id),
            project_root=root,
            target_message_id=last_message_id,
        )
    except Exception:
        return observation
    if not isinstance(exported, dict):
        return observation
    final_text = str(exported.get("final_text") or "")
    finish = str(exported.get("finish") or "").strip().casefold()
    if not final_text.strip():
        if (
            exported.get("export_verified") is True
            and exported.get("target_message_found") is True
            and finish in {"tool-calls", "tool_calls", "toolcalls"}
        ):
            return {
                **observation,
                "state": "DEAD_NO_OUTPUT",
                "reason": "session_export_confirms_tool_calls_without_final_text",
                "session_export_checked": True,
            }
        return observation
    if finish not in {"stop", "complete", "completed"}:
        return observation

    event_text, terminal_reason, event_error = _final_event_result(events)
    if event_error or not event_text.strip() or event_text != final_text:
        return {
            **observation,
            "state": "DEAD_OUTPUT_AMBIGUOUS",
            "reason": "session_export_not_identical_to_complete_job_event_text",
        }
    output_sha = _sha256(final_text.encode("utf-8"))
    if str(record.get("final_text_sha256") or "").strip() != output_sha:
        return {
            **observation,
            "state": "DEAD_OUTPUT_AMBIGUOUS",
            "reason": "session_export_text_sha_not_bound_to_job_record",
        }
    for key in ("recovered_final_text_sha256", "artifact_receipt_sha256"):
        independent_hash = str(record.get(key) or "").strip()
        if independent_hash and independent_hash != output_sha:
            return {
                **observation,
                "state": "DEAD_OUTPUT_AMBIGUOUS",
                "reason": f"session_export_{key}_mismatch",
            }
    recovered = {
        **observation,
        "state": "COMPLETED_RESULT_RECOVERED",
        "reason": "session_export_corroborated_by_job_events_and_record_sha",
        "record": record,
        "final_text": final_text,
        "terminal_reason": terminal_reason,
        "result_sha256": output_sha,
    }
    if not persist_observed_job_result(root, recovered):
        return {
            **observation,
            "state": "DEAD_OUTPUT_AMBIGUOUS",
            "reason": "session_export_job_local_persistence_failed",
        }
    return recovered



class OpenCodeCLIClient:
    """Local process client; no external service is started."""

    def __init__(self) -> None:
        self._processes: dict[str, subprocess.Popen] = {}

    def _job_paths(self, root: Path, job_id: str) -> dict[str, Path]:
        if not _JOB_ID_RE.fullmatch(job_id):
            raise ValueError("Invalid local OpenCode CLI job ID.")
        directory = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
        return {
            "directory": directory,
            "record": directory / "job.json",
            "task": directory / "task.md",
            "events": directory / "events.jsonl",
            "stderr": directory / "stderr.log",
        }

    def _load_record(self, root: Path, job_id: str) -> tuple[dict[str, Path], dict[str, Any]]:
        paths = self._job_paths(root, job_id)
        if not paths["record"].is_file():
            raise OpenCodeCLIError(f"Local OpenCode CLI job record is missing: {job_id}")
        try:
            record = json.loads(paths["record"].read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise OpenCodeCLIError(f"Local OpenCode CLI job record is unreadable: {job_id}") from exc
        return paths, record

    def _find_active_worker(
        self,
        root: Path,
        *,
        role: str,
        worker_slot: str,
        model_id: str,
        input_signature: str | None,
        task_sha256: str,
        agent_policy_sha256: str,
        artifact_path: str | None,
        result_path: str | None,
        requested_session_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Reconcile every historical Job in this physical slot before dispatch."""
        jobs_root = root / "data" / "runtime" / "opencode" / "cli_jobs"
        if not jobs_root.is_dir():
            return None
        expected_artifact = str(Path(artifact_path).resolve()) if artifact_path else None
        expected_result = str(Path(result_path).resolve()) if result_path else None
        observations: list[dict[str, Any]] = []
        try:
            record_paths = sorted(jobs_root.glob("*/job.json"))
        except OSError as exc:
            raise OpenCodeCLIError(
                f"Cannot enumerate historical CLI Jobs for worker slot {worker_slot!r}: {type(exc).__name__}."
            ) from exc

        for record_path in record_paths:
            try:
                candidate = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise OpenCodeCLIError(
                    f"Historical CLI Job record is unreadable at {record_path}; "
                    f"worker slot {worker_slot!r} remains blocked."
                ) from exc
            if not isinstance(candidate, dict):
                raise OpenCodeCLIError(
                    f"Historical CLI Job record is not an object at {record_path}; "
                    f"worker slot {worker_slot!r} remains blocked."
                )
            if not candidate.get("role") or not candidate.get("worker_slot"):
                raise OpenCodeCLIError(
                    f"Historical CLI Job identity is incomplete at {record_path}; "
                    f"worker slot {worker_slot!r} cannot be released safely."
                )
            if candidate.get("role") != role or candidate.get("worker_slot") != worker_slot:
                continue
            job_id = str(candidate.get("job_id") or "")
            if job_id != record_path.parent.name or not _JOB_ID_RE.fullmatch(job_id):
                raise OpenCodeCLIError(
                    f"Historical CLI Job directory/record identity mismatch at {record_path}; "
                    f"worker slot {worker_slot!r} remains blocked."
                )
            observation = inspect_cli_job_lifecycle(root, job_id)
            if (
                observation.get("state") == "DEAD_OUTPUT_AMBIGUOUS"
                and isinstance(observation.get("record"), dict)
                and isinstance(observation.get("sidecar"), dict)
                and str(observation["record"].get("state") or "") in {"starting", "running", "outcome_unknown"}
                and str(observation["sidecar"].get("remote_state") or "") in {"completed", "failed", "cancelled"}
                and isinstance(observation["sidecar"].get("child_exit_code"), int)
                and not isinstance(observation["sidecar"].get("child_exit_code"), bool)
                and not _job_output_paths_conflict(
                    observation["record"],
                    expected_artifact=expected_artifact,
                    expected_result=expected_result,
                )
                and not (
                    observation["record"].get("result_path")
                    and Path(str(observation["record"]["result_path"])).exists()
                )
            ):
                # Process tree is already confirmed dead and sidecar reached a
                # terminal state while job.json stayed stale ('running'/'starting').
                # Reconcile job.json once from sidecar + events before slot checks.
                try:
                    self._refresh(root, job_id)
                    observation = inspect_cli_job_lifecycle(root, job_id)
                except Exception:
                    pass
            if observation.get("state") in {"DEAD_NO_OUTPUT", "DEAD_OUTPUT_AMBIGUOUS"}:
                observation = recover_cli_job_session_export(root, observation)
            if observation.get("state") == "PROCESS_IDENTITY_UNKNOWN":
                raise OpenCodeCLIError(
                    f"Historical CLI Job {job_id} in worker slot {worker_slot!r} cannot be verified: "
                    f"{observation.get('reason')}. No process was touched and no Worker was dispatched."
                )
            observations.append(observation)

        active = [item for item in observations if item.get("state") == "ACTIVE_VERIFIED"]
        if len(active) > 1:
            pid_owners: dict[int, list[str]] = {}
            for item in active:
                for active_pid in item.get("active_pids", []):
                    pid_owners.setdefault(int(active_pid), []).append(str(item.get("job_id")))
            duplicate_pids = {
                pid: owners for pid, owners in pid_owners.items() if len(owners) > 1
            }
            if duplicate_pids:
                details = "; ".join(
                    f"PID {pid} is claimed by Jobs {', '.join(owners)}"
                    for pid, owners in sorted(duplicate_pids.items())
                )
                raise OpenCodeCLIError(
                    f"Process ownership is unverified for worker slot {worker_slot!r}: {details}. "
                    "No process was touched and no Worker was dispatched."
                )
            details = ", ".join(
                f"{item.get('job_id')} pids={item.get('active_pids')}" for item in active
            )
            raise OpenCodeCLIError(
                f"Multiple verified active Jobs occupy worker slot {worker_slot!r}: {details}. "
                "No process was touched and no Worker was dispatched."
            )

        completed_matches: list[dict[str, Any]] = []
        unconsumable_matches: list[dict[str, Any]] = []
        for observation in observations:
            state = observation.get("state")
            record = observation.get("record") or {}
            job_id = str(observation.get("job_id") or "")
            same_input = (
                record.get("model_id") == model_id
                and record.get("input_signature") == input_signature
                and record.get("task_sha256") == task_sha256
                and record.get("agent_policy_sha256") == agent_policy_sha256
                and (
                    expected_artifact is None
                    or _resolved_path_key(record.get("artifact_path")) == _resolved_path_key(expected_artifact)
                )
                and (
                    expected_result is None
                    or _resolved_path_key(record.get("result_path")) == _resolved_path_key(expected_result)
                )
                and record.get("requested_session_id") == requested_session_id
            )
            if state == "DEAD_NO_OUTPUT":
                retired = mark_cli_job_interrupted(root, job_id, observation)
                if not retired.get("reconciled"):
                    raise OpenCodeCLIError(
                        f"Historical CLI Job {job_id} could not be safely retired: {retired.get('reason')}. "
                        "No new Worker was dispatched."
                    )
            elif state == "DEAD_OUTPUT_AMBIGUOUS":
                output_conflicts = _job_output_paths_conflict(
                    record, expected_artifact=expected_artifact, expected_result=expected_result
                )
                # If a dead job from a DIFFERENT request/model exited cleanly with
                # zero recoverable text and no existing output file on disk
                # (typical free-model EMPTY_OUTPUT exit-0), do not brick the slot.
                has_on_disk_result = bool(
                    record.get("result_path") and Path(str(record["result_path"])).exists()
                )
                is_empty_dead_attempt = (
                    not same_input
                    and not (observation.get("final_text") or "").strip()
                    and not observation.get("artifact_ready")
                    and not observation.get("result_path_ready")
                    and not has_on_disk_result
                    and str(observation.get("reason") or "")
                    in {"clean_cli_exit_without_recoverable_final_result", "output_evidence_not_job_bound"}
                )
                if (same_input or output_conflicts) and not is_empty_dead_attempt:
                    raise OpenCodeCLIError(
                        f"Dead CLI Job {job_id} has unverified output evidence ({observation.get('reason')}) "
                        f"on worker slot {worker_slot!r}; its identity or output path conflicts with this request. "
                        "Evidence was preserved and no Worker was dispatched."
                    )
            elif state == "COMPLETED_RESULT_RECOVERED":
                if same_input:
                    if not persist_observed_job_result(root, observation):
                        raise OpenCodeCLIError(
                            f"Completed CLI Job {job_id} was verified but its Job-local recovery copy/receipt could not be safely created. No Worker was dispatched."
                        )
                    if observation.get("artifact_ready") or observation.get("result_path_ready"):
                        completed_matches.append(observation)
                    else:
                        unconsumable_matches.append(observation)
                else:
                    output_conflicts = _job_output_paths_conflict(
                        record, expected_artifact=expected_artifact, expected_result=expected_result
                    )
                    if output_conflicts:
                        if not persist_observed_job_result(root, observation):
                            raise OpenCodeCLIError(
                                f"Completed CLI Job {job_id} was verified but its result could not be preserved in its own Job directory. No Worker was dispatched."
                            )
                        raise OpenCodeCLIError(
                            f"Completed CLI Job {job_id} has a verified result for a different identity, "
                            "but its output path overlaps this request. The Job-local evidence was preserved; no output was overwritten."
                        )
                    # Different identity and non-overlapping output paths: best-effort
                    # job-local preservation; never block an unrelated new dispatch
                    # because an older attempt's staging file was already consumed.
                    persist_observed_job_result(root, observation)
            elif state in {"TERMINAL_FAILED", "TERMINAL_INTERRUPTED", "TERMINAL_CANCELLED"}:
                continue

        if active:
            observed = active[0]
            record = observed["record"]
            job_id = str(observed["job_id"])
            same_input = (
                record.get("model_id") == model_id
                and record.get("input_signature") == input_signature
                and record.get("task_sha256") == task_sha256
                and record.get("agent_policy_sha256") == agent_policy_sha256
                and (
                    expected_artifact is None
                    or _resolved_path_key(record.get("artifact_path")) == _resolved_path_key(expected_artifact)
                )
                and (
                    expected_result is None
                    or _resolved_path_key(record.get("result_path")) == _resolved_path_key(expected_result)
                )
                and record.get("requested_session_id") == requested_session_id
            )
            if completed_matches:
                ids = ", ".join(str(item.get("job_id")) for item in completed_matches)
                raise OpenCodeCLIError(
                    f"Worker slot {worker_slot!r} contains active Job {job_id} and completed "
                    f"same-input Job(s) {ids}; reconcile original outputs before retrying."
                )
            if not same_input:
                raise OpenCodeCLIError(
                    f"Verified active CLI Job {job_id} already occupies worker slot {worker_slot!r} "
                    f"with model_id={record.get('model_id')!r}, "
                    f"input_signature={record.get('input_signature')!r}; "
                    "the slot remains blocked and no process was touched."
                )
            paths, refreshed = self._refresh(root, job_id)
            state = str(refreshed.get("state") or "outcome_unknown")
            return {
                "job_id": job_id,
                "session_id": refreshed.get("session_id"),
                "sessionId": refreshed.get("session_id"),
                "requested_session_id": refreshed.get("requested_session_id"),
                "session_continued": bool(refreshed.get("session_continued", False)),
                "session_mismatch": bool(refreshed.get("session_mismatch", False)),
                "last_message_id": refreshed.get("last_message_id"),
                "pid": refreshed.get("pid"),
                "state": state,
                "engine": "opencode_cli",
                "recovered_existing": True,
                "start_failed": bool(refreshed.get("start_failed", False)),
                "error": refreshed.get("error"),
            }

        if unconsumable_matches:
            recovered = unconsumable_matches[0]
            raise OpenCodeCLIError(
                f"Completed CLI Job {recovered.get('job_id')} matches this request, but the existing handoff "
                f"cannot consume its Job-local recovery copy at {recovered.get('recovered_result_path')!r}. "
                f"The evidence receipt is {recovered.get('recovery_receipt_path')!r}; no duplicate Worker was dispatched."
            )

        if len(completed_matches) > 1:
            ids = ", ".join(str(item.get("job_id")) for item in completed_matches)
            raise OpenCodeCLIError(
                f"Multiple completed CLI Jobs match worker slot {worker_slot!r} and its exact inputs: {ids}. "
                "No new Worker was dispatched; reconcile the existing artifacts."
            )
        if completed_matches:
            observation = completed_matches[0]
            if not persist_observed_job_result(root, observation):
                raise OpenCodeCLIError(
                    f"Completed CLI Job {observation.get('job_id')} has a verified result, "
                    "but it could not be safely persisted without overwriting evidence."
                )
            record = observation["record"]
            return {
                "job_id": observation["job_id"],
                "session_id": record.get("session_id"),
                "sessionId": record.get("session_id"),
                "requested_session_id": record.get("requested_session_id"),
                "session_continued": bool(record.get("session_continued", False)),
                "session_mismatch": bool(record.get("session_mismatch", False)),
                "last_message_id": record.get("last_message_id"),
                "pid": record.get("pid"),
                "state": "completed",
                "engine": "opencode_cli",
                "recovered_existing": True,
                "start_failed": False,
                "error": record.get("error"),
            }
        return None

    def start_worker(
        self,
        *,
        raw_root: str,
        role: str,
        task: str,
        model_id: str,
        worker_slot: str,
        session_strategy: str = "new",
        session_id: str | None = None,
        allow_over_limit: bool = False,
        artifact_path: str | None = None,
        input_signature: str | None = None,
        result_path: str | None = None,
        attempt_id: str | None = None,
        authorization_context: dict[str, Any] | None = None,
        **_ignored: Any,
    ) -> dict[str, Any]:
        requested_session_id = (
            str(session_id).strip()
            if session_id is not None and str(session_id).strip()
            else None
        )
        strategy = str(session_strategy or ("reuse" if requested_session_id else "new")).casefold()
        if strategy not in {"new", "reuse"} or (strategy == "reuse" and not requested_session_id):
            raise OpenCodeCLIError(
                f"OpenCode CLI adapter supports session_strategy='new' or 'reuse' with explicit session_id only; "
                f"received session_strategy={session_strategy!r}, session_id={requested_session_id!r}."
            )
        executable = resolve_cli()
        if not executable:
            raise OpenCodeCLIError("OpenCode CLI was not found on PATH.")
        root = Path(raw_root).resolve()
        artifact_target = _resolve_project_output_path(root, artifact_path, "artifact_path")
        result_target = _resolve_project_output_path(root, result_path, "result_path")
        agent_id = _agent_id_for_role(role)
        agent_path = root / ".opencode" / "agents" / f"{agent_id}.md"
        if not agent_path.is_file():
            raise OpenCodeCLIError(f"Required restricted Worker Agent is missing: {agent_path}")
        agent_policy_sha256 = _validate_worker_agent(agent_path)
        task_bytes = str(task).encode("utf-8")
        task_sha256 = _sha256(task_bytes)
        role_key = str(role).strip().lower()
        auth_context = authorization_context
        authorized_ids: set[str] = set()
        if auth_context is not None:
            if not isinstance(auth_context, dict):
                raise ModelNotAuthorizedError(role_key, model_id, "authorization_context_must_be_an_object")
            allowed_ids = auth_context.get("allowed_model_ids")
            paid_ids = auth_context.get("allowed_paid_model_ids")
            pricing_rows = auth_context.get("allowed_model_pricing")
            required_context = (
                auth_context.get("role") == role_key
                and isinstance(allowed_ids, (list, tuple))
                and isinstance(paid_ids, (list, tuple))
                and isinstance(pricing_rows, list)
                and bool(auth_context.get("catalog_snapshot_sha256"))
                and bool(auth_context.get("catalog_fetched_at"))
                and bool(auth_context.get("policy_fingerprint"))
            )
            normalized_ids = {
                str(value).strip() for value in (allowed_ids or [])
                if is_valid_qualified_model_id(value)
            }
            normalized_paid_ids = {
                str(value).strip() for value in (paid_ids or [])
                if is_valid_qualified_model_id(value)
            }
            pricing_by_id = {
                str(item.get("model_id") or ""): item
                for item in (pricing_rows or [])
                if isinstance(item, dict) and isinstance(item.get("model_id"), str)
            }
            if (
                not required_context
                or len(normalized_ids) != len(allowed_ids or [])
                or len(normalized_paid_ids) != len(paid_ids or [])
                or not normalized_paid_ids.issubset(normalized_ids)
                or set(pricing_by_id) != normalized_ids
                or len(pricing_by_id) != len(pricing_rows or [])
            ):
                raise ModelNotAuthorizedError(role_key, model_id, "authorization_context_incomplete_or_role_mismatch", auth_context)

            if allow_over_limit and auth_context.get("allow_over_limit") is not True:
                raise ModelNotAuthorizedError(
                    role_key, model_id,
                    "allow_over_limit_not_authorized_by_pinned_policy_snapshot",
                    auth_context,
                )
            paid_fallback_enabled = auth_context.get("paid_fallback_enabled") is True
            role_paid_fallback_enabled = auth_context.get("role_paid_fallback_enabled") is True
            unknown_price_policy = str(auth_context.get("unknown_price_policy") or "exclude").strip().lower()
            max_cost = auth_context.get("max_estimated_cost_usd")
            max_cost_value = (
                float(max_cost) if isinstance(max_cost, (int, float)) and not isinstance(max_cost, bool)
                and math.isfinite(float(max_cost)) and float(max_cost) >= 0 else None
            )
            for authorized_id, price_record in pricing_by_id.items():
                pricing_class = str(price_record.get("pricing_class") or "").lower()
                estimated_cost = price_record.get("estimated_cost_usd")
                estimated_value = (
                    float(estimated_cost)
                    if isinstance(estimated_cost, (int, float)) and not isinstance(estimated_cost, bool)
                    and math.isfinite(float(estimated_cost)) and float(estimated_cost) >= 0
                    else None
                )
                price_values = [
                    price_record.get(key)
                    for key in ("input", "output", "cache_read", "cache_write")
                ]
                normalized_prices = [
                    float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(float(value)) and float(value) >= 0 else None
                    for value in price_values
                ]
                if pricing_class == "free":
                    if any(value is None for value in normalized_prices) and unknown_price_policy == "exclude":
                        raise ModelNotAuthorizedError(role_key, model_id, "authorized_free_model_has_unknown_price", auth_context)
                    if any(value is not None and value > 0 for value in normalized_prices):
                        raise ModelNotAuthorizedError(role_key, model_id, "free_model_pricing_snapshot_is_not_free", auth_context)
                elif pricing_class == "paid":
                    if (
                        not paid_fallback_enabled
                        or not role_paid_fallback_enabled
                        or authorized_id not in normalized_paid_ids
                        or max_cost_value is None
                        or estimated_value is None
                        or estimated_value > max_cost_value
                        or (any(value is None for value in normalized_prices) and unknown_price_policy == "exclude")
                    ):
                        raise ModelNotAuthorizedError(role_key, model_id, "paid_model_violates_pinned_fallback_policy", auth_context)
                else:
                    raise ModelNotAuthorizedError(role_key, model_id, "authorized_model_has_unknown_pricing_class", auth_context)

            if str(model_id or "").strip() not in normalized_ids:
                raise ModelNotAuthorizedError(role_key, model_id, "selected_model_not_in_authorized_snapshot", auth_context)
            authorized_ids = normalized_ids
        else:
            # Legacy direct callers remain compatible. Orchestrator Worker paths
            # always pass the explicit snapshot created with their candidate route.
            _snapshot, _policy, role_routes = load_runtime_model_routes(root)
            authorized_ids = {
                str(item.get("model_id") or "")
                for item in role_routes.get(role_key, [])
                if isinstance(item, dict)
            }
            if str(model_id or "").strip() not in authorized_ids:
                raise ModelNotAuthorizedError(role_key, model_id, "selected_model_not_in_current_role_route")
            auth_context = None
        try:
            selected_model = cli_model_id(model_id, authorized_ids)
        except ValueError as exc:
            raise ModelNotAuthorizedError(role_key, model_id, str(exc), auth_context) from exc

        try:
            existing = self._find_active_worker(
                root,
                role=str(role),
                worker_slot=str(worker_slot),
                model_id=str(model_id),
                input_signature=input_signature,
                task_sha256=task_sha256,
                agent_policy_sha256=agent_policy_sha256,
                artifact_path=artifact_target,
                result_path=result_target,
                requested_session_id=requested_session_id,
            )
        except OpenCodeCLIError as exc:
            # Raised strictly before any new CLI Job directory or subprocess was created.
            exc.job_created = False
            exc.subprocess_started = False
            raise
        if existing is not None:
            return existing

        job_id = "cli-" + uuid.uuid4().hex
        paths = self._job_paths(root, job_id)
        paths["directory"].mkdir(parents=True, exist_ok=False)
        _atomic_text(paths["task"], str(task))
        record: dict[str, Any] = {
            "schema_version": 1,
            "engine": "opencode_cli",
            "job_id": job_id,
            "role": str(role),
            "worker_slot": str(worker_slot),
            "model_id": str(model_id),
            "cli_model_id": selected_model,
            "attempt_id": str(attempt_id or job_id),
            "authorization_context": dict(auth_context) if isinstance(auth_context, dict) else None,
            "catalog_snapshot_sha256": auth_context.get("catalog_snapshot_sha256") if isinstance(auth_context, dict) else None,
            "catalog_fetched_at": auth_context.get("catalog_fetched_at") if isinstance(auth_context, dict) else None,
            "policy_fingerprint": auth_context.get("policy_fingerprint") if isinstance(auth_context, dict) else None,
            "input_signature": input_signature,
            "task_sha256": task_sha256,
            "agent_policy_sha256": agent_policy_sha256,
            "task_file": str(paths["task"].resolve()),
            "events_path": str(paths["events"].resolve()),
            "stderr_path": str(paths["stderr"].resolve()),
            "project_root": str(root),
            "artifact_path": artifact_target,
            "result_path": result_target,
            "pid": None,
            "session_id": None,
            "requested_session_id": requested_session_id,
            "session_continued": False,
            "session_mismatch": False,
            "last_message_id": None,
            "state": "starting",
            "created_at": _now(),
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "usage": {},
            "error": None,
        }
        _atomic_json(paths["record"], record)

        arguments = [
            "run",
            "--standalone",
            "--format", "json",
            "--agent", agent_id,
            "--model", selected_model,
        ]
        if requested_session_id:
            arguments.extend(["--session", requested_session_id])
        arguments.extend([
            "--file", str(paths["task"].resolve()),
            "Follow the attached task instructions. Return the complete deliverable as the final assistant message, without a preamble or code fence.",
        ])
        command = _command(executable, arguments)
        environment = os.environ.copy()
        environment["NO_COLOR"] = "1"
        # The inline policy is authoritative for this Worker; ignore any
        # inherited permission override that could change its effective rules.
        environment.pop("OPENCODE_PERMISSION", None)
        # Pin OpenCode's workspace explicitly. On Windows, inherited PWD can
        # differ from the actual process cwd and redirect the session elsewhere.
        environment["PWD"] = str(root)
        # Enforce the read-only boundary through OpenCode's inline config
        # permissions as well as the Markdown Agent frontmatter. This config
        # layer is applied after project config; machine-managed policy remains
        # the administrator-controlled final authority.
        environment["OPENCODE_CONFIG_CONTENT"] = json.dumps(
            _worker_permission_config(),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            sup_res = run_supervised_cli_job(
                state_dir=paths["record"].parent,
                attempt_id=job_id,
                job_id=job_id,
                output_path=paths["events"],
                command=command,
                stdout_path=paths["events"],
                stderr_path=paths["stderr"],
                cwd=str(root),
                env=environment,
            )
            process = None
            record["supervisor_pid"] = sup_res.get("supervisor_pid")
        except Exception as exc:
            record["state"] = "failed"
            record["error"] = _redact(f"OpenCode CLI process could not start: {type(exc).__name__}: {exc}")
            record["finished_at"] = _now()
            record["start_failed"] = True
            _atomic_json(paths["record"], record)
            # Popen raising proves no Worker process was created. Return the
            # durable Job ID so the orchestrator can read this terminal failure
            # and safely move to the next authorized model.
            return {
                "job_id": job_id,
                "session_id": None,
                "sessionId": None,
                "requested_session_id": requested_session_id,
                "session_continued": False,
                "session_mismatch": False,
                "last_message_id": None,
                "pid": None,
                "state": "failed",
                "start_failed": True,
                "error": record["error"],
                "engine": "opencode_cli",
            }

        if process is not None:
            effective_pid: int | None = int(process.pid)
            process_token = _process_start_token(effective_pid)
            self._processes[job_id] = process
        else:
            raw_sup_pid = sup_res.get("supervisor_pid")
            effective_pid = int(raw_sup_pid) if raw_sup_pid else None
            process_token = _process_start_token(effective_pid) if effective_pid else None
        record["pid"] = effective_pid
        record["process_start_token"] = process_token
        record["state"] = "running"
        record["started_at"] = _now()
        record["command"] = command
        _atomic_json(paths["record"], record)
        return {
            "job_id": job_id,
            "session_id": None,
            "sessionId": None,
            "requested_session_id": requested_session_id,
            "session_continued": False,
            "session_mismatch": False,
            "last_message_id": None,
            "pid": effective_pid,
            "supervisor_pid": sup_res.get("supervisor_pid"),
            "attempt_id": record["attempt_id"],
            "task_sha256": task_sha256,
            "agent_policy_sha256": agent_policy_sha256,
            "catalog_snapshot_sha256": record.get("catalog_snapshot_sha256"),
            "catalog_fetched_at": record.get("catalog_fetched_at"),
            "policy_fingerprint": record.get("policy_fingerprint"),
            "state": "running",
            "engine": "opencode_cli",
        }

    def _terminate_verified_pid(
        self, pid: int, *, process: subprocess.Popen | None, job_id: str
    ) -> None:
        try:
            if pid > 0 and _pid_running(pid):
                if os.name == "nt":
                    killed = subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    if killed.returncode != 0 and _pid_running(pid):
                        raise OpenCodeCLIError(
                            "Windows could not confirm termination of the OpenCode Worker process tree."
                        )
                else:
                    os.kill(pid, 15)
            if process is not None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            self._processes.pop(job_id, None)

    def _refresh(self, root: Path, job_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        paths, record = self._load_record(root, job_id)
        if record.get("state") in TERMINAL_STATES:
            return paths, record

        process = self._processes.get(job_id)
        exit_code = process.poll() if process is not None else None
        if process is not None and exit_code is None:
            events = _read_events(paths["events"])
            session_id = _session_id(events)
            if session_id and session_id != record.get("session_id"):
                record["session_id"] = session_id
                _atomic_json(paths["record"], record)
            rate_limit_err = _long_rate_limit_retry_error(events) or _terminal_event_error(events)
            if rate_limit_err:
                self._terminate_verified_pid(int(process.pid), process=process, job_id=job_id)
                record.update({
                    "state": "failed",
                    "error": rate_limit_err,
                    "finished_at": _now(),
                })
                _atomic_json(paths["record"], record)
            return paths, record

        sup_state: dict[str, Any] | None = None
        sup_warning: str | None = None
        sup_path = paths["record"].parent / f"{job_id}.supervisor.json"
        if sup_path.is_file():
            try:
                cand = json.loads(sup_path.read_text(encoding="utf-8"))
                if isinstance(cand, dict):
                    rec_sup_pid = record.get("supervisor_pid")
                    cand_sup_pid = cand.get("supervisor_pid")
                    rec_created = str(record.get("created_at") or "")
                    cand_updated = str(cand.get("updated_at") or "")
                    rec_att = str(record.get("attempt_id") or "")
                    cand_att = str(cand.get("attempt_id") or "")
                    if str(cand.get("job_id") or "") != job_id:
                        sup_warning = "supervisor_job_id_mismatch"
                    elif cand_att and cand_att != job_id:
                        sup_warning = f"stale_supervisor_attempt:{cand_att}!={job_id}"
                    elif rec_sup_pid and cand_sup_pid and int(rec_sup_pid) != int(cand_sup_pid):
                        sup_warning = f"stale_supervisor_pid:{cand_sup_pid}!={rec_sup_pid}"
                    elif rec_created and cand_updated and cand_updated < rec_created:
                        sup_warning = f"stale_supervisor_timestamp:{cand_updated}<{rec_created}"
                    else:
                        sup_state = cand
            except (OSError, json.JSONDecodeError, ValueError):
                sup_warning = "supervisor_json_unreadable"

        sup_has_exit = sup_state is not None and isinstance(sup_state.get("child_exit_code"), int)

        unverified_live_pid = False
        if process is None and not sup_has_exit:
            recorded_pid = int(record.get("pid") or 0)
            if _recorded_pid_matches(record):
                events = _read_events(paths["events"])
                session_id = _session_id(events)
                if session_id and session_id != record.get("session_id"):
                    record["session_id"] = session_id
                    _atomic_json(paths["record"], record)
                rate_limit_err = _long_rate_limit_retry_error(events) or _terminal_event_error(events)
                if rate_limit_err:
                    self._terminate_verified_pid(recorded_pid, process=None, job_id=job_id)
                    record.update({
                        "state": "failed",
                        "error": rate_limit_err,
                        "finished_at": _now(),
                    })
                    _atomic_json(paths["record"], record)
                return paths, record
            # A live PID with a different/unavailable creation token is
            # ambiguous: it may be a reused PID, not the original Worker.
            unverified_live_pid = _pid_running(recorded_pid)

        if unverified_live_pid and record.get("exit_code") is None:
            # A live but unverifiable PID may be the original Worker or a reused
            # PID. Do not start session-export servers, reconcile, terminate, or
            # dispatch a duplicate until process ownership can be established.
            record["state"] = "outcome_unknown"
            record["finished_at"] = None
            record["error"] = (
                "A process still owns the recorded PID, but its creation identity "
                "cannot be verified. No process was touched; reconcile this exact Job."
            )
            _atomic_json(paths["record"], record)
            return paths, record

        events = _read_events(paths["events"])
        session_id = _session_id(events) or record.get("session_id")
        req_session_id = record.get("requested_session_id")
        if req_session_id and not session_id:
            session_id = _session_id(events)
        last_message_id = _last_message_id(events) or record.get("last_message_id")
        exported = _session_export_summary(
            resolve_cli() or "",
            session_id,
            project_root=root,
            target_message_id=last_message_id if req_session_id else None,
        )
        if not last_message_id and exported.get("last_message_id") and not req_session_id:
            last_message_id = exported.get("last_message_id")
        events_final_text = _final_text(events)
        if req_session_id:
            # On continued multi-turn sessions, prefer this Job's own event text
            # or message-matched export so prior turns can never leak through.
            final_text = events_final_text or (exported.get("final_text") if last_message_id else "")
            usage = _usage(events) or exported.get("usage")
        else:
            final_text = exported.get("final_text") or events_final_text
            usage = exported.get("usage") or _usage(events)
        event_error = _event_error(events) or (
            _redact(str(exported.get("error")))[:1200] if exported.get("error") else None
        )
        terminal_reason = (exported.get("finish") if (not req_session_id or last_message_id) else None) or _terminal_reason(events)
        recovered_without_exit_code = process is None and record.get("exit_code") is None

        if process is not None:
            exit_code = int(exit_code)
        else:
            saved_code = record.get("exit_code")
            if isinstance(saved_code, int):
                exit_code = int(saved_code)
            elif sup_has_exit:
                exit_code = int(sup_state["child_exit_code"])
            else:
                exit_code = None
        if sup_warning:
            record["supervisor_identity_warning"] = sup_warning
            record["recovery_required"] = True

        if exit_code == 0:
            if final_text and terminal_reason != "error":
                state = "completed"
            elif event_error or terminal_reason == "error":
                state = "failed"
            else:
                # A clean CLI exit without a recoverable final response does not
                # prove the Worker task failed; do not trigger a blind retry.
                state = "outcome_unknown"
        elif exit_code is not None:
            state = "failed"
        elif recovered_without_exit_code and final_text and terminal_reason in {"stop", "complete", "completed"}:
            state = "completed"
        elif event_error:
            state = "failed"
        else:
            state = "outcome_unknown"

        if state == "completed":
            if record.get("artifact_path"):
                from scripts.worker_artifacts import prepare_worker_artifact
                prepare_worker_artifact(
                    record["artifact_path"],
                    content=final_text,
                    role=record["role"],
                    model_id=record["model_id"],
                    input_signature=str(record.get("input_signature") or ""),
                    identity=_worker_artifact_identity(record),
                )
            if record.get("result_path"):
                _atomic_text(Path(record["result_path"]), final_text)

        error = event_error
        if state == "failed" and not error:
            try:
                error = _redact(paths["stderr"].read_text(encoding="utf-8", errors="replace")[-1800:])
            except OSError:
                error = None
            if not error:
                error = f"OpenCode CLI exited with code {exit_code}."

        session_continued = bool(req_session_id and session_id == req_session_id)
        session_mismatch = bool(req_session_id and session_id and session_id != req_session_id)
        record.update({
            "state": state,
            "session_id": session_id,
            "requested_session_id": req_session_id,
            "session_continued": session_continued,
            "session_mismatch": session_mismatch,
            "last_message_id": last_message_id,
            "exit_code": exit_code,
            "usage": usage,
            "error": error,
            "terminal_reason": terminal_reason,
            "finished_at": _now() if state in TERMINAL_STATES else None,
            "final_text_sha256": _sha256(final_text.encode("utf-8")) if final_text else None,
        })
        _atomic_json(paths["record"], record)
        if process is not None:
            self._processes.pop(job_id, None)
        return paths, record

    def wait_result(
        self,
        *,
        job_id: str,
        raw_root: str,
        timeout_seconds: int = 45,
        poll_interval: float = 2.0,
        **_ignored: Any,
    ) -> dict[str, Any]:
        root = Path(raw_root).resolve()
        deadline = time.monotonic() + max(0, float(timeout_seconds))
        while True:
            paths, record = self._refresh(root, job_id)
            state = str(record.get("state") or "outcome_unknown")
            if state in TERMINAL_STATES or state == "outcome_unknown":
                return {
                    "job_id": job_id,
                    "session_id": record.get("session_id"),
                    "requested_session_id": record.get("requested_session_id"),
                    "session_continued": bool(record.get("session_continued", False)),
                    "session_mismatch": bool(record.get("session_mismatch", False)),
                    "last_message_id": record.get("last_message_id"),
                    "state": state,
                    "terminal_state": state,
                    "exit_code": record.get("exit_code"),
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "job_id": job_id,
                    "session_id": record.get("session_id"),
                    "requested_session_id": record.get("requested_session_id"),
                    "session_continued": bool(record.get("session_continued", False)),
                    "session_mismatch": bool(record.get("session_mismatch", False)),
                    "last_message_id": record.get("last_message_id"),
                    "state": "running",
                    "terminal_state": "running",
                    "pid": record.get("pid"),
                }
            time.sleep(min(max(0.1, float(poll_interval)), remaining))

    def job_result(self, *, job_id: str, raw_root: str, **_ignored: Any) -> dict[str, Any]:
        paths, record = self._refresh(Path(raw_root).resolve(), job_id)
        state = str(record.get("state") or "outcome_unknown")
        events = _read_events(paths["events"])
        result = ""
        if state == "completed":
            # Python's atomic result/staging files are populated from the
            # Session Export final assistant message and outrank event fragments.
            result_path = record.get("result_path")
            if result_path:
                try:
                    result = Path(result_path).read_text(encoding="utf-8")
                except OSError:
                    result = ""
            if not result and record.get("artifact_path"):
                try:
                    from scripts.worker_artifacts import worker_artifact_paths
                    staging = worker_artifact_paths(record["artifact_path"])["staging"]
                    result = staging.read_text(encoding="utf-8") if staging.is_file() else ""
                except (OSError, ValueError):
                    result = ""
        if not result:
            result = _final_text(events)
        usage = record.get("usage") if isinstance(record.get("usage"), dict) else _usage(events)
        return {
            "job_id": job_id,
            "session_id": record.get("session_id") or _session_id(events),
            "requested_session_id": record.get("requested_session_id"),
            "session_continued": bool(record.get("session_continued", False)),
            "session_mismatch": bool(record.get("session_mismatch", False)),
            "last_message_id": record.get("last_message_id") or _last_message_id(events),
            "state": state,
            "terminal_state": state,
            "result": result,
            "output": result,
            "usage": usage,
            "usage_so_far": usage,
            "error": record.get("error"),
            "exit_code": record.get("exit_code"),
            "engine": "opencode_cli",
        }

    def cancel_worker(self, *, job_id: str, raw_root: str, **_ignored: Any) -> dict[str, Any]:
        root = Path(raw_root).resolve()
        paths, record = self._load_record(root, job_id)
        process = self._processes.get(job_id)
        pid = int(record.get("pid") or 0)

        # An in-memory Popen handle is authoritative. After a controller restart,
        # a PID may be touched only when its OS creation token still matches.
        if process is None or process.poll() is not None:
            paths, record = self._refresh(root, job_id)
            state = str(record.get("state") or "outcome_unknown")
            if state == "completed":
                return {"job_id": job_id, "state": state, "terminated": False}
            if state in {"failed", "interrupted"}:
                if not record.get("cancelled_by_controller"):
                    record["cancelled_by_controller"] = True
                    _atomic_json(paths["record"], record)
                return {"job_id": job_id, "state": state, "terminated": False}
            if state == "outcome_unknown":
                if (
                    not _pid_running(pid)
                    and not record.get("final_text_sha256")
                    and isinstance(record.get("exit_code"), int)
                    and not isinstance(record.get("exit_code"), bool)
                ):
                    record["state"] = "interrupted"
                    record["finished_at"] = record.get("finished_at") or _now()
                    record["error"] = record.get("error") or "Worker was cancelled by the local controller."
                    record["cancelled_by_controller"] = True
                    _atomic_json(paths["record"], record)
                    return {"job_id": job_id, "state": "interrupted", "terminated": False}
                return {"job_id": job_id, "state": state, "terminated": False}
            if _pid_running(pid) and not _recorded_pid_matches(record):
                record["state"] = "outcome_unknown"
                record["finished_at"] = None
                record["error"] = (
                    "A process still owns the recorded PID, but its creation identity "
                    "cannot be verified. It was left untouched to avoid terminating "
                    "an unrelated process."
                )
                _atomic_json(paths["record"], record)
                return {"job_id": job_id, "state": "outcome_unknown", "terminated": False}
            if not _recorded_pid_matches(record):
                record["state"] = "outcome_unknown"
                record["finished_at"] = None
                record["error"] = (
                    "Worker process identity is unavailable after controller restart; "
                    "no process was terminated."
                )
                _atomic_json(paths["record"], record)
                return {"job_id": job_id, "state": "outcome_unknown", "terminated": False}

        try:
            if os.name == "nt":
                killed = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if killed.returncode != 0 and _pid_running(pid):
                    raise OpenCodeCLIError(
                        "Windows could not confirm termination of the OpenCode Worker process tree."
                    )
            else:
                os.kill(pid, 15)
            if process is not None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            self._processes.pop(job_id, None)

        record["state"] = "interrupted"
        record["finished_at"] = _now()
        record["error"] = "Worker was cancelled by the local controller."
        record["cancelled_by_controller"] = True
        _atomic_json(paths["record"], record)
        return {"job_id": job_id, "state": "interrupted", "terminated": True}


def archive_stale_dead_cli_jobs(
    project_root: str | Path,
    *,
    max_age_hours: float = 24.0,
    now_ts: float | None = None,
    pid_running_fn: Any = None,
) -> dict[str, Any]:
    """Move-only archival of confirmed-dead CLI Job directories older than `max_age_hours`.

    Safety invariants:
    - Never deletes evidence; moves directories intact into
      `data/runtime/opencode/cli_jobs_archive/auto_<YYYYMMDD>/<job_id>`.
    - Never moves any job whose process tree is active (`ACTIVE_VERIFIED`) or
      unverifiable (`PROCESS_IDENTITY_UNKNOWN`).
    - Never moves any job modified within `max_age_hours`.
    """
    root = Path(project_root).resolve()
    jobs_root = root / "data" / "runtime" / "opencode" / "cli_jobs"
    summary: dict[str, Any] = {
        "archived": [],
        "skipped_recent": [],
        "skipped_active": [],
        "skipped_unknown": [],
        "archive_dir": None,
    }
    if not jobs_root.is_dir():
        return summary

    current_ts = float(time.time() if now_ts is None else now_ts)
    cutoff_ts = current_ts - max(0.0, float(max_age_hours)) * 3600.0
    date_tag = datetime.fromtimestamp(current_ts, tz=timezone.utc).strftime("%Y%m%d")
    archive_base = root / "data" / "runtime" / "opencode" / "cli_jobs_archive" / f"auto_{date_tag}"

    archivable_states = {
        "TERMINAL_FAILED",
        "TERMINAL_INTERRUPTED",
        "TERMINAL_CANCELLED",
        "DEAD_NO_OUTPUT",
        "DEAD_OUTPUT_AMBIGUOUS",
        "COMPLETED_RESULT_RECOVERED",
    }

    try:
        entries = sorted(jobs_root.iterdir())
    except OSError:
        return summary

    for job_dir in entries:
        if not job_dir.is_dir():
            continue
        job_id = job_dir.name
        if not _JOB_ID_RE.fullmatch(job_id):
            continue

        # Determine authoritative age timestamp: prefer the job's own created_at /
        # started_at from job.json so periodic status refreshes rewriting job.json
        # mtime never keep a dead historical job immortal.
        reference_ts: float | None = None
        record_json_path = job_dir / "job.json"
        if record_json_path.is_file():
            try:
                rec_data = json.loads(record_json_path.read_text(encoding="utf-8"))
                if isinstance(rec_data, dict):
                    for ts_key in ("created_at", "started_at"):
                        raw_ts = str(rec_data.get(ts_key) or "").strip()
                        if not raw_ts:
                            continue
                        try:
                            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            reference_ts = dt.timestamp()
                            break
                        except ValueError:
                            continue
            except (OSError, json.JSONDecodeError, ValueError):
                reference_ts = None

        if reference_ts is None:
            newest_mtime = 0.0
            try:
                newest_mtime = max(newest_mtime, job_dir.stat().st_mtime)
                for child in job_dir.iterdir():
                    try:
                        newest_mtime = max(newest_mtime, child.stat().st_mtime)
                    except OSError:
                        continue
            except OSError:
                summary["skipped_unknown"].append(job_id)
                continue
            reference_ts = newest_mtime

        if reference_ts > cutoff_ts:
            summary["skipped_recent"].append(job_id)
            continue

        observation = inspect_cli_job_lifecycle(root, job_id, pid_running_fn=pid_running_fn)
        obs_state = str(observation.get("state") or "PROCESS_IDENTITY_UNKNOWN")
        if obs_state == "ACTIVE_VERIFIED":
            summary["skipped_active"].append(job_id)
            continue
        if obs_state not in archivable_states:
            summary["skipped_unknown"].append(job_id)
            continue

        try:
            archive_base.mkdir(parents=True, exist_ok=True)
            target = archive_base / job_id
            if target.exists():
                target = archive_base / f"{job_id}_{int(current_ts)}"
            shutil.move(str(job_dir), str(target))
            summary["archived"].append(job_id)
            summary["archive_dir"] = str(archive_base)
        except OSError:
            summary["skipped_unknown"].append(job_id)
            continue

    return summary


CLIENT = OpenCodeCLIClient()
core = type("OpenCodeCLI", (), {"CLIENT": CLIENT, "__file__": __file__})()


def run_supervised_cli_job(
    *,
    state_dir: Path,
    attempt_id: str,
    job_id: str,
    output_path: Path,
    command: list[str],
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Dispatch or reconnect to a detached LocalWorkerSupervisor owning the CLI subprocess."""
    from scripts.local_worker_supervisor import LocalWorkerSupervisor, spawn_detached_supervisor

    sup = LocalWorkerSupervisor(state_dir)
    can, reason = sup.can_dispatch(attempt_id)
    if not can:
        st = sup.reconcile_on_reconnect(attempt_id)
        return {
            "dispatched": False,
            "reason": reason,
            "attempt_id": attempt_id,
            "job_id": job_id,
            "local_state": st.local_state if st else "unknown",
            "remote_state": st.remote_state if st else "unknown",
        }
    sup_pid = spawn_detached_supervisor(
        state_dir=state_dir,
        chunk_id=attempt_id,
        attempt_id=attempt_id,
        job_id=job_id,
        output_path=output_path,
        child_cmd=command,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        cwd=cwd,
        env=env,
    )
    return {
        "dispatched": True,
        "reason": "started",
        "attempt_id": attempt_id,
        "job_id": job_id,
        "supervisor_pid": sup_pid,
    }
