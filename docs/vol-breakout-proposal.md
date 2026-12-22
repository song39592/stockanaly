# P1-1 量价突破族方案

> 状态：**方案已定，V1 待实现**。按 `todo/` 约定先写方案、后落代码。
> 建立于 2026-12-22。来源：`todo/strategy-candidates.md` P1-1。

## 一、要验证什么

TODO 把四种形态并列写在一起，但它们的**入场触发条件完全不同**，
混在一个策略里同时启用会让信号无法归因。本方案做成 `signal` choice（四选一），
每次只跑一种形态，固定其他参数后可做单变量对照：

1. **long_breakout**：放量长阳突破（涨幅 >3% 且量 >5 日均量 2 倍）——动量型；
2. **dryup_breakout**：缩量横盘突破（区间窄 + 量萎缩，突破上沿买）——收缩型；
3. **dry_low**：地量地价（量创 60 日新低且价在低位，放量反弹买）——反转型；
4. **vol_rise**：量价齐升买 / 放量滞涨卖——量价配合型（唯一自带卖出信号的一种）。

与已实现的 `vcp_breakout` 做**同池对照**，看是否只是同一批信号（P1-1 的验收要求）。
不做财报/分钟/做空；不预设收益结论。

## 二、单一来源与复用

纯计算落 `formulas/vol_breakout.py`，依赖方向 `strategies → formulas`。
复用现有内核，不另写副本：

| 复用项 | 来源 | 用途 |
|---|---|---|
| 段均量思路 | `formulas/vcp.py::_segment_vol` | 横盘段/地量段的均量口径（按段取，不被突破日巨量污染） |
| 均线 `moving_average` | `formulas.market` | 量均线、价格均线 |
| 放量滞涨判定 `exit_state_at` 思路 | `formulas/vcp.py` | `vol_rise` 的卖出条件（量 ≥ 均量×倍数 且当日涨幅 ≤ 阈值） |

⚠️ 复用的是**口径与算法**，不是把 VCP 的整个状态机搬来：
VCP 要求「2~4 次逐次收缩 + 多头排列」，本族四种信号各只判自己的条件，
不继承 VCP 的形态门槛（否则与 VCP 同池对照就失去意义）。

## 三、信号口径（逐条写死，`signal` 四选一）

判定只用 ≤ t 的数据；引擎 t+1 执行。所有价格/量在 hfq 口径下取（策略 `ctx.adjust`）。

### 3.1 `long_breakout` 放量长阳突破

- 入场：`close[t]/close[t-1] - 1 ≥ min_gain`（默认 0.03）
  且 `volume[t] ≥ vol_ma(5)[t] × vol_mult`（默认 2.0）
  且 `close[t] > max(high[t-20:t])`（20 日高点，不含当日）。
- 退出：跌破 `entry_close × (1 - stop_pct)`（默认 0.08）或持仓 `max_hold`（默认 20）日到期。

### 3.2 `dryup_breakout` 缩量横盘突破

- 横盘区间：固定 `box_window`（默认 20）日窗口的前高/前低构成上沿 `ceiling` 与下沿 `floor`（只用 t 之前数据）；
  要求区间宽度 `(ceiling - floor)/floor ≤ box_width_max`（默认 0.10）；
  末段（1/3 窗口）均量 / 前段均量 ≤ `dryup_ratio`（默认 0.70，量萎缩）。
  ⚠️ 不采用「相邻两个 high pivot 配对」——实测该口径下 ceiling 会被后续高点覆盖、
  突破日反而无箱体可依（见 `formulas/vol_breakout.py` 注释）。
- 入场：`close[t] > ceiling × (1 + buffer)` 且 `volume[t] ≥ vol_ma(vol_ma_period)[t] × breakout_vol_mult`。
- 退出：同 3.1 的止损 + 最长持有。

### 3.3 `dry_low` 地量地价

- 地量：`volume[t] ≤ min(volume[t-60:t]) × dryup_abs`（默认 1.2，允许略高于最低量）；
  地价：`close[t] ≤ min(low[t-60:t]) × (1 + price_buffer)`（默认 1.05）。
- 入场：地量地价之后 `volume[t] ≥ vol_ma(5)[t-1] × rebound_vol_mult`（默认 1.5）
  且 `close[t] > close[t-1]`（放量反弹）。用 `t-1` 的均量避免突破日巨量污染。
- 退出：同 3.1。

### 3.4 `vol_rise` 量价齐升 / 放量滞涨

- 入场（量价齐升）：`close[t] > close[t-1]` 且 `volume[t] > volume[t-1]`
  且 `volume[t] ≥ vol_ma(20)[t] × rise_vol_mult`（默认 1.2），连续 `rise_days`（默认 2）日满足。
- 退出（自带）：`volume[t] ≥ vol_ma(20)[t] × stall_vol_mult`（默认 1.5）
  且 `close[t]/close[t-1] - 1 ≤ stall_max_gain`（默认 0.01，含收跌）——即放量滞涨；
  或统一止损/最长持有。

### 3.5 通用状态机

入场事件进入、退出事件离开，中间**持有**（不是每日重选）；事件驱动推进状态数组，
不做逐票逐日 Python 循环。组合内按「信号强度」降序取前 `top_n` 等权：
`long_breakout`/`dryup_breakout`/`dry_low` 用当日量比，`vol_rise` 用连续满足天数。
掉出显式 `weight=0`；候选为空也不提前 continue（全部持仓同日退出时卖单不能丢）。

## 四、参数（前端自动渲染）

| 参数 | 默认 | 范围 | 生效信号 |
|---|---|---|---|
| `signal` | `long_breakout` | 四选一 choice | 全部 |
| `top_n` / `position` | 10 / 1.0 | 1..200 / 0.1..1.0 | 全部 |
| `min_gain` / `vol_mult` / `breakout_lookback` | 0.03 / 2.0 / 20 | — | long_breakout |
| `box_window` / `box_width_max` / `dryup_ratio` / `breakout_vol_mult` / `buffer` | 20 / 0.10 / 0.70 / 1.5 / 0.005 | — | dryup_breakout |
| `dry_window` / `dryup_abs` / `price_buffer` / `rebound_vol_mult` | 60 / 1.2 / 1.05 / 1.5 | — | dry_low |
| `rise_vol_mult` / `rise_days` / `stall_vol_mult` / `stall_max_gain` | 1.2 / 2 / 1.5 / 0.01 | — | vol_rise |
| `stop_pct` / `max_hold` | 0.08 / 20 | — | 全部退出 |

## 五、实施文件

| 文件 | 职责 |
|---|---|
| `formulas/vol_breakout.py` | 四种入场/退出判定纯计算 + 状态机（复用 `formulas/vcp.find_pivots`、`formulas.market.moving_average`） |
| `strategies/vol_breakout.py` | id=文件名、`version="1"`；组合构建 + 整组重发 + ST 前置过滤 |
| `test_vol_breakout.py` | 四种信号、状态机、权重契约、ST 过滤、与 VCP 信号集对照 |

## 六、验证路径（按 `data-analysis.md`）

1. 单测全绿；`python -m indicators.golden` 一致；`test_conventions` 通过。
2. 单池跑四种信号 + 与 `vcp_breakout` 同池对照（看信号重叠度，不是比收益高低）。
3. 三道闸：同参复现、口径版本一致、主看夏普/回撤/换手/资金效率。
4. 排序取子集做同池打乱排序 + 换池重复；未过前观察级、不设默认。

## 七、已知限制

* 四种信号高度同源（都是量价突破），不能当四个独立策略做分散化。
* 假突破是这类策略的天然缺陷（TODO 提到「3 日回补过半警惕」）——本版**不实现**回补过滤，
  留作 V2 单变量对照；不要事后加条件再声称有效。
* 地量地价与均值回归的 RSI 超卖反弹可能抓同一批票，需做相关性检查。
* 不复权算均线会错（用 hfq）；`vol_ratio` 只作诊断因子，不参与成交。
