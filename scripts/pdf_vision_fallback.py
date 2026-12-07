"""Local PDF Vision Fallback & Dynamic Free Vision Model Router.

Triggered ONLY when PyMuPDF extraction has localized corruption (e.g. NUL/garbled
single-character lines or `[原文无法辨认/需核验]` markers) causing source-translation
mismatch. Uses the current project model catalog and the shared dynamic role policy,
filtered by explicit image-input capability metadata, invoking `opencode.exe` directly with
`--file <png>` and `stdin=subprocess.DEVNULL`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.opencode_model_router import rank_models

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_VISION_REGISTRY_PATH = ROOT / "data" / "runtime" / "opencode" / "vision_capability_registry.json"
DEFAULT_OPENCODE_EXE = Path(
    r"C:\Users\Administrator\AppData\Roaming\npm\node_modules\@opencode\cli\bin\opencode.exe"
)

_GARBLED_SINGLE_CHAR_LINE_RE = re.compile(r"^(?:[A-Za-z0-9]|(?:[A-Za-z]\s+[A-Za-z]))$")
_HEADER_FOOTER_LINE_RE = re.compile(
    r"^\s*(?:#{0,3}\s*---\s*Page\s*\d+\s*---|"
    r"\d{1,3}\s+of\s+\d{1,3}|"
    r"Page\s+\d+(?:\s+of\s+\d+)?|"
    r"\d{1,3})\s*$",
    re.IGNORECASE,
)
_UNREADABLE_MARKER_RE = re.compile(
    r"\[原文无法辨认/需核验\]|无法辨认|NO_IMAGE_RECEIVED|SOURCE_UNREADABLE|图片中不存在|无法翻译|未找到.*正文|not present in the image|does not appear"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def resolve_opencode_exe() -> str:
    """Resolve the native `opencode.exe` binary on Windows, avoiding `opencode.CMD`."""
    if DEFAULT_OPENCODE_EXE.exists():
        return str(DEFAULT_OPENCODE_EXE)
    which_bin = shutil.which("opencode")
    if which_bin:
        p = Path(which_bin)
        if p.suffix.lower() in {".cmd", ".bat"}:
            candidate = p.parent / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
            if candidate.exists():
                return str(candidate)
        return str(p)
    return "opencode"


def detect_pdf_extraction_corruption(source_text: str, candidate_zh: str = "") -> tuple[bool, list[str]]:
    """Return (is_corrupted, reasons) only when localized PDF extraction damage is evident."""
    reasons: list[str] = []
    if "\x00" in source_text or "\ufffd" in source_text:
        reasons.append("NUL_OR_REPLACEMENT_CHAR")

    lines = [ln.strip() for ln in source_text.splitlines()]
    consecutive_short = 0
    max_consecutive_short = 0
    for ln in lines:
        if ln and _GARBLED_SINGLE_CHAR_LINE_RE.match(ln):
            consecutive_short += 1
            if consecutive_short > max_consecutive_short:
                max_consecutive_short = consecutive_short
        else:
            consecutive_short = 0
    if max_consecutive_short >= 6:
        reasons.append(f"GARBLED_SHORT_LINE_RUN_{max_consecutive_short}")

    if candidate_zh and _UNREADABLE_MARKER_RE.search(candidate_zh):
        reasons.append("TRANSLATION_UNREADABLE_MARKER")

    return bool(reasons), reasons


def _input_declares_image(value: Any) -> bool:
    """Accept only a well-formed list of input modality strings."""
    if not isinstance(value, list) or not value:
        return False
    if any(not isinstance(item, str) or not item.strip() for item in value):
        return False
    return any("image" in item.casefold() for item in value)


def _model_supports_image_metadata(model: dict[str, Any]) -> bool:
    """Read the current Model API shape first, with a fail-closed legacy fallback."""
    if not isinstance(model, dict):
        return False

    if "capabilities" in model:
        capabilities = model.get("capabilities")
        if not isinstance(capabilities, dict):
            return False
        if "input" in capabilities:
            return _input_declares_image(capabilities.get("input"))

    if "modalities" in model:
        modalities = model.get("modalities")
        if not isinstance(modalities, dict):
            return False
        if "input" in modalities:
            return _input_declares_image(modalities.get("input"))

    return False


def _vision_model_identity(model: dict[str, Any]) -> tuple[str, str, str] | None:
    """Return (provider ID, local model ID, qualified ID) from a Model API record."""
    provider_id = model.get("providerID") or model.get("provider_id")
    local_id = model.get("id") or model.get("modelID")
    if not isinstance(provider_id, str) or not provider_id or provider_id.strip() != provider_id:
        return None
    if not isinstance(local_id, str) or not local_id or local_id.strip() != local_id:
        return None
    return provider_id, local_id, f"{provider_id}/{local_id}"


def _registry_entry_provider_matches(
    entry: dict[str, Any],
    provider_id: str,
    *,
    require_provider: bool,
) -> bool:
    """Require stored provider identity when migrating a historical bare-ID record."""
    recorded: list[str] = []
    for field in ("provider_id", "provider"):
        if field not in entry:
            continue
        value = entry[field]
        if value in (None, ""):
            continue
        if not isinstance(value, str) or value.strip() != value:
            return False
        recorded.append(value)
    if not recorded:
        return not require_provider
    return all(value == provider_id for value in recorded)


def _vision_registry_identity(
    model_id: str,
    provider_id: str | None = None,
) -> tuple[str | None, str, str]:
    """Normalize an exact provider-qualified ID or preserve a legacy unqualified key."""
    raw = str(model_id or "").strip()
    if not raw:
        raise ValueError("Vision model ID is empty.")

    if provider_id is not None:
        provider = str(provider_id).strip()
        if not provider:
            raise ValueError("Vision provider ID is empty.")
        prefix = f"{provider}/"
        if raw.startswith(prefix):
            local_id = raw[len(prefix):]
        elif "/" not in raw:
            local_id = raw
        else:
            raise ValueError("Vision model ID does not match its explicit provider ID.")
        if not local_id:
            raise ValueError("Vision local model ID is empty.")
        return provider, local_id, f"{provider}/{local_id}"

    if "/" not in raw:
        return None, raw, raw
    provider, local_id = raw.split("/", 1)
    if not provider or not local_id:
        raise ValueError("Vision model ID must be provider-qualified.")
    return provider, local_id, raw


def _vision_registry_entry(
    registry_models: dict[str, Any],
    *,
    provider_id: str,
    local_id: str,
    qualified_id: str,
) -> dict[str, Any]:
    """Read exact history or safely migrate a bare key only when its Provider is recorded."""
    exact = registry_models.get(qualified_id)
    if isinstance(exact, dict):
        if _registry_entry_provider_matches(exact, provider_id, require_provider=False):
            return exact
        return {}

    legacy = registry_models.get(local_id)
    if not isinstance(legacy, dict):
        return {}
    if not _registry_entry_provider_matches(legacy, provider_id, require_provider=True):
        return {}

    migrated = dict(legacy)
    registry_models[qualified_id] = migrated
    registry_models.pop(local_id, None)
    return migrated


def load_vision_registry(registry_path: Path | None = None) -> dict[str, Any]:
    path = registry_path or DEFAULT_VISION_REGISTRY_PATH
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                return data
        except Exception:
            pass
    return {"schema_version": 1, "models": {}}


def save_vision_registry(registry: dict[str, Any], registry_path: Path | None = None) -> None:
    import os
    import tempfile
    path = registry_path or DEFAULT_VISION_REGISTRY_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(registry, ensure_ascii=False, indent=2))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def select_vision_candidates(
    *,
    models: list[dict[str, Any]],
    policy: dict[str, Any],
    role: str = "translator",
    registry_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Dynamically filter free, provider-qualified image-input models and preserve rotation."""
    ranked = rank_models(models, role=role, policy=policy)
    catalog_by_id: dict[str, dict[str, Any]] = {}
    for model in models:
        if not isinstance(model, dict):
            continue
        identity = _vision_model_identity(model)
        if identity is not None:
            catalog_by_id[identity[2]] = model

    registry = load_vision_registry(registry_path)
    reg_models = registry.setdefault("models", {})
    now_ts = time.time()
    now_iso = _now_iso()

    eligible: list[tuple[tuple[int, int, int, float, float], dict[str, Any]]] = []
    for cand in ranked:
        prices = cand.get("prices_per_million_tokens") or {}
        is_free = (
            cand.get("pricing_class") == "free"
            and bool(prices)
            and all(float(v) == 0.0 for v in prices.values())
        )
        if not is_free:
            continue

        provider_id = cand.get("provider_id")
        local_id = cand.get("model_local_id")
        mid = cand.get("model_id")
        if (
            not isinstance(provider_id, str)
            or not provider_id
            or not isinstance(local_id, str)
            or not local_id
            or mid != f"{provider_id}/{local_id}"
        ):
            # The current project Model API requires a Provider identity; unknown IDs fail closed.
            continue

        qualified_id = f"{provider_id}/{local_id}"
        meta = catalog_by_id.get(qualified_id)
        if not isinstance(meta, dict):
            continue
        has_img_meta = _model_supports_image_metadata(meta)

        entry = _vision_registry_entry(
            reg_models,
            provider_id=provider_id,
            local_id=local_id,
            qualified_id=qualified_id,
        )
        entry.update({
            "provider": provider_id,
            "provider_id": provider_id,
            "model_id": local_id,
            "qualified_model_id": qualified_id,
            "is_free": True,
            "metadata_image": has_img_meta,
            "last_metadata_checked_at": now_iso,
        })
        reg_models[qualified_id] = entry

        if not has_img_meta:
            if not entry.get("disabled_reason"):
                entry["disabled_reason"] = "METADATA_NO_IMAGE_MODALITY"
            continue
        if entry.get("disabled_reason") == "METADATA_NO_IMAGE_MODALITY":
            entry.pop("disabled_reason", None)

        # Exclude if previously verified unsupported for actual image input (never succeeded).
        if entry.get("actual_image_support") is False and int(entry.get("success_count") or 0) == 0:
            continue

        cooldown_until = float(entry.get("cooldown_until") or 0.0)
        in_cooldown = 1 if cooldown_until > now_ts else 0
        # Preserve the established verified-support, failure, rotation and latency ordering.
        verified_rank = 0 if entry.get("actual_image_support") is True else 1
        call_count = int(entry.get("call_count") or 0)
        consec_fail = int(entry.get("consecutive_failures") or 0)
        avg_elapsed = float(entry.get("avg_elapsed_s") or 30.0)

        enriched = dict(cand)
        enriched["metadata_image"] = True
        enriched["vision_registry"] = dict(entry)
        eligible.append(((in_cooldown, consec_fail, verified_rank, call_count, avg_elapsed), enriched))

    save_vision_registry(registry, registry_path)
    eligible.sort(key=lambda item: item[0])
    return [item[1] for item in eligible]


def record_vision_outcome(
    *,
    model_id: str,
    success: bool,
    actual_image_support: bool | None = None,
    error_class: str | None = None,
    elapsed_s: float | None = None,
    quality_note: str | None = None,
    provider_id: str | None = None,
    registry_path: Path | None = None,
) -> None:
    provider, local_id, registry_key = _vision_registry_identity(model_id, provider_id)
    registry = load_vision_registry(registry_path)
    reg_models = registry.setdefault("models", {})

    entry = reg_models.get(registry_key)
    if not isinstance(entry, dict) or (
        provider is not None
        and not _registry_entry_provider_matches(entry, provider, require_provider=False)
    ):
        entry = None

    if entry is None and provider is not None:
        legacy = reg_models.get(local_id)
        if isinstance(legacy, dict) and _registry_entry_provider_matches(
            legacy, provider, require_provider=True
        ):
            entry = dict(legacy)
            reg_models.pop(local_id, None)

    entry = dict(entry or {})
    entry["model_id"] = local_id
    if provider is not None:
        entry["provider"] = provider
        entry["provider_id"] = provider
        entry["qualified_model_id"] = registry_key

    entry["call_count"] = int(entry.get("call_count") or 0) + 1
    entry["last_called_at"] = _now_iso()
    if actual_image_support is not None:
        if actual_image_support is True or int(entry.get("success_count") or 0) == 0:
            entry["actual_image_support"] = actual_image_support
    if success:
        entry["success_count"] = int(entry.get("success_count") or 0) + 1
        entry["consecutive_failures"] = 0
        entry["cooldown_until"] = 0.0
        entry["last_error_class"] = None
        if quality_note:
            entry["last_quality_note"] = quality_note
        if elapsed_s is not None:
            prev_avg = float(entry.get("avg_elapsed_s") or elapsed_s)
            entry["avg_elapsed_s"] = round(0.5 * prev_avg + 0.5 * elapsed_s, 2)
    else:
        entry["failure_count"] = int(entry.get("failure_count") or 0) + 1
        entry["consecutive_failures"] = int(entry.get("consecutive_failures") or 0) + 1
        entry["last_error_class"] = error_class or "UNKNOWN"
        if error_class in {"RATE_LIMIT_429", "SERVICE_503", "NETWORK_ERROR", "TIMEOUT"}:
            entry["cooldown_until"] = time.time() + 120.0
        elif error_class == "IMAGE_REJECTED":
            entry["actual_image_support"] = False
            entry["disabled_reason"] = "ACTUAL_IMAGE_REJECTED"
    reg_models[registry_key] = entry
    save_vision_registry(registry, registry_path)


def _strip_headers_and_page_markers(
    text: str,
    extra_headers: list[str] | set[str] | None = None,
) -> str:
    """Remove page markers, page-number footers, and document-repeated running headers."""
    hdrs = {re.sub(r"\s+", " ", str(h)).strip() for h in (extra_headers or []) if str(h).strip()}
    kept: list[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _HEADER_FOOTER_LINE_RE.match(line):
            continue
        norm_ln = re.sub(r"\s+", " ", line).strip()
        if norm_ln in hdrs:
            continue
        if hdrs and any(h in norm_ln and len(norm_ln) <= len(h) + 28 and re.search(r"\b\d{1,3}\s+of\s+\d{1,3}\b", norm_ln) for h in hdrs):
            continue
        kept.append(raw_line)
    return "\n".join(kept)


def _normalize_for_vision_anchor_match(text: str) -> str:
    """Bounded normalization strictly for vision anchor/completeness matching (never alters validator)."""
    from scripts.translation_validator import normalize_for_numeric_check

    cleaned = normalize_for_numeric_check(text or "")
    cleaned = cleaned.replace("^", "")
    cleaned = cleaned.replace("\x03", "μ").replace("\u00b5", "μ")
    cleaned = re.sub(r"(?<=[a-z])-\s*\n\s*(?=[a-z])", "", cleaned)
    cleaned = re.sub(r"[·•⋅]", ".", cleaned)
    cleaned = re.sub(r"([A-Za-z]\d*)\s*([23]?[+-])(?![A-Za-z0-9])", r"\1\2", cleaned)
    cleaned = re.sub(r"\(\s+", "(", cleaned)
    cleaned = re.sub(r"\s+\)", ")", cleaned)
    cleaned = re.sub(r"\[\s+", "[", cleaned)
    cleaned = re.sub(r"\s+\]", "]", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_garbled_fragment_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if _GARBLED_SINGLE_CHAR_LINE_RE.match(s) or "\x00" in s:
        return True
    if re.search(r"\[[A-Za-z]\s+\([A-Za-z]+\)\s+\([A-Za-z]+\)\s*\]", s):
        return True
    tokens = s.split()
    if 1 <= len(tokens) <= 4 and re.fullmatch(r"[\d\s/.,+\-−()\[\]]+", s):
        return True
    if len(tokens) >= 5:
        short_alpha = sum(1 for t in tokens if len(re.sub(r"[^A-Za-z]", "", t)) <= 2 and not re.search(r"\d+\.\d+", t))
        if short_alpha / len(tokens) >= 0.65:
            return True
    elif 1 <= len(tokens) <= 4 and not re.search(r"[.!?:;]$", s):
        if all(len(re.sub(r"[^A-Za-z]", "", t)) <= 2 for t in tokens) and not re.search(r"\d", s):
            return True
        if all(len(re.sub(r"[^A-Za-z]", "", t)) <= 3 for t in tokens) and not re.search(
            r"\b(?:Fig|Ref|Tab|Eq|et|al|via|per|and|the|for|are|was|can|use|nm|mm|cm|mV|mA|eV|kV|wt|vol|mol|min|sec|ppm|bar|atm|Hz|MHz|GHz|pH)\b",
            s,
            re.I,
        ):
            return True
    return False


def _clean_body_for_completeness(
    text: str,
    extra_headers: list[str] | set[str] | None = None,
) -> str:
    stripped = _strip_headers_and_page_markers(text, extra_headers=extra_headers)
    kept = [ln.strip() for ln in stripped.splitlines() if ln.strip() and not _is_garbled_fragment_line(ln)]
    return "\n".join(kept)


def _extract_word_ngrams(norm_text: str, n: int = 3) -> list[list[str]]:
    words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{1,}", norm_text or "")]
    if len(words) < n:
        return [words] if words else []
    return [words[i : i + n] for i in range(len(words) - n + 1)]


def _ngram_matches(ngram: list[str], target_norm: str) -> bool:
    if not ngram:
        return False
    target_words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{1,}", target_norm or "")]
    k = len(ngram)
    if len(target_words) < k:
        return False
    target_ng = tuple(w.lower() for w in ngram)
    return any(tuple(target_words[i : i + k]) == target_ng for i in range(len(target_words) - k + 1))


def _extract_edge_sci_tokens(norm_clause: str) -> list[str]:
    tokens = re.findall(r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?%?(?![A-Za-z0-9.])", norm_clause or "")
    # Deduplicate preserving order
    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _check_page_transcription_quality(
    *,
    p_src: str,
    page_anchors: list[str],
    filtered_headers: list[str] | None = None,
    sub_text: str = "",
    is_first_page: bool = False,
    is_last_page: bool = False,
) -> tuple[bool, str]:
    p_clean = _strip_headers_and_page_markers(p_src, extra_headers=filtered_headers)
    if not p_clean.strip():
        return False, "EMPTY_AFTER_HEADER_STRIP"
    hdr_set = {re.sub(r"\s+", " ", str(h)).strip() for h in (filtered_headers or []) if str(h).strip()}
    clean_anchors = [
        a for a in (page_anchors or [])
        if not _HEADER_FOOTER_LINE_RE.match(a.strip()) and re.sub(r"\s+", " ", a).strip() not in hdr_set
    ]
    min_chars = (
        max(35, int(len(clean_anchors[0]) * 0.6))
        if len(clean_anchors) == 1
        else (45 if not clean_anchors else max(75, min(160, len(clean_anchors) * 22)))
    )
    norm_p = _normalize_for_vision_anchor_match(p_clean)
    if len(norm_p) < min_chars:
        return False, f"PAGE_TOO_SHORT({len(norm_p)}<{min_chars})"
    if clean_anchors:
        anchor_hit = False
        for anch in clean_anchors:
            norm_a = _normalize_for_vision_anchor_match(anch)
            if len(norm_a) >= 14 and norm_a[:18].casefold() in norm_p.casefold():
                anchor_hit = True
                break
            for ng in _extract_word_ngrams(norm_a, n=3):
                if len(ng) >= 2 and _ngram_matches(ng, norm_p):
                    anchor_hit = True
                    break
            if anchor_hit:
                break
        if not anchor_hit:
            return False, "PAGE_ANCHOR_NOT_COVERED"
    if sub_text and (is_first_page or is_last_page):
        clean_sub = _clean_body_for_completeness(sub_text, extra_headers=filtered_headers)
        norm_sub = _normalize_for_vision_anchor_match(clean_sub)
        if is_first_page and norm_sub:
            open_win = norm_sub[:220]
            open_ngrams = _extract_word_ngrams(open_win, n=3)
            if open_ngrams and not any(_ngram_matches(ng, norm_p[:max(260, int(len(norm_p) * 0.6))]) for ng in open_ngrams[:4]):
                return False, "PAGE_START_NOT_COVERED"
        if is_last_page and norm_sub:
            close_win = norm_sub[-220:]
            close_ngrams = _extract_word_ngrams(close_win, n=3)
            if close_ngrams and not any(_ngram_matches(ng, norm_p[-max(260, int(len(norm_p) * 0.6)):]) for ng in close_ngrams[-4:]):
                return False, "PAGE_END_NOT_COVERED"
    return True, "OK"


def verify_vision_transcription_completeness(
    sub_text: str,
    vis_src: str,
    *,
    page_regions: list[dict[str, Any]] | None = None,
    page_src_parts: list[str] | None = None,
    filtered_headers: list[str] | None = None,
    min_len_ratio: float = 0.50,
) -> tuple[bool, dict[str, Any]]:
    """Verify start, end, per-page body coverage, and auxiliary length floor (excluding headers/footers)."""
    clean_sub = _clean_body_for_completeness(sub_text, extra_headers=filtered_headers)
    clean_vis = _strip_headers_and_page_markers(vis_src, extra_headers=filtered_headers)
    norm_sub = _normalize_for_vision_anchor_match(clean_sub)
    norm_vis = _normalize_for_vision_anchor_match(clean_vis)
    if not norm_sub or not norm_vis:
        return False, {
            "start_covered": False,
            "end_covered": False,
            "per_page_covered": False,
            "len_ratio": 0.0,
            "reason": "EMPTY_CLEAN_TEXT",
        }

    # 1. Start coverage (word n-gram + opening scientific numeric preservation)
    open_sub = norm_sub[:240]
    open_clause = re.split(r"(?<=[.!?])\s+", open_sub, maxsplit=1)[0][:150]
    vis_open = norm_vis[:max(280, int(len(norm_vis) * 0.45))]
    open_ngrams = _extract_word_ngrams(open_sub, n=3)
    start_word_ok = bool(open_ngrams) and any(_ngram_matches(ng, vis_open) for ng in open_ngrams[:4])
    open_nums = _extract_edge_sci_tokens(open_clause)
    start_nums_ok = all(re.search(rf"(?<![0-9.]){re.escape(tok)}(?![0-9.])", vis_open) for tok in open_nums)
    start_covered = bool(start_word_ok and start_nums_ok)

    # 2. End coverage (word n-gram + closing scientific numeric preservation)
    close_sub = norm_sub[-240:]
    close_clauses = re.split(r"(?<=[.!?])\s+", close_sub)
    close_clause = close_clauses[-1][-150:] if close_clauses else close_sub[-150:]
    vis_close = norm_vis[-max(280, int(len(norm_vis) * 0.45)):]
    close_ngrams = _extract_word_ngrams(close_sub, n=3)
    end_word_ok = bool(close_ngrams) and any(_ngram_matches(ng, vis_close) for ng in close_ngrams[-8:])
    close_nums = _extract_edge_sci_tokens(close_clause)
    end_nums_ok = all(
        re.search(
            (re.escape(tok) if (tok.isdigit() and len(tok) == 1) else (rf"(?<![0-9]){re.escape(tok)}(?![0-9])" if tok.isdigit() else rf"(?<![0-9.]){re.escape(tok)}(?![0-9.])")),
            vis_close,
        )
        for tok in close_nums
    )
    end_covered = bool(end_word_ok and end_nums_ok)

    # 3. Per-page coverage for cross-page subchunks
    expected_pages = len(page_regions) if page_regions else 1
    covered_pages = 0
    per_page_covered = True
    page_failure_reason = ""
    if page_regions and len(page_regions) > 1:
        if not page_src_parts or len(page_src_parts) != len(page_regions):
            per_page_covered = False
            page_failure_reason = "PAGE_COUNT_MISMATCH"
        else:
            for idx_p, (pr, p_src) in enumerate(zip(page_regions, page_src_parts)):
                ok_p, rsn_p = _check_page_transcription_quality(
                    p_src=p_src,
                    page_anchors=list(pr.get("anchors") or []),
                    filtered_headers=filtered_headers,
                    sub_text=sub_text,
                    is_first_page=(idx_p == 0),
                    is_last_page=(idx_p == len(page_regions) - 1),
                )
                if ok_p:
                    covered_pages += 1
                else:
                    per_page_covered = False
                    page_failure_reason = f"PAGE_{pr.get('page_number')}_{rsn_p}"
                    break
    else:
        covered_pages = 1 if norm_vis else 0

    # 4. Auxiliary clean body length floor
    len_ratio = round(len(norm_vis) / max(1, len(norm_sub)), 4)
    len_ratio_ok = len(norm_vis) >= max(20, int(len(norm_sub) * min_len_ratio))

    all_ok = bool(start_covered and end_covered and per_page_covered and len_ratio_ok)
    return all_ok, {
        "start_covered": start_covered,
        "end_covered": end_covered,
        "per_page_covered": per_page_covered,
        "len_ratio_ok": len_ratio_ok,
        "len_ratio": len_ratio,
        "page_count_expected": expected_pages,
        "page_count_covered": covered_pages,
        "filtered_headers": list(filtered_headers or []),
        "reason": "PASS" if all_ok else (page_failure_reason or ("MISSING_START" if not start_covered else ("MISSING_END" if not end_covered else "TOO_SHORT"))),
    }


def _extract_clean_anchors(
    text: str,
    *,
    extra_headers: list[str] | set[str] | None = None,
) -> list[str]:
    anchors: list[str] = []
    hdrs = {re.sub(r"\s+", " ", str(h)).strip() for h in (extra_headers or []) if str(h).strip()}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if len(line) < 22:
            continue
        if _HEADER_FOOTER_LINE_RE.match(line):
            continue
        if _GARBLED_SINGLE_CHAR_LINE_RE.match(line) or "\x00" in line:
            continue
        # Take a clean middle slice without hyphenated ends
        clean = re.sub(r"\s+", " ", line).strip()
        if clean in hdrs:
            continue
        if len(clean) >= 20:
            anchors.append(clean[:48])
    return anchors


def _render_single_pdf_page(
    *,
    page: Any,
    page_idx: int,
    page_anchors: list[str],
    out_dir: Path,
    sub_id: str,
    multipage: bool,
) -> dict[str, Any]:
    import fitz

    rects = []
    for a in page_anchors:
        found = page.search_for(a[:36])
        if not found:
            # Fallback to longest clean alphanumeric phrase in case of PyMuPDF subscript spacing
            phrases = re.findall(r"[A-Za-z][A-Za-z0-9,\-\s]{11,32}[A-Za-z0-9]", a)
            for ph in sorted(phrases, key=len, reverse=True):
                found = page.search_for(ph.strip())
                if found:
                    break
        if found:
            rects.extend(found)

    full_path = out_dir / f"{sub_id}_page_{page_idx + 1:02d}_250dpi.png"
    full_pix = page.get_pixmap(dpi=250)
    full_pix.save(str(full_path))

    crop_path = None
    bbox = None
    crop_too_narrow = False
    if rects:
        pw = float(page.rect.width)
        ph = float(page.rect.height)
        rx0 = min(r.x0 for r in rects)
        rx1 = max(r.x1 for r in rects)
        ry0 = min(r.y0 for r in rects)
        ry1 = max(r.y1 for r in rects)
        if len(page_anchors) >= 2 and (len(rects) < 2 or (ry1 - ry0) < 40.0):
            crop_too_narrow = True
        # Never clip a two-column or full-width line on the left/right edge
        if rx0 < pw * 0.45 and rx1 > pw * 0.55:
            x0, x1 = 0.0, pw
        elif (rx0 + rx1) * 0.5 < pw * 0.5:
            x0, x1 = 0.0, max(rx1 + 35.0, pw * 0.54)
        else:
            x0, x1 = min(rx0 - 35.0, pw * 0.46), pw
        y0 = max(0.0, ry0 - 60.0)
        y1 = min(ph, ry1 + 65.0)
        clip = fitz.Rect(x0, y0, x1, y1)
        crop_name = (
            f"{sub_id}_page_{page_idx + 1:02d}_region_300dpi.png"
            if multipage
            else f"{sub_id}_region_300dpi.png"
        )
        crop_path = out_dir / crop_name
        crop_pix = page.get_pixmap(dpi=300, clip=clip)
        crop_pix.save(str(crop_path))
        bbox = [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]

    primary_png = full_path if (crop_too_narrow or crop_path is None) else crop_path
    return {
        "page_number": page_idx + 1,
        "anchor_hits": len(page_anchors),
        "anchors": list(page_anchors),
        "bbox": bbox,
        "crop_png": str(crop_path) if crop_path else None,
        "full_png": str(full_path),
        "primary_png": str(primary_png),
        "dpi": 250 if primary_png == full_path else 300,
    }


def locate_and_render_pdf_region(
    *,
    pdf_path: Path,
    sub_text: str,
    out_dir: Path,
    sub_id: str,
) -> dict[str, Any]:
    """Locate the PDF page(s) and bounding box matching clean anchors of `sub_text`, and render PNGs."""
    import fitz

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_anchors = _extract_clean_anchors(sub_text)
    if not raw_anchors:
        raise RuntimeError(f"No clean anchor phrases available in {sub_id} to locate PDF page.")

    doc = fitz.open(str(pdf_path))
    page_texts = [re.sub(r"\s+", " ", page.get_text("text")) for page in doc]
    filtered_headers: list[str] = []
    anchors = list(raw_anchors)
    if len(doc) >= 4:
        freq_threshold = max(3, int(len(doc) * 0.4))
        doc_freq = {a: sum(1 for pt in page_texts if a in pt) for a in raw_anchors}
        non_header = [a for a in raw_anchors if doc_freq.get(a, 0) < freq_threshold]
        if non_header:
            filtered_headers = sorted({a for a in raw_anchors if doc_freq.get(a, 0) >= freq_threshold})
            anchors = non_header

    best_page_idx = -1
    best_hits = 0
    matched_by_page: dict[int, list[str]] = {}
    for idx, page_txt in enumerate(page_texts):
        page_anchors = [a for a in anchors if a in page_txt]
        hits = len(page_anchors)
        if hits > 0:
            matched_by_page[idx] = page_anchors
        if hits > best_hits:
            best_hits = hits
            best_page_idx = idx

    if best_page_idx < 0 or best_hits == 0:
        raise RuntimeError(f"Could not locate any anchor phrase from {sub_id} in {pdf_path}.")

    explicit_indices = {
        int(m) - 1
        for m in re.findall(r"---\s*Page\s*(\d+)\s*---", sub_text, re.IGNORECASE)
        if 1 <= int(m) <= len(doc)
    }
    min_neighbor_hits = 1 if best_hits <= 3 else max(3, (best_hits + 2) // 3)
    selected_indices: set[int] = {best_page_idx}
    for step_dir in (-1, 1):
        cur = best_page_idx + step_dir
        while 0 <= cur < len(doc) and abs(cur - best_page_idx) <= 3:
            if cur in explicit_indices or len(matched_by_page.get(cur, [])) >= min_neighbor_hits:
                selected_indices.add(cur)
                cur += step_dir
            else:
                break
    for idx, p_anchors in matched_by_page.items():
        if abs(idx - best_page_idx) <= 3 and (len(p_anchors) >= min_neighbor_hits or idx in explicit_indices):
            selected_indices.add(idx)
    for idx in explicit_indices:
        if abs(idx - best_page_idx) <= 3:
            selected_indices.add(idx)

    ordered_indices = sorted(selected_indices)
    multipage = len(ordered_indices) > 1
    page_regions = [
        _render_single_pdf_page(
            page=doc[p_idx],
            page_idx=p_idx,
            page_anchors=matched_by_page.get(p_idx, []),
            out_dir=out_dir,
            sub_id=sub_id,
            multipage=multipage,
        )
        for p_idx in ordered_indices
    ]
    primary_region = next(
        (pr for pr in page_regions if pr["page_number"] == best_page_idx + 1),
        page_regions[0],
    )

    return {
        "pdf_path": str(pdf_path),
        "page_number": primary_region["page_number"],
        "anchor_hits": primary_region["anchor_hits"],
        "bbox": primary_region["bbox"],
        "crop_png": primary_region["crop_png"],
        "full_png": primary_region["full_png"],
        "primary_png": primary_region["primary_png"],
        "dpi": primary_region["dpi"],
        "is_multipage": multipage,
        "page_numbers": [pr["page_number"] for pr in page_regions],
        "page_regions": page_regions,
        "filtered_headers": filtered_headers,
    }


def _build_vision_prompt(
    anchor_start: str = "",
    anchor_end: str = "",
    *,
    page_number: int | None = None,
    total_pages: int | None = None,
    context_brief: str = "",
    target_text: str = "",
) -> str:
    page_note = (
        f"（当前为跨页目标句的第 {page_number} 页，共 {total_pages} 页，请只输出本页中可见的目标句部分）"
        if page_number is not None and total_pages and total_pages > 1
        else ""
    )
    scope = (
        f"请重点识别图片中从 “{anchor_start}” 到 “{anchor_end}” 的局部区域。{page_note}"
        if anchor_start and anchor_end
        else (
            f"请重点识别包含 “{anchor_start}” 的局部区域。{page_note}"
            if anchor_start
            else f"请识别图片中的目标正文区域。{page_note}"
        )
    )
    target_instruction = (
        "以下内容仅用于定位目标，不可直接照抄；必须以图片为准。\n"
        f"目标句子/公式：\n{target_text.strip()}\n"
        "前后句只用于理解语境。只输出目标句子/公式的英文原文及中文翻译，不要输出或重译前后上下文。\n"
        if target_text and target_text.strip()
        else ""
    )
    ctx_block = f"\n{context_brief.strip()}\n" if (context_brief and context_brief.strip()) else ""
    return (
        "请仔细查看附带的 PDF 页面图片。\n"
        "1. 如果未收到图片或图片无法读取，请只回复 `NO_IMAGE_RECEIVED` 并说明原因。\n"
        "2. 如果目标区域存在无法辨认的字符、数字或公式，请明确指出，绝不得猜测、编造或按常识补全不可见内容。\n"
        f"3. {scope}\n"
        f"{target_instruction}"
        f"{ctx_block}"
        "4. 请严格按以下两个标记分段输出，不要添加额外寒暄：\n"
        "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\n"
        "（此处只输出图片中目标句子/公式的英文原文）\n"
        "<<<VISUAL_TRANSLATION_ZH>>>\n"
        "（此处只输出目标句子/公式的准确简体中文翻译）\n"
    )


def strip_vision_markers(text: str) -> str:
    """Remove leaked vision end markers and trailing non-translation editorial notes."""
    cleaned = re.split(r"<<<VISUAL_TRANSLATION_ZH_END>>+", text, maxsplit=1)[0]
    cleaned = re.sub(
        r"^\s*<<<VISUAL_(?:SOURCE_TRANSCRIPTION|TRANSLATION_ZH)(?:_END)?>>+\s*$",
        "",
        cleaned,
        flags=re.MULTILINE,
    )
    cleaned = re.sub(r"^\s*>>>\s*$", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(
        r"\n+(?:---+\s*\n+)?(?:注：|补充（非译文内容）：|说明：|（说明：).*$",
        "",
        cleaned,
        flags=re.DOTALL,
    ).strip()
    return cleaned


def _parse_vision_sections(text: str) -> tuple[str, str]:
    src_m = re.search(r"<<<VISUAL_SOURCE_TRANSCRIPTION>>+", text)
    if not src_m:
        return "", ""
    after_src = text[src_m.end():]
    zh_m = re.search(r"<<<VISUAL_TRANSLATION_ZH>>+", after_src)
    if not zh_m:
        return "", ""
    src_part = after_src[:zh_m.start()]
    zh_part = after_src[zh_m.end():]
    src_part = re.split(r"<<<VISUAL_SOURCE_TRANSCRIPTION_END>>+", src_part, maxsplit=1)[0]
    zh_part = strip_vision_markers(zh_part)
    zh_part = re.split(r"\n+【(?:图像辨识说明|视觉辨识说明|备注)[^】]*】", zh_part, maxsplit=1)[0].strip()
    return src_part.strip(), zh_part


def _classify_cli_failure(returncode: int | None, timeout_hit: bool, errors: list, text: str, stderr_text: str) -> str:
    if timeout_hit:
        return "TIMEOUT"
    joined = f"{errors} {text} {stderr_text}".lower()
    if "no_image_received" in joined or "不支持图像" in joined or "does not support image" in joined:
        return "IMAGE_REJECTED"
    if "429" in joined or "rate limit" in joined:
        return "RATE_LIMIT_429"
    if "503" in joined or "capacity" in joined or "overloaded" in joined:
        return "SERVICE_503"
    if "econnreset" in joined or "etimedout" in joined or "network" in joined or "fetch failed" in joined:
        return "NETWORK_ERROR"
    if "source_unreadable" in joined:
        return "SOURCE_UNREADABLE"
    if returncode not in (0, None):
        return "IMAGE_TRANSPORT_FAILURE"
    return "LOW_QUALITY_OR_FORMAT"


def invoke_vision_model(
    *,
    model_id: str,
    png_path: Path,
    project_root: Path,
    out_dir: Path,
    sub_id: str,
    prompt: str,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Invoke `opencode.exe` directly with `--file <png>` and `stdin=subprocess.DEVNULL`."""
    exe = resolve_opencode_exe()
    provider_id, _, qualified = _vision_registry_identity(model_id)
    if provider_id is None:
        raise ValueError("Vision model ID must be provider-qualified.")
    from scripts.opencode_cli_runner import (
        TRANSLATOR_AGENT_ID,
        _validate_worker_agent,
        cli_model_id,
    )
    from scripts.opencode_model_router import load_runtime_model_routes

    _snapshot, _policy, role_routes = load_runtime_model_routes(project_root)
    authorized_ids = (
        item["model_id"] for item in role_routes.get("translator", [])
    )
    qualified = cli_model_id(qualified, authorized_ids)

    agent_path = Path(project_root) / ".opencode" / "agents" / f"{TRANSLATOR_AGENT_ID}.md"
    use_agent = agent_path.is_file()
    if use_agent:
        _validate_worker_agent(agent_path, agent_id=TRANSLATOR_AGENT_ID)

    cmd = [
        exe,
        "run",
        "--standalone",
        "--format",
        "json",
    ]
    if use_agent:
        cmd.extend(["--agent", TRANSLATOR_AGENT_ID])
    cmd.extend([
        "--model",
        qualified,
        "--file",
        str(png_path.resolve()),
        prompt,
    ])
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    env.pop("OPENCODE_PERMISSION", None)
    env["PWD"] = str(project_root)
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
        {
            "$schema": "https://opencode.ai/config.json",
            "permissions": [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "external_directory", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "**/translation_context.json", "effect": "allow"},
                {"action": "read", "resource": "translation_context.json", "effect": "allow"},
            ],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

    safe_model_id = re.sub(r"[^A-Za-z0-9._-]+", "_", qualified)
    stdout_path = out_dir / f"{sub_id}.{safe_model_id}.vision.events.jsonl"
    stderr_path = out_dir / f"{sub_id}.{safe_model_id}.vision.stderr.txt"
    t0 = time.monotonic()
    returncode = None
    timeout_hit = False

    with (
        open(stdout_path, "w", encoding="utf-8") as fo,
        open(stderr_path, "w", encoding="utf-8") as fe,
    ):
        proc = subprocess.Popen(
            cmd,
            cwd=str(project_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=fo,
            stderr=fe,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        try:
            returncode = proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timeout_hit = True
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                proc.kill()
            proc.wait(timeout=5)

    elapsed = round(time.monotonic() - t0, 2)
    stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""
    stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""

    texts: list[str] = []
    errors: list[Any] = []
    usage: dict[str, Any] = {}
    session_id = None
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not session_id and ev.get("sessionID"):
            session_id = ev.get("sessionID")
        etype = ev.get("type")
        part = ev.get("part") or {}
        if etype == "text" and isinstance(part, dict) and part.get("text"):
            texts.append(part["text"])
        elif etype == "step_finish" and isinstance(part, dict) and part.get("tokens"):
            usage = part["tokens"]
        elif etype == "error":
            errors.append(ev.get("error") or ev)

    assistant_text = "\n".join(texts).strip()
    return {
        "model_id": model_id,
        "qualified_model": qualified,
        "provider": provider_id,
        "elapsed_s": elapsed,
        "returncode": returncode,
        "timeout_hit": timeout_hit,
        "session_id": session_id,
        "usage": usage,
        "errors": errors,
        "assistant_text": assistant_text,
        "stderr_tail": stderr_text[-1200:],
        "called_at": _now_iso(),
    }


def recover_subchunk_via_pdf_vision(
    *,
    pdf_path: Path,
    sub_id: str,
    sub_text: str,
    out_dir: Path,
    models: list[dict[str, Any]],
    policy: dict[str, Any],
    project_root: Path = ROOT,
    registry_path: Path | None = None,
    max_candidates: int = 4,
    timeout_seconds: int = 120,
    context_brief: str = "",
    failure_out: dict[str, Any] | None = None,
    vision_scope_text: str | None = None,
    vision_target_text: str = "",
    mismatch_locations: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Render the smallest located PDF scope and accept its Chinese vision translation without content validation."""
    if not pdf_path.is_file():
        if isinstance(failure_out, dict):
            failure_out.update({
                "reason": "PDF_MISSING",
                "pdf_path": str(pdf_path),
                "pdf_sha256": None,
                "page_numbers": [],
                "attempts": [],
            })
        return None

    pdf_sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    scope_text = str(vision_scope_text or sub_text).strip() or sub_text
    region = locate_and_render_pdf_region(
        pdf_path=pdf_path, sub_text=scope_text, out_dir=out_dir, sub_id=sub_id
    )
    page_regions = sorted(
        list(region.get("page_regions") or []),
        key=lambda item: int(item.get("page_number") or 0),
    )
    page_numbers = [int(pr.get("page_number") or 0) for pr in page_regions if pr.get("page_number")]
    if not page_numbers and region.get("page_number"):
        page_numbers = [int(region["page_number"])]
    filtered_headers = list(region.get("filtered_headers") or [])
    is_multipage = len(page_regions) > 1
    anchors = _extract_clean_anchors(scope_text, extra_headers=filtered_headers)
    anchor_start = anchors[0] if anchors else ""
    anchor_end = anchors[-1] if len(anchors) > 1 else ""
    prompt = _build_vision_prompt(
        anchor_start, anchor_end, context_brief=context_brief, target_text=vision_target_text
    )

    candidates = select_vision_candidates(
        models=models, policy=policy, role="translator", registry_path=registry_path
    )[:max_candidates]
    if not candidates:
        if isinstance(failure_out, dict):
            failure_out.update({
                "reason": "NO_VISION_MODELS_AVAILABLE",
                "pdf_path": str(pdf_path),
                "pdf_sha256": pdf_sha256,
                "page_numbers": page_numbers,
                "attempts": [],
            })
        return None

    attempts: list[dict[str, Any]] = []
    for cand in candidates:
        mid = cand["model_id"]
        err_cls = "LOW_QUALITY_OR_FORMAT"
        res = {"elapsed_s": 0.0}

        if is_multipage:
            total_pages = len(page_regions)
            has_distinct_full = any(
                pr.get("full_png") and pr.get("primary_png") != pr.get("full_png")
                for pr in page_regions
            )
            last_res: dict[str, Any] = {"elapsed_s": 0.0}
            total_elapsed = 0.0

            page_quality_checks: list[dict[str, Any]] = []
            for use_full_only in ((False, True) if has_distinct_full else (False,)):
                page_src_parts: list[str] = []
                page_zh_parts: list[str] = []
                used_pngs: list[str] = []
                multipage_ok = True

                for idx_pr, pr in enumerate(page_regions):
                    pr_primary = pr.get("primary_png")
                    pr_full = pr.get("full_png")
                    if use_full_only:
                        pr_pngs = [Path(pr_full or pr_primary)] if (pr_full or pr_primary) else []
                    else:
                        pr_pngs = []
                        if pr_primary:
                            pr_pngs.append(Path(pr_primary))
                        if pr_full and Path(pr_full) not in pr_pngs:
                            pr_pngs.append(Path(pr_full))
                    pr_pngs = [p_png for p_png in pr_pngs if p_png.is_file()]
                    if not pr_pngs:
                        err_cls = "MISSING_PAGE_IMAGE"
                        multipage_ok = False
                        break

                    pr_anchors = list(pr.get("anchors") or [])
                    p_start = pr_anchors[0] if pr_anchors else ""
                    p_end = pr_anchors[-1] if len(pr_anchors) > 1 else ""
                    p_prompt = _build_vision_prompt(
                        p_start,
                        p_end,
                        page_number=int(pr.get("page_number") or 0),
                        total_pages=total_pages,
                        context_brief=context_brief,
                        target_text=vision_target_text,
                    )
                    page_selected = None
                    page_fallback = None
                    for p_png in pr_pngs:
                        page_res = invoke_vision_model(
                            model_id=mid,
                            png_path=p_png,
                            project_root=project_root,
                            out_dir=out_dir,
                            sub_id=f"{sub_id}_p{int(pr.get('page_number') or 0):02d}",
                            prompt=p_prompt,
                            timeout_seconds=timeout_seconds,
                        )
                        total_elapsed += float(page_res.get("elapsed_s") or 0.0)
                        p_src, p_zh = _parse_vision_sections(page_res["assistant_text"])
                        if (
                            p_src
                            and p_zh
                            and not _UNREADABLE_MARKER_RE.search(p_src)
                            and not _UNREADABLE_MARKER_RE.search(p_zh)
                        ):
                            ok_page, rsn_page = _check_page_transcription_quality(
                                p_src=p_src,
                                page_anchors=pr_anchors,
                                filtered_headers=filtered_headers,
                                sub_text=scope_text,
                                is_first_page=(idx_pr == 0),
                                is_last_page=(idx_pr == total_pages - 1),
                            )
                            page_quality_checks.append({
                                "page_number": int(pr.get("page_number") or 0),
                                "image_path": str(p_png),
                                "ok": bool(ok_page),
                                "reason": str(rsn_page),
                            })
                            page_candidate = {
                                "source": p_src,
                                "translation": p_zh,
                                "image": str(p_png),
                                "result": page_res,
                            }
                            if page_fallback is None:
                                page_fallback = page_candidate
                            if ok_page:
                                page_selected = page_candidate
                                break
                            # A weak crop result triggers the full-page alternative. If no
                            # candidate is diagnostic-pass, retain the first readable response.
                            continue

                        err_cls = _classify_cli_failure(
                            page_res["returncode"],
                            page_res["timeout_hit"],
                            page_res["errors"],
                            page_res["assistant_text"],
                            page_res["stderr_tail"],
                        )
                        if err_cls in {"IMAGE_REJECTED", "RATE_LIMIT_429", "SERVICE_503", "NETWORK_ERROR"}:
                            break

                    if page_selected is None:
                        page_selected = page_fallback
                    page_passed = page_selected is not None
                    if page_passed:
                        page_src_parts.append(page_selected["source"])
                        page_zh_parts.append(page_selected["translation"])
                        used_pngs.append(page_selected["image"])
                        last_res = page_selected["result"]
                    if not page_passed:
                        multipage_ok = False
                        break

                if not multipage_ok:
                    if err_cls in {"IMAGE_REJECTED", "RATE_LIMIT_429", "SERVICE_503", "NETWORK_ERROR"}:
                        break
                    continue

                if page_src_parts and page_zh_parts:
                    vis_src = "\n\n".join(page_src_parts).strip()
                    vis_zh = "\n\n".join(page_zh_parts).strip()
                    comp_ok, comp_report = verify_vision_transcription_completeness(
                        scope_text,
                        vis_src,
                        page_regions=page_regions,
                        page_src_parts=page_src_parts,
                        filtered_headers=filtered_headers,
                        min_len_ratio=0.50,
                    )
                    # User policy: accept the visual model's Chinese translation without content validation.
                    val_reason = "SKIPPED_BY_USER_REQUEST"
                    res = dict(last_res)
                    res["elapsed_s"] = round(total_elapsed, 2)
                    record_vision_outcome(
                        model_id=mid,
                        provider_id=cand.get("provider_id"),
                        success=True,
                        actual_image_support=True,
                        elapsed_s=res["elapsed_s"],
                        quality_note="VISION_TRANSLATION_ACCEPTED",
                        registry_path=registry_path,
                    )
                    evidence = {
                        "schema_version": 2,
                        "sub_id": sub_id,
                        "recovery_mode": "PDF_VISION_FALLBACK",
                        "pdf_path": str(pdf_path),
                        "pdf_sha256": pdf_sha256,
                        "original_pymupdf_text": sub_text,
                        "original_pymupdf_sha256": _sha256_text(sub_text),
                        "vision_scope_text": scope_text,
                        "vision_target_text": vision_target_text,
                        "mismatch_locations": list(mismatch_locations or []),
                        "visual_source_transcription": vis_src,
                        "visual_source_sha256": _sha256_text(vis_src),
                        "visual_translation_zh": vis_zh,
                        "visual_translation_sha256": _sha256_text(vis_zh),
                        "completeness_check": comp_report,
                        "page_quality_checks": page_quality_checks,
                        "region": region,
                        "used_png": used_pngs[0],
                        "used_pngs": used_pngs,
                        "page_numbers": page_numbers,
                        "provider": last_res.get("provider"),
                        "model_id": mid,
                        "session_id": last_res.get("session_id"),
                        "called_at": last_res.get("called_at"),
                        "elapsed_s": res["elapsed_s"],
                        "usage": last_res.get("usage"),
                        "validator_reason": val_reason,
                        "attempts": attempts + [{"model_id": mid, "status": "ACCEPTED_UNVALIDATED", "elapsed_s": res["elapsed_s"]}],
                    }
                    ev_path = out_dir / f"{sub_id}.vision_recovery.json"
                    ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
                    return evidence

            res = dict(last_res)
            res["elapsed_s"] = round(total_elapsed, 2)
        else:
            primary_png = Path(region["primary_png"])
            png_candidates = [primary_png]
            if region.get("full_png"):
                full_png = Path(region["full_png"])
                if full_png.is_file() and full_png != primary_png:
                    png_candidates.append(full_png)

            selected_visual = None
            fallback_visual = None
            image_quality_checks: list[dict[str, Any]] = []
            for png_path in png_candidates:
                image_res = invoke_vision_model(
                    model_id=mid,
                    png_path=png_path,
                    project_root=project_root,
                    out_dir=out_dir,
                    sub_id=sub_id,
                    prompt=prompt,
                    timeout_seconds=timeout_seconds,
                )
                res = dict(image_res)
                vis_src, vis_zh = _parse_vision_sections(image_res["assistant_text"])
                if (
                    vis_src
                    and vis_zh
                    and not _UNREADABLE_MARKER_RE.search(vis_src)
                    and not _UNREADABLE_MARKER_RE.search(vis_zh)
                ):
                    comp_ok, comp_report = verify_vision_transcription_completeness(
                        scope_text,
                        vis_src,
                        filtered_headers=filtered_headers,
                        min_len_ratio=0.50,
                    )
                    image_quality_checks.append({
                        "image_path": str(png_path),
                        "ok": bool(comp_ok),
                        "reason": str(comp_report.get("reason") or ""),
                    })
                    image_candidate = {
                        "result": dict(image_res),
                        "source": vis_src,
                        "translation": vis_zh,
                        "completeness": comp_report,
                        "image": str(png_path),
                    }
                    if fallback_visual is None:
                        fallback_visual = image_candidate
                    if comp_ok:
                        selected_visual = image_candidate
                        break
                    # A poor crop diagnostic triggers the full-page alternative before fallback.
                    continue

                err_cls = _classify_cli_failure(
                    image_res["returncode"],
                    image_res["timeout_hit"],
                    image_res["errors"],
                    image_res["assistant_text"],
                    image_res["stderr_tail"],
                )
                if err_cls in {"IMAGE_REJECTED", "RATE_LIMIT_429", "SERVICE_503", "NETWORK_ERROR"}:
                    break

            if selected_visual is None:
                selected_visual = fallback_visual
            if selected_visual is not None:
                res = dict(selected_visual["result"])
                vis_src = selected_visual["source"]
                vis_zh = selected_visual["translation"]
                comp_report = selected_visual["completeness"]
                png_path = selected_visual["image"]
                # User policy: accept the visual model's Chinese translation without content validation.
                val_reason = "SKIPPED_BY_USER_REQUEST"
                record_vision_outcome(
                    model_id=mid,
                    provider_id=cand.get("provider_id"),
                    success=True,
                    actual_image_support=True,
                    elapsed_s=res["elapsed_s"],
                    quality_note="VISION_TRANSLATION_ACCEPTED",
                    registry_path=registry_path,
                )
                evidence = {
                    "schema_version": 2,
                    "sub_id": sub_id,
                    "recovery_mode": "PDF_VISION_FALLBACK",
                    "pdf_path": str(pdf_path),
                    "pdf_sha256": pdf_sha256,
                    "original_pymupdf_text": sub_text,
                    "original_pymupdf_sha256": _sha256_text(sub_text),
                    "vision_scope_text": scope_text,
                    "vision_target_text": vision_target_text,
                    "mismatch_locations": list(mismatch_locations or []),
                    "visual_source_transcription": vis_src,
                    "visual_source_sha256": _sha256_text(vis_src),
                    "visual_translation_zh": vis_zh,
                    "visual_translation_sha256": _sha256_text(vis_zh),
                    "completeness_check": comp_report,
                    "image_quality_checks": image_quality_checks,
                    "region": region,
                    "used_png": png_path,
                    "page_numbers": page_numbers,
                    "provider": res.get("provider"),
                    "model_id": mid,
                    "session_id": res.get("session_id"),
                    "called_at": res.get("called_at"),
                    "elapsed_s": res["elapsed_s"],
                    "usage": res.get("usage"),
                    "validator_reason": val_reason,
                    "attempts": attempts + [{
                        "model_id": mid,
                        "status": "ACCEPTED_UNVALIDATED",
                        "elapsed_s": res["elapsed_s"],
                    }],
                }
                ev_path = out_dir / f"{sub_id}.vision_recovery.json"
                ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
                return evidence

        record_vision_outcome(
            model_id=mid,
            provider_id=cand.get("provider_id"),
            success=False,
            actual_image_support=False if err_cls == "IMAGE_REJECTED" else None,
            error_class=err_cls,
            elapsed_s=res["elapsed_s"],
            registry_path=registry_path,
        )
        attempts.append({"model_id": mid, "status": err_cls, "elapsed_s": res["elapsed_s"]})

    if isinstance(failure_out, dict):
        failure_out.update({
            "reason": str(attempts[-1].get("status") if attempts else "VISION_RECOVERY_FAILED"),
            "pdf_path": str(pdf_path),
            "pdf_sha256": pdf_sha256,
            "page_numbers": page_numbers,
            "attempts": attempts,
        })
    return None


def _build_lossless_multipage_composite(
    *,
    page_pngs: list[tuple[int, Path]],
    out_path: Path,
    separator_px: int = 24,
    max_total_height: int = 24000,
) -> tuple[Path | None, str]:
    """Vertically stitch multiple rendered page PNGs at 1:1 native resolution (no downscaling)."""
    if len(page_pngs) < 2:
        return (page_pngs[0][1], "SINGLE_PAGE") if page_pngs else (None, "NO_PAGES")
    try:
        from PIL import Image
    except Exception as exc:
        return None, f"PIL_UNAVAILABLE:{type(exc).__name__}"

    opened: list[Any] = []
    try:
        for _pg, p in page_pngs:
            if not p.is_file():
                return None, f"MISSING_PNG:{p.name}"
            im = Image.open(str(p))
            opened.append(im.convert("RGB"))

        max_w = max(im.width for im in opened)
        total_h = sum(im.height for im in opened) + separator_px * (len(opened) - 1)
        if max_w <= 0 or total_h <= 0:
            return None, "EMPTY_DIMENSIONS"
        if total_h > max_total_height:
            return None, f"COMPOSITE_HEIGHT_EXCEEDED({total_h}>{max_total_height})"

        canvas = Image.new("RGB", (max_w, total_h), (255, 255, 255))
        y = 0
        for idx_im, im in enumerate(opened):
            canvas.paste(im, (0, y))
            y += im.height
            if idx_im < len(opened) - 1:
                divider = Image.new("RGB", (max_w, separator_px), (210, 210, 210))
                canvas.paste(divider, (0, y))
                y += separator_px
        out_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(str(out_path), format="PNG", optimize=False)
        return out_path, "OK"
    except Exception as exc:
        return None, f"COMPOSITE_ERROR:{type(exc).__name__}:{str(exc)[:100]}"
    finally:
        for im in opened:
            try:
                im.close()
            except Exception:
                pass


def _build_provenance_review_prompt(
    *,
    unmatched_tokens: list[str],
    target_sentence: str,
    target_paragraph: str,
    prev_sentence: str = "",
    next_sentence: str = "",
    source_excerpt: str = "",
    page_numbers: list[int] | None = None,
) -> str:
    """Build structured PASS/MODIFY/DISCARD evidence-review prompt for Layer 2 vision LLM."""
    pages_list = list(page_numbers or [])
    pages_label = ", ".join(str(p) for p in pages_list) or "unknown"
    multipage_note = (
        f"（所附图像已按原始分辨率从上到下无损拼接第 {pages_label} 页，请完整核查所有页面后再作决定。）\n"
        if len(pages_list) > 1
        else ""
    )
    return (
        "请仔细查看附带的原始 PDF 页面图像（第 " + pages_label + " 页），并核查译文中的未匹配非汉字片段。\n"
        + multipage_note
        + "注意：PDF 文本提取可能存在断行、上下标缺失、阅读顺序错位或 OCR 错误；请一切以附带 PDF 页面图像中的真实内容为准。\n\n"
        f"1. 未在全文提取文本中精确匹配的片段：{json.dumps(unmatched_tokens, ensure_ascii=False)}\n"
        f"2. 待核查完整译文句子：\n{target_sentence}\n\n"
        f"3. 所在译文段落：\n{target_paragraph}\n\n"
        f"4. 前后句上下文：\n前句：{prev_sentence or '（无）'}\n后句：{next_sentence or '（无）'}\n\n"
        f"5. 对应 PDF 提取参考摘录：\n{(source_excerpt or '')[:1800]}\n\n"
        "请严格作出以下三种决定之一，并仅输出一个 JSON 对象（不要输出额外说明）：\n"
        "- PASS：原始 PDF 页面图像明确支持当前译文表达，保留原译文，revised_text 留空字符串。\n"
        "- MODIFY：原始 PDF 页面图像明确支持另一准确表达，必须返回语义完整、语法通顺的完整修订句子（或完整修订段落）放入 revised_text。\n"
        "- DISCARD：原始 PDF 页面图像中找不到可靠证据支持该信息，必须删除无依据信息并重写完整、通顺的最小语义单元放入 revised_text（若剥离后整句均无依据，可返回空字符串以整体放弃该句）。\n\n"
        "JSON 格式：\n"
        '{"decision":"PASS|MODIFY|DISCARD","evidence_quote":"PDF页面图像中看到的原文依据","reason":"简要判断依据","revised_text":""}'
    )


def _parse_provenance_review_response(assistant_text: str) -> dict[str, Any] | None:
    """Parse and validate structured PASS/MODIFY/DISCARD JSON response from vision model."""
    raw = (assistant_text or "").strip()
    if not raw:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    candidate_json = fenced.group(1) if fenced else raw
    if not candidate_json.startswith("{"):
        brace_m = re.search(r"\{.*\}", candidate_json, re.DOTALL)
        if not brace_m:
            return None
        candidate_json = brace_m.group(0)
    try:
        data = json.loads(candidate_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    decision = str(data.get("decision") or "").strip().upper()
    if decision not in {"PASS", "MODIFY", "DISCARD"}:
        return None
    evidence_quote = str(data.get("evidence_quote") or "").strip()
    reason = str(data.get("reason") or "").strip()
    revised_text = str(data.get("revised_text") or "").strip()
    if decision == "MODIFY" and not revised_text:
        return None
    return {
        "decision": decision,
        "evidence_quote": evidence_quote,
        "reason": reason,
        "revised_text": revised_text,
    }


def review_semantic_unit_via_pdf_vision(
    *,
    pdf_path: Path,
    sub_id: str,
    source_chunk: str,
    unit: Any,
    out_dir: Path,
    models: list[dict[str, Any]],
    policy: dict[str, Any],
    project_root: Path = ROOT,
    registry_path: Path | None = None,
    max_candidates: int = 2,
    timeout_seconds: int = 90,
    max_pages: int = 2,
) -> dict[str, Any]:
    """Reuse PDF region rendering and free vision models to adjudicate an unmatched semantic unit."""
    if not pdf_path.is_file():
        return {
            "decision": "UNVERIFIED",
            "unverified_reason": "PDF_MISSING",
            "evidence_source": "vision_model_reported",
            "page_numbers": [],
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        region = locate_and_render_pdf_region(
            pdf_path=pdf_path,
            sub_text=source_chunk,
            out_dir=out_dir,
            sub_id=sub_id,
        )
    except Exception as exc:
        return {
            "decision": "UNVERIFIED",
            "unverified_reason": f"PAGE_LOCATE_FAILED:{type(exc).__name__}:{str(exc)[:120]}",
            "evidence_source": "vision_model_reported",
            "page_numbers": [],
        }

    all_page_regions = sorted(
        list(region.get("page_regions") or []),
        key=lambda item: int(item.get("page_number") or 0),
    )
    if not all_page_regions:
        return {
            "decision": "UNVERIFIED",
            "unverified_reason": "NO_PAGE_REGIONS_LOCATED",
            "evidence_source": "vision_model_reported",
            "page_numbers": [],
            "uncovered_pages": [],
        }

    eff_max_pages = max(1, max_pages)
    if len(all_page_regions) > eff_max_pages:
        all_nums = [int(pr.get("page_number") or 0) for pr in all_page_regions if pr.get("page_number")]
        uncovered = [int(pr.get("page_number") or 0) for pr in all_page_regions[eff_max_pages:] if pr.get("page_number")]
        return {
            "decision": "UNVERIFIED",
            "unverified_reason": f"TOO_MANY_PAGES_FOR_SINGLE_REVIEW({len(all_page_regions)}>{eff_max_pages})",
            "evidence_source": "vision_model_reported",
            "page_numbers": all_nums,
            "uncovered_pages": uncovered,
        }

    page_regions = all_page_regions
    page_numbers = [int(pr.get("page_number") or 0) for pr in page_regions if pr.get("page_number")]
    page_pngs: list[tuple[int, Path]] = [
        (
            int(pr.get("page_number") or 0),
            Path(str(pr.get("primary_png") or pr.get("full_png") or "")),
        )
        for pr in page_regions
    ]
    missing_pages = [pg for pg, p in page_pngs if not p.is_file()]
    if missing_pages:
        return {
            "decision": "UNVERIFIED",
            "unverified_reason": "RENDERED_PNG_MISSING",
            "evidence_source": "vision_model_reported",
            "page_numbers": page_numbers,
            "uncovered_pages": missing_pages,
        }

    if len(page_pngs) == 1:
        png_path = page_pngs[0][1]
        used_pngs = [str(png_path)]
    else:
        composite_path, comp_reason = _build_lossless_multipage_composite(
            page_pngs=page_pngs,
            out_path=out_dir / f"{sub_id}_multipage_composite.png",
        )
        if composite_path is None:
            return {
                "decision": "UNVERIFIED",
                "unverified_reason": f"MULTIPAGE_COMPOSITE_FAILED:{comp_reason}",
                "evidence_source": "vision_model_reported",
                "page_numbers": page_numbers,
                "uncovered_pages": page_numbers,
            }
        png_path = composite_path
        used_pngs = [str(p) for _, p in page_pngs]

    unmatched_tokens = [f.raw for f in getattr(unit, "unmatched_fragments", [])]
    prompt = _build_provenance_review_prompt(
        unmatched_tokens=unmatched_tokens,
        target_sentence=str(getattr(unit, "target_sentence", "")),
        target_paragraph=str(getattr(unit, "target_paragraph", "")),
        prev_sentence=str(getattr(unit, "prev_sentence", "")),
        next_sentence=str(getattr(unit, "next_sentence", "")),
        source_excerpt=source_chunk,
        page_numbers=page_numbers,
    )

    candidates = select_vision_candidates(
        models=models,
        policy=policy,
        role="translator",
        registry_path=registry_path,
    )[:max(1, max_candidates)]
    if not candidates:
        return {
            "decision": "UNVERIFIED",
            "unverified_reason": "NO_FREE_VISION_CANDIDATES",
            "evidence_source": "vision_model_reported",
            "page_numbers": page_numbers,
        }

    attempts: list[dict[str, Any]] = []
    for cand in candidates:
        mid = cand["model_id"]
        res = invoke_vision_model(
            model_id=mid,
            png_path=png_path,
            project_root=project_root,
            out_dir=out_dir,
            sub_id=sub_id,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
        )
        parsed = _parse_provenance_review_response(res.get("assistant_text", ""))
        if parsed is not None:
            record_vision_outcome(
                model_id=mid,
                provider_id=cand.get("provider_id"),
                success=True,
                actual_image_support=True,
                elapsed_s=res.get("elapsed_s"),
                quality_note=f"PROVENANCE_{parsed['decision']}",
                registry_path=registry_path,
            )
            return {
                **parsed,
                "evidence_source": "vision_model_reported",
                "page_numbers": page_numbers,
                "used_png": str(png_path),
                "used_pngs": used_pngs,
                "model_id": mid,
                "session_id": res.get("session_id"),
                "elapsed_s": res.get("elapsed_s"),
                "attempts": attempts + [{"model_id": mid, "status": parsed["decision"], "elapsed_s": res.get("elapsed_s")}],
            }

        err_cls = _classify_cli_failure(
            res.get("returncode"),
            bool(res.get("timeout_hit")),
            list(res.get("errors") or []),
            str(res.get("assistant_text") or ""),
            str(res.get("stderr_tail") or ""),
        )
        record_vision_outcome(
            model_id=mid,
            provider_id=cand.get("provider_id"),
            success=False,
            actual_image_support=False if err_cls == "IMAGE_REJECTED" else None,
            error_class=err_cls,
            elapsed_s=res.get("elapsed_s"),
            registry_path=registry_path,
        )
        attempts.append({"model_id": mid, "status": err_cls, "elapsed_s": res.get("elapsed_s")})

    return {
        "decision": "UNVERIFIED",
        "unverified_reason": attempts[-1]["status"] if attempts else "VISION_REVIEW_FAILED",
        "evidence_source": "vision_model_reported",
        "page_numbers": page_numbers,
        "attempts": attempts,
    }


def _build_suspected_span_adjudication_prompt(
    *,
    page_number: int,
    spans: list[dict[str, Any]],
) -> str:
    """Build structured KEEP/EXCLUDE/UNCERTAIN prompt for suspected PDF extraction pollution."""
    items_txt = "\n".join(
        f"- span_id: {sp['span_id']}\n  text: {json.dumps(str(sp['text']), ensure_ascii=False)}"
        for sp in spans
    )
    return (
        f"请仔细查看附带的原始 PDF 页面图像（第 {page_number} 页），并判定以下从 PDF 提取文本中定位到的可疑片段。\n"
        "判定标准：\n"
        "- KEEP：属于论文正文、作者贡献、基金资助、化学式、缩写或有意义的科学内容。\n"
        "- EXCLUDE：属于页面边缘/页脚邮箱碎片、竖列单字母提取乱码、或截断的非正文邮箱行。\n"
        "- UNCERTAIN：视觉图像仍不足以可靠判断。\n\n"
        f"待判定片段：\n{items_txt}\n\n"
        "请严格仅输出一个 JSON 对象（不要输出额外说明）：\n"
        '{"judgments":[{"span_id":"...","decision":"KEEP|EXCLUDE|UNCERTAIN","page":'
        + str(page_number)
        + ',"evidence":"图像中看到的内容","reason":"简要判断依据"}]}'
    )


def _parse_suspected_span_adjudication_response(assistant_text: str) -> list[dict[str, Any]] | None:
    raw = (assistant_text or "").strip()
    if not raw:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    candidate_json = fenced.group(1) if fenced else raw
    if not candidate_json.startswith("{"):
        brace_m = re.search(r"\{.*\}", candidate_json, re.DOTALL)
        if not brace_m:
            return None
        candidate_json = brace_m.group(0)
    try:
        data = json.loads(candidate_json)
    except json.JSONDecodeError:
        return None
    judgments = data.get("judgments") if isinstance(data, dict) else None
    if not isinstance(judgments, list) or not judgments:
        return None
    parsed: list[dict[str, Any]] = []
    for item in judgments:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("span_id") or "").strip()
        dec = str(item.get("decision") or "").strip().upper()
        if not sid or dec not in {"KEEP", "EXCLUDE", "UNCERTAIN"}:
            continue
        parsed.append({
            "span_id": sid,
            "decision": dec,
            "page": item.get("page"),
            "evidence": str(item.get("evidence") or "").strip(),
            "reason": str(item.get("reason") or "").strip(),
        })
    return parsed or None


def adjudicate_pdf_page_suspected_spans(
    *,
    pdf_path: Path,
    suspected_spans: list[dict[str, Any]],
    out_dir: Path,
    models: list[dict[str, Any]],
    policy: dict[str, Any],
    project_root: Path = ROOT,
    registry_path: Path | None = None,
    max_candidates: int = 2,
    timeout_seconds: int = 90,
) -> dict[str, Any]:
    """Render target PDF page(s) and ask a vision LLM to adjudicate suspected tail/margin pollution."""
    if not pdf_path.is_file() or not suspected_spans:
        return {"judgments": [], "status": "SKIPPED_NO_PDF_OR_SPANS"}

    out_dir.mkdir(parents=True, exist_ok=True)
    by_page: dict[int, list[dict[str, Any]]] = {}
    for sp in suspected_spans:
        pg = int(sp.get("page_number") or 0)
        if pg >= 1:
            by_page.setdefault(pg, []).append(sp)

    candidates = select_vision_candidates(
        models=models,
        policy=policy,
        role="translator",
        registry_path=registry_path,
    )[:max(1, max_candidates)]

    import fitz

    all_judgments: list[dict[str, Any]] = []
    rendered_pages: dict[int, str] = {}
    doc = fitz.open(str(pdf_path))
    try:
        for pg, spans in sorted(by_page.items()):
            png_path: Path | None = None
            if 1 <= pg <= len(doc):
                render_info = _render_single_pdf_page(
                    page=doc[pg - 1],
                    page_idx=pg - 1,
                    page_anchors=[],
                    out_dir=out_dir,
                    sub_id=f"pdf_span_p{pg}",
                    multipage=False,
                )
                cand_png = str(render_info.get("full_png") or render_info.get("primary_png") or "").strip()
                if cand_png:
                    png_path = Path(cand_png)
                    if png_path.is_file():
                        rendered_pages[pg] = str(png_path)
            if png_path is None or not png_path.is_file() or not candidates:
                for sp in spans:
                    all_judgments.append({
                        "span_id": sp["span_id"],
                        "decision": "UNCERTAIN",
                        "page": pg,
                        "rendered_png": str(png_path) if png_path else "",
                        "evidence": "",
                        "reason": "RENDER_OR_CANDIDATE_UNAVAILABLE",
                    })
                continue

            prompt = _build_suspected_span_adjudication_prompt(page_number=pg, spans=spans)
            page_parsed: list[dict[str, Any]] | None = None
            used_model = None
            for cand in candidates:
                mid = cand["model_id"]
                res = invoke_vision_model(
                    model_id=mid,
                    png_path=png_path,
                    project_root=project_root,
                    out_dir=out_dir,
                    sub_id=f"pdf_span_p{pg}",
                    prompt=prompt,
                    timeout_seconds=timeout_seconds,
                )
                parsed = _parse_suspected_span_adjudication_response(res.get("assistant_text", ""))
                if parsed is not None:
                    record_vision_outcome(
                        model_id=mid,
                        provider_id=cand.get("provider_id"),
                        success=True,
                        actual_image_support=True,
                        elapsed_s=res.get("elapsed_s"),
                        quality_note="PDF_SPAN_ADJUDICATION",
                        registry_path=registry_path,
                    )
                    page_parsed = parsed
                    used_model = mid
                    break
                err_cls = _classify_cli_failure(
                    res.get("returncode"),
                    bool(res.get("timeout_hit")),
                    list(res.get("errors") or []),
                    str(res.get("assistant_text") or ""),
                    str(res.get("stderr_tail") or ""),
                )
                record_vision_outcome(
                    model_id=mid,
                    provider_id=cand.get("provider_id"),
                    success=False,
                    actual_image_support=False if err_cls == "IMAGE_REJECTED" else None,
                    error_class=err_cls,
                    elapsed_s=res.get("elapsed_s"),
                    registry_path=registry_path,
                )

            if page_parsed is None:
                for sp in spans:
                    all_judgments.append({
                        "span_id": sp["span_id"],
                        "decision": "UNCERTAIN",
                        "page": pg,
                        "rendered_png": str(png_path),
                        "evidence": "",
                        "reason": "VISION_ADJUDICATION_FAILED",
                    })
            else:
                parsed_map = {item["span_id"]: item for item in page_parsed}
                for sp in spans:
                    item = parsed_map.get(sp["span_id"])
                    if item:
                        all_judgments.append({**item, "page": pg, "rendered_png": str(png_path), "model_id": used_model})
                    else:
                        all_judgments.append({
                            "span_id": sp["span_id"],
                            "decision": "UNCERTAIN",
                            "page": pg,
                            "rendered_png": str(png_path),
                            "evidence": "",
                            "reason": "SPAN_OMITTED_BY_VISION_MODEL",
                        })
    finally:
        doc.close()

    return {"judgments": all_judgments, "rendered_pages": rendered_pages, "status": "COMPLETED"}
