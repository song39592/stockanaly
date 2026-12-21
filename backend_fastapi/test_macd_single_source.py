# -*- coding: utf-8 -*-
"""MACD 计算内核单一来源自检。

防的是「同一口径两份实现」悄悄漂移：副图指标与选股策略若各写一份 EMA/DIF/DEA，
改一处漏一处时两边数值不一致，但都不报错。本测试从静态与数值两侧守住：

1. 指标与策略都 import `formulas.macd.macd_series`，且文件里不再出现 `ewm(`（不许再抄）；
2. 内核数值与旧的内联口径**逐位一致** → 指标 golden 基准无需更新；
3. 指标输出与内核同一条序列；
4. 策略选股用的 strength 与内核算出的 DIF/DEA 一致。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from formulas import macd as fmacd                         # noqa: E402
from indicators import macd as imacd                       # noqa: E402
from strategies import macd as smacd                       # noqa: E402
from strategies.core import base                           # noqa: E402


def _close(n: int = 80) -> pd.Series:
    """确定性上升序列（DIF>DEA 的多头段足够长）。"""
    idx = [f"2024-{i // 28 + 1:02d}-{i % 28 + 1:02d}" for i in range(n)]
    return pd.Series(np.linspace(10.0, 30.0, n), index=idx)


class TestMacdSingleSource(unittest.TestCase):
    def test_both_consume_shared_kernel(self):
        """指标与策略都必须复用 formulas.macd，且不再自己写 ewm。"""
        for mod in (imacd, smacd):
            with open(mod.__file__, encoding="utf-8") as f:
                src = f.read()
            self.assertIn("from formulas.macd import macd_series", src,
                          f"{mod.__name__} 未复用共用内核")
            self.assertNotIn("ewm(", src,
                             f"{mod.__name__} 仍在本地计算 EMA（单一来源被破坏）")

    def test_kernel_values_match_legacy_inline(self):
        """内核数值与重构前的内联口径逐位一致 → golden 基准不用改。"""
        close = _close()
        dif, dea, hist = fmacd.macd_series(close)
        ef = close.ewm(span=12, adjust=False).mean()
        es = close.ewm(span=26, adjust=False).mean()
        d0 = ef - es
        e0 = d0.ewm(span=9, adjust=False).mean()
        np.testing.assert_array_equal(dif.to_numpy(), d0.to_numpy())
        np.testing.assert_array_equal(dea.to_numpy(), e0.to_numpy())
        np.testing.assert_array_equal(hist.to_numpy(), ((d0 - e0) * 2).to_numpy())

    def test_indicator_uses_kernel_output(self):
        """副图三条序列 === 内核输出。"""
        close = _close()
        dif, dea, hist = fmacd.macd_series(close)
        out = imacd.macd(pd.DataFrame({"close": close}))
        series = {s["name"]: np.asarray(s["data"], dtype=float)
                  for s in out["series"]}
        np.testing.assert_allclose(series["DIF"], dif.to_numpy(), rtol=0, atol=1e-12)
        np.testing.assert_allclose(series["DEA"], dea.to_numpy(), rtol=0, atol=1e-12)
        np.testing.assert_allclose(series["MACD"], hist.to_numpy(), rtol=0, atol=1e-12)

    def test_strategy_strength_matches_kernel(self):
        """策略选股用的 strength 与内核 DIF/DEA 一致。"""
        close = _close()
        ctx = base.StrategyContext(codes=["000001"], start="2024-01-01", end="2024-12-31")
        fake = {"000001": pd.DataFrame({"close": close})}
        with patch.object(smacd.data, "load_bars", return_value=fake):
            sigs = smacd.macd(ctx, top_n=1, position=1.0)
        self.assertTrue(sigs)
        buy = [s for s in sigs if s.weight > 0]
        self.assertTrue(buy)

        dif, dea, _ = fmacd.macd_series(close)
        with np.errstate(divide="ignore", invalid="ignore"):
            strength = np.abs(dif - dea) / np.abs(dea)
        strength = np.nan_to_num(strength.to_numpy(dtype=np.float32),
                                 nan=0.0, posinf=0.0, neginf=0.0)
        # 按 buy 信号的交易日取对应强度（策略按 day_pos 映射，非最后一天）
        day_pos = {str(d)[:10]: i for i, d in enumerate(close.index)}
        t = day_pos[str(buy[0].time)[:10]]
        self.assertAlmostEqual(buy[0].meta["strength"], float(strength[t]), places=4)


if __name__ == "__main__":
    unittest.main()
