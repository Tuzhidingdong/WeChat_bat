from __future__ import annotations

import json
from pathlib import Path

from scripts.collections import resolve_collection
from scripts.job_harvester import _select_balanced_jobs, is_job_digest_slot
from scripts.run_daily_draft import extract_collection_pillar_id
from scripts.topic_rotator import _apply_strategy_to_slots, get_account_weights
from scripts.worker_orchestrator import _build_secondary_source_prompt_block


def _sample_weekly_plan(tmp_path: Path) -> Path:
    plan = {
        "schema_version": "1.0",
        "updated_at": "2026-12-16T20:00:00+08:00",
        "accounts": {
            "research_subscription": {
                "automatic": {"generated_at": None, "valid_until": None, "slots": {"2": [], "3": [], "4": []}},
                "manual": {
                    "topic_weight_multipliers": {"custom:job_digest": 3.0},
                    "slot_weight_multipliers": {"2": {}, "3": {}, "4": {}},
                    "excluded_topic_ids": [],
                },
            },
            "guoke_lowcarbon": {
                "automatic": {"generated_at": None, "valid_until": None, "slots": {"2": [], "3": [], "4": []}},
                "manual": {
                    "topic_weight_multipliers": {"custom:job_digest": 3.0},
                    "slot_weight_multipliers": {"2": {}, "3": {}, "4": {}},
                    "excluded_topic_ids": [],
                },
            },
        },
        "custom_topics": [
            {
                "topic_id": "custom:job_digest",
                "name": "职位信息即时汇总",
                "description": "国内外最新招聘岗位精选汇总，每期10个真实岗位及原始投递链接。",
                "account_ids": ["research_subscription", "guoke_lowcarbon"],
                "allowed_slots": [2, 3, 4],
                "keywords": ["职位信息即时汇总", "科研招聘", "产业研发岗"],
                "generation_guidance": "每期整理10个真实公开招聘岗位，成核偏学术界，国科偏产业界，附原始投递链接。",
                "enabled": True,
                "collections": {
                    "research_subscription": {
                        "collection_name": "职位信息即时汇总",
                        "collection_url": "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=MzIyMjY1ODkwMA==&action=getalbum&album_id=4829015795106005000#wechat_redirect",
                        "album_id": "4829015795106005000",
                        "footer_enabled": True,
                        "native_assign_enabled": True,
                    },
                    "guoke_lowcarbon": {
                        "collection_name": "职位信息即时汇总",
                        "collection_url": "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=MzY0MDI5NTA0OQ==&action=getalbum&album_id=4829017101983989765#wechat_redirect",
                        "album_id": "4829017101983989765",
                        "footer_enabled": True,
                        "native_assign_enabled": True,
                    },
                },
            }
        ],
    }
    p = tmp_path / "weekly_topic_plan.json"
    p.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def test_custom_topic_sets_collection_pillar_id_and_wins_slot(tmp_path: Path):
    plan_path = _sample_weekly_plan(tmp_path)
    base_slots = [
        {"slot": 1, "type": "header", "pillar_id": "literature_translation", "collection_pillar_id": "literature_manuscript"},
        {"slot": 2, "type": "secondary", "pillar_id": "github_opensource", "collection_pillar_id": "scientific_agents", "ucb_score": 0.9},
        {"slot": 3, "type": "secondary", "pillar_id": "global_tech_news", "collection_pillar_id": "industrial_rd", "ucb_score": 0.85},
        {"slot": 4, "type": "secondary", "pillar_id": "domestic_science_news", "collection_pillar_id": "computational_chemistry", "ucb_score": 0.8},
    ]
    out = _apply_strategy_to_slots("research_subscription", base_slots, plan_path)
    assert out[0]["pillar_id"] == "literature_translation"
    custom_slots = [s for s in out[1:] if s.get("pillar_id") == "custom:job_digest"]
    assert len(custom_slots) == 1
    assert custom_slots[0]["collection_pillar_id"] == "custom:job_digest"
    assert custom_slots[0]["is_custom"] is True
    assert is_job_digest_slot(custom_slots[0]) is True
    # All 3 secondary slots must be distinct topics and have sequential slot numbers 2, 3, 4
    sec_ids = [s["pillar_id"] for s in out[1:]]
    assert len(set(sec_ids)) == 3
    assert [s["slot"] for s in out[1:]] == [2, 3, 4]


def test_high_weight_custom_topic_never_duplicates_across_slots(tmp_path: Path):
    plan_path = _sample_weekly_plan(tmp_path)
    data = json.loads(plan_path.read_text(encoding="utf-8"))
    data["accounts"]["research_subscription"]["manual"]["topic_weight_multipliers"]["custom:job_digest"] = 5.0
    plan_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # Simulate real generate_daily_editorial_plan slots (no ucb_score key, defaults to 0.5)
    base_slots = [
        {"slot": 1, "type": "header", "pillar_id": "literature_translation", "collection_pillar_id": "literature_manuscript"},
        {"slot": 2, "type": "secondary", "pillar_id": "github_opensource", "collection_pillar_id": "scientific_agents"},
        {"slot": 3, "type": "secondary", "pillar_id": "global_tech_news", "collection_pillar_id": "industrial_rd"},
        {"slot": 4, "type": "secondary", "pillar_id": "domestic_science_news", "collection_pillar_id": "computational_chemistry"},
    ]
    out = _apply_strategy_to_slots("research_subscription", base_slots, plan_path)
    sec_ids = [s["pillar_id"] for s in out[1:]]
    assert sec_ids.count("custom:job_digest") == 1
    assert len(set(sec_ids)) == 3
    assert [s["slot"] for s in out[1:]] == [2, 3, 4]


def test_extract_collection_pillar_id_accepts_custom():
    assert extract_collection_pillar_id("# Title", planned="custom:job_digest") == "custom:job_digest"
    assert (
        extract_collection_pillar_id("<!-- COLLECTION_PILLAR_ID: custom:job_digest -->\n# Title", planned=None)
        == "custom:job_digest"
    )
    assert extract_collection_pillar_id("# Title", planned="invalid:foo") == "scientific_agents"


def test_resolve_collection_for_custom_job_digest(tmp_path: Path):
    plan_path = _sample_weekly_plan(tmp_path)
    col_cfg = {
        "accounts": {
            "research_subscription": {
                "display_name": "成核生长",
                "biz_id": "MzIyMjY1ODkwMA==",
                "collections": {},
            },
            "guoke_lowcarbon": {
                "display_name": "国科低碳视界",
                "biz_id": "MzY0MDI5NTA0OQ==",
                "collections": {},
            },
        }
    }
    col_cfg_path = tmp_path / "collections.json"
    col_cfg_path.write_text(json.dumps(col_cfg, ensure_ascii=False), encoding="utf-8")

    _, _, c1 = resolve_collection("research_subscription", "custom:job_digest", config_path=col_cfg_path, strategy_plan_path=plan_path)
    assert c1["name"] == "职位信息即时汇总"
    assert "4829015795106005000" in c1["url"]

    _, _, c2 = resolve_collection("guoke_lowcarbon", "custom:job_digest", config_path=col_cfg_path, strategy_plan_path=plan_path)
    assert c2["name"] == "职位信息即时汇总"
    assert "4829017101983989765" in c2["url"]


def test_select_balanced_jobs_diversity_and_seen_rotation():
    cands = []
    for i in range(6):
        cands.append({
            "title": f"中国科学院材料所博士后招聘 {i}",
            "organization": f"中科院研究所{i}",
            "location": "中国",
            "region": "国内",
            "category": "学术界",
            "published_at": "2026-12-16",
            "summary": "材料、电镜、能源方向博士后",
            "url": f"https://www.gaoxiaojob.com/announcement/detail/{100 + i}.html",
        })
    for i in range(8):
        cands.append({
            "title": f"Postdoc in Materials Chemistry {i}",
            "organization": f"University {i // 2}",
            "location": "Europe",
            "region": "海外",
            "category": "学术界",
            "published_at": "2026-12-16",
            "summary": "Materials science and catalysis postdoc",
            "url": f"https://www.nature.com/naturecareers/job/{200 + i}",
        })
    seen = {"https://www.gaoxiaojob.com/announcement/detail/100.html"}
    picked = _select_balanced_jobs(cands, focus="academic", count=10, seen_urls=seen, max_per_org=2)
    assert len(picked) == 10
    assert all(j["url"] != "https://www.gaoxiaojob.com/announcement/detail/100.html" for j in picked)
    dom_count = sum(1 for j in picked if j["region"] == "国内")
    assert 3 <= dom_count <= 5


def test_worker_prompt_renders_job_postings_with_raw_urls():
    slot_info = {
        "job_postings": [
            {
                "index": 1,
                "title": "Senior Battery Cell Engineer",
                "organization": "Solid Power",
                "location": "Louisville, CO",
                "region": "海外",
                "category": "产业界",
                "source_name": "Solid Power Careers",
                "published_at": "2026-12-15",
                "summary": "Solid-state battery R&D",
                "url": "https://boards.greenhouse.io/solidpower/jobs/12345",
            }
        ]
    }
    block = _build_secondary_source_prompt_block(slot_info)
    assert "VERIFIED LIVE JOB POSTINGS" in block
    assert "https://boards.greenhouse.io/solidpower/jobs/12345" in block
    assert "原始投递链接：" in block


def test_get_account_weights_prefers_live_learning_state_over_taxonomy(tmp_path: Path):
    stale_taxonomy = {
        "account_tag_weights": {
            "research_subscription": {
                "pillars": {"academic_gossip_trends": {"impressions": 1, "avg_reward": 0.9}}
            }
        }
    }
    live_state = tmp_path / "topic_learning_state.json"
    live_state.write_text(
        json.dumps(
            {
                "account_tag_weights": {
                    "research_subscription": {
                        "pillars": {
                            "global_tech_news": {"impressions": 48, "avg_reward": 0.3224},
                            "academic_gossip_trends": {"impressions": 32, "avg_reward": 0.0867},
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    weights = get_account_weights(stale_taxonomy, "research_subscription", learning_state_path=live_state)
    assert weights["pillars"]["global_tech_news"]["avg_reward"] == 0.3224
    # Fallback when learning state file does not exist
    fallback = get_account_weights(stale_taxonomy, "research_subscription", learning_state_path=tmp_path / "missing.json")
    assert fallback["pillars"]["academic_gossip_trends"]["avg_reward"] == 0.9


def test_custom_job_slot_does_not_inherit_pitfall_headline_syntax(tmp_path: Path):
    plan_path = _sample_weekly_plan(tmp_path)
    base_slots = [
        {"slot": 1, "type": "header", "pillar_id": "literature_translation", "collection_pillar_id": "literature_manuscript"},
        {
            "slot": 2,
            "type": "secondary",
            "pillar_id": "github_opensource",
            "collection_pillar_id": "scientific_agents",
            "angle_tag": "审稿避坑式实验参数协议",
            "headline_syntax": "划重点：...避坑清单",
        },
        {"slot": 3, "type": "secondary", "pillar_id": "global_tech_news", "collection_pillar_id": "industrial_rd"},
        {"slot": 4, "type": "secondary", "pillar_id": "domestic_science_news", "collection_pillar_id": "computational_chemistry"},
    ]
    out = _apply_strategy_to_slots("guoke_lowcarbon", base_slots, plan_path)
    job_slot = next(s for s in out[1:] if s["pillar_id"] == "custom:job_digest")
    assert "避坑" not in job_slot["angle_tag"]
    assert "划重点" not in job_slot["headline_syntax"] or "严禁" in job_slot["headline_syntax"]
    assert job_slot["micro_tags"]["angle"] == job_slot["angle_tag"]


def test_record_model_attempt_tolerates_string_started_at(tmp_path: Path):
    from scripts.worker_orchestrator import _record_model_attempt

    # Must not raise TypeError: unsupported operand type(s) for -: 'float' and 'str'
    _record_model_attempt(
        str(tmp_path),
        "reviewer",
        "opencode/test-model",
        "cli-test-123",
        "translation_review_format_reoutput_ok",
        "2026-12-17T02:04:56+08:00",  # type: ignore[arg-type]
        "live",
        {"name": "Test Model"},
        {},
    )


def test_job_digest_allows_cross_day_and_blocks_same_day_and_cross_slot():
    from scripts.dedup_checker import (
        check_candidate_reservation_conflict,
        check_duplicate,
        check_upstream_candidate_duplicate,
    )

    yesterday_record = {
        "appmsgid": "100001550",
        "account": "research_subscription",
        "date": "2026-12-17",
        "pillar_id": "custom:job_digest",
        "title": "【职位速递】2026年12月17日学术界高校与科研岗10个热招岗位汇总（附投递链接）",
        "source_title": "职位信息即时汇总 · 学术界高校与科研岗（2026-12-17，10个精选岗位）",
        "source_url": "https://www.nature.com/naturecareers/job/101",
    }
    today_cand = {
        "slot": 2,
        "pillar_id": "custom:job_digest",
        "collection_pillar_id": "custom:job_digest",
        "candidate_kind": "job_digest",
        "source_type": "job_harvester",
        "published_at": "2026-12-18",
        "source_title": "职位信息即时汇总 · 学术界高校与科研岗（2026-12-18，10个精选岗位）",
        "topic_name": "职位信息即时汇总 · 学术界高校与科研岗（2026-12-18）",
        "source_url": "https://www.nature.com/naturecareers/job/101",
    }

    # 1. Cross-day MUST pass upstream & post-writer dedup
    is_dup, reason, details = check_upstream_candidate_duplicate(
        today_cand, "research_subscription", check_reservations=False, records_override=[yesterday_record]
    )
    assert not is_dup, f"Cross-day job digest should pass: {reason} {details}"
    assert details["match_type"] == "RECURRING_JOB_DIGEST"

    is_dup_post, reason_post = check_duplicate(today_cand, "research_subscription", records_override=[yesterday_record])
    assert not is_dup_post, f"Cross-day job digest should pass check_duplicate: {reason_post}"

    # 2. Same-day same-account MUST be blocked
    same_day_record = dict(yesterday_record, date="2026-12-18", source_title=today_cand["source_title"])
    is_dup_same, _, details_same = check_upstream_candidate_duplicate(
        today_cand, "research_subscription", check_reservations=False, records_override=[same_day_record]
    )
    assert is_dup_same and details_same["match_type"] == "SAME_DAY_JOB_DIGEST"

    # 3. Same-day cross-account MUST pass (both accounts have their own job digest)
    is_dup_other, _, _ = check_upstream_candidate_duplicate(
        today_cand, "guoke_lowcarbon", check_reservations=False, records_override=[same_day_record]
    )
    assert not is_dup_other

    res_conflict, _, _ = check_candidate_reservation_conflict(
        today_cand,
        "guoke_lowcarbon",
        run_id="run-guoke",
        reservations_override=[{
            "account_key": "research_subscription",
            "run_id": "run-research",
            "slot": 2,
            "canonical_url": today_cand["source_url"],
            "source_title": today_cand["source_title"],
            "normalized_title": "职位信息即时汇总",
            "expires_at": 9999999999,
        }],
    )
    assert not res_conflict

    # 4. Same-bundle cross-slot MUST still be blocked
    is_dup_slot, _, _ = check_upstream_candidate_duplicate(
        today_cand,
        "research_subscription",
        batch_candidates=[today_cand],
        check_reservations=False,
        records_override=[],
    )
    assert is_dup_slot


def test_select_balanced_jobs_normalizes_tracking_params_in_seen_check():
    cands = [
        {
            "title": "Postdoc A",
            "organization": "Uni A",
            "region": "海外",
            "url": "https://www.nature.com/naturecareers/job/999?utm_source=rss&TrackID=12",
            "summary": "materials chemistry postdoc",
        },
        {
            "title": "Postdoc B",
            "organization": "Uni B",
            "region": "海外",
            "url": "https://www.nature.com/naturecareers/job/1000",
            "summary": "materials chemistry postdoc",
        },
    ]
    seen = {"https://www.nature.com/naturecareers/job/999"}
    picked = _select_balanced_jobs(cands, focus="academic", count=1, seen_urls=seen)
    assert len(picked) == 1
    assert picked[0]["url"] == "https://www.nature.com/naturecareers/job/1000"


def test_job_harvester_expanded_source_counts():
    from scripts.job_harvester import (
        _ACADEMIC_RSS_SOURCES,
        _GAOXIAOJOB_COLUMNS,
        _INDUSTRY_ASHBY_BOARDS,
        _INDUSTRY_GREENHOUSE_BOARDS,
        _INDUSTRY_LEVER_BOARDS,
        _INDUSTRY_RSS_SOURCES,
    )

    assert len(_ACADEMIC_RSS_SOURCES) >= 20
    assert len(_INDUSTRY_RSS_SOURCES) >= 6
    assert len(_INDUSTRY_GREENHOUSE_BOARDS) + len(_INDUSTRY_LEVER_BOARDS) + len(_INDUSTRY_ASHBY_BOARDS) >= 15
    assert len(_GAOXIAOJOB_COLUMNS["academic"]) >= 4
    assert len(_GAOXIAOJOB_COLUMNS["industry"]) >= 5
