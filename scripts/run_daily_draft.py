r"""End-to-End Daily Multi-Article Draft Automation Script (v3.1 Upgraded)
Chains:
  Step 1: UCB Secondary Slot Optimization (Slot 1 Locked as Literature Review)
          + Stage 1 Ultra-Recent Hybrid Subscription (WebVPN) / OA Literature Discovery
  Step 2: Stage 2 PyMuPDF 250-DPI Deconstruction (Prose-Masking Crop + Bold-Span Subpanel Detection)
  Step 3: Standardized Cover Generation (900x383 / 500x500) + Immutable Naming CDN Upload
  Step 4: Stage 3 Grounded Translation & UCB Secondary Drafting + Self-Healing 3-Gate Grounding Assertions
  Step 5: Triple Deduplication Barrier (Zero Reuse of Historical or Earlier-Today Content)
  Step 6: Native WeChat Multi-Article Draft Box Ingestion + Ledger Micro-Tag Recording

Internal per-account pipeline component. The supported dual-account entry point is `scripts/run_autonomous.py`; this module is not registered with an external scheduler.
"""
from __future__ import annotations
import inspect
import re
import sys
import os
import argparse
import hashlib
import json
from pathlib import Path
from datetime import datetime
from typing import Optional

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding="utf-8")

from scripts.topic_rotator import select_daily_bundle
from scripts.render_wechat import render
from scripts.multi_draft_builder import build_multi_article_draft
from scripts.worker_orchestrator import (
    HAS_OPENCODE,
    orchestrate_daily_bundle,
    orchestrate_editor_review,
    orchestrate_writers_and_translation,
)
from scripts.literature_harvester import LiteratureHarvester, is_whitelisted_journal
from scripts.literature_pdf_extractor import EXTRACTOR_VERSION, LiteraturePdfExtractor
from scripts.editorial_cover_renderer import split_article_title_for_cover
from scripts.literature_typesetter import (
    EDITORIAL_COVER_STYLE_VERSION,
    account_short_key,
    make_head_cover,
    make_sub_cover,
    stage_and_upload_account_assets,
    upload_cover_assets,
    verify_grounding_assertions,
    synthesize_pure_zh_headline,
    truncate_wechat_title,
)
from scripts.dedup_checker import (
    check_batch_content_duplicates,
    check_duplicate,
    check_upstream_candidate_duplicate,
    get_active_reserved_dois,
    load_ledger,
    release_candidate_reservations,
    renew_candidate_reservations,
    reserve_bundle_candidates,
)
from scripts.delivery_safety import DeliverySafetyError, build_delivery_fingerprint
from scripts.pipeline_resume import PipelineRunStore, ResumeError, file_sha256, resolve_run_dir

PIPELINE_FEATURES_PATH = Path(__file__).resolve().parent.parent / "config" / "pipeline_features.json"


def _call_upstream_dedup(
    candidate: dict,
    account_name: str,
    *,
    batch_candidates: Optional[list[dict]] = None,
    run_id: Optional[str] = None,
):
    """Call check_upstream_candidate_duplicate while staying compatible with legacy mock signatures."""
    kwargs: dict = {}
    try:
        params = inspect.signature(check_upstream_candidate_duplicate).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if batch_candidates is not None and (has_varkw or "batch_candidates" in params):
            kwargs["batch_candidates"] = batch_candidates
        if run_id is not None and (has_varkw or "run_id" in params):
            kwargs["run_id"] = run_id
    except (ValueError, TypeError):
        pass
    return check_upstream_candidate_duplicate(candidate, account_name, **kwargs)


def load_account_pipeline_features(
    account_name: str,
    config_path: Path | None = None,
) -> dict[str, bool]:
    """Load per-account scheduling/context feature flags, safely defaulting all flags to False."""
    defaults = {
        "context_translation_enabled": False,
        "dual_channel_enabled": False,
    }
    target = Path(config_path) if config_path is not None else PIPELINE_FEATURES_PATH
    if not target.is_file():
        return dict(defaults)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return dict(defaults)
    if not isinstance(payload, dict):
        return dict(defaults)
    cfg_defaults = payload.get("defaults") if isinstance(payload.get("defaults"), dict) else {}
    accounts_map = payload.get("accounts") if isinstance(payload.get("accounts"), dict) else {}
    acc_cfg = accounts_map.get(account_name) if isinstance(accounts_map.get(account_name), dict) else {}
    return {
        "context_translation_enabled": bool(
            acc_cfg.get("context_translation_enabled", cfg_defaults.get("context_translation_enabled", False))
        ),
        "dual_channel_enabled": bool(
            acc_cfg.get("dual_channel_enabled", cfg_defaults.get("dual_channel_enabled", False))
        ),
    }


def slugify(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", text.strip()).strip("_")


def count_chinese_chars(text: str) -> int:
    """Counts Chinese characters (CJK Unified Ideographs)."""
    return len(re.findall(r"[\u4e00-\u9fff]", text))


COLLECTION_PILLAR_IDS = {
    "scientific_agents",
    "computational_chemistry",
    "multiscale_simulation",
    "scientific_ml",
    "research_data",
    "literature_manuscript",
    "industrial_rd",
}


_CUSTOM_COLLECTION_PILLAR_RE = re.compile(r"^custom:[a-z0-9_\-]+$", re.IGNORECASE)


def _is_valid_collection_pillar_id(value: str) -> bool:
    return value in COLLECTION_PILLAR_IDS or bool(_CUSTOM_COLLECTION_PILLAR_RE.match(value))


def extract_collection_pillar_id(md_text: str, planned: str | None = None) -> str:
    """Read the hidden machine marker emitted by the writer or an explicit plan."""
    candidate = (planned or "").strip()
    if _is_valid_collection_pillar_id(candidate):
        return candidate
    match = re.search(
        r"<!--\s*COLLECTION_PILLAR_ID:\s*([a-z0-9_:\-]+)\s*-->",
        md_text,
        flags=re.IGNORECASE,
    )
    if match:
        found = match.group(1).strip()
        if found.lower() in COLLECTION_PILLAR_IDS:
            return found.lower()
        if _CUSTOM_COLLECTION_PILLAR_RE.match(found):
            return found
    return "scientific_agents"


_LLM_PREAMBLE_LINE_RE = re.compile(
    r"(?:依据任务要求|根据(?:以上|上述|您的)?任务要求|按照任务要求|我将撰写|为您撰写|下面(?:是|为)完整的\s*Markdown|以下(?:是|为)完整的\s*Markdown|完整的\s*Markdown\s*正文|正文如下\s*[：:]|文章将严格避免与已完成文章)",
    re.I,
)
_LLM_META_H1_RE = re.compile(
    r"^(?:文章生成任务|写作任务|撰写任务|生成任务|完整\s*Markdown\s*正文|Markdown\s*正文|正文|Article\s+Draft|Task\s+Output)$",
    re.I,
)


def strip_llm_article_preamble(md_text: str) -> str:
    """Deterministically strip conversational LLM task-framing preambles before the real article starts.

    Example leaked preamble from free models:
        # 文章生成任务
        依据任务要求，我将撰写一篇关于...的微信专栏文章。
        下面是完整的Markdown正文:
        🏷️ 专栏：【计算实战】
    """
    text = (md_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return text

    # Unwrap outer ```markdown ... ``` fence if the whole response was fenced.
    fence_m = re.match(r"^```(?:markdown|md)?\s*\n(.*?)\n```\s*$", text, flags=re.I | re.S)
    if fence_m:
        text = fence_m.group(1).strip()

    lines = text.split("\n")
    # Preserve any leading COLLECTION_PILLAR_ID comment before stripping preamble.
    preserved_pillar_comments: list[str] = []
    scan_limit = min(len(lines), 18)

    # Strategy 1: If a clear meta transition line ("下面是完整的Markdown正文:") appears near the top,
    # drop everything up through that transition line.
    transition_idx: int | None = None
    for idx in range(scan_limit):
        s = lines[idx].strip()
        if s.startswith("<!--") and "COLLECTION_PILLAR_ID:" in s:
            preserved_pillar_comments.append(lines[idx])
        if re.search(
            r"(?:下面|以下)(?:是|为)?(?:完整的)?\s*Markdown\s*(?:正文|文章)?\s*[：:]?\s*$|^(?:完整文章如下|正文如下)\s*[：:]\s*$",
            s,
            re.I,
        ):
            transition_idx = idx
    if transition_idx is not None and transition_idx + 1 < len(lines):
        rest = "\n".join(lines[transition_idx + 1 :]).lstrip()
        if preserved_pillar_comments and "COLLECTION_PILLAR_ID:" not in rest:
            rest = "\n".join(preserved_pillar_comments) + "\n" + rest
        return rest

    # Strategy 2: If a column tag (`🏷️ 专栏：...`) appears within the first 15 lines AND
    # lines before it contain LLM self-talk/meta H1 (e.g. `# 文章生成任务`, `依据任务要求...`),
    # drop the preamble before the column tag.
    col_idx: int | None = None
    for idx in range(scan_limit):
        s = lines[idx].strip()
        if s.startswith("🏷️") or re.match(r"^专栏\s*[：:]", s):
            col_idx = idx
            break
    if col_idx is not None and col_idx > 0:
        before_block = "\n".join(lines[:col_idx])
        has_chatter = bool(_LLM_PREAMBLE_LINE_RE.search(before_block)) or any(
            ln.strip().startswith("# ") and _LLM_META_H1_RE.match(ln.strip()[2:].strip())
            for ln in lines[:col_idx]
        )
        if has_chatter:
            rest = "\n".join(lines[col_idx:]).lstrip()
            if preserved_pillar_comments and "COLLECTION_PILLAR_ID:" not in rest:
                rest = "\n".join(preserved_pillar_comments) + "\n" + rest
            return rest

    # Strategy 3: Strip leading chatter lines / meta H1 at the very top even without a column tag.
    drop_until = 0
    for idx in range(min(len(lines), 8)):
        s = lines[idx].strip()
        if not s:
            if drop_until > 0:
                drop_until = idx + 1
            continue
        if s.startswith("# ") and _LLM_META_H1_RE.match(s[2:].strip()):
            drop_until = idx + 1
            continue
        if _LLM_PREAMBLE_LINE_RE.search(s):
            drop_until = idx + 1
            continue
        break
    if drop_until > 0 and drop_until < len(lines):
        rest = "\n".join(lines[drop_until:]).lstrip()
        if preserved_pillar_comments and "COLLECTION_PILLAR_ID:" not in rest:
            rest = "\n".join(preserved_pillar_comments) + "\n" + rest
        return rest

    return text


def extract_meta_from_markdown(md_text: str, fallback_title: str) -> tuple[str, str, str]:
    """Extracts title, digest and clean markdown body."""
    cleaned_md = strip_llm_article_preamble(md_text)
    lines = cleaned_md.strip().split("\n")
    title = fallback_title
    digest = ""
    body_lines = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("# ") and title == fallback_title:
            cand_title = stripped[2:].strip()
            if not _LLM_META_H1_RE.match(cand_title):
                title = cand_title
            continue
        if stripped.startswith("<!--") and "COLLECTION_PILLAR_ID:" in stripped:
            continue
        if stripped.startswith("> ") and not digest:
            # The first blockquote also seeds the WeChat digest, but remains article content.
            digest = stripped[2:].strip()
        body_lines.append(line)

    body_md = "\n".join(body_lines)
    if not digest:
        digest = body_md[:100].replace("#", "").replace("\n", " ").strip()
    title = truncate_wechat_title(title, 58)
    if len(title) < 4 or _LLM_META_H1_RE.match(title):
        title = truncate_wechat_title(fallback_title, 58)
    return title, digest[:120], body_md


def resolve_stage1_paper(
    account_name: str,
    preferred_domain_tag: Optional[str] = None,
    force_fresh_harvest: bool = True,
    *,
    run_id: str | None = None,
    extra_excluded_dois: set[str] | None = None,
) -> tuple[str, Path, dict]:
    """Resolves or harvests a brand-new Stage 1 research paper (Subscription via WebVPN or OA)
    sorted by publication_date:desc and strictly absent from history_ledger.json and active reservations.
    """
    harvester = LiteratureHarvester()
    reserved_dois = get_active_reserved_dois(exclude_run_id=run_id)
    combined_extra = set(reserved_dois) | {str(d).strip().lower() for d in (extra_excluded_dois or set()) if str(d).strip()}
    if combined_extra:
        orig_get_excluded = harvester.get_excluded_dois

        def _excluded_with_reservations() -> set[str]:
            ex = set(orig_get_excluded())
            for d in combined_extra:
                ex.add(d)
                ex.add(harvester.safe_doi_slug(d).lower())
            return ex

        harvester.get_excluded_dois = _excluded_with_reservations  # type: ignore[method-assign]

    # Priority intake: check Artificial_PDF/<chenghe|guoke> for newest unpublished PDF first.
    try:
        try:
            from scripts.artificial_pdf import resolve_artificial_pdf_paper
        except ImportError:
            from artificial_pdf import resolve_artificial_pdf_paper
        artificial_pick = resolve_artificial_pdf_paper(
            account_name,
            excluded_dois=set(harvester.get_excluded_dois()) | combined_extra,
            metadata_fetcher=getattr(harvester, "_fetch_doi_metadata", None),
            cache_dir=getattr(harvester, "cache_dir", Path("data/literature_cache")),
        )
        if artificial_pick is not None:
            return artificial_pick
    except Exception as exc:
        print(f"  [ArtificialPDF] Priority intake error (falling back to normal harvester): {exc}")

    rec = harvester.discover_and_download_fresh_paper(
        account_key=account_name,
        preferred_domain_tag=preferred_domain_tag,
        min_figures=3,
    )
    doi = rec["doi"]
    paper_dir = Path(rec.get("folder") or (Path("data/literature_cache") / slugify(doi)))
    return doi, paper_dir, rec


def _write_run_json(path: Path, payload) -> None:
    """Atomically persist a JSON checkpoint artifact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, default=str)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _load_run_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ResumeError(f"Run artifact is missing or unreadable: {path}") from exc
    if not isinstance(payload, dict):
        raise ResumeError(f"Run artifact must be a JSON object: {path}")
    return payload


def _bundle_artifacts(bundle: dict) -> list[Path]:
    paths: list[Path] = []
    for figure in bundle.get("figures", []):
        value = figure.get("local_path")
        if value:
            path = Path(value)
            if not path.is_absolute():
                path = (Path.cwd() / path).resolve()
            paths.append(path)
    return list(dict.fromkeys(paths))


def _run_daily_pipeline_impl(
    account_name: str,
    use_workers: bool,
    update_appmsgid: Optional[str | int],
    force_fresh_harvest: bool,
    run_store: PipelineRunStore,
    skip_collections: bool = False,
    use_api_draft: bool = False,
    allow_draft_update: bool = False,
):
    if update_appmsgid is not None and not allow_draft_update:
        raise DeliverySafetyError(
            f"Normal draft pipeline blocks in-place draft update (appmsgid={update_appmsgid}). "
            "Only an explicit independent update task (--allow-draft-update) may use sub=update."
        )
    run_dir = run_store.run_dir
    run_meta = run_store.manifest().get("metadata", {})
    today_str = run_meta.get("run_date") or datetime.now().strftime("%Y-%m-%d")
    date_compact = run_meta.get("date_compact") or today_str.replace("-", "")
    features = load_account_pipeline_features(account_name)
    print(f"\n========================================================")
    print(f"  STARTING RESUMABLE WECHAT PIPELINE [{today_str}]")
    print(f"  Run ID: {run_store.run_id}")
    print(f"  Target Account: {account_name}")
    print(
        f"  Features: context_translation={features['context_translation_enabled']}, "
        f"dual_channel={features['dual_channel_enabled']}"
    )
    print(f"========================================================\n")

    lease_file = run_dir / ".run-lease.json"

    def _reserve_or_resolve_stage3(
        cand_bundle: list[dict],
        slot1_doi: str,
        slot1_dir: Path,
        slot1_meta: dict,
        *,
        allow_slot1_reacquire: bool = True,
    ) -> tuple[list[dict], str, Path, dict]:
        working_bundle = [dict(item) for item in cand_bundle]
        cur_doi = slot1_doi
        cur_dir = slot1_dir
        cur_meta = slot1_meta
        excluded_topics_res = {str(item.get("topic_name") or "") for item in working_bundle if item.get("topic_name")}
        excluded_slot1_dois: set[str] = set()
        for _attempt in range(5):
            reserve_payload = [dict(item) for item in working_bundle]
            if reserve_payload and cur_doi:
                reserve_payload[0]["doi"] = cur_doi
            ok, conflicts = reserve_bundle_candidates(
                reserve_payload,
                account_name,
                run_store.run_id,
                lease_path=lease_file,
            )
            if ok:
                return working_bundle, cur_doi, cur_dir, cur_meta
            conflicting_slots = {int(c.get("slot") or 0) for c in conflicts}
            if 1 in conflicting_slots:
                if not allow_slot1_reacquire:
                    raise RuntimeError(
                        f"NO_UNIQUE_CONTENT: Saved Slot 1 DOI '{cur_doi}' conflicts with global history/reservation: "
                        f"{conflicts[0].get('reason')}"
                    )
                if cur_doi:
                    excluded_slot1_dois.add(cur_doi.lower())
                pref_dom = working_bundle[0].get("domain_tag") if working_bundle else None
                try:
                    cur_doi, cur_dir, cur_meta = resolve_stage1_paper(
                        account_name,
                        preferred_domain_tag=pref_dom,
                        force_fresh_harvest=force_fresh_harvest,
                        run_id=run_store.run_id,
                        extra_excluded_dois=excluded_slot1_dois,
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"NO_UNIQUE_CONTENT: No unique non-conflicting Stage 1 paper remains: {exc}"
                    ) from exc
            for s_idx in sorted(s for s in conflicting_slots if s in (2, 3, 4)):
                replacement = _select_candidate_for_slot(
                    s_idx,
                    account_name,
                    excluded_topics_res,
                    batch_candidates=[b for i_b, b in enumerate(working_bundle) if i_b != s_idx - 1],
                    run_id=run_store.run_id,
                )
                working_bundle[s_idx - 1] = replacement
                if replacement.get("topic_name"):
                    excluded_topics_res.add(str(replacement["topic_name"]))
        raise RuntimeError(
            f"NO_UNIQUE_CONTENT: Candidate reservation failed after conflict resolution ({conflicts[0].get('reason') if conflicts else 'unknown'})"
        )

    # Stage 3/8 (overall): topic selection and authentic paper acquisition.
    print(f"[阶段 3/8] 文章任务生成 | 当前账号: {account_name} | 目标文章数: 4 篇")
    source_signature = run_store.signature({
        "contract": "source-acquisition-v2", "account": account_name,
        "fresh_harvest": force_fresh_harvest,
    })
    plan_path = run_dir / "bundle_plan.json"
    source_context_path = run_dir / "source_context.json"
    source_context = None

    if run_store.can_reuse_stage("SOURCE_ACQUISITION", source_signature):
        source_context = _load_run_json(source_context_path)
        _reserve_or_resolve_stage3(
            source_context.get("bundle_plan", []),
            str(source_context.get("doi") or ""),
            Path(source_context["paper_dir"]),
            source_context.get("paper_meta", {}),
            allow_slot1_reacquire=False,
        )
        print("  [Resume] Reusing verified source-acquisition checkpoint.")
    else:
        run_store.start_stage("SOURCE_ACQUISITION", source_signature, {"account": account_name})
        if source_context_path.is_file():
            candidate = _load_run_json(source_context_path)
            candidate_pdf_value = candidate.get("pdf_path")
            expected_pdf_sha = candidate.get("pdf_sha256")
            if not candidate_pdf_value or not expected_pdf_sha:
                raise ResumeError("Saved source context lacks a PDF path or SHA-256; do not silently reacquire a different paper.")
            candidate_pdf = Path(candidate_pdf_value)
            if not candidate_pdf.is_file():
                raise ResumeError(f"Saved source PDF is missing: {candidate_pdf}. Repair that exact source or start a new run.")
            if file_sha256(candidate_pdf) != expected_pdf_sha:
                raise ResumeError("Saved source PDF hash changed after acquisition; start a new run to avoid silently switching papers.")
            saved_plan = candidate.get("bundle_plan")
            if not isinstance(saved_plan, list) or len(saved_plan) != 4:
                raise ResumeError("Saved source context does not contain the original four-slot topic plan.")
            if plan_path.is_file():
                persisted_plan = json.loads(plan_path.read_text(encoding="utf-8"))
                if persisted_plan != saved_plan:
                    persisted_plan = _reconcile_or_repair_bundle_plan(
                        run_dir=run_dir,
                        run_id=run_store.run_id,
                        account_name=account_name,
                        plan_path=plan_path,
                        saved_plan=saved_plan,
                        persisted_plan=persisted_plan,
                    )
            else:
                _write_run_json(plan_path, saved_plan)
            source_context = candidate
            _reserve_or_resolve_stage3(
                source_context.get("bundle_plan", []),
                str(source_context.get("doi") or ""),
                Path(source_context["paper_dir"]),
                source_context.get("paper_meta", {}),
                allow_slot1_reacquire=False,
            )
            print("  [Resume] Recovered source artifact saved before prior process stopped.")

        if source_context is None:
            if plan_path.is_file():
                bundle_plan = json.loads(plan_path.read_text(encoding="utf-8"))
                if not isinstance(bundle_plan, list) or len(bundle_plan) != 4:
                    raise ResumeError(f"Saved topic plan is invalid: {plan_path}")
                print("  [Resume] Retaining the previously selected topic bundle.")
            else:
                bundle_plan = select_daily_bundle(k_sub=3, account_key=account_name)
                if len(bundle_plan) != 4:
                    raise RuntimeError(
                        f"NO_UNIQUE_CONTENT: Topic selector returned {len(bundle_plan)} slots; exactly four are required."
                    )
                # Enrich secondary slots (Slots 2-4) with real source candidates when available,
                # and enforce upstream uniqueness before confirming bundle_plan
                rss_cache: dict = {}
                used_topics_up = {str(bundle_plan[0].get("topic_name") or "")}
                for s_idx in (2, 3, 4):
                    cand_s = _enrich_secondary_slot_with_source(
                        bundle_plan[s_idx - 1],
                        account_name,
                        batch_candidates=bundle_plan[: s_idx - 1],
                        rss_cache=rss_cache,
                        run_id=run_store.run_id,
                    )
                    bundle_plan[s_idx - 1] = cand_s
                    is_dup_up, _, _ = _call_upstream_dedup(
                        cand_s, account_name, batch_candidates=bundle_plan[: s_idx - 1], run_id=run_store.run_id
                    )
                    if is_dup_up:
                        bundle_plan[s_idx - 1] = _select_candidate_for_slot(
                            s_idx,
                            account_name,
                            used_topics_up,
                            batch_candidates=[b for i_b, b in enumerate(bundle_plan) if i_b != s_idx - 1],
                            rss_cache=rss_cache,
                            run_id=run_store.run_id,
                        )
                    used_topics_up.add(str(bundle_plan[s_idx - 1].get("topic_name") or ""))
            pref_domain = bundle_plan[0].get("domain_tag") if bundle_plan else None
            doi, paper_dir, paper_meta = resolve_stage1_paper(
                account_name, preferred_domain_tag=pref_domain,
                force_fresh_harvest=force_fresh_harvest,
                run_id=run_store.run_id,
            )
            bundle_plan, doi, paper_dir, paper_meta = _reserve_or_resolve_stage3(
                bundle_plan, doi, paper_dir, paper_meta, allow_slot1_reacquire=True,
            )
            _write_run_json(plan_path, bundle_plan)
            pdf_path = paper_dir / "paper.pdf"
            if not pdf_path.is_file() or pdf_path.read_bytes()[:5] != b"%PDF-":
                raise RuntimeError(f"[Stage 1 Error] Missing or invalid PDF header at {pdf_path}")
            source_context = {
                "account_key": account_name, "doi": doi,
                "paper_dir": str(paper_dir.resolve()), "pdf_path": str(pdf_path.resolve()),
                "pdf_sha256": file_sha256(pdf_path), "paper_meta": paper_meta,
                "bundle_plan": bundle_plan,
            }
            _write_run_json(source_context_path, source_context)
        else:
            bundle_plan = source_context.get("bundle_plan", [])
            if len(bundle_plan) != 4:
                raise ResumeError("Recovered source context does not contain four planned slots.")

        pdf_path = Path(source_context["pdf_path"])
        if not pdf_path.is_file() or pdf_path.read_bytes()[:5] != b"%PDF-":
            raise ResumeError(f"Saved source PDF is no longer valid: {pdf_path}")
        run_store.complete_stage(
            "SOURCE_ACQUISITION", source_signature, [source_context_path, plan_path, pdf_path],
            {"doi": source_context["doi"], "pdf_path": str(pdf_path),
             "pdf_sha256": source_context["pdf_sha256"],
             "download_channel": source_context["paper_meta"].get("download_channel", "unknown")},
        )

    pdf_path = Path(source_context["pdf_path"])
    doi = source_context["doi"]
    paper_dir = Path(source_context["paper_dir"])
    paper_meta = source_context["paper_meta"]
    bundle_plan = source_context["bundle_plan"]
    if file_sha256(pdf_path) != source_context.get("pdf_sha256"):
        raise ResumeError("Acquired PDF no longer matches the source checkpoint.")
    print(f"[阶段 3/8] 文章任务生成 -> 成功 | 当前账号: {account_name} | 文章数: {len(bundle_plan)} 篇 | DOI: {doi}")

    # Stage 4/8 (overall): deterministic PDF extraction and local cover asset generation.
    print(f"\n[阶段 4/8] PDF 和图片素材处理 | 当前账号: {account_name} | 处理文章数: {len(bundle_plan)} 篇")
    versioned_extracted_dir = paper_dir / f"pdf_extracted_v{EXTRACTOR_VERSION}"
    legacy_extracted_dir = paper_dir / "pdf_extracted"
    extraction_manifest_path = run_dir / "pdf_extraction_manifest.json"
    extraction_signature = run_store.signature({
        "contract": "pdf-extraction-v2", "pdf_sha256": source_context["pdf_sha256"],
        "extractor": "LiteraturePdfExtractor", "extractor_version": EXTRACTOR_VERSION, "dpi": 250,
    })

    def _can_reuse_legacy_verified_extraction() -> bool:
        if (versioned_extracted_dir / "full_paper_bundle.json").is_file():
            return False
        if not run_store.can_reuse_stage("PDF_EXTRACTION", extraction_signature):
            return False
        if not extraction_manifest_path.is_file():
            return False
        leg_bundle = legacy_extracted_dir / "full_paper_bundle.json"
        leg_text = legacy_extracted_dir / "full_text_extracted.md"
        if not leg_bundle.is_file() or not leg_text.is_file():
            return False
        try:
            manifest = _load_run_json(extraction_manifest_path)
        except Exception:
            return False
        return (
            manifest.get("input_signature") == extraction_signature
            and manifest.get("pdf_sha256") == source_context.get("pdf_sha256")
            and manifest.get("bundle_sha256") == file_sha256(leg_bundle)
            and manifest.get("full_text_sha256") == file_sha256(leg_text)
        )

    extracted_dir = legacy_extracted_dir if _can_reuse_legacy_verified_extraction() else versioned_extracted_dir
    bundle_json_path = extracted_dir / "full_paper_bundle.json"
    extracted_text_path = extracted_dir / "full_text_extracted.md"
    if (
        run_store.can_reuse_stage("PDF_EXTRACTION", extraction_signature)
        and bundle_json_path.is_file()
        and extracted_text_path.is_file()
    ):
        bundle = _load_run_json(bundle_json_path)
        print(f"  [Resume] Reusing hash-verified PDF extraction ({extracted_dir.name}).")
    else:
        run_store.start_stage("PDF_EXTRACTION", extraction_signature, {"pdf_path": str(pdf_path)})
        extractor = LiteraturePdfExtractor(dpi=250)
        bundle = extractor.extract(
            pdf_path=pdf_path, output_dir=extracted_dir,
            meta={
                "title": paper_meta.get("title", ""), "doi": doi,
                "journal": paper_meta.get("journal", "Nature Communications"),
                "publication_year": paper_meta.get("publication_year", paper_meta.get("year", 2025)),
                "authors": paper_meta.get("authors", []),
                "institutions": paper_meta.get("institutions", []),
                "source_url": f"https://doi.org/{doi}",
            },
        )
        outputs = [bundle_json_path, extracted_text_path, *_bundle_artifacts(bundle)]
        outputs = list(dict.fromkeys(Path(p).resolve() for p in outputs if Path(p).is_file()))
        if not bundle_json_path.is_file() or not extracted_text_path.is_file():
            raise RuntimeError("PDF extractor did not produce the required bundle and full-text artifacts.")
        _write_run_json(extraction_manifest_path, {
            "input_signature": extraction_signature,
            "pdf_sha256": source_context["pdf_sha256"],
            "bundle_sha256": file_sha256(bundle_json_path),
            "full_text_sha256": file_sha256(extracted_text_path),
            "figure_artifacts": [str(p) for p in _bundle_artifacts(bundle)],
        })
        outputs.append(extraction_manifest_path)
        run_store.complete_stage(
            "PDF_EXTRACTION", extraction_signature, outputs,
            {"bundle_path": str(bundle_json_path), "figures": len(bundle.get("figures", [])),
             "words": bundle.get("deconstruction_statistics", {}).get("total_words_extracted", 0)},
        )

    stats = bundle.get("deconstruction_statistics", {})
    print(f"  [PDF 解构完成] {len(bundle.get('figures', []))} 张插图, "
          f"{stats.get('total_words_extracted', 0)} 词 -> {bundle_json_path}")
    for item in bundle_plan:
        item.setdefault("topic_name", str(item.get("pillar_name") or "Research topic") +
                         " — " + str(item.get("domain_tag") or ""))
        item.setdefault("slot_type", item.get("type", "secondary"))
    bundle_plan[0]["paper_dir"] = str(paper_dir)
    bundle_plan[0]["doi"] = doi
    # Strictly align Slot 1 topic/domain metadata to the actual harvested paper
    # so rotated pillar sub-topics never contaminate the Slot 1 Writer prompt or title.
    harvested_title = str((bundle.get("meta") or {}).get("title") or paper_meta.get("title") or "").strip()
    harvested_journal = str((bundle.get("meta") or {}).get("journal") or paper_meta.get("journal") or "").strip()
    if harvested_title:
        bundle_plan[0]["topic_name"] = f"最新顶刊文献精读：{harvested_title}"
        bundle_plan[0]["domain_tag"] = f"{harvested_journal} 论文精读" if harvested_journal else "前沿顶刊论文精读"
        bundle_plan[0]["angle_tag"] = ""
        bundle_plan[0].pop("custom_topic", None)
        bundle_plan[0].pop("custom_instructions", None)
        if isinstance(bundle_plan[0].get("micro_tags"), dict):
            bundle_plan[0]["micro_tags"] = {
                **bundle_plan[0]["micro_tags"],
                "domain": bundle_plan[0]["domain_tag"],
                "angle": "",
            }
    for item in bundle_plan:
        item.setdefault(
            "topic_name",
            str(item.get("pillar_name") or "Research topic") + " — " + str(item.get("domain_tag") or ""),
        )
        item.setdefault("slot_type", item.get("type", "secondary"))
    # Keep bundle_plan.json as the immutable selector output recorded in source_context.json.
    # paper_dir/DOI enrichment and the display defaults above are derived in memory only.

    # Stage 4/8 & 5/8: stage and upload extracted paper figures first.
    # Cover generation & upload runs AFTER Stage 6 produces the final sanitized Chinese titles
    # so cover headlines and real paper figures always match each published article.
    acc_short = account_short_key(account_name)
    doi_slug = slugify(doi)
    covers_dir = run_dir / "staged_covers"
    covers_dir.mkdir(parents=True, exist_ok=True)
    assets_manifest_path = run_dir / "uploaded_assets_manifest.json"
    asset_signature = run_store.signature({
        "contract": "asset-stage-v5-figures-only", "account": account_name, "run_date": today_str,
        "doi": doi, "paper_meta": paper_meta,
        "use_api_draft": bool(use_api_draft),
        "bundle_sha256": file_sha256(bundle_json_path),
    })

    def _assets_manifest_is_valid(candidate: Any) -> bool:
        if not isinstance(candidate, dict):
            return False
        figs_map = candidate.get("figures_cdn")
        if not isinstance(figs_map, dict):
            return False
        for fig in bundle.get("figures", []):
            fid = str(int(fig.get("fig_id", fig.get("fig_num", 0))))
            if not figs_map.get(fid) and not figs_map.get(int(fid)):
                return False
        return True

    reusable_assets = False
    assets_manifest = None
    if run_store.can_reuse_stage("ASSET_GENERATION_UPLOAD", asset_signature) and assets_manifest_path.is_file():
        candidate_manifest = _load_run_json(assets_manifest_path)
        if _assets_manifest_is_valid(candidate_manifest):
            assets_manifest = candidate_manifest
            reusable_assets = True

    if reusable_assets:
        print("  [Resume] Reusing hash-verified paper figure files and uploaded WeChat CDN manifest (no duplicate upload).")
        print(f"[阶段 4/8] PDF 和图片素材处理 -> 成功 (复用检查点) | 当前账号: {account_name} | 论文插图: {len(bundle.get('figures', []))} 张 (封面将在阶段 6 生成真实标题后渲染)")
        print(f"[阶段 5/8] 素材上传 -> 成功 (复用检查点) | 当前账号: {account_name} | 已校验插图素材: {len(assets_manifest.get('figures_cdn', {}))} 项")
    else:
        run_store.start_stage(
            "ASSET_GENERATION_UPLOAD", asset_signature,
            {"account": account_name, "remote_media_reconciliation": True, "deferred_covers": True},
        )
        print(f"[阶段 4/8] PDF 和图片素材处理 -> 成功 | 当前账号: {account_name} | 论文插图: {len(bundle.get('figures', []))} 张 (封面将在阶段 6 生成真实标题后渲染)")
        print(f"\n[阶段 5/8] 素材上传 | 当前账号: {account_name} | 待上传论文插图: {len(bundle.get('figures', []))} 张")
        assets_manifest = stage_and_upload_account_assets(
            account_name=account_name, doi_slug=doi_slug, date_compact=date_compact,
            bundle_path=bundle_json_path, cover_files={},
            use_api_draft=bool(use_api_draft),
        )
        _write_run_json(assets_manifest_path, assets_manifest)
        asset_outputs = [assets_manifest_path]
        standard_figures = bundle_json_path.parent / "standard_figures"
        if standard_figures.is_dir():
            asset_outputs.extend(p for p in standard_figures.glob("*.png") if p.is_file())
        run_store.complete_stage(
            "ASSET_GENERATION_UPLOAD", asset_signature, asset_outputs,
            {"manifest_path": str(assets_manifest_path), "covers": 0,
             "figures": len(assets_manifest.get("figures_cdn", {})),
             "remote_media_reconciled": True},
        )
        print(f"[阶段 5/8] 素材上传 -> 成功 | 当前账号: {account_name} | 已上传/校验插图素材: {len(assets_manifest.get('figures_cdn', {}))} 项")
    fig_cdn_map = {int(key): value for key, value in assets_manifest["figures_cdn"].items()}

    renew_candidate_reservations(run_store.run_id)
    # Stage 6/8 (overall): translation, Writer, pre-review content dedup, Reviewer, HTML assembly.
    articles_data, worker_summary = _run_stage6_dedup_cycle(
        run_dir=run_dir,
        run_id=run_store.run_id,
        account_name=account_name,
        bundle_plan=bundle_plan,
        plan_path=plan_path,
        paper_dir=paper_dir,
        bundle_json_path=bundle_json_path,
        assets_manifest=assets_manifest,
        assets_manifest_path=assets_manifest_path,
        fig_cdn_map=fig_cdn_map,
        doi=doi,
        update_appmsgid=update_appmsgid,
        run_store=run_store,
        use_workers=use_workers,
        context_translation_enabled=features["context_translation_enabled"],
        dual_channel_enabled=features["dual_channel_enabled"],
    )
    print(f"[阶段 6/8] 文章审核与排版 -> 成功 | 当前账号: {account_name} | 审核与去重通过: {len(articles_data)}/{len(articles_data)} 篇")

    # Post-Stage-6: Render Scheme-A covers bound to each article's real sanitized Chinese title
    # and Stage-2 extracted hero paper figure, then upload & attach them before Stage 7 draft delivery.
    def _select_hero_figure_path() -> Optional[Path]:
        figs_sorted = sorted(bundle.get("figures", []), key=lambda f: int(f.get("fig_id", 999)))
        std_dir = bundle_json_path.parent / "standard_figures"
        for fig in figs_sorted:
            fid_num = int(fig.get("fig_id", 0))
            std_candidate = std_dir / f"paper_{acc_short}_{doi_slug}_{date_compact}_fig{fid_num}.png"
            if std_candidate.is_file():
                return std_candidate
            raw_p = Path(str(fig.get("local_path") or ""))
            if raw_p and not raw_p.is_absolute():
                raw_p = (Path.cwd() / raw_p).resolve()
            if raw_p.is_file():
                return raw_p
        return None

    hero_figure_path = _select_hero_figure_path()
    hero_figure_sha = file_sha256(hero_figure_path) if hero_figure_path and hero_figure_path.is_file() else "none"
    final_titles = [str(a.get("title") or "").strip() for a in articles_data]
    title_hash6 = hashlib.sha256(
        json.dumps([EDITORIAL_COVER_STYLE_VERSION, hero_figure_sha, final_titles], ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:6]

    cover_files = {
        "slot1": covers_dir / f"brand_cover_{acc_short}_head_v4.png",
        "slot2": covers_dir / f"brand_cover_{acc_short}_sub_v4.png",
        "slot3": covers_dir / f"brand_cover_{acc_short}_sub_v4.png",
        "slot4": covers_dir / f"brand_cover_{acc_short}_sub_v4.png",
    }

    cover_signature = run_store.signature({
        "contract": "cover-brand-notext-v4",
        "account": account_name,
        "cover_style": EDITORIAL_COVER_STYLE_VERSION,
        "use_api_draft": bool(use_api_draft),
        "cover_names": {k: p.name for k, p in cover_files.items()},
    })

    def _covers_manifest_is_valid(candidate: Any) -> bool:
        if not isinstance(candidate, dict):
            return False
        covers_map = candidate.get("covers")
        if not isinstance(covers_map, dict):
            return False
        for slot_key, c_path in cover_files.items():
            entry = covers_map.get(slot_key)
            if not isinstance(entry, dict):
                return False
            if not entry.get("file_id") or not entry.get("cdn_url"):
                return False
            if entry.get("cover_name") != c_path.name:
                return False
        return True

    if run_store.can_reuse_stage("COVER_GENERATION_UPLOAD", cover_signature) and _covers_manifest_is_valid(assets_manifest):
        covers_resolved = assets_manifest["covers"]
        print(f"  [Resume] Reusing title-bound Scheme-A covers ({len(covers_resolved)}/4).")
    else:
        run_store.start_stage(
            "COVER_GENERATION_UPLOAD",
            cover_signature,
            {"account": account_name, "cover_style": EDITORIAL_COVER_STYLE_VERSION, "hero_figure": str(hero_figure_path or "")},
        )
        journal = paper_meta.get("journal", "Nature Portfolio")
        year = paper_meta.get("year", 2026)
        institution = (paper_meta.get("institutions") or ["国际前沿科研团队"])[0]
        author = (paper_meta.get("authors") or ["通讯作者"])[-1]

        _, head_main, head_sub = split_article_title_for_cover(
            articles_data[0]["title"],
            fallback_sub=articles_data[0].get("digest", ""),
            is_head=True,
        )
        make_head_cover(
            out_path=cover_files["slot1"],
            account_name=account_name,
            journal_tag=f"{journal[:24]} ({year}) · {doi}",
            headline_line1=head_main,
            headline_line2=head_sub,
            meta_line=f"{institution[:18]} {author}团队",
            hero_figure_path=hero_figure_path,
        )

        for slot in range(2, 5):
            article = articles_data[slot - 1]
            item = bundle_plan[slot - 1]
            pillar = item.get("collection_pillar_id") or "scientific_agents"
            badge_hint, sub_main, sub_desc = split_article_title_for_cover(
                article["title"],
                fallback_sub=article.get("digest") or item.get("domain_tag") or "原创深度解析",
                is_head=False,
            )
            cat_label = badge_hint or (item.get("pillar_name") or item.get("domain_tag") or "前沿专栏")[:8]
            make_sub_cover(
                out_path=cover_files[f"slot{slot}"],
                account_name=account_name,
                category_label=cat_label,
                heading_text=sub_main,
                sub_text=sub_desc,
                source_tag=f"{item.get('pillar_id', pillar).upper()}",
            )

        covers_resolved = upload_cover_assets(
            account_name=account_name,
            cover_files=cover_files,
            fig_cdn_map=fig_cdn_map,
            use_api_draft=bool(use_api_draft),
        )
        assets_manifest["covers"] = covers_resolved
        assets_manifest.setdefault("all_assets", {}).update(
            {entry["cover_name"]: entry for entry in covers_resolved.values()}
        )
        _write_run_json(assets_manifest_path, assets_manifest)
        run_store.complete_stage(
            "COVER_GENERATION_UPLOAD",
            cover_signature,
            [assets_manifest_path, *cover_files.values()],
            {"covers": len(covers_resolved), "hero_figure": str(hero_figure_path or "")},
        )
        print(f"  [封面绑定与上传] 已按阶段 6 真实标题 + 原文插图生成并上传 4 张 Scheme-A 封面 (hero={hero_figure_path.name if hero_figure_path else 'vector-fallback'})")

    # Attach finalized title-bound covers onto articles_data and persist prepared_articles.json
    for article in articles_data:
        slot_key = f"slot{article['slot']}"
        cover_entry = covers_resolved[slot_key]
        article["file_id"] = cover_entry["file_id"]
        article["cdn_url"] = cover_entry["cdn_url"]
        article["cover_name"] = cover_entry["cover_name"]
    prepared_path = run_dir / "prepared_articles.json"
    _write_run_json(prepared_path, articles_data)

    # Stage 7/8 & 8/8: remote draft creation and post-save read-back verification.
    renew_candidate_reservations(run_store.run_id)
    print(f"\n[阶段 7/8] 微信草稿创建 | 当前账号: {account_name} | 待创建文章数: {len(articles_data)} 篇")
    delivery_result_path = run_dir / "delivery_result.json"
    delivery_signature = build_delivery_fingerprint(account_name, articles_data, update_appmsgid)
    if run_store.can_reuse_stage("DRAFT_DELIVERY", delivery_signature):
        cached_result = _load_run_json(delivery_result_path)
        if cached_result.get("collection_state") == "DRAFT_SELECTION_VERIFIED" or (
            skip_collections and cached_result.get("collection_state") == "COLLECTION_SKIPPED"
        ):
            print("  [Resume] Draft and post-save verification already recorded.")
            run_store.finish("COMPLETED", {"appmsgid": str(cached_result.get("appmsgid")),
                                           "delivery_state": cached_result.get("delivery_state"),
                                           "collection_state": cached_result.get("collection_state")})
            release_candidate_reservations(run_store.run_id)
            return cached_result
        print("  [Resume] Existing draft is preserved; retrying only the pending post-save operation.")
    run_store.start_stage("DRAFT_DELIVERY", delivery_signature, {"article_count": len(articles_data)})
    result = build_multi_article_draft(
        account_name,
        articles_data,
        update_appmsgid=update_appmsgid,
        skip_collections=skip_collections,
        use_api_draft=bool(use_api_draft),
        allow_update=bool(allow_draft_update and update_appmsgid is not None),
    )
    release_candidate_reservations(run_store.run_id)
    titles = [article["title"] for article in articles_data]
    result.setdefault("titles", titles)
    _write_run_json(delivery_result_path, result)

    # Record job digest URLs only after the draft is actually saved so rejected/failed runs never burn fresh postings.
    if result.get("appmsgid"):
        try:
            from scripts.job_harvester import record_seen_job_urls
        except ImportError:
            from job_harvester import record_seen_job_urls
        saved_job_urls: list[str] = []
        for slot_item in (bundle_plan or []):
            if isinstance(slot_item, dict):
                for jp in (slot_item.get("job_postings") or []):
                    if isinstance(jp, dict) and jp.get("url"):
                        saved_job_urls.append(str(jp["url"]))
        if saved_job_urls:
            record_seen_job_urls(account_name, saved_job_urls)

        # Record Artificial PDF as seen only after the draft is actually saved.
        art_sha = str((paper_meta or {}).get("artificial_pdf_sha256") or "").strip()
        if art_sha:
            try:
                from scripts.artificial_pdf import record_seen_artificial_pdf
            except ImportError:
                from artificial_pdf import record_seen_artificial_pdf
            record_seen_artificial_pdf(
                account_name,
                sha256=art_sha,
                doi=doi,
                filename=str((paper_meta or {}).get("artificial_pdf_filename") or ""),
                appmsgid=result.get("appmsgid"),
            )

    readback = result.get("draft_readback_verification") or result.get("api_readback_verification") or {}
    summary = {
        "run_id": run_store.run_id, "date": today_str, "account": account_name, "doi": doi,
        "download_channel": paper_meta.get("download_channel", "unknown"),
        "paper_title": bundle.get("meta", {}).get("title", ""),
        "figures_count": len(bundle.get("figures", [])),
        "appmsgid": result.get("appmsgid"),
        "delivery_state": result.get("delivery_state", "UNKNOWN"),
        "collection_state": result.get("collection_state", "NATIVE_ASSIGNMENT_PENDING"),
        "native_album_membership": result.get("native_album_membership", "PENDING_PUBLICATION"),
        "collection_targets": result.get("collection_targets", []),
        "draft_readback_verification": readback,
        "titles": titles,
        "screenshot": result.get("screenshot"),
        "recovery_count": worker_summary.get("recovery_count", 0),
        "recovery_details": worker_summary.get("recovery_details", {}),
        "slots": [{
            "slot": article["slot"], "title": article["title"],
            "pillar_id": article["pillar_id"], "taxonomy_pillar_id": article["taxonomy_pillar_id"],
            "micro_tags": article["micro_tags"], "chinese_chars": count_chinese_chars(article["html_body"]),
            "cover_name": article["cover_name"], "cover_file_id": article["file_id"],
        } for article in articles_data],
    }
    summary_path = run_dir / "pipeline_run_summary.json"
    _write_run_json(summary_path, summary)
    run_store.complete_stage(
        "DRAFT_DELIVERY", delivery_signature, [delivery_result_path, summary_path],
        {"appmsgid": str(result.get("appmsgid")), "delivery_state": result.get("delivery_state"),
         "collection_state": result.get("collection_state"),
         "readback_verified": bool(readback.get("verified"))},
    )
    completed_delivery = (
        result.get("collection_state") in {"DRAFT_SELECTION_VERIFIED", "COLLECTION_SKIPPED"}
        or result.get("delivery_state") == "DRAFT_CREATED_COLLECTION_SKIPPED"
    )
    status = "COMPLETED" if completed_delivery else "COMPLETED_WITH_PENDING_DELIVERY"
    run_store.finish(status, {"appmsgid": str(result.get("appmsgid")),
                              "delivery_state": result.get("delivery_state"),
                              "collection_state": result.get("collection_state")})
    print(f"\n[Draft Saved] {account_name} -> appmsgid={result.get('appmsgid')} "
          f"| delivery={result.get('delivery_state')} | collection={result.get('collection_state')} "
          f"| readback_verified={bool(readback.get('verified'))}")
    return result


def run_daily_pipeline(
    account_name: str = "guoke_lowcarbon",
    use_workers: bool = True,
    update_appmsgid: Optional[str | int] = None,
    force_fresh_harvest: bool = False,
    resume_run: Optional[str] = None,
    skip_collections: bool = False,
    use_api_draft: Optional[bool] = None,
    allow_draft_update: bool = False,
):
    if not use_workers:
        raise ResumeError(
            "The resumable daily draft pipeline requires the governed OpenCode Worker path; "
            "--no-workers is rejected before source acquisition or media upload."
        )
    if update_appmsgid is not None and not allow_draft_update:
        raise DeliverySafetyError(
            f"Normal draft pipeline blocks in-place draft update (appmsgid={update_appmsgid}). "
            "Only an explicit independent update task (--allow-draft-update) may use sub=update."
        )
    run_root = Path("data/daily_runs")
    is_resume = bool(resume_run)
    if resume_run:
        run_dir = resolve_run_dir(run_root, account_name, resume_run)
        run_store = PipelineRunStore.resume(run_dir, account_name)
        saved_meta = run_store.manifest().get("metadata", {})
        saved_update = saved_meta.get("update_appmsgid")
        if update_appmsgid is not None and str(update_appmsgid) != str(saved_update):
            raise ResumeError("Requested update_appmsgid does not match the saved run.")
        update_appmsgid = saved_update
        if update_appmsgid is not None and not allow_draft_update:
            raise DeliverySafetyError(
                f"Resumed run metadata references update_appmsgid={update_appmsgid}, "
                "which is blocked unless allow_draft_update=True is explicitly requested."
            )
        use_workers = bool(saved_meta.get("use_workers", use_workers))
        force_fresh_harvest = bool(saved_meta.get("force_fresh_harvest", False))
        skip_collections = bool(saved_meta.get("skip_collections", skip_collections))
        if use_api_draft is None:
            use_api_draft = saved_meta.get("use_api_draft")
        print(f"[Resume] Run ID {run_store.run_id}: {run_dir}")
    else:
        now = datetime.now().astimezone()
        run_date = now.strftime("%Y-%m-%d")
        date_compact = now.strftime("%Y%m%d")
        import uuid
        run_id = now.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
        run_dir = run_root / run_date / account_name / run_id
        run_store = PipelineRunStore(
            run_dir, account_name, create=True,
            metadata={
                "run_date": run_date, "date_compact": date_compact,
                "update_appmsgid": str(update_appmsgid) if update_appmsgid is not None else None,
                "use_workers": bool(use_workers),
                "force_fresh_harvest": bool(force_fresh_harvest),
                "skip_collections": bool(skip_collections),
                "use_api_draft": bool(use_api_draft),
            },
        )
        print(f"[New run] Created {run_store.run_id}: {run_dir}")

    with run_store.run_lease():
        if is_resume:
            # Acquire the process lease before inspecting interruption state so a
            # second invocation cannot mark a live run as interrupted.
            run_store.mark_interrupted()
        else:
            try:
                from scripts.opencode_cli_runner import archive_stale_dead_cli_jobs
                arch_res = archive_stale_dead_cli_jobs(Path.cwd(), max_age_hours=24.0)
                if arch_res.get("archived"):
                    print(
                        f"[CLI Job Archive] Archived {len(arch_res['archived'])} stale dead job(s) (>24h) "
                        f"to {arch_res.get('archive_dir')}"
                    )
            except Exception as arch_exc:
                print(f"[CLI Job Archive] Non-fatal archival check skipped: {arch_exc}")
        try:
            return _run_daily_pipeline_impl(
                account_name,
                use_workers,
                update_appmsgid,
                force_fresh_harvest,
                run_store,
                skip_collections,
                bool(use_api_draft),
                allow_draft_update=bool(allow_draft_update),
            )
        except Exception as exc:
            try:
                err_msg = str(exc).lower()
                is_resumable_pause = any(
                    tok in err_msg
                    for tok in ("non-terminal", "may still be active", "outcome_unknown", "resume this exact job")
                )
                if not is_resumable_pause:
                    release_candidate_reservations(run_store.run_id)
                state = json.loads(run_store.state_path.read_text(encoding="utf-8"))
                current = state.get("current_stage")
                if current:
                    run_store.fail_stage(current, f"{type(exc).__name__}: {exc}")
                else:
                    run_store.finish("FAILED", {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass
            raise


def _default_slot_dedup_entry(slot: int) -> dict:
    return {
        "slot": slot,
        "retry_count": 0,
        "rejected_candidates": [],
        "active_candidate": None,
        "active_doi": "",
        "status": "PENDING",
        "last_failure_reason": "",
    }


def _load_dedup_state(run_dir: Path, run_id: str, account_name: str) -> dict:
    state_path = run_dir / "dedup_state.json"
    if state_path.is_file():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("account") == account_name:
                slots = data.setdefault("slots", {})
                for s in range(1, 5):
                    slots.setdefault(str(s), _default_slot_dedup_entry(s))
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "run_id": run_id,
        "account": account_name,
        "max_retries": 4,
        "status": "PENDING",
        "slots": {str(s): _default_slot_dedup_entry(s) for s in range(1, 5)},
        "updated_at": datetime.now().astimezone().isoformat(),
    }


def _save_dedup_state(run_dir: Path, state: dict) -> None:
    state["updated_at"] = datetime.now().astimezone().isoformat()
    _write_run_json(run_dir / "dedup_state.json", state)


def _backup_slot_artifacts(run_dir: Path, slot: int, retry_idx: int) -> None:
    for ext in ("md", "manifest.json"):
        src_f = run_dir / f"slot{slot}.{ext}"
        if src_f.is_file():
            (run_dir / f"slot{slot}.backup_r{retry_idx}.{ext}").write_bytes(src_f.read_bytes())
    for json_name in ("bundle_plan.json", "prepared_articles.json"):
        jf = run_dir / json_name
        if jf.is_file():
            (run_dir / f"{jf.stem}.backup_r{retry_idx}.json").write_bytes(jf.read_bytes())


def _restore_slot_artifacts(run_dir: Path, slot: int, retry_idx: int) -> bool:
    restored = False
    for ext in ("md", "manifest.json"):
        bak_f = run_dir / f"slot{slot}.backup_r{retry_idx}.{ext}"
        if bak_f.is_file():
            (run_dir / f"slot{slot}.{ext}").write_bytes(bak_f.read_bytes())
            restored = True
    for json_name in ("bundle_plan.json", "prepared_articles.json"):
        bak_j = run_dir / f"{Path(json_name).stem}.backup_r{retry_idx}.json"
        if bak_j.is_file():
            (run_dir / json_name).write_bytes(bak_j.read_bytes())
            restored = True
    return restored


def _prepare_slot_literature_if_needed(
    *,
    old_doi: str,
    new_doi: str,
    slot: int,
    project_root: str,
    paper_dir: Path,
    account_name: str = "",
) -> None:
    if not new_doi or new_doi == old_doi:
        return
    root_path = Path(project_root).resolve()
    harvester = LiteratureHarvester(
        cache_dir=str(root_path / "data" / "literature_cache"),
        ledger_path=str(root_path / "data" / "editorial" / "history_ledger.json"),
    )
    paper_meta = harvester.harvest_by_doi(new_doi)
    doi_slug = LiteratureHarvester.safe_doi_slug(new_doi)
    new_paper_dir = root_path / "data" / "literature_cache" / doi_slug

    extracted_dir = new_paper_dir / f"pdf_extracted_v{EXTRACTOR_VERSION}"
    bundle_json_path = extracted_dir / "full_paper_bundle.json"
    extracted_text_path = extracted_dir / "full_text_extracted.md"
    needs_extract = not bundle_json_path.is_file() or not extracted_text_path.is_file()
    if not needs_extract:
        try:
            existing_bundle = json.loads(bundle_json_path.read_text(encoding="utf-8"))
            b_doi = str((existing_bundle or {}).get("doi") or "").replace("https://doi.org/", "").strip()
            t_doi = new_doi.replace("https://doi.org/", "").strip()
            if b_doi and b_doi.casefold() != t_doi.casefold():
                raise RuntimeError(
                    f"Extracted bundle DOI mismatch for '{new_doi}': found '{b_doi}' in {bundle_json_path}."
                )
        except RuntimeError:
            raise
        except Exception:
            needs_extract = True

    if needs_extract:
        pdf_path = new_paper_dir / "paper.pdf"
        if not pdf_path.is_file() or not pdf_path.read_bytes().startswith(b"%PDF-"):
            raise RuntimeError(f"Valid PDF is missing for newly selected DOI '{new_doi}': {pdf_path}")
        extractor = LiteraturePdfExtractor(dpi=250)
        extractor.extract(
            pdf_path=pdf_path,
            output_dir=extracted_dir,
            meta={
                "title": paper_meta.get("title", ""),
                "doi": new_doi,
                "journal": paper_meta.get("journal", "Nature Communications"),
                "publication_year": paper_meta.get("publication_year", paper_meta.get("year", 2025)),
                "authors": paper_meta.get("authors", []),
                "institutions": paper_meta.get("institutions", []),
                "source_url": f"https://doi.org/{new_doi}",
            },
        )
        if not bundle_json_path.is_file() or not extracted_text_path.is_file():
            raise RuntimeError(f"PDF extractor did not produce required bundle/full-text for DOI '{new_doi}'.")

    from scripts.worker_orchestrator import (
        _load_runtime_model_routes,
        run_full_translation_worker,
    )
    snapshot, _policy, routes = _load_runtime_model_routes(str(root_path))
    ctx_enabled = (
        load_account_pipeline_features(
            account_name,
            config_path=root_path / "config" / "pipeline_features.json",
        )["context_translation_enabled"]
        if account_name
        else False
    )
    # Never bypass Reviewer cache validation here; delegate directly to run_full_translation_worker.
    tr_res = run_full_translation_worker(
        project_root=str(root_path),
        paper_bundle_path=bundle_json_path,
        translator_candidates=routes["translator"],
        reviewer_candidates=routes["reviewer"],
        catalog_source=snapshot.source,
        context_translation_enabled=ctx_enabled,
    )
    if not isinstance(tr_res, dict) or not tr_res.get("success"):
        raise RuntimeError(
            f"Translation preparation failed for newly selected DOI '{new_doi}': "
            f"{(tr_res or {}).get('error', 'unknown error')}"
        )


def _call_select_daily_bundle(account_name: str, rank_offset: int) -> list[dict]:
    """Call select_daily_bundle with rank_offset when supported (compatible with 2-arg test mocks)."""
    import inspect
    try:
        sig = inspect.signature(select_daily_bundle)
        if "rank_offset" in sig.parameters:
            return select_daily_bundle(k_sub=3, account_key=account_name, rank_offset=rank_offset)
    except (TypeError, ValueError):
        pass
    return select_daily_bundle(k_sub=3, account_key=account_name)


_PILLAR_RSS_CATEGORIES = {
    "global_tech_news": {"ai", "technology", "community"},
    "github_opensource": {"ai", "technology", "community", "research"},
    "domestic_science_news": {"research"},
    "academic_gossip_trends": {"research"},
}

_OPENSOURCE_KEYWORDS = ("github", "open source", "open-source", "opensource", "repo", "repository", "release", "开源", "代码")


def _fetch_rss_source_pool(rss_cache: Optional[dict] = None) -> list[dict]:
    """Fetch RSS/Atom items once per run using existing scripts/collect_sources.py and config/sources.json."""
    if rss_cache is not None and "records" in rss_cache:
        return rss_cache["records"]
    records: list[dict] = []
    sources_cfg_path = Path("config/sources.json")
    if not sources_cfg_path.is_file():
        if rss_cache is not None:
            rss_cache["records"] = records
        return records
    try:
        from scripts.collect_sources import collect_one
        cfg = json.loads(sources_cfg_path.read_text(encoding="utf-8"))
        timeout = min(int(cfg.get("request_timeout_seconds", 15)), 15)
        ua = str(cfg.get("user_agent") or "WeChat-control/0.1")
        max_items = min(int(cfg.get("max_items_per_source", 20)), 20)
        for src in cfg.get("sources", []):
            if not src.get("enabled", True):
                continue
            items, _ = collect_one(src, timeout=timeout, user_agent=ua, max_items=max_items)
            for item in items:
                if not item.get("record_id"):
                    import hashlib
                    item["record_id"] = hashlib.sha256(
                        f"{item.get('url', '')}\n{item.get('title', '')}".encode("utf-8")
                    ).hexdigest()[:16]
                if not item.get("source_type"):
                    item["source_type"] = "rss"
                records.append(item)
    except Exception:
        pass
    if rss_cache is not None:
        rss_cache["records"] = records
    return records


def _fetch_openalex_secondary_items(domain_tag: str, account_name: str, limit: int = 8) -> list[dict]:
    """Fetch recent real research works from public OpenAlex API for a secondary domain_tag."""
    items: list[dict] = []
    try:
        import requests
        # Extract ASCII technical terms from domain_tag if present, else use domain_tag or account fallback
        ascii_terms = re.findall(r"[A-Za-z0-9\-\+/]{2,}", domain_tag or "")
        fallback_q = (
            "electrocatalysis hydrogen CO2 reduction single-atom catalysis"
            if "guoke" in account_name
            else "crystal nucleation solid-state electrolyte transmission electron microscopy"
        )
        query = " ".join(ascii_terms) if ascii_terms else fallback_q
        resp = requests.get(
            "https://api.openalex.org/works",
            params={
                "search": query,
                "filter": "from_publication_date:2025-01-01,type:article",
                "sort": "publication_date:desc",
                "per_page": min(max(limit * 2, 10), 25),
            },
            headers={"User-Agent": "WeChat-Automated-Publisher/3.1 (mailto:research@ucas.ac.cn)"},
            timeout=10,
        )
        if resp.status_code != 200:
            return items
        for w in resp.json().get("results", []):
            title = str(w.get("title") or "").strip()
            doi = str(w.get("doi") or "").replace("https://doi.org/", "").strip()
            if not title or not doi:
                continue
            src = (w.get("primary_location") or {}).get("source") or {}
            items.append({
                "title": title,
                "url": f"https://doi.org/{doi}",
                "doi": doi,
                "source_name": src.get("display_name") or "OpenAlex",
                "published_at": w.get("publication_date") or "",
                "summary": "",
                "record_id": f"oa_{doi.lower()}",
                "category": "research",
                "source_type": "openalex",
            })
            if len(items) >= limit:
                break
    except Exception:
        pass
    return items


_CN_SCIENTIFIC_CONCEPT_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("氢", ("hydrogen", "electrolyzer", "electrolysis", "pem", "aem", "h2", "catalyst", "iridium")),
    ("绿氢", ("hydrogen", "electrolyzer", "electrolysis", "green hydrogen", "catalyst", "iridium")),
    ("电池", ("battery", "batteries", "electrolyte", "solid-state", "lithium", "sodium", "cathode", "anode", "cell")),
    ("固态", ("solid-state", "solid electrolyte", "garnet", "sulfide", "interface", "stack pressure")),
    ("储能", ("energy storage", "battery", "grid", "long-life", "electrochemical")),
    ("催化", ("catalysis", "catalyst", "electrocatalysis", "co2", "reduction", "orr", "oer", "her")),
    ("电镜", ("microscopy", "tem", "sem", "stem", "tomography", "spectroscopy", "diffraction", "xrd", "xps")),
    ("显微", ("microscopy", "tem", "sem", "imaging", "tomography")),
    ("表征", ("characterization", "spectroscopy", "diffraction", "xrd", "xps", "tomography", "operando", "in situ")),
    ("晶体", ("crystal", "nucleation", "growth", "phase", "lattice", "epitaxy")),
    ("成核", ("nucleation", "growth", "plating", "interfacial", "crystal")),
    ("相变", ("phase", "transition", "transformation", "nucleation")),
    ("模拟", ("simulation", "molecular dynamics", "dft", "ab initio", "computational", "modeling")),
    ("计算", ("computational", "simulation", "dft", "ab initio", "quantum", "machine learning")),
    ("分子动力学", ("molecular dynamics", "md", "lammps", "gromacs", "force field")),
    ("开源", ("open source", "open-source", "github", "repository", "code", "software")),
    ("代码", ("code", "github", "repository", "software", "open source")),
    ("基金", ("funding", "grant", "policy", "subsidy", "program")),
    ("政策", ("policy", "subsidy", "guideline", "regulation", "funding")),
)


_GENERIC_WEAK_TERMS: frozenset[str] = frozenset({
    "interface", "growth", "phase", "cell", "code", "software", "model",
    "system", "policy", "program", "analysis", "method", "design", "data",
    "research", "study", "material", "materials", "review",
})


def _term_in_text(tok: str, text_lower: str) -> bool:
    if not tok or not text_lower:
        return False
    if tok.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", text_lower))
    return tok in text_lower


def _score_source_relevance_details(item: dict, domain_tag: str) -> tuple[int, list[str]]:
    """Rank real source items by bilingual keyword/concept overlap with domain_tag."""
    hay = f"{item.get('title', '')} {item.get('summary', '')}".lower()
    raw_tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9\-\+]{2,}|[\u4e00-\u9fff]{2,4}", domain_tag or "")]
    expanded: list[str] = list(raw_tokens)
    domain_lower = (domain_tag or "").lower()
    for zh_key, en_stems in _CN_SCIENTIFIC_CONCEPT_MAP:
        if zh_key in domain_lower:
            expanded.extend(en_stems)
    seen: set[str] = set()
    matched: list[str] = []
    for tok in expanded:
        if not tok or tok in seen:
            continue
        seen.add(tok)
        if _term_in_text(tok, hay):
            matched.append(tok)
    matched.sort()
    return len(matched), matched


def _is_strong_source_match(item: dict, domain_tag: str, score: int, matched_terms: list[str]) -> bool:
    """Require specific domain alignment rather than a lone generic word match."""
    if not (domain_tag or "").strip():
        return True
    if score <= 0:
        return False
    strong_terms = [t for t in matched_terms if t not in _GENERIC_WEAK_TERMS]
    if not strong_terms:
        return False
    if len(strong_terms) >= 2 or score >= 2:
        return True
    title_lower = str(item.get("title") or "").lower()
    return _term_in_text(strong_terms[0], title_lower)


def _score_source_relevance(item: dict, domain_tag: str) -> int:
    """Rank real source items by keyword overlap with domain_tag."""
    score, _ = _score_source_relevance_details(item, domain_tag)
    return score


def _build_slot_source_metadata(slot_cand: dict) -> dict:
    """Construct a structured, non-fabricated metadata snapshot for bundle_plan and slot manifests."""
    source_backed = bool(slot_cand.get("source_backed", False))
    candidate_kind = str(slot_cand.get("candidate_kind") or ("source_backed" if source_backed else "taxonomy_direction"))
    source_type = str(slot_cand.get("source_type") or ("taxonomy_direction" if not source_backed else ""))
    return {
        "source_backed": source_backed,
        "candidate_kind": candidate_kind,
        "source_type": source_type,
        "source_name": str(slot_cand.get("source_name") or ""),
        "source_title": str(slot_cand.get("source_title") or ""),
        "source_url": str(slot_cand.get("source_url") or ""),
        "doi": str(slot_cand.get("doi") or ""),
        "published_at": str(slot_cand.get("published_at") or ""),
        "source_id": str(slot_cand.get("source_id") or ""),
        "source_summary": str(slot_cand.get("source_summary") or ""),
        "source_discovery_status": str(slot_cand.get("source_discovery_status") or ""),
        "match_score": int(slot_cand.get("source_match_score") or 0),
        "match_terms": list(slot_cand.get("source_match_terms") or []),
        "match_status": str(slot_cand.get("source_match_status") or ""),
    }


def discover_secondary_source_candidates(
    slot_cand: dict,
    account_name: str,
    rss_cache: Optional[dict] = None,
) -> tuple[list[dict], str]:
    """Discover real, source-backed candidates for a secondary slot's pillar and domain_tag.

    Returns (items, status) where status is one of:
    - 'SOURCE_CANDIDATES_FOUND'
    - 'NO_SOURCE_CAPABILITY' (e.g. policy_interpretation lacking live feed)
    - 'NO_SOURCE_FOUND'
    """
    pillar_id = str(slot_cand.get("pillar_id") or "").strip()
    domain_tag = str(slot_cand.get("domain_tag") or "").strip()

    if pillar_id == "policy_interpretation":
        return [], "NO_SOURCE_CAPABILITY"

    if pillar_id not in _PILLAR_RSS_CATEGORIES:
        return [], "NO_SOURCE_CAPABILITY"

    allowed_cats = _PILLAR_RSS_CATEGORIES[pillar_id]
    rss_items = [
        item for item in _fetch_rss_source_pool(rss_cache=rss_cache)
        if item.get("category") in allowed_cats
    ]

    if pillar_id == "github_opensource":
        rss_items = [
            item for item in rss_items
            if any(kw in f"{item.get('url', '')} {item.get('title', '')} {item.get('summary', '')}".lower() for kw in _OPENSOURCE_KEYWORDS)
        ]

    candidates = list(rss_items)
    if pillar_id in ("academic_gossip_trends", "domestic_science_news") and len(candidates) < 5:
        candidates.extend(_fetch_openalex_secondary_items(domain_tag, account_name, limit=8))

    if not candidates:
        return [], "NO_SOURCE_FOUND"

    candidates.sort(
        key=lambda it: (_score_source_relevance(it, domain_tag), str(it.get("published_at") or "")),
        reverse=True,
    )
    return candidates, "SOURCE_CANDIDATES_FOUND"


def _enrich_secondary_slot_with_source(
    slot_cand: dict,
    account_name: str,
    batch_candidates: Optional[list[dict]] = None,
    rss_cache: Optional[dict] = None,
    *,
    run_id: str | None = None,
) -> dict:
    """Attach the best non-duplicate, semantically matched source candidate to a secondary slot."""
    enriched_base = dict(slot_cand)
    for stale_key in (
        "source_title", "source_url", "source_name", "source_type", "published_at",
        "source_summary", "source_id", "doi", "source_match_score", "source_match_terms",
        "source_match_status", "source_discovery_status", "source_metadata",
    ):
        enriched_base.pop(stale_key, None)
    enriched_base["source_backed"] = False
    enriched_base["candidate_kind"] = "taxonomy_direction"

    try:
        from scripts.job_harvester import harvest_live_job_postings, is_job_digest_slot
    except ImportError:
        from job_harvester import harvest_live_job_postings, is_job_digest_slot

    if is_job_digest_slot(enriched_base):
        cache_key = f"__job_digest__:{account_name}"
        cached_jobs = rss_cache.get(cache_key) if isinstance(rss_cache, dict) else None
        if cached_jobs is not None:
            live_jobs = [dict(j) for j in cached_jobs]
            from_cache = True
        else:
            live_jobs = harvest_live_job_postings(account_name, count=10, record_seen=False)
            if isinstance(rss_cache, dict):
                rss_cache[cache_key] = [dict(j) for j in live_jobs]
            from_cache = False
        if live_jobs:
            today_str = datetime.now().strftime("%Y-%m-%d")
            focus_label = "产业界研发与工程岗" if "guoke" in account_name.lower() else "学术界高校与科研岗"
            cand = dict(enriched_base)
            cand.update({
                "job_postings": live_jobs,
                "source_backed": True,
                "candidate_kind": "job_digest",
                "source_type": "job_harvester",
                "source_name": f"Live Job Feeds ({focus_label})",
                "source_title": f"职位信息即时汇总 · {focus_label}（{today_str}，{len(live_jobs)}个精选岗位）",
                "source_url": live_jobs[0].get("url", ""),
                "published_at": today_str,
                "source_summary": f"实时抓取{len(live_jobs)}个国内外{focus_label}真实公开招聘信息及原始投递链接。",
                "source_discovery_status": "JOB_POSTINGS_HARVESTED",
                "source_match_status": "MATCHED",
                "topic_name": f"职位信息即时汇总 · {focus_label}（{today_str}）",
            })
            cand["source_metadata"] = _build_slot_source_metadata(cand)
            if not from_cache:
                print(
                    f"  [JobHarvester] Slot {slot_cand.get('slot')} ({account_name}): "
                    f"harvested {len(live_jobs)} live job postings ({sum(1 for j in live_jobs if j.get('region') == '国内')} 国内, "
                    f"{sum(1 for j in live_jobs if j.get('region') != '国内')} 海外)."
                )
            return cand

    items, status = discover_secondary_source_candidates(enriched_base, account_name, rss_cache=rss_cache)
    if not items:
        enriched_base["source_discovery_status"] = status
        enriched_base["source_match_status"] = status
        enriched_base["source_metadata"] = _build_slot_source_metadata(enriched_base)
        return enriched_base

    pillar_name = str(slot_cand.get("pillar_name") or "").strip()
    domain_tag = str(slot_cand.get("domain_tag") or "").strip()
    dup_count = 0
    irrelevant_count = 0

    for item in items:
        match_score, match_terms = _score_source_relevance_details(item, domain_tag)
        strong_match = _is_strong_source_match(item, domain_tag, match_score, match_terms)
        cand = dict(enriched_base)
        source_title = str(item.get("title") or "").strip()
        cand.update({
            "source_title": source_title,
            "source_url": str(item.get("url") or "").strip(),
            "source_name": str(item.get("source_name") or "").strip(),
            "source_type": str(item.get("source_type") or "rss").strip(),
            "published_at": str(item.get("published_at") or "").strip(),
            "source_summary": str(item.get("summary") or "").strip()[:800],
            "source_id": str(item.get("record_id") or "").strip(),
            "doi": str(item.get("doi") or cand.get("doi") or "").strip(),
            "candidate_kind": "source_backed",
            "source_backed": True,
            "source_match_score": match_score,
            "source_match_terms": match_terms,
            "source_match_status": "MATCHED" if strong_match else "NO_SEMANTIC_MATCH",
            "topic_name": f"{pillar_name} — {source_title}".strip(" —") if pillar_name else source_title,
        })
        is_dup, _, _ = _call_upstream_dedup(
            cand, account_name, batch_candidates=batch_candidates, run_id=run_id
        )
        if is_dup:
            dup_count += 1
            continue
        if not strong_match:
            irrelevant_count += 1
            continue
        cand["source_discovery_status"] = "SOURCE_DISCOVERED"
        cand["source_metadata"] = _build_slot_source_metadata(cand)
        return cand

    if dup_count > 0 and irrelevant_count == 0:
        enriched_base["source_discovery_status"] = "ALL_DISCOVERED_DUPLICATE"
        enriched_base["source_match_status"] = "DUPLICATE_REJECTED"
        print(
            f"  [SourceDiscovery] Slot {slot_cand.get('slot')} ({slot_cand.get('pillar_id')}/{domain_tag}): "
            f"discovered {len(items)} source items, all collided with history/batch (ALL_DISCOVERED_DUPLICATE); retaining taxonomy direction."
        )
    else:
        enriched_base["source_discovery_status"] = "NO_RELEVANT_SOURCE_FOUND"
        enriched_base["source_match_status"] = "NO_SEMANTIC_MATCH"
        print(
            f"  [SourceDiscovery] Slot {slot_cand.get('slot')} ({slot_cand.get('pillar_id')}/{domain_tag}): "
            f"discovered {len(items)} source items (irrelevant={irrelevant_count}, duplicate={dup_count}); retaining taxonomy direction without mismatched source."
        )
    enriched_base["source_backed"] = False
    enriched_base["candidate_kind"] = "taxonomy_direction"
    enriched_base["source_metadata"] = _build_slot_source_metadata(enriched_base)
    return enriched_base


def _select_candidate_for_slot(
    target_slot: int,
    account_name: str,
    excluded_topics: set[str],
    slot_entry: dict | None = None,
    max_rank_offsets: int = 8,
    *,
    batch_candidates: Optional[list[dict]] = None,
    rss_cache: Optional[dict] = None,
    run_id: str | None = None,
) -> dict:
    """Select a single validated candidate matching target_slot with rank_offset replenishment and explainable stats."""
    import hashlib
    seen_batch_sigs: set[str] = set()
    reject_counts: dict[str, int] = {}
    used_pillars = {
        str(b.get("pillar_id") or "").strip()
        for b in (batch_candidates or [])
        if isinstance(b, dict) and b.get("pillar_id")
    }
    fallback_same_pillar: dict | None = None
    if rss_cache is None:
        rss_cache = {}
    if slot_entry is not None:
        slot_entry["recovery_state"] = "CANDIDATES_REFRESHED"
        slot_entry.setdefault("candidate_history", [])

    for offset in range(max_rank_offsets):
        try:
            new_bundle = _call_select_daily_bundle(account_name, rank_offset=offset)
        except Exception as exc:
            reject_counts["SOURCE_UNAVAILABLE"] = reject_counts.get("SOURCE_UNAVAILABLE", 0) + 1
            if slot_entry is not None:
                slot_entry["recovery_state"] = "SOURCE_UNAVAILABLE"
                slot_entry["candidate_history"].append({
                    "candidate_id": f"offset_{offset}", "source": f"topic_rotator:offset={offset}",
                    "target_slot": target_slot, "candidate_slot_type": "unknown",
                    "topic_id": "", "already_used": False, "excluded": False,
                    "validation_result": "FAIL", "reject_reason": f"SOURCE_UNAVAILABLE:{exc}",
                })
            continue

        batch_sig = hashlib.sha256(
            json.dumps(
                [
                    (
                        c.get("slot"),
                        c.get("type"),
                        c.get("pillar_id"),
                        c.get("topic_name"),
                        c.get("domain_tag"),
                        c.get("angle_tag"),
                        c.get("headline_syntax"),
                    )
                    for c in new_bundle
                    if isinstance(c, dict)
                ],
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()[:12]
        if batch_sig in seen_batch_sigs:
            reject_counts["DUPLICATE_CANDIDATE"] = reject_counts.get("DUPLICATE_CANDIDATE", 0) + 1
            continue
        seen_batch_sigs.add(batch_sig)

        fetched = len(new_bundle)
        after_slot_filter = 0
        after_dedup = 0
        for idx_c, cand in enumerate(new_bundle):
            if not isinstance(cand, dict):
                reject_counts["INVALID_CANDIDATE"] = reject_counts.get("INVALID_CANDIDATE", 0) + 1
                continue
            c_type = cand.get("type") or ("header" if cand.get("slot") == 1 else "secondary")
            topic_str = str(
                cand.get("topic_name")
                or (f"{cand.get('pillar_name', '')} — {cand.get('domain_tag', '')}" if cand.get("pillar_name") and cand.get("domain_tag") else "")
            ).strip()
            slot_ok = (
                (target_slot == 1 and (cand.get("slot") == 1 or cand.get("type") == "header"))
                or (target_slot in (2, 3, 4) and cand.get("type") != "header" and cand.get("pillar_id") != "literature_translation" and cand.get("slot") in (2, 3, 4))
            )
            if not slot_ok:
                reject_counts["WRONG_SLOT_TYPE"] = reject_counts.get("WRONG_SLOT_TYPE", 0) + 1
                if slot_entry is not None:
                    slot_entry["candidate_history"].append({
                        "candidate_id": f"offset_{offset}_{idx_c}", "source": f"topic_rotator:offset={offset}",
                        "target_slot": target_slot, "candidate_slot_type": c_type,
                        "topic_id": topic_str, "already_used": False, "excluded": False,
                        "validation_result": "FAIL", "reject_reason": "WRONG_SLOT_TYPE",
                    })
                continue
            after_slot_filter += 1

            if topic_str and topic_str in excluded_topics:
                reject_counts["ALREADY_USED"] = reject_counts.get("ALREADY_USED", 0) + 1
                if slot_entry is not None:
                    slot_entry["recovery_state"] = "CANDIDATE_REJECTED"
                    slot_entry["candidate_history"].append({
                        "candidate_id": f"offset_{offset}_{idx_c}", "source": f"topic_rotator:offset={offset}",
                        "target_slot": target_slot, "candidate_slot_type": c_type,
                        "topic_id": topic_str, "already_used": True, "excluded": True,
                        "validation_result": "FAIL", "reject_reason": "ALREADY_USED",
                    })
                continue
            after_dedup += 1

            chosen = dict(cand)
            chosen["slot"] = target_slot
            try:
                validated = _validate_slot_candidate(target_slot, chosen)
            except ValueError as verr:
                reason_code = "MISSING_REQUIRED_FIELDS" if "missing topic_name" in str(verr) else "INVALID_CANDIDATE"
                reject_counts[reason_code] = reject_counts.get(reason_code, 0) + 1
                if slot_entry is not None:
                    slot_entry["recovery_state"] = "CANDIDATE_REJECTED"
                    slot_entry["candidate_history"].append({
                        "candidate_id": f"offset_{offset}_{idx_c}", "source": f"topic_rotator:offset={offset}",
                        "target_slot": target_slot, "candidate_slot_type": c_type,
                        "topic_id": topic_str, "already_used": False, "excluded": False,
                        "validation_result": "FAIL", "reject_reason": reason_code,
                    })
                continue

            if target_slot in (2, 3, 4):
                validated = _enrich_secondary_slot_with_source(
                    validated,
                    account_name,
                    batch_candidates=batch_candidates,
                    rss_cache=rss_cache,
                    run_id=run_id,
                )

            is_dup_up, dup_reason_up, dup_details_up = _call_upstream_dedup(
                validated, account_name, batch_candidates=batch_candidates, run_id=run_id
            )
            if is_dup_up:
                reject_counts["REJECTED_DUPLICATE"] = reject_counts.get("REJECTED_DUPLICATE", 0) + 1
                if slot_entry is not None:
                    slot_entry["recovery_state"] = "CANDIDATE_REJECTED"
                    slot_entry["candidate_history"].append({
                        "candidate_id": f"offset_{offset}_{idx_c}", "source": f"topic_rotator:offset={offset}",
                        "target_slot": target_slot, "candidate_slot_type": c_type,
                        "topic_id": topic_str, "already_used": False, "excluded": False,
                        "validation_result": "FAIL", "reject_reason": "REJECTED_DUPLICATE",
                        "duplicate_reason": dup_reason_up, "duplicate_details": dup_details_up,
                    })
                continue

            cand_pillar = str(validated.get("pillar_id") or "").strip()
            if target_slot in (2, 3, 4) and cand_pillar and cand_pillar in used_pillars:
                if cand_pillar != "custom:job_digest" and fallback_same_pillar is None:
                    fallback_same_pillar = validated
                reject_counts["SAME_PILLAR_DEFERRED"] = reject_counts.get("SAME_PILLAR_DEFERRED", 0) + 1
                continue

            reject_counts["ACCEPTED"] = reject_counts.get("ACCEPTED", 0) + 1
            if slot_entry is not None:
                slot_entry["recovery_state"] = "CANDIDATE_VALIDATED"
                slot_entry["candidate_history"].append({
                    "candidate_id": f"offset_{offset}_{idx_c}", "source": f"topic_rotator:offset={offset}",
                    "target_slot": target_slot, "candidate_slot_type": c_type,
                    "topic_id": topic_str, "already_used": False, "excluded": False,
                    "validation_result": "PASS", "reject_reason": "ACCEPTED",
                })
            print(
                f"  [Candidate Pool Stats] Slot {target_slot} (offset={offset}): "
                f"fetched={fetched}, slot_filtered={after_slot_filter}, dedup_remaining={after_dedup}, "
                f"accepted=1, rejects={reject_counts}"
            )
            return validated

    if fallback_same_pillar is not None:
        if slot_entry is not None:
            slot_entry["recovery_state"] = "CANDIDATE_VALIDATED"
        print(
            f"  [Candidate Pool Stats] Slot {target_slot} (same-pillar fallback): "
            f"accepted=1, pillar={fallback_same_pillar.get('pillar_id')}, rejects={reject_counts}"
        )
        return fallback_same_pillar

    # Full-taxonomy enumeration fallback: rank_offset only rotates top-3 pillars;
    # scan all pillars and account domain_tags before declaring NO_UNIQUE_CONTENT.
    try:
        from scripts.topic_rotator import load_taxonomy, get_account_domain_tags, COLLECTION_PILLAR_MAP
        taxonomy = load_taxonomy()
        for pillar in taxonomy.get("pillars", []):
            is_header_pillar = pillar.get("slot_preference") == "header_only" or pillar.get("id") == "literature_translation"
            if target_slot == 1 and not is_header_pillar:
                continue
            if target_slot in (2, 3, 4) and is_header_pillar:
                continue
            for dom in get_account_domain_tags(pillar, account_name):
                topic_str = f"{pillar.get('name', '')} — {dom}".strip(" —")
                if topic_str in excluded_topics:
                    reject_counts["ALREADY_USED"] = reject_counts.get("ALREADY_USED", 0) + 1
                    continue
                angles = pillar.get("angle_tags") or [""]
                syntaxes = pillar.get("headline_syntaxes") or [""]
                sentiments = pillar.get("sentiment_archetypes") or [""]
                cand = {
                    "slot": target_slot,
                    "type": "header" if target_slot == 1 else "secondary",
                    "pillar_id": pillar.get("id"),
                    "collection_pillar_id": COLLECTION_PILLAR_MAP.get(pillar.get("id", ""), "research_data"),
                    "pillar_name": pillar.get("name", ""),
                    "topic_name": topic_str,
                    "domain_tag": dom,
                    "angle_tag": angles[0],
                    "headline_syntax": syntaxes[0],
                    "sentiment_archetype": sentiments[0],
                    "target_word_count": 1800 if target_slot == 1 else 1350,
                    "cover_ratio": "2.35:1" if target_slot == 1 else "1:1",
                }
                try:
                    validated = _validate_slot_candidate(target_slot, cand)
                except ValueError:
                    reject_counts["INVALID_CANDIDATE"] = reject_counts.get("INVALID_CANDIDATE", 0) + 1
                    continue
                if target_slot in (2, 3, 4):
                    validated = _enrich_secondary_slot_with_source(
                        validated,
                        account_name,
                        batch_candidates=batch_candidates,
                        rss_cache=rss_cache,
                        run_id=run_id,
                    )
                is_dup, _, _ = _call_upstream_dedup(
                    validated, account_name, batch_candidates=batch_candidates, run_id=run_id
                )
                if is_dup:
                    reject_counts["REJECTED_DUPLICATE"] = reject_counts.get("REJECTED_DUPLICATE", 0) + 1
                    continue
                if slot_entry is not None:
                    slot_entry["recovery_state"] = "CANDIDATE_REPLACED"
                print(f"  [Candidate Pool Stats] Slot {target_slot} (full-taxonomy fallback): accepted=1, topic={topic_str}")
                return validated
    except Exception as exc:
        reject_counts["TAXONOMY_FALLBACK_ERROR"] = reject_counts.get("TAXONOMY_FALLBACK_ERROR", 0) + 1
        print(f"  [Candidate Pool Stats] Full-taxonomy fallback error: {exc}")

    if slot_entry is not None:
        slot_entry["recovery_state"] = "RECOVERY_REQUIRED"
    print(f"  [Candidate Pool Stats] Slot {target_slot} EXHAUSTED: rejects={reject_counts}")
    raise RuntimeError(f"NO_UNIQUE_CONTENT: Unable to find valid unused candidate for Slot {target_slot} (rejects={reject_counts})")


def build_topic_confirmation_record(
    slot_id: int,
    candidate: dict,
    account_name: str,
    history_snapshot_sha256: str = "",
) -> dict:
    """Create an immutable upstream topic confirmation record for a validated slot."""
    import hashlib
    title = str(candidate.get("topic_name") or candidate.get("title") or "").strip()
    topic_id = str(candidate.get("topic_id") or f"slot{slot_id}").strip()
    fp_payload = json.dumps(
        {"account": account_name, "slot_id": slot_id, "topic_id": topic_id, "title": title, "doi": candidate.get("doi", "")},
        sort_keys=True, ensure_ascii=False,
    )
    return {
        "slot_id": slot_id,
        "topic_id": topic_id,
        "confirmed_title": title,
        "canonical_topic": str(candidate.get("canonical_topic") or title),
        "core_subject": str(candidate.get("core_subject") or candidate.get("domain_tag") or ""),
        "research_question": str(candidate.get("research_question") or candidate.get("angle_tag") or ""),
        "key_method_or_tool": str(candidate.get("key_method_or_tool") or ""),
        "expected_content_scope": str(candidate.get("expected_content_scope") or ""),
        "source_reference": str(candidate.get("doi") or candidate.get("source_url") or ""),
        "duplicate_check_result": "PASS",
        "duplicate_check_version": "upstream-dedup-v1",
        "checked_history_snapshot": history_snapshot_sha256,
        "topic_fingerprint": hashlib.sha256(fp_payload.encode("utf-8")).hexdigest()[:16],
        "confirmation_timestamp": datetime.now().isoformat(),
    }


def _reconcile_or_repair_bundle_plan(
    *,
    run_dir: Path,
    run_id: str,
    account_name: str,
    plan_path: Path,
    saved_plan: list[dict],
    persisted_plan: list[dict],
) -> list[dict]:
    """Reconcile bundle_plan against source_context; auto-rebuild only invalid/corrupted slots."""
    if not isinstance(persisted_plan, list) or len(persisted_plan) != 4:
        raise ResumeError("Saved topic plan is invalid; refusing to mix task plans.")
    dedup_state = _load_dedup_state(run_dir, run_id, account_name)
    slots_state = dedup_state.get("slots", {})
    reconciled: list[dict] = []
    invalid_slots: list[int] = []

    for idx in range(1, 5):
        s_saved = saved_plan[idx - 1]
        s_persisted = persisted_plan[idx - 1]
        if s_persisted == s_saved:
            try:
                reconciled.append(_validate_slot_candidate(idx, s_persisted))
                continue
            except ValueError:
                invalid_slots.append(idx)
                reconciled.append(s_persisted)
                continue
        slot_entry = slots_state.get(str(idx), {})
        retry_count = int(slot_entry.get("retry_count", 0))
        slot_status = slot_entry.get("status", "PENDING")
        has_provenance = (
            retry_count >= 1
            and slot_status in ("RESELECTED", "PASS", "NO_UNIQUE_CONTENT")
            and slot_entry.get("active_candidate") == s_persisted
            and bool(slot_entry.get("rejected_candidates"))
        )
        if has_provenance:
            try:
                reconciled.append(_validate_slot_candidate(idx, s_persisted))
                continue
            except ValueError:
                pass
        invalid_slots.append(idx)
        reconciled.append(s_persisted)

    if not invalid_slots:
        return reconciled

    excluded_topics: set[str] = {
        str(c.get("topic_name", "")).strip()
        for se in slots_state.values()
        for c in se.get("rejected_candidates", [])
        if c.get("topic_name")
    }
    for idx in range(1, 5):
        if idx not in invalid_slots:
            t = str(reconciled[idx - 1].get("topic_name") or "").strip()
            if t:
                excluded_topics.add(t)

    repaired_any = False
    for idx in invalid_slots:
        slot_entry = slots_state[str(idx)]
        existing_repair = slot_entry.get("repaired_candidate")
        if slot_entry.get("repair_status") == "REPAIR_IN_PROGRESS" and isinstance(existing_repair, dict):
            try:
                repaired = _validate_slot_candidate(idx, existing_repair)
                reconciled[idx - 1] = repaired
                t = str(repaired.get("topic_name") or "").strip()
                if t:
                    excluded_topics.add(t)
                continue
            except ValueError:
                pass

        print(f"  [Auto-Repair] Slot {idx} 计划异常或映射失效，保留其他 Slot 成果并自动重建 Slot {idx}...")
        slot_entry["recovery_state"] = "INVALIDATED"
        slot_entry["recovery_attempts"] = int(slot_entry.get("recovery_attempts", 0)) + 1
        _backup_slot_artifacts(run_dir, idx, int(slot_entry.get("retry_count", 0)))
        for ext in ("md", "manifest.json"):
            src_f = run_dir / f"slot{idx}.{ext}"
            if src_f.is_file():
                src_f.unlink()

        repaired = _select_candidate_for_slot(
            idx,
            account_name,
            excluded_topics,
            slot_entry=slot_entry,
            batch_candidates=[b for i_b, b in enumerate(reconciled) if i_b != idx - 1],
            run_id=run_id,
        )
        t = str(repaired.get("topic_name") or "").strip()
        if t:
            excluded_topics.add(t)
        reconciled[idx - 1] = repaired
        slot_entry["repair_status"] = "REPAIR_IN_PROGRESS"
        slot_entry["recovery_state"] = "PLAN_COMMITTED"
        slot_entry["repaired_candidate"] = repaired
        slot_entry["active_candidate"] = repaired
        slot_entry["status"] = "RESELECTED"
        repaired_any = True

    if repaired_any:
        for rev_name in ("review_report.md", "review_report.manifest.json"):
            rev_f = run_dir / rev_name
            if rev_f.is_file():
                rev_f.unlink()
        _save_dedup_state(run_dir, dedup_state)
        _write_run_json(plan_path, reconciled)

    return reconciled


def _validate_slot_candidate(slot: int, item: dict) -> dict:
    """Validate that a bundle_plan item matches its target slot and has required topic metadata."""
    if not isinstance(item, dict):
        raise ValueError(f"[Slot Mapping Error] Slot {slot} candidate must be a dict, got {type(item).__name__}")
    raw_slot = item.get("slot")
    if raw_slot is not None and int(raw_slot) != slot:
        raise ValueError(f"[Slot Mapping Error] Expected slot {slot}, got {raw_slot}")
    if slot == 1:
        if item.get("type") not in (None, "header") and item.get("pillar_id") != "literature_translation":
            raise ValueError(f"[Slot Mapping Error] Slot 1 requires header/literature_translation, got {item.get('type')}/{item.get('pillar_id')}")
    else:
        if item.get("type") == "header" or item.get("pillar_id") == "literature_translation":
            raise ValueError(f"[Slot Mapping Error] Slot {slot} cannot use header/literature_translation candidate")
        topic_name = str(item.get("topic_name") or "").strip()
        if not topic_name:
            pillar_name = str(item.get("pillar_name") or "").strip()
            domain_tag = str(item.get("domain_tag") or "").strip()
            if pillar_name and domain_tag:
                topic_name = f"{pillar_name} — {domain_tag}"
            else:
                raise ValueError(f"[Slot Mapping Error] Slot {slot} is missing topic_name")
        item = dict(item)
        item["topic_name"] = topic_name
    validated = dict(item)
    validated["slot"] = slot
    return validated


def _build_writer_dedup_proxies(
    run_dir: Path,
    bundle_plan: list[dict],
    doi: str,
    bundle_json_path: Path,
) -> list[dict]:
    """Extract metadata/content proxies directly from slot1..slot4 markdown without HTML rendering."""
    proxies: list[dict] = []
    for slot in range(1, 5):
        slot_file = run_dir / f"slot{slot}.md"
        if not slot_file.is_file() or slot_file.stat().st_size < 50:
            raise RuntimeError(f"[Option A Abort] Slot {slot} markdown missing or empty: {slot_file}")
        markdown = slot_file.read_text(encoding="utf-8")
        plan_item = bundle_plan[slot - 1]
        title, digest, _body_md = extract_meta_from_markdown(markdown, plan_item.get("topic_name", f"Slot {slot}"))
        article_doi = doi if slot == 1 else plan_item.get("doi", "")
        proxies.append({
            "slot": slot,
            "type": "header" if slot == 1 else "secondary",
            "title": title,
            "digest": digest,
            "doi": article_doi,
            "source_url": plan_item.get("source_url", ""),
            "source_id": plan_item.get("source_id", ""),
            "source_title": plan_item.get("source_title", ""),
            "topic_name": plan_item.get("topic_name", ""),
            "raw_markdown": markdown,
            "md_body": markdown,
            "bundle_path": str(bundle_json_path) if slot == 1 else "",
        })
    return proxies


def _evaluate_writer_dedup(
    article_proxies: list[dict],
    account_name: str,
) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Check each slot against history_ledger.json AND intra-batch content overlap."""
    preflight: list[dict] = []
    dup_by_slot: dict[int, tuple[dict, str]] = {}
    proxy_by_slot = {int(a["slot"]): a for a in article_proxies}

    for article in article_proxies:
        is_dup, dup_reason = check_duplicate(article, account_name)
        preflight.append({
            "slot": article["slot"],
            "title": article["title"],
            "duplicate": is_dup,
            "reason": dup_reason,
        })
        if is_dup:
            dup_by_slot[int(article["slot"])] = (article, dup_reason)

    use_batch_content_check = bool(getattr(check_duplicate, "_is_real_check_duplicate", False))
    if use_batch_content_check:
        batch_conflicts = check_batch_content_duplicates(article_proxies)
        for bc in batch_conflicts:
            s = int(bc["slot"])
            b_reason = str(bc["reason"])
            if s not in dup_by_slot and s in proxy_by_slot:
                dup_by_slot[s] = (proxy_by_slot[s], b_reason)
                for item in preflight:
                    if int(item["slot"]) == s:
                        item["duplicate"] = True
                        item["reason"] = b_reason
                        break

    dup_articles = [dup_by_slot[s] for s in sorted(dup_by_slot.keys())]
    return preflight, dup_articles


class _PreReviewDedupRequired(Exception):
    """Internal control-flow signal when post-Writer dedup blocks before Editor Reviewer."""

    def __init__(self, preflight: list[dict], dup_articles: list[tuple[dict, str]]):
        super().__init__("PRE_REVIEW_DEDUP_REQUIRED")
        self.preflight = preflight
        self.dup_articles = dup_articles


def _call_orchestrate_daily_bundle_compat(**kwargs):
    fn = orchestrate_daily_bundle
    call_kwargs = dict(kwargs)
    try:
        params = inspect.signature(fn).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not has_varkw:
            call_kwargs = {k: v for k, v in call_kwargs.items() if k in params}
    except (ValueError, TypeError):
        pass
    return fn(**call_kwargs)


def _run_stage6_dedup_cycle(
    *,
    run_dir: Path,
    run_id: str,
    account_name: str,
    bundle_plan: list[dict],
    plan_path: Path,
    paper_dir: Path,
    bundle_json_path: Path,
    assets_manifest: dict,
    assets_manifest_path: Path,
    fig_cdn_map: dict,
    doi: str,
    update_appmsgid: str | None,
    run_store,
    use_workers: bool,
    context_translation_enabled: bool | None = None,
    dual_channel_enabled: bool | None = None,
) -> tuple[list[dict], dict]:
    if context_translation_enabled is None or dual_channel_enabled is None:
        _feats = load_account_pipeline_features(account_name)
        if context_translation_enabled is None:
            context_translation_enabled = _feats["context_translation_enabled"]
        if dual_channel_enabled is None:
            dual_channel_enabled = _feats["dual_channel_enabled"]

    dedup_state = _load_dedup_state(run_dir, run_id, account_name)
    rejected_topics: set[str] = {
        str(c.get("topic_name", ""))
        for slot_entry in dedup_state.get("slots", {}).values()
        for c in slot_entry.get("rejected_candidates", [])
        if c.get("topic_name")
    }
    lease_file = run_dir / ".run-lease.json"
    articles_data = []
    worker_summary = {}
    max_loop_rounds = (dedup_state.get("max_retries", 4) + 1) * 4

    def _replace_duplicate_slots(
        *,
        dup_articles: list[tuple[dict, str]],
        preflight: list[dict],
        preflight_path: Path,
        dedup_round: int,
    ) -> None:
        _write_run_json(preflight_path, {"status": "FAIL", "articles": preflight})
        max_r = int(dedup_state.get("max_retries", 4))
        exhausted = [
            (art, reason) for art, reason in dup_articles
            if int(dedup_state["slots"][str(art["slot"])]["retry_count"]) >= max_r
        ]
        if exhausted:
            dedup_state["status"] = "NO_UNIQUE_CONTENT"
            for art, reason in exhausted:
                dedup_state["slots"][str(art["slot"])]["status"] = "NO_UNIQUE_CONTENT"
                dedup_state["slots"][str(art["slot"])]["last_failure_reason"] = reason
            _save_dedup_state(run_dir, dedup_state)
            _write_run_json(preflight_path, {"status": "NO_UNIQUE_CONTENT", "articles": preflight})
            first_art, first_reason = exhausted[0]
            raise RuntimeError(
                f"NO_UNIQUE_CONTENT: Slot {first_art['slot']} '{first_art['title']}' failed dedup after {max_r + 1} attempts:\n{first_reason}"
            )

        used_topics = {str(item.get("topic_name", "")) for item in bundle_plan} | rejected_topics
        for dup_art, dup_reason in dup_articles:
            s = int(dup_art["slot"])
            slot_entry = dedup_state["slots"][str(s)]
            s_retry = int(slot_entry["retry_count"])
            print(f"  [Dedup 重选] Slot {s} 命中去重，保留其余 Slot 并重新选题 (第 {s_retry + 1}/{max_r} 次重选)...")
            old_topic = str(bundle_plan[s - 1].get("topic_name", ""))
            old_doi = str(bundle_plan[s - 1].get("doi", ""))
            rejected_topics.add(old_topic)
            slot_entry["rejected_candidates"].append({
                "title": dup_art["title"],
                "topic_name": old_topic,
                "doi": old_doi,
            })
            slot_entry["last_failure_reason"] = dup_reason
            avoid_titles = list(slot_entry.get("dedup_avoid_titles") or [])
            if dup_art.get("title") and dup_art["title"] not in avoid_titles:
                avoid_titles.append(str(dup_art["title"]).strip())
            for match in re.findall(r"[《'\"]([^《》'\"]{6,80})[》'\"]", str(dup_reason or "")):
                cleaned_m = match.strip()
                if cleaned_m and cleaned_m not in avoid_titles:
                    avoid_titles.append(cleaned_m)
            slot_entry["dedup_avoid_titles"] = avoid_titles[-20:]
            _backup_slot_artifacts(run_dir, s, s_retry)
            for ext in ("md", "manifest.json"):
                src_f = run_dir / f"slot{s}.{ext}"
                if src_f.is_file():
                    src_f.unlink()
            try:
                replacement = _select_candidate_for_slot(
                    s,
                    account_name,
                    used_topics,
                    batch_candidates=[b for i_b, b in enumerate(bundle_plan) if i_b != s - 1],
                    run_id=run_id,
                )
            except RuntimeError:
                _restore_slot_artifacts(run_dir, s, s_retry)
                raise
            new_doi = str(replacement.get("doi", ""))
            try:
                _prepare_slot_literature_if_needed(
                    old_doi=old_doi, new_doi=new_doi, slot=s,
                    project_root=os.path.abspath("."), paper_dir=paper_dir,
                    account_name=account_name,
                )
            except Exception:
                _restore_slot_artifacts(run_dir, s, s_retry)
                raise
            replacement["dedup_avoid_titles"] = list(slot_entry.get("dedup_avoid_titles") or [])
            bundle_plan[s - 1] = replacement
            used_topics.add(str(replacement.get("topic_name", "")))
            slot_entry["retry_count"] = s_retry + 1
            slot_entry["active_candidate"] = replacement
            slot_entry["active_doi"] = new_doi
            slot_entry["status"] = "RESELECTED"
            if lease_file.is_file():
                release_candidate_reservations(run_id, slot=s)

        if lease_file.is_file():
            reserve_payload = [dict(item) for item in bundle_plan]
            if reserve_payload and doi:
                reserve_payload[0]["doi"] = doi
            reserve_bundle_candidates(reserve_payload, account_name, run_id, lease_path=lease_file)
        dedup_state["status"] = "RESELECTED"
        _save_dedup_state(run_dir, dedup_state)
        _write_run_json(plan_path, bundle_plan)
        for rev_name in ("review_report.md", "review_report.manifest.json"):
            rev_f = run_dir / rev_name
            if rev_f.is_file():
                (run_dir / f"{rev_f.stem}.dedup_r{dedup_round}{rev_f.suffix}").write_bytes(rev_f.read_bytes())
                rev_f.unlink()

    for dedup_round in range(max_loop_rounds):
        worker_summary_path = run_dir / "worker_summary.json"
        worker_signature = run_store.signature({
            "contract": "writer-review-stage-v3",
            "account": account_name,
            "context_translation_enabled": bool(context_translation_enabled),
            "dual_channel_enabled": bool(dual_channel_enabled),
            "bundle_plan": bundle_plan,
            "bundle_sha256": file_sha256(bundle_json_path),
            "assets_manifest_sha256": file_sha256(assets_manifest_path),
        })
        run_store.start_stage(
            "WRITER_AND_REVIEW",
            worker_signature,
            {
                "slot_count": len(bundle_plan),
                "dedup_round": dedup_round,
                "dual_channel_enabled": bool(dual_channel_enabled),
                "context_translation_enabled": bool(context_translation_enabled),
            },
        )
        if not use_workers or not HAS_OPENCODE:
            raise RuntimeError("Governed OpenCode Writer/Reviewer workers are required; no degraded draft is permitted.")
        preflight_path = run_dir / "preflight_report.json"
        hook_state: dict = {"ran": False, "preflight": [], "pre_review_sig": None, "pre_review_hashes": {}}

        def _pre_review_dedup_hook(_writer_res: dict, _target_dir: Path) -> None:
            print("  [Writer 后去重校验] 在总编 Reviewer 与 HTML 排版之前执行正文/同批次去重校验...")
            pre_review_proxies = _build_writer_dedup_proxies(run_dir, bundle_plan, doi, bundle_json_path)
            pre_review_sig = run_store.signature({
                "dedup_contract": "post-writer-pre-review-dedup-v3",
                "slot_hashes": [file_sha256(run_dir / f"slot{i}.md") for i in range(1, 5)],
            })
            run_store.start_stage(
                "DEDUPE_AND_PREFLIGHT",
                pre_review_sig,
                {"article_count": len(pre_review_proxies), "dedup_round": dedup_round, "phase": "pre_review"},
            )
            pf, dups = _evaluate_writer_dedup(pre_review_proxies, account_name)
            hook_state["ran"] = True
            hook_state["preflight"] = pf
            hook_state["pre_review_sig"] = pre_review_sig
            hook_state["pre_review_hashes"] = {i: file_sha256(run_dir / f"slot{i}.md") for i in range(1, 5)}
            if dups:
                raise _PreReviewDedupRequired(pf, dups)

        try:
            for idx in range(len(bundle_plan)):
                bundle_plan[idx] = _validate_slot_candidate(idx + 1, bundle_plan[idx])
            worker_summary = _call_orchestrate_daily_bundle_compat(
                project_root=os.path.abspath("."),
                bundle_plan=bundle_plan,
                target_dir=run_dir,
                paper_bundle_path=bundle_json_path,
                figures_cdn_map=fig_cdn_map,
                writer_timeout=360,
                reviewer_timeout=480,
                checkpoint_store=run_store,
                context_translation_enabled=bool(context_translation_enabled),
                dual_channel_enabled=bool(dual_channel_enabled),
                pre_review_validator=_pre_review_dedup_hook,
            )
        except _PreReviewDedupRequired as dedup_hit:
            _replace_duplicate_slots(
                dup_articles=dedup_hit.dup_articles,
                preflight=dedup_hit.preflight,
                preflight_path=preflight_path,
                dedup_round=dedup_round,
            )
            continue
        except Exception:
            for slot_key, slot_entry in dedup_state.get("slots", {}).items():
                if slot_entry.get("status") == "RESELECTED":
                    _restore_slot_artifacts(run_dir, int(slot_key), max(0, slot_entry.get("retry_count", 1) - 1))
            raise

        if not hook_state["ran"]:
            pre_review_proxies = _build_writer_dedup_proxies(run_dir, bundle_plan, doi, bundle_json_path)
            pre_review_sig = run_store.signature({
                "dedup_contract": "post-writer-pre-review-dedup-v3",
                "slot_hashes": [file_sha256(run_dir / f"slot{i}.md") for i in range(1, 5)],
            })
            run_store.start_stage(
                "DEDUPE_AND_PREFLIGHT",
                pre_review_sig,
                {"article_count": len(pre_review_proxies), "dedup_round": dedup_round, "phase": "post_writer_fallback"},
            )
            preflight, dup_articles = _evaluate_writer_dedup(pre_review_proxies, account_name)
            if dup_articles:
                _replace_duplicate_slots(
                    dup_articles=dup_articles,
                    preflight=preflight,
                    preflight_path=preflight_path,
                    dedup_round=dedup_round,
                )
                continue
            pre_review_hashes = {i: file_sha256(run_dir / f"slot{i}.md") for i in range(1, 5)}
        else:
            preflight = hook_state["preflight"]
            pre_review_sig = hook_state["pre_review_sig"]
            pre_review_hashes = hook_state["pre_review_hashes"]
        _write_run_json(worker_summary_path, worker_summary)

        report_file = run_dir / "review_report.md"
        if not report_file.is_file():
            raise RuntimeError(f"[REVIEW GATE BLOCKED] reason=MISSING_REPORT path={report_file}")
        report_text = report_file.read_text(encoding="utf-8", errors="replace")
        verdicts = re.findall(r"(?im)^\s*AUDIT_STATUS:\s*(PASS|FAIL)\s*$", report_text)
        review_state_file = run_dir / "review_state.json"
        if review_state_file.is_file():
            try:
                rstate = json.loads(review_state_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"[REVIEW GATE BLOCKED] reason=CORRUPT_REVIEW_STATE error={exc}") from exc
            overall_status = rstate.get("overall_status")
            slots_map = rstate.get("slots", {})
            failing_slots = []
            for slot in range(1, 5):
                slot_file = run_dir / f"slot{slot}.md"
                if not slot_file.is_file():
                    failing_slots.append(f"slot{slot}:MISSING_FILE")
                    continue
                s_entry = slots_map.get(str(slot), {})
                if s_entry.get("status") != "REVIEW_PASS":
                    failing_slots.append(f"slot{slot}:{s_entry.get('status', 'MISSING_STATUS')}")
                elif s_entry.get("article_sha256") != file_sha256(slot_file):
                    failing_slots.append(f"slot{slot}:HASH_MISMATCH")
            if overall_status != "REVIEW_PASS" or failing_slots or verdicts != ["PASS"]:
                raise RuntimeError(
                    f"[REVIEW GATE BLOCKED] status={overall_status} verdicts={verdicts} "
                    f"failing_slots={failing_slots}"
                )
        elif verdicts != ["PASS"]:
            raise RuntimeError(f"[REVIEW GATE BLOCKED] reason=INVALID_VERDICT verdicts={verdicts}")
        worker_outputs = [worker_summary_path, report_file]
        for slot in range(1, 5):
            slot_file = run_dir / f"slot{slot}.md"
            slot_manifest = run_dir / f"slot{slot}.manifest.json"
            if not slot_file.is_file() or not slot_manifest.is_file():
                raise RuntimeError(f"Writer slot {slot} lacks output or validation manifest.")
            worker_outputs.extend([slot_file, slot_manifest])
            review_signature = run_store.signature({
                "writer_output_sha256": file_sha256(slot_file),
                "review_report_sha256": file_sha256(report_file),
            })
            run_store.checkpoint_article_stage(
                slot, "REVIEW", "COMPLETED", review_signature, [slot_file, report_file],
                {"verdict": "PASS"},
            )
        translation_dir = paper_dir / "translation"
        for path in (translation_dir / "full_translation.md",
                     translation_dir / "figure_captions_zh.md",
                     translation_dir / "translation_manifest.json",
                     translation_dir / "translation_review.md"):
            if path.is_file():
                worker_outputs.append(path)
        if not run_store.can_reuse_stage("WRITER_AND_REVIEW", worker_signature):
            run_store.complete_stage(
                "WRITER_AND_REVIEW", worker_signature, worker_outputs,
                {"review_report": str(report_file), "audit_status": "PASS", "writer_slots": 4},
            )
        print("  [审核通过] 已确认唯一显式 AUDIT_STATUS: PASS (4 篇待终检及排版)。")

        # Lightweight post-Reviewer guard BEFORE HTML rendering ONLY if Reviewer repair changed any slot text.
        post_review_hashes = {i: file_sha256(run_dir / f"slot{i}.md") for i in range(1, 5)}
        changed_slots = [i for i in range(1, 5) if post_review_hashes[i] != pre_review_hashes[i]]
        if changed_slots:
            print(f"  [审后轻量终检] 检测到 Reviewer 修复修改了 Slot {changed_slots}，在 HTML 排版前复核正文去重...")
            post_proxies = _build_writer_dedup_proxies(run_dir, bundle_plan, doi, bundle_json_path)
            preflight, dup_articles = _evaluate_writer_dedup(post_proxies, account_name)
            if dup_articles:
                _replace_duplicate_slots(
                    dup_articles=dup_articles,
                    preflight=preflight,
                    preflight_path=preflight_path,
                    dedup_round=dedup_round,
                )
                continue

        dedup_state["status"] = "PASS"
        for slot_entry in dedup_state.get("slots", {}).values():
            slot_entry["status"] = "PASS"
        _save_dedup_state(run_dir, dedup_state)
        _write_run_json(preflight_path, {"status": "PASS", "articles": preflight})
        run_store.complete_stage(
            "DEDUPE_AND_PREFLIGHT",
            pre_review_sig,
            [preflight_path],
            {"articles": 4, "status": "PASS", "changed_after_review": changed_slots},
        )

        # Render once and persist the exact HTML payload for subsequent stages.
        print("  [排版渲染] 正在渲染微信图文 HTML 载荷 (4 篇)...")
        prepared_path = run_dir / "prepared_articles.json"
        collections_path = Path("config/collections.json")
        collections_sha = file_sha256(collections_path) if collections_path.is_file() else "missing"
        assembly_signature = run_store.signature({
            "contract": "article-assembly-v2",
            "slot_hashes": [file_sha256(run_dir / f"slot{i}.md") for i in range(1, 5)],
            "asset_manifest_sha256": file_sha256(assets_manifest_path),
            "collections_config_sha256": collections_sha,
            "renderer": "render_wechat-v4",
        })
        if run_store.can_reuse_stage("ARTICLE_ASSEMBLY", assembly_signature):
            articles_data = json.loads(prepared_path.read_text(encoding="utf-8"))
            if not isinstance(articles_data, list) or len(articles_data) != 4:
                raise ResumeError("Prepared article artifact must contain exactly four entries.")
            print("  [Resume] Reusing hash-verified prepared HTML payloads.")
        else:
            run_store.start_stage("ARTICLE_ASSEMBLY", assembly_signature, {"slots": 4})
            articles_data = []
            for slot in range(1, 5):
                slot_file = run_dir / f"slot{slot}.md"
                if not slot_file.is_file() or slot_file.stat().st_size < 50:
                    raise RuntimeError(f"[Option A Abort] Slot {slot} markdown missing or empty: {slot_file}")
                markdown = slot_file.read_text(encoding="utf-8")
                plan_item = bundle_plan[slot - 1]
                title, digest, body_md = extract_meta_from_markdown(markdown, plan_item.get("topic_name", f"Slot {slot}"))
                pillar_id = extract_collection_pillar_id(markdown, plan_item.get("collection_pillar_id"))
                if slot == 1:
                    from scripts.figure_caption_contract import ensure_slot1_authentic_metadata_card
                    bundle_meta = (
                        _load_run_json(bundle_json_path).get("meta")
                        if bundle_json_path and bundle_json_path.is_file()
                        else {}
                    ) or {}
                    body_md = ensure_slot1_authentic_metadata_card(body_md, bundle_meta)
                html_body = render(body_md, metadata={"account_key": account_name, "pillar_id": pillar_id})
                cover = (assets_manifest.get("covers") or {}).get(f"slot{slot}") or {
                    "file_id": "", "cdn_url": "", "cover_name": "",
                }
                article_doi = doi if slot == 1 else plan_item.get("doi", "")
                bundle_ref = str(bundle_json_path) if slot == 1 else ""
                taxonomy_pillar = "literature_translation" if slot == 1 else plan_item.get("pillar_id", pillar_id)
                tags = {
                    "domain_tag": plan_item.get("domain_tag", ""),
                    "angle_tag": plan_item.get("angle_tag", ""),
                    "headline_syntax": plan_item.get("headline_syntax", ""),
                    "sentiment_archetype": plan_item.get("sentiment_archetype", ""),
                }
                required_chars = 1500 if slot == 1 else 1000
                actual_chars = count_chinese_chars(html_body)
                if actual_chars < required_chars:
                    raise AssertionError(f"Slot {slot} has {actual_chars} Chinese characters; requires {required_chars}.")
                articles_data.append({
                    "slot": slot, "type": "header" if slot == 1 else "secondary",
                    "pillar_id": pillar_id, "taxonomy_pillar_id": taxonomy_pillar,
                    "topic_name": plan_item.get("topic_name", ""),
                    "micro_tags": tags, "title": title, "digest": digest, "doi": article_doi,
                    "md_body": markdown, "raw_markdown": markdown, "bundle_path": bundle_ref, "html_body": html_body,
                    "file_id": cover["file_id"], "cdn_url": cover["cdn_url"],
                    "cover_name": cover["cover_name"], "strict_zero_reuse": not bool(update_appmsgid),
                })
            _write_run_json(prepared_path, articles_data)
            for article in articles_data:
                slot_file = run_dir / f"slot{article['slot']}.md"
                article_sig = run_store.signature({
                    "slot_sha256": file_sha256(slot_file),
                    "prepared_html_sha256": run_store.signature(article["html_body"]),
                    "collections_config_sha256": collections_sha,
                })
                run_store.checkpoint_article_stage(
                    article["slot"], "ASSEMBLY", "COMPLETED", article_sig, [slot_file, prepared_path],
                    {"title": article["title"]},
                )
            run_store.complete_stage(
                "ARTICLE_ASSEMBLY", assembly_signature, [prepared_path],
                {"article_count": len(articles_data), "payload_sha256": file_sha256(prepared_path)},
            )
        break
    return articles_data, worker_summary

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--account", default="guoke_lowcarbon", help="Account identifier")
    parser.add_argument("--no-workers", action="store_true", help="Deprecated fail-closed option; the resumable pipeline requires governed Workers")
    parser.add_argument("--update-appmsgid", default=None, help="Optional existing draft appmsgid to update in-place (requires --allow-draft-update)")
    parser.add_argument("--allow-draft-update", action="store_true", help="Explicit authorization for an independent sub=update task; disabled by default")
    parser.add_argument("--force-fresh-harvest", action="store_true", help="Force live Stage 1 discovery")
    parser.add_argument("--resume-run", default=None, help="Explicit run_id or exact run directory to resume")
    parser.add_argument("--skip-collections", action="store_true", help="Skip native collection assignment")
    parser.add_argument("--use-api-draft", action="store_true", help="Create draft via WeChat Official Account API (no Edge/CDP)")
    args = parser.parse_args()

    run_daily_pipeline(
        account_name=args.account,
        use_workers=not args.no_workers,
        update_appmsgid=args.update_appmsgid,
        force_fresh_harvest=args.force_fresh_harvest,
        resume_run=args.resume_run,
        skip_collections=bool(getattr(args, "skip_collections", False)),
        use_api_draft=True if getattr(args, "use_api_draft", False) else None,
        allow_draft_update=bool(getattr(args, "allow_draft_update", False)),
    )


