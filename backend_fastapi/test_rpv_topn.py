# -*- coding: utf-8 -*-
"""P2-2 RPV 价量相关性因子与 TopN 策略单测。

覆盖：
  1. CCOIV / COV 滚动 Pearson 手算对拍（含隔夜 shift(1) 预热）；
  2. 横截面 z 标准化与 RPV 方向（score=RANK(−RPV)，越小越靠前）、无前视；
  3. 共用 TopN 骨架一致性：同 scores 下 rpv_topn 与 alpha191_topn 目标组合一致；
  4. 注册、参数、权重契约、掉出 exit_type、ST 前置过滤、缺列/短历史留痕。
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

from formulas import rpv as fr                     # noqa: E402
from formulas.panel import cross_rank, cross_z     # noqa: E402
from strategies.core import base, registry         # noqa: E402
from strategies import alpha191_topn as a191       # noqa: E402
from strategies import rpv_topn as mod             # noqa: E402


def _small_panels():
    idx = [f"2024-01-{d:02d}" for d in range(1, 9)]
    cols = ["A", "B", "C"]
    close = pd.DataFrame({
        "A": [10.0, 10.5, 10.2, 11.0, 11.3, 11.1, 11.8, 12.0],
        "B": [20.0, 19.4, 20.1, 20.8, 20.3, 21.0, 21.4, 21.2],
        "C": [30.0, 30.2, 29.7, 30.5, 31.0, 30.8, 31.2, 31.6],
    }, index=idx)
    open_ = pd.DataFrame({
        "A": [10.1, 10.8, 10.0, 10.6, 11.5, 10.9, 11.2, 12.2],
        "B": [20.2, 20.1, 19.2, 20.5, 21.0, 20.1, 21.1, 21.5],
        "C": [30.1, 30.6, 29.9, 29.6, 30.9, 31.1, 30.3, 31.4],
    }, index=idx)
    volume = pd.DataFrame({
        "A": [100.0, 140.0, 120.0, 200.0, 180.0, 160.0, 260.0, 240.0],
        "B": [500.0, 460.0, 600.0, 550.0, 700.0, 650.0, 720.0, 800.0],
        "C": [300.0, 320.0, 280.0, 350.0, 340.0, 360.0, 330.0, 390.0],
    }, index=idx)
    return idx, cols, open_, close, volume


def _pearson(xs, ys):
    x = np.asarray(xs, dtype=float)
    y = np.asarray(ys, dtype=float)
    sx, sy = x.std(ddof=0), y.std(ddof=0)
    if sx == 0 or sy == 0:
        return float("nan")
    return float(np.mean((x - x.mean()) * (y - y.mean())) / (sx * sy))


def _bars(n: int = 60, codes=("000001", "000002", "000003")):
    idx = pd.date_range("2024-01-01", periods=n, freq="B").strftime("%Y-%m-%d")
    out = {}
    for j, code in enumerate(codes):
        rng = np.random.default_rng(100 + j)
        close = 100.0 + np.cumsum(rng.normal(0.05, 1.2, n))
        open_ = close - rng.normal(0.0, 0.25, n)
        vol = rng.integers(1000, 5000, n).astype(float)
        out[code] = pd.DataFrame(
            {"open": open_, "high": close + 0.5, "low": close - 0.5,
             "close": close, "volume": vol, "amount": close * vol * 100.0},
            index=idx)
    return out


class TestRpvFactors(unittest.TestCase):
    def test_ccoiv_cov_manual(self):
        _, cols, open_, close, volume = _small_panels()
        w = 4
        got = fr.rpv_components(open_, close, volume, window=w)
        intra = close - open_
        overnight = open_ - close.shift(1)
        prev_vol = volume.shift(1)
        for code in cols:
            for t in range(len(close)):
                # 滚动相关首个有效点：CCOIV 在 t=w-1，COV 因 shift(1) 在 t=w
                if t >= w - 1:
                    exp_c = _pearson(intra.iloc[t - w + 1:t + 1][code],
                                     volume.iloc[t - w + 1:t + 1][code])
                else:
                    exp_c = float("nan")
                if t >= w:
                    exp_o = _pearson(overnight.iloc[t - w + 1:t + 1][code],
                                     prev_vol.iloc[t - w + 1:t + 1][code])
                else:
                    exp_o = float("nan")
                for key, exp in (("ccoiv", exp_c), ("cov", exp_o)):
                    val = got[key].iloc[t][code]
                    if math.isnan(exp):
                        self.assertTrue(pd.isna(val), (key, code, t))
                    else:
                        self.assertAlmostEqual(float(val), exp, places=9,
                                               msg=(key, code, t))

    def test_cross_z_and_rpv_direction(self):
        frame = pd.DataFrame({"A": [1.0, 1.0], "B": [2.0, 1.0], "C": [3.0, 1.0]},
                             index=["d1", "d2"])
        z = cross_z(frame)
        self.assertAlmostEqual(float(z.loc["d1"].mean()), 0.0, places=9)
        self.assertAlmostEqual(float(z.loc["d1"].std(ddof=0)), 1.0, places=9)
        self.assertTrue(z.loc["d2"].isna().all(), "std=0 应为 NaN")

        bars = _bars()
        comp = fr.rpv_components(
            pd.DataFrame({c: d["open"] for c, d in bars.items()}),
            pd.DataFrame({c: d["close"] for c, d in bars.items()}),
            pd.DataFrame({c: d["volume"] for c, d in bars.items()}))
        rpv = comp["rpv"]
        score = fr.rpv_scores(bars)
        self.assertEqual(score.shape, rpv.shape)
        # score = RANK(−RPV)：RPV 最小者得 1.0（最靠前）
        self.assertTrue(np.isfinite(score.iloc[-1]).all())
        pd.testing.assert_series_equal(score.iloc[-1], cross_rank(-rpv).iloc[-1])
        self.assertAlmostEqual(float(score.iloc[-1].max()), 1.0, places=9)

    def test_no_lookahead(self):
        bars = _bars()
        s0 = fr.rpv_scores(bars, window=10)
        bars_future = {c: df.copy() for c, df in bars.items()}
        cut = str(list(bars_future["000001"].index)[30])[:10]
        for df in bars_future.values():
            loc = df.index.get_loc(cut)
            df.iloc[loc + 1:] = df.iloc[loc + 1:] * 2.0
        s1 = fr.rpv_scores(bars_future, window=10)
        pd.testing.assert_frame_equal(s0.loc[:cut], s1.loc[:cut], check_exact=True)


class TestRpvTopnStrategy(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        self.assertIn("rpv_topn.py", rep)
        self.assertEqual(rep["rpv_topn.py"]["status"], "ok",
                         rep["rpv_topn.py"].get("error"))
        self.assertEqual(rep["rpv_topn.py"]["strategy_id"], "rpv_topn")
        self.assertEqual(base.REGISTRY["rpv_topn"].version, "1")
        params = {p["name"]: p for p in rep["rpv_topn.py"]["params"]}
        self.assertEqual(params["top_n"]["default"], 10)
        self.assertEqual(params["exit_mult"]["default"], 3)
        self.assertEqual(params["rebalance"]["default"], 20)
        self.assertEqual(params["window"]["default"], 20)

    def test_shared_skeleton_matches_alpha191(self):
        bars = _bars(n=200)
        idx = bars["000001"].index
        scores = pd.DataFrame(0.5, index=idx, columns=list(bars.keys()))
        scores.iloc[0] = [0.9, 0.8, 0.7]
        scores.iloc[1] = [0.9, 0.7, 0.8]
        scores.iloc[2] = [0.9, 0.6, 0.8]
        ctx = base.StrategyContext(codes=list(bars.keys()),
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars", return_value=bars), \
             patch.object(mod, "rpv_scores", return_value=scores), \
             patch.object(a191.data, "load_bars", return_value=bars), \
             patch.object(a191, "alpha191_scores", return_value=scores):
            s_rpv = mod.rpv_topn(ctx, top_n=2, exit_mult=1, rebalance=1)
            s_a191 = a191.alpha191_topn(ctx, top_n=2, exit_mult=1, rebalance=1)
        self.assertEqual([(s.code, s.time, s.weight) for s in s_rpv],
                         [(s.code, s.time, s.weight) for s in s_a191])
        self.assertTrue(all(s.meta.get("rpv") == 1 for s in s_rpv))
        self.assertTrue(all(math.isfinite(s.meta.get("score"))
                            for s in s_rpv if s.weight > 0))

    def test_weights_and_exit_types(self):
        bars = _bars()
        idx = bars["000001"].index
        scores = pd.DataFrame(0.5, index=idx, columns=list(bars.keys()))
        scores.iloc[0] = [0.9, 0.8, 0.7]
        scores.iloc[1] = [0.9, 0.7, 0.8]
        ctx = base.StrategyContext(codes=list(bars.keys()),
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars", return_value=bars), \
             patch.object(mod, "rpv_scores", return_value=scores):
            sigs = mod.rpv_topn(ctx, top_n=2, exit_mult=1, rebalance=1)
        self.assertTrue(sigs)
        by_day: dict[str, float] = {}
        for s in sigs:
            by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
            self.assertGreaterEqual(s.weight, 0.0)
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
             patch.object(mod, "rpv_scores", return_value=scores):
            sigs = mod.rpv_topn(ctx, top_n=2)
        self.assertFalse(any(s.code == "000001" and s.weight > 0 for s in sigs))
        self.assertGreater(int(ctx.st_prefilter.get("candidates_filtered") or 0), 0)

    def test_missing_columns_short_history_and_empty_codes(self):
        ctx0 = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(mod.rpv_topn(ctx0), [])
        idx = pd.date_range("2024-01-01", periods=60, freq="B").strftime("%Y-%m-%d")
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars",
                          return_value={"000001": pd.DataFrame({"close": 10.0}, index=idx)}), \
             patch.object(mod.data, "record_skip") as skip:
            self.assertEqual(mod.rpv_topn(ctx), [])
        skip.assert_called_once()
        self.assertIn("rpv_topn", skip.call_args[0][1])

        short = pd.DataFrame({"open": 10.0, "close": 10.0, "volume": 100.0},
                             index=idx[:10])
        with patch.object(mod.data, "load_bars", return_value={"000001": short}), \
             patch.object(mod.data, "record_skip") as skip2:
            self.assertEqual(mod.rpv_topn(ctx, window=20), [])
        self.assertIn("数据不足", skip2.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
