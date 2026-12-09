"""Regression tests for full-history topic-related anti-reuse titles in Writer prompts."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from scripts import dedup_checker
from scripts.worker_orchestrator import _collect_anti_reuse_titles


class WriterAntiReuseTitlesTests(unittest.TestCase):
    def test_surfaces_older_slot1_topic_match_and_explicit_rejected_titles(self):
        fake_records = [
            {
                "slot": 1,
                "account": "guoke_lowcarbon",
                "title": "Farges团队最新JSR方法学：小波变换解锁XANES/EXAFS配位解析",
            },
            *[
                {
                    "slot": 2,
                    "account": "guoke_lowcarbon",
                    "title": f"无关近期测试文章标题编号{i:02d}",
                }
                for i in range(25)
            ],
        ]
        slot_info = {
            "slot": 4,
            "account_key": "guoke_lowcarbon",
            "topic_name": "计算实战 — 同步辐射XANES/EXAFS分析",
            "domain_tag": "同步辐射XANES/EXAFS",
            "pillar_name": "计算实战",
            "dedup_avoid_titles": [
                "【计算实战】同步辐射XANES/EXAFS小波变换：开源工具链与实操流程"
            ],
        }
        with patch.object(dedup_checker, "load_ledger", return_value={"records": fake_records}):
            titles = _collect_anti_reuse_titles(slot_info)

        self.assertEqual(
            titles[0],
            "【计算实战】同步辐射XANES/EXAFS小波变换：开源工具链与实操流程",
        )
        self.assertIn(
            "Farges团队最新JSR方法学：小波变换解锁XANES/EXAFS配位解析",
            titles,
        )
        self.assertLessEqual(len(titles), 30)
        self.assertEqual(len(titles), len(set(titles)))


if __name__ == "__main__":
    unittest.main()
