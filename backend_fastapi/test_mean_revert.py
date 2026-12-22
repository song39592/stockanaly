# -*- coding: utf-8 -*-
"""P0-2 振荡器内核与超卖反弹策略单测。

覆盖：
  1. 单一来源：BOLL/RSI/KDJ 指标只做展示包装，数值与下沉前内联公式逐位一致；
  2. 四种信号：超卖后「回升穿越」才入场、超买/死叉退出、中间持有；
  3. MA200 趋势过滤：低于长期均线的回升不建仓；
  4. 策略注册、choice 参数、权重契约、整组重发、ST 前置过滤、缺列留痕。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import oscillators as fo                     # noqa: E402
from strategies.core import base, registry                 # noqa: E402
from strategies import mean_revert as mod                  # noqa: E402


def _osc_series():
    """急跌 → 回升 → 超买 → 回落：RSI 约 43 日入场、60 日退出。"""
    close = np.concatenate([np.linspace(100, 70, 40),
                            np.linspace(70, 95, 30),
                            np.linspace(95, 120, 30),
                            np.linspace(120, 90, 40)])
    return close, close + 1.0, close - 1.0


def _df(close, high=None, low=None, start="2024-01-01"):
    idx = pd.date_range(start, periods=len(close), freq="B").strftime("%Y-%m-%d")
    data = {"close": close}
    if high is not None:
        data["high"] = high
    if low is not None:
        data["low"] = low
    return pd.DataFrame(data, index=idx)


def _old_inline(close, high, low, period):
    """下沉前的三份内联公式，原样复制用于逐位比对。"""
    s = pd.Series(close).astype(float)
    mid = s.rolling(period).mean()
    std = s.rolling(period).std(ddof=0)
    boll = (mid, mid + 2.0 * std, mid - 2.0 * std)

    delta = s.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    ag = gain.ewm(alpha=1 / period, adjust=False).mean()
    al = loss.ewm(alpha=1 / period, adjust=False).mean()
    rsi = 100 - 100 / (1 + ag / al)

    h, l = pd.Series(high).astype(float), pd.Series(low).astype(float)
    low_n, high_n = l.rolling(period).min(), h.rolling(period).max()
    denom = high_n - low_n
    rsv = ((s - low_n) / denom * 100.0).where(denom != 0, 50.0)
    k = rsv.ewm(alpha=1.0 / 3.0, adjust=False).mean()
    d = k.ewm(alpha=1.0 / 3.0, adjust=False).mean()
    return boll, rsi, (k, d, 3.0 * k - 2.0 * d)


class TestOscillatorSingleSource(unittest.TestCase):
    def test_indicators_are_wrappers(self):
        root = os.path.dirname(os.path.abspath(__file__))
        checks = {"boll.py": ".rolling(", "rsi.py": ".ewm(", "kdj.py": ".ewm("}
        for name, forbidden in checks.items():
            with open(os.path.join(root, "indicators", name), encoding="utf-8") as f:
                src = f.read()
            self.assertIn("from formulas.oscillators import", src, name)
            self.assertNotIn(forbidden, src, f"{name} 仍内联公式，未走单一来源")

    def test_kernel_matches_old_inline_bitwise(self):
        close, high, low = _osc_series()
        p = 14
        (mid_o, up_o, lo_o), rsi_o, (k_o, d_o, j_o) = _old_inline(close, high, low, p)
        mid, up, lo = fo.boll_series(close, p, 2.0)
        for a, b in ((mid, mid_o), (up, up_o), (lo, lo_o),
                     (fo.rsi_series(close, p), rsi_o)):
            pd.testing.assert_series_equal(a, b, check_exact=True)
        k, d, j = fo.kdj_series(high, low, close, p)
        for a, b in ((k, k_o), (d, d_o), (j, j_o)):
            pd.testing.assert_series_equal(a, b, check_exact=True)

    def test_cci_classic_definition(self):
        close, high, low = _osc_series()
        p = 14
        tp = (pd.Series(high) + pd.Series(low) + pd.Series(close)) / 3.0
        ma = tp.rolling(p).mean()
        md = tp.rolling(p).apply(lambda x: np.abs(x - x.mean()).mean(), raw=True)
        expect = (tp - ma) / (0.015 * md)
        pd.testing.assert_series_equal(fo.cci_series(high, low, close, p), expect,
                                       check_exact=True)
        flat = np.full(40, 10.0)
        self.assertTrue(fo.cci_series(flat, flat, flat, p).iloc[p - 1:].isna().all(),
                        "MD=0 时 CCI 应为 NaN，不猜")


class TestReversionStates(unittest.TestCase):
    def test_rsi_entry_exit_and_persistence(self):
        close, high, low = _osc_series()
        r = fo.reversion_states(close, high, low, signal="rsi", use_trend_filter=False)
        self.assertEqual(np.flatnonzero(r.entry).tolist(), [43])
        self.assertEqual(np.flatnonzero(r.exit_)[0], 60)
        self.assertFalse(r.state[39], "正在超卖（未回升）不应建仓")
        self.assertTrue(r.state[50], "入场后持有，不是每日重选")
        self.assertFalse(r.state[60], "超买应退出")

    def test_four_signals_all_fire(self):
        close, high, low = _osc_series()
        for sig, kw in (("rsi", {}), ("kdj", {}), ("cci", {}),
                        ("boll", {"boll_mult": 1.0})):
            with self.subTest(signal=sig):
                r = fo.reversion_states(close, high, low, signal=sig,
                                        use_trend_filter=False, **kw)
                self.assertTrue(r.entry.any(), f"{sig} 应有回升入场")
                self.assertTrue(r.state.any(), f"{sig} 应进入持有状态")
                self.assertTrue(r.exit_.any(), f"{sig} 应有退出事件")

    def test_trend_filter_blocks_below_ma(self):
        # 前置 220 天从高位缓跌 → 后面的回升发生在 MA200 下方
        close = np.concatenate([np.linspace(150, 120, 220),
                                np.linspace(120, 90, 40),
                                np.linspace(90, 110, 30)])
        high, low = close + 1.0, close - 1.0
        off = fo.reversion_states(close, high, low, signal="rsi",
                                  use_trend_filter=False)
        on = fo.reversion_states(close, high, low, signal="rsi",
                                 use_trend_filter=True, trend_period=200)
        self.assertTrue(off.entry.any(), "未开趋势过滤时该序列应有入场")
        self.assertFalse(on.entry.any(), "低于 MA200 的回升不应建仓")

    def test_missing_ohlc_and_unknown_signal(self):
        close, _, _ = _osc_series()
        r = fo.reversion_states(close, None, None, signal="kdj")
        self.assertFalse(r.state.any())
        self.assertFalse(fo.reversion_states(close).state.any())
        with self.assertRaises(ValueError):
            fo.reversion_states(close, signal="bogus")
        self.assertEqual(fo.reversion_states(np.array([])).state.size, 0)


class TestMeanRevertStrategy(unittest.TestCase):
    def test_registered(self):
        rep = registry.scan()
        self.assertIn("mean_revert.py", rep)
        self.assertEqual(rep["mean_revert.py"]["status"], "ok",
                         rep["mean_revert.py"].get("error"))
        self.assertEqual(rep["mean_revert.py"]["strategy_id"], "mean_revert")
        self.assertEqual(base.REGISTRY["mean_revert"].version, "1")
        info = rep["mean_revert.py"]
        self.assertTrue(set(["close", "high", "low"]).issubset(info["inputs"]))
        params = {p["name"]: p for p in info["params"]}
        self.assertEqual(params["signal"]["choices"], ["boll", "rsi", "kdj", "cci"])
        self.assertEqual(params["use_trend_filter"]["default"], "yes")

    def test_weights_and_hold(self):
        close, high, low = _osc_series()
        ctx = base.StrategyContext(codes=["000001", "000002"],
                                   start="2024-01-01", end="2024-12-31")
        fake = {"000001": _df(close, high, low),
                "000002": _df(close + 3.0, high + 3.0, low + 3.0)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.mean_revert(ctx, use_trend_filter="no")
        self.assertTrue(sigs)
        by_day: dict[str, float] = {}
        for s in sigs:
            self.assertGreaterEqual(s.weight, 0.0)
            by_day[s.time] = by_day.get(s.time, 0.0) + s.weight
        self.assertTrue(all(v <= 1.0 + 1e-9 for v in by_day.values()))
        self.assertTrue(all(s.meta.get("mean_revert") == 1 for s in sigs))
        first = [s for s in sigs if s.weight > 0][0]
        exit_day = str(_df(close, high, low).index[60])[:10]
        drops = [s for s in sigs if s.code == first.code and s.weight == 0]
        self.assertTrue(drops, "退出应显式发 weight=0")
        self.assertTrue(all(s.time >= exit_day for s in drops),
                        "持有期内不应提前清仓")

    def test_four_signals_run(self):
        close, high, low = _osc_series()
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        for sig in ("rsi", "kdj", "cci", "boll"):
            with self.subTest(signal=sig):
                fake = {"000001": _df(close, high, low)}
                with patch.object(mod.data, "load_bars", return_value=fake):
                    sigs = mod.mean_revert(ctx, signal=sig, use_trend_filter="no",
                                           boll_mult=1.0)
                self.assertTrue(any(s.weight > 0 for s in sigs), f"{sig} 应发出买入")
                self.assertTrue(all(s.meta.get("signal") == sig for s in sigs if s.weight > 0))

    def test_st_prefilter(self):
        close, high, low = _osc_series()
        df1 = _df(close, high, low)
        entry_day = str(df1.index[43])[:10]
        ctx = base.StrategyContext(
            codes=["000001", "000002"], start="2024-01-01", end="2024-12-31",
            st_exclude=True, st_build_mode="block",
            st_intervals={"000001": [{"st_type": "st", "start_date": entry_day,
                                      "end_date": ""}]})
        fake = {"000001": df1,
                "000002": _df(close + 3.0, high + 3.0, low + 3.0)}
        with patch.object(mod.data, "load_bars", return_value=fake):
            sigs = mod.mean_revert(ctx, use_trend_filter="no")
        self.assertFalse(any(s.code == "000001" and s.weight > 0 for s in sigs),
                         "风险警示股不应进买入候选")
        self.assertTrue(any(s.code == "000002" and s.weight > 0 for s in sigs))
        self.assertGreater(int(ctx.st_prefilter.get("candidates_filtered") or 0), 0)

    def test_missing_high_low_recorded(self):
        close, _, _ = _osc_series()
        ctx = base.StrategyContext(codes=["000001"],
                                   start="2024-01-01", end="2024-12-31")
        with patch.object(mod.data, "load_bars", return_value={"000001": _df(close)}), \
             patch.object(mod.data, "record_skip") as skip:
            sigs = mod.mean_revert(ctx, signal="cci", use_trend_filter="no")
        self.assertEqual(sigs, [])
        skip.assert_called_once()
        self.assertIn("cci", skip.call_args[0][1])

    def test_empty_codes(self):
        ctx = base.StrategyContext(codes=[], start="2024-01-01", end="2024-12-31")
        self.assertEqual(mod.mean_revert(ctx), [])


if __name__ == "__main__":
    unittest.main()
