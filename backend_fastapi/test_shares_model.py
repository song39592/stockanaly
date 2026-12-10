# -*- coding: utf-8 -*-
"""显式资金+股数口径（`strategies/core/shares_model.py`）的单测。

这层是**独立记账层**，不依赖回测编排 → 可独立验证：
  1. 现金 + 股数闭环：`nav == cash + Σ 股数 × 收盘价`
  2. 整手约束：股数是整手倍数；**不足一手的余款留在现金里**（不再消失）
  3. 买入按整手、卖出可零股（A 股规则）
  4. 现金约束：按比例削减，且不超出现金
  5. 除权：送转股加股、现金分红到账、**净值不跳变**
  6. 止盈止损成本基准：买入累加、卖出按比例扣减、现金分红扣减、送转不改总额

⚠️ **接口是数组版**（持仓按**列下标**索引，codes 保留下标→代码的映射）：
全市场 5559 只 × 数百天规模下，dict 记账会退到分钟级 → 数组化是必需的性能选择。
故本文件的期望值全部按**下标口径**独立手算（算式写在注释里）。
"""
from __future__ import annotations

import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core.shares_model import (          # noqa: E402
    Ledger, allocate_buys, shares_for_amount,
)


class TestLedgerCashShares(unittest.TestCase):
    """账本核心：现金 + 股数闭环。"""

    def test_nav_equals_cash_plus_market_value(self):
        # codes = ["000001", "000002"] → 下标 0 / 1
        led = Ledger(codes=["000001", "000002"], initial_capital=100000.0, lot_size=100)
        led.buy(0, 1000, 10.0, cost=5.0)
        led.buy(1, 500, 20.0, cost=5.0)
        # 算式：cash = 100000 − (1000×10 + 5) − (500×20 + 5) = 100000 − 10005 − 10005 = 79990
        expect_cash = 100000.0 - 10000.0 - 5.0 - 10000.0 - 5.0
        # 市值 = 1000×11 + 500×19 = 11000 + 9500 = 20500
        expect_mv = 1000 * 11.0 + 500 * 19.0
        self.assertAlmostEqual(led.cash, expect_cash, places=6)
        self.assertAlmostEqual(led.market_value([11.0, 19.0]), expect_mv, places=6)
        self.assertAlmostEqual(led.nav([11.0, 19.0]), expect_cash + expect_mv, places=6)

    def test_buy_respects_lot_size(self):
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        # 5000 元 ÷ 33 元 = 151.5 股 → 整手向下取整 = 1 手 = 100 股（花 3300 元）
        sh = shares_for_amount(5000.0, 33.0, lot_size=100)
        self.assertEqual(sh, 100)
        led.buy(0, sh, 33.0, cost=0.0)
        self.assertEqual(led.position("000001").shares % 100, 0, "买入必须是整手")
        self.assertEqual(led.position("000001").shares, 100)
        # 不足一手的余款留在现金里（不再凭空消失）：100000 − 100×33 = 96700
        self.assertAlmostEqual(led.cash, 100000.0 - 100 * 33.0, places=6)

    def test_leftover_cash_stays_in_cash(self):
        """买 5000 元、股价 33 → 只买得起 1 手（3300 元），余 1700 元留现金。"""
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        sh = shares_for_amount(5000.0, 33.0, lot_size=100)
        self.assertEqual(sh, 100)
        led.buy(0, sh, 33.0, cost=0.0)
        self.assertAlmostEqual(led.cash, 100000.0 - 3300.0, places=6)
        # 旧口径下这 1700 元会「凭空消失」→ 这里必须还在

    def test_sell_can_be_odd_lot(self):
        """A 股：买入必须整手，卖出可以是零股。"""
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        led.buy(0, 1000, 10.0, cost=0.0)
        led.sell(0, 37, 12.0, cost=0.0)
        self.assertEqual(led.position("000001").shares, 963)

    def test_sell_never_exceeds_held(self):
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        led.buy(0, 1000, 10.0, cost=0.0)
        led.sell(0, 5000, 12.0, cost=0.0)
        self.assertEqual(led.position("000001").shares, 0)
        self.assertGreaterEqual(led.cash, 0.0)


class TestCashConstraint(unittest.TestCase):
    """现金约束：钱不够 → 按比例削减。"""

    def test_allocate_scales_down_proportionally(self):
        # 想要：a 1000 股(10000 元) + b 500 股(10000 元) = 20000 元
        # 现金只有 10000 → 各笔按比例削减 50%
        got, spent, capped = allocate_buys(
            np.array([1000.0, 500.0]), np.array([10.0, 20.0]),
            cash=10000.0, lot_size=100)
        self.assertTrue(capped)
        self.assertLessEqual(spent, 10000.0 + 1e-6, "不能超出现金")
        # a: 1000 股 → 50% = 500 股；b: 500 股 → 50% = 250 股（整手 → 200 股）
        self.assertEqual(int(got[0]), 500)
        self.assertEqual(int(got[1]), 200)
        self.assertAlmostEqual(spent, 500 * 10.0 + 200 * 20.0, places=6)

    def test_allocate_caps_by_cash_not_by_cost(self):
        """现金约束按**买入金额**判：成本不参与缩放（否则差一笔佣金就少买一手）。

        100000 元现金、买 1000 股 @10 = 100000 → 恰好够（不因 30 元佣金少买一手）。
        """
        got, spent, capped = allocate_buys(
            np.array([1000.0]), np.array([10.0]), cash=10000.0, lot_size=100)
        self.assertFalse(capped, "金额够就不该削减（成本由净值层如实反映）")
        self.assertEqual(int(got[0]), 1000)

    def test_allocate_caps_when_amount_exceeds_cash(self):
        """买入金额**超过**现金 → 按比例削减，且削减后不超过现金。"""
        got, spent, capped = allocate_buys(
            np.array([20000.0]), np.array([10.0]), cash=10000.0, lot_size=100)
        self.assertTrue(capped)
        self.assertLessEqual(spent, 10000.0 + 1e-6, "削减后不能超出现金")
        self.assertLess(int(got[0]), 2000)

    def test_allocate_keeps_all_when_cash_sufficient(self):
        # want 是**股数**（不是金额）：1000 股 × 10 元 = 10000 元 ≤ 100000 现金 → 全买
        got, spent, capped = allocate_buys(
            np.array([1000.0]), np.array([10.0]), cash=100000.0, lot_size=100)
        self.assertFalse(capped)
        self.assertEqual(int(got[0]), 1000)
        self.assertAlmostEqual(spent, 1000 * 10.0, places=6)

    def test_allocate_ignores_zero_price(self):
        """价格为 0（无行情）→ 不买（既不买也不报错）。"""
        got, spent, capped = allocate_buys(
            np.array([1000.0, 1000.0]), np.array([10.0, 0.0]),
            cash=100000.0, lot_size=100)
        self.assertEqual(int(got[1]), 0, "零价格不得买入")
        self.assertEqual(int(got[0]), 1000)

    def test_ledger_buy_cannot_exceed_cash(self):
        """账本层的买入必须被现金挡住（不允许透支）。"""
        led = Ledger(codes=["a"], initial_capital=1000.0, lot_size=100)
        sh = shares_for_amount(5000.0, 10.0, lot_size=100)   # 算得出 500 股
        self.assertEqual(sh, 500)
        # 但现金只有 1000 → 只能买 100 股（由 allocate_buys 负责裁剪）
        got, spent, capped = allocate_buys(
            np.array([500.0]), np.array([10.0]), cash=led.cash, lot_size=100)
        self.assertTrue(capped)
        self.assertLessEqual(spent, led.cash + 1e-6)


class TestExDividend(unittest.TestCase):
    """除权：送转股 + 现金分红 → 净值不该跳变。"""

    def test_bonus_shares_increase_no_nav_jump(self):
        """10 送 3 + 每 10 股派 3 元：除权前后总资产应基本不变。"""
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        led.buy(0, 1000, 10.0, cost=0.0)
        before_cash = led.cash
        before_mv = led.market_value([10.0])
        # 除权：股数 ×1.3，每股分红 0.3（**按除权前股数派** → +300）
        added, dividend = led.apply_ex_dividend(0, shares_factor=1.3, cash_per_share=0.3)
        self.assertEqual(added, 300)
        self.assertAlmostEqual(dividend, 300.0, places=6)
        self.assertEqual(led.position("000001").shares, 1300)
        self.assertAlmostEqual(led.cash, before_cash + 300.0, places=6)
        # 除权参考价 = (10 - 0.3) / 1.3 → 市值 ≈ 1300 × 7.46 ≈ 9700，
        # 加上分红的 300 → 总资产 ≈ 10000（与除权前持平）
        ref_px = (10.0 - 0.3) / 1.3
        after_total = led.cash + led.market_value([ref_px])
        self.assertAlmostEqual(after_total, before_cash + before_mv, places=4)

    def test_dividend_only(self):
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        led.buy(0, 1000, 10.0, cost=0.0)
        c0 = led.cash
        added, dividend = led.apply_ex_dividend(0, shares_factor=1.0, cash_per_share=0.3)
        self.assertEqual(added, 0)
        self.assertAlmostEqual(dividend, 300.0, places=6)
        self.assertEqual(led.position("000001").shares, 1000)
        self.assertAlmostEqual(led.cash, c0 + 300.0, places=6)

    def test_no_position_is_noop(self):
        led = Ledger(codes=["000001"], initial_capital=1000.0, lot_size=100)
        added, dividend = led.apply_ex_dividend(0, shares_factor=1.5, cash_per_share=0.5)
        self.assertEqual(added, 0)
        self.assertAlmostEqual(dividend, 0.0, places=6)
        self.assertEqual(led.position("000001").shares, 0)
        self.assertAlmostEqual(led.cash, 1000.0, places=6)


class TestCostBasis(unittest.TestCase):
    """止盈止损的成本基准：当前持仓对应的买入金额（真实元）。

    `bought` 是累计买入额，卖出不扣减 → 不能当当前成本用；
    `cost_basis` 随卖出按比例扣减、随现金分红扣减、送转股不改总额。
    """

    def test_cost_price_is_zero_without_position(self):
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        self.assertEqual(led.cost_price(0), 0.0)
        self.assertAlmostEqual(led.position("000001").cost_basis, 0.0, places=6)

    def test_buy_increases_basis_and_sell_reduces_it_proportionally(self):
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        # 两次买入：1000×10 + 500×12 = 16000，共 1500 股 → 均价 16000/1500
        led.buy(0, 1000, 10.0, cost=30.0)
        led.buy(0, 500, 12.0, cost=30.0)
        self.assertAlmostEqual(led.position("000001").cost_basis, 16000.0, places=6)
        avg = 16000.0 / 1500.0
        self.assertAlmostEqual(led.cost_price(0), avg, places=6)

        # 卖出 600 股（占 40%）→ 基准扣 40% = 6400，剩 9600 / 900 股，均价不变
        led.sell(0, 600, 14.0, cost=30.0)
        self.assertEqual(led.position("000001").shares, 900)
        self.assertAlmostEqual(led.position("000001").cost_basis, 9600.0, places=6)
        self.assertAlmostEqual(led.cost_price(0), avg, places=6)

        # 清仓 → 基准归零；此后再查成本价仍是 0
        led.sell(0, 900, 14.0, cost=30.0)
        self.assertEqual(led.position("000001").shares, 0)
        self.assertAlmostEqual(led.position("000001").cost_basis, 0.0, places=6)
        self.assertEqual(led.cost_price(0), 0.0)

    def test_cash_dividend_reduces_basis(self):
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        led.buy(0, 1000, 10.0, cost=0.0)
        led.apply_ex_dividend(0, shares_factor=1.0, cash_per_share=0.3)
        # 每股派 0.3 × 1000 股 = 300 元已到账 → 基准从 10000 降到 9700
        self.assertAlmostEqual(led.position("000001").cost_basis, 9700.0, places=6)
        self.assertAlmostEqual(led.cost_price(0), 9.7, places=6)

    def test_bonus_shares_keep_total_basis(self):
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        led.buy(0, 1000, 10.0, cost=0.0)
        led.apply_ex_dividend(0, shares_factor=1.5, cash_per_share=0.0)
        # 10 送 5：股数 1000 → 1500，基准仍是 10000 → 每股成本自然降到 10000/1500
        self.assertEqual(led.position("000001").shares, 1500)
        self.assertAlmostEqual(led.position("000001").cost_basis, 10000.0, places=6)
        self.assertAlmostEqual(led.cost_price(0), 10000.0 / 1500.0, places=6)

    def test_cash_dividend_and_bonus_shares_together(self):
        led = Ledger(codes=["000001"], initial_capital=100000.0, lot_size=100)
        led.buy(0, 1000, 10.0, cost=0.0)
        led.apply_ex_dividend(0, shares_factor=1.3, cash_per_share=0.3)
        # 先按旧股数派现 300（基准 10000 → 9700），再送转至 1300 股
        self.assertEqual(led.position("000001").shares, 1300)
        self.assertAlmostEqual(led.position("000001").cost_basis, 9700.0, places=6)
        self.assertAlmostEqual(led.cost_price(0), 9700.0 / 1300.0, places=6)


if __name__ == "__main__":
    unittest.main()
