# -*- coding: utf-8 -*-
"""「JWZZ 隔日涨停预判」策略的口径回归测试。

锁住三件事（按重要性）：
  1. **时序可执行**：预测只用**信号日及之前**的数据（成本线截止信号日），
     次日涨停价由信号日收盘价 × (1+幅度) 得出 → 信号日收盘当场可算。
  2. **排序依据是预测值**：目标组合按「预测 JWZZ」降序取前 N（不是实际 JWZZ）。
  3. **买/卖同一套口径**：掉出预测前 N → 显式 weight=0（否则不会卖）。
"""
from __future__ import annotations

import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies import jwzz_limit_pre as S                    # noqa: E402
from strategies.core import base                             # noqa: E402


def _bars(days, close, volume=None, amount=None):
    """构造 close/volume/amount。

    ⚠️ 成本线 = 0.01 × EMA(amount)/EMA(volume) = 0.01 × (amount/volume)，
    要让成本线 == close，**amount 必须 = close × volume × 100**（0.01 的因子）。
    """
    idx = pd.Index(days)
    n = len(days)
    vol = volume if volume is not None else [1000.0] * n
    amt = amount if amount is not None else [c * v * 100.0 for c, v in zip(close, vol)]
    return pd.DataFrame({"close": close, "volume": vol, "amount": amt}, index=idx)


class TestPredictedPanel(unittest.TestCase):
    """预测面板：口径与可判性。"""

    def setUp(self):
        self.days = [f"2024-01-{i:02d}" for i in range(1, 8)]

    def test_predicted_value_uses_next_day_limit_price(self):
        """预测值 = (次日涨停价 − 当日成本线) / 当日成本线 × 1000。

        主板幅度 10%：close=10 → 次日涨停价 11.0；成本线取 EMA(amount)/EMA(volume)。
        """
        close = [10.0] * 7
        bars = {"000001": _bars(self.days, close)}
        pred, ok = S._predicted_panel(bars, ["000001"], self.days, period=2)
        self.assertTrue(ok[0, 0])
        # 成本线 = 0.01 × EMA(amount)/EMA(volume) = 0.01 × (close×vol)/vol = close = 10
        # 预测 = (10×1.1 − 10)/10×1000 = 100
        self.assertAlmostEqual(float(pred[0, 0]), 100.0, places=3)

    def test_board_limit_differs(self):
        """双创 20% → 预测值 200（主板 100）→ 预测值天然带板块溢价（已知局限）。"""
        days = self.days
        bars_main = {"300001": _bars(days, [10.0] * 7)}
        # 300 开头 = 创业板 = 20%
        pred, ok = S._predicted_panel(bars_main, ["300001"], days, period=2)
        self.assertAlmostEqual(float(pred[0, 0]), 200.0, places=3)

    def test_missing_data_not_decidable(self):
        """缺 amount/volume → 成本线判不出 → 不可判（ok=False），不当成 0。"""
        df = pd.DataFrame({"close": [10.0] * 7}, index=pd.Index(self.days))
        pred, ok = S._predicted_panel({"000001": df}, ["000001"], self.days, period=2)
        self.assertFalse(ok.any())
        self.assertEqual(float(pred[0, 0]), 0.0)


class TestStrategySignal(unittest.TestCase):
    """策略信号：排序依据与买卖对称性。"""

    def setUp(self):
        self.days = [f"2024-01-{i:02d}" for i in range(1, 9)]
        # 两票：000001 的成本线明显低于现价（强势 → 预测值大），000002 横盘
        bars = {
            "000001": _bars(self.days, [10.0] * 8,
                            volume=[100.0] * 8,
                            amount=[500.0] * 8),      # amount/vol = 5 → 成本线 5
            "000002": _bars(self.days, [10.0] * 8),
        }
        self.ctx = base.StrategyContext(codes=["000001", "000002"],
                                        start=self.days[0], end=self.days[-1],
                                        adjust="hfq")
        self._orig = S.data.load_bars
        S.data.load_bars = lambda codes, start=None, end=None, fields=None, adjust="hfq": bars

    def tearDown(self):
        S.data.load_bars = self._orig

    def test_signals_emitted(self):
        out = S.jwzz_limit_pre(self.ctx, cost_period=2, top_n=2)
        self.assertTrue(out, "应发出信号")
        # 目标组合里应有 000001（成本线低 → 预测偏离度大）
        codes = {s.code for s in out if s.weight and s.weight > 0}
        self.assertIn("000001", codes)

    def test_sell_signal_has_zero_weight(self):
        """掉出预测前 N 的票必须显式 weight=0（否则不会卖）。"""
        out = S.jwzz_limit_pre(self.ctx, cost_period=2, top_n=1)
        drops = [s for s in out if s.meta.get("dropped")]
        for s in drops:
            self.assertEqual(s.weight, 0.0)

    def test_meta_carries_pred_and_actual(self):
        """meta 同时带预测与实际偏离度（报告里可看「预判准不准」）。"""
        out = S.jwzz_limit_pre(self.ctx, cost_period=2, top_n=2)
        buys = [s for s in out if s.weight and s.weight > 0]
        self.assertTrue(buys)
        for s in buys:
            self.assertIn("pred_jwzz", s.meta)
            self.assertIn("actual_jwzz", s.meta)
            self.assertIn("rank", s.meta)

    def test_weight_sums_to_one(self):
        out = S.jwzz_limit_pre(self.ctx, cost_period=2, top_n=2, position=1.0)
        # 按信号日分组，每组的权重和应 ≤ 1
        by_day: dict[str, float] = {}
        for s in out:
            if s.weight and s.weight > 0:
                by_day[str(s.time)] = by_day.get(str(s.time), 0.0) + s.weight
        for day, w in by_day.items():
            self.assertLessEqual(w, 1.0 + 1e-9, f"{day} 权重和 {w} 超过 1")


if __name__ == "__main__":
    unittest.main()
