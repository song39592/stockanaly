# P3-2 个股组合轮动（ETF 动量轮动的个股版）方案

> 状态：**V1 已实现并完成首轮回测**（分析见 `docs/stock-rotation-report.md`，
> 观察级、不设默认；`requires_pool=False`，走默认 `interval_data` 池）。
> 按 `todo/` 纪律先写方案再落代码。
> 建立于 2026-12-23。来源：`todo/strategy-candidates.md` P3-2。

## 一、要验证什么

把 ETF 动量轮动搬到期股上：在一组标的里定期选**近期最强**的 TopN 只等权持有，
老持仓跌出退出线才换（滞回降换手）。要验证的是：横截面价格动量在
本项目「日线 OHLCV + hfq、T+1、涨跌停/ST 严格成交、固定等权」口径下是否
有可用选股能力，以及高换手成本会吃掉多少收益。

本项目无转债数据，可转债双低轮动不做（已在 TODO「明确不做」）。

## 二、因子与组合口径（逐条写死）

* **动量得分**：`momentum[t] = close[t] / close[t−window] − 1`
  （`window` 日区间收益率，用 `ctx.adjust` 复权收盘价；分母 0 或不足窗口 → NaN）。
  只用 ≤ t 的数据，引擎 t+1 执行，**无前视**。
* **组合**：收盘后按 `momentum` 横截面降序，`top_n` 只新买入候选、
  老持仓跌出 `top_n × exit_mult` 才卖，老持仓先占槽；整组重发、掉出显式发
  `weight=0`；固定等权 `position / len(target)`（不做动量/波动率加权）。
  ST 前置过滤只作用于新买入候选，已持有票戴帽不被强制卖出。
  `sell_meta.exit_type` 区分 `factor_drop`（跌出退出线）与 `cap_drop`（槽位挤出）。
* **复用单一来源**：纯计算放 `formulas/momentum.py`（面板抽取复用
  `formulas/panel.py::panel_from_bars`）；组合逻辑直接调用
  `strategies/core/topn.py::topn_rebalance_signals`（P2-2 从 `alpha191_topn`
  抽出的共用 TopN 滞回骨架），不另写第二份排序/滞回/ST 代码。
* **预热**：`window + 1` 根；短历史票 `data.record_skip` 留痕。

## 三、参数（前端自动渲染）

| 参数 | 默认 | 范围 | 含义 |
|---|---|---|---|
| `momentum_window` | 60 | 5..250 | 动量回看窗口（覆盖 20 / 60 日档） |
| `top_n` | 10 | 1..50 | 目标持仓数（对应 TODO 的 TopN 5~10） |
| `exit_mult` | 3 | 1..10 | 退出线倍数（默认 Top30，对应「跌出前 30 名才换」） |
| `rebalance` | 20 | 1..60 | 调仓间隔（数据日，20 近似月度） |
| `position` | 1.0 | 0.1..1.0 | 总仓位系数 |

## 四、池口径：`requires_pool=False`（2026-12-23 调整）

TODO 原文字面要求 `requires_pool=True`（指定标的池）。但编排层
`strategies/core/backtest.py::_require_pool` 会硬预检**股票池历史覆盖回测结束日**，
本机 `pool_members` 仅覆盖 `2026-08-31 ~ 2026-09-11`（11 天），导致 2026-12-28
结束的任何常规回测直接 `RuntimeError` 中止，而其余 32 套策略均为 `False` 可正常运行。

经用户拍板改为 **`requires_pool=False`**，与其余策略一致走默认 `interval_data` 池
（本地已下载且区间内有行情的代码），照常声明幸存者偏差；不另写第二份池口径。
若将来导入了覆盖完整区间的池历史并需要严格时点成分回测，可在新版本里改回 `True`
并 bump `strategy.version`。

## 五、实施文件

| 文件 | 职责 |
|---|---|
| `formulas/momentum.py` | `momentum_series` + `momentum_scores`（纯 pandas 面板，中立内核） |
| `strategies/stock_rotation.py` | `id=stock_rotation`、`version="1"`、`requires_pool=True`；取数 + 动量打分 + 共用 TopN 骨架 |
| `test_stock_rotation.py` | 动量手算对拍、无前视、横截面排序、共用骨架一致性、权重/滞回/ST/注册/短历史留痕 |

## 六、验证路径（按 `data-analysis.md`）

1. 单测：动量手算对拍 + `test_alpha191_topn` / `test_rpv_topn` 全绿（共用骨架）+
   `indicators.golden` 逐位一致 + `test_conventions`。
2. 短区间冒烟（池历史覆盖内）后，同步池历史再做完整区间的三道闸：
   同参复现逐位一致 → 换池重复报分布 → 同池打乱排序（分离集中度与选股质量）；
   主看夏普 / 回撤 / 换手 / 资金效率，不看总收益。
3. 单变量 A/B：`momentum_window=20/60/120`、`top_n=5/10/20`、
   `exit_mult=1/3/6`、`rebalance=1/20`。
4. 未过验证前：观察级、不设默认；TODO 的「高换手、成本敏感」须用换手与成本占比量化。

## 七、已知限制

* 纯价格动量，未做成交量确认、风险调整动量或行业/市值中性化（无 PIT 市值表）。
* 动量在急跌反转行情中天然回撤大，`exit_mult` 滞回只能降换手、不能防趋势反转。
* 走 `interval_data` 池，存在「从未下载过行情的历史成分股」缺失的幸存者偏差，
  绝对收益不可当无偏估计；严格时点成分池需先导入覆盖完整区间的 `pool_members`
  并在新版本里开启 `requires_pool=True`。
