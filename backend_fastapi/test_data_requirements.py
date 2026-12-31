# -*- coding: utf-8 -*-
"""策略端按需求分档预检单测（只读本地库，零联网）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import db
from core import financial_store as fstore
from core import price_store
from strategies.core import backtest
from strategies.core import base
from strategies.core import data_requirements as dr
from strategies.core import universe


class TestDataRequirements(unittest.TestCase):
    def test_list_strategies_exposes_requires_data(self):
        rec = base.list_strategies()[0]
        self.assertIn("requires_data", rec)
        self.assertIsInstance(rec["requires_data"], list)

    def test_declared_only_otherwise_no_db_check(self):
        fake = base.StrategyMeta(
            id="_fake_plain", name="plain", category="test", description="",
            inputs=["close"], outputs="w", params=[], func=lambda ctx: [],
            requires_pool=False, requires_data=(),
        )
        with patch.dict(base.REGISTRY, {"_fake_plain": fake}):
            st = dr.require_data("_fake_plain", codes=["000001"], start="2026-01-01",
                                 end="2026-12-01")
        self.assertEqual([x["tier"] for x in st], ["bars"])
        self.assertTrue(st[0]["ok"])

    def test_financial_missing_aborts_with_next_step(self):
        fake = base.StrategyMeta(
            id="_fake_fin", name="fin", category="test", description="",
            inputs=["close"], outputs="w", params=[], func=lambda ctx: [],
            requires_data=("financial",),
        )
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(base.REGISTRY, {"_fake_fin": fake}), \
                 patch.object(fstore, "DB_PATH", Path(td) / "fin.db"):
                with self.assertRaises(dr.DataRequirementUnavailable) as cm:
                    dr.require_data("_fake_fin", codes=["000001"],
                                    start="2026-01-01", end="2026-12-01")
        self.assertIn("[financial]", str(cm.exception))
        self.assertIn("/api/system/financial/refresh", str(cm.exception))

    def test_financial_pit_cutoff_in_coverage(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(fstore, "DB_PATH", Path(td) / "fin.db"):
                fstore.init_db()
                fstore.upsert_reports("000001", [{
                    "report_period": "2026-09-30", "announce_date": "2026-10-31",
                    "parent_netprofit": 1.0,
                }])
                st_before = dr.check_tier("financial", codes=["000001"], end="2026-10-30")
                st_after = dr.check_tier("financial", codes=["000001"], end="2026-11-02")
        self.assertFalse(st_before["ok"])
        self.assertEqual(st_before["coverage"], 0.0)
        self.assertTrue(st_after["pit"])
        self.assertTrue(st_after["ok"])
        self.assertEqual(st_after["coverage"], 1.0)

    def test_shareholders_coverage_and_non_pit_declaration(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "factors.db"
            with patch.object(db, "FACTORS_DB", path):
                with db.connect(path) as conn:
                    price_store._ensure_share_table(conn)
                    price_store._ensure_lockup_table(conn)
                price_store.upsert_share_capital(
                    "000001", [{"as_of": "2026-12-01", "float_shares": 1e9}])
                price_store.put_lockup("000001", "20260930", 0.10, 1.11)
                st_low = dr.check_tier("shareholders", codes=["000001", "000002"])
                price_store.upsert_share_capital(
                    "000002", [{"as_of": "2026-12-01", "float_shares": 2e9}])
                price_store.put_lockup("000002", "20260930", 0.05, 1.05)
                st_ok = dr.check_tier("shareholders", codes=["000001", "000002"])
        self.assertFalse(st_low["pit"])
        self.assertFalse(st_low["ok"])
        self.assertEqual(st_low["coverage"], 0.5)
        self.assertIn("kind=lockup", st_low["next_step"])
        self.assertTrue(st_ok["ok"])
        self.assertEqual(st_ok["coverage"], 1.0)

    def test_pool_check_delegation(self):
        with patch.object(dr.data, "pool_snapshot_range", return_value=("2026-08-31", "2026-09-11")):
            st = dr.check_tier("pool", start="2026-01-01", end="2026-12-01")
            self.assertFalse(st["ok"])
            self.assertIn("2026-09-11", st["reason"])
            fake = base.StrategyMeta(
                id="_fake_pool", name="pool", category="test", description="",
                inputs=["close"], outputs="w", params=[], func=lambda ctx: [],
                requires_pool=True,
            )
            with patch.dict(base.REGISTRY, {"_fake_pool": fake}):
                with self.assertRaises(dr.DataRequirementUnavailable) as cm:
                    backtest._require_pool("_fake_pool", "2026-01-01", "2026-12-01")
        self.assertIn("[pool]", str(cm.exception))

    def test_run_backtest_aborts_on_declared_missing_tier(self):
        """编排层按声明中止，不进入读行情与信号阶段。"""
        fake = base.StrategyMeta(
            id="_fake_fin_bt", name="fin", category="test", description="",
            inputs=["close"], outputs="w", params=[], func=lambda ctx: [],
            requires_data=("financial",),
        )
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(base.REGISTRY, {"_fake_fin_bt": fake}), \
             patch.object(fstore, "DB_PATH", Path(td) / "fin.db"), \
             patch.object(universe, "resolve_window", return_value=("2026-01-01", "2026-12-01")), \
             patch.object(universe, "filter_available", return_value=(["000001"], {})), \
             patch.object(backtest, "_prepare", side_effect=AssertionError("不应进入 _prepare")):
            with self.assertRaises(dr.DataRequirementUnavailable) as cm:
                backtest.run_backtest("_fake_fin_bt", {}, ["000001"],
                                      "2026-01-01", "2026-12-01")
        self.assertIn("[financial]", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
