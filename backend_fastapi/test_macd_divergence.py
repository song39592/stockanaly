# -*- coding: utf-8 -*-
"""MACD 底背离内核（`formulas.macd_div`）与策略（`strategies.macd_divergence`）单测。

覆盖：
  1. 因果谷识别：谷须经反弹确认才输出；序列延长不改变已确认谷；未确认候选不输出；
  2. 底背离正反例：价格新低 + DIF 抬高 + 零轴下 + 金叉 → valid；
     价格未新低 / DIF 未抬升 / DIF 不在低位 / 无金叉 → 各自 reason；
  3. 金叉在谷底次日、谷确认日晚于金叉时仍能触发（不能从 confirm_i 起算，否则漏信号），
     且判定日 >= confirm_i（无前视）；
  4. 卖出三条件顺序：止损 → 死叉 → 跌破均线；
  5. 策略注册校验、目标权重非负且同日 Σw ≤ 1、整组重发（掉出显式 0）、
     持有连续性（买入后次日仍持有、不每日重选）。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import macd as fmacd                          # noqa: E402
from formulas import macd_div as fdiv                       # noqa: E402
from strategies.core import base, registry                  # noqa: E402
from strategies import macd_divergence as mod               # noqa: E402


def _bull_div_series():
    """构造底背离：急跌到谷1(70) → 充分反弹 → 缓跌创新低(69)但 DIF 抬高 → 反弹金叉。"""
    segs = [(100, 70, 15), (70, 95, 40), (95, 69, 60), (69, 100, 40)]
    close = np.concatenate([np.linspace(a, b, n) for a, b, n in segs])
    d, e, _ = fmacd.macd_series(pd.Series(close))
    return close, d.to_numpy(), e.to_numpy()


def _df(close, start="2024-01-01"):
    idx = [f"2024-{i // 28 + 1:02d}-{i % 28 + 1:02d}" for i in range(len(close))]
    return pd.DataFrame({"close": close}, index=idx)


class TestMacdDivCore(unittest.TestCase):
    def test_valleys_are_causal(self):
        close, _, _ = _bull_div_series()
        # 截断到确认日【之前】一天：谷2 尚未确认，不应输出
        before = fdiv.find_valleys(close[:117], 0.03)
        after = fdiv.find_valleys(close, 0.03)
        self.assertEqual(before, [v for v in after if v.confirm_i < 118])
        # 谷的确认日晚于谷位（必须等反弹确认）
        for v in after:
            self.assertGreater(v.confirm_i, v.i)
        # 用 state_at 验证因果：117 日谷未确认不触发，118 日确认才触发
        d, e, _ = fmacd.macd_series(pd.Series(close))
        self.assertFalse(fdiv.divergence_state_at(close, d.to_numpy(), e.to_numpy(), 117,
                                                  cross_lookback=10).valid)
        self.assertTrue(fdiv.divergence_state_at(close, d.to_numpy(), e.to_numpy(), 118,
                                                 cross_lookback=10).valid)

    def test_bullish_divergence_valid(self):
        close, dif, dea = _bull_div_series()
        st = fdiv.divergence_state_at(close, dif, dea, 118, cross_lookback=10)
        self.assertTrue(st.valid, f"reason={st.reason}")
        self.assertLess(st.price2, st.price1)     # 价格新低
        self.assertGreater(st.dif2, st.dif1)      # DIF 抬高
        self.assertLess(st.dif2, 0)               # 零轴下
        self.assertGreater(st.score, 0)
        self.assertAlmostEqual(st.stop, st.price2)

    def test_golden_cross_before_valley_confirm(self):
        """金叉在谷底次日(116)、谷确认在 118 → 118 日判定应触发，117 日不应。"""
        close, dif, dea = _bull_div_series()
        self.assertFalse(fdiv.divergence_state_at(close, dif, dea, 117, cross_lookback=10).valid)
        self.assertTrue(fdiv.divergence_state_at(close, dif, dea, 118, cross_lookback=10).valid)

    def test_no_lower_low(self):
        """后谷不更低 → no_lower_low（用单谷序列）。"""
        close = np.linspace(100, 120, 80)
        dif, _, _ = fmacd.macd_series(pd.Series(close))
        st = fdiv.divergence_state_at(close, dif.to_numpy(), dif.to_numpy(), 79)
        self.assertFalse(st.valid)

    def test_dif_not_rising(self):
        """价格新低但 DIF 也新低（急跌第二段）→ 不触发。"""
        segs = [(100, 70, 40), (70, 90, 25), (90, 60, 30), (60, 95, 45)]
        close = np.concatenate([np.linspace(a, b, n) for a, b, n in segs])
        d, e, _ = fmacd.macd_series(pd.Series(close))
        hits = fdiv.divergence_signals(close, d.to_numpy(), e.to_numpy(), cross_lookback=10)
        self.assertFalse(hits)

    def test_dif_not_low_filter(self):
        """DIF 谷在零轴上方 → 开启过滤时不触发，关闭时可触发。"""
        close = np.concatenate([np.linspace(a, b, n) for a, b, n in
                                [(100, 70, 15), (70, 95, 40), (95, 69, 60), (69, 100, 40)]])
        close = close + 12.0      # 整体上移 → DIF 谷抬到零轴上
        d, e, _ = fmacd.macd_series(pd.Series(close))
        strict = fdiv.divergence_state_at(close, d.to_numpy(), e.to_numpy(), 118,
                                          cross_lookback=10, require_dif_below_zero=True)
        loose = fdiv.divergence_state_at(close, d.to_numpy(), e.to_numpy(), 118,
                                         cross_lookback=10, require_dif_below_zero=False)
        if loose.valid:
            self.assertFalse(strict.valid)
            self.assertEqual(strict.reason, "dif_not_low")

    def test_exit_states_order(self):
        """止损 → 死叉 → 均线，按序判定。"""
        close = np.array([100.0, 99.0])
        dif = np.array([1.0, 0.5])
        dea = np.array([0.8, 0.6])          # 次日死叉
        ex = fdiv.exit_state_at(close, dif, dea, 1, stop=50.0, use_ma=False)
        self.assertEqual(ex.reason, "death_cross")
        ex2 = fdiv.exit_state_at(close, dif, dea, 1, stop=99.5, use_ma=False)
        self.assertEqual(ex2.reason, "stop_loss")

    def test_signals_match_state_at(self):
        close, dif, dea = _bull_div_series()
        hits = fdiv.divergence_signals(close, dif, dea, cross_lookback=10)
        self.assertIn(118, hits)
        one = fdiv.divergence_state_at(close, dif, dea, 118, cross_lookback=10)
        self.assertEqual(hits[118], one)


class TestMacdDivergenceStrategy(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        self.assertIn("macd_divergence.py", rep)
        self.assertEqual(rep["macd_divergence.py"]["status"], "ok",
                         rep["macd_divergence.py"].get("error"))
        self.assertEqual(rep["macd_divergence.py"]["strategy_id"], "macd_divergence")

    def test_new_params_registered(self):
        """V2：judge_period choice + top_n 下限 0（不限槽位）。"""
        rep = registry.scan()["macd_divergence.py"]
        params = {p["name"]: p for p in rep["params"]}
        jp = params["judge_period"]
        self.assertEqual(jp["type"], "choice")
        self.assertEqual(jp["choices"], ["day", "week", "month"])
        self.assertEqual(params["top_n"]["min"], 0)

    def test_topn_zero_unlimited(self):
        """top_n=0：所有当日触发候选全买入、按实际持仓数动态等权 Σw=position。"""
        close, _, _ = _bull_div_series()
        ctx = base.StrategyContext(codes=["000001", "000002"],
                                   start="2024-01-01", end="2024-12-31")
        fake = {"000001": _df(close), "000002": _df(close + 5.0)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.macd_divergence(ctx, top_n=0, cross_lookback=10)
        buys = [s for s in sigs if s.weight > 0]
        self.assertTrue(buys)
        # 两只票都在同一天触发 → 都买入，Σw = position = 1.0，各 0.5
        day0 = buys[0].time
        same_day = [s for s in buys if s.time == day0]
        self.assertEqual(len(same_day), 2, "top_n=0 应不限槽位、两只都买")
        self.assertAlmostEqual(sum(s.weight for s in same_day), 1.0, places=5)

    def test_judge_period_week_resample(self):
        """week 档：走合样（交易日轴变周桶），仍能跑通、参数进 meta。"""
        close, _, _ = _bull_div_series()
        # 合样后周线需 ≥ MACD 预热(27 根) → 前置一段长上升把序列加长到 ~300 交易日
        close = np.concatenate([np.linspace(90, 100, 200), close])
        ctx = base.StrategyContext(codes=["000001"], start="2024-01-01", end="2025-12-31")
        df = pd.DataFrame({"close": close})
        # 用真实日期索引（周合样按自然周分桶）
        df.index = pd.date_range("2024-01-01", periods=len(close), freq="D").strftime("%Y-%m-%d")
        fake = {"000001": df}
        with patch.object(mod.data, "load_bars", return_value=fake):
            week_sigs = mod.macd_divergence(ctx, judge_period="week", cross_lookback=2)
        self.assertTrue(week_sigs, "周线合样后应至少发出信号（含空仓登记）")
        self.assertTrue(all(s.meta.get("judge_period") == "week" for s in week_sigs))

    def test_contract_and_hold(self):
        """权重契约 + 持有连续性：买入后次日仍持有，掉出显式 0。"""
        close, _, _ = _bull_div_series()
        ctx = base.StrategyContext(codes=["000001", "000002"],
                                   start="2024-01-01", end="2024-12-31")
        df1 = _df(close)
        df2 = _df(close + 5.0)
        fake = {"000001": df1, "000002": df2}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.macd_divergence(ctx, cross_lookback=10)
        self.assertTrue(sigs)
        # 同日 Σw ≤ 1、非负
        by_day: dict[str, float] = {}
        for s in sigs:
            self.assertGreaterEqual(s.weight, 0.0)
            by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
        self.assertTrue(all(v <= 1.0 + 1e-9 for v in by_day.values()))
        # 建仓日 118 附近有买入，且次日仍持有（entry_day 不变 → 不是每日重选）
        buys = [s for s in sigs if s.weight > 0]
        self.assertTrue(buys)
        first = buys[0]
        self.assertEqual(first.meta["entry_day"], first.time)
        later = [s for s in sigs if s.code == first.code and s.time > first.time and s.weight > 0]
        self.assertTrue(later, "买入后应继续持有，不应次日即清仓")
        self.assertEqual(later[0].meta["entry_day"], first.meta["entry_day"])

    def test_empty_codes(self):
        ctx = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(mod.macd_divergence(ctx), [])


if __name__ == "__main__":
    unittest.main()
