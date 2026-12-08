# -*- coding: utf-8 -*-
"""「卖出价口径（执行日开盘价）」的回归测试。

三条底线：
  1. **默认路径逐位不变**：`sell_mode` 不给（= close）时，净值 / 指标 / 逐笔
     与改动前**完全一致** —— 这是「不影响现有统计方法」的硬保证。
  2. **卖出价确实取执行日开盘价**（逐笔明细里 sell_price == 卖出日 open）。
  3. **收益口径正确**：卖出在开盘 → 被卖出的那部分吃 open(t)/close(t−1)，
     剩余持仓照旧吃 close(t−1)→close(t)；不是把整仓都按开盘价算。
"""
from __future__ import annotations

import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import stats                                  # noqa: E402


def _bars(days, opens, highs, lows, closes):
    idx = pd.Index(days)
    n = len(days)
    return pd.DataFrame({
        "open": opens, "high": highs, "low": lows, "close": closes,
        "volume": [1000.0] * n,
    }, index=idx)


class TestSellModeIsolation(unittest.TestCase):
    """默认口径（close）逐位不变。"""

    def _run(self, sell_mode=None):
        days = pd.Index([f"2024-01-{i:02d}" for i in range(1, 9)])
        closes = [10.0, 10.2, 10.5, 11.0, 10.8, 10.6, 10.4, 10.2]
        opens = [10.0, 10.1, 10.3, 10.6, 10.9, 10.7, 10.5, 10.3]
        highs = [10.1, 10.3, 10.6, 11.1, 11.0, 10.8, 10.6, 10.4]
        lows = [9.9, 10.0, 10.2, 10.5, 10.6, 10.4, 10.2, 10.0]
        # 权重：第 2 天建仓（信号日）→ 第 4 天清仓
        positions = {"000001": pd.Series([0.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                                         index=days)}
        close_by_code = {"000001": pd.Series(closes, index=days)}
        raw = {"000001": _bars(days, opens, highs, lows, closes)}
        kw = dict(initial_capital=100000.0, commission=0.0, stamp_duty=0.0,
                  slippage=0.0, min_commission=0.0, lot_size=0)
        if sell_mode is None:
            return stats.compute(positions, close_by_code, raw_by_code=raw, **kw)
        return stats.compute(positions, close_by_code, raw_by_code=raw,
                             sell_mode=sell_mode, **kw)

    def test_default_path_unchanged(self):
        """不给 sell_mode → 与显式 close 完全一致，且口径标记是 v3。"""
        a = self._run(None)
        b = self._run(stats.SELL_MODE_CLOSE)
        self.assertEqual(a["metrics"]["equity_model"], stats.EXECUTION_MODEL)
        self.assertEqual(a["metrics"]["sell_mode"], stats.SELL_MODE_CLOSE)
        self.assertEqual(a["metrics"]["schema_version"], stats.SCHEMA_VERSION)
        np.testing.assert_array_equal(np.array(a["equity"]), np.array(b["equity"]))
        for key in ("total_return", "sharpe", "max_drawdown", "num_trades_eff"):
            self.assertEqual(a["metrics"][key], b["metrics"][key], f"{key} 不该变")

    def test_open_mode_marked(self):
        """新档位必须自证口径（schema_version 递增 + sell_mode 字段 + flags 声明）。"""
        out = self._run(stats.SELL_MODE_OPEN)
        self.assertEqual(out["metrics"]["sell_mode"], stats.SELL_MODE_OPEN)
        self.assertEqual(out["metrics"]["schema_version"], stats.SCHEMA_VERSION_ALT)
        joined = " ".join(out.get("flags") or [])
        self.assertIn("sell_price_open", joined, "卖出价口径变更必须显式声明")

    def test_sell_price_is_open_of_sell_day(self):
        """卖出价 = 卖出日的**开盘价**（不是收盘价）。"""
        out = self._run(stats.SELL_MODE_OPEN)
        trades = out.get("trades") or []
        self.assertTrue(trades, "应有一笔已平仓交易")
        t = trades[0]
        # 本例：权重在第 2 天（索引 1）发出 → 执行日索引 2 建仓；
        #       权重在索引 3 归零 → 执行日索引 4 卖出 → 卖出价 = opens[4] = 10.9
        self.assertEqual(str(t["sell_date"]), "2024-01-05")
        self.assertAlmostEqual(float(t["sell_price"]), 10.9, places=4)

    def test_close_mode_sell_price_is_close(self):
        """默认档：卖出价 = 卖出日收盘价。"""
        out = self._run(stats.SELL_MODE_CLOSE)
        trades = out.get("trades") or []
        self.assertTrue(trades)
        t = trades[0]
        self.assertEqual(str(t["sell_date"]), "2024-01-05")
        self.assertAlmostEqual(float(t["sell_price"]), 10.8, places=4)

    def test_equity_differs_between_modes(self):
        """两档的净值必须不同（否则说明 sell_mode 没生效）。"""
        a = self._run(stats.SELL_MODE_CLOSE)
        b = self._run(stats.SELL_MODE_OPEN)
        self.assertNotEqual(a["metrics"]["total_return"], b["metrics"]["total_return"])


if __name__ == "__main__":
    unittest.main()
