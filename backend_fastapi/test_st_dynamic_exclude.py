# -*- coding: utf-8 -*-
"""当日视角 ST/*ST 动态剔除的契约测试（st_exclude）。

口径：基准日已戴帽 → 范围层整票剔；区间中途戴帽 → 成交层从戴帽日起
**拦建仓**，已持有票仍按策略卖信号 + 当日 ST 幅度处理（不强制平仓）。
判定只走 core/st_intervals.st_day_types，当日视角、无前视。
"""
import os
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import stats                                      # noqa: E402

CODE = "600000"
# 连续交易日；信号日 → 次日执行。ST 从 2024-01-10 起戴帽。
ROWS = [("2024-01-08", 10.0), ("2024-01-09", 10.0),
        ("2024-01-10", 10.0), ("2024-01-11", 10.0),
        ("2024-01-12", 10.0), ("2024-01-15", 10.0)]
ST_IVS = {CODE: [{"start_date": "2024-01-10", "end_date": "",
                  "st_type": "st"}]}


def _run(weights, st_exclude, st_intervals=ST_IVS, mode="block"):
    dates = [d for d, _ in ROWS]
    close = pd.Series([v for _, v in ROWS], index=dates)
    raw = pd.DataFrame({"open": [v for _, v in ROWS],
                        "high": [v for _, v in ROWS],
                        "low": [v for _, v in ROWS],
                        "close": [v for _, v in ROWS]}, index=dates)
    pos = pd.Series([weights.get(d, 0.0) for d in dates], index=dates)
    return stats.compute({CODE: pos}, {CODE: close}, raw_by_code={CODE: raw},
                         st_intervals=st_intervals, st_exclude=st_exclude,
                         st_build_mode=mode)


class TestStDynamicExclude(unittest.TestCase):
    def test_disabled_by_default_no_behavior_change(self):
        """未启用 st_exclude → 零拦截，与旧口径完全一致。"""
        w = {"2024-01-08": 1.0}
        res = _run(w, st_exclude=False)
        self.assertFalse(res["st_dynamic"]["enabled"])
        self.assertEqual(0, res["st_dynamic"]["skipped_builds"])
        buys = [t for t in res["trades"] if t.get("buy_date")]
        self.assertEqual(1, len(buys))
        self.assertEqual("2024-01-09", buys[0]["buy_date"])

    def test_build_after_st_start_is_blocked(self):
        """戴帽日的信号 → 次日建仓被拦（执行日 01-11 已戴帽，当日视角）。"""
        # 01-10 发 1.0 → 01-11 执行（ST 生效中）→ 应被拦
        w = {"2024-01-10": 1.0}
        res = _run(w, st_exclude=True)
        self.assertTrue(res["st_dynamic"]["enabled"])
        self.assertEqual(1, res["st_dynamic"]["skipped_builds"])
        self.assertGreater(res["st_dynamic"]["skipped_weight"], 0)
        buys = [t for t in res["trades"] if t.get("buy_date")]
        self.assertEqual(0, len(buys))
        reasons = [b.get("reason") for b in res.get("build_failures", [])]
        self.assertIn("st_risk_warning", reasons)

    def test_build_before_st_start_still_fills(self):
        """戴帽前的信号正常建仓（不受后续戴帽影响）。"""
        w = {"2024-01-08": 1.0}   # 01-09 执行，尚未戴帽
        res = _run(w, st_exclude=True)
        self.assertEqual(0, res["st_dynamic"]["skipped_builds"])
        buys = [t for t in res["trades"] if t.get("buy_date")]
        self.assertEqual(1, len(buys))

    def test_held_from_before_st_can_still_sell_after_cap(self):
        """戴帽前建仓 → 戴帽后清仓信号照常执行（不强制平仓、不被 ST 拦）。"""
        # 01-08 发 1.0 → 01-09 建仓（未戴帽）；01-09 发 0 → 01-10 卖出（刚戴帽）
        w = {"2024-01-08": 1.0, "2024-01-09": 0.0}
        res = _run(w, st_exclude=True)
        self.assertEqual(0, res["st_dynamic"]["skipped_builds"])
        buys = [t for t in res["trades"] if t.get("buy_date")]
        sells = [t for t in res["trades"] if t.get("sell_date")]
        self.assertEqual(1, len(buys))
        self.assertEqual(1, len(sells))   # 持有票卖出不受 ST 建仓屏蔽影响

    def test_half_mode_allows_buy_at_half_weight(self):
        """实验档 half：戴帽日建仓不拦，但买入金额约为满仓的一半。"""
        w = {"2024-01-10": 1.0}   # 01-11 执行，已戴帽
        full = _run(w, st_exclude=False)          # 不限：满仓建仓
        half = _run(w, st_exclude=True, mode="half")
        f_buy = next(t for t in full["trades"] if t.get("buy_date"))
        h_buy = next(t for t in half["trades"] if t.get("buy_date"))
        self.assertAlmostEqual(f_buy["buy_notional"] / 2, h_buy["buy_notional"], delta=1)
        self.assertEqual(0, half["st_dynamic"]["skipped_builds"])  # 未拦

    def test_half_mode_default_block_unchanged(self):
        """默认 block：未显式传 mode 时仍是完全拦截（生产的零改变保证）。"""
        w = {"2024-01-10": 1.0}
        res = _run(w, st_exclude=True)   # 不传 mode → 默认 block
        self.assertEqual(1, res["st_dynamic"]["skipped_builds"])
        self.assertEqual(0, len([t for t in res["trades"] if t.get("buy_date")]))


if __name__ == "__main__":
    unittest.main()
