# -*- coding: utf-8 -*-
"""新引擎（显式资金+股数）的**口径专项**测试。

⚠️ 本文件钉住的是**新口径的语义本身**（不是旧口径的延续），
期望值全部按**新口径独立手算**（算式写在注释里），不从引擎输出反推。

覆盖六件事：
  1. **现金 + 股数闭环**：nav == 现金 + Σ 股数 × 未复权收盘价（逐日成立）
  2. **先卖后买**：同一天卖出所得**当日即可用**（默认档买卖同一开盘价点）
  3. **现金约束**：钱不够 → 按比例削减建仓，并**显式计数**（不静默）
  4. **每日再平衡到目标**：非调仓日也会把持仓拉回目标权重
  5. **除权不跳变**：送转股 + 现金分红 → 净值不该凭空跳变
  6. **引擎确定性**：同参数两次跑，净值逐位一致
"""
from __future__ import annotations

import os
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import stats  # noqa: E402

DAYS = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
A = "000001"
B = "000002"


def _bars(rows) -> pd.DataFrame:
    """[(open, high, low, close), ...] → raw K 线（索引 = DAYS）。"""
    idx = pd.Index(DAYS)
    return pd.DataFrame(
        {"open": [r[0] for r in rows], "high": [r[1] for r in rows],
         "low": [r[2] for r in rows], "close": [r[3] for r in rows],
         "volume": [1000.0] * len(rows)},
        index=idx)


def _run(positions, closes, raw, **kw):
    base = dict(initial_capital=100000.0, commission=0.0, stamp_duty=0.0,
                slippage=0.0, min_commission=0.0, lot_size=100)
    base.update(kw)
    return stats.compute(positions, closes, raw_by_code=raw, **base)


def _series(vals, idx=DAYS):
    return pd.Series(vals, index=pd.Index(idx), dtype=float)


class TestCashSharesClosure(unittest.TestCase):
    """① 现金 + 股数闭环。"""

    def test_nav_equals_cash_plus_market_value(self):
        """逐日验算：nav[t] == 现金 + Σ 股数 × 未复权收盘价。

        算式（open=close，两只票各 0.5 → 执行日 01-03 建仓）：
          执行日 01-03：nav_open = 100000（空仓）
            目标 A = floor(0.5×100000 ÷ 10 ÷ 100)×100 = 5000 股 → 50000 元
            目标 B 同理 5000 股 → 50000 元 → 现金 0 → 净值 100000
          执行日 01-04：价格 20 → nav_open = 0 + 5000×20 + 5000×20 = 200000
            目标 A = floor(0.5×200000 ÷ 20 ÷ 100)×100 = 5000 股 → 不动
            收盘 20 → 净值 = 0 + 5000×20 + 5000×20 = 200000
        → 持仓段**未清仓** → 逐笔里 sell_date / sell_notional 为 None（契约如此），
          市值体现在 pnl 里。
        """
        closes = {A: _series([10.0, 10.0, 20.0, 20.0]),
                  B: _series([10.0, 10.0, 20.0, 20.0])}
        raw = {A: _bars([(10, 10, 10, 10), (10, 10, 10, 10),
                             (20, 20, 20, 20), (20, 20, 20, 20)]),
               B: _bars([(10, 10, 10, 10), (10, 10, 10, 10),
                             (20, 20, 20, 20), (20, 20, 20, 20)])}
        positions = {A: _series([0.5, 0.5, 0.5, 0.5]),
                     B: _series([0.5, 0.5, 0.5, 0.5])}
        out = _run(positions, closes, raw)
        self.assertAlmostEqual(out["equity"][1], 100000.0, places=4)
        self.assertAlmostEqual(out["equity"][3], 200000.0, places=4)
        # 逐笔：买入金额 = 股数 × 成交价（不再有「目标金额 vs shares×price」的缺口）
        a_trades = [t for t in out["trades"] if t["code"] == A]
        self.assertEqual(len(a_trades), 1)
        self.assertEqual(a_trades[0]["buy_notional"], 50000.0)
        self.assertEqual(a_trades[0]["shares"], 5000)
        # 未清仓段：sell_* 为 None，市值体现在 pnl（= 5000×20 − 50000 = 50000）
        self.assertTrue(a_trades[0]["open"])
        self.assertIsNone(a_trades[0]["sell_notional"])
        self.assertAlmostEqual(a_trades[0]["pnl"], 50000.0, places=4)


class TestSellBeforeBuy(unittest.TestCase):
    """② 先卖后买：卖出所得当日即可用。"""

    def test_same_day_sell_funds_same_day_buy(self):
        """同一天：先卖 A（开盘价）、再用卖得的钱买 B（开盘价）。

        算式（open=close=10，信号日 → 执行日**右移一天**）：
          信号日 01-02：A 1.0 → 执行日 01-03 买 A
            目标股数 = floor(1.0 × 100000 ÷ 10 ÷ 100) × 100 = 10000 股
            买入 10000×10 = 100000 → 现金 0
          信号日 01-03：A 0、B 1.0 → 执行日 01-05（两者**同一天**）
            nav_open = 0 + 10000×10 = 100000
            **先卖** A 10000 股 @10 = 100000 → 现金 100000
            **再买** B 10000 股 @10 = 100000 → 现金 0
            收盘 10 → 净值 = 0 + 10000×10 = 100000
          ⚠️ 若引擎是「先买后卖」→ 买 B 时现金是 **0** → 一手都买不起
            （B 被削减到 0 股、cash_blocked_buys=1）→ 本例即**判别开关**。
        """
        closes = {A: _series([10.0] * 4), B: _series([10.0] * 4)}
        raw = {A: _bars([(10, 10, 10, 10)] * 4),
               B: _bars([(10, 10, 10, 10)] * 4)}
        positions = {A: _series([1.0, 1.0, 0.0, 0.0]),
                     B: _series([0.0, 0.0, 1.0, 1.0])}
        out = _run(positions, closes, raw)
        b_trades = [t for t in out["trades"] if t["code"] == B]
        self.assertEqual(len(b_trades), 1)
        self.assertEqual(b_trades[0]["buy_date"], "2024-01-05")
        # 全额买到（没有被现金约束削减）→ 证明卖出所得**当日可用**
        self.assertEqual(b_trades[0]["buy_notional"], 100000.0)
        self.assertEqual(out["metrics"]["cash_capped_buys"], 0)
        self.assertEqual(out["metrics"]["cash_blocked_buys"], 0)
        # 且 A 在同一天卖掉了
        a_trades = [t for t in out["trades"] if t["code"] == A]
        self.assertEqual(a_trades[0]["sell_date"], "2024-01-05")

    def test_cash_constraint_scales_down_buy(self):
        """现金不够 → 按比例削减建仓，并**显式计数**（不静默）。

        算式：初始 10000 元；A 目标 1.0 → 1000 股 @10 = 10000（花光）
        执行日 3：A 归零、B 目标 1.0 → 需买 B 1000 股 @10 = 10000，
        但当日现金 = 卖 A 得 10000 → 恰好够 → 不削减。
        → 改为**买入价更高**的 B（@20）→ 需 10000 元但只有 10000 元现金，
        且 B 目标按 20 元计 → 目标股数 = floor(1.0×10000 ÷ 20 ÷ 100)×100 = 500 股
        = 10000 元 → 仍够。
        → 再让 B 更贵（@50）：目标股数 = floor(10000 ÷ 50 ÷ 100)×100 = 200 股 = 10000 元
        → 仍够（因为目标市值随价格同比例缩放）。
        → **真正不够**的情形：卖出价低于买入价（卖 A @10、买 B @50 但 B 权重 1.0
        而 A 的卖出所得只有 10000、B 需要 floor(10000×1.0 ÷ 50)=200股=10000 元）→ 仍够。
        → 构造**确定不够**：初始 10000；A 权重 1.0（买 1000 股 @10 = 10000，花光）；
          次日 A 权重 0.5（卖一半得 5000，剩 5000 现金 + 5000 股市值）；
          同日 B 权重 1.0 → 目标 B = floor(10000 ÷ 10 ÷ 100)×100 = 1000 股 = 10000 元
          → 现金只有 5000 → **按比例削减** → 买 500 股（5000 元）。
        """
        closes = {A: _series([10.0] * 4), B: _series([10.0] * 4)}
        raw = {A: _bars([(10, 10, 10, 10)] * 4),
               B: _bars([(10, 10, 10, 10)] * 4)}
        positions = {A: _series([1.0, 1.0, 0.5, 0.5]),
                     B: _series([0.0, 0.0, 1.0, 1.0])}
        out = _run(positions, closes, raw, initial_capital=10000.0)
        b_trades = [t for t in out["trades"] if t["code"] == B]
        self.assertEqual(len(b_trades), 1)
        # 现金只有 5000 → 目标 1000 股被按比例削减到 500 股
        self.assertEqual(b_trades[0]["buy_notional"], 5000.0)
        self.assertEqual(out["metrics"]["cash_capped_buys"], 1)
        self.assertGreater(out["metrics"]["cash_capped_shares"], 0)
        # 削减必须**显式声明**（不静默）
        joined = " ".join(out.get("flags") or [])
        self.assertIn("cash_constraint", joined)


class TestDailyRebalance(unittest.TestCase):
    """④ 每日再平衡到目标：非调仓日也会拉回目标权重。"""

    def test_non_rebalance_day_still_trims_to_target(self):
        """目标权重不变、价格上涨 → 引擎仍把仓位减回目标（每日再平衡）。

        算式（open=close，两只票各 0.5，信号日 01-02 → 执行日 01-03）：
          执行日 01-03：nav_open = 100000（空仓）
            目标 A = floor(0.5×100000 ÷ 10 ÷ 100)×100 = 5000 股 → 50000 元
            目标 B 同理 5000 股 → 50000 元 → 现金 0 → 净值 100000
          执行日 01-04：A 涨到 20、B 不变
            nav_open = 0 + 5000×20 + 5000×10 = 150000
            目标 A = floor(0.5×150000 ÷ 20 ÷ 100)×100 = 3700 股 → **卖出 1300 股**
            目标 B = floor(0.5×150000 ÷ 10 ÷ 100)×100 = 7500 股 → **买入 2500 股**
            收盘 → 净值 = 150000
          ⚠️ 若引擎只在**权重变动日**调仓（旧口径）→ A 一股都不会卖 →
            收盘净值 = 150000 也会变（A 仍持 5000 股 = 100000 + B 50000）
            → 故断言「A 确实卖出了」才区分得开。
        """
        closes = {A: _series([10.0, 10.0, 20.0, 20.0]),
                  B: _series([10.0, 10.0, 10.0, 10.0])}
        raw = {A: _bars([(10, 10, 10, 10), (10, 10, 10, 10),
                             (20, 20, 20, 20), (20, 20, 20, 20)]),
               B: _bars([(10, 10, 10, 10)] * 4)}
        positions = {A: _series([0.5, 0.5, 0.5, 0.5]),
                     B: _series([0.5, 0.5, 0.5, 0.5])}
        out = _run(positions, closes, raw)
        # 执行日 01-04：A 涨到 20 → 超配 → 卖出 1300 股（不是「涨了就一直拿着不动」）
        a_trades = [t for t in out["trades"] if t["code"] == A]
        self.assertEqual(len(a_trades), 1)
        # 未平仓段的卖出信息在 segment 内累计（sell_notional 为 None 表示未平仓）
        self.assertEqual(a_trades[0]["shares"], 3700)      # 5000 − 1300
        self.assertEqual(a_trades[0]["buy_notional"], 50000.0)
        # B 被加仓到目标 7500 股
        b_trades = [t for t in out["trades"] if t["code"] == B]
        self.assertEqual(b_trades[0]["shares"], 7500)


class TestExDividendNoJump(unittest.TestCase):
    """⑤ 除权：送转股 + 现金分红 → 净值不跳变。"""

    def test_nav_does_not_jump_on_ex_date(self):
        """除权日：10 送 3 + 每 10 股派 3 元 → 净值基本不变。

        算式：
          执行日 01-03：买 10000 股 @10 = 100000 → 现金 0 → 净值 100000
          除权日 01-04：10 送 3 → 股数 13000；每 10 股派 3 元 → 每股 0.3
            分红 = 10000 × 0.3 = 3000（按**除权前**股数派）→ 现金 3000
            除权参考价 = (10 − 0.3) ÷ 1.3 = 7.4615
            **再平衡到目标权重**（每日再平衡）：
              nav_open = 3000 + 13000×7.4615 = 3000 + 97000 = 100000
              目标股数 = floor(1.0 × 100000 ÷ 7.4615 ÷ 100) × 100 = 13400 股
              → 买 400 股 @7.4615 = 2984.6 → 现金 3000 − 2984.6 = 15.4
              收盘 → 净值 = 15.4 + 13400×7.4615 = 15.4 + 99984.1 = 99999.5
            （与除权前 100000 相差 0.5 元 = 参考价四舍五入的残差 → **没有跳变**）
        """
        closes = {A: _series([10.0, 10.0, 7.4615, 7.4615])}
        raw = {A: _bars([(10, 10, 10, 10), (10, 10, 10, 10),
                             (7.4615, 7.4615, 7.4615, 7.4615),
                             (7.4615, 7.4615, 7.4615, 7.4615)])}
        positions = {A: _series([1.0, 1.0, 1.0, 1.0])}
        ex = {A: [{"ex_date": "2024-01-04", "bonus_per_10": 3.0,
                   "transfer_per_10": 0.0, "cash_per_10": 3.0, "progress": "实施"}]}
        out = _run(positions, closes, raw, ex_dividend_by_code=ex)
        # 除权日净值 ≈ 除权前（不该凭空跳变）—— 差 0.5 元来自参考价四舍五入
        self.assertAlmostEqual(out["equity"][2], 100000.0, delta=1.0)
        # 股数 = 送股后 13000 + 再平衡买入 400 = 13400（送股确实生效）
        trades = out["trades"]
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["shares"], 13400)


class TestEngineDeterminism(unittest.TestCase):
    """⑥ 引擎确定性：同参数两次跑，净值逐位一致。"""

    def test_same_params_same_equity(self):
        closes = {A: _series([10.0, 10.5, 11.0, 11.0]),
                  B: _series([20.0, 19.5, 19.0, 19.5])}
        raw = {A: _bars([(10, 10, 10, 10), (10.5, 10.5, 10.5, 10.5),
                             (11, 11, 11, 11), (11, 11, 11, 11)]),
               B: _bars([(20, 20, 20, 20), (19.5, 19.5, 19.5, 19.5),
                             (19, 19, 19, 19), (19.5, 19.5, 19.5, 19.5)])}
        positions = {A: _series([0.5, 0.5, 0.5, 0.5]),
                     B: _series([0.5, 0.5, 0.5, 0.5])}
        a = _run(positions, closes, raw, commission=0.0003, min_commission=5.0)
        b = _run(positions, closes, raw, commission=0.0003, min_commission=5.0)
        self.assertEqual(a["equity"], b["equity"])
        self.assertEqual(a["metrics"], b["metrics"])


if __name__ == "__main__":
    unittest.main()
