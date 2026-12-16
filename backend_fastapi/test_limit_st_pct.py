# -*- coding: utf-8 -*-
"""涨跌停幅度 = **point-in-time ST 口径**的契约测试。

## 为什么要有这个测试

主板风险警示股（ST/*ST）的日涨跌幅在 **2026-07-06** 之前是 **±5%**
（沪深北交易所《交易规则（2026年修订）》：2026-04-24 发布、2026-07-06 施行，
主板风险警示股 5% → 10%；创业板/科创板 20%、北交所 30% 不变）。

老口径一律按 10% 判板 → 历史 ST 的一字跌停**判不出来** → 引擎以为能卖 →
按开盘价成交 → **收益偏乐观**（本项目长期挂着这个已知缺口）。

判定 ST 状态的唯一来源是 point-in-time 区间表（`core/st_intervals.py`），
幅度规则的唯一实现是 `core/limit_price.py`；本测试钉住三件事：

1. **规则本身**：主板 ST 在新规生效前 5%、生效日起 10%；双创 ST 仍 20%；
2. **区间口径**：point-in-time（`start <= day < end`，摘帽当天不再算 ST）；
3. **引擎真的用上了**：同一根 K 线，带 / 不带 ST 区间 → 一字跌停的判定
   与成交日**不同**（这是口径落地的证据，不是只改了常量）。
"""
import os
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.limit_price import (BOARD_LIMIT, MAIN_LIMIT, ST_LIMIT,       # noqa: E402
                              ST_LIMIT_CHANGE_DATE, limit_pct, limit_pct_series)
from core.st_intervals import st_day_types, st_type_at                # noqa: E402
from strategies.core import stats                                      # noqa: E402

CODE = "600000"


def _bars(rows):
    """rows: [(日期, 前收, 最低, 最高)] → 收盘价序列 + raw OHLCV。"""
    dates = [r[0] for r in rows]
    close = pd.Series([r[1] for r in rows], index=dates)
    raw = pd.DataFrame(
        {"open": [r[3] for r in rows], "high": [r[3] for r in rows],
         "low": [r[2] for r in rows], "close": [r[1] for r in rows]},
        index=dates)
    return close, raw


def _positions(weights, dates):
    return pd.Series([weights.get(d, 0.0) for d in dates], index=dates)


class TestLimitPctRule(unittest.TestCase):
    """幅度规则（唯一实现：core/limit_price.py）。"""

    def test_main_board_st_is_5pct_before_change_date(self):
        self.assertAlmostEqual(ST_LIMIT,
                               limit_pct("600001", "2026-07-03", is_st=True))
        self.assertAlmostEqual(ST_LIMIT,
                               limit_pct("600001", "2024-05-06", is_st=True))

    def test_main_board_st_is_10pct_from_change_date(self):
        self.assertAlmostEqual(MAIN_LIMIT,
                               limit_pct("600001", ST_LIMIT_CHANGE_DATE, is_st=True))
        self.assertAlmostEqual(MAIN_LIMIT,
                               limit_pct("600001", "2026-12-01", is_st=True))

    def test_non_st_main_board_is_10pct(self):
        self.assertAlmostEqual(MAIN_LIMIT, limit_pct("600001", "2024-05-06"))
        self.assertAlmostEqual(MAIN_LIMIT, limit_pct("600001", "2026-12-01"))

    def test_chinext_and_star_st_stays_20pct(self):
        """创业板 / 科创板的风险警示股一直是 20%（注册制起），新规不动它们。"""
        for code in ("300001", "301001", "688001", "689001"):
            self.assertAlmostEqual(BOARD_LIMIT,
                                   limit_pct(code, "2024-05-06", is_st=True))
            self.assertAlmostEqual(BOARD_LIMIT,
                                   limit_pct(code, ST_LIMIT_CHANGE_DATE, is_st=True))

    def test_no_day_keeps_legacy_behaviour(self):
        """不传日期 = 不认风险警示（主板 10%）→ 旧调用点行为不变。"""
        self.assertAlmostEqual(MAIN_LIMIT, limit_pct("600001"))
        self.assertAlmostEqual(MAIN_LIMIT, limit_pct("600001", None, is_st=True))

    def test_series_matches_scalar(self):
        days = ["2026-07-02", "2026-07-03", "2026-07-06"]
        types = ["st", "st", "st"]
        got = limit_pct_series("600001", days, types)
        self.assertAlmostEqual(ST_LIMIT, got[0])
        self.assertAlmostEqual(ST_LIMIT, got[1])
        self.assertAlmostEqual(MAIN_LIMIT, got[2])   # 新规生效日 → 10%


class TestStIntervalPointInTime(unittest.TestCase):
    """区间判定（唯一实现：core/st_intervals.py）。"""

    IVS = [{"start_date": "2024-01-01", "end_date": "2024-06-30", "st_type": "st"},
           {"start_date": "2025-03-01", "st_type": "star_st"}]

    def test_interval_is_start_inclusive_end_exclusive(self):
        self.assertEqual("st", st_type_at(self.IVS, "2024-01-01"))
        self.assertEqual("st", st_type_at(self.IVS, "2024-06-29"))
        self.assertEqual("", st_type_at(self.IVS, "2024-06-30"))   # 摘帽当天不再算
        self.assertEqual("", st_type_at(self.IVS, "2024-12-31"))

    def test_open_ended_interval_still_active(self):
        self.assertEqual("star_st", st_type_at(self.IVS, "2025-03-01"))
        self.assertEqual("star_st", st_type_at(self.IVS, "2026-12-01"))

    def test_day_types_matches_scalar(self):
        days = ["2023-12-29", "2024-01-01", "2024-06-30", "2025-03-01"]
        self.assertEqual(["", "st", "", "star_st"], st_day_types(self.IVS, days))
        for i, d in enumerate(days):
            self.assertEqual(st_type_at(self.IVS, d), st_day_types(self.IVS, days)[i])


class TestEngineUsesStAwareLimit(unittest.TestCase):
    """引擎真的按当日幅度判板（口径落地的证据）。"""

    # 07-03 一字跌停：high = low = close = 9.50
    #   · ST 口径（±5%）：跌停价 = round(10.00×0.95, 2) = 9.50 → **卖不出**
    #   · 旧口径（±10%）：跌停价 = round(10.00×0.90, 2) = 9.00 → 9.50 > 9.00 → 能卖
    # ⚠️ 07-01 是**信号日**（引擎的目标权重右移一格 → 07-02 才建仓），
    #    07-02 的信号（清 0）→ 07-03 执行卖出。
    ROWS = [("2026-07-01", 10.00, 9.80, 10.00),
            ("2026-07-02", 10.00, 9.80, 10.20),
            ("2026-07-03", 9.50, 9.50, 9.50),
            ("2026-07-06", 9.60, 9.40, 9.80)]

    def _run(self, rows, weights, st_intervals=None):
        close, raw = _bars(rows)
        pos = _positions(weights, list(raw.index))
        return stats.compute({CODE: pos}, {CODE: close}, raw_by_code={CODE: raw},
                             st_intervals=st_intervals)

    def _weights(self):
        return {"2026-07-01": 1.0, "2026-07-02": 0.0,
                "2026-07-03": 0.0, "2026-07-06": 0.0}

    def _st_intervals(self):
        return {CODE: [{"start_date": "2026-01-01", "end_date": "2026-09-01",
                         "st_type": "st"}]}

    def test_st_stock_limit_down_blocks_the_sell(self):
        """ST 票的一字跌停 → 卖不出 → 顺延到能卖那天（07-06）。"""
        res = self._run(self.ROWS, self._weights(), self._st_intervals())
        self.assertEqual(1, res["fill_blocked"]["sell_deferred"])
        sells = [t for t in res["trades"] if t.get("sell_date")]
        self.assertTrue(sells)
        self.assertEqual("2026-07-06", sells[0]["sell_date"])

    def test_without_st_intervals_same_bars_are_sold_on_the_day(self):
        """同一根 K 线，**不带** ST 区间（= 旧口径）→ 判不出一字跌停 → 当日卖出。"""
        res = self._run(self.ROWS, self._weights(), None)
        self.assertEqual(0, res["fill_blocked"]["sell_deferred"])
        sells = [t for t in res["trades"] if t.get("sell_date")]
        self.assertTrue(sells)
        self.assertEqual("2026-07-03", sells[0]["sell_date"])

    def test_stock_without_st_period_is_unchanged(self):
        """区间不覆盖回测期（该票当时不是 ST）→ 幅度都是 10% → 与不传区间逐位一致。"""
        weights = self._weights()
        a = self._run(self.ROWS, weights, None)
        b = self._run(self.ROWS, weights,
                      {CODE: [{"start_date": "2020-01-01", "end_date": "2020-12-31",
                               "st_type": "st"}]})
        self.assertEqual(a["equity"], b["equity"])
        self.assertEqual(a["trades"], b["trades"])


if __name__ == "__main__":
    unittest.main()
