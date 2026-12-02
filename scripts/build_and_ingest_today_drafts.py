"""build_and_ingest_today_drafts.py
===================================
100% Faithful Multi-Article Draft Generator & Ingestion for Both WeChat Accounts.
Date: 2026-11-11
Account 1: 【国科低碳视界】 (guoke_lowcarbon, AppMsgId 100000255)
Account 2: 【成核生长】     (research_subscription, AppMsgId 100000276)

Zero shortcuts, 100% Stage 1-3 adherence, full in-article figures, dedicated non-figure covers.
Strict word count invariants: Slot 1 >= 1500 chars, Slots 2-4 >= 1000 chars.
Strict Zero-Fallback Invariant: Every slot has an explicit, dedicated cover.
Strict Paper Figure Quarantine: No literature figures can ever be used as covers.
"""
from __future__ import annotations
import sys
import os
import json
import re
from pathlib import Path

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding='utf-8')

from scripts.render_wechat import render
from scripts.multi_draft_builder import build_multi_article_draft
from scripts.reingest_both_with_new_standards import run as reingest_all

if __name__ == "__main__":
    reingest_all()
