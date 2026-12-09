# -*- coding: utf-8 -*-
"""严格成交模型（一字板买不进即空仓 / 跌停卖不出即延后清仓）的单元测试。

覆盖四件事：
  1. 买入侧：一字涨停 → 当天建仓失败 → 该份额度是现金（不产生收益、不重分配）；
     且**连续多天一字板会被连续拦截**（判定基于实际持仓，不是"目标权重是否跳升"）；
  2. 卖出侧：一字跌停 → 清零延后 → 继续持有（而不是当作已卖出）；
  3. 方向对称：一字跌停时**买入是能成交的**、一字涨停时**卖出是能成交的**
     （旧写法买卖两侧共用绝对值涨跌幅，把这两类判反了）；
  4. 涨停价按 `round(prev_close×(1+幅度), 2)` 精确比对，不用「涨幅 ≥ 幅度」的近似。
"""
from __future__ import annotations

import os
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import stats  # noqa: E402

DATES = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"]
CODE = "000001"


def _mk(closes, raws):
    """closes: hfq 收盘价序列；raws: [(high, low, close), ...]（未复权）。"""
    idx = pd.Index(DATES)
    close = pd.Series(closes, index=idx, dtype=float)
    raw = pd.DataFrame(
        {
            "open": [r[2] for r in raws],
            "high": [r[0] for r in raws],
            "low": [r[1] for r in raws],
            "close": [r[2] for r in raws],
            "volume": [1000.0] * len(DATES),
        },
        index=idx,
    )
    return close, raw


def _run(positions, close, raw):
    return stats.compute(
        {CODE: pd.Series(positions, index=pd.Index(DATES), dtype=float)},
        {CODE: close},
        initial_capital=100000.0,
        commission=0.0, stamp_duty=0.0, slippage=0.0, min_commission=0.0,
        raw_by_code={CODE: raw},
    )


class TestStrictFillModel(unittest.TestCase):
    # ---------- 买入侧：一字涨停 → 空仓 ----------
    def test_consecutive_limit_up_keeps_position_empty(self):
        """d1、d2 连着两个一字涨停 → 两次建仓都没成交 → d3 才买到。

        昨收 10.00 → 涨停价 11.00；昨收 11.00 → 涨停价 12.10；
        d3 最低价 13.20 < 涨停价 13.31（开过板）→ 买得到。

        ⚠️ 期望值按**新引擎口径**手算（显式资金+股数、开盘买卖、每日再平衡到目标）：
          执行日 d2（信号日 d1）：一字涨停 → 买不进，仓位 0，净值 100000
          执行日 d3（信号日 d2）：一字涨停 → 买不进，净值 100000
          执行日 d4（信号日 d3）：可买 → nav_open = 100000（无持仓）
              目标股数 = floor(0.5 × 100000 ÷ 13.31 ÷ 100) × 100 = 3700 股
              买入 3700 × 13.31 = 49247 → 现金 50753
              收盘 13.31 → 净值 = 50753 + 3700×13.31 = 100000
          执行日 d5（信号日 d4）：nav_open = 50753 + 3700×14.00 = 102553
              目标股数 = floor(0.5 × 102553 ÷ 14.00 ÷ 100) × 100 = 3600 股
              → 卖出 100 股 @14.00 → 现金 52153
              收盘 14.00 → 净值 = 52153 + 3600×14.00 = 102553
        """
        close, raw = _mk(
            [10.00, 11.00, 12.10, 13.31, 14.00],
            [(10.00, 10.00, 10.00), (11.00, 11.00, 11.00),
             (12.10, 12.10, 12.10), (13.31, 13.20, 13.31),
             (14.00, 13.90, 14.00)],
        )
        out = _run([0.5, 0.5, 0.5, 0.5, 0.5], close, raw)
        self.assertAlmostEqual(out["equity"][-1], 102553.0, places=2)
        self.assertEqual(out["fill_blocked"]["buy_blocked"], 2)
        # 利用率：执行日 d2/d3 买不进为 0，d4 = 49247/100000，
        # d5 = 50400/102553 → 平均（从第 2 天起算）
        self.assertAlmostEqual(out["metrics"]["capital_utilization"],
                               (0.0 + 0.0 + 49247 / 100000.0 + 50400 / 102553.0) / 4,
                               places=6)

    def test_same_setup_without_limit_up_earns_return(self):
        """对照组：d1 不是一字板 → 正常建仓、正常吃涨幅。"""
        close, raw = _mk(
            [10.0, 10.0, 11.0, 12.0, 12.0],
            [(10.0, 10.0, 10.0), (10.5, 10.2, 10.0),
             (11.0, 11.0, 11.0), (12.0, 12.0, 12.0), (12.0, 12.0, 12.0)],
        )
        out = _run([0.5, 0.5, 0.5, 0.5, 0.5], close, raw)
        self.assertGreater(out["equity"][-1], 109000.0)
        self.assertEqual(out["fill_blocked"]["buy_blocked"], 0)

    # ---------- 方向对称：一字跌停的买入是能成交的 ----------
    def test_limit_down_buy_is_not_blocked(self):
        """跌停板上全是卖单 → 买单能成交 → 亏损照计（不被当成"买不进"）。

        ⚠️ 期望值按**新引擎口径**手算：
          执行日 d2（信号日 d1）：一字跌停但**买入不受阻** → 开盘 9.00 买进
              目标股数 = floor(0.5 × 100000 ÷ 9.00 ÷ 100) × 100 = 5500 股
              买入 5500 × 9.00 = 49500 → 现金 50500
              收盘 9.00 → 净值 = 50500 + 5500×9.00 = 100000
          之后每日再平衡到目标（价格不变 → 不动仓）→ 净值恒为 100000
        """
        close, raw = _mk(
            [10.0, 10.0, 9.0, 9.0, 9.0],
            [(10.0, 10.0, 10.0), (9.0, 9.0, 9.0),
             (9.0, 9.0, 9.0), (9.0, 9.0, 9.0), (9.0, 9.0, 9.0)],
        )
        out = _run([0.5, 0.5, 0.5, 0.5, 0.5], close, raw)
        self.assertAlmostEqual(out["equity"][-1], 100000.0, places=2)
        self.assertEqual(out["fill_blocked"]["buy_blocked"], 0)

    def test_limit_up_sell_is_not_blocked(self):
        """涨停板上全是买单 → 卖单能成交 → 不该被当成"卖不出"。

        ⚠️ 期望值按**新引擎口径**手算（卖出按**执行日开盘价**成交）：
          执行日 d2（信号日 d1）：建仓 @10.50
              目标股数 = floor(0.5 × 100000 ÷ 10.50 ÷ 100) × 100 = 4700 股
              买入 4700 × 10.50 = 49350 → 现金 50650
              收盘 10.50 → 净值 = 50650 + 4700×10.50 = 100000
          执行日 d3（信号日 d2 归零）：卖出 4700 股 @**开盘 11.00**
              → 现金 50650 + 4700×11.00 = 102350
              收盘 11.00 → 净值 = 102350
        """
        close, raw = _mk(
            [10.0, 10.5, 11.0, 11.0, 11.0],
            [(10.0, 10.0, 10.0), (10.6, 10.4, 10.5),
             (11.0, 11.0, 11.0), (11.0, 11.0, 11.0), (11.0, 11.0, 11.0)],
        )
        out = _run([0.5, 0.0, 0.0, 0.0, 0.0], close, raw)
        self.assertEqual(out["fill_blocked"]["sell_deferred"], 0)
        self.assertAlmostEqual(out["equity"][-1], 102350.0, places=2)

    # ---------- 卖出侧：一字跌停 → 清零延后 ----------
    def test_limit_down_sell_is_deferred(self):
        """d2 一字跌停卖不掉 → 继续持有到 d3（能卖的那天才清零）→ 继续承担 d3 的跌幅。

        ⚠️ 期望值按**新引擎口径**手算（买入开盘价、卖出开盘价）：
          执行日 d2（信号日 d1）：建仓 @10.00
              目标股数 = floor(0.5 × 100000 ÷ 10.00 ÷ 100) × 100 = 5000 股
              买入 5000 × 10.00 = 50000 → 现金 50000
              收盘 10.00 → 净值 = 100000
          执行日 d3（信号日 d2 归零）：一字跌停 → **卖不掉**，继续持有
              收盘 9.00 → 净值 = 50000 + 5000×9.00 = 95000
          执行日 d4（信号日 d3 仍为 0）：开板 → 卖出 5000 股 @**开盘 8.30**
              → 现金 50000 + 5000×8.30 = 91500
              收盘 8.30 → 净值 = 91500
        """
        close, raw = _mk(
            [10.0, 10.0, 9.0, 8.3, 8.3],
            [(10.0, 10.0, 10.0), (10.0, 10.0, 10.0),
             (9.0, 9.0, 9.0), (8.5, 8.2, 8.3), (8.4, 8.3, 8.3)],
        )
        out = _run([0.5, 0.0, 0.0, 0.0, 0.0], close, raw)
        self.assertEqual(out["fill_blocked"]["sell_deferred"], 1)
        # 延后期间仍持仓 → d3 的 10.00→9.00 跌幅照计（95000），d4 才卖
        self.assertAlmostEqual(out["equity"][-1], 91500.0, places=2)
        # 若能立即卖出（没有这条约束），就不会承担 d3 的跌幅 → 净值更高
        self.assertLess(out["equity"][-1], 95000.0)

    # ---------- 涨停价精度 ----------
    def test_limit_price_precision(self):
        """昨收 10.00 → 涨停价 11.00。最低价 10.99（开过板、买得到）不算一字板。"""
        self.assertEqual(stats._limit_prices(10.00, 0.10), (11.00, 9.00))
        self.assertFalse(stats._is_limit_up(11.00, 10.99, 10.00, 0.10))
        self.assertTrue(stats._is_limit_up(11.00, 11.00, 10.00, 0.10))
        # 跌停侧对称
        self.assertFalse(stats._is_limit_down(9.01, 9.00, 10.00, 0.10))
        self.assertTrue(stats._is_limit_down(9.00, 9.00, 10.00, 0.10))

    def test_board_limit_pct(self):
        """双创 20%、主板 10%（ST 自 2025-04 起也是 10%）。"""
        self.assertEqual(stats._limit_pct("600000"), 0.10)
        self.assertEqual(stats._limit_pct("300750"), 0.20)
        self.assertEqual(stats._limit_pct("688981"), 0.20)
        self.assertEqual(stats._limit_prices(10.00, 0.20), (12.00, 8.00))

    def test_equity_model_marker(self):
        """口径标识必须自证，否则新旧报告会被混读。

        ⚠️ 断言引用**登记表**（`stats.EXECUTION_PROFILES`）而不是硬编码字符串：
        口径改名时由登记表统一改 → 测试跟着变；硬编码则会在改名后静默失效。
        """
        close, raw = _mk([10.0] * 5, [(10.0, 10.0, 10.0)] * 5)
        out = _run([0.0] * 5, close, raw)
        want_version, want_model = stats.execution_profile(
            stats.BUY_MODE_OPEN, stats.SELL_MODE_OPEN)
        self.assertEqual(out["metrics"]["equity_model"], want_model)
        self.assertEqual(out["metrics"]["schema_version"], want_version)
        # ⚠️ 默认档必须是「开盘买 + 开盘卖」→ 新旧报告的模型名必须不同
        self.assertNotEqual(want_model, "weight_next_open_close_strict_fill")


if __name__ == "__main__":
    unittest.main()
