# -*- coding: utf-8 -*-
"""卖出止盈止损四档的引擎单测（合成行情，不跑真实回测）。

底线：
  1. off 档（含显式传参）与旧路径**逐位一致**；
  2. on / t0_next 真的把该票目标清 0 → 走既有卖出通道（成交日与卖价可核对）；
  3. t0_ignore 只统计、不改仓位（净值与 off 一致，但版本独立标记）；
  4. 版本登记表自证：off 保持 5-8，默认组合三档为 9/10/11，启用侧另有编号；
  5. cooldown 只是参数占位（true/false 净值相同，但报告显式声明未实现）；
  6. 止盈/止损独立开关：关闭侧不判触发、不校验阈值，两侧都关不强平但独立标记；
  7. 请求层开关透传与报告 SCHEMA /8 字段落盘。
"""
from __future__ import annotations

import os
import sys
import unittest
import warnings

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import stats                                  # noqa: E402
from strategies import report                                      # noqa: E402
from strategies_routes import _resolve_sell_exit                   # noqa: E402


_DAYS = [f"2024-01-{i:02d}" for i in range(1, 9)]
# 索引 2（01-03）按 10 元开盘建仓；索引 3（01-04）盘中最高 12 元 → 止盈 10% 命中。
_OPENS = [10.0, 10.0, 10.0, 10.2, 10.4, 10.3, 10.3, 10.3]
_HIGHS = [10.1, 10.1, 10.1, 12.0, 10.5, 10.4, 10.4, 10.4]
_LOWS = [9.9, 9.9, 9.9, 10.1, 10.2, 10.2, 10.2, 10.2]
_CLOSES = [10.0, 10.0, 10.0, 10.4, 10.3, 10.3, 10.3, 10.3]


def _bars(highs=None, lows=None):
    idx = pd.Index(_DAYS)
    return pd.DataFrame({
        "open": _OPENS,
        "high": highs if highs is not None else _HIGHS,
        "low": lows if lows is not None else _LOWS,
        "close": _CLOSES,
        "volume": [1000.0] * len(_DAYS),
    }, index=idx)


class TestSellExit(unittest.TestCase):
    """四档行为与口径自证。"""

    def _run(self, mode=None, *, tp=0.10, sl=0.10, tp_on=True, sl_on=True,
             cooldown=False, highs=None, lows=None):
        days = pd.Index(_DAYS)
        # 信号日索引 1 起一直为 1 → 执行日索引 2 建仓，此后策略仍想持有。
        positions = {"000001": pd.Series(
            [0.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0], index=days)}
        close_by_code = {"000001": pd.Series(_CLOSES, index=days)}
        raw = {"000001": _bars(highs, lows)}
        kw = dict(initial_capital=100000.0, commission=0.0, stamp_duty=0.0,
                  slippage=0.0, min_commission=0.0, lot_size=0,
                  raw_by_code=raw)
        if mode is None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                return stats.compute(positions, close_by_code, **kw)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            return stats.compute(
                positions, close_by_code, sell_exit_mode=mode,
                take_profit_enabled=tp_on, stop_loss_enabled=sl_on,
                take_profit_pct=tp, stop_loss_pct=sl,
                stopped_out_cooldown=cooldown, **kw)

    def _sell_dates(self, out):
        return [str(t.get("sell_date")) for t in (out.get("trades") or [])
                if t.get("sell_date")]

    # ---------------------------------------------------------------- off
    def test_off_is_bit_identical_to_legacy_path(self):
        """显式 off（含非零阈值）也不能改动任何净值/指标/逐笔。"""
        legacy = self._run()
        off = self._run(stats.SELL_EXIT_OFF, tp=0.20, sl=0.20)
        np.testing.assert_array_equal(np.array(legacy["equity"]),
                                      np.array(off["equity"]))
        for key in ("total_return", "sharpe", "max_drawdown", "num_trades_eff"):
            self.assertEqual(legacy["metrics"][key], off["metrics"][key], key)
        self.assertEqual(legacy["trades"], off["trades"])
        self.assertEqual(off["sell_exit"]["hits"]["sold"], 0)
        self.assertEqual(off["metrics"]["schema_version"], 105)

    # ---------------------------------------------------------------- on
    def test_on_forces_exit_on_trigger_day(self):
        """执行日盘中触发 → 当日卖出，**成交价 = 触发价**（成本 10 × 1.1 = 11.0）。

        ⚠️ 不再按 sell_mode 的开盘价（10.2）/ 收盘价成交 —— 触及即按阈值价成交。
        """
        out = self._run(stats.SELL_EXIT_ON)
        self.assertIn("2024-01-04", self._sell_dates(out))
        forced = [t for t in out["trades"]
                  if str(t.get("sell_date")) == "2024-01-04"]
        self.assertTrue(forced)
        self.assertAlmostEqual(float(forced[0]["sell_price"]), 11.0, places=6)
        self.assertEqual(forced[0]["sell_reason"], "止盈触发")
        self.assertEqual(out["sell_exit"]["hits"]["take_profit"], 1)
        self.assertEqual(out["sell_exit"]["hits"]["sold"], 1)
        # 成交价来源必须自证
        self.assertEqual(out["sell_exit"]["fill_price_source"], "trigger")
        self.assertEqual(out["metrics"]["sell_exit_fill_price_source"], "trigger")
        meta = forced[0].get("sell_meta") or {}
        self.assertEqual(meta.get("sell_price_source"), "trigger")
        self.assertAlmostEqual(float(meta.get("trigger_price")), 11.0, places=4)

    def test_on_fills_at_stop_loss_trigger_price(self):
        """止损触发 → 成交价 = 成本×(1−阈值) = 9.0（不是当日开盘 10.2）。"""
        lows = list(_LOWS)
        lows[3] = 8.9      # ≤ 10×(1−10%) → 止损触发
        out = self._run(stats.SELL_EXIT_ON, lows=lows)
        forced = [t for t in out["trades"]
                  if str(t.get("sell_date")) == "2024-01-04"]
        self.assertTrue(forced)
        self.assertAlmostEqual(float(forced[0]["sell_price"]), 9.0, places=6)
        self.assertEqual(forced[0]["sell_reason"], "止损触发")

    def test_on_sell_reason_is_not_absence_fallback(self):
        """强制退出必须写明确理由，不能落回「不在目标组合里」的兜底文案。"""
        out = self._run(stats.SELL_EXIT_ON)
        reasons = [t.get("sell_reason") for t in out["trades"]
                   if str(t.get("sell_date")) == "2024-01-04"]
        self.assertTrue(reasons)
        self.assertNotIn("不在目标组合", " ".join(str(r) for r in reasons))

    # ------------------------------------------------------------ t0_next
    def test_t0_next_forces_exit_on_next_execution_day(self):
        """触发日 01-04 → 强平日 01-05，卖价取 01-05 开盘 10.4。

        ⚠️ t0_next 的成交发生在**下一执行日** → 成交价按当日 sell_mode，
        不用前一天的触发价去成交（那是拿昨天的价卖今天的货）。
        """
        out = self._run(stats.SELL_EXIT_NEXT)
        self.assertIn("2024-01-05", self._sell_dates(out))
        forced = [t for t in out["trades"]
                  if str(t.get("sell_date")) == "2024-01-05"]
        self.assertTrue(forced)
        self.assertAlmostEqual(float(forced[0]["sell_price"]), 10.4, places=6)
        self.assertEqual(out["sell_exit"]["hits"]["acted_next_day"], 1)
        self.assertEqual(out["sell_exit"]["hits"]["sold"], 1)
        self.assertEqual(out["sell_exit"]["fill_price_source"], "sell_mode")
        meta = forced[0].get("sell_meta") or {}
        self.assertEqual(meta.get("sell_price_source"), "sell_mode")
        # 触发价仍留痕（= 触发日 01-04 的阈值价 11.0）
        self.assertAlmostEqual(float(meta.get("trigger_price")), 11.0, places=4)

    # ---------------------------------------------------------- t0_ignore
    def test_t0_ignore_only_counts_hits(self):
        """t0_ignore 净值/逐笔与 off 一致，只多出触发统计与独立版本标记。"""
        off = self._run()
        ignored = self._run(stats.SELL_EXIT_IGNORE)
        np.testing.assert_array_equal(np.array(off["equity"]),
                                      np.array(ignored["equity"]))
        self.assertEqual(off["trades"], ignored["trades"])
        self.assertEqual(ignored["sell_exit"]["hits"]["ignored"], 1)
        self.assertEqual(ignored["sell_exit"]["hits"]["sold"], 0)
        self.assertNotEqual(off["metrics"]["schema_version"],
                            ignored["metrics"]["schema_version"])
        joined = " ".join(ignored.get("flags") or [])
        self.assertIn("sell_exit_ignored", joined)

    # ------------------------------------------------------------ 优先级
    def test_both_hit_uses_stop_loss_precedence(self):
        """同日双触：日线分不出先后 → 保守按止损优先。"""
        highs = list(_HIGHS)
        lows = list(_LOWS)
        lows[3] = 8.9     # ≤ 10×(1−10%)，与 high=12 同日双触
        out = self._run(stats.SELL_EXIT_ON, lows=lows)
        reasons = [t.get("sell_reason") for t in out["trades"]
                   if str(t.get("sell_date")) == "2024-01-04"]
        self.assertEqual(reasons, ["止损触发"])
        # 双触按止损优先 → 成交价也取**止损**的阈值价 9.0（不是止盈的 11.0）
        forced = [t for t in out["trades"]
                  if str(t.get("sell_date")) == "2024-01-04"]
        self.assertAlmostEqual(float(forced[0]["sell_price"]), 9.0, places=6)
        self.assertEqual(out["sell_exit"]["hits"]["take_profit"], 1)
        self.assertEqual(out["sell_exit"]["hits"]["stop_loss"], 1)

    # ------------------------------------------------------------ 判不出来
    def test_missing_high_low_is_counted_not_silent(self):
        """有持仓但 high/low 缺失 → 计数为「判不出来」，不当没触发。"""
        highs = list(_HIGHS)
        highs[3] = np.nan
        out = self._run(stats.SELL_EXIT_ON, highs=highs)
        self.assertGreaterEqual(out["sell_exit"]["undecidable_points"], 1)
        self.assertEqual(out["sell_exit"]["hits"]["sold"], 0)
        joined = " ".join(out.get("flags") or [])
        self.assertIn("sell_exit_undecidable", joined)

    # ------------------------------------------------------------ 占位开关
    def test_cooldown_is_placeholder_only(self):
        """stopped_out_cooldown 落盘但不改行为（true/false 逐位一致）。"""
        a = self._run(stats.SELL_EXIT_ON, cooldown=False)
        b = self._run(stats.SELL_EXIT_ON, cooldown=True)
        np.testing.assert_array_equal(np.array(a["equity"]), np.array(b["equity"]))
        self.assertTrue(b["metrics"]["stopped_out_cooldown"])
        self.assertFalse(b["sell_exit"]["cooldown_implemented"])
        joined = " ".join(b.get("flags") or [])
        self.assertIn("sell_exit_cooldown_placeholder", joined)

    # ------------------------------------------------------------ 阈值边界
    def test_threshold_is_inclusive(self):
        """high 恰好等于成本×(1+阈值) 即命中（≥ 边界）。"""
        highs = list(_HIGHS)
        highs[3] = 11.0     # 建仓价 10 × 1.10，恰好等于阈值
        out = self._run(stats.SELL_EXIT_ON, highs=highs)
        self.assertEqual(out["sell_exit"]["hits"]["take_profit"], 1)
        self.assertIn("2024-01-04", self._sell_dates(out))

    # ---------------------------------------------------------- 独立开关
    def test_take_profit_only_ignores_stop_loss(self):
        """只勾止盈：同日虽也跌破止损线，不得计止损、不得按止损理由卖。"""
        lows = list(_LOWS)
        lows[3] = 8.9
        out = self._run(stats.SELL_EXIT_ON, sl_on=False, lows=lows)
        self.assertEqual(out["sell_exit"]["hits"]["take_profit"], 1)
        self.assertEqual(out["sell_exit"]["hits"]["stop_loss"], 0)
        reasons = [t.get("sell_reason") for t in out["trades"]
                   if str(t.get("sell_date")) == "2024-01-04"]
        self.assertEqual(reasons, ["止盈触发"])
        self.assertEqual(out["sell_exit"]["sides"], "take_profit")

    def test_stop_loss_only_ignores_take_profit(self):
        """只勾止损：同日虽也触及止盈线，不得计止盈、不得按止盈理由卖。"""
        lows = list(_LOWS)
        lows[3] = 8.9
        out = self._run(stats.SELL_EXIT_ON, tp_on=False, lows=lows)
        self.assertEqual(out["sell_exit"]["hits"]["take_profit"], 0)
        self.assertEqual(out["sell_exit"]["hits"]["stop_loss"], 1)
        reasons = [t.get("sell_reason") for t in out["trades"]
                   if str(t.get("sell_date")) == "2024-01-04"]
        self.assertEqual(reasons, ["止损触发"])
        self.assertEqual(out["sell_exit"]["sides"], "stop_loss")

    def test_both_switches_off_has_no_exit_but_own_version(self):
        """两侧都关 → 无强平、净值与 off 一致；仍独立标记版本并显式告警。"""
        off = self._run()
        no_side = self._run(stats.SELL_EXIT_ON, tp_on=False, sl_on=False)
        np.testing.assert_array_equal(np.array(off["equity"]),
                                      np.array(no_side["equity"]))
        self.assertEqual(no_side["sell_exit"]["sides"], "none")
        self.assertFalse(no_side["sell_exit"]["active"])
        self.assertEqual(no_side["sell_exit"]["hits"]["sold"], 0)
        self.assertNotEqual(off["metrics"]["schema_version"],
                            no_side["metrics"]["schema_version"])
        joined = " ".join(no_side.get("flags") or [])
        self.assertIn("sell_exit_no_side", joined)

    def test_disabled_side_threshold_is_not_validated(self):
        """关闭侧残留的非法阈值不该阻断回测；启用侧仍必须 >0。"""
        out = self._run(stats.SELL_EXIT_ON, tp_on=False, sl_on=True, tp=0.0)
        self.assertEqual(out["sell_exit"]["hits"]["stop_loss"], 0)
        with self.assertRaises(ValueError):
            self._run(stats.SELL_EXIT_ON, tp_on=True, sl_on=False, tp=0.0)


class TestSellExitProfileRegistry(unittest.TestCase):
    """版本登记表：唯一权威、版本不复用、旧编号全部作废。"""

    def test_off_profiles_use_st_aware_versions(self):
        """⚠️ 涨跌停幅度改 point-in-time ST 口径 → off 档也换新编号（105-108）。"""
        expect = {
            (stats.BUY_MODE_OPEN, stats.SELL_MODE_OPEN): 105,
            (stats.BUY_MODE_OPEN, stats.SELL_MODE_CLOSE): 106,
            (stats.BUY_MODE_LIMIT_TRIGGER, stats.SELL_MODE_OPEN): 107,
            (stats.BUY_MODE_LIMIT_TRIGGER, stats.SELL_MODE_CLOSE): 108,
        }
        for key, version in expect.items():
            self.assertEqual(stats.execution_profile(*key)[0], version)
            self.assertEqual(
                stats.execution_profile(*key, stats.SELL_EXIT_OFF)[0], version)

    def test_default_combo_versions_are_157_110_111(self):
        """on 档 = 触发价 + ST 感知口径；t0_next / t0_ignore 只受 ST 口径影响。"""
        pair = (stats.BUY_MODE_OPEN, stats.SELL_MODE_OPEN)
        self.assertEqual(stats.execution_profile(*pair, stats.SELL_EXIT_ON)[0], 157)
        self.assertEqual(stats.execution_profile(*pair, stats.SELL_EXIT_NEXT)[0], 110)
        self.assertEqual(stats.execution_profile(*pair, stats.SELL_EXIT_IGNORE)[0], 111)

    def test_retired_versions_are_not_reused(self):
        """旧口径的编号（5-96）**全部作废** → 新登记表里不得再出现。"""
        versions = {v[0] for v in stats.EXECUTION_PROFILES.values()}
        for old in range(5, 97):
            self.assertNotIn(old, versions, f"旧编号 {old} 不得复用")
        self.assertTrue(all(v >= 105 for v in versions))

    def test_side_switches_have_own_default_versions(self):
        pair = (stats.BUY_MODE_OPEN, stats.SELL_MODE_OPEN)
        self.assertEqual(stats.execution_profile(*pair, stats.SELL_EXIT_ON,
                                                 True, False)[0], 169)
        self.assertEqual(stats.execution_profile(*pair, stats.SELL_EXIT_ON,
                                                 False, True)[0], 172)
        self.assertEqual(stats.execution_profile(*pair, stats.SELL_EXIT_ON,
                                                 False, False)[0], 175)
        # off 档忽略侧开关，仍是 off 档的版本
        self.assertEqual(stats.execution_profile(*pair, stats.SELL_EXIT_OFF,
                                                 False, False)[0], 105)

    def test_every_profile_has_unique_version_and_model(self):
        versions = [v[0] for v in stats.EXECUTION_PROFILES.values()]
        models = [v[1] for v in stats.EXECUTION_PROFILES.values()]
        self.assertEqual(len(versions), len(set(versions)), "版本号不可复用")
        self.assertEqual(len(models), len(set(models)), "equity_model 不可复用")
        # off 每对成交价只登记一个规范键；非 off = 4×3×4
        self.assertEqual(len(stats.EXECUTION_PROFILES),
                         len(stats.BUY_MODES) * len(stats.SELL_MODES)
                         + len(stats.BUY_MODES) * len(stats.SELL_MODES)
                         * (len(stats.SELL_EXIT_MODES) - 1)
                         * len(stats.SELL_EXIT_SIDES))

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            stats.execution_profile(stats.BUY_MODE_OPEN, stats.SELL_MODE_OPEN,
                                    "unsupported")


class TestSellExitRequestResolver(unittest.TestCase):
    """路由层：四档校验、两侧开关、百分数 → 归一化小数、5% 步进。"""

    def test_default_is_off_and_thresholds_are_fractions(self):
        mode, tp_on, sl_on, tp, sl, cool = _resolve_sell_exit(
            None, True, True, None, None, False)
        self.assertEqual(mode, stats.SELL_EXIT_OFF)
        self.assertFalse(tp_on)
        self.assertFalse(sl_on)
        self.assertAlmostEqual(tp, 0.10)
        self.assertAlmostEqual(sl, 0.10)
        self.assertFalse(cool)

    def test_percent_values_are_divided_by_100(self):
        mode, tp_on, sl_on, tp, sl, cool = _resolve_sell_exit(
            "t0_next", True, True, 10, 15, True)
        self.assertEqual(mode, stats.SELL_EXIT_NEXT)
        self.assertTrue(tp_on)
        self.assertTrue(sl_on)
        self.assertAlmostEqual(tp, 0.10)
        self.assertAlmostEqual(sl, 0.15)
        self.assertTrue(cool)

    def test_non_step_and_unknown_mode_are_rejected(self):
        with self.assertRaises(ValueError):
            _resolve_sell_exit("on", True, True, 7, 10, False)
        with self.assertRaises(ValueError):
            _resolve_sell_exit("unsupported", True, True, 10, 10, False)

    def test_take_profit_up_to_500_stop_loss_still_100(self):
        """止盈上限 500%、止损仍 100%；两侧都按 5% 步进。"""
        _, _, _, tp, sl, _ = _resolve_sell_exit(
            "on", True, True, 500, 100, False)
        self.assertAlmostEqual(tp, 5.0)
        self.assertAlmostEqual(sl, 1.0)
        with self.assertRaises(ValueError):       # 止盈超上限
            _resolve_sell_exit("on", True, False, 505, 10, False)
        with self.assertRaises(ValueError):       # 止损仍卡 100
            _resolve_sell_exit("on", False, True, 10, 105, False)

    def test_disabled_side_threshold_is_not_validated(self):
        """关闭侧即使传了非法阈值也不阻断；启用侧仍按 5% 步进校验。"""
        _, tp_on, sl_on, _, sl, _ = _resolve_sell_exit(
            "on", False, True, "not-a-number", 15, False)
        self.assertFalse(tp_on)
        self.assertTrue(sl_on)
        self.assertAlmostEqual(sl, 0.15)
        with self.assertRaises(ValueError):
            _resolve_sell_exit("on", True, False, 7, "not-a-number", False)

    def test_off_ignores_switches(self):
        mode, tp_on, sl_on, _, _, _ = _resolve_sell_exit(
            "off", False, False, 10, 10, True)
        self.assertEqual(mode, stats.SELL_EXIT_OFF)
        self.assertFalse(tp_on)
        self.assertFalse(sl_on)


class TestSellExitReport(unittest.TestCase):
    """报告 /8：字段落盘 + 旧报告缺字段按当时行为补齐。"""

    def _payload(self, scope_extra=None):
        scope = {"requested": 1, "codes_count": 1,
                 "start": "2024-01-01", "end": "2024-01-02"}
        scope.update(scope_extra or {})
        return {
            "strategy": {"id": "demo", "name": "demo", "params": {}, "version": 1},
            "scope": scope,
            "metrics": {"schema_version": 9, "total_return": 0.1},
            "dates": ["2024-01-01", "2024-01-02"],
            "equity": [100000.0, 110000.0],
            "equity_benchmark": [100000.0, 110000.0],
            "per_stock": [], "trades": [],
            "sell_exit": {"mode": "on", "hits": {"sold": 1}},
        }

    def test_report_schema_and_fields(self):
        out = report.build_report(self._payload({
            "sell_exit_mode": "on", "sell_exit_sides": "take_profit",
            "take_profit_enabled": True, "stop_loss_enabled": False,
            "take_profit_pct": 0.10, "stop_loss_pct": 0.10,
            "sell_exit_fill_price_source": "trigger",
            "stopped_out_cooldown": True}))
        self.assertEqual(out["schema"], "backtest-report/12")
        # schema/12：st_dynamic 语义改为策略层前置过滤（payload 未给 → 空块，不抛错）
        self.assertIn("st_dynamic", out)
        self.assertEqual(out["sell_exit"]["hits"]["sold"], 1)
        self.assertTrue(out["scope"]["take_profit_enabled"])
        self.assertFalse(out["scope"]["stop_loss_enabled"])
        idx = report._summarize(out)
        self.assertEqual(idx["sell_exit_mode"], "on")
        self.assertEqual(idx["sell_exit_sides"], "take_profit")
        self.assertTrue(idx["take_profit_enabled"])
        self.assertFalse(idx["stop_loss_enabled"])
        self.assertEqual(idx["sell_exit_fill_price_source"], "trigger")
        self.assertEqual(idx["sell_exit_sold"], 1)
        self.assertTrue(idx["stopped_out_cooldown"])

    def test_old_report_without_field_is_read_as_off(self):
        out = report.build_report(self._payload())
        idx = report._summarize(out)
        self.assertEqual(idx["sell_exit_mode"], "off")
        self.assertEqual(idx["sell_exit_sides"], "none")
        self.assertFalse(idx["take_profit_enabled"])
        self.assertFalse(idx["stop_loss_enabled"])

    def test_schema7_report_without_side_flags_defaults_to_both(self):
        payload = self._payload({"sell_exit_mode": "on"})
        out = report.build_report(payload)
        idx = report._summarize(out)
        self.assertEqual(idx["sell_exit_sides"], "both")
        self.assertTrue(idx["take_profit_enabled"])
        self.assertTrue(idx["stop_loss_enabled"])
        # 旧 on 档报告的强平成交价是 sell_mode（当时的口径）→ 缺字段按 sell_mode 解释
        self.assertEqual(idx["sell_exit_fill_price_source"], "sell_mode")


if __name__ == "__main__":
    unittest.main()
