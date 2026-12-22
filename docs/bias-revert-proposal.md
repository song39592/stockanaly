# P1-2 BIAS 乖离率回归（均值回归）方案

> 状态：**V1 已实现，首轮已回测**（报告见 `docs/bias-revert-report.md`）。按 `todo/` 纪律先写方案再落代码。
> 建立于 2026-12-22。来源：`todo/strategy-candidates.md` P1-2。

## 一、要验证什么

BIAS 衡量价格离 N 日均线的相对距离：负乖离过大 = 跌过头，正乖离过大 = 涨过头。
本方案只做**多头版逆向修复**：负乖离后回升穿越阈值买入，正乖离过大卖出。
要回答三件事：

1. 在严格成交口径（T+1、涨跌停、ST 前置过滤、整手、真实成本）下，BIAS 口径
   是否还剩可观测的均值回归信号；
2. `N=20/60`、阈值 ±5%/±10% 中哪组更稳（单变量 A/B，不混着比）；
3. BIAS 与 `mean_revert`（尤其 BOLL 下轨）有多像——**不能当成两个独立策略叠加**。

不做财报 / 分钟 / 做空；不预设收益结论。

## 二、单一来源：纯计算下沉 `formulas/bias.py`

新增中立内核 `formulas/bias.py`，只放纯计算，不进 `indicators/` 注册：

* **均线**：复用 `formulas.market.moving_average`，不在本文件另写 `rolling`；
* **BIAS**：`bias[t] = (close[t] − MA(close, N)[t]) / MA(close, N)[t]`；
  `MA=0` 或窗口不足 → NaN（不猜，不填 0）；
* **状态机**：事件驱动推进数组，入场进、退出出，中间持有；不做逐票逐日 Python 循环；
* **无前视**：第 t 日只用 ≤ t 的数据，引擎 t+1 执行（与 P0/P1 策略一致）。

指标侧没有 BIAS 副图，**无需更新 `indicators/_golden.json`**。

## 三、信号口径（逐条写死）

记 `buy_bias < 0`、`sell_bias > 0`（参数为负数/正数分别约束）：

| 事件 | 条件 | 说明 |
|---|---|---|
| 超卖区 | `bias[t] <= buy_bias` | 负乖离过大；默认 −8%（≈ −0.08） |
| 入场 | `bias[t] > buy_bias` 且 `bias[t−1] <= buy_bias` | **回升穿越**才买，不是"正在超卖就买" |
| 退出 | `bias[t] >= sell_bias` | 正乖离过大；默认 +8% |
| 趋势退出 | `close[t] < MA(trend_period)[t]` | 仅在 `use_trend_filter=yes` 时生效 |
| 同日既入又出 | 入场优先 | 避免刚建仓就卖、白付一次成本 |

* **状态**：入场事件进入多头、退出事件离开，中间逐日持有（不是每天重选）。
* **趋势过滤（默认开）**：入场要求 `close[t] > MA(trend_period)[t]`；已持有票跌破
  也退出。TODO 明确"单边下跌中持续抄底是均值回归最大的坑"。
* **排序强度** = `max(0, −bias[t])`（负乖离深度，越负越强）。穿回均值附近后强度
  趋 0，自然让位给更深的新超卖候选，降低持有正乖离票的时间。
  同强度按代码列序 stable 排序，结果可复现。
* **组合**：当日处于状态的票按强度降序取前 `top_n`，等权 `position/len(picks)`；
  掉出显式 `weight=0`（空候选也不能提前 `continue`，否则同日全退卖单丢失）。
* **退出类型落痕**：`sell_meta.exit_type` 明确区分 `kernel_exit`（正乖离/趋势破位）
  与 `rank_drop`（仍在内核状态但跌出前 N）。P1-1 报告踩过两者混写的坑，本策略从
  第一版就拆开，避免归因不可查。

## 四、参数（前端自动渲染）

| 参数 | 默认 | 范围 | 含义 |
|---|---|---|---|
| `period` | 20 | 2..250 | BIAS 均线 N；TODO 指定 20/60 两档候选 |
| `buy_bias` | −0.08 | −0.50..−0.01 | 负乖离买入阈值，必须是负数 |
| `sell_bias` | 0.08 | 0.01..0.50 | 正乖离卖出阈值，必须是正数 |
| `top_n` | 20 | 1..200 | 持仓数量上限 |
| `position` | 1.0 | 0.1..1.0 | 总仓位系数 |
| `use_trend_filter` | `yes` | yes/no（choice） | MA 长期趋势过滤 |
| `trend_period` | 200 | 20..500 | 趋势均线周期 |

参数校验在内核执行：`buy_bias >= 0` 或 `sell_bias <= 0` 直接抛 `ValueError`，
避免把"负乖离买"写成"正乖离追高"这种静默反向。

## 五、实施文件

| 文件 | 职责 |
|---|---|
| `formulas/bias.py` | `bias_series` + `BiasStates` + `bias_states`（纯计算单一来源） |
| `strategies/bias_revert.py` | id=文件名、`version="1"`；组合构建 + 整组重发 + ST 前置过滤 + 退出类型落痕 |
| `test_bias_revert.py` | 公式逐位一致、回升穿越/正乖离退出/中间持有、趋势过滤、相关性提示、权重契约、ST 过滤 |
| `docs/changelog.md` | 完成记录（按 `todo/` 约定，不在待办里留完成痕迹） |

ST 前置过滤复用 `strategies/core/st_filter.py`：勾了 ST/\*ST 且 `block` 档时，
在排名/截断前剔除新买入候选，已持有票不受影响。

## 六、与 `mean_revert` 的相关性边界（必做）

BIAS 负乖离回升与 `mean_revert` 的 BOLL 下轨回升在构造上高度同族：
两者都是"价格离均线过远后修复"。因此：

1. 单测用同一条合成序列跑 `bias_states` 与 `reversion_states(signal="boll")`，
   检查"有重叠但不一致"——证明它不是另一份 BOLL 副本，也不能当作独立信号叠加；
2. 回测后做同池同区间的**目标持仓集合重叠率（Jaccard）**诊断，写进后续分析报告；
3. 相关性检查未做之前，BIAS 的结论只能说"这一组观察"，不升级为"新增独立 alpha"。

## 七、验证路径（按 `data-analysis.md`）

1. 单测：`test_bias_revert` 全绿；`python -m indicators.golden` 逐位一致（本方案不改指标，
   应无变化）；`python -m unittest test_conventions` 通过。
2. `period=20/60`、`buy_bias=−0.05/−0.10`、`sell_bias=+0.05/+0.10` 走单变量 A/B；
   四组混跑只能算描述性比较。
3. 三道闸：同参两次逐位一致、口径与版本一致、只看夏普/回撤/换手/资金效率。
4. 排序取子集必须做同池打乱排序 + 换池重复；换区间看行情依赖。
5. 未过验证前：观察级、不设默认。

## 八、已知限制

* 单边下跌中负乖离钝化，趋势过滤缓解但不消除。
* `top_n` 每日重排仍可能造成高换手（P1-1 的教训）；`exit_type` 落痕后才能拆开
  "内核退出"与"跌出前 N"。
* 日线 OHLCV 口径；无财报、无分钟数据，不做财报型反转。
