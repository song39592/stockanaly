# 待办清单

> 新建于 2026-11-18。按「承接上下文 + 验收要点」记录。
> **做完一条直接删除**（完成记录、验收数据写进 `docs/changelog.md`，不在这里留痕）。

- [ ] **1. `stats.py` 的 `pct_change` 用了 pandas 已弃用的默认 `fill_method='pad'`**
  - 背景：`backend_fastapi/strategies/core/stats.py` 算逐日收益那一步用
    `px.pct_change()`，没显式给 `fill_method`。pandas 已弃用 `'pad'` 默认值
    （FutureWarning：`The default fill_method='pad' in Series.pct_change is deprecated
    and will be removed in a future version`）→ **将来 pandas 升级后会直接抛错**，
    所有回测跑不起来。实测危害：一轮全市场回测刷 **140 万字符**警告
    （每只票每个回测都刷一遍）→ 输出被完全埋掉、进度看不见、
    临时脚本的日志被冲垮。
  - 目标：显式写清 `fill_method`（预期 `None`），并**先验证对收益序列逐位等价**
    （推理上等价：停牌日 `'pad'` 会前向填成停牌前收盘 → 收益率 0；
    `None` 则是 NaN → 后续 `.fillna(0.0)` → 也是 0；但**必须实测**，不能只靠推理）。
  - 验收：
    ① 改完后 `python -m unittest discover` 全过（当前 313 项）；
    ② **默认路径（v3 口径）净值与指标逐位不变** —— 用已落盘的 v3 报告
      （如 `backtest-jwzz_cross-20261208-133333.json`，schema 3 / sell=close / keep）
      做对照，逐位比对 `equity` 与关键 metrics；
    ③ 跑一轮回测确认**不再有该 FutureWarning**；
    ④ ⚠️ **不要在同一轮实验中途改**（会与在跑的实验口径不一致）——
       2026-12-08 那一轮就因为实验在跑而推迟了修复。
