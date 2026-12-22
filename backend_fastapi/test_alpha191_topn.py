# -*- coding: utf-8 -*-
"""P2-1 Alpha191 四因子与 TopN 策略单测。

覆盖：
  1. VWAP 单一来源：与下沉前内联公式逐位一致，缺 amount/0 量回落 (H+L+C)/3；
  2. alpha_043 / alpha_052 手算对拍，alpha_045 / alpha_016 横截面 rank 边界；
  3. TopN 滞回：退出线内保留、超线 factor_drop、被更好候选挤出 cap_drop；
  4. 注册、choice、权重契约、整组重发、ST 前置过滤、缺列留痕。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import alpha191 as fa                    # noqa: E402
from formulas.market import vwap_series                # noqa: E402
from strategies.core import base, registry             # noqa: E402
from strategies import alpha191_topn as mod            # noqa: E402


def _bars(n: int = 200, codes=("000001", "000002", "000003")):
    idx = pd.date_range("2024-01-01", periods=n, freq="B").strftime("%Y-%m-%d")
    out = {}
    for j, code in enumerate(codes):
        rng = np.random.default_rng(j)
        close = 100.0 + np.cumsum(rng.normal(0.05, 1.2, n))
        high = close + np.abs(rng.normal(0.4, 0.2, n))
        low = close - np.abs(rng.normal(0.4, 0.2, n))
        open_ = close - rng.normal(0.0, 0.2, n)
        vol = rng.integers(1000, 5000, n).astype(float)
        out[code] = pd.DataFrame(
            {"open": open_, "high": high, "low": low, "close": close,
             "volume": vol, "amount": close * vol * 100.0}, index=idx)
    return out


def _small_panel():
    idx = [f"2024-01-{d:02d}" for d in range(1, 9)]
    close = pd.DataFrame({"A": [10, 11, 10, 12, 12, 11, 13, 14],
                          "B": [20, 19, 21, 20, 22, 23, 22, 24]}, index=idx)
    volume = pd.DataFrame({"A": [100, 200, 150, 300, 250, 180, 400, 350],
                           "B": [500, 450, 600, 550, 700, 650, 720, 800]}, index=idx)
    high = close + 1.0
    low = close - 1.0
    return idx, close, volume, high, low


class TestVwapSingleSource(unittest.TestCase):
    def test_matches_old_inline(self):
        df = _bars(30)["000001"]
        vol = df["volume"].astype(float) * 100.0
        amount = pd.to_numeric(df["amount"], errors="coerce")
        price = (amount / vol).where(vol > 0)
        approx = (df["high"].astype(float) + df["low"].astype(float)
                  + df["close"].astype(float)) / 3.0
        expect = price.where(price > 0, approx).fillna(approx)
        got = vwap_series(df["high"], df["low"], df["close"],
                          df["volume"], df["amount"])
        pd.testing.assert_series_equal(got, expect, check_exact=True)

    def test_fallback_without_amount_or_zero_volume(self):
        df = _bars(10)["000001"]
        approx = (df["high"] + df["low"] + df["close"]) / 3.0
        pd.testing.assert_series_equal(
            vwap_series(df["high"], df["low"], df["close"], df["volume"]),
            approx, check_exact=True)
        zero_vol = df["volume"] * 0.0
        pd.testing.assert_series_equal(
            vwap_series(df["high"], df["low"], df["close"], zero_vol, df["amount"]),
            approx, check_exact=True)


class TestAlpha191Factors(unittest.TestCase):
    def test_alpha043_manual(self):
        _, close, volume, _, _ = _small_panel()
        got = fa.alpha043(close, volume, window=6)
        for code in close.columns:
            for i in range(len(close)):
                if i < 5:
                    self.assertTrue(pd.isna(got.iloc[i][code]))
                    continue
                total = 0.0
                for t in range(i - 5, i + 1):
                    if t == 0:      # 无 DELAY 前值 → 平记 0（不能用 iloc[-1]）
                        continue
                    c, p = close.iloc[t][code], close.iloc[t - 1][code]
                    total += volume.iloc[t][code] if c > p else (
                        -volume.iloc[t][code] if c < p else 0.0)
                self.assertEqual(got.iloc[i][code], total)

    def test_alpha052_manual(self):
        _, close, _volume, high, low = _small_panel()
        got = fa.alpha052(high, low, close, window=6)
        for code in close.columns:
            for i in range(len(close)):
                # DELAY(TP,1) 需要多一根：26 日窗口从第 27 根(i=26)才满，
                # 这里小样本窗口 6 → 首个有效下标 6。
                if i < 6:
                    self.assertTrue(pd.isna(got.iloc[i][code]))
                    continue
                num = den = 0.0
                for t in range(i - 5, i + 1):
                    tp = (high.iloc[t][code] + low.iloc[t][code]
                          + close.iloc[t][code]) / 3.0
                    prev = ((high.iloc[t - 1][code] + low.iloc[t - 1][code]
                             + close.iloc[t - 1][code]) / 3.0)
                    num += max(0.0, high.iloc[t][code] - prev)
                    den += max(0.0, prev - low.iloc[t][code])
                expect = (num / den * 100.0) if den > 0 else float("nan")
                if pd.isna(expect):
                    self.assertTrue(pd.isna(got.iloc[i][code]))
                else:
                    self.assertAlmostEqual(got.iloc[i][code], expect, places=6)

    def test_four_factors_rank_range_and_composite(self):
        bars = _bars()
        for f in fa.FACTORS:
            with self.subTest(factor=f):
                out = fa.alpha191_scores(bars, factor=f)
                vals = out.to_numpy(dtype=float)
                vals = vals[np.isfinite(vals)]
                self.assertGreater(vals.size, 0, f"{f} 应有可算值")
                self.assertTrue((vals >= 0).all() and (vals <= 1).all())
        all_scores = fa.alpha191_scores(bars)
        self.assertEqual(all_scores.shape, (200, 3))
        self.assertTrue(np.isfinite(all_scores.iloc[-1]).all())

    def test_unknown_factor(self):
        with self.assertRaises(ValueError):
            fa.alpha191_scores(_bars(20), factor="alpha_999")


class TestAlpha191TopnStrategy(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        self.assertIn("alpha191_topn.py", rep)
        self.assertEqual(rep["alpha191_topn.py"]["status"], "ok",
                         rep["alpha191_topn.py"].get("error"))
        self.assertEqual(rep["alpha191_topn.py"]["strategy_id"], "alpha191_topn")
        self.assertEqual(base.REGISTRY["alpha191_topn"].version, "1")
        params = {p["name"]: p for p in rep["alpha191_topn.py"]["params"]}
        self.assertEqual(params["factor"]["choices"],
                         ["all", "alpha_045", "alpha_043", "alpha_016", "alpha_052"])
        self.assertEqual(params["top_n"]["default"], 12)
        self.assertEqual(params["exit_mult"]["default"], 3)

    def test_weights_and_exit_types(self):
        bars = _bars()
        idx = bars["000001"].index
        scores = pd.DataFrame(0.5, index=idx, columns=list(bars.keys()))
        scores.iloc[0] = [0.9, 0.8, 0.7]
        scores.iloc[1] = [0.9, 0.7, 0.8]
        scores.iloc[2] = [0.9, 0.6, 0.8]
        ctx = base.StrategyContext(codes=list(bars.keys()),
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars", return_value=bars), \
             patch.object(mod, "alpha191_scores", return_value=scores):
            sigs = mod.alpha191_topn(ctx, top_n=2, exit_mult=1)
        self.assertTrue(sigs)
        by_day: dict[str, float] = {}
        for s in sigs:
            by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
            self.assertGreaterEqual(s.weight, 0.0)
            self.assertLessEqual(s.weight, 1.0 + 1e-9)
            self.assertEqual(s.meta.get("alpha191"), 1)
        self.assertTrue(all(v <= 1.0 + 1e-9 for v in by_day.values()))
        drops = [s for s in sigs if s.weight == 0]
        self.assertTrue(drops, "掉出应显式发 weight=0")
        self.assertTrue(all(s.meta.get("exit_type") in ("factor_drop", "cap_drop")
                            for s in drops))

    def test_hysteresis_keeps_rank_inside_exit_line(self):
        bars = _bars()
        idx = bars["000001"].index
        scores = pd.DataFrame(0.1, index=idx, columns=list(bars.keys()))
        # Top2 建仓 A/B；随后 B 掉到第 3，但退出线 Top4 内应继续持有
        scores.iloc[0] = [0.9, 0.8, 0.7]
        scores.iloc[1] = [0.9, 0.7, 0.8]
        ctx = base.StrategyContext(codes=list(bars.keys()),
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars", return_value=bars), \
             patch.object(mod, "alpha191_scores", return_value=scores):
            sigs = mod.alpha191_topn(ctx, top_n=2, exit_mult=2)
        day1 = str(idx[1])[:10]
        drops_day1 = [s for s in sigs if s.time == day1 and s.weight == 0]
        self.assertFalse(any(s.code == "000002" for s in drops_day1),
                         "退出线内的老持仓不应被换掉；组合不变时应整日不发信号")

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
             patch.object(mod, "alpha191_scores", return_value=scores):
            sigs = mod.alpha191_topn(ctx, top_n=2)
        self.assertFalse(any(s.code == "000001" and s.weight > 0 for s in sigs),
                         "风险警示股不应进新买入候选")
        self.assertGreater(int(ctx.st_prefilter.get("candidates_filtered") or 0), 0)

    def test_missing_columns_and_empty_codes(self):
        ctx0 = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(mod.alpha191_topn(ctx0), [])
        idx = pd.date_range("2024-01-01", periods=200, freq="B").strftime("%Y-%m-%d")
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars",
                          return_value={"000001": pd.DataFrame({"close": 10.0}, index=idx)}), \
             patch.object(mod.data, "record_skip") as skip:
            self.assertEqual(mod.alpha191_topn(ctx), [])
        skip.assert_called_once()
        self.assertIn("alpha191_topn", skip.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
