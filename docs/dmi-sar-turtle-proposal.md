# P3-1 DMI/ADX 趋势确认、SAR 翻转、海龟突破方案

> 状态：**V1 已实现且三套均完成首轮回测**（`dmi_adx` 分析见 `docs/dmi-adx-report.md`；
> `sar_flip` / `turtle_breakout` 2026-12-24 补跑，见 §六补录）。
> 三套均高换手被成本吞噬，**全族排除、不设默认、不做三道闸**。
> 按 `todo/` 纪律先写方案再落代码。
> 建立于 2026-12-23。来源：`todo/strategy-candidates.md` P3-1。

## 一、要验证什么

三套经典趋势跟踪信号在项目「日线 OHLCV + hfq、T+1、涨跌停/ST 严格成交、
固定等权」口径下是否能产生可用的多头选股能力：

1. **DMI/ADX**：`+DI > −DI` 且 ADX 高于阈值并上升 → 趋势方向确认；
2. **SAR**：抛物线转向由价格上方翻到下方买、反之为卖（多头状态持有）；
3. **海龟突破**：价格突破前 N 日高点进、跌破前 M 日低点出；ATR 20 日仅用于
   突破强度排序/诊断（`strength = (close − 前 N 日高) / ATR`）。

⚠️ **边界（TODO 明确）**：ATR 仓位需把 `position` 改成「逐票波动率倒数加权」
（Turtle unit = 1% 权益 / ATR），与本项目固定等权契约不同 →
**本轮只做信号层，仓位层后议**；ATR 不改变权重，只进 `meta` 与排序。

三套策略共用 `ma_cross.py` 的状态机 + 组合权重契约，未过验证前**观察级、不设默认**。

## 二、共用内核（单一来源，`formulas/`）

项目此前无 TR/ATR/DMI/SAR 实现，本轮新增三份中立纯计算内核：

| 文件 | 口径（逐条写死） |
|---|---|
| `formulas/atr.py` | `TR[t]=max(H[t]−L[t], |H[t]−C[t−1]|, |L[t]−C[t−1]|)`，首根无前收用 `H−L`；Wilder 平滑（RMA）：前 `period` 根 TR 均值作首个 ATR（下标 `period−1`），其后 `ATR[t]=(ATR[t−1]·(p−1)+TR[t])/p`。 |
| `formulas/dmi.py` | `+DM=max(H[t]−H[t−1],0)` 且 `+DM>−DM` 否则 0；`−DM` 对称；`+DM/−DM/TR` 均用同一 Wilder 平滑；`+DI=100·sm(+DM)/sm(TR)`、`−DI=100·sm(−DM)/sm(TR)`（分母 0→NaN）；`DX=100·|+DI−−DI|/(+DI+−DI)`；`ADX` 为 `DX` 的 Wilder 平滑（首个有效下标 `2p−2`）。 |
| `formulas/sar.py` | Wilder 抛物线 SAR：`step=0.02` 起步，每创极值 `AF+=step`，上限 `max_af=0.2`；`SAR[t]=SAR[t−1]+AF·(EP−SAR[t−1])`，且上升态不低于前两根最高、下降态不高于前两根最低；升态 `L[t]<SAR` 或降态 `H[t]>SAR` 时翻转（翻转日 `sar[t]` 为翻转前水平，`trend[t]` 为翻转后状态）；初始趋势取前两根收盘方向。 |

共用内核只依赖 numpy/pandas，不取数、不注册；无前视，所有判定只用 ≤ t 的数据，
引擎在 t+1 执行。

## 三、组合骨架收敛（单一来源）

从 `strategies/ma_cross.py` 抽出 `strategies/core/state_portfolio.py::state_portfolio_signals`：
输入 `ctx`、`day_index`、`cols`、多头 `state` 与排序 `strength` 矩阵，统一负责
ST 前置过滤（`filter_buy_rows`/`st_buy_mask`）、按 strength stable 降序取前 `top_n`、
整组重发、掉出显式发 `weight=0`、`checkpoint()` 与策略标记 `meta`。
`ma_cross.py` 改为调用它（**纯重构，行为逐位不变，版本维持 1**）；三套新策略均复用。

## 四、三套策略口径与参数

| 策略 id | 名称 | 入场（多头状态进入） | 退出 | 参数（默认 / 范围） | 排序强度 |
|---|---|---|---|---|---|
| `dmi_adx` | DMI/ADX 趋势确认 | `+DI>−DI` 且 `ADX>adx_min` 且 `ADX[t]>ADX[t−1]` 的确认日 | `+DI<−DI` 或 `ADX<adx_min`；ADX 回落但未破阈值且 `+DI>−DI` 时维持持仓（不逐日打散） | `period=14` (5..60)、`adx_min=20` (10..50)、`top_n=20` (1..200)、`position=1.0` (0.1..1.0) | `ADX` |
| `sar_flip` | SAR 翻转 | `trend[t]` 由降转升（SAR 翻到价格下方） | `trend[t]` 由升转降（SAR 翻到价格上方） | `step=0.02` (0.005..0.05)、`max_af=0.2` (0.05..0.5)、`top_n=20` (1..200)、`position=1.0` (0.1..1.0) | `(close−sar)/close` |
| `turtle_breakout` | 海龟突破 | `close[t] > max(high[t−entry_window .. t−1])`（前 N 日高点，不含当日） | `close[t] < min(low[t−exit_window .. t−1])` | `entry_window=20` (5..120)、`exit_window=10` (2..120)、`atr_period=20` (5..120)、`top_n=20` (1..200)、`position=1.0` (0.1..1.0) | `(close−前N日高)/ATR` |

`entry_window=55` 即研报/经典的 55 日突破档，无需额外开关。
三套策略 `version="1"`、`category="趋势"`、`requires_pool=False`，ST 前置过滤只作用于
新买入候选，已持有票戴帽不被强制卖出（仍按各自退出信号卖出）。

预热：`dmi_adx` 需 `2·period` 根（`2p−1` 再留 1 根给 ADX 上升判定）；
`sar_flip` 至少 5 根；`turtle_breakout` 需 `max(entry_window, exit_window, atr_period)+2` 根。
短历史票 `data.record_skip` 留痕，不猜信号。

## 五、实施文件

| 文件 | 职责 |
|---|---|
| `formulas/atr.py` / `dmi.py` / `sar.py` | TR/ATR、DMI/ADX、SAR 单一来源纯计算内核 |
| `strategies/core/state_portfolio.py` | 状态矩阵→组合权重共用骨架（从 `ma_cross.py` 抽取） |
| `strategies/ma_cross.py` | 改为调用共用骨架（行为不变） |
| `strategies/dmi_adx.py` / `sar_flip.py` / `turtle_breakout.py` | 三套信号层策略（id=文件名、version=1） |
| `test_dmi_sar_turtle.py` | TR/ATR/DMI/ADX/SAR/海龟手算对拍、共用骨架一致性、三策略注册/权重/状态/ST/预热 |

## 六、验证路径（按 `data-analysis.md`）

1. 单测：手算对拍 + `test_ma_cross` 全绿（证明共用骨架重构未改行为）+
   `indicators.golden` 逐位一致 + `test_conventions`。
2. 三套策略各自首轮回测后再做三道闸：同参同区间复现逐位一致 → 换池重复报分布 →
   同池打乱排序（排序取子集策略）；主看夏普/回撤/换手/资金效率，不看总收益。
3. 单变量 A/B：`dmi_adx` 的 `adx_min=20/25/30`、`period=14/20`；
   `sar_flip` 的 `step=0.02/0.01/0.03`；`turtle_breakout` 的
   `entry_window=20/55`、`exit_window=5/10/20`。
4. ATR 仓位（波动率倒数加权）另开方案与版本，不与本次固定等权混在一起。
5. 未过验证前：观察级、不设默认。

**补录（2026-12-24，`sar_flip` / `turtle_breakout` 首轮，走 `backtest.run_backtest`）**：
与 `dmi_adx` 完全同口径同池（`2023-12-23~2026-12-23`、726 日、7 项排除后 4026 只、
`2026-12-18.b` / `173de8d0` / `pool_signature=bb6b763d`、默认参数与开关）：

| 策略 | 笔数 | 夏普 | 总收益 | 回撤 | 年换手 | 成本占初始资金 | 平均持有 | 主要卖出归因 |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `dmi_adx`（12-23 首轮） | 1041 | −1.570 | −61.84% | −64.62% | 33.29 | 20.50% | 7.70 天 | `exit_type` 归因缺口 |
| `sar_flip` | 2973 | **−5.880** | −92.38% | −92.73% | 83.24 | **39.80%** | 1.04 天 | 「SAR 翻到价格上方」2950 笔 |
| `turtle_breakout` | 2023 | **−6.685** | −93.49% | −93.61% | 56.33 | **26.20%** | 1.27 天 | 「海龟跌破出场通道」1940 笔 |

阶段拆分：`sar_flip` 2024 −86.97% / 2025 −35.00% / 2026 −13.21%（2023 +3.66%）；
`turtle_breakout` 2024 −88.84% / 2025 −28.58% / 2026 −18.34%。
两策略平均持有仅 1.04 / 1.27 个交易日、胜率 0.324 / 0.229、盈利因子 0.505 / 0.255、
单笔期望 −1.83% / −3.27%，亏损集中在 2024；`sar_flip` 139 次、`turtle_breakout`
154 次一字涨停建仓失败，逐笔无放宽口径。

→ **结论（观察级但方向明确）**：趋势翻转/通道突破在日线 T+1 + 固定等权 + 严格成交口径下，
信号翻转过频导致换手 56~83、成本吃掉 26%~40% 初始资金，
与 `dmi_adx` 的负期望同向；**P3-1 全族排除、不设默认、不进三道闸**，
也不建议直接扫 `step`/`entry_window` 找账面峰值（先要改的是持有机制或成本层，属另立方案）。
`dmi_adx` 首轮池指纹 `035b0cac` 与本补录 `bb6b763d` 不同（本地基池增 2 只），
但同 4026 只可用、同 `spec_signature`，不据此做逐位比较。

## 七、已知限制

* 海龟 ATR 仓位未做，实际风险敞口与经典 Turtle unit 不同；ATR 仅用于排序与 meta。
* 三套都是纯多头，不做空、不做止损/移动止盈（SAR 翻转本身是移动止损的近似）。
* 无分钟数据，SAR 翻转按日线高低点判定（同日触线顺序未知），与盘中口径有偏差。
* 趋势策略天然在震荡市反复打脸，换手与成本敏感；未过成本对照前不得设为默认。
