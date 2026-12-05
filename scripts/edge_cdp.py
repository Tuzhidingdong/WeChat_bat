"""Unified Microsoft Edge CDP connector for reusing an already-running, logged-in browser.

Safety invariants:
- Connects to an existing Edge instance over CDP; never launches a persistent profile.
- Never copies, clears, recreates or migrates the user's Edge profile.
- Never opens QR/login windows or attempts reauthentication.
- Never closes user browser windows, contexts or tabs. Disconnect only detaches
  Playwright's CDP client from the running browser.
- Fails closed when the endpoint, target page, or account identity is ambiguous.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

try:
    from .common import ROOT, read_json
    from .browser_control import (
        _read_configured_account_identity,
        classify_auth_state,
        normalize_text,
        page_probe,
        safe_auth_snapshot,
    )
    from .pipeline_resume import _process_is_alive
    from .wechat_api import load_account
except ImportError:
    from common import ROOT, read_json
    from browser_control import (
        _read_configured_account_identity,
        classify_auth_state,
        normalize_text,
        page_probe,
        safe_auth_snapshot,
    )
    from pipeline_resume import _process_is_alive
    from wechat_api import load_account

DEFAULT_CDP_ENDPOINT = "http://127.0.0.1:9222"
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_PAGE_READY_TIMEOUT_MS = 45000
OFFICIAL_HOST = "mp.weixin.qq.com"

CDP_STATUS_AVAILABLE = "CDP_AVAILABLE"
CDP_STATUS_WAITING_FOR_USER_APPROVAL = "WAITING_FOR_USER_APPROVAL"
CDP_STATUS_UNAVAILABLE = "CDP_UNAVAILABLE"
CDP_STATUS_CONNECTION_REJECTED = "CDP_CONNECTION_REJECTED"

if os.name == "nt":
    import msvcrt
else:
    import fcntl



class EdgeCDPError(RuntimeError):
    """Base error for CDP connection and tab/account selection failures."""


class EdgeCDPEndpointUnavailable(EdgeCDPError):
    """The configured Edge remote-debugging endpoint is not reachable."""


class EdgeCDPConnectionRejected(EdgeCDPError):
    """The user rejected or cancelled the Edge remote-debugging approval prompt."""


class EdgeCDPAccountTabNotFound(EdgeCDPError):
    """No unique, positively identified WeChat tab exists for the account."""


class EdgeCDPAccountIdentityUnverified(EdgeCDPError):
    """The page exists but the configured account identity cannot be proven."""


class EdgeCDPUnsavedContent(EdgeCDPError):
    """The target tab has unsaved content and must not be navigated away."""


class EdgeCDPConcurrentOperation(EdgeCDPError):
    """Another automation process already holds the account operation lock."""


@dataclass
class EdgeCDPSession:
    playwright: Any
    browser: Any
    endpoint: str
    account_key: str | None = None
    account_display_name: str | None = None
    page: Any | None = None
    context: Any | None = None
    _lock_fd: int | None = None
    _lock_path: Path | None = None

    def disconnect(self) -> None:
        """Detach from Edge without closing user contexts, pages, or the browser.

        For Playwright's connect_over_cdp browser object, close() disconnects the
        automation client; it does not terminate the user's Edge process. We still
        never touch contexts/pages and swallow disconnect errors because the user's
        browser must remain usable regardless of automation cleanup.
        """
        try:
            browser = getattr(self, "browser", None)
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
        finally:
            self.browser = None
            self.context = None
            self.page = None
            playwright = getattr(self, "playwright", None)
            if playwright is not None:
                try:
                    playwright.stop()
                except Exception:
                    pass
                self.playwright = None
            self._release_lock()

    def _release_lock(self) -> None:
        fd = self._lock_fd
        if fd is not None:
            try:
                _unlock_file(fd)
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._lock_fd = None
        self._lock_path = None


def _redact_url(url: str) -> str:
    """Drop query/fragment so diagnostics never leak tokens."""
    try:
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(url or "")
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        return "<unavailable>"


def endpoint_http_base(endpoint: str) -> str:
    value = (endpoint or DEFAULT_CDP_ENDPOINT).strip()
    if value.startswith("ws://"):
        value = "http://" + value[len("ws://"):]
    elif value.startswith("wss://"):
        value = "https://" + value[len("wss://"):]
    return value.rstrip("/")


def default_edge_user_data_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    return Path(local) / "Microsoft" / "Edge" / "User Data"


def resolve_edge_user_data_dir(browser_config: dict | None = None) -> Path:
    cfg = browser_config or {}
    for key in ("user_data_dir", "edge_user_data_dir"):
        value = cfg.get(key)
        if isinstance(value, str) and value.strip():
            p = Path(os.path.expandvars(os.path.expanduser(value.strip())))
            return p if p.is_absolute() else (ROOT / p)
    nested = cfg.get("cdp") if isinstance(cfg.get("cdp"), dict) else {}
    for key in ("user_data_dir", "edge_user_data_dir"):
        value = nested.get(key) if isinstance(nested, dict) else None
        if isinstance(value, str) and value.strip():
            p = Path(os.path.expandvars(os.path.expanduser(value.strip())))
            return p if p.is_absolute() else (ROOT / p)
    return default_edge_user_data_dir()


def read_devtools_active_port(user_data_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Read the current DevToolsActivePort file without treating it as sufficient proof."""
    base = Path(user_data_dir) if user_data_dir else default_edge_user_data_dir()
    path = base / "DevToolsActivePort"
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if len(raw) < 2:
        return None
    port_text = (raw[0] or "").strip()
    ws_path = (raw[1] or "").strip()
    if not port_text.isdigit() or not ws_path.startswith("/devtools/browser/"):
        return None
    port = int(port_text)
    if port <= 0 or port > 65535:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    ws_url = f"ws://127.0.0.1:{port}{ws_path}"
    http_base = f"http://127.0.0.1:{port}"
    return {
        "path": str(path),
        "port": port,
        "ws_path": ws_path,
        "ws_url": ws_url,
        "http_base": http_base,
        "mtime": mtime,
    }


def _port_owned_by_edge(port: int) -> tuple[bool, dict[str, Any]]:
    """Verify the listening port belongs to an existing msedge.exe process when possible."""
    try:
        import psutil  # type: ignore
    except Exception:
        return False, {"verified": False, "reason": "psutil_unavailable"}
    pids: list[int] = []
    try:
        for conn in psutil.net_connections(kind="tcp"):
            try:
                laddr = getattr(conn, "laddr", None)
                if not laddr or int(getattr(laddr, "port", 0) or 0) != int(port):
                    continue
                status = str(getattr(conn, "status", "") or "").upper()
                if status and status != "LISTEN":
                    continue
                pid = getattr(conn, "pid", None)
                if pid:
                    pids.append(int(pid))
            except Exception:
                continue
    except Exception as exc:
        return False, {"verified": False, "reason": f"net_connections_failed:{type(exc).__name__}"}
    if not pids:
        return False, {"verified": False, "reason": "no_listener_pid_found"}
    details = []
    for pid in sorted(set(pids)):
        try:
            proc = psutil.Process(pid)
            name = (proc.name() or "").lower()
            exe = ""
            try:
                exe = proc.exe() or ""
            except Exception:
                exe = ""
            is_edge = name == "msedge.exe" or "msedge.exe" in exe.lower()
            details.append({"pid": pid, "name": name, "exe": exe, "is_edge": is_edge})
        except Exception as exc:
            details.append({"pid": pid, "error": type(exc).__name__})
    ok = any(d.get("is_edge") for d in details)
    return ok, {"verified": ok, "listeners": details}


def _classic_cdp_probe(endpoint: str, timeout: float = 3.0) -> dict[str, Any]:
    base = endpoint_http_base(endpoint)
    url = base + "/json/version"
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(65536)
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(payload, dict):
            payload = {}
        ws = payload.get("webSocketDebuggerUrl")
        return {
            "available": True,
            "mode": "classic_cdp",
            "endpoint": base,
            "connect_target": base,
            "version_url": url,
            "browser": payload.get("Browser") or payload.get("browser"),
            "protocol_version": payload.get("Protocol-Version") or payload.get("protocolVersion"),
            "websocket_debugger_url": ws if isinstance(ws, str) else None,
            "websocket_debugger_url_present": bool(ws),
        }
    except Exception as exc:
        return {
            "available": False,
            "mode": "classic_cdp",
            "endpoint": base,
            "connect_target": base,
            "version_url": url,
            "error_type": type(exc).__name__,
            "error": str(exc)[:300],
        }


def probe_cdp_status(
    endpoint: str | None = None,
    *,
    browser_config: dict | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Classify CDP reachability without attempting a WebSocket connection.

    Mode A (classic_cdp): /json/version is valid.
    Mode B (edge_user_approval): /json/version unavailable but DevToolsActivePort
    points to a listener owned by the existing Edge process; a real connection may
    require one-time user approval in Edge and must be verified by an actual
    WebSocket connect (not by this probe and not by the file alone).
    """
    cfg = browser_config or {}
    resolved = endpoint or resolve_cdp_endpoint(cfg)
    classic = _classic_cdp_probe(resolved, timeout=timeout)
    if classic.get("available"):
        classic.update({
            "status": CDP_STATUS_AVAILABLE,
            "approval_may_be_required": False,
            "source": "json_version",
        })
        return classic

    user_data_dir = resolve_edge_user_data_dir(cfg)
    active = read_devtools_active_port(user_data_dir)
    if active:
        owned, owner = _port_owned_by_edge(int(active["port"]))
        # Also try classic discovery on the DevToolsActivePort HTTP port if different.
        if endpoint_http_base(resolved) != active["http_base"]:
            alt = _classic_cdp_probe(active["http_base"], timeout=timeout)
        else:
            alt = {"available": False}
        if alt.get("available"):
            alt.update({
                "status": CDP_STATUS_AVAILABLE,
                "approval_may_be_required": False,
                "source": "json_version_devtools_active_port",
                "devtools_active_port": active,
                "edge_port_owner": owner,
            })
            return alt
        if owned:
            return {
                "status": CDP_STATUS_AVAILABLE,
                "available": True,
                "mode": "edge_user_approval",
                "approval_may_be_required": True,
                "source": "devtools_active_port",
                "endpoint": active["http_base"],
                "connect_target": active["ws_url"],
                "ws_url": active["ws_url"],
                "devtools_active_port": active,
                "edge_port_owner": owner,
                "classic_probe": classic,
                "note": (
                    "DevToolsActivePort indicates an Edge-owned debugger endpoint. "
                    "HTTP /json/version is unavailable; a direct WebSocket connect may "
                    "require a one-time user approval in Edge and must be verified by a real connection."
                ),
                "user_action": (
                    "If Edge shows an 'Allow remote debugging?' prompt, approve it once for this connection. "
                    "Do not start a second connection while a request is pending."
                ),
            }
        return {
            "status": CDP_STATUS_UNAVAILABLE,
            "available": False,
            "mode": "edge_user_approval_candidate",
            "endpoint": active["http_base"],
            "connect_target": active["ws_url"],
            "devtools_active_port": active,
            "edge_port_owner": owner,
            "classic_probe": classic,
            "error_type": "DevToolsPortOwnershipUnverified",
            "error": "DevToolsActivePort was found but the listening port could not be verified as owned by an existing Edge process.",
            "user_action": classic.get("user_action") or format_endpoint_user_message(resolved),
        }

    return {
        "status": CDP_STATUS_UNAVAILABLE,
        "available": False,
        "mode": "classic_cdp",
        "endpoint": endpoint_http_base(resolved),
        "connect_target": endpoint_http_base(resolved),
        "classic_probe": classic,
        "error_type": classic.get("error_type"),
        "error": classic.get("error"),
        "user_action": (
            classic.get("user_action")
            or "In Edge open edge://inspect/#remote-debugging, enable 'Allow remote debugging for this browser instance', "
               "then retry."
        ),
    }


def resolve_cdp_endpoint(
    browser_config: dict | None = None,
    runtime_config_path: str | Path | None = None,
) -> str:
    """Resolve the preferred CDP endpoint/target.

    Precedence: explicit runtime config file -> config/edge_cdp.json ->
    browser config cdp_endpoint/cdp.endpoint -> live DevToolsActivePort (Mode B)
    -> safe default localhost:9222.
    """
    runtime_path = Path(runtime_config_path) if runtime_config_path else ROOT / "config" / "edge_cdp.json"
    if not runtime_path.is_absolute():
        runtime_path = ROOT / runtime_path
    if runtime_path.is_file():
        try:
            payload = read_json(runtime_path, default={})
            if isinstance(payload, dict):
                for key in ("cdp_endpoint", "endpoint", "url", "ws_url"):
                    value = payload.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
                nested = payload.get("cdp")
                if isinstance(nested, dict):
                    for key in ("endpoint", "url", "ws_url"):
                        value = nested.get(key)
                        if isinstance(value, str) and value.strip():
                            return value.strip()
        except Exception:
            pass
    cfg = browser_config or {}
    value = cfg.get("cdp_endpoint")
    if isinstance(value, str) and value.strip():
        return value.strip()
    nested = cfg.get("cdp")
    if isinstance(nested, dict):
        for key in ("endpoint", "url", "ws_url"):
            value = nested.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    # No explicit config: prefer a live DevToolsActivePort target if present.
    active = read_devtools_active_port(resolve_edge_user_data_dir(cfg))
    if active:
        return active["http_base"]
    return DEFAULT_CDP_ENDPOINT


def check_cdp_endpoint(endpoint: str | None = None, timeout: float = 3.0) -> dict[str, Any]:
    """Return endpoint availability details without launching Playwright.

    Includes DevToolsActivePort-based Edge approval mode (Mode B) so that a 404 on
    /json/version does not by itself mark the endpoint unavailable when a verified
    Edge-owned DevToolsActivePort target exists.
    """
    status = probe_cdp_status(endpoint=endpoint, timeout=timeout)
    # Backward-compatible fields used by existing callers.
    out = dict(status)
    if "available" not in out:
        out["available"] = out.get("status") == CDP_STATUS_AVAILABLE
    if "endpoint" not in out:
        out["endpoint"] = endpoint or DEFAULT_CDP_ENDPOINT
    out.setdefault("version_url", endpoint_http_base(out.get("endpoint") or DEFAULT_CDP_ENDPOINT) + "/json/version")
    if out.get("available"):
        out.setdefault("user_action", "")
    else:
        out.setdefault("user_action", format_endpoint_user_message(str(out.get("endpoint") or DEFAULT_CDP_ENDPOINT)))
    # Preserve old key name some callers may read.
    if "browser" not in out and isinstance(out.get("classic_probe"), dict):
        out["browser"] = out["classic_probe"].get("browser")
    return out


def load_browser_config(browser_config_path: str | Path | None = None) -> dict:
    path = Path(browser_config_path) if browser_config_path else ROOT / "config" / "browser.json"
    if not path.is_absolute():
        path = ROOT / path
    if not path.is_file():
        return {}
    payload = read_json(path, default={})
    return payload if isinstance(payload, dict) else {}


def _lock_file(fd: int) -> None:
    if os.name == "nt":
        # Lock 1 byte at offset 0; non-blocking. Held until unlocked or process exit.
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fd: int) -> None:
    try:
        if os.name == "nt":
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    except Exception:
        pass


def _acquire_account_lock(account_key: str) -> tuple[int, Path]:
    """Acquire an OS-level exclusive account lock bound to this process.

    The lock is not time-based: a live holder cannot be stolen, and an abnormal
    process exit releases the OS lock so a later process can acquire it.
    """
    lock_dir = ROOT / "data" / "runtime" / "edge_cdp_locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", account_key)
    lock_path = lock_dir / f"{safe_name}.lock"
    fd = None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _lock_file(fd)
        except (BlockingIOError, OSError):
            raise EdgeCDPConcurrentOperation(
                f"Another process is operating on account {account_key!r}. "
                f"Refusing concurrent browser automation. Lock: {lock_path}"
            )
        lease = {
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "account_key": account_key,
            "created_at": time.time(),
        }
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, json.dumps(lease, ensure_ascii=False).encode("utf-8"))
            try:
                os.fsync(fd)
            except OSError:
                pass
        except OSError:
            # Metadata is diagnostic only; the OS lock is the concurrency guard.
            pass
        return fd, lock_path
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _is_timeout_error(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return "timeout" in name or "timeout" in msg


def _is_rejection_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(token in msg for token in ("reject", "denied", "cancel", "forbidden", "not allowed", "disallowed"))


def connect_existing_edge(
    endpoint: str | None = None,
    *,
    timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
    browser_config: dict | None = None,
) -> EdgeCDPSession:
    """Connect to an existing Edge browser over CDP. Never launches a browser.

    Mode A (classic_cdp): connect via HTTP-discoverable endpoint (/json/version).
    Mode B (edge_user_approval): connect directly to the WebSocket URL from
    DevToolsActivePort for the existing Edge instance; Edge may show a one-time
    "Allow remote debugging?" prompt that the user must approve manually.
    This function never auto-clicks, never bypasses consent, never retries in a
    loop, and never launches a second browser/profile.
    """
    cfg = browser_config or {}
    probe = probe_cdp_status(endpoint=endpoint, browser_config=cfg, timeout=min(timeout_seconds, 5.0))
    if probe.get("status") != CDP_STATUS_AVAILABLE:
        raise EdgeCDPEndpointUnavailable(
            "Edge CDP endpoint is not available. "
            f"status={probe.get('status')} mode={probe.get('mode')} endpoint={probe.get('endpoint')!r} "
            f"error={probe.get('error_type')}: {probe.get('error')}. "
            + str(probe.get("user_action") or "")
        )

    connect_target = str(probe.get("connect_target") or probe.get("endpoint") or (endpoint or DEFAULT_CDP_ENDPOINT))
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise EdgeCDPError(
            'Playwright is not installed. Install: python -m pip install -e ".[browser]"'
        ) from exc

    playwright = sync_playwright().start()
    browser = None
    try:
        browser = playwright.chromium.connect_over_cdp(
            connect_target,
            timeout=int(timeout_seconds * 1000),
        )
        session = EdgeCDPSession(
            playwright=playwright,
            browser=browser,
            endpoint=str(probe.get("endpoint") or endpoint_http_base(connect_target)),
        )
        # Verify we actually attached to a live browser with inspectable state.
        try:
            _ = list(getattr(browser, "contexts", []) or [])
        except Exception:
            pass
        return session
    except Exception as exc:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        try:
            playwright.stop()
        except Exception:
            pass

        approval_mode = probe.get("mode") == "edge_user_approval" or bool(probe.get("approval_may_be_required"))
        if approval_mode and _is_rejection_error(exc):
            raise EdgeCDPConnectionRejected(
                f"Edge remote debugging connection was rejected or cancelled by the user "
                f"(target={connect_target!r}): {type(exc).__name__}: {str(exc)[:300]}."
            ) from exc
        if approval_mode and _is_timeout_error(exc):
            # Timed out while waiting for approval or while connecting in approval mode.
            # Do not claim unsupported; do not auto-retry. A new attempt requires explicit user consent.
            raise EdgeCDPEndpointUnavailable(
                f"CDP connection attempt timed out in Edge user-approval mode (target={connect_target!r}). "
                "If Edge showed an 'Allow remote debugging?' prompt and you approved it, the request may have expired; "
                "if no prompt is pending, do not retry automatically. "
                f"{type(exc).__name__}: {str(exc)[:300]}"
            ) from exc
        raise EdgeCDPEndpointUnavailable(
            "Failed to attach Playwright to the running Edge instance. "
            f"status={probe.get('status')} mode={probe.get('mode')} target={connect_target!r}: "
            f"{type(exc).__name__}: {str(exc)[:300]}. "
            + str(probe.get("user_action") or "Confirm Edge remote debugging is enabled and reachable, then retry.")
        ) from exc


def iter_browser_pages(browser) -> Iterable[tuple[Any, Any]]:
    for context in list(getattr(browser, "contexts", []) or []):
        for page in list(getattr(context, "pages", []) or []):
            try:
                if page.is_closed():
                    continue
            except Exception:
                continue
            yield context, page


def _page_is_official_wechat(page) -> bool:
    try:
        url = str(page.url or "")
    except Exception:
        return False
    return "://" in url and OFFICIAL_HOST in url


def find_authenticated_account_page(
    browser,
    *,
    account_key: str,
    account_display_name: str,
    account_selector: str,
    required_url_contains: str | None = None,
    required_appmsgid: str | None = None,
) -> tuple[Any, Any, dict[str, Any]]:
    """Return (context, page, identity) for the unique verified account tab.

    Selection is fail-closed: the tab must be on mp.weixin.qq.com, positively
    authenticated, and show the exact configured account identity.
    """
    if not isinstance(account_selector, str) or not account_selector.strip():
        raise EdgeCDPAccountIdentityUnverified(
            "config/browser.json must define selectors.account_name so the logged-in "
            "WeChat account can be positively identified before any automation."
        )

    matches: list[tuple[Any, Any, dict[str, Any]]] = []
    inspected: list[dict[str, Any]] = []
    unknown_reasons: list[dict[str, Any]] = []
    for context, page in iter_browser_pages(browser):
        if not _page_is_official_wechat(page):
            continue
        url = str(getattr(page, "url", "") or "")
        if required_url_contains and required_url_contains not in url:
            inspected.append({"url": _redact_url(url), "reason": "url_filter_mismatch"})
            continue
        if required_appmsgid:
            try:
                from urllib.parse import parse_qs, urlsplit
                appmsgid = (parse_qs(urlsplit(url).query).get("appmsgid") or [""])[0]
            except Exception:
                appmsgid = ""
            if str(appmsgid) != str(required_appmsgid):
                inspected.append({"url": _redact_url(url), "reason": "appmsgid_mismatch"})
                continue
        try:
            snapshot = page_probe(page)
        except Exception:
            inspected.append({"url": _redact_url(url), "reason": "page_probe_failed"})
            continue
        observed_account, identity_problem = _read_configured_account_identity(page, account_selector)
        auth_state, auth_reason = classify_auth_state(
            snapshot,
            expected_account=account_display_name,
            observed_account=observed_account,
        )
        detail = {
            "url": _redact_url(url),
            "auth_state": auth_state,
            "auth_reason": identity_problem or auth_reason,
            "observed_account": normalize_text(observed_account or "") or None,
        }
        if auth_state == "authenticated":
            matches.append((context, page, detail))
        else:
            unknown_reasons.append(detail)
            inspected.append(detail)

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise EdgeCDPAccountTabNotFound(
            f"Multiple authenticated WeChat tabs match account {account_key!r} "
            f"({account_display_name!r}). Close or leave open exactly one target tab, "
            f"then retry. Matches: {json.dumps([m[2] for m in matches], ensure_ascii=False)}"
        )

    if unknown_reasons:
        raise EdgeCDPAccountIdentityUnverified(
            f"Found WeChat tab(s) but could not positively verify account {account_key!r} "
            f"({account_display_name!r}). The automation stopped without opening login, "
            f"creating browsers, or guessing the account. Details: "
            f"{json.dumps(unknown_reasons[:6], ensure_ascii=False)}"
        )

    hint = "Open the correct logged-in WeChat Official Account page in the already-running Edge session"
    if required_appmsgid:
        hint += f" and navigate it to the saved draft appmsgid={required_appmsgid}"
    elif required_url_contains:
        hint += f" containing {required_url_contains!r}"
    hint += ", then retry."
    raise EdgeCDPAccountTabNotFound(
        f"No suitable WeChat tab was found for account {account_key!r} "
        f"({account_display_name!r}) in the running Edge instance. {hint} "
        f"Inspected: {json.dumps(inspected[:8], ensure_ascii=False)}"
    )


def open_account_session(
    account_key: str,
    *,
    accounts_config: Path | None = None,
    browser_config_path: str | Path | None = None,
    endpoint: str | None = None,
    require_unique_lock: bool = True,
    required_url_contains: str | None = None,
    required_appmsgid: str | None = None,
) -> EdgeCDPSession:
    """Connect to running Edge and bind the unique verified page for one account."""
    account = load_account(account_key, accounts_config)
    display_name = str(account.get("display_name") or "").strip()
    if not display_name:
        raise EdgeCDPAccountIdentityUnverified(
            f"Account {account_key!r} has no display_name; cannot verify identity."
        )
    browser_cfg = load_browser_config(browser_config_path)
    selectors = browser_cfg.get("selectors", {}) if isinstance(browser_cfg, dict) else {}
    selector = selectors.get("account_name", "") if isinstance(selectors, dict) else ""
    resolved_endpoint = endpoint or resolve_cdp_endpoint(browser_cfg)
    lock_fd = None
    lock_path = None
    session: EdgeCDPSession | None = None
    try:
        if require_unique_lock:
            lock_fd, lock_path = _acquire_account_lock(account_key)
        session = connect_existing_edge(resolved_endpoint, browser_config=browser_cfg)
        context, page, identity = find_authenticated_account_page(
            session.browser,
            account_key=account_key,
            account_display_name=display_name,
            account_selector=selector,
            required_url_contains=required_url_contains,
            required_appmsgid=required_appmsgid,
        )
        session.account_key = account_key
        session.account_display_name = display_name
        session.context = context
        session.page = page
        session._lock_fd = lock_fd
        session._lock_path = lock_path
        return session
    except Exception:
        try:
            if session is not None:
                session.disconnect()
            elif lock_fd is not None:
                try:
                    _unlock_file(lock_fd)
                finally:
                    try:
                        os.close(lock_fd)
                    except OSError:
                        pass
        finally:
            lock_fd = None
            lock_path = None
        raise


@contextmanager
def account_session(*args, **kwargs):
    session = open_account_session(*args, **kwargs)
    try:
        yield session
    finally:
        session.disconnect()


def ensure_page_safe_for_navigation(page, selectors: dict, *, allow_dirty: bool = False) -> None:
    """Fail if navigating away would discard unsaved editor content."""
    if allow_dirty:
        return
    try:
        from .browser_control import _query_summary, editor_has_unsaved_content
    except ImportError:
        from browser_control import _query_summary, editor_has_unsaved_content
    state = _query_summary(page, selectors)
    if state.get("dirty_selector_error"):
        raise EdgeCDPError(
            f"Configured dirty_marker selector is invalid: {state['dirty_selector_error']}"
        )
    if editor_has_unsaved_content(state):
        raise EdgeCDPUnsavedContent(
            "The target WeChat tab contains unsaved content or a dirty marker. "
            "Navigation is blocked. Save or discard the content manually in that tab, "
            "then retry."
        )


def diagnose_identity_failure(
    account_key: str,
    expected_name: str,
    snapshot: dict,
    observed_name: str | None,
    identity_problem: str | None,
    reason: str,
) -> dict[str, Any]:
    return {
        "status": "session_state_unknown",
        "account": account_key,
        "expected_account": expected_name,
        "observed_account": normalize_text(observed_name or "") or None,
        "reason": identity_problem or reason,
        "page": safe_auth_snapshot(snapshot),
        "action": (
            "Do not use this session for draft work. Confirm the correct WeChat "
            "account is logged in on the running Edge instance and that "
            "config/browser.json selectors.account_name uniquely identifies it."
        ),
    }


def format_endpoint_user_message(endpoint: str) -> str:
    return (
        f"Edge remote debugging is not reachable at {endpoint}. "
        "Enable it in Edge via edge://inspect/#remote-debugging and confirm "
        f"the server is running at {endpoint}, then retry."
    )
