# -*- coding: utf-8 -*-
"""ST/*ST 动态剔除的**前置过滤**契约测试。

口径（2026-12-18.b）：

* 基准日已戴帽 → 范围层整票剔；
* 区间中途戴帽 → **策略层**在生成信号、排名/截断之前从买入候选里去掉；
  因此 ST 票不会进成交表，也不会生成 build_failures；
* 已持有票不因戴帽被前置过滤强制卖出；卖出仍按策略卖信号 + 当日 ST 幅度处理；
* `st_build_mode='half'` 是实验档，不做前置剔除，只在成交层把戴帽票建仓减半。

判定只走 `core/st_intervals.st_day_types`，执行日视角、无前视。
"""
import os
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import stats                                      # noqa: E402
from strategies.core.base import StrategyContext                       # noqa: E402
from strategies.core.st_filter import filter_buy_rows, st_buy_mask     # noqa: E402

CODE = "600000"
OTHER = "600001"
# 连续交易日；信号日 → 次日执行。ST 从 2024-01-10 起戴帽。
DAYS = ["2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11",
        "2024-01-12", "2024-01-15"]
ST_IVS = {CODE: [{"start_date": "2024-01-10", "end_date": "",
                  "st_type": "st"}]}


def _ctx(st_exclude=True, mode="block"):
    ctx = StrategyContext(codes=[CODE, OTHER], start=DAYS[0], end=DAYS[-1],
                          adjust="hfq", st_intervals=ST_IVS,
                          st_exclude=st_exclude, st_build_mode=mode)
    ctx.st_prefilter = {}
    return ctx


class TestStPrefilter(unittest.TestCase):
    def test_disabled_mask_all_true(self):
        ctx = _ctx(st_exclude=False)
        mask = st_buy_mask(ctx, DAYS, [CODE, OTHER])
        self.assertTrue(bool(mask.all()))
        self.assertNotIn("enabled", ctx.st_prefilter)

    def test_execution_day_state_blocks_buy_candidate(self):
        """信号日 01-09 → 执行日 01-10 已戴帽 → 该候选被过滤。"""
        ctx = _ctx()
        mask = st_buy_mask(ctx, DAYS, [CODE, OTHER])
        # 01-09 是 DAYS[1]，对应执行日 DAYS[2]=01-10
        self.assertFalse(bool(mask[1, 0]))
        self.assertTrue(bool(mask[1, 1]))

    def test_filter_buy_rows_keeps_held_name(self):
        """已持有票即使戴帽也不被前置过滤强制卖出。"""
        ctx = _ctx()
        mask = st_buy_mask(ctx, DAYS, [CODE, OTHER])
        kept = filter_buy_rows(ctx, [0, 1], mask, 1, [CODE, OTHER], held={CODE})
        self.assertEqual([0, 1], list(kept))
        self.assertEqual(0, ctx.st_prefilter["candidates_filtered"])

    def test_filter_buy_rows_counts_new_candidate(self):
        ctx = _ctx()
        mask = st_buy_mask(ctx, DAYS, [CODE, OTHER])
        kept = filter_buy_rows(ctx, [0, 1], mask, 1, [CODE, OTHER])
        self.assertEqual([1], list(kept))
        self.assertEqual(1, ctx.st_prefilter["candidates_filtered"])
        self.assertIn(CODE, ctx.st_prefilter["codes"])

    def test_half_mode_has_no_prefilter_mask(self):
        ctx = _ctx(mode="half")
        mask = st_buy_mask(ctx, DAYS, [CODE, OTHER])
        self.assertTrue(bool(mask.all()))


class TestStatsNoLongerBuildBlocksSt(unittest.TestCase):
    def _run(self, weights, st_exclude=True, mode="block"):
        close = pd.Series([10.0] * len(DAYS), index=DAYS)
        raw = pd.DataFrame({"open": [10.0] * len(DAYS),
                            "high": [10.0] * len(DAYS),
                            "low": [10.0] * len(DAYS),
                            "close": [10.0] * len(DAYS)}, index=DAYS)
        pos = pd.Series([weights.get(d, 0.0) for d in DAYS], index=DAYS)
        return stats.compute({CODE: pos}, {CODE: close}, raw_by_code={CODE: raw},
                             st_intervals=ST_IVS, st_exclude=st_exclude,
                             st_build_mode=mode)

    def test_no_st_build_failure_rows(self):
        """成交层不再产生 st_risk_warning；前置过滤发生在策略层。"""
        res = self._run({"2024-01-09": 1.0})
        reasons = [b.get("reason") for b in res.get("build_failures", [])]
        self.assertNotIn("st_risk_warning", reasons)
        self.assertNotIn("st_dynamic", res)
        buys = [t for t in res["trades"] if t.get("buy_date")]
        self.assertEqual(1, len(buys))   # 策略层没过滤 → 引擎照常成交

    def test_half_mode_still_halves_buy(self):
        full = self._run({"2024-01-09": 1.0}, st_exclude=False)
        half = self._run({"2024-01-09": 1.0}, st_exclude=True, mode="half")
        f_buy = next(t for t in full["trades"] if t.get("buy_date"))
        h_buy = next(t for t in half["trades"] if t.get("buy_date"))
        self.assertAlmostEqual(f_buy["buy_notional"] / 2,
                               h_buy["buy_notional"], delta=1)


if __name__ == "__main__":
    unittest.main()
