# -*- coding: utf-8 -*-
"""「隔日涨停触发买入」诊断档位的回归测试。

三条底线（按重要性排）：
  1. **默认路径逐位不变**：`buy_mode` 不给（= open）时，净值 / 指标 / 逐笔
     与改动前**完全一致** —— 这是「不影响现有统计方法」的硬保证。
  2. **只有买入价变**：新档位只改买入价与买入可达性；卖出价、成本、
     一字板 / 撤单 / 异动 / max_buy_price 约束**全部照旧**。
  3. **未触发不建仓**：条件单没等到涨停价 → 该份额度当日为现金、不重分配。
"""
from __future__ import annotations

import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import stats                                  # noqa: E402
from core.limit_price import limit_trigger_buy                    # noqa: E402


def _bars(days, opens, highs, lows, closes, volumes=None):
    """构造 raw OHLCV（未复权）DataFrame。"""
    idx = pd.Index(days)
    n = len(days)
    return pd.DataFrame({
        "open": opens, "high": highs, "low": lows, "close": closes,
        "volume": volumes if volumes is not None else [1000.0] * n,
    }, index=idx)


class TestLimitTriggerBuy(unittest.TestCase):
    """core/limit_price.limit_trigger_buy 的判定。"""

    def test_one_word_board_cannot_buy(self):
        """一字板（low == 涨停价）→ 板上全是买单 → 买不进。"""
        pc = 10.0
        ok, px = limit_trigger_buy(close=11.0, high=11.0, low=11.0, prev_close=pc, thr=0.10)
        self.assertFalse(ok, "一字板必须判为买不进")
        self.assertEqual(px, 0.0)

    def test_touched_limit_can_buy_at_limit_price(self):
        """盘中触及涨停价且打开过 → 条件单成交，成交价 = 涨停价。"""
        ok, px = limit_trigger_buy(close=11.0, high=11.0, low=10.5, prev_close=10.0, thr=0.10)
        self.assertTrue(ok, "触及涨停价（打开过）应判为可成交")
        self.assertAlmostEqual(px, 11.0, places=2)

    def test_touched_but_closed_below_still_triggers(self):
        """⚠️ 触及涨停价但**收盘没封住** → 条件单**照样成交**。

        这是实盘语义：条件单在开板那一刻就成交了，收盘价与成交与否无关。
        （曾经误写成「收盘必须封住涨停价」→ 把大量本该成交的建仓判成未触发，
          未触发次数被严重高估。）
        """
        ok, px = limit_trigger_buy(close=10.6, high=11.0, low=10.5,
                                   prev_close=10.0, thr=0.10)
        self.assertTrue(ok, "盘中触及过涨停价 → 条件单已触发（不要求收盘封住）")
        self.assertAlmostEqual(px, 11.0, places=2)

    def test_never_touched_limit_no_trigger(self):
        """没触及涨停价 → 条件单不触发 → 不建仓。"""
        ok, px = limit_trigger_buy(close=10.5, high=10.6, low=10.2, prev_close=10.0, thr=0.10)
        self.assertFalse(ok, "没触及涨停价 → 条件单不触发")
        self.assertEqual(px, 0.0)

    def test_high_just_below_limit_does_not_trigger(self):
        """最高价差半分钱没到涨停 → 不触发（容差不能放宽成「接近就算」）。"""
        ok, _ = limit_trigger_buy(close=10.9, high=10.99, low=10.5,
                                  prev_close=10.0, thr=0.10)
        self.assertFalse(ok, "high=10.99 未到涨停价 11.0 → 不触发")

    def test_board_limit_differs_by_segment(self):
        """双创 20%：主板涨停价在双创口径下不算涨停。"""
        # 昨收 10 → 主板涨停价 11.0；双创涨停价 12.0
        ok_main, _ = limit_trigger_buy(close=11.0, high=11.0, low=10.5,
                                       prev_close=10.0, thr=0.10)
        ok_board, _ = limit_trigger_buy(close=11.0, high=11.0, low=10.5,
                                        prev_close=10.0, thr=0.20)
        self.assertTrue(ok_main)
        self.assertFalse(ok_board, "11.0 未达双创涨停价 12.0 → 不触发")


class TestBuyModeIsolation(unittest.TestCase):
    """默认口径（open）逐位不变 —— 「不影响现有统计方法」的硬保证。"""

    def _run(self, buy_mode=None):
        days = pd.Index([f"2024-01-{i:02d}" for i in range(1, 9)])
        # 票 A：连涨；票 B：横盘
        closes = {
            "000001": [10.0, 10.5, 11.0, 11.5, 12.0, 12.5, 13.0, 13.5],
            "000002": [20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0],
        }
        positions = {c: pd.Series([0.5] * 8, index=days) for c in closes}
        close_by_code = {c: pd.Series(v, index=days) for c, v in closes.items()}
        raw = {}
        for c, v in closes.items():
            raw[c] = _bars(days, v, v, v, v)
        kw = dict(initial_capital=100000.0, commission=0.0003, stamp_duty=0.001,
                  slippage=0.0005, min_commission=5.0, lot_size=100)
        if buy_mode is None:
            return stats.compute(positions, close_by_code, raw_by_code=raw, **kw)
        return stats.compute(positions, close_by_code, raw_by_code=raw,
                             buy_mode=buy_mode, **kw)

    def test_default_path_unchanged(self):
        """不给 buy_mode → 与显式 open 完全一致，且口径标记是默认档。"""
        a = self._run(None)
        b = self._run(stats.BUY_MODE_OPEN)
        want_version, want_model = stats.execution_profile(
            stats.BUY_MODE_OPEN, stats.SELL_MODE_OPEN)
        self.assertEqual(a["metrics"]["equity_model"], want_model)
        self.assertEqual(a["metrics"]["execution_model"], want_model)
        self.assertEqual(a["metrics"]["schema_version"], want_version)
        self.assertEqual(a["metrics"]["buy_mode"], stats.BUY_MODE_OPEN)
        np.testing.assert_array_equal(np.array(a["equity"]), np.array(b["equity"]))
        for key in ("total_return", "sharpe", "max_drawdown", "num_trades_eff",
                    "annual_return", "profit_factor"):
            self.assertEqual(a["metrics"][key], b["metrics"][key], f"{key} 不该变")

    def test_new_mode_is_marked_in_metrics(self):
        """新档位必须自证口径（否则新旧数字会被误当同口径对比）。"""
        out = self._run(stats.BUY_MODE_LIMIT_TRIGGER)
        want_version, want_model = stats.execution_profile(
            stats.BUY_MODE_LIMIT_TRIGGER, stats.SELL_MODE_OPEN)
        self.assertEqual(out["metrics"]["equity_model"], want_model)
        self.assertEqual(out["metrics"]["schema_version"], want_version)
        self.assertEqual(out["metrics"]["buy_mode"], stats.BUY_MODE_LIMIT_TRIGGER)
        # ⚠️ 与默认档的版本号必须不同（两个口径的数字不可直接对比）
        self.assertNotEqual(
            want_version,
            stats.execution_profile(stats.BUY_MODE_OPEN, stats.SELL_MODE_OPEN)[0])
        self.assertIn("limit_trigger", out)
        # 诊断口径的已知近似必须显式声明在 flags 里
        joined = " ".join(out.get("flags") or [])
        self.assertIn("limit_trigger_buy", joined)

    def test_new_mode_never_buys_when_not_triggered(self):
        """横盘票（永不涨停）→ 新档位一笔都成交不了（条件单从未触发）。"""
        out = self._run(stats.BUY_MODE_LIMIT_TRIGGER)
        trig = out["limit_trigger"]
        # ⚠️ 引擎语义：没买成**次日会再试**（每日重试，与既有一字板拦截同一套），
        #    所以 missed 按「交易日×票」计，不是按「笔」计。
        self.assertGreater(trig["missed_builds"], 0, "从未涨停 → 应有未触发记录")
        # 关键：新口径下没有任何一笔建仓成交 → 净值恒等于初始资金
        self.assertAlmostEqual(float(out["metrics"]["total_return"]), 0.0, places=6)

    def test_new_mode_buys_at_limit_price(self):
        """触及涨停的执行日 → 按涨停价买入（成交价 = 涨停价，不是开盘价）。"""
        days = pd.Index([f"2024-01-{i:02d}" for i in range(1, 7)])
        # 权重在 01-02 从 0 变 1 → **执行日 = 01-03**（信号整体右移一格）。
        # 01-03：昨收 10.0 → 涨停价 11.0；开 10.2、收 11.0、最低 10.5（触及后打开过）
        #   → 条件单触发 → 成交价 = 11.0（涨停价），而不是开盘价 10.2。
        opens = [9.9, 10.0, 10.2, 10.5, 10.5, 10.5]
        highs = [10.0, 10.1, 11.0, 11.0, 11.0, 11.0]
        lows = [9.8, 9.9, 10.5, 10.5, 10.5, 10.5]
        closes = [10.0, 10.0, 11.0, 11.0, 11.0, 11.0]
        positions = {"000001": pd.Series([0.0, 1.0, 1.0, 1.0, 1.0, 1.0], index=days)}
        close_by_code = {"000001": pd.Series(closes, index=days)}
        raw = {"000001": _bars(days, opens, highs, lows, closes)}
        out = stats.compute(positions, close_by_code, raw_by_code=raw,
                            buy_mode=stats.BUY_MODE_LIMIT_TRIGGER,
                            initial_capital=100000.0, commission=0.0, stamp_duty=0.0,
                            slippage=0.0, min_commission=0.0, lot_size=0)
        trades = out.get("trades") or []
        self.assertTrue(trades, "执行日触及涨停 → 应有成交")
        buys = [t for t in trades if t.get("buy_price")]
        self.assertTrue(buys, "应有一笔买入")
        # 买入价 = 涨停价 11.0（**不是**开盘价 10.2）
        self.assertAlmostEqual(float(buys[0]["buy_price"]), 11.0, places=2,
                               msg="买入价必须是涨停价，不是开盘价")
        # 该笔不计入「未触发」：missed 应为 0
        trig = out["limit_trigger"]
        self.assertEqual(trig["missed_builds"], 0)

    def test_new_mode_misses_when_no_trigger(self):
        """执行日没触及涨停 → 条件单未触发 → 不建仓（份额度当日为现金）。"""
        days = pd.Index([f"2024-01-{i:02d}" for i in range(1, 7)])
        opens = [9.9, 10.0, 10.2, 10.3, 10.4, 10.5]
        highs = [10.0, 10.1, 10.4, 10.5, 10.6, 10.7]
        lows = [9.8, 9.9, 10.1, 10.2, 10.3, 10.4]
        closes = [10.0, 10.0, 10.3, 10.4, 10.5, 10.6]   # 从未涨停
        positions = {"000001": pd.Series([0.0, 1.0, 1.0, 1.0, 1.0, 1.0], index=days)}
        close_by_code = {"000001": pd.Series(closes, index=days)}
        raw = {"000001": _bars(days, opens, highs, lows, closes)}
        out = stats.compute(positions, close_by_code, raw_by_code=raw,
                            buy_mode=stats.BUY_MODE_LIMIT_TRIGGER,
                            initial_capital=100000.0, commission=0.0, stamp_duty=0.0,
                            slippage=0.0, min_commission=0.0, lot_size=0)
        self.assertFalse(out.get("trades"), "未触发 → 不应有成交")
        trig = out["limit_trigger"]
        # 引擎每日重试 → 未触发按「交易日×票」计（≥1）
        self.assertGreaterEqual(trig["missed_builds"], 1, "未触发的建仓应计入 missed")
        # 净值恒等于初始资金（没建仓 → 没收益也没成本）
        self.assertAlmostEqual(float(out["metrics"]["total_return"]), 0.0, places=6)


if __name__ == "__main__":
    unittest.main()
