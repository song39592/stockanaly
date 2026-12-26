# -*- coding: utf-8 -*-
"""P1-2 BIAS 乖离率内核与策略单测。

覆盖：
  1. BIAS 公式与内联口径逐位一致；
  2. 负乖离后回升穿越才入场、正乖离退出、中间持有；
  3. 趋势过滤同时拦入场与退出；与 BOLL 回升"同族但不同副本"；
  4. 策略注册、choice 参数、权重契约、整组重发、退出类型落痕、ST 前置过滤。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import bias as fb                       # noqa: E402
from formulas.oscillators import reversion_states     # noqa: E402
from strategies.core import base, registry            # noqa: E402
from strategies import bias_revert as mod             # noqa: E402


def _bias_series():
    """平台 → 急跌 → 负乖离回升 → 正乖离 → 再跌：首次入场 44、退出 47。"""
    return np.concatenate([
        np.full(30, 100.0),
        np.linspace(100, 80, 5)[1:],
        np.full(10, 80.0),
        np.linspace(80, 105, 8)[1:],
        np.full(20, 105.0),
        np.linspace(105, 70, 10)[1:],
        np.full(30, 70.0),
    ])


def _trend_series():
    """长跌后回升：回升发生在 MA200 下方，趋势过滤应拦掉入场。"""
    return np.concatenate([
        np.linspace(200, 150, 220),
        np.linspace(150, 90, 12)[1:],
        np.full(6, 90.0),
        np.linspace(90, 130, 12)[1:],
        np.full(20, 130.0),
    ])


def _df(close, start="2024-01-01"):
    idx = pd.date_range(start, periods=len(close), freq="B").strftime("%Y-%m-%d")
    return pd.DataFrame({"close": close}, index=idx)


class TestBiasKernel(unittest.TestCase):
    def test_bias_series_matches_inline(self):
        close = _bias_series()
        s = pd.Series(close).astype(float)
        ma = s.rolling(20).mean()
        expect = (s - ma) / ma.replace(0, np.nan)
        pd.testing.assert_series_equal(fb.bias_series(close, 20), expect,
                                       check_exact=True)

    def test_entry_exit_and_persistence(self):
        close = _bias_series()
        r = fb.bias_states(close, period=20, use_trend_filter=False)
        self.assertEqual(np.flatnonzero(r.entry)[0], 44)
        self.assertEqual(np.flatnonzero(r.exit_)[0], 47)
        self.assertFalse(r.state[43], "仍在负乖离区、尚未回升，不应建仓")
        self.assertTrue(r.state[46], "入场后持有，不是每日重选")
        self.assertFalse(r.state[47], "正乖离过大应退出")
        self.assertGreater(r.strength[33], r.strength[46],
                           "负乖离越深排序越靠前")

    def test_trend_filter_blocks_entry_below_ma(self):
        close = _trend_series()
        off = fb.bias_states(close, period=20, use_trend_filter=False)
        on = fb.bias_states(close, period=20, use_trend_filter=True,
                            trend_period=200)
        self.assertTrue(off.entry.any(), "未开趋势过滤时该序列应有入场")
        self.assertFalse(on.entry.any(), "低于 MA200 的回升不应建仓")

    def test_exit_reason_splits_bias_take_and_trend_break(self):
        """v2 把内核退出拆成 bias_take / trend_break，并集仍等于 exit_。"""
        close = _bias_series()
        r = fb.bias_states(close, period=20, use_trend_filter=False)
        self.assertEqual(np.flatnonzero(r.exit_bias_take)[0], 47)
        self.assertFalse(r.exit_trend_break.any())
        self.assertTrue(np.array_equal(r.exit_, r.exit_bias_take | r.exit_trend_break))

        long_up = np.linspace(100, 200, 220)
        pullback = np.linspace(200, 140, 30)[1:]
        r2 = fb.bias_states(np.concatenate([long_up, pullback]), period=20,
                            sell_bias=0.08, use_trend_filter=True, trend_period=200)
        self.assertTrue(r2.exit_trend_break.any(), "跌破 MA200 应记 trend_break")
        self.assertFalse(r2.exit_bias_take.any(), "未达正乖离阈值不应记 bias_take")
        self.assertTrue(np.array_equal(r2.exit_, r2.exit_bias_take | r2.exit_trend_break))

    def test_trend_entry_exit_independent(self):
        """v3 可单独开关 MA 入场/退出，任一端开启时 valid 口径不变。"""
        seq = np.concatenate([np.linspace(100, 200, 220),
                              np.linspace(200, 140, 30)[1:]])
        full = fb.bias_states(seq, period=20, use_trend_filter=True)
        entry_only = fb.bias_states(seq, period=20, use_trend_filter=True,
                                    use_trend_entry=True, use_trend_exit=False)
        exit_only = fb.bias_states(seq, period=20, use_trend_filter=True,
                                   use_trend_entry=False, use_trend_exit=True)
        self.assertTrue(np.array_equal(full.exit_trend_break,
                                       exit_only.exit_trend_break))
        self.assertFalse(entry_only.exit_trend_break.any())
        self.assertTrue(np.array_equal(full.valid, entry_only.valid))
        self.assertTrue(np.array_equal(full.valid, exit_only.valid))
        off_entry = fb.bias_states(_trend_series(), period=20,
                                   use_trend_filter=True,
                                   use_trend_entry=False, use_trend_exit=True)
        self.assertTrue(off_entry.entry.any(), "关闭 MA 入场过滤后不应拦住回升")

    def test_boll_is_related_but_not_a_copy(self):
        close = _bias_series()
        b = fb.bias_states(close, period=20, use_trend_filter=False)
        rev = reversion_states(close, signal="boll", period=20, boll_mult=1.0,
                               use_trend_filter=False)
        overlap = int(np.count_nonzero(b.state & rev.state))
        union = int(np.count_nonzero(b.state | rev.state))
        self.assertGreater(overlap, 0, "BIAS 与 BOLL 下轨回升应同族")
        self.assertFalse(np.array_equal(b.state, rev.state),
                         "BIAS 不应是 BOLL 的另一份副本")
        self.assertGreater(union, overlap)

    def test_bad_thresholds_and_empty(self):
        close = _bias_series()
        with self.assertRaises(ValueError):
            fb.bias_states(close, buy_bias=0.01)
        with self.assertRaises(ValueError):
            fb.bias_states(close, sell_bias=-0.01)
        r = fb.bias_states(np.array([]))
        self.assertEqual(r.state.size, 0)
        self.assertEqual(r.bias.size, 0)


class TestBiasRevertStrategy(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        self.assertIn("bias_revert.py", rep)
        self.assertEqual(rep["bias_revert.py"]["status"], "ok",
                         rep["bias_revert.py"].get("error"))
        self.assertEqual(rep["bias_revert.py"]["strategy_id"], "bias_revert")
        self.assertEqual(base.REGISTRY["bias_revert"].version, "3")
        info = rep["bias_revert.py"]
        self.assertEqual(info["inputs"], ["close"])
        params = {p["name"]: p for p in info["params"]}
        self.assertEqual(params["use_trend_filter"]["choices"], ["yes", "no"])
        self.assertEqual(params["use_trend_filter"]["default"], "yes")
        self.assertEqual(params["trend_entry"]["choices"], ["yes", "no"])
        self.assertEqual(params["trend_exit"]["choices"], ["yes", "no"])
        self.assertEqual(params["buy_bias"]["default"], -0.08)

    def test_weights_hold_and_exit_type(self):
        close = _bias_series()
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        fake = {"000001": _df(close)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.bias_revert(ctx, use_trend_filter="no")
        self.assertTrue(sigs)
        for s in sigs:
            self.assertGreaterEqual(s.weight, 0.0)
            self.assertLessEqual(s.weight, 1.0 + 1e-9)
            self.assertEqual(s.meta.get("bias_revert"), 1)
        drops = [s for s in sigs if s.weight == 0]
        self.assertTrue(drops, "退出应显式发 weight=0")
        self.assertTrue(all(s.meta.get("exit_type") in ("kernel_exit", "rank_drop")
                            for s in drops), "退出类型必须拆开落痕")
        self.assertTrue(all(s.meta.get("exit_reason") in
                            ("bias_take", "trend_break", "both", "unknown", "rank_drop")
                            for s in drops), "退出原因必须拆开落痕")
        for s in drops:
            expect = "rank_drop" if s.meta["exit_type"] == "rank_drop" else None
            if expect:
                self.assertEqual(s.meta["exit_reason"], expect)
        exit_day = str(_df(close).index[47])[:10]
        kernel_drops = [s for s in drops if s.meta.get("exit_type") == "kernel_exit"]
        self.assertTrue(kernel_drops)
        self.assertTrue(any(s.meta.get("exit_reason") == "bias_take"
                            for s in kernel_drops), "正乖离退出应记 bias_take")
        self.assertTrue(all(s.time >= exit_day for s in kernel_drops),
                        "持有期内不应提前清仓")

    def test_trend_entry_exit_split_in_strategy(self):
        close = _bias_series()
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        fake = {"000001": _df(close)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.bias_revert(ctx, use_trend_filter="yes",
                                   trend_entry="no", trend_exit="no",
                                   trend_period=20)
        kernel = [s for s in sigs if s.weight == 0
                  and s.meta.get("exit_type") == "kernel_exit"]
        self.assertTrue(kernel)
        self.assertTrue(all(s.meta.get("exit_reason") == "bias_take"
                            for s in kernel), "关闭 MA 退出后不应出现 trend_break")
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs2 = mod.bias_revert(ctx, use_trend_filter="yes",
                                    trend_entry="yes", trend_exit="no",
                                    trend_period=20)
        self.assertFalse(any(s.meta.get("exit_reason") == "trend_break"
                             for s in sigs2), "只开 MA 入场时也不应出现 trend_break")

    def test_two_codes_weight_contract(self):
        close = _bias_series()
        ctx = base.StrategyContext(codes=["000001", "000002"],
                                   start="2024-01-01", end="2024-12-31")
        fake = {"000001": _df(close), "000002": _df(close + 3.0)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.bias_revert(ctx, use_trend_filter="no")
        by_day: dict[str, float] = {}
        for s in sigs:
            by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
        self.assertTrue(by_day)
        self.assertTrue(all(v <= 1.0 + 1e-9 for v in by_day.values()))

    def test_st_prefilter(self):
        close = _bias_series()
        df1 = _df(close)
        entry_day = str(df1.index[44])[:10]
        ctx = base.StrategyContext(
            codes=["000001", "000002"], start="2024-01-01", end="2024-12-31",
            st_exclude=True, st_build_mode="block",
            st_intervals={"000001": [{"st_type": "st", "start_date": entry_day,
                                      "end_date": ""}]})
        fake = {"000001": df1, "000002": _df(close + 3.0)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.bias_revert(ctx, use_trend_filter="no")
        self.assertFalse(any(s.code == "000001" and s.weight > 0 for s in sigs),
                         "风险警示股不应进买入候选")
        self.assertTrue(any(s.code == "000002" and s.weight > 0 for s in sigs))
        self.assertGreater(int(ctx.st_prefilter.get("candidates_filtered") or 0), 0)

    def test_empty_codes_and_no_bars(self):
        ctx = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(mod.bias_revert(ctx), [])
        ctx2 = base.StrategyContext(codes=["000001"],
                                    start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars", return_value={}):
            self.assertEqual(mod.bias_revert(ctx2), [])


if __name__ == "__main__":
    unittest.main()
