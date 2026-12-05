from __future__ import annotations

import argparse
import json
import subprocess
import sys

try:
    from .common import ROOT, resolve_run_dir
except ImportError:
    from common import ROOT, resolve_run_dir


def run_step(script: str, *args: str) -> None:
    command = [sys.executable, str(ROOT / "scripts" / script), *args]
    print("\n$ " + " ".join(command), flush=True)
    result = subprocess.run(command, cwd=ROOT, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"Step {script} failed with exit code {result.returncode}")


def run_draft_workflow(accounts: str, guoke_appmsgid: str | None, chenghue_appmsgid: str | None,
                       resume_run: str | None = None) -> int:
    command = [
        sys.executable,
        str(ROOT / "scripts" / "run_dual_account_pipeline.py"),
        "--accounts",
        accounts,
    ]
    if guoke_appmsgid:
        command.extend(["--guoke-appmsgid", guoke_appmsgid])
    if chenghue_appmsgid:
        command.extend(["--chenghue-appmsgid", chenghue_appmsgid])
    if resume_run:
        command.extend(["--resume-run", resume_run])
    print("\n$ " + " ".join(command), flush=True)
    return subprocess.run(command, cwd=ROOT, check=False).returncode


def run_feed_prepare(run_dir: str | None, sources_config: str, editorial_config: str) -> int:
    run = resolve_run_dir(run_dir)
    try:
        run_step("collect_sources.py", "--config", sources_config, "--output", str(run))
        run_step("deduplicate.py", "--run-dir", str(run))
        run_step("rank_articles.py", "--run-dir", str(run), "--editorial-config", editorial_config)
        run_step("compose_article.py", "--run-dir", str(run))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    print(
        json.dumps(
            {
                "state": "needs_agent_composition",
                "run_dir": str(run),
                "next": (
                    "Agent should read editorial_brief.md and sources.json, write article.md "
                    "and metadata.json, then render and preflight. No WeChat action was performed."
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Unified entry point for the feed-first and legacy automated WeChat workflows."
    )
    parser.add_argument(
        "--workflow",
        choices=("prepare", "drafts"),
        default="prepare",
        help="prepare: create the feed-first source-backed workspace; drafts: run the legacy full draft pipeline.",
    )
    parser.add_argument(
        "--accounts",
        choices=("all", "guoke_lowcarbon", "research_subscription"),
        default="all",
        help="Account scope for --workflow drafts.",
    )
    parser.add_argument("--run-dir")
    parser.add_argument("--sources-config", default=str(ROOT / "config" / "sources.json"))
    parser.add_argument("--editorial-config", default=str(ROOT / "config" / "editorial.json"))
    parser.add_argument("--guoke-appmsgid")
    parser.add_argument("--chenghue-appmsgid")
    parser.add_argument("--resume-run", help="Explicit run_id/path; only valid for a single account")
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Deprecated compatibility flag; --workflow prepare is already prepare-only.",
    )
    args = parser.parse_args()

    if args.workflow == "drafts":
        if args.resume_run and args.accounts == "all":
            parser.error("--resume-run requires --accounts guoke_lowcarbon or research_subscription.")
        return run_draft_workflow(
            args.accounts,
            args.guoke_appmsgid,
            args.chenghue_appmsgid,
            args.resume_run,
        )
    if args.guoke_appmsgid or args.chenghue_appmsgid:
        parser.error("AppMsgId arguments are only valid with --workflow drafts.")
    return run_feed_prepare(args.run_dir, args.sources_config, args.editorial_config)


if __name__ == "__main__":
    raise SystemExit(main())
