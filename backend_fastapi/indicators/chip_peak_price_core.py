# -*- coding: utf-8 -*-
"""筹码峰位价的**兼容转发** —— 实现已移入 `formulas.peak.peak_price_series`。

本模块被 PEAKPX / PEAKDEV 两个指标引用；保留文件名只为兼容既有 import 路径，
不再持有第二份 argmax 实现。纯计算归中立包后，策略侧也能复用同一口径。
"""
from formulas.peak import peak_price_series

__all__ = ["peak_price_series"]
