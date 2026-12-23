# -*- coding: utf-8 -*-
"""P3-1 TR/ATR/DMI/ADX/SAR 内核与三套信号层策略单测。

覆盖：
  1. TR / Wilder 平滑 / DMI(+DM/−DM/+DI/−DI/DX/ADX) 手算对拍；
  2. SAR 翻转、极值加速、AF 上限、sar/sar_next/trend 语义手算对拍；
  3. 海龟通道不含当日、ATR 仅用于排序（固定等权）、无前视；
  4. 共用骨架一致性（与 ma_cross 同 state/strength → 目标组合逐位一致）、
     三策略注册/参数/权重/掉出/ST 前置过滤/缺列与短历史留痕。
"""
from __future__ import annotations

import math
import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import atr as fatr                # noqa: E402
from formulas import dmi as fdmi                # noqa: E402
from formulas import sar as fsar                # noqa: E402
from strategies.core import base, registry      # noqa: E402
from strategies import dmi_adx as m_dmi         # noqa: E402
from strategies import sar_flip as m_sar        # noqa: E402
from strategies import turtle_breakout as m_tur # noqa: E402
from strategies import ma_cross as m_ma         # noqa: E402


def _series(vals):
    return pd.Series(vals, dtype=float, index=[f"d{i}" for i in range(len(vals))])


def _bars(n: int = 80, codes=("000001", "000002", "000003")):
    idx = pd.date_range("2024-01-01", periods=n, freq="B").strftime("%Y-%m-%d")
    out = {}
    for j, code in enumerate(codes):
        rng = np.random.default_rng(200 + j)
        close = 100.0 + np.cumsum(rng.normal(0.3, 1.5, n))
        high = close + np.abs(rng.normal(0.6, 0.3, n))
        low = close - np.abs(rng.normal(0.6, 0.3, n))
        out[code] = pd.DataFrame({"open": close, "high": high, "low": low,
                                  "close": close, "volume": rng.integers(1000, 5000, n).astype(float)},
                                 index=idx)
    return out


class TestAtrDmiKernels(unittest.TestCase):
    def test_true_range_manual(self):
        h = _series([10.0, 12.0, 11.0, 13.0])
        l = _series([9.0, 10.0, 9.5, 11.0])
        c = _series([9.5, 11.5, 10.5, 12.5])
        got = fatr.true_range(h, l, c)
        self.assertEqual(got.iloc[0], 1.0)          # 首根无前收 → H−L
        self.assertEqual(got.iloc[1], 2.5)          # |12−9.5|=2.5, |10−9.5|=0.5, H−L=2
        self.assertEqual(got.iloc[2], 2.0)          # |11−11.5|=0.5, |9.5−11.5|=2.0, H−L=1.5
        self.assertEqual(got.iloc[3], 2.5)          # |13−10.5|=2.5, |11−10.5|=0.5, H−L=2

    def test_wilder_smooth_manual_and_nan_reset(self):
        x = _series([1.0, 2.0, 3.0, 4.0, 10.0, np.nan, 5.0, 6.0, 7.0])
        got = fatr.wilder_smooth(x, 3)
        for i in range(2):
            self.assertTrue(pd.isna(got.iloc[i]))
        self.assertAlmostEqual(got.iloc[2], 2.0, places=9)                 # (1+2+3)/3
        self.assertAlmostEqual(got.iloc[3], (2.0 * 2 + 4.0) / 3, places=9)
        self.assertAlmostEqual(got.iloc[4], (got.iloc[3] * 2 + 10.0) / 3, places=9)
        self.assertTrue(pd.isna(got.iloc[5]), "NaN 处应重置")
        for i in (6, 7):
            self.assertTrue(pd.isna(got.iloc[i]))
        self.assertAlmostEqual(got.iloc[8], 6.0, places=9)                 # (5+6+7)/3

    def test_dmi_dm_and_di_adx_manual(self):
        h = _series([10, 11, 13, 12, 14, 15, 14, 16])
        l = _series([9, 9.5, 10, 9, 10, 11, 11, 12])
        c = _series([9.5, 10.5, 12, 10, 13, 14, 12, 15])
        p = 3
        plus, minus = fdmi.directional_movement(h, l)
        self.assertEqual(plus.iloc[0], 0.0)
        self.assertEqual(minus.iloc[0], 0.0)
        for t in range(1, len(h)):
            up, down = h.iloc[t] - h.iloc[t - 1], l.iloc[t - 1] - l.iloc[t]
            self.assertEqual(plus.iloc[t], up if up > down and up > 0 else 0.0)
            self.assertEqual(minus.iloc[t], down if down > up and down > 0 else 0.0)

        r = fdmi.dmi_wilder(h, l, c, period=p)
        sm_tr = fatr.wilder_smooth(fatr.true_range(h, l, c), p)
        sm_p = fatr.wilder_smooth(plus, p)
        sm_m = fatr.wilder_smooth(minus, p)
        exp_pdi = 100.0 * sm_p / sm_tr
        exp_mdi = 100.0 * sm_m / sm_tr
        exp_dx = 100.0 * (exp_pdi - exp_mdi).abs() / (exp_pdi + exp_mdi)
        exp_adx = fatr.wilder_smooth(exp_dx, p)
        pd.testing.assert_series_equal(r.plus_di, exp_pdi.rename("plus_di"))
        pd.testing.assert_series_equal(r.minus_di, exp_mdi.rename("minus_di"))
        pd.testing.assert_series_equal(r.dx, exp_dx.rename("dx"))
        pd.testing.assert_series_equal(r.adx, exp_adx.rename("adx"))
        self.assertTrue(r.adx.iloc[:2 * p - 2].isna().all(), "ADX 首个有效下标 2p−2")
        self.assertTrue(math.isfinite(r.adx.iloc[2 * p - 2]))


class TestSarKernel(unittest.TestCase):
    def test_sar_recursion_flip_and_af_cap(self):
        # 先单边上涨创多次极值（AF 逐步加大），再大幅回落触发翻转
        h = _series([10, 11, 12, 13, 14, 15, 16, 17, 16, 14, 12, 11])
        l = _series([9, 10, 11, 12, 13, 14, 15, 16, 14, 12, 10, 9])
        c = _series([9.5, 10.5, 11.5, 12.5, 13.5, 14.5, 15.5, 16.5, 14.5, 12.5, 10.5, 9.5])
        r = fsar.sar_wilder(h, l, c, step=0.02, max_af=0.2)
        self.assertTrue(r.trend[0], "前两根收盘向上 → 初始升态")
        self.assertAlmostEqual(r.sar.iloc[0], 9.0, places=9)
        self.assertAlmostEqual(r.ep.iloc[0], 11.0, places=9)
        # t=1：cand=9+0.02*(11−9)=9.04，但升态不得低于前一根最高 10 → sar[1]=10
        self.assertAlmostEqual(r.sar.iloc[1], 10.0, places=9)
        # t=1 创新高 11 == EP，未增加；t=2 创新高 12 > EP → AF=0.04
        self.assertAlmostEqual(r.af.iloc[2], 0.04, places=9)
        self.assertTrue(r.flip_up.any() or r.flip_down.any(), "应至少发生一次翻转")
        flip_t = int(np.flatnonzero(r.flip_down)[0])
        # 翻转当日 sar[t] 是触发翻转的旧止损线，sar_next[t] 是原 EP（新降态止损）
        self.assertLess(l.iloc[flip_t], r.sar.iloc[flip_t])
        self.assertAlmostEqual(r.sar_next.iloc[flip_t], r.ep.iloc[flip_t - 1], places=9)
        self.assertFalse(r.trend[flip_t])
        self.assertTrue((r.af.to_numpy() <= 0.2 + 1e-9).all(), "AF 不得超过上限")

    def test_short_input(self):
        r = fsar.sar_wilder(_series([10]), _series([9]), _series([9.5]))
        self.assertEqual(len(r.sar), 1)
        self.assertTrue(np.isnan(r.sar.iloc[0]))


class TestStrategies(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        for fn, sid, defaults in [
            ("dmi_adx.py", "dmi_adx", {"period": 14, "adx_min": 20.0, "top_n": 20}),
            ("sar_flip.py", "sar_flip", {"step": 0.02, "max_af": 0.2, "top_n": 20}),
            ("turtle_breakout.py", "turtle_breakout",
             {"entry_window": 20, "exit_window": 10, "atr_period": 20, "top_n": 20}),
        ]:
            with self.subTest(sid=sid):
                self.assertEqual(rep[fn]["status"], "ok", rep[fn].get("error"))
                self.assertEqual(rep[fn]["strategy_id"], sid)
                self.assertEqual(base.REGISTRY[sid].version, "1")
                params = {p["name"]: p for p in rep[fn]["params"]}
                for k, v in defaults.items():
                    self.assertEqual(params[k]["default"], v)

    def test_shared_skeleton_with_ma_cross(self):
        bars = _bars()
        idx = bars["000001"].index
        cols = list(bars.keys())
        T, C = len(idx), len(cols)
        state = np.zeros((C, T), dtype=bool)
        state[:, 0] = True
        state[:, 1] = [True, False, True]
        strength = np.zeros((C, T), dtype=np.float32)
        strength[:, 0] = [0.9, 0.8, 0.7]
        strength[:, 1] = [0.9, 0.7, 0.8]
        ctx = base.StrategyContext(codes=cols, start="2024-01-01", end="2024-12-31")
        built = (list(idx), cols, state, strength, {})

        sigs = {}
        for mod, fn in [(m_ma, lambda c: m_ma.ma_cross(c, top_n=2, use_volume_filter="no")),
                        (m_dmi, lambda c: m_dmi.dmi_adx(c, top_n=2)),
                        (m_sar, lambda c: m_sar.sar_flip(c, top_n=2)),
                        (m_tur, lambda c: m_tur.turtle_breakout(c, top_n=2))]:
            with patch.object(mod, "build_state_matrices", return_value=built):
                sigs[mod.__name__] = [(s.code, s.time, s.weight) for s in fn(ctx)]
        ref = sigs["strategies.ma_cross"]
        for name, val in sigs.items():
            self.assertEqual(val, ref, f"{name} 与 ma_cross 共用骨架应逐位一致")
        self.assertTrue(all(s.meta.get("dmi_adx") == 1 for s in
                            self._call(m_dmi, ctx, "dmi_adx", built)))

    @staticmethod
    def _call(mod, ctx, flag, built):
        with patch.object(mod, "build_state_matrices", return_value=built):
            if flag == "dmi_adx":
                return mod.dmi_adx(ctx, top_n=2)
            if flag == "sar_flip":
                return mod.sar_flip(ctx, top_n=2)
            return mod.turtle_breakout(ctx, top_n=2)

    def test_real_kernel_signals_and_weights(self):
        bars = _bars(n=90)
        ctx = base.StrategyContext(codes=list(bars.keys()),
                                   start="2024-01-01", end="2024-12-31")
        for mod, fn, flag in [
            (m_dmi, lambda c: m_dmi.dmi_adx(c, period=5, adx_min=10, top_n=2), "dmi_adx"),
            (m_sar, lambda c: m_sar.sar_flip(c, top_n=2), "sar_flip"),
            (m_tur, lambda c: m_tur.turtle_breakout(c, entry_window=5, exit_window=3,
                                                    atr_period=5, top_n=2), "turtle_breakout"),
        ]:
            with self.subTest(flag=flag), patch.object(mod.data, "load_bars", return_value=bars):
                sigs = fn(ctx)
            self.assertTrue(sigs, f"{flag} 应产生信号")
            by_day: dict[str, float] = {}
            for s in sigs:
                by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
                self.assertEqual(s.meta.get(flag), 1)
                self.assertGreaterEqual(s.weight, 0.0)
            self.assertTrue(all(v <= 1.0 + 1e-9 for v in by_day.values()))
            # 整组重发：任一非 0 权重日，掉出票显式发 0
            self.assertTrue(any(s.weight == 0.0 for s in sigs) or
                            len({s.time for s in sigs}) == 1, "掉出应显式发 0")

    def test_st_prefilter_and_skip(self):
        bars = _bars(n=90)
        idx = bars["000001"].index
        ctx = base.StrategyContext(
            codes=list(bars.keys()), start="2024-01-01", end="2024-12-31",
            st_exclude=True, st_build_mode="block",
            st_intervals={"000001": [{"st_type": "st", "start_date": str(idx[0])[:10],
                                      "end_date": ""}]})
        for mod, fn in [(m_dmi, lambda c: m_dmi.dmi_adx(c, period=5, adx_min=10, top_n=2)),
                        (m_sar, lambda c: m_sar.sar_flip(c, top_n=2)),
                        (m_tur, lambda c: m_tur.turtle_breakout(c, entry_window=5,
                                                                atr_period=5, top_n=2))]:
            with self.subTest(mod=mod.__name__), \
                 patch.object(mod.data, "load_bars", return_value=bars):
                sigs = fn(ctx)
            self.assertFalse(any(s.code == "000001" and s.weight > 0 for s in sigs),
                             "ST 票不应进新买入候选")
            self.assertGreater(int(ctx.st_prefilter.get("candidates_filtered") or 0), 0)

        ctx0 = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(m_dmi.dmi_adx(ctx0), [])
        self.assertEqual(m_sar.sar_flip(ctx0), [])
        self.assertEqual(m_tur.turtle_breakout(ctx0), [])
        short = pd.DataFrame({"high": 11.0, "low": 9.0, "close": 10.0}, index=idx[:10])
        for mod, fn in [(m_dmi, lambda c: m_dmi.dmi_adx(c, period=14)),
                        (m_tur, lambda c: m_tur.turtle_breakout(c, entry_window=20))]:
            with self.subTest(mod=mod.__name__), \
                 patch.object(mod.data, "load_bars", return_value={"000001": short}), \
                 patch.object(mod.data, "record_skip") as skip:
                self.assertEqual(fn(ctx), [])
            self.assertIn("数据不足", skip.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
