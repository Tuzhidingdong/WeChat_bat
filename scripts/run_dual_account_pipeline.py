"""Dual-Account Pipeline Runner (v2.0 Upgraded)
Executes the upgraded 6-step daily multi-article draft generation for both:
1. 【国科低碳视界】 (guoke_lowcarbon)
2. 【成核生长】 (research_subscription)
Each account executes fresh Stage 1 OA discovery, Stage 2 PyMuPDF prose-masked figure extraction,
Stage 3 grounded translation + 3-Gate assertions, standardized cover/figure upload,
and zero-reuse deduplication before WeChat Draft Box ingestion.
"""
from __future__ import annotations
import sys
import os
import argparse

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding="utf-8")

from scripts.run_daily_draft import run_daily_pipeline


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--guoke-appmsgid", default=None, help="Optional AppMsgId to update for guoke_lowcarbon")
    parser.add_argument("--chenghue-appmsgid", default=None, help="Optional AppMsgId to update for research_subscription")
    args = parser.parse_args()

    print("\n" + "=" * 70)
    print("  [1/2] RUNNING UPGRADED PIPELINE FOR 【国科低碳视界】 (guoke_lowcarbon)")
    print("=" * 70)
    res_guoke = run_daily_pipeline(
        account_name="guoke_lowcarbon",
        use_workers=True,
        update_appmsgid=args.guoke_appmsgid,
    )

    print("\n" + "=" * 70)
    print("  [2/2] RUNNING UPGRADED PIPELINE FOR 【成核生长】 (research_subscription)")
    print("=" * 70)
    res_chenghue = run_daily_pipeline(
        account_name="research_subscription",
        use_workers=True,
        update_appmsgid=args.chenghue_appmsgid,
    )

    print("\n" + "=" * 70)
    print("  DUAL-ACCOUNT UPGRADED PIPELINE COMPLETED SUCCESSFULLY!")
    print(f"  - 【国科低碳视界】 AppMsgId: {res_guoke.get('appmsgid')}")
    print(f"  - 【成核生长】     AppMsgId: {res_chenghue.get('appmsgid')}")
    print("=" * 70)


if __name__ == "__main__":
    main()
