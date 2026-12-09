# -*- coding: utf-8 -*-
"""引擎缺陷回归测试（两处，均由实测报告暴露）。

## ① `metrics.bankrupt` 与 `equity` 矛盾

旧写法把破产检测藏在 `ruin_threshold is not None` 里面：
`ruin_threshold=None`（默认，不截断）时，净值可以一路跌到负数，
`bankrupt_idx` 恒为 -1 → `metrics.bankrupt=false`，与同报告的 equity
直接矛盾（实测 YHDNS 12/7 报告：equity 末值 -797523，bankrupt 却写 false）。

报告读者靠 `bankrupt` 判断「这份报告的绩效数字还能不能引用」——
标记错了，结论就错了。

判定口径（本次定稿）：
- `bankrupt` = 爆仓了：阈值截断触发 **或** 净值真的跌到 ≤ 0，取较早的那个；
- `bankrupt_truncated` = 是否**因阈值**触发了清仓冻结（行为，可与事实分开）。

⚠️ 不能只看「净值归零」：ruin_threshold=0.5 这类提前截断会让净值冻结在
50%、永远不归零 → 只看归零会把明明被强制平仓的 run 标成 false（回归）。
⚠️ 也不能只看「阈值截断」：默认 None（不截断）时那条路根本不会赋值。

### 净值怎么才会变负（写测试时踩过的坑）

乘性衰减**永远差不到 0**（0.7^n → 0 但不穿过 0），单日跌幅 > 50% 又会被
引擎当「数据错误」屏蔽成 0 收益（`_IMPOSSIBLE_RET`）。真正把净值打成负数的
是**固定成本**：最低佣金 ≥ 金额时，卖出那一笔的绝对成本会超过当时的净值。
这正是 YHDNS 12/7 的真实机理（`min_commission=5` 元 × 大量小仓位）。

## ② 逐笔 `buy_reason` / `sell_reason` 与信号日错位一天

归因索引 `_TRADE_REASONS` 由 `base.signal_meta_index` 建立，**键是信号日**
（`s.time`）；而 `compute()` 已把目标权重整体右移一格
（`W[t] = W_sig[t-1]`，信号日 t-1 的权重在执行日 t 生效）。

旧写法在 `_build_trades` 里按**执行日** `common[t]` 查表 → 整体错位一天，
拿到的是**次日**才执行的那个信号的理由。实测 YHDNS 12/7 报告里 51390 笔成交中，
7540 笔「买入」挂着"跌出目标组合"、3622 笔「卖出」挂着"上穿阈值"
—— 买卖理由互串，正是这个错位的产物。

修好后：执行日 t 的成交，其理由取自**信号日** `common[t-1]`，
与 `base.diff_trades`（那边也是按信号日查）同一口径。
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


def _bars(closes):
    """把收盘价序列做成 raw K 线（open = high = low = close）。

    ⚠️ **新引擎（显式资金+股数）必须有 raw 价才能成交**：
    成交价取的是**执行日开盘价**，没有 raw 就没有成交价 → 引擎不造价、
    当日不成交（并显式告警 `no_raw_price`）。
    本文件测的是「破产标记」与「归因日期」两件事，与价格路径无关 →
    取 open = close 让期望值可手算。
    """
    return pd.DataFrame({
        "open": list(closes), "high": list(closes), "low": list(closes),
        "close": list(closes), "volume": [1000.0] * len(closes),
    }, index=pd.Index(DATES))


def _run(positions, closes, *, signal_meta=None, ruin_threshold=None,
         initial_capital=100000.0, commission=0.0, min_commission=0.0,
         lot_size=100):
    return stats.compute(
        {CODE: pd.Series(positions, index=pd.Index(DATES), dtype=float)},
        {CODE: pd.Series(closes, index=pd.Index(DATES), dtype=float)},
        raw_by_code={CODE: _bars(closes)},
        initial_capital=initial_capital,
        commission=commission, stamp_duty=0.0, slippage=0.0,
        min_commission=min_commission,
        lot_size=lot_size,
        signal_meta=signal_meta or {},
        ruin_threshold=ruin_threshold,
    )


class TestBankruptFlag(unittest.TestCase):
    """① bankrupt 标记必须与 equity 一致。"""

    def test_nav_negative_without_truncation_is_marked_bankrupt(self):
        """不启用截断（ruin_threshold=None）+ 净值跌成负数 → bankrupt 必须为 true。

        这是实测 YHDNS 12/7 报告的形态：equity 末值 -797523，bankrupt 却写 false。
        净值变负的机制：最低佣金 900 元 > 卖出时那笔的净值 → 净值被扣成负数。
        """
        out = _run([0.0, 1.0, 0.0, 0.0, 0.0], [100.0] * 5,
                   initial_capital=1000.0, commission=0.0003, min_commission=900.0,
                   lot_size=0)
        m = out["metrics"]
        self.assertLess(min(out["equity"]), 0.0, "前提：净值确实转负了")
        self.assertTrue(m["bankrupt"], "净值已转负，bankrupt 必须为 true")
        # 归零点 = 净值首次 ≤ 0 的那天
        zero_day = next(d for d, v in zip(out["dates"], out["equity"]) if v <= 0)
        self.assertEqual(m["bankrupt_day"], zero_day)
        self.assertLess(m["bankrupt_nav"], 0.0)
        self.assertLess(m["bankrupt_ratio"], 0.0)
        # 未启用截断 → 曲线继续算（不是冻结值），且「是否因阈值截断」为 false
        self.assertFalse(m["bankrupt_truncated"])
        self.assertIsNone(m["bankrupt_truncated_day"])

    def test_healthy_run_is_not_marked_bankrupt(self):
        """净值始终为正 → bankrupt=false（不能因为修了就一律 true）。"""
        out = _run([0.0, 1.0, 1.0, 1.0, 1.0], [100.0, 100.0, 105.0, 110.0, 120.0])
        m = out["metrics"]
        self.assertFalse(m["bankrupt"])
        self.assertIsNone(m["bankrupt_day"])
        self.assertFalse(m["bankrupt_truncated"])

    def test_threshold_truncation_still_marks_bankrupt(self):
        """ruin_threshold=0.5（提前截断）→ 净值冻结在 50%，永远不归零。

        ⚠️ 这条锁住回归：若把 bankrupt 只绑在「净值归零」上，本例会变成 false，
        而明明账户已被强制平仓 → 报告会把爆仓 run 当成正常结果。
        """
        out = _run([0.0, 1.0, 1.0, 1.0, 1.0], [100.0, 100.0, 100.0, 70.0, 49.0],
                   commission=0.0003, ruin_threshold=0.5)
        m = out["metrics"]
        self.assertTrue(m["bankrupt"])
        self.assertTrue(m["bankrupt_truncated"])
        self.assertEqual(m["bankrupt_truncated_day"], "2024-01-08")
        # 截断后净值冻结在 ~49% → 不会再归零
        self.assertGreater(min(out["equity"]), 0.0)

    def test_threshold_zero_truncation_marks_bankrupt_at_zero(self):
        """ruin_threshold=0.0（归零即断）→ 净值在归零当天被截断。

        时序：01-04 买入扣最低佣金后净值剩 100 → 01-05 卖出又扣 900 → 净值 -800，
        当天即跌破 0 → 截断点与净值归零点同一天。
        """
        out = _run([0.0, 1.0, 0.0, 0.0, 0.0], [100.0] * 5,
                   initial_capital=1000.0, commission=0.0003, min_commission=900.0,
                   ruin_threshold=0.0, lot_size=0)
        m = out["metrics"]
        self.assertTrue(m["bankrupt"])
        self.assertTrue(m["bankrupt_truncated"])
        self.assertEqual(m["bankrupt_truncated_day"], "2024-01-05")
        self.assertLessEqual(m["bankrupt_nav"], 0.0)
        # 截断后净值冻结，不再继续往下掉
        self.assertEqual(out["equity"][-1], out["equity"][3])

    def test_nav_negative_flag_present_when_not_truncated(self):
        """未截断而净值转负 → flags 必须显式声明「绩效数字不可用于横向对比」。

        否则读者只看到 total_return=-897% 这样的数字，不知道它已失真。
        """
        out = _run([0.0, 1.0, 0.0, 0.0, 0.0], [100.0] * 5,
                   initial_capital=1000.0, commission=0.0003, min_commission=900.0,
                   lot_size=0)
        joined = " ".join(out["flags"])
        self.assertIn("nav_negative", joined)
        self.assertIn("不可用于横向对比", joined)


class TestTradeReasonSignalDay(unittest.TestCase):
    """② 逐笔理由必须取自信号日，不是执行日。"""

    def test_buy_reason_comes_from_signal_day(self):
        """信号在 d1 发出（执行 d2）→ 买入理由应是 d1 那条信号的理由。

        旧写法按执行日 d2 查 → 查不到 → buy_reason 为空。
        """
        meta = {(CODE, "2024-01-03"): ("上穿买入", {"value": 93.38})}
        out = _run([0.0, 1.0, 1.0, 1.0, 1.0], [100.0, 100.0, 101.0, 102.0, 103.0],
                   signal_meta=meta)
        buys = [t for t in out["trades"] if t.get("buy_reason")]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["buy_reason"], "上穿买入")
        self.assertEqual(buys[0]["buy_meta"], {"value": 93.38})
        # 成交日是执行日 d2（= common[t]），理由来自信号日 d1
        self.assertEqual(buys[0]["buy_date"], "2024-01-04")

    def test_sell_reason_comes_from_signal_day(self):
        """卖出信号在 d2 发出（执行 d3 清仓）→ 卖出理由应是 d2 那条。"""
        meta = {(CODE, "2024-01-04"): ("下穿卖出", {"dropped": 1})}
        out = _run([0.0, 1.0, 0.0, 0.0, 0.0], [100.0, 100.0, 101.0, 102.0, 103.0],
                   signal_meta=meta)
        sells = [t for t in out["trades"] if t.get("sell_reason")]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["sell_reason"], "下穿卖出")
        self.assertEqual(sells[0]["sell_meta"], {"dropped": 1})

    def test_reason_does_not_leak_from_next_day(self):
        """核心回归：下一日的信号理由**不得**挂到本日的成交上。

        旧写法按执行日查 → 执行日 t 拿到的是「信号日 t」那条（即 t+1 才执行）
        的理由 → 买卖理由互串。实测 YHDNS 12/7 报告里 7540 笔买入挂着
        "跌出目标组合"、3622 笔卖出挂着"上穿阈值"，就是这么来的。
        """
        meta = {
            (CODE, "2024-01-03"): ("买入理由", {}),   # 信号日 d1 → 执行 d2 买
            (CODE, "2024-01-04"): ("卖出理由", {}),   # 信号日 d2 → 执行 d3 卖
        }
        out = _run([0.0, 1.0, 0.0, 0.0, 0.0], [100.0, 100.0, 101.0, 102.0, 103.0],
                   signal_meta=meta)
        buy = next(t for t in out["trades"] if t.get("buy_date"))
        sell = next(t for t in out["trades"] if t.get("sell_date"))
        self.assertEqual(buy["buy_reason"], "买入理由")
        self.assertEqual(sell["sell_reason"], "卖出理由")
        # 反证：不能让「卖出理由」出现在买入上，反之亦然
        self.assertNotEqual(buy["buy_reason"], "卖出理由")
        self.assertNotEqual(sell["sell_reason"], "买入理由")

    def test_sell_without_signal_falls_back_to_absence_text(self):
        """卖出当天没有对应信号（调仓日未输出该票）→ 用引擎合成的兜底文案。"""
        out = _run([0.0, 1.0, 0.0, 0.0, 0.0], [100.0, 100.0, 101.0, 102.0, 103.0],
                   signal_meta={})
        sell = next(t for t in out["trades"] if t.get("sell_date"))
        self.assertEqual(sell["sell_reason"], stats._SELL_BY_ABSENCE)


if __name__ == "__main__":
    unittest.main()
