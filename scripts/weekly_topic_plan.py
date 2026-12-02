"""Shared weekly topic strategy plan (data/strategy/weekly_topic_plan.json)
and internal learning state (data/analytics/topic_learning_state.json).

Two BATs communicate ONLY through data/strategy/weekly_topic_plan.json:
- Weekly learning BAT: updates `accounts.*.automatic` atomically, preserving
  `accounts.*.manual` and `custom_topics` with SHA-256 fingerprint verification.
- Daily draft BAT: reads `weekly_topic_plan.json` fail-open; any missing,
  corrupted, expired, or invalid section falls back cleanly.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

try:
    from .common import ROOT, read_json
except ImportError:
    from common import ROOT, read_json

_SHARED_STRATEGY_DIR = os.environ.get("WECHAT_SHARED_STRATEGY_DIR", "").strip()
WEEKLY_TOPIC_PLAN_PATH = (
    Path(_SHARED_STRATEGY_DIR).expanduser().resolve() / "weekly_topic_plan.json"
    if _SHARED_STRATEGY_DIR
    else ROOT / "data" / "strategy" / "weekly_topic_plan.json"
)
TOPIC_LEARNING_STATE_PATH = ROOT / "data" / "analytics" / "topic_learning_state.json"
TAXONOMY_PATH = ROOT / "config" / "topics_taxonomy.json"
SCHEMA_VERSION = "1.0"
SUPPORTED_ACCOUNTS = ("guoke_lowcarbon", "research_subscription")
DYNAMIC_SLOTS = (2, 3, 4)
MIN_WEIGHT = 0.1
MAX_WEIGHT = 5.0


def _now_iso() -> str:
    tz = timezone(timedelta(hours=8))
    return datetime.now(tz).isoformat(timespec="seconds")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
        return dt
    except Exception:
        return None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manual_fingerprint(plan: dict[str, Any]) -> str:
    """Canonical SHA-256 of all human-maintained regions."""
    manual_slice = {
        "accounts": {
            acc: (plan.get("accounts") or {}).get(acc, {}).get("manual", {})
            for acc in sorted((plan.get("accounts") or {}).keys())
        },
        "custom_topics": plan.get("custom_topics", []),
    }
    raw = json.dumps(manual_slice, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(raw)


def empty_plan_template() -> dict[str, Any]:
    now = _now_iso()
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": now,
        "accounts": {
            acc: {
                "automatic": {
                    "generated_at": None,
                    "valid_until": None,
                    "slots": {"2": [], "3": [], "4": []},
                },
                "manual": {
                    "topic_weight_multipliers": {},
                    "slot_weight_multipliers": {"2": {}, "3": {}, "4": {}},
                    "excluded_topic_ids": [],
                },
            }
            for acc in SUPPORTED_ACCOUNTS
        },
        "custom_topics": [],
    }


def migrate_learning_state_from_taxonomy(
    taxonomy_path: Path = TAXONOMY_PATH,
    state_path: Path = TOPIC_LEARNING_STATE_PATH,
) -> dict[str, Any]:
    """One-time idempotent migration of dynamic weights from topics_taxonomy.json
    into data/analytics/topic_learning_state.json without modifying taxonomy.
    """
    if state_path.is_file():
        try:
            existing = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing.get("migration_version") == 1:
                return existing
        except Exception:
            pass

    state: dict[str, Any] = {
        "schema_version": "1.0",
        "migration_version": 1,
        "migrated_from_taxonomy": False,
        "updated_at": _now_iso(),
        "tag_weights": {},
        "account_tag_weights": {acc: {} for acc in SUPPORTED_ACCOUNTS},
        "articles": {},
    }
    if taxonomy_path.is_file():
        tax = read_json(taxonomy_path)
        if isinstance(tax.get("tag_weights"), dict):
            state["tag_weights"] = tax["tag_weights"]
        if isinstance(tax.get("account_tag_weights"), dict):
            for acc in SUPPORTED_ACCOUNTS:
                if isinstance(tax["account_tag_weights"].get(acc), dict):
                    state["account_tag_weights"][acc] = tax["account_tag_weights"][acc]
        state["migrated_from_taxonomy"] = True

    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_path)
    return state


def save_learning_state(state: dict[str, Any], state_path: Path = TOPIC_LEARNING_STATE_PATH) -> None:
    state["updated_at"] = _now_iso()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_path)


def update_weekly_topic_plan_automatic(
    account_automatic_updates: dict[str, dict[str, Any]],
    *,
    plan_path: Path = WEEKLY_TOPIC_PLAN_PATH,
    valid_days: int = 7,
) -> dict[str, Any]:
    """Atomically update `accounts.<acc>.automatic` in weekly_topic_plan.json.

    Preserves `accounts.*.manual` and `custom_topics` verbatim (verified via SHA-256).
    If the existing file is corrupted JSON, refuses to overwrite and returns status=PLAN_WRITE_FAILED.
    """
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = plan_path.with_suffix(".lock")
    lock_acquired = False
    for _ in range(20):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("utf-8"))
            os.close(fd)
            lock_acquired = True
            break
        except FileExistsError:
            time.sleep(0.1)

    if not lock_acquired:
        return {"status": "PLAN_WRITE_FAILED", "reason": "concurrent_lock_timeout", "plan_path": str(plan_path)}

    try:
        input_sha256 = None
        if plan_path.is_file():
            raw_bytes = plan_path.read_bytes()
            input_sha256 = _sha256_bytes(raw_bytes)
            try:
                plan = json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:
                return {
                    "status": "PLAN_WRITE_FAILED",
                    "reason": f"corrupted_existing_json: {exc}",
                    "input_sha256": input_sha256,
                    "previous_preserved": True,
                }
            if not isinstance(plan, dict) or plan.get("schema_version") != SCHEMA_VERSION:
                return {
                    "status": "PLAN_WRITE_FAILED",
                    "reason": "unsupported_existing_schema",
                    "input_sha256": input_sha256,
                    "previous_preserved": True,
                }
        else:
            plan = empty_plan_template()

        manual_fp_before = _manual_fingerprint(plan)
        now_dt = datetime.now(timezone(timedelta(hours=8)))
        valid_until_dt = now_dt + timedelta(days=valid_days)

        def _has_valid_automatic_slots(slots_obj: Any) -> bool:
            if not isinstance(slots_obj, dict):
                return False
            for s_key in ("2", "3", "4"):
                items = slots_obj.get(s_key)
                if isinstance(items, list) and items and isinstance(items[0], dict) and items[0].get("topic_id"):
                    return True
            return False

        accounts_obj = plan.setdefault("accounts", {})
        updated_accounts = []
        for acc in SUPPORTED_ACCOUNTS:
            acc_entry = accounts_obj.setdefault(acc, {
                "automatic": {"generated_at": None, "valid_until": None, "slots": {"2": [], "3": [], "4": []}},
                "manual": {"topic_weight_multipliers": {}, "slot_weight_multipliers": {"2": {}, "3": {}, "4": {}}, "excluded_topic_ids": []},
            })
            if acc in account_automatic_updates and isinstance(account_automatic_updates[acc], dict):
                candidate_slots = account_automatic_updates[acc].get("slots")
                if _has_valid_automatic_slots(candidate_slots):
                    acc_entry["automatic"] = {
                        "generated_at": now_dt.isoformat(timespec="seconds"),
                        "valid_until": valid_until_dt.isoformat(timespec="seconds"),
                        "slots": candidate_slots,
                    }
                    updated_accounts.append(acc)

        if not updated_accounts:
            return {
                "status": "PLAN_WRITE_FAILED",
                "reason": "no_valid_automatic_slots",
                "input_sha256": input_sha256,
                "previous_preserved": plan_path.is_file(),
            }

        plan["updated_at"] = now_dt.isoformat(timespec="seconds")

        # Write to temp file, re-parse, verify manual fingerprint, then atomic replace
        tmp_path = plan_path.with_suffix(".json.tmp")
        serialized = json.dumps(plan, ensure_ascii=False, indent=2)
        tmp_path.write_text(serialized, encoding="utf-8")

        reloaded = json.loads(tmp_path.read_text(encoding="utf-8"))
        manual_fp_after = _manual_fingerprint(reloaded)
        if manual_fp_before != manual_fp_after:
            tmp_path.unlink(missing_ok=True)
            return {
                "status": "PLAN_WRITE_FAILED",
                "reason": "manual_fingerprint_mismatch",
                "input_sha256": input_sha256,
                "previous_preserved": True,
            }

        os.replace(tmp_path, plan_path)
        persisted = json.loads(plan_path.read_text(encoding="utf-8"))
        for acc in updated_accounts:
            persisted_slots = (
                persisted.get("accounts", {})
                .get(acc, {})
                .get("automatic", {})
                .get("slots")
            )
            if not _has_valid_automatic_slots(persisted_slots):
                return {
                    "status": "PLAN_WRITE_FAILED",
                    "reason": f"post_write_empty_or_invalid_slots:{acc}",
                    "input_sha256": input_sha256,
                    "previous_preserved": False,
                }
        output_sha256 = _sha256_bytes(plan_path.read_bytes())
        return {
            "status": "SUCCESS",
            "plan_path": str(plan_path),
            "input_sha256": input_sha256,
            "output_sha256": output_sha256,
            "manual_fingerprint_before": manual_fp_before,
            "manual_fingerprint_after": manual_fp_after,
            "manual_preserved": True,
            "updated_accounts": updated_accounts,
        }
    except Exception as exc:
        return {
            "status": "PLAN_WRITE_FAILED",
            "reason": str(exc),
            "previous_preserved": plan_path.is_file(),
        }
    finally:
        if lock_acquired:
            lock_path.unlink(missing_ok=True)


def _valid_weight(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if MIN_WEIGHT <= f <= MAX_WEIGHT:
        return f
    return None


def load_effective_strategy(
    account_key: str,
    *,
    plan_path: Path | None = WEEKLY_TOPIC_PLAN_PATH,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fail-open reader for the daily draft BAT. Never raises."""
    empty = {
        "loaded": False,
        "automatic_valid": False,
        "automatic_slots": {"2": [], "3": [], "4": []},
        "topic_weight_multipliers": {},
        "slot_weight_multipliers": {"2": {}, "3": {}, "4": {}},
        "excluded_topic_ids": set(),
        "custom_topics": [],
        "warnings": [],
    }
    if plan_path is None or not Path(plan_path).is_file():
        return empty

    try:
        raw = Path(plan_path).read_text(encoding="utf-8")
        if not raw.strip():
            empty["warnings"].append("strategy_file_empty")
            return empty
        data = json.loads(raw)
    except Exception as exc:
        empty["warnings"].append(f"strategy_json_error: {exc}")
        return empty

    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        empty["warnings"].append("strategy_unsupported_schema")
        return empty

    result = dict(empty)
    result["loaded"] = True
    warnings: list[str] = []
    result["warnings"] = warnings

    # Parse custom_topics independently
    seen_custom_ids: set[str] = set()
    valid_custom: list[dict[str, Any]] = []
    for ct in data.get("custom_topics") or []:
        if not isinstance(ct, dict):
            continue
        tid = str(ct.get("topic_id") or "").strip()
        name = str(ct.get("name") or "").strip()
        desc = str(ct.get("description") or "").strip()
        if not tid or not name or not desc or tid in seen_custom_ids:
            warnings.append(f"invalid_custom_topic:{tid or 'unknown'}")
            continue
        if not ct.get("enabled", True):
            continue
        acc_ids = ct.get("account_ids")
        if not isinstance(acc_ids, list) or account_key not in acc_ids:
            continue
        slots = [s for s in (ct.get("allowed_slots") or []) if isinstance(s, int) and s in DYNAMIC_SLOTS]
        if not slots:
            warnings.append(f"custom_topic_no_valid_slots:{tid}")
            continue

        # Validate account-level collection configuration before activating custom topic
        cols_map = ct.get("collections")
        acc_col = cols_map.get(account_key) if isinstance(cols_map, dict) else None
        if not isinstance(acc_col, dict):
            msg = f"[WeeklyTopicPlan] Skipping custom topic {tid!r} for {account_key}: missing collections.{account_key} config."
            print(msg)
            warnings.append(f"custom_topic_missing_collection_config:{tid}:{account_key}")
            continue
        col_name = str(acc_col.get("collection_name") or "").strip()
        col_url = str(acc_col.get("collection_url") or acc_col.get("url") or "").strip()
        album_id = str(acc_col.get("album_id") or "").strip()
        footer_enabled = bool(acc_col.get("footer_enabled", True))
        footer_text = str(acc_col.get("footer_text") or "").strip()
        native_assign_enabled = bool(acc_col.get("native_assign_enabled", True))

        if not footer_enabled and not native_assign_enabled:
            print(f"[WeeklyTopicPlan] Skipping custom topic {tid!r} for {account_key}: both footer_enabled and native_assign_enabled are false.")
            warnings.append(f"custom_topic_collection_disabled:{tid}:{account_key}")
            continue
        if not col_name:
            print(f"[WeeklyTopicPlan] Skipping custom topic {tid!r} for {account_key}: missing collection_name.")
            warnings.append(f"custom_topic_missing_collection_name:{tid}:{account_key}")
            continue
        if footer_enabled and (not col_url or not col_url.startswith("https://mp.weixin.qq.com/mp/appmsgalbum")):
            print(f"[WeeklyTopicPlan] Skipping custom topic {tid!r} for {account_key}: footer_enabled=true but collection_url is missing or invalid.")
            warnings.append(f"custom_topic_invalid_collection_url:{tid}:{account_key}")
            continue

        seen_custom_ids.add(tid)
        valid_custom.append({
            "topic_id": tid,
            "name": name,
            "description": desc,
            "account_ids": acc_ids,
            "allowed_slots": slots,
            "keywords": [str(k) for k in (ct.get("keywords") or []) if str(k).strip()],
            "generation_guidance": str(ct.get("generation_guidance") or "").strip(),
            "enabled": True,
            "collection": {
                "name": col_name,
                "url": col_url,
                "album_id": album_id,
                "footer_enabled": footer_enabled,
                "footer_text": footer_text,
                "native_assign_enabled": native_assign_enabled,
            },
        })
    result["custom_topics"] = valid_custom

    acc_obj = (data.get("accounts") or {}).get(account_key)
    if not isinstance(acc_obj, dict):
        warnings.append(f"missing_account_plan:{account_key}")
        return result

    # Manual controls (independent of automatic expiry)
    manual = acc_obj.get("manual")
    if isinstance(manual, dict):
        excl = manual.get("excluded_topic_ids")
        if isinstance(excl, list):
            result["excluded_topic_ids"] = {str(x).strip() for x in excl if str(x).strip()}
        twm = manual.get("topic_weight_multipliers")
        if isinstance(twm, dict):
            for k, v in twm.items():
                w = _valid_weight(v)
                if w is not None:
                    result["topic_weight_multipliers"][str(k)] = w
                else:
                    warnings.append(f"invalid_weight:{k}")
        swm = manual.get("slot_weight_multipliers")
        if isinstance(swm, dict):
            for s_key in ("2", "3", "4"):
                s_map = swm.get(s_key)
                if isinstance(s_map, dict):
                    for k, v in s_map.items():
                        w = _valid_weight(v)
                        if w is not None:
                            result["slot_weight_multipliers"][s_key][str(k)] = w
                        else:
                            warnings.append(f"invalid_slot_weight:{s_key}:{k}")

    # Automatic recommendations (subject to valid_until)
    auto = acc_obj.get("automatic")
    if isinstance(auto, dict):
        ref_now = now or datetime.now(timezone(timedelta(hours=8)))
        valid_until = _parse_iso(auto.get("valid_until"))
        if valid_until is not None and valid_until >= ref_now:
            result["automatic_valid"] = True
            slots_obj = auto.get("slots")
            if isinstance(slots_obj, dict):
                for s_key in ("2", "3", "4"):
                    if isinstance(slots_obj.get(s_key), list):
                        result["automatic_slots"][s_key] = slots_obj[s_key]
        else:
            warnings.append("automatic_plan_expired_or_missing_valid_until")

    return result
