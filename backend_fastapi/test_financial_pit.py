# -*- coding: utf-8 -*-
"""PIT 财报管线单测：对齐口径（纯函数）、落盘库、显式刷新（零联网）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pandas as pd

from core import db
from core import financial_pit as pit
from core import financial_store as store
from features.system import financial


def _row(code="000001", period="2026-09-30", announce="2026-10-31", profit=1.0, **kw):
    out = {
        "code": code, "report_period": period, "announce_date": announce,
        "report_type": "三季报", "parent_netprofit": profit,
        "total_operate_income": None, "operate_income": None,
        "deduct_parent_netprofit": None, "basic_eps": None,
    }
    out.update(kw)
    return out


class TestFinancialPit(unittest.TestCase):
    def test_strictly_before_announce(self):
        rows = [_row(profit=100.0)]
        self.assertIsNone(pit.pit_at(rows, "2026-10-30"))
        self.assertIsNone(pit.pit_at(rows, "2026-10-31"))   # 盘后公告保守按次日
        snap = pit.pit_at(rows, "2026-11-02")
        self.assertEqual(snap["report_period"], "2026-09-30")
        self.assertEqual(snap["parent_netprofit"], 100.0)

    def test_lag_filter_and_duplicate_period(self):
        rows = [
            _row(period="2026-09-30", announce="2026-09-25", profit=1.0),  # 负滞后：脏行
            _row(period="2026-06-30", announce="2026-11-01", profit=2.0),  # lag=124：合法
            _row(period="2025-12-31", announce="2027-08-01", profit=3.0),  # lag>180：剔除
            _row(period="2026-09-30", announce="2026-10-31", profit=4.0),
            _row(period="2026-09-30", announce="2026-11-03", profit=5.0),  # 同期取最晚公告日
        ]
        usable = pit.usable_reports(rows)
        self.assertEqual(len(usable), 2)   # 同期去重后只剩 2026-06-30 / 2026-09-30
        snap = pit.pit_at(rows, "2026-11-04")
        self.assertEqual(snap["report_period"], "2026-09-30")
        self.assertEqual(snap["parent_netprofit"], 5.0)
        snap2 = pit.pit_at(rows, "2026-11-02")
        self.assertEqual(snap2["report_period"], "2026-06-30")  # Q3 11-03 才公告

    def test_missing_core_field_falls_back(self):
        rows = [
            _row(period="2026-06-30", announce="2026-08-28", profit=10.0),
            _row(period="2026-09-30", announce="2026-10-31", profit=None),
        ]
        snap = pit.pit_at(rows, "2026-11-02")
        self.assertEqual(snap["report_period"], "2026-06-30")
        series = pit.pit_series(rows, ["2026-11-02", "2026-08-28", "2026-01-01"])
        self.assertEqual(series[0]["report_period"], "2026-06-30")
        self.assertIsNone(series[1])      # 公告日当天仍不可见
        self.assertIsNone(series[2])

    def test_series_matches_at_and_field_slice(self):
        rows = [
            _row(period="2026-06-30", announce="2026-08-28", profit=10.0),
            _row(period="2026-09-30", announce="2026-10-31", profit=20.0),
        ]
        days = ["2026-11-02", "2026-08-28", "2026-10-31", "2026-10-30", "2026-01-01"]
        series = pit.pit_series(rows, days)
        for i, d in enumerate(days):
            self.assertEqual(series[i], pit.pit_at(rows, d))
        self.assertEqual(
            pit.pit_field_series(rows, days, "parent_netprofit"),
            [20.0, None, 10.0, 10.0, None],
        )
        with self.assertRaises(ValueError):
            pit.pit_field_series(rows, days, "no_such_field")


class TestFinancialStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "financial_reports.db"
        self.patcher = patch.object(store, "DB_PATH", self.db_path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_upsert_load_status_and_meta(self):
        self.assertFalse(store.status()["ok"])
        self.assertIn("刷新", store.status()["error"])
        store.init_db()
        n = store.upsert_reports("000001", [
            _row(period="2026-06-30", announce="2026-08-28", profit=10.0),
            _row(period="2026-09-30", announce="2026-10-31", profit=20.0),
            _row(period="", announce="2026-10-31", profit=30.0),   # 脏行跳过
        ])
        self.assertEqual(n, 2)
        loaded = store.load_reports(["000001"])
        self.assertEqual([r["report_period"] for r in loaded["000001"]],
                         ["2026-06-30", "2026-09-30"])
        self.assertEqual(loaded["000001"][1]["parent_netprofit"], 20.0)
        st = store.status()
        self.assertTrue(st["ok"])
        self.assertEqual(st["rows"], 2)
        self.assertEqual(st["synced_codes"], 1)
        self.assertGreaterEqual(st["total_codes"], 0)
        with db.connect(self.db_path, touch_meta=False) as conn:
            self.assertIn(db.META_SCHEMA, db.meta_all(conn))

    def test_mark_failed_keeps_rows_and_blocks_resume(self):
        store.init_db()
        store.upsert_reports("000001", [_row(profit=10.0)])
        store.mark_failed("000002", "TimeoutError: 接口调用超时")
        store.mark_failed("000001", "ConnectionError: 后续刷新失败")
        self.assertEqual(store.synced_codes(), {"000001"})
        self.assertEqual(store.status()["failed_codes"], 1)
        self.assertEqual(store.status()["error_codes"], 2)
        self.assertEqual(len(store.load_reports(["000001"])["000001"]), 1)


class TestFinancialService(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "financial_reports.db"
        self.patcher = patch.object(store, "DB_PATH", self.db_path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_em_symbol(self):
        self.assertEqual(financial.em_symbol("600519"), "SH600519")
        self.assertEqual(financial.em_symbol("000001"), "SZ000001")
        self.assertEqual(financial.em_symbol("300750"), "SZ300750")
        self.assertEqual(financial.em_symbol("830799"), "BJ830799")

    def test_normalize_frame(self):
        df = pd.DataFrame({
            "REPORT_DATE": ["2026-09-30 00:00:00", "2026-06-30", None],
            "NOTICE_DATE": ["2026-10-31 00:00:00", "2026-08-28", "2026-01-01"],
            "REPORT_TYPE": ["三季报", "中报", "年报"],
            "PARENT_NETPROFIT": [100.0, 50.0, 1.0],
            "BASIC_EPS": [1.2, 0.6, 0.1],
        })
        out = financial.normalize_frame(df, "000001")
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["report_period"], "2026-09-30")
        self.assertEqual(out[0]["announce_date"], "2026-10-31")
        self.assertEqual(out[0]["parent_netprofit"], 100.0)
        self.assertIsNone(out[0].get("total_operate_income"))
        with self.assertRaises(ValueError):
            financial.normalize_frame(pd.DataFrame({"A": [1]}), "000001")
        # 与日 K 同一起始年份：按公告日裁剪，窗口内无公告则在库里记 0 行而非报错
        cut = financial.normalize_frame(df, "000001", min_announce_date="2026-09-01")
        self.assertEqual([r["announce_date"] for r in cut], ["2026-10-31"])
        self.assertEqual(financial.normalize_frame(
            df, "000001", min_announce_date="2027-01-01"), [])

    def test_refresh_resume_and_error_root_cause(self):
        df = pd.DataFrame({
            "REPORT_DATE": ["2026-09-30"], "NOTICE_DATE": ["2026-10-31"],
            "REPORT_TYPE": ["三季报"], "PARENT_NETPROFIT": [42.0],
        })

        def fake_fetch(code, *, timeout=45.0, min_announce_date=None):
            if code == "000001":
                return financial.normalize_frame(df, code, min_announce_date=min_announce_date)
            raise RuntimeError("HTTP 502 数据源不可用")

        with patch.object(financial, "fetch_code", side_effect=fake_fetch) as m:
            res = financial.refresh_financial_reports(["000001", "000002"], workers=2)
            self.assertFalse(res["ok"])
            self.assertEqual(res["succeeded"], 1)
            self.assertEqual(res["failed"], 1)
            self.assertIn("HTTP 502", res["errors"][0]["error"])
            self.assertEqual(m.call_count, 2)
            # 断点续跑：已 ok 的票不再重抓，failed 的票会重试
            res2 = financial.refresh_financial_reports(["000001", "000002"], workers=2)
            self.assertEqual(res2["skipped"], 1)
            self.assertEqual(m.call_count, 3)
            # force=True：全部重抓
            financial.refresh_financial_reports(["000001", "000002"], force=True, workers=2)
            self.assertEqual(m.call_count, 5)


if __name__ == "__main__":
    unittest.main()
