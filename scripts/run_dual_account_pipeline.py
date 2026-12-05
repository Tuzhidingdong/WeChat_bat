"""Account-scoped runner for the legacy literature-intensive daily draft workflow.

This remains available for compatibility. New operator invocations should use
scripts/run_daily.py --workflow drafts --accounts all|<account-key>.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.abspath("."))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from scripts.run_daily_draft import run_daily_pipeline


ACCOUNTS = {
    "guoke_lowcarbon": {
        "label": "国科低碳视界",
        "appmsgid_arg": "guoke_appmsgid",
    },
    "research_subscription": {
        "label": "成核生长",
        "appmsgid_arg": "chenghue_appmsgid",
    },
}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the legacy daily literature/news draft workflow for selected accounts."
    )
    parser.add_argument(
        "--accounts",
        choices=("all", "guoke_lowcarbon", "research_subscription"),
        default="all",
    )
    parser.add_argument("--guoke-appmsgid", default=None)
    parser.add_argument("--chenghue-appmsgid", default=None)
    parser.add_argument("--resume-run", default=None, help="Explicit run_id/path; requires a single --accounts target")
    args = parser.parse_args()
    if args.resume_run and args.accounts == "all":
        parser.error("--resume-run requires --accounts guoke_lowcarbon or research_subscription.")

    selected = list(ACCOUNTS) if args.accounts == "all" else [args.accounts]
    results: dict[str, dict] = {}
    failures: list[str] = []

    for index, account_key in enumerate(selected, 1):
        account = ACCOUNTS[account_key]
        print("\n" + "=" * 70)
        print(
            f"  [{index}/{len(selected)}] RUNNING PIPELINE FOR "
            f"{account['label']} ({account_key})"
        )
        print("=" * 70)

        appmsgid = getattr(args, account["appmsgid_arg"])
        try:
            result = run_daily_pipeline(
                account_name=account_key,
                use_workers=True,
                update_appmsgid=appmsgid,
                resume_run=args.resume_run,
            )
            if not isinstance(result, dict):
                raise RuntimeError("Pipeline returned no result object.")
            results[account_key] = result
            delivery_state = result.get("delivery_state", "DRAFT_CREATED")
            if result.get("collection_state") in {"VERIFIED", "DRAFT_SELECTION_VERIFIED"}:
                print(
                    f"  [ACCOUNT COMPLETE / DRAFT COLLECTION VERIFIED] AppMsgId: {result.get('appmsgid')} "
                    f"| {delivery_state} | public album visibility remains pending publication"
                )
            else:
                print(f"  [DRAFT SAVED / COLLECTION PENDING] AppMsgId: {result.get('appmsgid')}")
        except Exception as exc:
            failures.append(account_key)
            results[account_key] = {"error": str(exc)}
            print(
                f"  [ACCOUNT FAILED] {account_key}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            # Keep processing the other account; account tasks are isolated.

    print("\n" + "=" * 70)
    print("  ACCOUNT PIPELINE SUMMARY")
    for account_key in selected:
        result = results.get(account_key, {})
        if "error" in result:
            print(f"  - {account_key}: FAILED — {result['error']}")
        else:
            print(f"  - {account_key}: {result.get('delivery_state', 'DRAFT_CREATED')}, AppMsgId={result.get('appmsgid')}, collection={result.get('collection_state', 'unknown')}")
    print("=" * 70)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
