from __future__ import annotations

import argparse
import hashlib
import contextlib
import hmac
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from .common import ROOT, read_json, write_json
    from .wechat_api import WeChatError, load_account, record_path
except ImportError:
    from common import ROOT, read_json, write_json
    from wechat_api import WeChatError, load_account, record_path


class ApprovalError(RuntimeError):
    pass


def _parse_aware_datetime(value: str, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise ApprovalError(f"{field} must be an ISO-8601 timestamp with timezone, e.g. 2026-11-10T08:00:00+08:00") from exc
    if parsed.tzinfo is None:
        raise ApprovalError(f"{field} must include an explicit UTC offset or Z suffix")
    return parsed.astimezone(timezone.utc)


def canonical_payload(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def signing_key(schedule_cfg: dict) -> bytes:
    env_name = str(schedule_cfg.get("approval_secret_env", "WECHAT_SCHEDULE_APPROVAL_KEY"))
    value = os.getenv(env_name, "")
    if len(value.encode("utf-8")) < 32:
        raise ApprovalError(
            f"Approval signing secret is missing or too short; set {env_name} to at least 32 UTF-8 bytes"
        )
    return value.encode("utf-8")


def sign_payload(payload: dict[str, Any], key: bytes) -> str:
    return hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()


def verify_envelope(envelope: dict[str, Any], key: bytes) -> dict[str, Any]:
    if not isinstance(envelope, dict):
        raise ApprovalError("Approval file must contain a JSON object")
    signature = envelope.get("signature")
    payload = {k: v for k, v in envelope.items() if k != "signature"}
    if not isinstance(signature, str) or not hmac.compare_digest(signature, sign_payload(payload, key)):
        raise ApprovalError("Approval signature is invalid; the file may have been modified or signed with another key")
    if payload.get("version") != 1:
        raise ApprovalError("Unsupported approval artifact version")
    return payload


def sha256_file(path: Path) -> str:
    if not path.is_file():
        raise ApprovalError(f"Required file does not exist: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def approval_ledger_path(approval_id: str) -> Path:
    return ROOT / "data" / "schedule-approval-ledger" / (approval_id + ".json")


@contextlib.contextmanager
def exclusive_file_lock(lock_path: Path, detail: str):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ApprovalError(detail) from exc
    try:
        os.write(descriptor, str(os.getpid()).encode("ascii"))
        yield
    finally:
        os.close(descriptor)
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


@contextlib.contextmanager
def approval_execution_lock(approval_id: str):
    ledger_path = approval_ledger_path(approval_id)
    with exclusive_file_lock(
        ledger_path.with_suffix(".lock"),
        "This approval is already executing or a previous process crashed while holding its lock; inspect the ledger before recovery"
    ):
        yield


@contextlib.contextmanager
def media_approval_issue_lock(account_key: str, media_id: str,
                              ledger_dir: Path | None = None):
    safe = hashlib.sha256((account_key + ":" + media_id).encode("utf-8")).hexdigest()[:24]
    directory = ledger_dir or (ROOT / "data" / "schedule-approval-ledger")
    with exclusive_file_lock(
        directory / ("issue-" + safe + ".lock"),
        "An approval for this account/media_id is already being issued; inspect the approval ledger before retrying"
    ):
        yield


def load_schedule_config(path: Path | None) -> dict:
    return read_json(path or ROOT / "config/schedule.json", default={})


def check_schedule_enabled(schedule_cfg: dict, action: str) -> None:
    if not schedule_cfg.get("enabled", False):
        raise ApprovalError("Scheduling is disabled in config/schedule.json")
    configured_mode = schedule_cfg.get("mode", "prepare_and_draft")
    if configured_mode != action:
        raise ApprovalError(
            f"schedule.mode must be exactly {action!r} for this approval; current mode is {configured_mode!r}"
        )


def validate_account_action(account: dict, action: str) -> None:
    if not account.get("display_name") or "replace with" in str(account["display_name"]).casefold():
        raise ApprovalError("Replace the example account display_name before approving scheduled delivery")
    if not account.get("app_id") or not account.get("app_secret"):
        raise ApprovalError("The scheduled target account must have its AppID and AppSecret configured")
    if account.get("publish_mode") != action:
        raise ApprovalError(f"Account publish_mode must equal the approved action {action!r}")
    permission = "allow_api_publish" if action == "publish" else "allow_api_mass_send"
    scheduled_permission = "allow_scheduled_publish" if action == "publish" else "allow_scheduled_mass_send"
    if not account.get(permission, False):
        raise ApprovalError(f"Account {permission} is false")
    if not account.get(scheduled_permission, False):
        raise ApprovalError(f"Account {scheduled_permission} is false")


def _validate_issue_window(execute_at: datetime, expires_at: datetime,
                           now: datetime, schedule_cfg: dict) -> None:
    if execute_at <= now:
        raise ApprovalError("execute_at must be in the future")
    max_delay = max(1, int(schedule_cfg.get("approval_max_delay_days", 30)))
    if execute_at > now + timedelta(days=max_delay):
        raise ApprovalError(f"execute_at is farther than the configured {max_delay}-day approval horizon")
    if expires_at <= execute_at:
        raise ApprovalError("expires_at must be later than execute_at")
    max_window = max(1, int(schedule_cfg.get("approval_max_window_hours", 24)))
    if expires_at - execute_at > timedelta(hours=max_window):
        raise ApprovalError(f"Approval validity window may not exceed {max_window} hours")
    if expires_at <= now:
        raise ApprovalError("Approval would already be expired")


def ensure_no_active_approval(account_key: str, media_id: str,
                              now: datetime | None = None,
                              ledger_dir: Path | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    directory = ledger_dir or (ROOT / "data" / "schedule-approval-ledger")
    if not directory.exists():
        return
    for path in directory.glob("*.json"):
        try:
            item = read_json(path)
        except Exception as exc:
            raise ApprovalError(f"Cannot inspect existing approval ledger {path}: {exc}") from exc
        if item.get("account") != account_key or item.get("media_id") != media_id:
            continue
        status = item.get("status")
        if status == "issued":
            try:
                expiry = _parse_aware_datetime(str(item.get("expires_at", "")), "expires_at")
            except ApprovalError:
                raise ApprovalError(f"Existing approval ledger has no valid expiry and blocks another approval: {path}")
            if now >= expiry:
                item["status"] = "expired"
                item["expired_at"] = now.isoformat()
                write_json(path, item)
                continue
        if status in {"issued", "executing", "submitted", "outcome_unknown"}:
            raise ApprovalError(
                f"An active/consumed approval already exists for this account and media_id ({status}); inspect it first: {path}"
            )


def _verify_draft_record(account_key: str, media_id: str, title: str,
                         article_path: Path | None = None,
                         metadata_path: Path | None = None,
                         app_id: str | None = None) -> dict:
    ledger_path = record_path(account_key, media_id)
    if not ledger_path.is_file():
        raise ApprovalError("The media_id has no local draft-created ledger; create and inspect the WeChat draft first")
    ledger = read_json(ledger_path)
    if ledger.get("account") != account_key or ledger.get("media_id") != media_id:
        raise ApprovalError("Draft ledger account/media_id mismatch")
    if ledger.get("status") != "draft_created":
        raise ApprovalError(f"Only a ledger state of draft_created can be scheduled; found {ledger.get('status')!r}")
    if ledger.get("title") != title:
        raise ApprovalError("metadata.title does not match the title recorded for this draft media_id")
    if app_id is not None:
        expected_app_id_hash = hashlib.sha256(app_id.encode("utf-8")).hexdigest()
        if ledger.get("app_id_sha256") != expected_app_id_hash:
            raise ApprovalError("The configured AppID differs from the AppID that created this draft media_id")
    if article_path is not None:
        recorded_path = ledger.get("article_html")
        if not recorded_path or Path(recorded_path).expanduser().resolve() != article_path.resolve():
            raise ApprovalError("Article path does not match the source path recorded when this media_id was drafted")
        recorded_hash = ledger.get("article_sha256")
        if not recorded_hash or sha256_file(article_path) != recorded_hash:
            raise ApprovalError("Article HTML hash is missing or changed since draft creation; create a fresh reviewed draft")
        for asset in ledger.get("body_images", []):
            image_path = Path(asset.get("path", "")).expanduser()
            if not image_path.is_file() or sha256_file(image_path) != asset.get("sha256"):
                raise ApprovalError(f"Body image is missing or changed since draft creation: {image_path}")
    if metadata_path is not None:
        recorded_metadata_path = ledger.get("metadata_path")
        if not recorded_metadata_path or Path(recorded_metadata_path).expanduser().resolve() != metadata_path.resolve():
            raise ApprovalError("Metadata path does not match the source metadata recorded when this media_id was drafted")
        if not ledger.get("metadata_sha256") or sha256_file(metadata_path) != ledger.get("metadata_sha256"):
            raise ApprovalError("Metadata hash is missing or changed since draft creation; create a fresh reviewed draft")
        metadata = read_json(metadata_path)
        cover_value = metadata.get("cover_image")
        if not cover_value:
            raise ApprovalError("Approved metadata has no cover_image")
        expected_cover = (article_path.parent / cover_value).resolve() if article_path else Path(cover_value).resolve()
        recorded_cover = Path(ledger.get("cover_image_path", "")).expanduser().resolve()
        if expected_cover != recorded_cover:
            raise ApprovalError("Cover image path does not match the source recorded when this media_id was drafted")
        if not ledger.get("cover_image_sha256") or sha256_file(recorded_cover) != ledger.get("cover_image_sha256"):
            raise ApprovalError("Cover image is missing or changed since draft creation")
    return ledger


def _issue_approval_locked(args) -> int:
    schedule_cfg = load_schedule_config(Path(args.schedule_config) if args.schedule_config else None)
    check_schedule_enabled(schedule_cfg, args.action)
    try:
        account = load_account(args.account, Path(args.accounts_config) if args.accounts_config else None)
    except WeChatError as exc:
        raise ApprovalError(str(exc)) from exc
    if args.expected_account != args.account:
        raise ApprovalError("--expected-account must exactly equal --account")
    if args.action == "publish":
        if not args.confirm_publish_scheduled or args.confirm_mass_send_scheduled:
            raise ApprovalError("Scheduled publish requires only --confirm-publish-scheduled")
    if args.action == "mass_send":
        if not args.confirm_mass_send_scheduled or args.confirm_publish_scheduled:
            raise ApprovalError("Scheduled mass-send requires only --confirm-mass-send-scheduled")
    validate_account_action(account, args.action)

    article_path = Path(args.article).expanduser().resolve()
    metadata_path = Path(args.metadata).expanduser().resolve()
    metadata = read_json(metadata_path)
    title = str(metadata.get("title", "")).strip()
    if not title:
        raise ApprovalError("metadata.title is required")
    media_id = str(args.media_id).strip()
    if not media_id:
        raise ApprovalError("--media-id is required")
    _verify_draft_record(args.account, media_id, title, article_path, metadata_path, account["app_id"])
    ensure_no_active_approval(args.account, media_id)

    execute_at = _parse_aware_datetime(args.execute_at, "execute_at")
    expires_at = _parse_aware_datetime(args.expires_at, "expires_at")
    now = datetime.now(timezone.utc)
    _validate_issue_window(execute_at, expires_at, now, schedule_cfg)

    key = signing_key(schedule_cfg)
    approval_id = uuid.uuid4().hex
    payload = {
        "version": 1,
        "approval_id": approval_id,
        "issued_at": now.isoformat(),
        "execute_at": execute_at.isoformat(),
        "expires_at": expires_at.isoformat(),
        "account_key": args.account,
        "account_display_name": account["display_name"],
        "action": args.action,
        "target": "all" if args.action == "mass_send" else "public",
        "media_id": media_id,
        "article_title": title,
        "article_path": str(article_path),
        "metadata_path": str(metadata_path),
        "article_sha256": sha256_file(article_path),
        "metadata_sha256": sha256_file(metadata_path),
    }
    envelope = {**payload, "signature": sign_payload(payload, key)}
    artifact = ROOT / "data" / "schedule-approvals" / (approval_id + ".json")
    write_json(artifact, envelope)
    write_json(approval_ledger_path(approval_id), {
        "approval_id": approval_id,
        "status": "issued",
        "issued_at": now.isoformat(),
        "account": args.account,
        "action": args.action,
        "media_id": media_id,
        "execute_at": execute_at.isoformat(),
        "expires_at": expires_at.isoformat(),
        "artifact": str(artifact),
    })
    print(json.dumps({
        "status": "approval_issued",
        "approval_id": approval_id,
        "artifact": str(artifact),
        "account": account["display_name"],
        "action": args.action,
        "recipient_scope": "all eligible followers" if args.action == "mass_send" else "public article",
        "title": title,
        "media_id": media_id,
        "execute_at": execute_at.isoformat(),
        "expires_at": expires_at.isoformat(),
        "note": "One-run approval only. The schedule runner is not installed or enabled by this command."
    }, ensure_ascii=False, indent=2))
    return 0


def issue_approval(args) -> int:
    with media_approval_issue_lock(str(args.account), str(args.media_id).strip()):
        return _issue_approval_locked(args)


def _execute_approval_locked(args) -> int:
    schedule_cfg = load_schedule_config(Path(args.schedule_config) if args.schedule_config else None)
    envelope = read_json(Path(args.approval_file).expanduser())
    payload = verify_envelope(envelope, signing_key(schedule_cfg))
    action = payload.get("action")
    if action not in {"publish", "mass_send"}:
        raise ApprovalError("Approval action must be publish or mass_send")
    check_schedule_enabled(schedule_cfg, action)

    approval_id = str(payload.get("approval_id", ""))
    if len(approval_id) != 32 or any(ch not in "0123456789abcdef" for ch in approval_id):
        raise ApprovalError("Approval ID is malformed")
    ledger_path = approval_ledger_path(approval_id)
    if not ledger_path.is_file():
        raise ApprovalError("Approval ledger is missing; this artifact is not executable")
    approval_ledger = read_json(ledger_path)
    for field, expected in (("account", payload.get("account_key")),
                            ("action", payload.get("action")),
                            ("media_id", payload.get("media_id")),
                            ("execute_at", payload.get("execute_at")),
                            ("expires_at", payload.get("expires_at"))):
        if approval_ledger.get(field) != expected:
            raise ApprovalError(f"Approval ledger mismatch for {field}")
    if approval_ledger.get("status") != "issued":
        raise ApprovalError(f"Approval is one-use and already consumed/blocked: {approval_ledger.get('status')!r}")

    account_key = str(payload.get("account_key", ""))
    account = load_account(account_key, Path(args.accounts_config) if args.accounts_config else None)
    validate_account_action(account, action)
    if account.get("display_name") != payload.get("account_display_name"):
        raise ApprovalError("Account display_name changed after approval; issue a new approval after reviewing the account")
    if payload.get("target") != ("all" if action == "mass_send" else "public"):
        raise ApprovalError("Approval target scope is invalid")
    article_path = Path(args.article).expanduser().resolve()
    metadata_path = Path(args.metadata).expanduser().resolve()
    if str(article_path) != payload.get("article_path") or str(metadata_path) != payload.get("metadata_path"):
        raise ApprovalError("Article/metadata paths differ from the approved paths")
    if sha256_file(article_path) != payload.get("article_sha256"):
        raise ApprovalError("Article HTML changed after approval")
    if sha256_file(metadata_path) != payload.get("metadata_sha256"):
        raise ApprovalError("Article metadata changed after approval")
    metadata = read_json(metadata_path)
    if str(metadata.get("title", "")).strip() != payload.get("article_title"):
        raise ApprovalError("Article title no longer matches approval")
    _verify_draft_record(account_key, str(payload.get("media_id", "")),
                         str(payload.get("article_title", "")), article_path, metadata_path, account["app_id"])

    now = datetime.now(timezone.utc)
    execute_at = _parse_aware_datetime(str(payload.get("execute_at", "")), "execute_at")
    expires_at = _parse_aware_datetime(str(payload.get("expires_at", "")), "expires_at")
    if now < execute_at:
        raise ApprovalError(f"Approval is not due yet; earliest execution time is {execute_at.isoformat()}")
    if now >= expires_at:
        raise ApprovalError(f"Approval expired at {expires_at.isoformat()}")

    # Consume before the non-idempotent API POST. A crash here intentionally blocks retries.
    approval_ledger.update({
        "status": "executing",
        "execution_started_at": now.isoformat(),
        "article_sha256": payload["article_sha256"],
    })
    write_json(ledger_path, approval_ledger)
    api_command = [sys.executable, str(ROOT / "scripts" / "wechat_api.py"), action.replace("_", "-"),
                   "--account", account_key, "--media-id", str(payload["media_id"]),
                   "--expected-account", account_key]
    if action == "publish":
        api_command.append("--confirm-publish")
    else:
        api_command.extend(["--confirm-mass-send", "--target", "all"])
    result = subprocess.run(api_command, cwd=ROOT, capture_output=True, text=True)
    try:
        response = json.loads(result.stdout) if result.stdout.strip() else {}
    except json.JSONDecodeError:
        response = {"stdout_tail": result.stdout[-1200:]}
    try:
        error_response = json.loads(result.stderr) if result.stderr.strip().startswith("{") else {}
    except json.JSONDecodeError:
        error_response = {}
    if result.returncode == 0:
        final_state = "submitted"
    elif error_response.get("outcome_ambiguous"):
        final_state = "outcome_unknown"
    else:
        final_state = "failed"
    approval_ledger.update({
        "status": final_state,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "exit_code": result.returncode,
        "task_id": response.get("publish_id") or response.get("msg_id"),
        "api_response": response,
        "error": (result.stderr or "")[-1200:] if result.returncode else "",
    })
    write_json(ledger_path, approval_ledger)
    print(json.dumps({
        "status": final_state,
        "approval_id": approval_id,
        "account": account_key,
        "action": action,
        "media_id": payload["media_id"],
        "task_id": approval_ledger.get("task_id"),
        "note": "Submitted is not final publication or delivery. Query WeChat task status before reporting completion."
    }, ensure_ascii=False, indent=2))
    return 0 if result.returncode == 0 else 2


def execute_approval(args) -> int:
    schedule_cfg = load_schedule_config(Path(args.schedule_config) if args.schedule_config else None)
    envelope = read_json(Path(args.approval_file).expanduser())
    payload = verify_envelope(envelope, signing_key(schedule_cfg))
    approval_id = str(payload.get("approval_id", ""))
    if len(approval_id) != 32 or any(ch not in "0123456789abcdef" for ch in approval_id):
        raise ApprovalError("Approval ID is malformed")
    with approval_execution_lock(approval_id):
        return _execute_approval_locked(args)


def _revoke_approval_locked(args) -> int:
    schedule_cfg = load_schedule_config(Path(args.schedule_config) if args.schedule_config else None)
    payload = verify_envelope(read_json(Path(args.approval_file).expanduser()), signing_key(schedule_cfg))
    ledger_path = approval_ledger_path(str(payload.get("approval_id", "")))
    ledger = read_json(ledger_path)
    if ledger.get("status") != "issued":
        raise ApprovalError(f"Only an unused issued approval can be revoked; current status: {ledger.get('status')!r}")
    ledger["status"] = "revoked"
    ledger["revoked_at"] = datetime.now(timezone.utc).isoformat()
    write_json(ledger_path, ledger)
    print(json.dumps({"status":"revoked","approval_id":payload.get("approval_id")},ensure_ascii=False,indent=2))
    return 0


def revoke_approval(args) -> int:
    schedule_cfg = load_schedule_config(Path(args.schedule_config) if args.schedule_config else None)
    envelope = read_json(Path(args.approval_file).expanduser())
    payload = verify_envelope(envelope, signing_key(schedule_cfg))
    approval_id = str(payload.get("approval_id", ""))
    if len(approval_id) != 32 or any(ch not in "0123456789abcdef" for ch in approval_id):
        raise ApprovalError("Approval ID is malformed")
    with approval_execution_lock(approval_id):
        return _revoke_approval_locked(args)


def main() -> int:
    parser = argparse.ArgumentParser(description="One-run signed approvals for scheduled WeChat delivery")
    sub = parser.add_subparsers(dest="cmd", required=True)
    issue = sub.add_parser("issue")
    issue.add_argument("--account", required=True)
    issue.add_argument("--expected-account", required=True)
    issue.add_argument("--action", choices=["publish", "mass_send"], required=True)
    issue.add_argument("--media-id", required=True)
    issue.add_argument("--article", required=True)
    issue.add_argument("--metadata", required=True)
    issue.add_argument("--execute-at", required=True)
    issue.add_argument("--expires-at", required=True)
    issue.add_argument("--confirm-publish-scheduled", action="store_true")
    issue.add_argument("--confirm-mass-send-scheduled", action="store_true")
    issue.add_argument("--accounts-config")
    issue.add_argument("--schedule-config")
    issue.set_defaults(func=issue_approval)

    execute = sub.add_parser("execute")
    execute.add_argument("--approval-file", required=True)
    execute.add_argument("--article", required=True)
    execute.add_argument("--metadata", required=True)
    execute.add_argument("--accounts-config")
    execute.add_argument("--schedule-config")
    execute.set_defaults(func=execute_approval)

    revoke = sub.add_parser("revoke")
    revoke.add_argument("--approval-file", required=True)
    revoke.add_argument("--schedule-config")
    revoke.set_defaults(func=revoke_approval)

    args = parser.parse_args()
    try:
        return args.func(args)
    except (ApprovalError, WeChatError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(json.dumps({"status":"blocked","error":str(exc)},ensure_ascii=False),file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
