# MACD 底背离策略方案与实现（V2，2026-12-21）

> 状态：**已实现 V2，未回测**。参考：`https://baike.baidu.com/item/底背离/9368337`。
> 百科只给定性描述、无数值阈值 → 本文把定性条件翻译成可编码口径，参数默认值是
> **方案提议值**，不是已验证结论。按 `data-analysis.md` 做同参复现 + 换池配对前，
> 一律标「观察」，不设默认、不进现行结论文档。

## 一、范围界定

- **做**：纯技术形态——股价逐波下行、一谷比一谷低，而 DIF 不创新低逐波抬升；
  低位（DIF<0）过滤；第二个谷后 DIF 上穿 DEA 金叉买入；持有到止损/死叉/跌破均线。
- **不做**：成交量背离、RSI/KDJ 共振、财报共振。百科明示「单一指标背离意义不强」，
  但先做最小可用版，共振留作后续选项（见 §五）。
- **策略定位**：抄底（与 `jwzz_cross_all` 同族的情绪反转，不是追高族）。
  底背离是**必要条件非充分条件**（百科原话）——只作入场信号，不保证上涨。

## 二、判定口径（逐条给出可调参数）

### 2.1 因果摆动谷（`formulas.macd_div.find_valleys`）

- zigzag 反转阈值 `pivot_pct=0.03`：谷只有在其后反弹 ≥3% 才确认，记 `confirm_i`；
  末段未确认候选不输出。**判定只用 `confirm_i <= 当日` 的谷，无前视**
  （与 `formulas.vcp.find_pivots` 同纪律，已单测验证序列延长不改已确认谷）。

### 2.2 底背离判定（`divergence_state_at` / `divergence_signals`）

取最近两个已确认谷 p1（较早）、p2（较近），全部满足才触发：

| 条件 | 参数 | 默认 | 含义 |
|---|---|---|---|
| 价格逐波下行 | `price_drop_min` | 0.0 | p2 谷价 < p1 谷价（可要求最小跌幅） |
| DIF 不创新低、抬升 | `dif_rise_min` | 0.0 | `dif[p2] - dif[p1] ≥ 0` |
| 低位假背离过滤 | `require_dif_below_zero` | yes | `dif[p2] < 0`（零轴下的背离才可靠） |
| 金叉确认 | `cross_lookback` | 5 根 | p2 谷位之后、判定日前 N 根内出现 DIF 上穿 DEA |

**金叉时点口径（关键）**：真实金叉常在谷底次日就出现，而谷要等反弹 `pivot_pct`
才确认（确认日晚于金叉）。若从确认日起算金叉会漏掉绝大多数信号 → 改为
「判定日谷已确认 + 金叉在谷位之后、窗口内」，买入信号在确认日发出、引擎 T+1 执行，
金叉是既成历史 → 无前视。已单测锁死（117 日不触发 / 118 日触发）。

**质量分** `score = 50 + 25·min(1,DIF抬升) + 25·min(1,价格跌幅×10)`，
用于横截面排序；`min_score` 默认 50，`top_n` 默认 10 槽等权。

### 2.3 持有与卖出（`exit_state_at`，顺序固定）

买入后**不每日重选**，维护 `held` 状态机，空槽位才补入。卖出按序判定：

1. **止损**：收盘 ≤ 建仓日谷底 `stop`（meta 落盘）；
2. **死叉**：DIF 下穿 DEA（背离策略的主退出信号，百科「低位反复背离才确认」的对称处理）；
3. **跌破均线**：收盘 < `exit_ma=20` 日均线（`use_ma_exit` 可关）。

止损位与卖出 close 同用 hfq 口径（`ctx.adjust` 默认 hfq），避免 VCP 踩过的
「hfq 止损配 raw 成交」假异常。收盘判定，不模拟盘中触发价。

## 三、文件清单与分层

| 文件 | 动作 | 依据 |
|---|---|---|
| `backend_fastapi/formulas/macd_div.py` | 新建：因果谷 / 背离判定 / 卖出判定纯计算 | 共用内核放中立包；策略是唯一消费者，但纯计算下沉便于指标副图复用 |
| `backend_fastapi/strategies/macd_divergence.py` | 新建：文件名即 id，`@strategy(version="1")`；复用 `formulas.macd.macd_series`（与副图指标 MACD 同一份）+ `formulas.macd_div`；持有状态机 + 整组重发 | 策略契约（`strategies/ARCHITECTURE.md`）、样板 `vcp_breakout.py` |
| `backend_fastapi/test_macd_divergence.py` | 新建：因果性 / 背离正反例 / 金叉时点 / 卖出顺序 / 注册 / 权重契约 / 持有连续性 | 11 项全绿 |
| `docs/macd-div-proposal.md` | 本文件 | `docs-sync.md` |

不改动：既有 MACD 指标/策略（已在 `refactor/macd-single-source` 完成单一来源）、
`core/`、数据库表、前端（choice/int 参数自动渲染控件）。指标未改 → 无需跑 golden update。

## 四、验证路径（实现后）

1. **引擎确定性**：同参同区间跑两次逐位一致。
2. **口径同版**：报告记 `strategy.version` / `spec_version` / `pool_signature`。
3. **换池配对**：固定参数换 N 组随机等规模池，报分布不报单值；背离策略有 `top_n`
   排序取子集 → 必须做**同池打乱排序**对照（分离选股质量与集中度），候选池够宽。
4. **指标口径**：只看夏普 / 每单位资金收益 / 回撤 / 换手，不看总收益；阶段拆分必做。
5. 三道闸未过前标「观察」，不设默认。

## 五之一、V1 → V2：周期可选 + 不限槽位（2026-12-21）

用户要求「槽位加个 0 不限，然后加个周期选择」，两项均 bump `version` 1→2：

1. **`judge_period`（day/week/month，choice 下拉框）**：控制**形态判定周期**。
   周/月线走 `data.resample_bars_df`（→ `kline_service.resample` → `core/periods`
   唯一合样实现）现算；**回测引擎仍固定日线**（年化 252 / T+1 / 持仓天数语义不变）。
   合样后信号日 = 每桶最后交易日，引擎 T+1 执行天然对齐。
   根数按周期换算并保底：`cross_lookback` 5→1(week)/1(month)、
   `exit_ma` 20→4(week)/3(month，/10 保底 3 根防退化)。默认 day 保持 V1 逐位行为。
   meta 记 `judge_period` 供追溯。
2. **`top_n=0` = 不限槽位**：当日所有触发且 score≥门槛的候选全买入，
   权重 `w = position / 当日持仓数` 动态等权（Σw=position）；
   `top_n>0` 保持固定槽位 `w = position / top_n`（V1 行为），ParamSpec 下限 1→0。

**验证**：14 项单测全绿（新增周期参数注册 / week 合样跑通 / top_n=0 全买且 Σw=1）；
golden 完全一致；全量 435 项唯一失败是既存 `test_market_symbol`，与本次无关。
**未回测**：day/week/month 三档同池 A/B、换池配对未做，观察级、不设默认。

## 五、已知限制与后续选项

- **背离稀疏**：严格条件（零轴下 + 金叉 + 因果谷）下信号可能很少，低笔数只作描述级，
  不下强结论（见 `report-analysis.md` §四样本下限）。
- **级别问题**：百科强调「有操作价值的是同一级别完整结构」「大级别背离无意义」——
  本版只在日线判定，**不区分级别**；周/月共振留作后续（`judge_period` 可仿 VCP V4 加）。
- **单一指标**：百科明示「MACD 背离最弱、单一指标意义不强」，可加成交量不创新低 /
  RSI 共振作为可选过滤（新增 ParamSpec，bump version）。
- **无盘中止损**：止损按收盘判定，不是盘中触及价（需改成交模型，另行评审）。
