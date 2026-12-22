# -*- coding: utf-8 -*-
"""P0-1 双均线内核与策略单测。

覆盖：
  1. 金叉进 / 死叉出，中间持有（不是每日重选）；
  2. 量能过滤只作用于入场：缩量金叉不建仓，放量金叉建仓后不再逐日验量；
  3. 长期趋势过滤：交叉发生在长期均线下方时不建仓，上方时正常；
  4. 策略注册、choice 参数、权重契约（Σw≤1、非负）、持有连续性、top_n 上限；
  5. ST 前置过滤：金叉日处于风险警示期的票不进目标组合，已持有票不误伤。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import ma_cross as fmc                       # noqa: E402
from strategies.core import base, registry                 # noqa: E402
from strategies import ma_cross as mod                     # noqa: E402


def _cross_series(vol_high: bool = True):
    """先跌→再涨→再跌：约 47 日金叉、127 日死叉（快 5 / 慢 20）。"""
    close = np.concatenate([np.linspace(100, 80, 40),
                            np.linspace(80, 120, 80),
                            np.linspace(120, 90, 60)])
    vol = np.full(len(close), 100.0)
    if vol_high:
        vol[45:50] = 250.0        # 金叉附近放量 → 量比 > 1.5
    return close, vol


def _df(close, vol=None, start="2024-01-01"):
    idx = pd.date_range(start, periods=len(close), freq="B").strftime("%Y-%m-%d")
    data = {"close": close}
    if vol is not None:
        data["volume"] = vol
    return pd.DataFrame(data, index=idx)


class TestMaCrossCore(unittest.TestCase):
    def test_cross_state_and_persistence(self):
        close, vol = _cross_series()
        r = fmc.ma_cross_states(close, vol, use_volume_filter=False)
        ups = np.flatnonzero(r.cross_up).tolist()
        downs = np.flatnonzero(r.cross_down).tolist()
        self.assertEqual(ups, [47])
        self.assertEqual(downs, [127])
        self.assertFalse(r.state[46])
        self.assertTrue(r.state[47])
        self.assertTrue(r.state[100])      # 中间持有，不是每日重选
        self.assertTrue(r.state[126])
        self.assertFalse(r.state[127])     # 死叉当天退出
        self.assertTrue(r.valid[47])
        self.assertFalse(r.valid[18])      # 慢线窗口未满，判不出来

    def test_volume_filter_entry_only(self):
        close, hi = _cross_series(vol_high=True)
        _, lo = _cross_series(vol_high=False)
        strict_hi = fmc.ma_cross_states(close, hi, use_volume_filter=True)
        strict_lo = fmc.ma_cross_states(close, lo, use_volume_filter=True)
        self.assertTrue(strict_hi.state[47])
        self.assertFalse(strict_lo.state.any(), "缩量金叉不应建仓")
        # 放量只查入场那一下：金叉后成交量回落，状态仍维持到死叉
        quiet_after = hi.copy()
        quiet_after[50:] = 100.0
        r = fmc.ma_cross_states(close, quiet_after, use_volume_filter=True)
        self.assertTrue(r.state[60])
        self.assertTrue(r.state[126])
        self.assertFalse(r.state[127])
        # 过滤关闭时两路一致（量只进诊断因子，不影响状态）
        self.assertTrue(np.array_equal(
            fmc.ma_cross_states(close, hi, use_volume_filter=False).state,
            fmc.ma_cross_states(close, lo, use_volume_filter=False).state))

    def test_trend_filter_blocks_low_cross(self):
        # 前置 230 天高位横跌 → 金叉出现时价格仍远在 MA200 下方
        close = np.concatenate([np.linspace(120, 100, 230),
                                np.linspace(100, 80, 40),
                                np.linspace(80, 120, 80)])
        off = fmc.ma_cross_states(close, None, use_volume_filter=False,
                                  use_trend_filter=False)
        on = fmc.ma_cross_states(close, None, use_volume_filter=False,
                                 use_trend_filter=True, trend_period=200)
        self.assertTrue(off.state.any(), "未开趋势过滤时该序列应有金叉建仓")
        self.assertFalse(on.state.any(), "低于长期均线的金叉应被拦下")

    def test_trend_filter_allows_high_cross(self):
        # 先长涨 → 短回调（形成死叉）→ 再涨回来的金叉，且价格仍在 MA200 之上
        close = np.concatenate([np.linspace(100, 200, 220),
                                np.linspace(200, 180, 15),
                                np.linspace(180, 260, 60)])
        r = fmc.ma_cross_states(close, None, use_volume_filter=False,
                                use_trend_filter=True, trend_period=200)
        self.assertTrue(r.state.any(), "长期均线上方的金叉应放行")

    def test_empty_and_missing_volume(self):
        r = fmc.ma_cross_states(np.array([]), None)
        self.assertEqual(r.state.size, 0)
        close, _ = _cross_series()
        r2 = fmc.ma_cross_states(close, None, use_volume_filter=True)
        self.assertFalse(r2.state.any(), "缺量能数据不能当成放量")


class TestMaCrossStrategy(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        self.assertIn("ma_cross.py", rep)
        self.assertEqual(rep["ma_cross.py"]["status"], "ok",
                         rep["ma_cross.py"].get("error"))
        self.assertEqual(rep["ma_cross.py"]["strategy_id"], "ma_cross")
        info = rep["ma_cross.py"]
        self.assertEqual(base.REGISTRY["ma_cross"].version, "1")
        self.assertIn("volume", info["inputs"])
        params = {p["name"]: p for p in info["params"]}
        self.assertEqual(params["use_volume_filter"]["type"], "choice")
        self.assertEqual(params["use_volume_filter"]["choices"], ["yes", "no"])
        self.assertEqual(params["use_trend_filter"]["default"], "no")

    def test_weights_and_hold(self):
        close, vol = _cross_series()
        ctx = base.StrategyContext(codes=["000001", "000002"],
                                   start="2024-01-01", end="2024-12-31")
        fake = {"000001": _df(close, vol), "000002": _df(close + 3.0, vol)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.ma_cross(ctx, use_volume_filter="yes")
        self.assertTrue(sigs)
        by_day: dict[str, float] = {}
        for s in sigs:
            self.assertGreaterEqual(s.weight, 0.0)
            by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
        self.assertTrue(all(v <= 1.0 + 1e-9 for v in by_day.values()))
        buys = [s for s in sigs if s.weight > 0]
        self.assertTrue(buys)
        self.assertTrue(all(s.meta.get("ma_cross") == 1 for s in sigs))
        # 持有连续性：建仓后直到死叉才清仓；中间不重发（靠引擎 ffill 维持）。
        # 若策略退化成「每日重选」，这里会出现早于死叉的 weight=0 信号。
        first = buys[0]
        death_day = str(_df(close, vol).index[127])[:10]
        drops = [s for s in sigs if s.code == first.code and s.weight == 0]
        self.assertTrue(drops, "死叉应显式发 weight=0，否则卖单不会登记")
        self.assertTrue(all(s.time >= death_day for s in drops),
                        "死叉之前不应清仓（不是每日重选）")

    def test_volume_toggle_end_to_end(self):
        close, hi = _cross_series(vol_high=True)
        _, lo = _cross_series(vol_high=False)
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars",
                          return_value={"000001": _df(close, hi)}):
            on_hi = mod.ma_cross(ctx, use_volume_filter="yes")
        with patch.object(mod.data, "load_bars",
                          return_value={"000001": _df(close, lo)}):
            on_lo = mod.ma_cross(ctx, use_volume_filter="yes")
            off_lo = mod.ma_cross(ctx, use_volume_filter="no")
        self.assertTrue(any(s.weight > 0 for s in on_hi), "放量金叉应建仓")
        self.assertFalse(any(s.weight > 0 for s in on_lo), "缩量金叉不应建仓")
        self.assertTrue(any(s.weight > 0 for s in off_lo),
                        "关掉量能过滤后，同样的缩量金叉应正常建仓")

    def test_top_n_caps_holdings(self):
        close, vol = _cross_series()
        ctx = base.StrategyContext(codes=["000001", "000002", "000003"],
                                   start="2024-01-01", end="2024-12-31")
        fake = {c: _df(close + i * 3.0, vol)
                for i, c in enumerate(["000001", "000002", "000003"])}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.ma_cross(ctx, top_n=1, use_volume_filter="yes")
        buy_days: dict[str, list[str]] = {}
        for s in sigs:
            if s.weight > 0:
                buy_days.setdefault(s.time, []).append(s.code)
        self.assertTrue(buy_days)
        self.assertTrue(all(len(v) <= 1 for v in buy_days.values()))

    def test_st_prefilter(self):
        close, vol = _cross_series()
        df1 = _df(close, vol)
        cross_day = str(df1.index[47])[:10]      # 金叉日 = 首日建仓日
        ctx = base.StrategyContext(
            codes=["000001", "000002"], start="2024-01-01", end="2024-12-31",
            st_exclude=True, st_build_mode="block",
            st_intervals={"000001": [{"st_type": "st", "start_date": cross_day,
                                      "end_date": ""}]})
        fake = {"000001": df1, "000002": _df(close + 3.0, vol)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.ma_cross(ctx, use_volume_filter="yes")
        self.assertFalse(any(s.code == "000001" and s.weight > 0 for s in sigs),
                         "风险警示股不应进入买入候选")
        self.assertTrue(any(s.code == "000002" and s.weight > 0 for s in sigs))
        self.assertGreater(int(ctx.st_prefilter.get("candidates_filtered") or 0), 0)

    def test_empty_codes(self):
        ctx = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(mod.ma_cross(ctx), [])


if __name__ == "__main__":
    unittest.main()
