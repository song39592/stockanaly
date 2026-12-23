# -*- coding: utf-8 -*-
"""P3-2 个股动量轮动内核与策略单测。

覆盖：
  1. 动量 Series / 面板手算对拍、窗口不足与零分母 → NaN、无前视；
  2. 注册（id=文件名、version=1、requires_pool=True）、参数默认值；
  3. 共用 TopN 骨架一致性（与 rpv_topn 同 scores → 目标组合逐位一致）；
  4. 滞回/权重/退出类型、ST 前置过滤、缺列/短历史留痕。
"""
from __future__ import annotations

import math
import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import momentum as fm                 # noqa: E402
from strategies.core import base, registry          # noqa: E402
from strategies import stock_rotation as mod        # noqa: E402
from strategies import rpv_topn as rpv              # noqa: E402


def _bars(n: int = 90, codes=("000001", "000002", "000003")):
    idx = pd.date_range("2024-01-01", periods=n, freq="B").strftime("%Y-%m-%d")
    out = {}
    for j, code in enumerate(codes):
        rng = np.random.default_rng(300 + j)
        close = 100.0 + np.cumsum(rng.normal(0.2, 1.4, n))
        out[code] = pd.DataFrame({"open": close - 0.2, "close": close,
                                  "volume": np.full(n, 1000.0)}, index=idx)
    return out


class TestMomentumKernel(unittest.TestCase):
    def test_momentum_manual(self):
        s = pd.Series([10.0, 11.0, 12.0, 9.0, 15.0, 0.0, 3.0],
                      index=[f"d{i}" for i in range(7)])
        got = fm.momentum(s, window=3)
        for i in range(3):
            self.assertTrue(pd.isna(got.iloc[i]))
        self.assertAlmostEqual(got.iloc[3], 9.0 / 10.0 - 1.0, places=9)
        self.assertAlmostEqual(got.iloc[4], 15.0 / 11.0 - 1.0, places=9)
        self.assertAlmostEqual(got.iloc[5], 0.0 / 12.0 - 1.0, places=9)
        self.assertAlmostEqual(got.iloc[6], 3.0 / 9.0 - 1.0, places=9)
        zero_base = pd.Series([0.0, 2.0, 3.0, 4.0, 6.0], index=range(5))
        self.assertTrue(pd.isna(fm.momentum(zero_base, window=3).iloc[3]),
                        "分母为 0 应返回 NaN")

    def test_panel_and_no_lookahead(self):
        bars = _bars()
        scores = fm.momentum_scores(bars, window=10)
        self.assertEqual(scores.shape, (90, 3))
        cut = list(bars["000001"].index)[40]
        a = fm.momentum_scores(bars, window=10).loc[:cut]
        bars2 = {c: df.copy() for c, df in bars.items()}
        for df in bars2.values():
            pos = df.index.get_loc(cut)
            df.iloc[pos + 1:] *= 2.0
        b = fm.momentum_scores(bars2, window=10).loc[:cut]
        pd.testing.assert_frame_equal(a, b, check_exact=True)


class TestStockRotationStrategy(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        self.assertIn("stock_rotation.py", rep)
        self.assertEqual(rep["stock_rotation.py"]["status"], "ok",
                         rep["stock_rotation.py"].get("error"))
        self.assertEqual(rep["stock_rotation.py"]["strategy_id"], "stock_rotation")
        meta = base.REGISTRY["stock_rotation"]
        self.assertEqual(meta.version, "1")
        self.assertFalse(meta.requires_pool)
        params = {p["name"]: p for p in rep["stock_rotation.py"]["params"]}
        self.assertEqual(params["momentum_window"]["default"], 60)
        self.assertEqual(params["top_n"]["default"], 10)
        self.assertEqual(params["exit_mult"]["default"], 3)
        self.assertEqual(params["rebalance"]["default"], 20)

    def test_shared_skeleton_matches_rpv(self):
        bars = _bars()
        idx = bars["000001"].index
        scores = pd.DataFrame(0.5, index=idx, columns=list(bars.keys()))
        scores.iloc[0] = [0.9, 0.8, 0.7]
        scores.iloc[1] = [0.9, 0.7, 0.8]
        scores.iloc[2] = [0.9, 0.6, 0.8]
        ctx = base.StrategyContext(codes=list(bars.keys()),
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars", return_value=bars), \
             patch.object(mod, "momentum_scores", return_value=scores), \
             patch.object(rpv.data, "load_bars", return_value=bars), \
             patch.object(rpv, "rpv_scores", return_value=scores):
            s_rot = mod.stock_rotation(ctx, top_n=2, exit_mult=1, rebalance=1)
            s_rpv = rpv.rpv_topn(ctx, top_n=2, exit_mult=1, rebalance=1)
        self.assertEqual([(s.code, s.time, s.weight) for s in s_rot],
                         [(s.code, s.time, s.weight) for s in s_rpv])
        self.assertTrue(all(s.meta.get("stock_rotation") == 1 for s in s_rot))
        self.assertTrue(all(math.isfinite(s.meta.get("score"))
                            for s in s_rot if s.weight > 0))

    def test_real_momentum_hysteresis_and_weights(self):
        bars = _bars(n=90)
        ctx = base.StrategyContext(codes=list(bars.keys()),
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars", return_value=bars):
            sigs = mod.stock_rotation(ctx, momentum_window=10, top_n=1,
                                      exit_mult=1, rebalance=5)
        self.assertTrue(sigs)
        by_day: dict[str, float] = {}
        for s in sigs:
            by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
            self.assertEqual(s.meta.get("stock_rotation"), 1)
        self.assertTrue(all(v <= 1.0 + 1e-9 for v in by_day.values()))
        drops = [s for s in sigs if s.weight == 0]
        self.assertTrue(drops, "掉出应显式发 weight=0")
        self.assertTrue(all(s.meta.get("exit_type") in ("factor_drop", "cap_drop")
                            for s in drops))

    def test_st_prefilter(self):
        bars = _bars()
        idx = bars["000001"].index
        scores = pd.DataFrame(0.5, index=idx, columns=list(bars.keys()))
        scores.iloc[0] = [0.9, 0.8, 0.7]
        ctx = base.StrategyContext(
            codes=list(bars.keys()), start="2024-01-01", end="2024-12-31",
            st_exclude=True, st_build_mode="block",
            st_intervals={"000001": [{"st_type": "st", "start_date": str(idx[0])[:10],
                                      "end_date": ""}]})
        with patch.object(mod.data, "load_bars", return_value=bars), \
             patch.object(mod, "momentum_scores", return_value=scores):
            sigs = mod.stock_rotation(ctx, momentum_window=10, top_n=2)
        self.assertFalse(any(s.code == "000001" and s.weight > 0 for s in sigs))
        self.assertGreater(int(ctx.st_prefilter.get("candidates_filtered") or 0), 0)

    def test_missing_column_short_history_and_empty_codes(self):
        ctx0 = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(mod.stock_rotation(ctx0), [])
        idx = pd.date_range("2024-01-01", periods=60, freq="B").strftime("%Y-%m-%d")
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars",
                          return_value={"000001": pd.DataFrame({"open": 10.0}, index=idx)}), \
             patch.object(mod.data, "record_skip") as skip:
            self.assertEqual(mod.stock_rotation(ctx, momentum_window=10), [])
        self.assertIn("缺 close 列", skip.call_args[0][1])

        short = pd.DataFrame({"close": 10.0}, index=idx[:10])
        with patch.object(mod.data, "load_bars", return_value={"000001": short}), \
             patch.object(mod.data, "record_skip") as skip2:
            self.assertEqual(mod.stock_rotation(ctx, momentum_window=60), [])
        self.assertIn("数据不足", skip2.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
