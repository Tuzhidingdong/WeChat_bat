"""UCAS WebVPN Heartbeat Service.

Maintains an active UCAS WebVPN session by periodically requesting
`getCurrentUser` using cookies from a configured JSON cookie cache.
Never logs or prints cookie values, tokens, or Authorization headers.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "vpn_heartbeat.json"
DEFAULT_EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "vpn_heartbeat.example.json"
DEFAULT_STATE_DIR = REPO_ROOT / "data" / "runtime" / "vpn_heartbeat"
DEFAULT_ENDPOINT_URL = "https://libywn.ucas.ac.cn/api/authentication/getCurrentUser"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0"
)

STATE_STARTING = "STARTING"
STATE_HEALTHY = "HEALTHY"
STATE_NETWORK_ERROR = "NETWORK_ERROR"
STATE_HTTP_ERROR = "HTTP_ERROR"
STATE_AUTH_EXPIRED = "AUTH_EXPIRED"
STATE_COOKIE_FILE_MISSING = "COOKIE_FILE_MISSING"
STATE_COOKIE_INVALID = "COOKIE_INVALID"
STATE_STOPPED = "STOPPED"

_STOP_EVENT = threading.Event()
_HEARTBEAT_THREAD: Optional[threading.Thread] = None
_THREAD_LOCK = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load heartbeat config from `config/vpn_heartbeat.json` or example fallback."""
    candidates = []
    if config_path is not None:
        candidates.append(Path(config_path))
    else:
        candidates.append(DEFAULT_CONFIG_PATH)
        candidates.append(DEFAULT_EXAMPLE_CONFIG_PATH)

    raw: Dict[str, Any] = {}
    for candidate in candidates:
        if candidate.is_file():
            with candidate.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                raw = loaded
                break

    state_dir_val = raw.get("state_dir") or str(DEFAULT_STATE_DIR)
    state_dir = Path(state_dir_val)
    if not state_dir.is_absolute():
        state_dir = REPO_ROOT / state_dir

    return {
        "enabled": bool(raw.get("enabled", True)),
        "cookie_file": str(raw.get("cookie_file") or ""),
        "endpoint_url": str(raw.get("endpoint_url") or DEFAULT_ENDPOINT_URL),
        "interval_seconds": max(10, int(raw.get("interval_seconds", 300))),
        "timeout_seconds": max(1, int(raw.get("timeout_seconds", 10))),
        "default_domain": str(raw.get("default_domain") or "libywn.ucas.ac.cn"),
        "user_agent": str(raw.get("user_agent") or DEFAULT_USER_AGENT),
        "state_dir": str(state_dir),
    }


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _append_log(state_dir: Path, message: str) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "heartbeat.log"
    line = f"[{_utc_now_iso()}] {message}\n"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def _load_cookies(cookie_file: Path) -> tuple[Optional[list[Dict[str, Any]]], Optional[str]]:
    if not cookie_file.is_file():
        return None, STATE_COOKIE_FILE_MISSING
    try:
        with cookie_file.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None, STATE_COOKIE_INVALID

    if not isinstance(data, list) or not data:
        return None, STATE_COOKIE_INVALID

    valid_cookies: list[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            return None, STATE_COOKIE_INVALID
        name = item.get("name")
        value = item.get("value")
        if not isinstance(name, str) or not name or not isinstance(value, str):
            return None, STATE_COOKIE_INVALID
        valid_cookies.append(item)

    return valid_cookies, None


def run_once(
    config: Dict[str, Any],
    session_factory: Callable[[], requests.Session] = requests.Session,
) -> Dict[str, Any]:
    """Execute one heartbeat check, persist status.json, and append to heartbeat.log."""
    state_dir = Path(config["state_dir"])
    status_path = state_dir / "status.json"
    cookie_file_str = config.get("cookie_file") or ""
    endpoint_url = config.get("endpoint_url") or DEFAULT_ENDPOINT_URL
    timeout_seconds = int(config.get("timeout_seconds", 10))
    default_domain = config.get("default_domain") or "libywn.ucas.ac.cn"
    user_agent = config.get("user_agent") or DEFAULT_USER_AGENT

    previous = get_heartbeat_status(state_dir)
    consecutive_failures = int(previous.get("consecutive_failures", 0)) if isinstance(previous, dict) else 0

    result: Dict[str, Any] = {
        "state": STATE_STARTING,
        "checked_at": _utc_now_iso(),
        "endpoint_url": endpoint_url,
        "cookie_file": cookie_file_str,
        "cookie_count": 0,
        "http_status": None,
        "success": False,
        "consecutive_failures": consecutive_failures,
        "detail": "",
        "pid": os.getpid(),
    }

    if not cookie_file_str:
        result["state"] = STATE_COOKIE_FILE_MISSING
        result["consecutive_failures"] = consecutive_failures + 1
        result["detail"] = "cookie_file is not configured"
        _atomic_write_json(status_path, result)
        _append_log(state_dir, f"state={result['state']} detail={result['detail']}")
        return result

    cookies, err_state = _load_cookies(Path(cookie_file_str))
    if err_state is not None or cookies is None:
        result["state"] = err_state or STATE_COOKIE_INVALID
        result["consecutive_failures"] = consecutive_failures + 1
        result["detail"] = "cookie file missing or invalid JSON schema"
        _atomic_write_json(status_path, result)
        _append_log(state_dir, f"state={result['state']} detail={result['detail']}")
        return result

    result["cookie_count"] = len(cookies)

    try:
        session = session_factory()
        session.headers.update({"User-Agent": user_agent})
        for cookie in cookies:
            session.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie.get("domain", default_domain),
                path=cookie.get("path", "/"),
            )
        resp = session.get(endpoint_url, timeout=timeout_seconds)
        result["http_status"] = resp.status_code

        if resp.status_code in (401, 403):
            result["state"] = STATE_AUTH_EXPIRED
            result["consecutive_failures"] = consecutive_failures + 1
            result["detail"] = f"HTTP {resp.status_code} authentication expired"
        elif resp.status_code != 200:
            result["state"] = STATE_HTTP_ERROR
            result["consecutive_failures"] = consecutive_failures + 1
            result["detail"] = f"HTTP {resp.status_code}"
        else:
            try:
                body = resp.json()
            except Exception:
                body = None
            if isinstance(body, dict) and body.get("success") is True:
                result["state"] = STATE_HEALTHY
                result["success"] = True
                result["consecutive_failures"] = 0
                result["detail"] = "getCurrentUser succeeded"
            else:
                result["state"] = STATE_AUTH_EXPIRED
                result["consecutive_failures"] = consecutive_failures + 1
                result["detail"] = "getCurrentUser returned success!=true"
    except requests.RequestException as exc:
        result["state"] = STATE_NETWORK_ERROR
        result["consecutive_failures"] = consecutive_failures + 1
        result["detail"] = f"{type(exc).__name__}"
    except Exception as exc:
        result["state"] = STATE_NETWORK_ERROR
        result["consecutive_failures"] = consecutive_failures + 1
        result["detail"] = f"{type(exc).__name__}"

    _atomic_write_json(status_path, result)
    _append_log(
        state_dir,
        f"state={result['state']} http_status={result['http_status']} "
        f"cookies={result['cookie_count']} failures={result['consecutive_failures']} "
        f"detail={result['detail']}",
    )
    return result


def get_heartbeat_status(state_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Read the latest persisted heartbeat status JSON."""
    target_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
    status_path = target_dir / "status.json"
    if not status_path.is_file():
        return {"state": STATE_STOPPED, "detail": "no status file"}
    try:
        with status_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {"state": STATE_STOPPED, "detail": "invalid status"}
    except Exception:
        return {"state": STATE_STOPPED, "detail": "unreadable status"}


def _write_stopped_status(config: Dict[str, Any]) -> None:
    state_dir = Path(config["state_dir"])
    status_path = state_dir / "status.json"
    current = get_heartbeat_status(state_dir)
    current["state"] = STATE_STOPPED
    current["stopped_at"] = _utc_now_iso()
    current["pid"] = os.getpid()
    _atomic_write_json(status_path, current)
    _append_log(state_dir, "state=STOPPED")


def start_heartbeat(
    config_path: Optional[Path] = None,
    session_factory: Callable[[], requests.Session] = requests.Session,
) -> threading.Thread:
    """Start the background heartbeat daemon thread."""
    global _HEARTBEAT_THREAD
    with _THREAD_LOCK:
        if _HEARTBEAT_THREAD is not None and _HEARTBEAT_THREAD.is_alive():
            return _HEARTBEAT_THREAD

        _STOP_EVENT.clear()
        config = load_config(config_path)
        interval = int(config.get("interval_seconds", 300))

        def _beat() -> None:
            while not _STOP_EVENT.is_set():
                run_once(config, session_factory=session_factory)
                if _STOP_EVENT.wait(interval):
                    break
            _write_stopped_status(config)

        t = threading.Thread(target=_beat, name="ucas-webvpn-heartbeat", daemon=True)
        t.start()
        _HEARTBEAT_THREAD = t
        return t


def stop_heartbeat(timeout: float = 5.0) -> None:
    """Signal the background heartbeat thread to stop and wait for exit."""
    global _HEARTBEAT_THREAD
    _STOP_EVENT.set()
    with _THREAD_LOCK:
        t = _HEARTBEAT_THREAD
        _HEARTBEAT_THREAD = None
    if t is not None and t.is_alive():
        t.join(timeout=timeout)


def run_service(config_path: Optional[Path] = None) -> int:
    """Run the heartbeat service in the foreground until interrupted."""
    config = load_config(config_path)
    state_dir = Path(config["state_dir"])
    interval = int(config.get("interval_seconds", 300))

    _atomic_write_json(
        state_dir / "status.json",
        {
            "state": STATE_STARTING,
            "started_at": _utc_now_iso(),
            "endpoint_url": config["endpoint_url"],
            "cookie_file": config["cookie_file"],
            "pid": os.getpid(),
            "consecutive_failures": 0,
        },
    )
    _append_log(state_dir, f"state=STARTING pid={os.getpid()} interval={interval}s")

    _STOP_EVENT.clear()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        _STOP_EVENT.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        while not _STOP_EVENT.is_set():
            run_once(config)
            if _STOP_EVENT.wait(interval):
                break
    finally:
        _write_stopped_status(config)

    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="UCAS WebVPN Heartbeat Service")
    parser.add_argument("--config", type=Path, default=None, help="Path to vpn_heartbeat.json")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--service", action="store_true", help="Run continuously in foreground")
    group.add_argument("--once", action="store_true", help="Run a single heartbeat check")
    group.add_argument("--status", action="store_true", help="Print current heartbeat status JSON")
    args = parser.parse_args(argv)

    if args.service:
        return run_service(args.config)
    if args.once:
        cfg = load_config(args.config)
        res = run_once(cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("state") == STATE_HEALTHY else 1
    if args.status:
        cfg = load_config(args.config)
        res = get_heartbeat_status(Path(cfg["state_dir"]))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
