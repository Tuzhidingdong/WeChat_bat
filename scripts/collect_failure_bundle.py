"""Collect a privacy-filtered support bundle after an unattended run fails."""
from __future__ import annotations

import json
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LOG_ROOT = ROOT / "logs" / "launcher"
MAX_FILE_BYTES = 3 * 1024 * 1024
SECRET_KEY_PARTS = ("secret", "cookie", "authorization", "password", "credential")
SECRET_KEYS = {"token", "access_token", "refresh_token", "auth_token", "bearer_token", "api_key"}


def redact_text(value: str) -> str:
    value = re.sub(
        r"(?i)(access_token|refresh_token|appsecret|app_secret|cookie|authorization|password|token)(\s*[=:]\s*)[^&\s,;]+",
        r"\1\2[REDACTED]",
        value or "",
    )
    return re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", value)


def sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            normalized = str(key).casefold()
            if normalized in SECRET_KEYS or any(part in normalized for part in SECRET_KEY_PARTS):
                continue
            result[str(key)] = sanitize(item)
        return result
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def _safe_relative(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        return path.name


def _add_text(archive: zipfile.ZipFile, path: Path, arcname: str) -> bool:
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return False
        raw = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix.casefold() in {".json", ".jsonl"}:
            if path.suffix.casefold() == ".json":
                try:
                    raw = json.dumps(sanitize(json.loads(raw)), ensure_ascii=False, indent=2)
                except json.JSONDecodeError:
                    raw = redact_text(raw)
            else:
                sanitized_lines = []
                for line in raw.splitlines():
                    try:
                        sanitized_lines.append(json.dumps(sanitize(json.loads(line)), ensure_ascii=False))
                    except json.JSONDecodeError:
                        sanitized_lines.append(redact_text(line))
                raw = "\n".join(sanitized_lines)
        else:
            raw = redact_text(raw)
        archive.writestr(arcname, raw.encode("utf-8"))
        return True
    except (OSError, UnicodeError, zipfile.BadZipFile):
        return False


def main() -> int:
    latest_path = LOG_ROOT / "latest_run.json"
    latest: dict[str, Any] = {}
    if latest_path.is_file():
        try:
            payload = json.loads(latest_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("latest launcher record must be a JSON object")
            latest = payload
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"Cannot read latest launcher record: {exc}")
            return 2
    elif not (LOG_ROOT / "bootstrap-error.txt").is_file():
        print(
            "No launcher run record or bootstrap error was found. "
            f"Expected one of: {latest_path}, {LOG_ROOT / 'bootstrap-error.txt'}"
        )
        return 2

    run_dir_value = latest.get("controller_run_dir")
    run_dir = Path(run_dir_value) if run_dir_value else None
    if run_dir and not run_dir.is_absolute():
        run_dir = ROOT / run_dir

    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S")
    bundle = LOG_ROOT / f"diagnostic_bundle_{stamp}.zip"
    added = []
    skipped = [
        "OpenCode raw events.jsonl and task.md (may contain full prompts, source text and model output)",
        "Browser profiles, cookies, config/accounts.json, config/browser.json and environment files",
        "Credentials, tokens, API keys and authentication databases",
    ]
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        readme = (
            "WeChat Control diagnostic bundle\n"
            f"Created: {datetime.now().astimezone().isoformat()}\n"
            "Only operational metadata and redacted logs are included.\n\n"
            "Intentionally excluded:\n- " + "\n- ".join(skipped) + "\n"
        )
        archive.writestr("DIAGNOSTIC_README.txt", readme.encode("utf-8"))

        fixed = [
            latest_path,
            LOG_ROOT / "latest_error.txt",
            LOG_ROOT / "bootstrap-error.txt",
        ]
        launcher_log = latest.get("launcher_log")
        if launcher_log:
            fixed.append(Path(launcher_log))
        for path in fixed:
            if _add_text(archive, path, "launcher/" + path.name):
                added.append(_safe_relative(path))

        if run_dir and run_dir.is_dir():
            for name in (
                "controller_manifest.json", "events.jsonl", "preflight.json",
                "final_report.json", "worker_jobs.jsonl",
            ):
                path = run_dir / name
                if _add_text(archive, path, "controller/" + name):
                    added.append(_safe_relative(path))

            for account_dir in (run_dir / "guoke_lowcarbon", run_dir / "research_subscription"):
                if not account_dir.is_dir():
                    continue
                for name in (
                    "account_state.json", "delivery_result.json",
                    "collection_result.json", "stdout.log", "stderr.log",
                ):
                    path = account_dir / name
                    if _add_text(archive, path, f"controller/{account_dir.name}/{name}"):
                        added.append(_safe_relative(path))

        usage_path = ROOT / "data" / "runtime" / "opencode" / "model_usage.jsonl"
        if _add_text(archive, usage_path, "runtime/model_usage.jsonl"):
            added.append(_safe_relative(usage_path))

        cli_jobs = ROOT / "data" / "runtime" / "opencode" / "cli_jobs"
        if cli_jobs.is_dir():
            for record in cli_jobs.glob("*/job.json"):
                if _add_text(archive, record, f"worker_jobs/{record.parent.name}/job.json"):
                    added.append(_safe_relative(record))

        archive.writestr(
            "BUNDLE_INDEX.json",
            json.dumps(
                {"included_files": added, "excluded_categories": skipped},
                ensure_ascii=False, indent=2,
            ).encode("utf-8"),
        )

    print(f"Diagnostic bundle: {bundle}")
    print(f"Included operational files: {len(added)}")
    print("Raw OpenCode event streams, task prompts, credentials and browser profiles were excluded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
