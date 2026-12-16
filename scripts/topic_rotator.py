"""UCB Multi-Armed Bandit Topic Rotator & Secondary Slot Optimizer (v3.0)
==========================================================================
Enforces Requirement 6:
1. Slot 1 (Header Article) is PERMANENTLY LOCKED to `literature_translation`
   (3-Stage Top-Journal Literature Direct-Translation Review).
2. Slots 2–4 (Secondary Articles) are dynamically selected and optimized by
   the account-specific Upper Confidence Bound (UCB1) Machine Learning model
   fed by weekly WeChat backend analytics (`scripts/analytics_collector.py`).
"""
from __future__ import annotations
import json
import math
import random
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Any, Optional

TAXONOMY_FILE = Path("config/topics_taxonomy.json")
ANALYTICS_DIR = Path("data/analytics")
LEARNING_STATE_FILE = ANALYTICS_DIR / "topic_learning_state.json"
EDITORIAL_DIR = Path("data/editorial")

COLLECTION_PILLAR_MAP = {
    "literature_translation": "literature_manuscript",
    "github_opensource": "scientific_agents",
    "global_tech_news": "industrial_rd",
    "domestic_science_news": "computational_chemistry",
    "policy_interpretation": "research_data",
    "academic_gossip_trends": "scientific_ml",
    "scientific_agents": "scientific_agents",
    "computational_chemistry": "computational_chemistry",
    "multiscale_simulation": "multiscale_simulation",
    "scientific_ml": "scientific_ml",
    "research_data": "research_data",
    "literature_manuscript": "literature_manuscript",
    "industrial_rd": "industrial_rd",
}


def load_taxonomy() -> dict:
    if not TAXONOMY_FILE.exists():
        raise FileNotFoundError(f"Missing {TAXONOMY_FILE}")
    return json.loads(TAXONOMY_FILE.read_text(encoding="utf-8"))


def load_learning_state(state_path: Path | None = None) -> dict:
    """Fail-open loader for live weekly UCB weights in data/analytics/topic_learning_state.json."""
    path = state_path or LEARNING_STATE_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_account_weights(
    taxonomy: dict,
    account_key: str,
    learning_state_path: Path | None = None,
) -> dict:
    state = load_learning_state(learning_state_path)
    if state:
        state_acc = (state.get("account_tag_weights") or {}).get(account_key)
        if isinstance(state_acc, dict) and state_acc:
            return state_acc
        state_global = state.get("tag_weights")
        if isinstance(state_global, dict) and state_global:
            return state_global
    acc_weights = taxonomy.get("account_tag_weights", {}).get(account_key)
    if acc_weights:
        return acc_weights
    return taxonomy.get("tag_weights", {})


def get_account_domain_tags(pillar: dict, account_key: str) -> List[str]:
    if "guoke" in account_key and pillar.get("domain_tags_guoke"):
        return pillar["domain_tags_guoke"]
    if "guoke" not in account_key and pillar.get("domain_tags_chenghue"):
        return pillar["domain_tags_chenghue"]
    return pillar.get("domain_tags", ["前沿科研突破"])


def calculate_ucb_score(
    tag: str,
    tag_type: str,
    weights_data: dict,
    total_rounds: int,
    c: float = 0.85,
    tie_breaker: float = 0.0,
) -> float:
    """Computes Upper Confidence Bound (UCB1): Exploitation (avg_reward) + Exploration."""
    stats = weights_data.get(tag_type, {}).get(tag, {"impressions": 0, "avg_reward": 0.65})
    impressions = stats.get("impressions", 0)
    mean_reward = stats.get("avg_reward", 0.65)
    # Unexplored tags get a strong exploration bonus so every tag is sampled over time
    if impressions <= 0:
        exploration = c * math.sqrt(math.log(max(total_rounds, 3)) / 0.8)
    else:
        exploration = c * math.sqrt(math.log(max(total_rounds, 3)) / impressions)
    return round(mean_reward + exploration + tie_breaker, 6)


def generate_daily_editorial_plan(
    account_key: str = "guoke_lowcarbon",
    day_index: int | None = None,
    rank_offset: int = 0,
) -> dict:
    """Generates the daily 4-article editorial plan:
    - Slot 1: Permanently locked to `literature_translation` (Literature Review).
    - Slots 2-4: Dynamically ranked and selected via account-specific UCB1 weights.
    """
    taxonomy = load_taxonomy()
    pillars = taxonomy["pillars"]
    weights = get_account_weights(taxonomy, account_key)

    total_rounds = sum(
        sum(v.get("impressions", 0) for v in category.values())
        for category in weights.values()
        if isinstance(category, dict)
    ) or 12

    today = datetime.now()
    if day_index is None:
        day_index = today.timetuple().tm_yday

    # Deterministic daily micro-jitter for tie-breaking among equally unexplored tags
    rng = random.Random(day_index * 100 + (1 if "guoke" in account_key else 2) + rank_offset * 17)

    # 1. Permanently Lock Header Pillar (Slot 1) to `literature_translation`
    header_pillar = next(
        (p for p in pillars if p["id"] == "literature_translation"),
        pillars[0],
    )
    h_domains = get_account_domain_tags(header_pillar, account_key)
    best_h_domain = max(
        h_domains,
        key=lambda t: calculate_ucb_score(t, "domain_tags", weights, total_rounds, tie_breaker=rng.uniform(0, 0.02)),
    )
    best_h_angle = max(
        header_pillar["angle_tags"],
        key=lambda t: calculate_ucb_score(t, "angle_tags", weights, total_rounds, tie_breaker=rng.uniform(0, 0.02)),
    )
    best_h_syntax = max(
        header_pillar["headline_syntaxes"],
        key=lambda t: calculate_ucb_score(t, "headline_syntaxes", weights, total_rounds, tie_breaker=rng.uniform(0, 0.02)),
    )
    best_h_sentiment = max(
        header_pillar["sentiment_archetypes"],
        key=lambda t: calculate_ucb_score(t, "sentiment_archetypes", weights, total_rounds, tie_breaker=rng.uniform(0, 0.02)),
    )

    selected_slots: List[Dict[str, Any]] = [
        {
            "slot": 1,
            "type": "header",
            "pillar_id": "literature_translation",
            "collection_pillar_id": "literature_manuscript",
            "pillar_name": header_pillar["name"],
            "domain_tag": best_h_domain,
            "angle_tag": best_h_angle,
            "headline_syntax": best_h_syntax,
            "sentiment_archetype": best_h_sentiment,
            "target_word_count": 2800,
            "cover_ratio": "2.35:1",
            "has_math_cards": True,
            "selection_mode": "LOCKED_LITERATURE_REVIEW",
        }
    ]

    # 2. Rank Secondary Candidate Pillars by Account-Specific UCB Score
    secondary_candidates = [p for p in pillars if p["id"] != "literature_translation"]
    scored_pillars = []
    for p in secondary_candidates:
        p_ucb = calculate_ucb_score(
            p["id"],
            "pillars",
            weights,
            total_rounds,
            tie_breaker=rng.uniform(0, 0.03),
        )
        scored_pillars.append((p_ucb, p))

    scored_pillars.sort(key=lambda x: x[0], reverse=True)
    # Select top 3 secondary pillars
    chosen_secondary = [p for _, p in scored_pillars[:3]]

    # 3. For each Secondary Slot (Slots 2, 3, 4), optimize 4D micro-tags via UCB.
    #    Domain tags are reusable across days; only enforce same-day intra-bundle uniqueness.
    used_secondary_domains: set[str] = set()
    for i, (p_score, pillar) in enumerate(scored_pillars[:3], start=2):
        s_domains = get_account_domain_tags(pillar, account_key)
        # If rank_offset > 0 (e.g., retry on dedup collision), rotate tag choice
        sorted_domains = sorted(
            s_domains,
            key=lambda t: calculate_ucb_score(t, "domain_tags", weights, total_rounds, tie_breaker=rng.uniform(0, 0.02)),
            reverse=True,
        )
        sorted_angles = sorted(
            pillar["angle_tags"],
            key=lambda t: calculate_ucb_score(t, "angle_tags", weights, total_rounds, tie_breaker=rng.uniform(0, 0.02)),
            reverse=True,
        )
        sorted_syntaxes = sorted(
            pillar["headline_syntaxes"],
            key=lambda t: calculate_ucb_score(t, "headline_syntaxes", weights, total_rounds, tie_breaker=rng.uniform(0, 0.02)),
            reverse=True,
        )
        sorted_sentiments = sorted(
            pillar["sentiment_archetypes"],
            key=lambda t: calculate_ucb_score(t, "sentiment_archetypes", weights, total_rounds, tie_breaker=rng.uniform(0, 0.02)),
            reverse=True,
        )

        # Pick first domain_tag not already used in today's secondary slots
        s_domain = sorted_domains[rank_offset % len(sorted_domains)]
        chosen_domain_idx = rank_offset % len(sorted_domains)
        for cand_idx in range(len(sorted_domains)):
            probe_idx = (rank_offset + cand_idx) % len(sorted_domains)
            cand_domain = sorted_domains[probe_idx]
            if cand_domain in used_secondary_domains:
                continue
            s_domain = cand_domain
            chosen_domain_idx = probe_idx
            break

        used_secondary_domains.add(s_domain)
        angle_idx = (rank_offset + chosen_domain_idx) % len(sorted_angles)
        s_angle = sorted_angles[angle_idx]
        s_syntax = sorted_syntaxes[(rank_offset + chosen_domain_idx) % len(sorted_syntaxes)]
        s_sentiment = sorted_sentiments[(rank_offset + chosen_domain_idx) % len(sorted_sentiments)]

        d_score = calculate_ucb_score(s_domain, "domain_tags", weights, total_rounds)

        selected_slots.append({
            "slot": i,
            "type": "secondary",
            "pillar_id": pillar["id"],
            "collection_pillar_id": COLLECTION_PILLAR_MAP.get(pillar["id"], "research_data"),
            "pillar_name": pillar["name"],
            "topic_name": f"{pillar['name']} — {s_domain}",
            "domain_tag": s_domain,
            "angle_tag": s_angle,
            "headline_syntax": s_syntax,
            "sentiment_archetype": s_sentiment,
            "micro_tags": {
                "domain": s_domain,
                "angle": s_angle,
                "headline_syntax": s_syntax,
                "sentiment_archetype": s_sentiment,
            },
            "ucb_score": round(p_score, 4),
            "ucb_pillar_score": round(p_score, 4),
            "ucb_domain_score": round(d_score, 4),
            "sample_count": int(((weights.get("pillars") or {}).get(pillar["id"]) or {}).get("impressions", 0)),
            "target_word_count": 1350,
            "cover_ratio": "1:1",
            "has_math_cards": pillar["id"] in ["github_opensource", "domestic_science_news"],
            "selection_mode": "UCB_ML_OPTIMIZED",
            "candidate_kind": "taxonomy_direction",
            "source_backed": False,
        })

    plan = {
        "date": today.strftime("%Y-%m-%d"),
        "account_key": account_key,
        "total_articles": 4,
        "header_pillar": header_pillar["name"],
        "header_mode": "LOCKED_LITERATURE_REVIEW",
        "secondary_mode": "UCB_ML_BANDIT",
        "total_historical_rounds": total_rounds,
        "slots": selected_slots,
    }

    EDITORIAL_DIR.mkdir(parents=True, exist_ok=True)
    plan_file_acc = EDITORIAL_DIR / f"plan_{today.strftime('%Y%m%d')}_{account_key}.json"
    plan_file_acc.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    plan_file_default = EDITORIAL_DIR / f"plan_{today.strftime('%Y%m%d')}.json"
    plan_file_default.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[TopicRotator v3.0] Plan generated for '{account_key}': "
        f"Slot 1 LOCKED=[{header_pillar['name']}], "
        f"Slots 2-4 UCB=[{', '.join(s['pillar_id'] + ':' + s['domain_tag'][:10] for s in selected_slots[1:])}]"
    )
    return plan


def _apply_strategy_to_slots(
    account_key: str,
    slots: list[dict],
    strategy_plan_path: Path | None,
) -> list[dict]:
    """Apply weekly_topic_plan.json (manual weights, exclusions, custom topics,
    and non-expired automatic scores) to Slots 2-4 only. Slot 1 is never touched.
    """
    if not slots or strategy_plan_path is None:
        return slots
    try:
        from scripts.weekly_topic_plan import load_effective_strategy
    except ImportError:
        from weekly_topic_plan import load_effective_strategy

    strat = load_effective_strategy(account_key, plan_path=strategy_plan_path)
    if not strat.get("loaded"):
        return slots

    header = slots[0]
    secondary = list(slots[1:])
    excluded = strat.get("excluded_topic_ids", set())
    twm = strat.get("topic_weight_multipliers", {})
    swm = strat.get("slot_weight_multipliers", {})
    auto_valid = strat.get("automatic_valid", False)
    auto_slots = strat.get("automatic_slots", {})
    custom_topics = strat.get("custom_topics", [])

    used_ids: set[str] = set()
    updated_secondary: list[dict] = []
    for idx, base_slot in enumerate(secondary, start=2):
        s_key = str(idx)
        slot_mults = swm.get(s_key, {})

        # Build candidate pool: existing secondary slots + eligible custom topics
        candidates: list[tuple[float, dict]] = []
        for cand in secondary:
            tid = str(cand.get("pillar_id") or "")
            if tid in excluded:
                continue
            raw_cand_score = cand.get("ucb_score")
            if raw_cand_score is None:
                raw_cand_score = cand.get("ucb_pillar_score", 0.5)
            score = float(raw_cand_score)
            if auto_valid:
                for auto_item in auto_slots.get(s_key, []):
                    if auto_item.get("topic_id") == tid:
                        score = max(score, float(auto_item.get("score", score)))
            mult = slot_mults.get(tid, twm.get(tid, 1.0))
            eff_score = score * float(mult)
            if tid in used_ids:
                eff_score *= 0.25
            candidates.append((eff_score, dict(cand)))

        for ct in custom_topics:
            tid = ct["topic_id"]
            if tid in excluded or idx not in ct.get("allowed_slots", []):
                continue
            mult = slot_mults.get(tid, twm.get(tid, 1.0))
            eff_score = 0.75 * float(mult)
            if tid in used_ids:
                eff_score *= 0.25
            ct_slot = dict(base_slot)
            ct_domain = ct["keywords"][0] if ct.get("keywords") else ct["name"]
            ct_slot.update({
                "slot": idx,
                "pillar_id": tid,
                "collection_pillar_id": tid,
                "pillar_name": ct["name"],
                "topic_id": tid,
                "topic_name": ct["name"],
                "description": ct["description"],
                "keywords": ct.get("keywords", []),
                "account_ids": ct.get("account_ids", []),
                "generation_guidance": ct.get("generation_guidance", ""),
                "is_custom": True,
                "domain_tag": ct_domain,
                "angle_tag": "即时资讯与岗位汇总",
                "headline_syntax": "直白资讯汇总型（严禁使用避坑/指南/划重点等误导词）",
                "sentiment_archetype": "清晰实用型",
                "micro_tags": {
                    "domain": ct_domain,
                    "angle": "即时资讯与岗位汇总",
                    "headline_syntax": "直白资讯汇总型（严禁使用避坑/指南/划重点等误导词）",
                    "sentiment_archetype": "清晰实用型",
                },
            })
            candidates.append((eff_score, ct_slot))

        if not candidates:
            updated_secondary.append(base_slot)
            continue

        # Never repeat the same topic/pillar across Slots 2-4 on the same day
        # when unused candidates are available (even if a manual multiplier is high).
        unused_candidates = [
            item for item in candidates
            if str(item[1].get("pillar_id") or "") not in used_ids
        ]
        pool = unused_candidates if unused_candidates else candidates
        pool.sort(key=lambda x: x[0], reverse=True)
        chosen = pool[0][1]
        chosen["slot"] = idx
        chosen["strategy_applied"] = True
        chosen["strategy_score"] = round(pool[0][0], 4)
        used_ids.add(str(chosen.get("pillar_id") or ""))
        updated_secondary.append(chosen)

    return [header] + updated_secondary


def select_daily_bundle(
    k_sub: int = 3,
    account_key: str = "guoke_lowcarbon",
    rank_offset: int = 0,
    strategy_plan_path: Path | None = None,
) -> list[dict]:
    """Compatibility wrapper used by the daily-draft pipeline."""
    if k_sub < 1 or k_sub > 3:
        raise ValueError("The current daily bundle supports one header plus one to three secondary articles.")
    plan = generate_daily_editorial_plan(account_key=account_key, rank_offset=rank_offset)
    slots = plan.get("slots", [])
    if strategy_plan_path is None:
        try:
            from scripts.weekly_topic_plan import WEEKLY_TOPIC_PLAN_PATH
        except ImportError:
            from weekly_topic_plan import WEEKLY_TOPIC_PLAN_PATH
        strategy_plan_path = WEEKLY_TOPIC_PLAN_PATH
    slots = _apply_strategy_to_slots(account_key, slots, strategy_plan_path)
    return slots[: k_sub + 1]


if __name__ == "__main__":
    for acc in ["guoke_lowcarbon", "research_subscription"]:
        p = generate_daily_editorial_plan(account_key=acc)
        print(json.dumps(p, ensure_ascii=False, indent=2))
