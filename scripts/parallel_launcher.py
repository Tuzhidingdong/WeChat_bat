"""Prepare and run two isolated account instances under one shared coordinator.

This launcher never opens, copies, deletes, or edits browser profiles. It copies only
source code and account-filtered JSON configuration into an external runtime root.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.global_worker_coordinator import (
    CoordinatorError,
    GlobalWorkerCoordinator,
    _process_state,
    process_start_token,
)
ACCOUNTS = ("guoke_lowcarbon", "research_subscription")
ACCOUNT_LABELS = {
    "guoke_lowcarbon": "国科低碳视界",
    "research_subscription": "成核生长",
}
CONFIG_REQUIRED = {"accounts.json", "browser.json"}
COPYABLE_CONFIG_SUFFIXES = {".json"}
IGNORED_DIRS = {
    ".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".opencode", ".agents", "data", "logs", "output", "outputs", "reports", "artifacts", "temp", "work", "browser-profiles",
}
IGNORED_FILES = {
    ".env", ".env.local", ".parallel_instance.json",
}


def _resolve_account_selection(value: str | None) -> tuple[str, ...]:
    raw = str(value or "all").strip()
    if raw.lower() == "all":
        return ACCOUNTS
    if raw not in ACCOUNTS:
        raise ValueError(f"Unsupported account selection: {raw}")
    return (raw,)


def default_parallel_root() -> Path:
    configured = os.environ.get("WECHAT_PARALLEL_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return (Path(base) / "WeChatDraftParallel").resolve()


def _ignore_source(
    source_root: Path,
    protected_profiles: set[Path],
    directory: str,
    names: list[str],
) -> set[str]:
    ignored = set()
    current_dir = Path(directory).resolve()
    for name in names:
        candidate = (current_dir / name).resolve()
        is_profile_tree = any(
            candidate == profile or profile in candidate.parents
            for profile in protected_profiles
        )
        if is_profile_tree:
            ignored.add(name)
        elif name in IGNORED_DIRS or name in IGNORED_FILES or name.lower().startswith(".env"):
            ignored.add(name)
        elif name.lower().endswith((".pyc", ".pyo", ".sqlite", ".sqlite3", ".db", ".log")):
            ignored.add(name)
        elif name.lower() == "config" and current_dir == source_root:
            ignored.add(name)
    return ignored


def _filter_account_payload(value: Any, account_key: str) -> Any:
    """Remove the other account's keyed configuration at every nesting level."""
    if isinstance(value, list):
        return [_filter_account_payload(item, account_key) for item in value]
    if not isinstance(value, dict):
        return value
    filtered: dict[str, Any] = {}
    for key, item in value.items():
        if key in ACCOUNTS and key != account_key:
            continue
        if key == "accounts" and isinstance(item, dict):
            selected = item.get(account_key)
            filtered[key] = {
                account_key: _filter_account_payload(selected, account_key)
            } if isinstance(selected, dict) else {}
        else:
            filtered[key] = _filter_account_payload(item, account_key)
    return filtered


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CoordinatorError(f"Required configuration is unreadable: {path.name} ({type(exc).__name__}).") from exc
    if not isinstance(payload, dict):
        raise CoordinatorError(f"Configuration must contain a JSON object: {path.name}.")
    return payload


def _account_map(payload: dict[str, Any]) -> dict[str, Any]:
    accounts = payload.get("accounts", payload)
    if not isinstance(accounts, dict):
        raise CoordinatorError("accounts.json must contain an account object.")
    return accounts


def validate_source_configuration(
    source_root: Path,
    *,
    skip_collections: bool,
    account_keys: tuple[str, ...] = ACCOUNTS,
) -> dict[str, Path]:
    config_root = source_root / "config"
    required = set(CONFIG_REQUIRED)
    if not skip_collections:
        required.add("collections.json")
    missing = sorted(name for name in required if not (config_root / name).is_file())
    if missing:
        raise CoordinatorError(
            "Parallel deployment requires local, gitignored configuration: " + ", ".join(missing)
        )
    if not account_keys or any(key not in ACCOUNTS for key in account_keys):
        raise CoordinatorError("Parallel account selection is empty or unsupported.")

    accounts_payload = _read_json(config_root / "accounts.json")
    account_map = _account_map(accounts_payload)
    profiles: dict[str, Path] = {}
    for account_key in account_keys:
        item = account_map.get(account_key)
        if not isinstance(item, dict):
            raise CoordinatorError(f"accounts.json is missing account entry {account_key}.")
        raw = str(item.get("profile_dir") or "").strip()
        if not raw:
            raise CoordinatorError(f"accounts.json has no profile_dir for {account_key}.")
        profile = Path(raw).expanduser()
        if not profile.is_absolute():
            profile = source_root / profile
        # Keep the configured absolute path spelling for the deployed account config.
        # resolve() may rewrite a Windows user path to its 8.3 alias or canonical casing.
        profile = profile.absolute()
        if not profile.is_dir():
            raise CoordinatorError(f"Configured Edge Profile directory is unavailable for {account_key}.")
        profiles[account_key] = profile

    selected_profiles = [profile.resolve() for profile in profiles.values()]
    for index, first in enumerate(selected_profiles):
        for second in selected_profiles[index + 1:]:
            if first == second or first in second.parents or second in first.parents:
                raise CoordinatorError("The selected account Profile paths overlap; parallel launch is refused.")

    agents_root = (source_root / ".opencode" / "agents").resolve()
    for profile in selected_profiles:
        if (
            agents_root == profile
            or agents_root in profile.parents
            or profile in agents_root.parents
        ):
            raise CoordinatorError("An Edge Profile path overlaps the restricted Worker Agent directory.")
    required_agents = ("wechat-worker.md", "wechat-translator.md")
    missing_agents = [name for name in required_agents if not (agents_root / name).is_file()]
    if missing_agents:
        raise CoordinatorError(
            "Parallel deployment requires the existing restricted OpenCode Worker policies under "
            ".opencode/agents: " + ", ".join(missing_agents)
        )
    return profiles


def _copy_account_config(source_config: Path, target_config: Path, account_key: str) -> None:
    target_config.mkdir(parents=True, exist_ok=True)
    for old in target_config.iterdir():
        if old.is_dir():
            shutil.rmtree(old)
        else:
            old.unlink()
    for path in sorted(source_config.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in COPYABLE_CONFIG_SUFFIXES:
            continue
        relative = path.relative_to(source_config)
        if any(part in IGNORED_DIRS for part in relative.parts):
            continue
        target = target_config / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() == ".json":
            payload = _read_json(path)
            scoped = _filter_account_payload(payload, account_key)
            target.write_text(
                json.dumps(scoped, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        else:
            shutil.copy2(path, target)


def _copy_profile_card(source_root: Path, instance_root: Path, account_key: str) -> None:
    config_path = instance_root / "config" / "collections.json"
    if not config_path.is_file():
        return
    collection_payload = _read_json(config_path)
    accounts = collection_payload.get("accounts", {})
    account = accounts.get(account_key) if isinstance(accounts, dict) else None
    if not isinstance(account, dict):
        return
    value = str(account.get("profile_card_template") or "").strip()
    if not value:
        return
    relative = Path(value)
    if relative.is_absolute() or not relative.parts:
        raise CoordinatorError(f"Invalid profile-card asset path for {account_key}.")
    source = (source_root / relative).resolve()
    source_data = (source_root / "data").resolve()
    if not source.is_relative_to(source_data):
        raise CoordinatorError(f"Profile-card asset for {account_key} is outside the data directory.")
    if not source.is_file():
        raise CoordinatorError(f"Profile-card asset is missing for {account_key}: {relative.as_posix()}.")
    target = instance_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def _copy_account_learning_state(source_root: Path, instance_root: Path, account_key: str) -> None:
    source = source_root / "data" / "analytics" / "topic_learning_state.json"
    target = instance_root / "data" / "analytics" / "topic_learning_state.json"
    if target.is_file():
        input_path = target
    elif source.is_file():
        input_path = source
    else:
        return
    try:
        payload = json.loads(input_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CoordinatorError(
            f"Topic learning state is unreadable; refusing to initialize {account_key}: {type(exc).__name__}."
        ) from exc
    if not isinstance(payload, dict):
        raise CoordinatorError("Topic learning state must be a JSON object.")
    account_weights = payload.get("account_tag_weights")
    if isinstance(account_weights, dict):
        selected = account_weights.get(account_key)
        payload["account_tag_weights"] = (
            {account_key: selected} if isinstance(selected, dict) else {}
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _seed_shared_editorial(source_root: Path, shared_editorial: Path) -> None:
    shared_editorial.mkdir(parents=True, exist_ok=True)
    source_editorial = source_root / "data" / "editorial"
    for name in ("history_ledger.json", "candidate_reservations.json"):
        source = source_editorial / name
        target = shared_editorial / name
        if source.is_file() and (
            not target.exists() or source.stat().st_mtime_ns > target.stat().st_mtime_ns
        ):
            shutil.copy2(source, target)


def _sync_shared_history_to_source(source_root: Path, shared_editorial: Path) -> None:
    """Propagate the shared cross-account history back to legacy single-account entrypoints."""
    source = source_root / "data" / "editorial" / "history_ledger.json"
    shared = shared_editorial / "history_ledger.json"
    if shared.is_file() and (
        not source.exists() or shared.stat().st_mtime_ns > source.stat().st_mtime_ns
    ):
        source.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(shared, source)


def _seed_shared_strategy(source_root: Path, shared_strategy: Path) -> None:
    """Keep the two account-specific weekly strategy sections in one shared input file."""
    shared_strategy.mkdir(parents=True, exist_ok=True)
    source_plan = source_root / "data" / "strategy" / "weekly_topic_plan.json"
    target_plan = shared_strategy / "weekly_topic_plan.json"
    if source_plan.is_file() and (
        not target_plan.exists() or source_plan.stat().st_mtime_ns > target_plan.stat().st_mtime_ns
    ):
        shutil.copy2(source_plan, target_plan)


def prepare_instance(
    source_root: str | Path,
    parallel_root: str | Path,
    account_key: str,
    coordinator_database: str | Path,
    shared_editorial: str | Path,
) -> Path:
    if account_key not in ACCOUNTS:
        raise ValueError(f"Unsupported account key: {account_key}")
    source = Path(source_root).expanduser().resolve()
    runtime_root = Path(parallel_root).expanduser().resolve()
    if (
        runtime_root == source
        or source in runtime_root.parents
        or runtime_root in source.parents
    ):
        raise CoordinatorError("Parallel runtime root must not overlap or contain the source checkout.")
    if not (source / "scripts" / "run_autonomous.py").is_file():
        raise CoordinatorError(f"Source checkout is not a WeChat_bat runtime root: {source}")
    source_accounts = _account_map(_read_json(source / "config" / "accounts.json"))
    account_profiles: dict[str, Path] = {}
    for key in ACCOUNTS:
        account_cfg = source_accounts.get(key)
        if not isinstance(account_cfg, dict) or not str(account_cfg.get("profile_dir") or "").strip():
            if key == account_key:
                raise CoordinatorError(f"Source account configuration is missing profile_dir for {key}.")
            continue
        configured = Path(str(account_cfg["profile_dir"])).expanduser()
        if not configured.is_absolute():
            configured = source / configured
        configured = configured.absolute()
        if not configured.is_dir():
            if key == account_key:
                raise CoordinatorError(f"Configured Edge Profile directory is unavailable for {key}.")
            continue
        account_profiles[key] = configured
    if account_key not in account_profiles:
        raise CoordinatorError(f"Configured Edge Profile directory is unavailable for {account_key}.")
    for profile in account_profiles.values():
        resolved_profile = profile.resolve()
        if (
            runtime_root == resolved_profile
            or runtime_root in resolved_profile.parents
            or resolved_profile in runtime_root.parents
        ):
            raise CoordinatorError(
                "Parallel runtime root overlaps an Edge Profile; refusing to write into or above a Profile."
            )

    instance_root = runtime_root / "instances" / account_key
    database = Path(coordinator_database).expanduser().resolve()
    if database == instance_root or instance_root in database.parents:
        raise CoordinatorError("Global coordinator DB must be outside every account instance root.")
    marker_path = instance_root / ".parallel_instance.json"
    existing_marker: dict[str, Any] | None = None
    if marker_path.is_file():
        existing_marker = _read_json(marker_path)
        if (
            existing_marker.get("schema_version") != 1
            or existing_marker.get("account_key") != account_key
            or existing_marker.get("instance_root") != str(instance_root.resolve())
            or existing_marker.get("coordinator_database") != str(database)
            or not str(existing_marker.get("instance_id") or "").strip()
        ):
            raise CoordinatorError(
                f"Existing instance identity does not match {account_key}; refusing to refresh its files."
            )

    shutil.copytree(
        source,
        instance_root,
        dirs_exist_ok=True,
        ignore=lambda directory, names: _ignore_source(
            source, {profile.resolve() for profile in account_profiles.values()}, directory, names
        ),
    )
    # Keep only the two existing restricted Worker policy files. No OpenCode
    # project config, machine/provider settings, or credentials enter an instance.
    target_opencode = instance_root / ".opencode"
    if target_opencode.exists():
        shutil.rmtree(target_opencode)
    source_agents = source / ".opencode" / "agents"
    required_agent_files = ("wechat-worker.md", "wechat-translator.md")
    missing_agents = [name for name in required_agent_files if not (source_agents / name).is_file()]
    if missing_agents:
        raise CoordinatorError(
            "Restricted Worker Agent policies are missing: " + ", ".join(missing_agents)
        )
    target_agents = target_opencode / "agents"
    target_agents.mkdir(parents=True, exist_ok=True)
    for name in required_agent_files:
        shutil.copy2(source_agents / name, target_agents / name)
    _copy_account_config(source / "config", instance_root / "config", account_key)
    account_config_path = instance_root / "config" / "accounts.json"
    if not account_config_path.is_file():
        raise CoordinatorError("Isolated instance is missing its account configuration.")
    target_accounts_payload = _read_json(account_config_path)
    scoped_accounts = _account_map(target_accounts_payload)
    if set(scoped_accounts) != {account_key}:
        raise CoordinatorError(f"Instance config leaked another account into {account_key}.")
    source_account = source_accounts.get(account_key)
    target_account = scoped_accounts.get(account_key)
    if not isinstance(source_account, dict) or not isinstance(target_account, dict):
        raise CoordinatorError(f"Account profile configuration is incomplete for {account_key}.")
    source_profile = account_profiles[account_key]
    target_account["profile_dir"] = str(source_profile)
    account_config_path.write_text(
        json.dumps(target_accounts_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    _copy_profile_card(source, instance_root, account_key)
    _copy_account_learning_state(source, instance_root, account_key)

    if existing_marker is not None:
        marker = existing_marker
        marker["source_root"] = str(source)
        marker["shared_editorial_dir"] = str(Path(shared_editorial).resolve())
    else:
        marker = {
            "schema_version": 1,
            "account_key": account_key,
            "instance_id": f"{account_key}-{uuid.uuid4().hex}",
            "instance_root": str(instance_root.resolve()),
            "source_root": str(source),
            "coordinator_database": str(database),
            "shared_editorial_dir": str(Path(shared_editorial).resolve()),
            "created_at": time.time(),
        }
    marker_path.write_text(
        json.dumps(marker, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return instance_root


def _ensure_coordinator_store_safe(database: Path, parallel_root: Path) -> None:
    """Never recreate a missing coordinator DB while persisted account runtime state exists."""
    if database.exists():
        return
    instances_root = parallel_root / "instances"
    if instances_root.is_dir():
        existing = [
            path for path in instances_root.iterdir()
            if path.is_dir() and any(path.iterdir())
        ]
        if existing:
            names = ", ".join(sorted(path.name for path in existing))
            raise CoordinatorError(
                "Global coordinator database is missing while account instance state still exists "
                f"({names}); refusing to create a new empty lease database. Restore the original DB "
                "or archive the entire parallel runtime root after proving all Workers are stopped."
            )


def _acquire_launcher_lock(shared_root: Path) -> tuple[Path, str]:
    lock_path = shared_root / ".parallel-launcher.lock"
    shared_root.mkdir(parents=True, exist_ok=True)
    token = process_start_token(os.getpid())
    if not token:
        raise CoordinatorError("Cannot verify the parallel launcher process identity.")
    lock_id = uuid.uuid4().hex
    payload = {
        "lock_id": lock_id,
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "process_start_token": token,
        "created_at": time.time(),
    }
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            return lock_path, lock_id
        except FileExistsError:
            try:
                old = json.loads(lock_path.read_text(encoding="utf-8"))
                state = _process_state(
                    str(old.get("hostname") or ""),
                    int(old.get("pid") or 0),
                    str(old.get("process_start_token") or ""),
                )
            except Exception as exc:
                raise CoordinatorError("Parallel launcher lock is unreadable; refusing a second launch.") from exc
            if state != "dead":
                raise CoordinatorError("Another parallel launcher is active or its process identity is unknown.")
            lock_path.unlink(missing_ok=True)
    raise CoordinatorError("Could not acquire the parallel launcher lock.")


def _release_launcher_lock(lock_path: Path, lock_id: str) -> None:
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
        if payload.get("lock_id") == lock_id:
            lock_path.unlink(missing_ok=True)
    except (OSError, json.JSONDecodeError):
        pass


def _instance_environment(
    base_env: dict[str, str],
    instance_root: Path,
    account_key: str,
    database: Path,
    shared_editorial: Path,
    shared_strategy: Path,
) -> dict[str, str]:
    marker = _read_json(instance_root / ".parallel_instance.json")
    env = dict(base_env)
    env.update({
        "WECHAT_PARALLEL_RUNTIME": "1",
        "WECHAT_PARALLEL_ACCOUNT_KEY": account_key,
        "WECHAT_PARALLEL_INSTANCE_ID": str(marker["instance_id"]),
        "WECHAT_PARALLEL_COORDINATOR_DB": str(database),
        "WECHAT_SHARED_EDITORIAL_DIR": str(shared_editorial),
        "WECHAT_SHARED_STRATEGY_DIR": str(shared_strategy),
        "WECHAT_PARALLEL_GLOBAL_MAX_WORKERS": env.get("WECHAT_PARALLEL_GLOBAL_MAX_WORKERS", "2"),
        "WECHAT_PARALLEL_ACCOUNT_MAX_WORKERS": env.get("WECHAT_PARALLEL_ACCOUNT_MAX_WORKERS", "1"),
        "WECHAT_PARALLEL_MODEL_MAX_WORKERS": env.get("WECHAT_PARALLEL_MODEL_MAX_WORKERS", "2"),
        "WECHAT_PARALLEL_PROVIDER_MAX_WORKERS": env.get("WECHAT_PARALLEL_PROVIDER_MAX_WORKERS", "2"),
        "WECHAT_PARALLEL_GLOBAL_MAX_RPM": env.get("WECHAT_PARALLEL_GLOBAL_MAX_RPM", "3"),
        "WECHAT_PARALLEL_GLOBAL_MAX_TPM": env.get("WECHAT_PARALLEL_GLOBAL_MAX_TPM", "1600000"),
        "WECHAT_PARALLEL_ACCOUNT_MAX_RPM": env.get("WECHAT_PARALLEL_ACCOUNT_MAX_RPM", "3"),
        "WECHAT_PARALLEL_ACCOUNT_MAX_TPM": env.get("WECHAT_PARALLEL_ACCOUNT_MAX_TPM", "1600000"),
        "WECHAT_PARALLEL_PROVIDER_MAX_RPM": env.get("WECHAT_PARALLEL_PROVIDER_MAX_RPM", "3"),
        "WECHAT_PARALLEL_PROVIDER_MAX_TPM": env.get("WECHAT_PARALLEL_PROVIDER_MAX_TPM", "1600000"),
        "WECHAT_PARALLEL_ACCOUNT_DAILY_BUDGET_USD": env.get("WECHAT_PARALLEL_ACCOUNT_DAILY_BUDGET_USD", "0"),
        "WECHAT_PARALLEL_GLOBAL_DAILY_BUDGET_USD": env.get("WECHAT_PARALLEL_GLOBAL_DAILY_BUDGET_USD", "0"),
        "WECHAT_WORKER_MAX_RPM": env.get("WECHAT_WORKER_MAX_RPM", "3"),
        "WECHAT_WORKER_MAX_TPM": env.get("WECHAT_WORKER_MAX_TPM", "2000000"),
        "WECHAT_WORKER_TPM_SAFETY_FACTOR": env.get("WECHAT_WORKER_TPM_SAFETY_FACTOR", "0.80"),
        "WECHAT_WORKER_MODEL_MAX_RPM": env.get("WECHAT_WORKER_MODEL_MAX_RPM", "3"),
        "WECHAT_WORKER_MODEL_MAX_TPM": env.get("WECHAT_WORKER_MODEL_MAX_TPM", "1600000"),
        "WECHAT_WORKER_DISPATCH_INTERVAL": env.get("WECHAT_WORKER_DISPATCH_INTERVAL", "15.0"),
        "WECHAT_DRAFTS_CONFIRM": "YES",
        "PYTHONUTF8": "1",
    })
    # The legacy file-throttle override may point back into the source checkout.
    # Let the copied instance use its own in-root throttle state; shared limits
    # are enforced by the external SQLite coordinator.
    env.pop("WECHAT_WORKER_THROTTLE_STATE_PATH", None)
    return env


def _preflight(instance_root: Path, account_key: str, env: dict[str, str], skip_collections: bool) -> tuple[int, str]:
    command = [
        sys.executable, "-X", "utf8", str(instance_root / "scripts" / "run_autonomous.py"),
        "--preflight-only", "--accounts", account_key,
    ]
    if skip_collections:
        command.append("--skip-collections")
    result = subprocess.run(
        command,
        cwd=str(instance_root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    return int(result.returncode), result.stdout or ""


def _latest_manifest(
    instance_root: Path,
    account_key: str,
    *,
    started_after: float | None = None,
) -> dict[str, Any] | None:
    root = instance_root / "data" / "autonomous_runs"
    if not root.is_dir():
        return None
    candidates = sorted(
        root.rglob("controller_manifest.json"),
        key=lambda path: path.stat().st_mtime if path.exists() else 0.0,
        reverse=True,
    )
    for path in candidates:
        try:
            if started_after is not None and path.stat().st_mtime < started_after:
                continue
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if manifest.get("target_accounts") == [account_key]:
            account = (manifest.get("accounts") or {}).get(account_key) or {}
            return {
                "controller_run_id": manifest.get("controller_run_id"),
                "pipeline_run_id": account.get("pipeline_run_id"),
                "controller_status": manifest.get("status"),
                "account_status": account.get("status"),
                "stage": account.get("current_stage") or account.get("last_stage") or account.get("failed_stage"),
            }
    return None


def _run_children(
    instances: dict[str, Path],
    envs: dict[str, dict[str, str]],
    *,
    accounts: tuple[str, ...],
    skip_collections: bool,
    resume_ids: dict[str, str | None],
) -> int:
    outputs: queue.Queue[tuple[str, str | None]] = queue.Queue()
    processes: dict[str, subprocess.Popen[str]] = {}
    launched_after: dict[str, float] = {}
    reader_threads: list[threading.Thread] = []
    last_status: dict[str, str] = {}
    launch_failures: dict[str, str] = {}

    def pump(key: str, stream) -> None:
        try:
            for line in stream:
                outputs.put((key, line.rstrip("\r\n")))
        finally:
            outputs.put((key, None))

    for account_key in accounts:
        root = instances[account_key]
        command = [
            sys.executable, "-X", "utf8", str(root / "scripts" / "windows_launcher.py"),
            "--mode", "manual", "--account", account_key,
        ]
        if skip_collections:
            command.append("--skip-collections")
        if resume_ids.get(account_key):
            command.extend(["--resume-run", str(resume_ids[account_key])])
        launched_after[account_key] = time.time()
        try:
            process = subprocess.Popen(
                command,
                cwd=str(root),
                env=envs[account_key],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0),
            )
        except Exception as exc:
            launch_failures[account_key] = f"{type(exc).__name__}: {exc}"
            print(f"[Parallel] could not start {account_key}: {launch_failures[account_key]}", file=sys.stderr, flush=True)
            continue

        processes[account_key] = process
        print(
            f"[Parallel] started {account_key} | PID={process.pid} | "
            f"instance_id={envs[account_key]['WECHAT_PARALLEL_INSTANCE_ID']}",
            flush=True,
        )
        thread = threading.Thread(
            target=pump, args=(account_key, process.stdout), name=f"output-{account_key}", daemon=True
        )
        thread.start()
        reader_threads.append(thread)

    active = set(processes)
    while active:
        try:
            key, line = outputs.get(timeout=0.5)
            if line is not None:
                print(f"[{key}] {line}", flush=True)
        except queue.Empty:
            pass
        for account_key in list(active):
            process = processes[account_key]
            status = _latest_manifest(
                instances[account_key], account_key,
                started_after=launched_after[account_key],
            )
            if status:
                signature = "|".join(str(status.get(k) or "") for k in (
                    "controller_run_id", "pipeline_run_id", "controller_status", "account_status", "stage"
                ))
                if signature != last_status.get(account_key):
                    last_status[account_key] = signature
                    print(f"[Parallel] {account_key} status={status}", flush=True)
            if process.poll() is not None:
                code = int(process.returncode or 0)
                active.remove(account_key)
                final_status = _latest_manifest(
                    instances[account_key], account_key,
                    started_after=launched_after[account_key],
                )
                print(
                    f"[Parallel] {account_key} exited with code {code}; "
                    f"final={final_status or 'no new Controller manifest'}; remaining={sorted(active)}",
                    flush=True,
                )
    for thread in reader_threads:
        thread.join(timeout=2.0)
    all_started_successfully = len(processes) == len(accounts) and not launch_failures
    all_children_successful = all(process.returncode == 0 for process in processes.values())
    return 0 if all_started_successfully and all_children_successful else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Launch Guoke and Research as independent, coordinated draft-only instances."
    )
    parser.add_argument("--parallel-root", default=str(default_parallel_root()))
    parser.add_argument("--source-root", default=str(ROOT))
    parser.add_argument(
        "--account",
        choices=("all", "guoke_lowcarbon", "research_subscription"),
        default="all",
        help="Run both accounts (default) or explicitly select one isolated account instance.",
    )
    parser.add_argument("--skip-collections", action="store_true")
    parser.add_argument("--resume-guoke-run", default=None)
    parser.add_argument("--resume-research-run", default=None)
    parser.add_argument("--confirm", action="store_true", help="Explicitly approve after both isolated preflights pass.")
    parser.add_argument("--status", action="store_true", help="Print redacted shared coordinator status and exit.")
    args = parser.parse_args(argv)
    try:
        selected_accounts = _resolve_account_selection(args.account)
    except ValueError as exc:
        parser.error(str(exc))
    if args.account == "guoke_lowcarbon" and args.resume_research_run:
        parser.error("--resume-research-run cannot be used when --account guoke_lowcarbon.")
    if args.account == "research_subscription" and args.resume_guoke_run:
        parser.error("--resume-guoke-run cannot be used when --account research_subscription.")

    source_root = Path(args.source_root).expanduser().resolve()
    parallel_root = Path(args.parallel_root).expanduser().resolve()
    if parallel_root == source_root or source_root in parallel_root.parents:
        print("[Parallel] Runtime root must be outside the source checkout.", file=sys.stderr)
        return 2
    shared_root = parallel_root / "shared"
    database = shared_root / "coordinator.sqlite3"
    shared_editorial = shared_root / "editorial"
    shared_strategy = shared_root / "strategy"

    try:
        _ensure_coordinator_store_safe(database, parallel_root)
        coordinator = GlobalWorkerCoordinator(database)
        if args.status:
            print(json.dumps(coordinator.snapshot(), ensure_ascii=False, indent=2))
            return 0
        profiles = validate_source_configuration(
            source_root,
            skip_collections=bool(args.skip_collections),
            account_keys=tuple(selected_accounts),
        )
        lock_path, lock_id = _acquire_launcher_lock(shared_root)
    except Exception as exc:
        print(f"[Parallel] pre-deployment safety check failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    try:
        current = coordinator.snapshot()
        if current.get("leases"):
            owners = ", ".join(
                f"{item.get('account_key')}:{item.get('lease_type')}:{item.get('instance_id')}"
                for item in current["leases"]
            )
            raise CoordinatorError(
                f"Existing controller/Worker leases are active or unverifiable ({owners}); "
                "refusing to refresh instance code."
            )
        _seed_shared_editorial(source_root, shared_editorial)
        _seed_shared_strategy(source_root, shared_strategy)
        instances: dict[str, Path] = {}
        envs: dict[str, dict[str, str]] = {}
        for account_key in selected_accounts:
            instance = prepare_instance(source_root, parallel_root, account_key, database, shared_editorial)
            instances[account_key] = instance
            envs[account_key] = _instance_environment(
                os.environ.copy(), instance, account_key, database, shared_editorial,
                shared_strategy,
            )
            print(
                f"[Parallel] prepared {account_key} | root={instance} | "
                f"Profile path kept external={profiles[account_key]}",
                flush=True,
            )

        print(
            "[Parallel] running isolated preflight for selected account(s): "
            + ", ".join(selected_accounts)
            + " (no Worker dispatch)...",
            flush=True,
        )
        with ThreadPoolExecutor(max_workers=len(selected_accounts)) as pool:
            futures = {
                key: pool.submit(
                    _preflight, instances[key], key, envs[key], bool(args.skip_collections)
                )
                for key in selected_accounts
            }
            results = {key: futures[key].result() for key in selected_accounts}
        failed = []
        for key, (code, output) in results.items():
            print(f"----- preflight {key} (exit={code}) -----\n{output}", flush=True)
            report_path = instances[key] / "data" / "autonomous_runs" / f"preflight_last.{key}.json"
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                report = {}
            if code != 0 or report.get("status") != "PREFLIGHT_PASSED":
                failed.append(key)
        if failed:
            raise CoordinatorError(
                "Preflight did not pass for: " + ", ".join(failed) + "; no Worker was dispatched."
            )

        print(
            "[Parallel] All selected account(s) passed preflight: "
            + ", ".join(selected_accounts)
            + ". No public publication, scheduled publish, mass-send, or paid fallback is enabled.",
            flush=True,
        )
        approved = bool(args.confirm)
        if not approved:
            if not sys.stdin.isatty():
                raise CoordinatorError(
                    "Interactive manual approval is required. Re-run from a console with --confirm only after review."
                )
            approved = input(
                "Type YES to start the selected draft-only workflow(s), or anything else to cancel: "
            ).strip() == "YES"
        if not approved:
            print("[Parallel] Cancelled before Worker dispatch. No draft workflow was started.")
            return 1

        child_exit_code = _run_children(
            instances,
            envs,
            accounts=tuple(selected_accounts),
            skip_collections=bool(args.skip_collections),
            resume_ids={
                "guoke_lowcarbon": args.resume_guoke_run,
                "research_subscription": args.resume_research_run,
            },
        )
        _sync_shared_history_to_source(source_root, shared_editorial)
        return child_exit_code
    except Exception as exc:
        print(f"[Parallel] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        _release_launcher_lock(lock_path, lock_id)


if __name__ == "__main__":
    raise SystemExit(main())
