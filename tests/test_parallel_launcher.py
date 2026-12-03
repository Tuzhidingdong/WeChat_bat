from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.global_worker_coordinator import CoordinatorError
from scripts.parallel_launcher import (
    _filter_account_payload,
    _ensure_coordinator_store_safe,
    _instance_environment,
    _resolve_account_selection,
    _run_children,
    _seed_shared_editorial,
    _seed_shared_strategy,
    _sync_shared_history_to_source,
    prepare_instance,
    validate_source_configuration,
)


def _account_map_for_test(payload: dict) -> dict:
    value = payload.get("accounts", payload)
    if not isinstance(value, dict):
        raise AssertionError("account config is not an object")
    return value


class ParallelConfigIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        (self.source / "scripts").mkdir()
        (self.source / "scripts" / "run_autonomous.py").write_text("# synthetic entry\n", encoding="utf-8")
        (self.source / ".opencode" / "agents").mkdir(parents=True)
        (self.source / ".opencode" / "agents" / "wechat-worker.md").write_text("synthetic restricted Worker policy", encoding="utf-8")
        (self.source / ".opencode" / "agents" / "wechat-translator.md").write_text("synthetic restricted Translator policy", encoding="utf-8")
        (self.source / ".opencode" / "opencode.json").write_text(
            json.dumps({"provider": {"options": {"apiKey": "must-not-copy"}}}),
            encoding="utf-8",
        )
        (self.source / "config").mkdir()
        (self.source / "data" / "profile-cards").mkdir(parents=True)
        (self.source / "data" / "editorial").mkdir(parents=True)
        (self.source / "logs").mkdir()
        self.guoke_profile = self.base / "external-profile-guoke"
        self.research_profile = self.base / "external-profile-research"
        self.guoke_profile.mkdir()
        self.research_profile.mkdir()
        self.guoke_cookie_sentinel = self.guoke_profile / "do-not-copy-cookie.txt"
        self.guoke_cookie_sentinel.write_text("synthetic sentinel", encoding="utf-8")
        self.research_cookie_sentinel = self.research_profile / "do-not-copy-cookie.txt"
        self.research_cookie_sentinel.write_text("synthetic sentinel", encoding="utf-8")

        accounts = {
            "accounts": {
                "guoke_lowcarbon": {"profile_dir": str(self.guoke_profile), "app_secret": "guoke-only"},
                "research_subscription": {"profile_dir": str(self.research_profile), "app_secret": "research-only"},
            }
        }
        (self.source / "config" / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
        browser = {
            "selectors": {"account_name": ".account-name", "title": "#title", "save_draft": "#save"},
            "save_success_markers": ["草稿保存成功"],
        }
        (self.source / "config" / "browser.json").write_text(json.dumps(browser), encoding="utf-8")
        collections = {
            "accounts": {
                "guoke_lowcarbon": {"profile_card_template": "data/profile-cards/guoke.html"},
                "research_subscription": {"profile_card_template": "data/profile-cards/research.html"},
            }
        }
        (self.source / "config" / "collections.json").write_text(json.dumps(collections), encoding="utf-8")
        (self.source / "config" / "policy.json").write_text(
            json.dumps({"accounts": {"guoke_lowcarbon": {"x": 1}, "research_subscription": {"x": 2}}, "global": {"paid_fallback_enabled": False}}),
            encoding="utf-8",
        )
        (self.source / "data" / "profile-cards" / "guoke.html").write_text("GUOKE CARD", encoding="utf-8")
        (self.source / "data" / "profile-cards" / "research.html").write_text("RESEARCH CARD", encoding="utf-8")
        (self.source / "data" / "editorial" / "history_ledger.json").write_text(
            json.dumps({"records": [{"account": "legacy-cross-account-history"}]}), encoding="utf-8"
        )
        (self.source / "data" / "strategy").mkdir(parents=True)
        (self.source / "data" / "strategy" / "weekly_topic_plan.json").write_text(
            json.dumps({
                "schema_version": "1.0",
                "accounts": {
                    "guoke_lowcarbon": {"manual": {"excluded_topic_ids": ["g-only"]}},
                    "research_subscription": {"manual": {"excluded_topic_ids": ["r-only"]}},
                },
                "custom_topics": [{"topic_id": "both", "account_ids": ["guoke_lowcarbon", "research_subscription"]}],
            }),
            encoding="utf-8",
        )
        (self.source / "data" / "analytics").mkdir(parents=True, exist_ok=True)
        (self.source / "data" / "analytics" / "topic_learning_state.json").write_text(
            json.dumps({
                "migration_version": 1,
                "tag_weights": {"global": {"x": 1}},
                "account_tag_weights": {
                    "guoke_lowcarbon": {"pillars": {"g-only": 1}},
                    "research_subscription": {"pillars": {"r-only": 1}},
                },
                "articles": {},
            }),
            encoding="utf-8",
        )
        (self.source / "data" / "private-runtime.txt").write_text("must not be copied", encoding="utf-8")
        (self.source / "logs" / "private.log").write_text("must not be copied", encoding="utf-8")

    def test_account_selection_supports_both_or_one_explicit_instance(self) -> None:
        self.assertEqual(
            _resolve_account_selection("all"),
            ("guoke_lowcarbon", "research_subscription"),
        )
        self.assertEqual(
            _resolve_account_selection("guoke_lowcarbon"),
            ("guoke_lowcarbon",),
        )
        self.assertEqual(
            _resolve_account_selection("research_subscription"),
            ("research_subscription",),
        )
        with self.assertRaises(ValueError):
            _resolve_account_selection("unknown")

    def test_filter_removes_other_account_at_nested_levels(self) -> None:
        payload = {
            "accounts": {
                "guoke_lowcarbon": {"private": "g"},
                "research_subscription": {"private": "r"},
            },
            "routes": {
                "guoke_lowcarbon": {"model": "g"},
                "research_subscription": {"model": "r"},
            },
            "defaults": {"paid_fallback_enabled": False},
        }
        filtered = _filter_account_payload(payload, "guoke_lowcarbon")
        self.assertEqual(set(filtered["accounts"]), {"guoke_lowcarbon"})
        self.assertEqual(set(filtered["routes"]), {"guoke_lowcarbon"})
        self.assertEqual(filtered["defaults"]["paid_fallback_enabled"], False)
        encoded = json.dumps(filtered)
        self.assertNotIn("research_subscription", encoded)
        self.assertNotIn("research-only", encoded)

    def test_instance_has_one_account_and_never_copies_browser_profile_or_runtime_data(self) -> None:
        runtime_root = self.base / "external-runtime"
        database = runtime_root / "shared" / "coordinator.sqlite3"
        shared_editorial = runtime_root / "shared" / "editorial"
        instance = prepare_instance(
            self.source, runtime_root, "guoke_lowcarbon", database, shared_editorial
        )
        account_config = json.loads((instance / "config" / "accounts.json").read_text(encoding="utf-8"))
        collection_config = json.loads((instance / "config" / "collections.json").read_text(encoding="utf-8"))
        self.assertEqual(set(account_config["accounts"]), {"guoke_lowcarbon"})
        self.assertEqual(set(collection_config["accounts"]), {"guoke_lowcarbon"})
        self.assertEqual(account_config["accounts"]["guoke_lowcarbon"]["profile_dir"], str(self.guoke_profile))
        self.assertTrue((instance / ".opencode" / "agents" / "wechat-worker.md").is_file())
        self.assertTrue((instance / ".opencode" / "agents" / "wechat-translator.md").is_file())
        self.assertFalse((instance / ".opencode" / "opencode.json").exists())
        self.assertTrue((instance / "data" / "profile-cards" / "guoke.html").is_file())
        self.assertFalse((instance / "data" / "profile-cards" / "research.html").exists())
        self.assertFalse((instance / "data" / "private-runtime.txt").exists())
        self.assertFalse((instance / "logs" / "private.log").exists())
        marker = json.loads((instance / ".parallel_instance.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["account_key"], "guoke_lowcarbon")
        self.assertEqual(Path(marker["coordinator_database"]), database.resolve())
        stable_instance_id = marker["instance_id"]
        prepared_again = prepare_instance(
            self.source, runtime_root, "guoke_lowcarbon", database, shared_editorial
        )
        marker_again = json.loads((prepared_again / ".parallel_instance.json").read_text(encoding="utf-8"))
        self.assertEqual(marker_again["instance_id"], stable_instance_id)
        self.assertTrue(self.guoke_cookie_sentinel.is_file())
        self.assertTrue(self.research_cookie_sentinel.is_file())
        self.assertFalse((instance / "data" / "browser-profiles").exists())
        learning = json.loads(
            (instance / "data" / "analytics" / "topic_learning_state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(learning["account_tag_weights"]), {"guoke_lowcarbon"})
        self.assertEqual(learning["account_tag_weights"]["guoke_lowcarbon"]["pillars"], {"g-only": 1})
        self.assertEqual(learning["tag_weights"], {"global": {"x": 1}})
        self.assertFalse((instance / "data" / "strategy" / "weekly_topic_plan.json").exists())
        self.assertFalse(database.is_relative_to(instance))

    def test_shared_editorial_history_round_trips_with_legacy_single_account_data(self) -> None:
        shared = self.base / "runtime" / "shared" / "editorial"
        source_ledger = self.source / "data" / "editorial" / "history_ledger.json"
        _seed_shared_editorial(self.source, shared)
        shared_ledger = shared / "history_ledger.json"
        self.assertEqual(
            json.loads(shared_ledger.read_text(encoding="utf-8")),
            json.loads(source_ledger.read_text(encoding="utf-8")),
        )

        shared_ledger.write_text(json.dumps({"records": [{"id": "parallel-entry"}]}), encoding="utf-8")
        current = shared_ledger.stat().st_mtime_ns
        os.utime(shared_ledger, ns=(current + 10_000_000, current + 10_000_000))
        _sync_shared_history_to_source(self.source, shared)
        self.assertEqual(
            json.loads(source_ledger.read_text(encoding="utf-8")),
            {"records": [{"id": "parallel-entry"}]},
        )

        source_ledger.write_text(json.dumps({"records": [{"id": "legacy-entry"}]}), encoding="utf-8")
        current = source_ledger.stat().st_mtime_ns
        os.utime(source_ledger, ns=(current + 20_000_000, current + 20_000_000))
        _seed_shared_editorial(self.source, shared)
        self.assertEqual(
            json.loads(shared_ledger.read_text(encoding="utf-8")),
            {"records": [{"id": "legacy-entry"}]},
        )

    def test_weekly_strategy_is_seeded_shared_and_keeps_both_account_sections(self) -> None:
        shared_strategy = self.base / "runtime" / "shared" / "strategy"
        _seed_shared_strategy(self.source, shared_strategy)
        plan = json.loads((shared_strategy / "weekly_topic_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(plan["accounts"]),
            {"guoke_lowcarbon", "research_subscription"},
        )
        self.assertEqual(
            plan["accounts"]["guoke_lowcarbon"]["manual"]["excluded_topic_ids"],
            ["g-only"],
        )
        self.assertEqual(
            plan["accounts"]["research_subscription"]["manual"]["excluded_topic_ids"],
            ["r-only"],
        )
        self.assertEqual(
            plan["custom_topics"][0]["account_ids"],
            ["guoke_lowcarbon", "research_subscription"],
        )

    def test_relative_profile_paths_are_normalized_to_original_external_paths(self) -> None:
        accounts = {
            "accounts": {
                "guoke_lowcarbon": {"profile_dir": "../external-profile-guoke"},
                "research_subscription": {"profile_dir": "../external-profile-research"},
            }
        }
        (self.source / "config" / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
        profiles = validate_source_configuration(self.source, skip_collections=False)
        self.assertEqual(Path(profiles["guoke_lowcarbon"]).resolve(), self.guoke_profile.resolve())
        self.assertEqual(Path(profiles["research_subscription"]).resolve(), self.research_profile.resolve())
        runtime_root = self.base / "relative-profile-runtime"
        instance = prepare_instance(
            self.source, runtime_root, "guoke_lowcarbon",
            runtime_root / "shared" / "coordinator.sqlite3",
            runtime_root / "shared" / "editorial",
        )
        instance_account = _account_map_for_test(
            json.loads((instance / "config" / "accounts.json").read_text(encoding="utf-8"))
        )
        self.assertEqual(
            Path(instance_account["guoke_lowcarbon"]["profile_dir"]).resolve(),
            self.guoke_profile.resolve(),
        )

    def test_profile_directory_inside_source_checkout_is_not_copied(self) -> None:
        protected = self.source / "private-profile-custom-name"
        protected.mkdir()
        (protected / "Cookies").write_text("synthetic cookie sentinel", encoding="utf-8")
        accounts = {
            "accounts": {
                "guoke_lowcarbon": {"profile_dir": "private-profile-custom-name"},
                "research_subscription": {"profile_dir": str(self.research_profile)},
            }
        }
        (self.source / "config" / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
        runtime_root = self.base / "protected-profile-runtime"
        instance = prepare_instance(
            self.source, runtime_root, "guoke_lowcarbon",
            runtime_root / "shared" / "coordinator.sqlite3",
            runtime_root / "shared" / "editorial",
        )
        self.assertFalse((instance / "private-profile-custom-name").exists())
        config = json.loads((instance / "config" / "accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(
            config["accounts"]["guoke_lowcarbon"]["profile_dir"],
            str(protected.resolve()),
        )
        self.assertTrue((protected / "Cookies").is_file())

    def test_parallel_instance_environment_does_not_reuse_repo_wide_throttle_path(self) -> None:
        runtime_root = self.base / "env-instance"
        marker = {
            "schema_version": 1,
            "account_key": "guoke_lowcarbon",
            "instance_id": "guoke-env-instance",
        }
        runtime_root.mkdir()
        (runtime_root / ".parallel_instance.json").write_text(json.dumps(marker), encoding="utf-8")
        env = _instance_environment(
            {
                "WECHAT_WORKER_THROTTLE_STATE_PATH": str(self.source / "data" / "runtime" / "opencode" / "dispatch.json"),
                "PATH": "synthetic-path",
            },
            runtime_root,
            "guoke_lowcarbon",
            self.base / "shared" / "coordinator.sqlite3",
            self.base / "shared" / "editorial",
            self.base / "shared" / "strategy",
        )
        self.assertNotIn("WECHAT_WORKER_THROTTLE_STATE_PATH", env)
        self.assertEqual(env["WECHAT_PARALLEL_RUNTIME"], "1")
        self.assertEqual(env["WECHAT_PARALLEL_ACCOUNT_KEY"], "guoke_lowcarbon")
        self.assertEqual(env["WECHAT_PARALLEL_INSTANCE_ID"], "guoke-env-instance")
        self.assertEqual(env["WECHAT_PARALLEL_MODEL_MAX_WORKERS"], "2")
        self.assertEqual(env["WECHAT_PARALLEL_PROVIDER_MAX_WORKERS"], "2")
        self.assertEqual(env["PATH"], "synthetic-path")

    def test_single_account_selection_does_not_require_unselected_profile(self) -> None:
        accounts = {
            "accounts": {
                "guoke_lowcarbon": {"profile_dir": str(self.guoke_profile)},
                "research_subscription": {"profile_dir": ""},
            }
        }
        (self.source / "config" / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
        profiles = validate_source_configuration(
            self.source,
            skip_collections=False,
            account_keys=("guoke_lowcarbon",),
        )
        self.assertEqual(set(profiles), {"guoke_lowcarbon"})
        runtime_root = self.base / "single-account-runtime"
        instance = prepare_instance(
            self.source,
            runtime_root,
            "guoke_lowcarbon",
            runtime_root / "shared" / "coordinator.sqlite3",
            runtime_root / "shared" / "editorial",
        )
        instance_accounts = _account_map_for_test(
            json.loads((instance / "config" / "accounts.json").read_text(encoding="utf-8"))
        )
        self.assertEqual(set(instance_accounts), {"guoke_lowcarbon"})
        self.assertEqual(
            Path(instance_accounts["guoke_lowcarbon"]["profile_dir"]).resolve(),
            self.guoke_profile.resolve(),
        )

    def test_two_account_instances_keep_writable_run_roots_separate(self) -> None:
        runtime_root = self.base / "two-instance-runtime"
        database = runtime_root / "shared" / "coordinator.sqlite3"
        editorial = runtime_root / "shared" / "editorial"
        guoke = prepare_instance(
            self.source, runtime_root, "guoke_lowcarbon", database, editorial
        )
        research = prepare_instance(
            self.source, runtime_root, "research_subscription", database, editorial
        )
        self.assertNotEqual(guoke.resolve(), research.resolve())
        self.assertNotEqual(
            (guoke / "data" / "runtime" / "opencode" / "cli_jobs").resolve(),
            (research / "data" / "runtime" / "opencode" / "cli_jobs").resolve(),
        )
        g_accounts = _account_map_for_test(
            json.loads((guoke / "config" / "accounts.json").read_text(encoding="utf-8"))
        )
        r_accounts = _account_map_for_test(
            json.loads((research / "config" / "accounts.json").read_text(encoding="utf-8"))
        )
        self.assertEqual(set(g_accounts), {"guoke_lowcarbon"})
        self.assertEqual(set(r_accounts), {"research_subscription"})
        g_id = json.loads((guoke / ".parallel_instance.json").read_text(encoding="utf-8"))["instance_id"]
        r_id = json.loads((research / ".parallel_instance.json").read_text(encoding="utf-8"))["instance_id"]
        self.assertNotEqual(g_id, r_id)

    def test_distinct_profile_paths_are_required(self) -> None:
        self.research_profile = self.guoke_profile
        accounts = {
            "accounts": {
                "guoke_lowcarbon": {"profile_dir": str(self.guoke_profile)},
                "research_subscription": {"profile_dir": str(self.guoke_profile)},
            }
        }
        (self.source / "config" / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
        with self.assertRaises(CoordinatorError):
            validate_source_configuration(self.source, skip_collections=False)

    def test_parallel_runtime_root_must_not_overlap_edge_profiles(self) -> None:
        with self.assertRaises(CoordinatorError):
            prepare_instance(
                self.source,
                self.guoke_profile / "parallel-runtime",
                "guoke_lowcarbon",
                self.base / "profile-overlap" / "coordinator.sqlite3",
                self.base / "profile-overlap" / "editorial",
            )

    def test_parallel_runtime_root_must_not_be_an_ancestor_of_source_checkout(self) -> None:
        with self.assertRaises(CoordinatorError):
            prepare_instance(
                self.source,
                self.base,
                "guoke_lowcarbon",
                self.base / "coordinator.sqlite3",
                self.base / "editorial",
            )

    def test_validate_source_requires_real_restricted_agent_policy_files(self) -> None:
        from scripts.parallel_launcher import validate_source_configuration
        profiles = validate_source_configuration(self.source, skip_collections=False)
        self.assertEqual(set(profiles), {"guoke_lowcarbon", "research_subscription"})
        (self.source / ".opencode" / "agents" / "wechat-translator.md").unlink()
        with self.assertRaises(CoordinatorError):
            validate_source_configuration(self.source, skip_collections=False)

    def test_parallel_entrypoints_forward_account_select_and_resume_options(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        bat = (repo_root / "Run_WeChat_Drafts_Parallel.bat").read_text(encoding="utf-8")
        ps1 = (repo_root / "scripts" / "Run_WeChat_Drafts_Parallel.ps1").read_text(encoding="utf-8")
        self.assertIn("scripts\\Run_WeChat_Drafts_Parallel.ps1", bat)
        self.assertIn("%*", bat)
        self.assertIn('[string]$Account = "all"', ps1)
        self.assertIn('"--account"', ps1)
        self.assertIn('"--confirm"', ps1)
        self.assertIn('"--status"', ps1)
        self.assertIn('"--resume-guoke-run"', ps1)
        self.assertIn('"--resume-research-run"', ps1)

    def test_missing_global_database_never_reinitializes_existing_instance_state(self) -> None:
        runtime_root = self.base / "deleted-coordinator-runtime"
        instance_state = runtime_root / "instances" / "guoke_lowcarbon" / "data" / "runtime"
        instance_state.mkdir(parents=True)
        database = runtime_root / "shared" / "coordinator.sqlite3"
        with self.assertRaises(CoordinatorError):
            _ensure_coordinator_store_safe(database, runtime_root)

    def test_missing_global_database_is_allowed_for_a_truly_new_runtime_root(self) -> None:
        runtime_root = self.base / "fresh-coordinator-runtime"
        database = runtime_root / "shared" / "coordinator.sqlite3"
        _ensure_coordinator_store_safe(database, runtime_root)
        self.assertFalse(database.exists())

    def test_instance_root_must_be_outside_source_checkout(self) -> None:
        with self.assertRaises(CoordinatorError):
            prepare_instance(
                self.source, self.source / "runtime", "guoke_lowcarbon",
                self.base / "db.sqlite3", self.base / "editorial",
            )


if __name__ == "__main__":
    unittest.main()


class ParallelChildConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.sync = self.base / "sync"
        self.sync.mkdir()
        self.instances: dict[str, Path] = {}
        self.envs: dict[str, dict[str, str]] = {}
        for account_key in ("guoke_lowcarbon", "research_subscription"):
            instance = self.base / account_key
            (instance / "scripts").mkdir(parents=True)
            script = r'''
import argparse
import json
import os
import sys
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--mode")
parser.add_argument("--account")
parser.add_argument("--skip-collections", action="store_true")
parser.add_argument("--resume-run")
args = parser.parse_args()
sync = Path(os.environ["WECHAT_TEST_SYNC_DIR"])
(sync / f"{args.account}.started").write_text(str(time.time()), encoding="utf-8")
deadline = time.monotonic() + 8.0
while not all((sync / f"{key}.started").is_file() for key in ("guoke_lowcarbon", "research_subscription")):
    if time.monotonic() > deadline:
        raise SystemExit(23)
    time.sleep(0.02)

if args.account == "guoke_lowcarbon" and os.environ.get("WECHAT_TEST_FAIL_GUOKE") == "1":
    print("synthetic Guoke failure", flush=True)
    raise SystemExit(7)

time.sleep(0.35)
root = Path(__file__).resolve().parents[1]
manifest_dir = root / "data" / "autonomous_runs" / "synthetic-date" / f"{args.account}-controller"
manifest_dir.mkdir(parents=True, exist_ok=True)
manifest = {
    "controller_run_id": f"controller-{args.account}",
    "target_accounts": [args.account],
    "status": "COMPLETED",
    "accounts": {
        args.account: {
            "pipeline_run_id": f"pipeline-{args.account}",
            "status": "COMPLETED",
            "current_stage": "DRAFT_VERIFIED",
        }
    },
}
(manifest_dir / "controller_manifest.json").write_text(
    json.dumps(manifest), encoding="utf-8"
)
(sync / f"{args.account}.finished").write_text("done", encoding="utf-8")
print(f"synthetic {args.account} completed", flush=True)
'''
            (instance / "scripts" / "windows_launcher.py").write_text(script, encoding="utf-8")
            self.instances[account_key] = instance
            env = os.environ.copy()
            env["WECHAT_TEST_SYNC_DIR"] = str(self.sync)
            env["WECHAT_PARALLEL_INSTANCE_ID"] = f"synthetic-{account_key}"
            env.pop("WECHAT_TEST_FAIL_GUOKE", None)
            self.envs[account_key] = env

    def test_two_account_children_overlap_and_report_both_run_identities(self) -> None:
        result = _run_children(
            self.instances,
            self.envs,
            accounts=("guoke_lowcarbon", "research_subscription"),
            skip_collections=True,
            resume_ids={"guoke_lowcarbon": None, "research_subscription": None},
        )
        self.assertEqual(result, 0)
        self.assertTrue((self.sync / "guoke_lowcarbon.started").is_file())
        self.assertTrue((self.sync / "research_subscription.started").is_file())
        self.assertTrue((self.sync / "guoke_lowcarbon.finished").is_file())
        self.assertTrue((self.sync / "research_subscription.finished").is_file())
        self.assertLess(
            abs(
                float((self.sync / "guoke_lowcarbon.started").read_text(encoding="utf-8"))
                - float((self.sync / "research_subscription.started").read_text(encoding="utf-8"))
            ),
            2.0,
        )

    def test_one_child_failure_does_not_stop_the_other_account(self) -> None:
        self.envs["guoke_lowcarbon"]["WECHAT_TEST_FAIL_GUOKE"] = "1"
        result = _run_children(
            self.instances,
            self.envs,
            accounts=("guoke_lowcarbon", "research_subscription"),
            skip_collections=False,
            resume_ids={"guoke_lowcarbon": None, "research_subscription": None},
        )
        self.assertEqual(result, 2)
        self.assertTrue((self.sync / "guoke_lowcarbon.started").is_file())
        self.assertTrue((self.sync / "research_subscription.finished").is_file())
        self.assertFalse((self.sync / "guoke_lowcarbon.finished").exists())


