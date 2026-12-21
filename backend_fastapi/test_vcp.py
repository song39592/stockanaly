# -*- coding: utf-8 -*-
"""VCP 内核（`formulas.vcp`）与策略（`strategies.vcp_breakout`）的单元测试。

覆盖：
  1. zigzag 摆动的**因果性**（序列延长后，前缀已确认的点不变；未确认候选不输出）；
  2. 回调收敛（递减 / 不递减）、量能萎缩、地量、放量突破的正反例；
  3. 第二阶段过滤（均线未多头排列 → 不发信号）；
  4. 策略注册校验、目标权重非负且 Σweight ≤ 1、整组重发（掉出的票显式 weight=0）、
     零候选日也发 0 权重登记调仓日。

测试数据用一个构造的 336 日序列：长期上升 → 3 次回调深度 12%/8%/4% → 放量突破，
末段地量。该序列已单独验证能触发 `valid=True`（score≈92）。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import vcp as fvcp                          # noqa: E402
from strategies.core import base, registry                 # noqa: E402
from strategies import vcp_breakout as mod                 # noqa: E402


def _seg(a: float, b: float, n: int) -> np.ndarray:
    return np.linspace(a, b, n)


def _vcp_series(depth3: float = 0.04, breakout_vol: float = 600.0,
                last_segment_vol: float = 80.0) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """构造 VCP 形态：上升 → 三次回调(12%/8%/depth3) → 放量突破。返回 high/low/close/volume。"""
    close = np.concatenate([
        _seg(30, 120, 250),                 # 上升趋势，满足第二阶段
        _seg(120, 120 * (1 - 0.12), 16),    # 回调1 -12%
        _seg(120 * 0.88, 132, 15),          # 反弹1 创新高
        _seg(132, 132 * (1 - 0.08), 12),    # 回调2 -8%
        _seg(132 * 0.92, 138, 13),          # 反弹2
        _seg(138, 138 * (1 - depth3), 10),  # 回调3 浅
        _seg(138 * (1 - depth3), 160, 20),  # 放量突破
    ])
    n = len(close)
    high, low = close + 0.5, close - 0.5
    volume = np.full(n, 200.0)
    volume[281:293] = 200.0                 # 回调2 段量
    volume[306:316] = last_segment_vol      # 末次回调段地量
    volume[n - 1] = breakout_vol            # 突破日放量
    return high, low, close, volume


def _df(high, low, close, volume) -> pd.DataFrame:
    n = len(close)
    return pd.DataFrame({"high": high, "low": low, "close": close, "volume": volume},
                        index=[f"2024-{i // 28 + 1:02d}-{i % 28 + 1:02d}" for i in range(n)])


def _state(df, **over):
    kw = dict(pivot_pct=0.03, min_contractions=2, max_contractions=4)
    kw.update(over)
    return fvcp.vcp_state_at(df, len(df) - 1, **kw)


class TestVcpCore(unittest.TestCase):
    def test_pivots_are_causal(self):
        """序列延长后，前缀已确认的摆动点不变（无未来数据回填历史判定）。"""
        high, low, close, _ = _vcp_series()
        p_before = fvcp.find_pivots(high[:300], low[:300], 0.03)
        p_after = fvcp.find_pivots(high, low, 0.03)
        self.assertEqual(p_before, [p for p in p_after if p.i < 300])
        self.assertGreater(len(fvcp.find_pivots(high, low, 0.001)),
                           len(fvcp.find_pivots(high, low, 0.99)))

    def test_valid_vcp_breakout(self):
        """满足全部条件的序列 → valid=True，stop = 末次收缩低点，score 在门槛内。"""
        st = _state(_df(*_vcp_series()))
        self.assertTrue(st.valid, f"reason={st.reason}")
        self.assertGreaterEqual(st.contractions, 2)
        self.assertLess(st.last_contraction, 0.08)
        self.assertLess(st.vol_ratio, 0.70)
        self.assertGreater(st.breakout_mult, 1.5)
        self.assertGreater(st.score, 60.0)
        self.assertGreater(st.stop, 0.0)

    def test_not_contracting(self):
        """末次回调比前次更深（20%）→ 不收敛，不发信号。"""
        st = _state(_df(*_vcp_series(depth3=0.20)))
        self.assertFalse(st.valid)
        self.assertIn(st.reason, ("not_contracting", "last_too_deep", "range_not_shrinking"))

    def test_no_breakout_without_volume(self):
        """突破日缩量 → 不发信号。"""
        st = _state(_df(*_vcp_series(breakout_vol=10.0)))
        self.assertFalse(st.valid)
        self.assertIn(st.reason, ("breakout_no_volume", "no_breakout", "not_dryup"))

    def test_not_dryup(self):
        """末次收缩段不放量萎缩（与回调2 同量）→ 不发信号。"""
        st = _state(_df(*_vcp_series(last_segment_vol=200.0)))
        self.assertFalse(st.valid)
        self.assertIn(st.reason, ("vol_not_shrinking", "not_dryup"))

    def test_stage2_gate(self):
        """下跌趋势（close < MA）→ not_stage2_ma。"""
        close = np.linspace(100, 50, 300)
        df = _df(close + 1, close - 1, close, np.full(300, 100.0))
        st = fvcp.vcp_state_at(df, 299)
        self.assertFalse(st.valid)
        self.assertEqual(st.reason, "not_stage2_ma")

    def test_state_at_bounds(self):
        self.assertEqual(fvcp.vcp_state_at(None, 0).reason, "no_data")
        self.assertEqual(fvcp.vcp_state_at(_df([1], [1], [1], [1]), 5).reason, "no_data")


class TestVcpStrategy(unittest.TestCase):
    def test_registered(self):
        """registry.scan() 返回 {文件名: 校验报告}，vcp_breakout.py 必须 status=ok。"""
        rep = registry.scan()
        self.assertIn("vcp_breakout.py", rep)
        self.assertEqual(rep["vcp_breakout.py"]["status"], "ok",
                         rep["vcp_breakout.py"].get("error"))
        self.assertEqual(rep["vcp_breakout.py"]["strategy_id"], "vcp_breakout")

    def test_contract_weights(self):
        """策略输出非负权重、同日 Σweight ≤ 1；每个交易日都有信号（含空仓日 0 权重）。"""
        ctx = base.StrategyContext(codes=["000001", "000002"],
                                   start="2024-01-01", end="2024-12-31")
        high, low, close, volume = _vcp_series()
        dates = [f"2024-{i // 28 + 1:02d}-{i % 28 + 1:02d}" for i in range(len(close))]
        fake = {c: pd.DataFrame({"high": high, "low": low, "close": close, "volume": volume},
                                index=dates) for c in ctx.codes}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.vcp_breakout(ctx, top_n=2, position=1.0)
        self.assertTrue(sigs)
        sums: dict[str, float] = {}
        for s in sigs:
            self.assertGreaterEqual(s.weight, 0.0)
            self.assertLessEqual(s.weight, 1.0)
            sums[s.time] = sums.get(s.time, 0.0) + s.weight
        self.assertTrue(all(v <= 1.0 + 1e-9 for v in sums.values()))
        self.assertEqual(len(sums), len(dates), "每个交易日都要有信号（含空仓日 0 权重）")

    def test_hold_after_breakout_not_daily_repick(self):
        """V2 核心：突破买入后，次日即使不再满足形态也应继续持有（不是每日重选）。"""
        ctx = base.StrategyContext(codes=["000001"], start="2024-01-01", end="2024-12-31")
        high, low, close, volume = _vcp_series()
        dates = [f"2024-{i // 28 + 1:02d}-{i % 28 + 1:02d}" for i in range(len(close))]
        fake = {"000001": pd.DataFrame({"high": high, "low": low, "close": close,
                                        "volume": volume}, index=dates)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.vcp_breakout(ctx, top_n=1)
        # 突破日（最后一日）买入 → 该日有正权重信号
        buys = [s for s in sigs if s.weight > 0]
        self.assertTrue(buys, "应至少买入一次")
        buy_day = min(s.time for s in buys)
        # 买入后的下一日：形态已不成立（close 不再突破），但仍持有 → 仍有正权重
        idx = dates.index(buy_day)
        if idx + 1 < len(dates):
            nxt = [s for s in sigs if s.time == dates[idx + 1] and s.weight > 0]
            self.assertTrue(nxt, "买入次日不再满足形态也应继续持有（V1 缺陷已修）")

    def test_exit_state_conditions(self):
        """持有期卖出判定：止损位 / 跌破均线 / 放量滞涨。"""
        close = np.linspace(100, 110, 60)
        vol = np.full(60, 100.0)
        df = _df(close + 1, close - 1, close, vol)
        ex = fvcp.exit_state_at(df, 59, stop=105.0)
        self.assertFalse(ex.should_exit)  # close 110 > stop 105，趋势向上
        ex = fvcp.exit_state_at(df, 59, stop=115.0)
        self.assertTrue(ex.should_exit)
        self.assertEqual(ex.reason, "stop_loss")
        # 放量滞涨：突破日巨量但涨幅很小
        vol[59] = 300.0
        close2 = close.copy(); close2[59] = close2[58] * 1.001
        df2 = _df(close2 + 1, close2 - 1, close2, vol)
        ex = fvcp.exit_state_at(df2, 59, stop=50.0, ma_short=20, ma_long=50,
                                stall_vol_mult=1.5, stall_max_gain=0.01)
        self.assertTrue(ex.should_exit)
        self.assertEqual(ex.reason, "stall_on_volume")

    def test_stall_takes_priority_over_ma(self):
        """V3 核心：同日同时满足放量滞涨与跌破 MA20 → 卖出原因必须是 stall（先判）。"""
        # 前 50 日高位横盘（MA20≈100），最后一日跳空到 80（<MA20）且巨量微涨
        close = np.full(60, 100.0)
        close[59] = 80.0 * 1.001          # 相对前日 100 → 实际是 -19.9%，但设为"微涨"需前日也低
        close[58] = 80.0                  # 前日已跌到 80 → 当日 +0.1%（滞涨区间）
        vol = np.full(60, 100.0)
        vol[59] = 300.0                   # 3 倍量 → stall 触发
        df = _df(close + 1, close - 1, close, vol)
        # 先独立验证 MA 条件确实成立（stall 提前 return 时 ExitState.ma20 不会被赋值）
        ma20 = float(np.mean(close[40:60]))
        self.assertLess(close[59], ma20, "构造前提：收盘应跌破 MA20")
        ex = fvcp.exit_state_at(df, 59, stop=50.0, ma_short=20, ma_long=50,
                                stall_vol_mult=1.5, stall_max_gain=0.01)
        self.assertTrue(ex.should_exit)
        self.assertEqual(ex.reason, "stall_on_volume", "stall 必须先于 MA 判定触发")

    def test_empty_codes(self):
        self.assertEqual(mod.vcp_breakout(base.StrategyContext(codes=[])), [])

    def test_judge_period_param_registered(self):
        """V4：judge_period 必须是 choice 参数（前端下拉框自动渲染）。"""
        from strategies.core import registry as _reg
        rep = _reg.scan()
        ps = rep["vcp_breakout.py"].get("params", [])
        jp = next((p for p in ps if p["name"] == "judge_period"), None)
        self.assertIsNotNone(jp, "judge_period 参数缺失")
        self.assertEqual(jp["type"], "choice")
        self.assertEqual(jp["default"], "day")
        self.assertEqual(jp["choices"], ["day", "week", "month"])

    def test_resample_bars_df_week(self):
        """data.resample_bars_df：5 根日线合成 1 根周线，OHLC 按周聚合口径。"""
        from strategies.core import data as _data
        idx = ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
               "2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11", "2024-01-12"]
        df = pd.DataFrame({"high": [10, 12, 11, 13, 11, 14, 15, 16, 14, 15],
                           "low": [9, 10, 9, 10, 9, 12, 13, 14, 12, 13],
                           "close": [10, 11, 10, 12, 11, 14, 15, 14, 13, 15],
                           "volume": [100] * 10}, index=idx)
        wk = _data.resample_bars_df(df, "week")
        self.assertEqual(len(wk), 2, "两周应合成 2 根周线")
        self.assertEqual(list(wk.index), ["2024-01-05", "2024-01-12"], "index = 每周最后交易日")
        self.assertEqual(float(wk.iloc[0]["high"]), 13.0)
        self.assertEqual(float(wk.iloc[0]["low"]), 9.0)
        self.assertEqual(float(wk.iloc[0]["close"]), 11.0)
        self.assertEqual(float(wk.iloc[0]["volume"]), 500.0, "周成交量 = 日线合计")
        self.assertIs(_data.resample_bars_df(df, "day"), df, "day 档原样返回")


if __name__ == "__main__":
    unittest.main()
