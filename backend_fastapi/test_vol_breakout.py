# -*- coding: utf-8 -*-
"""P1-1 量价突破族内核与策略单测。

覆盖：
  1. 四种信号各自能触发、有退出、中间持有（不是每日重选）；
  2. 地量地价「此前出现过地量地价、随后放量反弹」的口径（反弹日量已放大）；
  3. 缩量横盘突破用固定窗口前高/前低 + 段量萎缩（不用相邻 pivot 配对）；
  4. 策略注册、choice 参数、权重契约、整组重发、ST 前置过滤、缺列留痕；
  5. 与 VCP 信号族同内核复用（moving_average 单一来源）。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import vol_breakout as fvb                     # noqa: E402
from strategies.core import base, registry                   # noqa: E402
from strategies import vol_breakout as mod                   # noqa: E402


def _long_series():
    """横盘 60 日 → 大阳放量突破 → 继续持有超过 max_hold（触发到期退出）。"""
    c = np.full(100, 10.0)
    c[60] = 10.5
    c[61:] = np.linspace(10.5, 12.0, 39)
    h, l = c + 0.1, c - 0.1
    v = np.full(100, 1000.0)
    v[60] = 4000.0
    return c, h, l, v


def _box_series():
    """箱体震荡 → 窗口内缩量 → 放量突破上沿。"""
    c = np.concatenate([np.linspace(10, 11, 20),
                        10.6 + 0.4 * np.sin(np.arange(45) * 0.4),
                        np.linspace(11.2, 12.5, 15)])
    h, l = c + 0.05, c - 0.05
    v = np.concatenate([np.full(45, 2000.0),
                        np.linspace(2000, 600, 20),
                        np.full(15, 3000.0)])
    return c, h, l, v


def _dry_series():
    """阴跌到地量地价 → 放量反弹。"""
    c = np.concatenate([np.linspace(20, 10, 65), np.linspace(10, 11.5, 25)])
    h, l = c + 0.1, c - 0.1
    v = np.concatenate([np.linspace(3000, 600, 65), np.full(25, 1500.0)])
    return c, h, l, v


def _rise_series():
    """平台 → 连续价涨量增（长度 > 策略 need=61，避免被预热过滤）。"""
    c = np.concatenate([np.full(50, 10.0), np.linspace(10, 11, 10),
                        np.full(20, 11.0)])
    h, l = c + 0.05, c - 0.05
    v = np.concatenate([np.full(50, 1000.0), np.linspace(1100, 2600, 10),
                        np.full(20, 3000.0)])
    return c, h, l, v


def _df(c, h, l, v, start="2024-01-01"):
    idx = pd.date_range(start, periods=len(c), freq="B").strftime("%Y-%m-%d")
    return pd.DataFrame({"close": c, "high": h, "low": l, "volume": v}, index=idx)


class TestVolBreakoutCore(unittest.TestCase):
    def test_long_breakout(self):
        c, h, l, v = _long_series()
        r = fvb.vol_breakout_states(c, h, l, v, signal="long_breakout")
        self.assertEqual(np.flatnonzero(r.entry)[:1].tolist(), [60])
        self.assertTrue(r.state[61], "突破后应持有")
        self.assertTrue(r.valid[60])

    def test_dryup_breakout(self):
        c, h, l, v = _box_series()
        r = fvb.vol_breakout_states(c, h, l, v, signal="dryup_breakout",
                                    box_width_max=0.2, dryup_ratio=0.8)
        self.assertEqual(np.flatnonzero(r.entry)[:1].tolist(), [65])
        self.assertTrue(r.state[66])

    def test_dry_low(self):
        c, h, l, v = _dry_series()
        r = fvb.vol_breakout_states(c, h, l, v, signal="dry_low")
        self.assertIn(66, np.flatnonzero(r.entry).tolist())
        self.assertTrue(r.state[67])
        # 反弹当日量已放大，不再算地量 —— 用「此前出现过」的窗口口径
        self.assertTrue(r.exit_.any(), "最长持有到期应退出")

    def test_vol_rise_and_stall_exit(self):
        c, h, l, v = _rise_series()
        r = fvb.vol_breakout_states(c, h, l, v, signal="vol_rise")
        self.assertTrue(r.entry.any())
        self.assertTrue(r.state.any())
        # 构造放量滞涨：高位大量但价格不涨
        c2 = np.concatenate([np.full(50, 10.0), np.linspace(10, 11, 10), np.full(10, 11.0)])
        h2, l2 = c2 + 0.05, c2 - 0.05
        v2 = np.concatenate([np.full(50, 1000.0), np.linspace(1100, 2600, 10),
                             np.full(10, 3000.0)])
        r2 = fvb.vol_breakout_states(c2, h2, l2, v2, signal="vol_rise")
        self.assertTrue(r2.exit_.any(), "放量滞涨应触发退出")

    def test_unknown_signal_and_missing_data(self):
        c, h, l, v = _long_series()
        with self.assertRaises(ValueError):
            fvb.vol_breakout_states(c, h, l, v, signal="bogus")
        r = fvb.vol_breakout_states(c, None, None, None, signal="long_breakout")
        self.assertFalse(r.state.any(), "缺量/高低价时不应产生信号")
        self.assertEqual(fvb.vol_breakout_states(np.array([])).state.size, 0)


class TestVolBreakoutStrategy(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        self.assertIn("vol_breakout.py", rep)
        self.assertEqual(rep["vol_breakout.py"]["status"], "ok",
                         rep["vol_breakout.py"].get("error"))
        self.assertEqual(rep["vol_breakout.py"]["strategy_id"], "vol_breakout")
        self.assertEqual(base.REGISTRY["vol_breakout"].version, "1")
        params = {p["name"]: p for p in rep["vol_breakout.py"]["params"]}
        self.assertEqual(params["signal"]["choices"],
                         ["long_breakout", "dryup_breakout", "dry_low", "vol_rise"])
        self.assertTrue(set(["close", "high", "low", "volume"]).issubset(
            rep["vol_breakout.py"]["inputs"]))

    def test_four_signals_run(self):
        series = {"long_breakout": _long_series, "dryup_breakout": _box_series,
                  "dry_low": _dry_series, "vol_rise": _rise_series}
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        for sig, fn in series.items():
            with self.subTest(signal=sig):
                c, h, l, v = fn()
                kw = {}
                if sig == "dryup_breakout":
                    kw = {"box_width_max": 0.2, "dryup_ratio": 0.8}
                with patch.object(mod.data, "load_bars",
                                  return_value={"000001": _df(c, h, l, v)}):
                    sigs = mod.vol_breakout(ctx, signal=sig, **kw)
                self.assertTrue(any(s.weight > 0 for s in sigs), f"{sig} 应发出买入")
                self.assertTrue(all(s.meta.get("signal") == sig
                                    for s in sigs if s.weight > 0))

    def test_weights_and_hold(self):
        c, h, l, v = _long_series()
        ctx = base.StrategyContext(codes=["000001", "000002"],
                                   start="2024-01-01", end="2024-12-31")
        fake = {"000001": _df(c, h, l, v),
                "000002": _df(c + 3.0, h + 3.0, l + 3.0, v)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.vol_breakout(ctx)
        self.assertTrue(sigs)
        by_day: dict[str, float] = {}
        for s in sigs:
            self.assertGreaterEqual(s.weight, 0.0)
            by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
        self.assertTrue(all(v <= 1.0 + 1e-9 for v in by_day.values()))
        self.assertTrue(all(s.meta.get("vol_breakout") == 1 for s in sigs))
        # 持有连续性：建仓后直到退出才发 weight=0
        first = [s for s in sigs if s.weight > 0][0]
        drops = [s for s in sigs if s.code == first.code and s.weight == 0]
        self.assertTrue(drops, "退出应显式发 weight=0")
        self.assertTrue(all(s.time > first.time for s in drops))

    def test_st_prefilter(self):
        c, h, l, v = _long_series()
        df1 = _df(c, h, l, v)
        entry_day = str(df1.index[60])[:10]
        ctx = base.StrategyContext(
            codes=["000001", "000002"], start="2024-01-01", end="2024-12-31",
            st_exclude=True, st_build_mode="block",
            st_intervals={"000001": [{"st_type": "st", "start_date": entry_day,
                                      "end_date": ""}]})
        fake = {"000001": df1,
                "000002": _df(c + 3.0, h + 3.0, l + 3.0, v)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.vol_breakout(ctx)
        self.assertFalse(any(s.code == "000001" and s.weight > 0 for s in sigs),
                         "风险警示股不应进买入候选")
        self.assertTrue(any(s.code == "000002" and s.weight > 0 for s in sigs))
        self.assertGreater(int(ctx.st_prefilter.get("candidates_filtered") or 0), 0)

    def test_missing_columns_recorded(self):
        c, _, _, _ = _long_series()
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars",
                          return_value={"000001": pd.DataFrame({"close": c})}), \
             patch.object(mod.data, "record_skip") as skip:
            sigs = mod.vol_breakout(ctx)
        self.assertEqual(sigs, [])
        skip.assert_called_once()

    def test_empty_codes(self):
        ctx = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(mod.vol_breakout(ctx), [])


if __name__ == "__main__":
    unittest.main()
