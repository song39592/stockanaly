# 策略回测模块架构

与 `indicators/` 同源的「统一文件接口」思想：**一个策略一个文件、文件名即 id、自动扫描注册**。
区别在于策略是**事件驱动**而非逐日数值：策略输出「**目标权重向量**」，
净值与统计由独立的统计引擎计算，买卖流水由引擎对权重向量做差分派生。

目录约定（**具体策略 vs 基础框架分离**）：
```
  strategies/
    <id>.py        具体策略（如 macd.py），留在这一层，可任意新增
    core/          基础执行框架（base/data/stats/backtest/registry/progress），策略不应修改
    _validated.json 校验缓存（自动生成）
```
具体策略导入框架一律走 `from .core import ...`。

> 🆕 **与指标共用同一份计算，不得各写一遍**：策略若需要某个「同时也是副图指标」的口径
> （如筹码峰簇占比 PEAKB、集中度 SCR 等），**必须复用中立内核包 `backend_fastapi/formulas/`
> 下的计算内核**（`formulas/peak.py` 的 `peak_band` / `peak_band_series`、
> `formulas/scr.py` 的 `scr_series`），
> 而不是在策略里把指标算法再实现一遍。对应指标文件（`indicators/chip_peak_band.py` 等）
> 也只做展示包装、import 同一个内核。这样「策略选股」与「副图显示」同源、可逐日直接对照，
> 不会因为两处各算各的而漂移。策略取行情/框架仍只走 `from .core import ...`，纯计算口径
> 则统一从 `formulas` 取，不落地到策略文件内。
>
> 依赖方向恒为「指标 → formulas ← 策略」—— `formulas` 在最底层，**不存在反向依赖**
> （策略不得 import 指标包，指标包也不得 import 策略包）。

---

## 本次修订摘要（重点修改点）

> 以下为相对上一版的**破坏性 / 新增**改动，正文中用 `🆕` 标出同名小节。
> 触发原因：全市场 5559 只回测实测发现资金利用率仅 **1.72%**，`metrics` 全部失真。

| # | 修改点 | 位置 | 严重度 |
|---|---|---|---|
| 1 | **资金模型**：`initial_capital / N` 分带 → **组合权重（Σw ≤ 1）** | 契约细节 / 统计口径 | 🔴 破坏性 |
| 2 | **`Signal.action` 移除**，买卖由引擎 diff 派生 | 契约细节 | 🔴 破坏性 |
| 3 | **`Signal.weight` 语义**：带内系数 → **占组合净值比例** | 契约细节 | 🔴 破坏性 |
| 4 | **新增 `Signal.meta`**：结构化因子值，落进交易明细 | 契约细节 / 明细日志 | 🟢 新增 |
| 5 | **A 股交易约束**：一字板进净值（买不进即空仓 / 卖不出即延后清仓），整手 / 停牌 → 只进明细 | 统计口径 | 🔴 缺失 |
| 6 | **成本分层**：比例成本进净值，离散约束出明细 | 统计口径 | 🔴 缺失 |
| 7 | **胜率口径拆分**：日胜率 vs 交易胜率 + profit_factor | 统计口径 | 🟠 易误读 |
| 8 | **交易明细日志**：`trades` 字段扩展 | 明细日志 | 🟢 新增 |
| 9 | **抽样可复现**：随机抽样 → 规则化 + seed | 编排层 | 🟠 不可复现 |
| 10 | **`reason` 不再丢弃**，随信号进明细 | 契约细节 | 🟠 归因失效 |
| 11 | **`universe_mode`**：区间内有行情的代码即入选 + 强制偏差告警 | 编排层 | 🔴 偏差 |
| 12 | **前端 / 报告适配**（`schema_version: 2`） | 改动波及面 | 🔴 破坏性 |

> **一次性迁移，不保留 `allocation` 兼容层。** 现存 3 个策略（`macd` / `scr90` / `rps_score`）
> 本来就要为「全量重发」重写（见契约细节④），迁移成本已经付了；
> 再留两套 weight 语义只是长期技术债。所有策略统一为**组合权重**。

---

## 三层核心思想：策略主动拉取

每个策略需要的数据列不同（有的只要 `close`，有的要 `close`+`volume`，有的要 `high/low`），
因此**由策略自己声明 `inputs` 并在函数体内调用 `data.load_bars` 主动拉取**，
而不是被动接收一个"统一输入对象"。回测层只负责：读范围 → 把范围交给策略 → 把行情交给统计。

数据流：

```
回测范围 (codes / start / end / universe_mode)
        │
        ▼
universe.py   ⓪ 判定「能不能注入给策略」：剔除特征 + 区间内行情根数
        │      （**注入判定的唯一口径**：阈值 MIN_BARS、取数区间都在这一层）
        ▼
backtest.py   ① 定实际取数区间（universe.resolve_window）；预检取数（data.load_bars，缓存）
        │      ② 构造 StrategyContext（取数失败的剔除并记入 data_errors）
        ▼
<id>.py(策略)  ③ 主动拉取：data.load_bars(ctx.codes, fields=inputs)
        │      ④ 算信号 → list[Signal]（每条带 code + 目标权重 + meta）
        ▼
backtest.py   ⑤ signals_to_positions → {code: 目标权重序列}
        │      ⑤' diff → 交易流水（buy/sell/add/trim）   🆕
        ▼
stats.py      ⑥ hfq 收盘价 → 净值曲线与指标（与策略无关）
        │      ⑥' raw OHLCV（**仅权重变动的 code**）→ 一字板约束进净值 + 整手/停牌出明细   🆕
```

> `data.load_bars` 按 (code, start, end, adjust) **逐标的缓存**底层全量 OHLCV，
> 因此「回测预检 / 策略拉数 / 统计拉数」多次调用（即使字段或 code 集合不同）只触发一次真实取数。
> 底层 K 线由 `kline_service` 提供（与个股页 K 线 / 指标 / 筹码同一份实现），
> 但**回测固定日线**：`stats.py` 的年化与夏普按 **252 交易日/年**折算，
> 换成周 / 月会让这两个指标静默算错，故 `load_bars` 不开放 period
> （真要做周期回测，须先改 stats 的年化口径并重定义 T+1 与持仓天数的语义）。

## 分层（各层职责单一，互不越界）

| 文件 | 角色 | 职责 | 允许依赖 |
| --- | --- | --- | --- |
| `data.py` | **数据层** | `load_bars(codes, fields) -> {code: DataFrame}`、`list_universe_codes(universe_mode)`、`load_bars_raw_for(codes)`；原始分类数据 `load_names()` / `load_listing_dates()`（**交易所公布的真实上市日**）/ `load_delist_events()`（应用端静态退市表）/ `load_st_intervals()`（应用端 ST 生效区间表）/ `earliest_bar_dates()`（**仅作兜底**，不是上市日）/ `market_caps_at(as_of)`（**区间起点口径**，PIT —— 市值只有这一份口径，别再另写「最新市值」）；取数走 **`kline_service`**（全项目唯一的「取数 + 周期合样」出口）；包内**唯一**允许 `import price_store` 的地方 | `kline_service`、`price_store` |
| `universe.py` | **股票池层** | `build_detail(spec)` 按规则（板块前缀/ST/上市日/市值/退市）把基池筛成回测代码**并回传每项剔除只数与口径说明**；**注入判定的唯一口径**：`filter_available(codes, start, end)`（区间内根数 < `MIN_BARS` → 不可注入）、`resolve_window` / `resolve_lookback_window`（实际取数区间）；`summary(spec)` 给前端预览（= 剔除特征 + 注入判定，数字与实跑一致）；**小型键值缓存**（最多 8 种范围），范围不变直接复用；**不依赖 backtest** | `data` |
| `base.py` | **契约层** | `@strategy` / `ParamSpec` / `Signal` / `StrategyContext`；`run()` 调策略、`signals_to_positions()` 信号→权重序列、**`diff_trades()` 权重→流水** | `data`（仅类型）、`pandas` |
| `stats.py` | **统计引擎** | 目标权重序列 + hfq 收盘价 → 净值与指标；raw OHLCV → 可行性指标；**与策略完全解耦** | 仅 `numpy/pandas`、`core.limit_price`（涨跌停口径的唯一实现） |
| `backtest.py` | **编排层** | 股票池 `codes` → 策略信号 → 统计，串起来并规范化返回（**不感知范围规则**：注入判定与取数区间都问 `universe`） | `data/base/stats/universe` |
| `<id>.py` | **策略实现** | 主动拉数（`data.load_bars`）+ 算信号 | `base`、`data`、`core.limit_price`（涨跌停/炸板口径） |

> 策略文件**不得**直接读写数据库/文件/网络；取数只能走 `data`，统计只能走 `stats`。
> `stats.py` 不 import 任何策略，也不直接取数，可单独复用与单元测试。
> 🆕 **策略层不含「下单/成交/成本」语义**：策略只表达"我想要什么样的持仓"。

### 股票池层（`universe.py`）

回测范围到代码列表的翻译**只发生在这里**，路由与编排层都不重复实现规则：

```python
# spec 由**股票池层**构造（唯一入口）—— 路由层只转发请求，不自己拼
spec = universe.spec_from_request(req)        # as_of 固定 = 区间起点
codes, detail = universe.build_detail(spec)   # detail 含每项剔除只数与口径说明
```

- 规则按「**排除**」语义：基池 = `data.list_universe_codes()`，勾选的特征从基池剔除；
  各特征独立计算取并集。
- 🔴 **外部数据（ST 生效区间表 / 校验用当前名单 / 上市日表 / 退市事件表）取不到 / 不一致 → 中止，不静默降级**
  （`universe.ScopeDataUnavailable` → HTTP 400 + 可操作提示：取消该剔除项或恢复网络）。
  「取不到」= **不知道**，不等于「没有」—— 静默降级会让报告的「剔除明细」看起来像
  「本来就没有 ST」，口径指纹也算不出差别。
  实测佐例：ST 名单一次没取到 → 两份报告 `spec_signature` **完全相同**，
  池子却差 126 只、收益差 5% → 结论直接失效。
- 🆕 **ST 名称名单 = 本地主数据表优先**（2026-11-23.a 起）。
  旧口径每次都联网取 `akshare.stock_info_a_code_name`（冷启动实测 **50.8s**、
  5581 行）→ 断网回测**直接跑不了**；在线表还比本地 `stock_meta`（5931 只、
  名称 100%）少 350 行 → 那部分票在 ST 判定里被当成「非 ST」放进来。
  新口径：本地 `stock_meta` 优先（零网络、离线可跑），本地对目标池覆盖 <95%
  才联网**只补缺口**（不覆盖本地已有项）；两边都没有 → 仍然**中止**（纪律不变）。
  联网兜底**取到就落盘**（`price_store.upsert_stock_names` → 并入 `stock_meta`）
  → 下次直接本地命中，不会「每次都重新来一遍又不存」。
  ⚠️ 本地是**快照**：ST 状态最多滞后一天 → 快照时刻（`stock_meta_synced_at`）
  必须落进报告；快照超过 24h 未更新要在口径说明里显式声明。
  实测对照（同一区间、全池 5637 只）：在线表当场取 → ST 剔 **195** 只；
  本地快照（2026-11-20）→ ST 剔 **211** 只（差的 16 只是快照之后**撤销**了 ST 的）
  → 池子真的不同 → 故 `SPEC_VERSION` 从 `2026-11-20.a` bump 到 `2026-11-23.a`
  （旧口径报告一律视为旧口径，不可直接对比）。
- 🆕 **退市事件表 = 应用端静态表，两个用途**（2026-12-14.a / .b 起）。
  表在 `app/delist_events/delist_events.json`（沪深交易所公开接口生成，371 只），
  随客户端整目录分发；后端**只读这一份、不另建数据库副本**，缺表/坏表 → 中止
  （`SPEC_VERSION` 2026-12-14.a）。
  用途一：当前名已改成「XX退」的票，用表中**退市时名称**恢复 ST/\*ST 判定
  （修复「摘帽改名 → 池子从 3928 变 3946」的漂移，修正只数落盘）。
  用途二：独立 `delist` 剔除项（`exclude` 第 9 位，2026-12-14.b）——
  **`delist_date ≤ 判定基准日（区间起点）`才剔**；区间中途才退市的票保留到行情
  自然结束，不用未来信息提前删掉它当时还在交易的行情。
  单次回测无论只勾退市、还是同时勾 ST，来源/指纹只落盘一份（`delist_meta`）；
  日期无法解析的行计数落盘（`delist_bad_date`），不悄悄按「未退市」放行。
- 🆕 **ST/\*ST 改为生效区间表**（2026-12-14.c 起，取代「当前名单」口径；2026-12-15 起
  迁到数据目录 `state/st_intervals.json`，联网拉取落盘）。东方财富 `RPT_IPO_ABSTOCK`
  历史简称序列展开，实测 14760 条名称记录 → **2431 段区间 / 1115 只曾戴帽票**；
  生成逻辑单一实现在 `strategies/core/data.py`（原 PowerShell 脚本已删）。
  刷新三路径：① 启动后台预热；② 超过 90 天季度自动重拉；③ 手动接口
  `POST /api/strategies/st-intervals/refresh`。失败保留旧表并留根因，成功才原子替换；
  换设备首次无表 → 拉取落盘（旧 `app/st_intervals/` 若存在会一次性迁移）。
  判定：`start_date <= as_of < end_date`（`end_date` 为 exclusive、空串表示至今生效），
  取当天 `st` / `star_st` 状态 → **point-in-time，前视偏差已移除**。
  当前 `stock_meta` 名称快照**完全退出 ST 判定**：不参与判定、也不做交叉校验
  （两份口径并存迟早漂移；快照滞后于摘帽日时，运行层无论放行还是 warning 都是在容忍坏数据）；
  表缺 / 区间数不足 → `ScopeDataUnavailable`（提示手动重拉或重启自动重试），
  不在运行层加 warning 强跑。
  报告落盘 `scope.exclusion.st_intervals`（来源/区间数/生成日/指纹/是否使用）为**唯一依据**；
  `forward_looking` 不再含 ST。
  ⚠️ 数据源非交易所公告原文，`ann_date` / `reason` 不可得；
  **历史 ST 5% 涨跌停幅度已覆盖**（2026-12-16，幅度按 point-in-time 逐日取，见下文
  「涨跌停幅度口径」）。
- 🆕 **上市日 = 交易所公布的真实上市日**（2026-11-20.a 起）。
  旧口径用「库里最早日K」近似 —— 那只是**本地下载起点**（2021-08-02），
  实测 5601 只里 **4283 只**的「最早日K」= 那天（连 `000001` / `600519` 都算那天上市），
  判定基准日改成区间起点后「天龄 = 0 ≤ 90」→ `ipo` 一次剔掉 **5599 只**、实跑只剩 2 只。
  新口径取**交易所官方批量表**（沪主板 + 沪科创 + 深市 + 北交所，实测 5580 只），
  落盘在 `price_store.stock_listing_dates`（独立表：退市票的上市日要留着，
  不能挂在按在市清单差量同步的 `stock_meta` 上），本地命中即零网络。
  取不到 / 覆盖 <95% → **中止**（与 ST 名单同一纪律）。
  实测对照（全池 5590 只，`as_of=2020-11-20`）：旧口径剔 **5590 只（池子归零）**，
  新口径剔 2088 只、**剩 3502 只** → 全市场池不再被误杀。
  配套落盘：`scope.exclusion.listing_date_source` / `listing_date_coverage` /
  `listing_date_covered` / `listing_date_fallback` / `listing_date_unknown`。
- 键值缓存 key = 规范化 spec（模式/区间/基准日/排除项/阈值），最多 8 种范围，TTL 1h；
  `invalidate()` 可手动清空（如刚下载完新股数据后希望重建）。
- 阈值默认：新股 ≤90 自然日、次新 90~365 自然日、微盘 ≤30 亿总市值，均可在 spec 覆盖。

#### 注入判定（能不能注入给策略 / 什么区间能注入）🆕

「这只票该不该注入给策略、在什么区间内能注入」是**一个**问题、一个答案 → 只在本层判：

```python
start, end = universe.resolve_window(start, end, window)   # 实际取数区间（唯一实现）
codes, avail = universe.filter_available(codes, start, end) # 注入判定（唯一实现）
```

| 函数 | 职责 | 调用方 |
|---|---|---|
| `resolve_window(start, end, window)` | 回测实际取数区间（`window=N` → 向前扩展 `WARMUP_BARS` 根预热，否则 MACD 算不出信号） | `backtest.run_backtest` |
| `resolve_lookback_window(start, end, lookback)` | 推荐页实际取数区间（缺任一端 → 最近 `lookback` 个交易日） | `backtest.run_recommend` |
| `filter_available(codes, start, end)` | 区间内 K 线 < `MIN_BARS`（30）根 → **不可注入**；返回可注入名单 + 被剔除只数 | `backtest`（实跑）、`universe.summary`（预览） |

⚠️ **为什么以前会算出两个数**：这道关原来在编排层（`backtest._prepare`：`len(df) < 30 → 丢票`），
与「剔除特征」分属两个文件 → 实测同一区间「界面显示 4317 只、实跑 4314 只」。
现在阈值、取数区间、剔除只数全在本层，编排层**只消费结论**（`_prepare` 只取数）。

⚠️ **口径等价性（已实测）**：`price_store.count_bars` 的 `COUNT(*)` 与 `load_bars`
的实际取数行数一致（复权只缩放价格、不改行数）—— 抽样 269 只（含根数不足的 22 只）
逐只对拍 **0 处分歧**，「不可注入只数」两边完全相同 → **回测数值不变**。

#### 判定基准日与前视偏差（**必读**）

剔除**不是逐日判断**，而是「按一个基准日把整段历史的池子一次性筛出来」。
基准日 = **区间起点**（`as_of` → `start` → 今天），各特征的判定依据：

| 特征 | 判定依据 | 含未来信息？ |
|---|---|---|
| 微盘股 | 区间起点当日的总市值（收盘价取该日前最近一个交易日） | 价格已回到区间起点 ✅；**股本只有当前值**（数据源不提供历史股本）⚠️ |
| 新股 / 次新股 | **交易所公布的真实上市日**距**区间起点**的天数 | 基准日已回到区间起点 ✅；上市日是**真实主数据**（非近似）✅；少数不在交易所当前上市表的票（已退市等）走「库里最早日K」**保守兜底**（偏多剔）⚠️ |
| ST / \*ST | **生效区间表**（数据目录 `state/`，联网拉取落盘，按区间起点取当天状态） | 否 —— point-in-time；当前名单不参与判定 ✅ |
| 退市 | 应用端退市事件表的 `delist_date ≤ 区间起点` | 否 —— 只用基准日已生效的事件；中途退市的票保留到行情自然结束 ✅ |
| 创业板 / 科创板 / 北交所 | 代码前缀 | 否 |

🔴 **前视偏差必须显式声明**（`scope.warnings` + 预览气泡）：
ST 类判定用的是「今天的状态」去筛整段历史；而「已声明幸存者偏差」**不等于**「样本无问题」，
两者是不同的事，不能用前者盖过后者。

🔴 **每项剔除了多少只必须回传并落进报告**（`scope.exclusion.dropped`）：
否则读者无法判断这个净值跑在什么样本上 —— 曾经界面显示「剔除后 = 基池」而实跑剔掉
一千多只，两边都无从察觉。

🆕 **池子结果指纹**（`scope.exclusion.pool_signature`）：
`spec_signature` 只压**常量**（阈值 / 版本），覆盖不到**运行时**差异 ——
ST 区间表这次取到没有、区间端点、判定基准日、实际剔了多少只。
所以另有一个指纹把这些压进去（`as_of` + 区间起止 + 剔除明细 + 池大小 + 名单可用性）。
两份报告一比 `pool_signature`：**不同 = 池子真的不同**，别再靠「看起来同口径」硬比。
配套：`scope.exclusion.st_intervals`（`source` / `size` / `generated_at` /
`fingerprint` / `used`）落盘 ST 判定的**唯一依据**（当前名称快照不参与、也不做交叉校验）；
池子指纹另含 `st_int_fp` / `st_int_at` → 同口径不同表一眼可辨；
上市日侧落盘 `listing_date_source` / `listing_date_coverage` / `listing_date_covered` /
`listing_date_fallback`（兜底只数）/ `listing_date_unknown`（完全取不到 → 未参与判定）。

#### spec 构造的唯一入口 🆕

`universe.spec_from_request(req)` 是**唯一**的 spec 构造器：
- 接受 pydantic 请求对象或 dict（预览接口的查询参数）；
- `as_of` **固定 = 区间起点**（`universe_mode` 可显式覆盖）；
- 阈值（`ipo_days` / `sub_new_days` / `micro_cap`）**有才带**，不传则用本文件顶部默认值。

路由层**只转发请求**，不拼 spec —— 以前预览一份、实跑一份，
改口径漏一处 → 界面显示与实跑口径不一致 → **静默失真**
（曾出现「界面显示剔除后 = 基池、实跑剔掉一千多只」）。

#### 改口径的允许改动面 🆕

改回测范围口径（判定基准日 / 市值 / 剔除特征 / 阈值）时：

| 允许改 | 说明 |
|---|---|
| `strategies/core/universe.py` | 判定逻辑 + 阈值常量（**唯一一份**） |
| `strategies/core/data.py` | **仅当**需要新的取数能力（如 PIT 市值） |
| `core/price_store.py` | 同上（底层取数） |

**不需要改**：路由层、前端（`launcher/StrategyPage.cs`）、报告层 ——
`scope` 已贯通（每项剔除只数 + 口径说明 + 前视偏差声明）。
若发现「必须动前端 / 报告」，先查是不是口径实现跑偏了、或 scope 字段没贯通。

**自检**：`python -m unittest test_conventions`
（R1 阈值唯一 / R2 spec 唯一入口 / R3 分层不反向依赖 / R4 池子入口唯一）。

## 策略校验门槛（`registry.py`）

策略 `.py` 文件**不能**直接信任地导入即用。包加载时（`__init__` 调 `registry.scan()`）
对每个策略文件做「输入输出接口检查」，通过才登记进 `base.REGISTRY` 并对外可选；
未通过的记录错误、不可选中、不可回测。

校验内容（`registry._validate_module`）：
1. 文件可被导入（异常被捕获并记录，不拖垮整个包）；
2. 恰好用 `@strategy` 注册 1 个策略，且 `id == 文件名(去 .py)`；
3. 元数据完整：`name`/`category`/`outputs` 非空，`inputs` 为 str 列表，`params` 为 `ParamSpec` 列表（`type ∈ {int,float,choice}`）；`requires_pool` 为 bool，`requires_data` 为 `DATA_TIERS` 子集；
4. 函数签名：首参必须为 `ctx`，其余参数名与 `ParamSpec` 一一对应；
5. **冒烟测试**：用假数据替换 `data.load_bars` 跑一次策略，确认其返回可标准化为「带 `code` 的 `Signal`」；
   🆕 假 `codes` 必须给 **3~5 只**（单只时 `Σweight` 恒 ≤ 1，测不出超额，第 6 项形同虚设）；
6. **权重合法性**：任一事件日 `Σweight ≤ 1 + 1e-6`，且所有 `weight ≥ 0`（负权重 = 做空，A 股不支持）；
7. **meta 可序列化**：对每条信号的 `meta` 做一次 `json.dumps`，失败或含 `nan/inf` 则登记失败
   ——必须在冒烟阶段拦下，不能等到回测结束落盘时才炸。

通过的文件写入 `_validated.json` 缓存，记录**文件名 + 最后修改时间 + 状态 + 元数据/错误**；
文件 `mtime` 变化则下次扫描自动完整重验，`mtime` 未变且曾通过时仅做轻量复检（跳过冒烟）。
HTTP 接口：`GET /api/strategies/validation` 看报告，`POST /api/strategies/refresh` 强制重验。

## 标准策略格式

```python
from .core.base import strategy, ParamSpec, Signal
from .core import data

@strategy(
    id="macd",                                   # 文件名即 id（新增文件即注册）
    name="MACD 金叉/死叉",
    category="趋势",
    description="DIF 上穿 DEA 买入，下穿卖出。",
    inputs=["close"],                            # 本策略实际会去拉的字段
    outputs="目标权重向量 + 因子值(meta)",
    requires_pool=False,                         # 依赖股票池历史时置 True（编排层据此预检）
    requires_data=(),                            # 按需预检档位：pool/shareholders/financial
    params=[
        ParamSpec("fast", "int", 12, min=2, max=60, label="快线 EMA"),
        ParamSpec("top_n", "int", 20, min=1, max=200, label="持仓数量"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def macd(ctx, fast: int = 12, top_n: int = 20, position: float = 1.0) -> list[Signal]:
    bars = data.load_bars(ctx.codes, ctx.start, ctx.end, fields=["close"], adjust=ctx.adjust)
    signals = []
    held: set[str] = set()                      # 🆕 必须自己维护持仓集合
    for day in rebalance_days:
        picks = rank_and_pick(day, top_n)
        held = set(picks)                       # 🆕 决定本期的完整目标组合
        w = position / len(held) if held else 0.0
        for code in sorted(held):               # 🆕 输出【全部】持仓票，不只变化的
            signals.append(Signal(
                code=code, time=day, weight=w,
                reason="DIF 上穿 DEA",
                meta={"dif": 0.0312, "dea": 0.0287, "rank": 3},
            ))
    return signals
```

> ⚠️ **`held` 不可省略。** 引擎在每个调仓日把「未出现的 code」记为 0，
> 所以少发一条 = 静默清仓。策略必须自己维护「当前持有集合」并整组重发。

### 契约细节（本版核心改动）

- **主动取数**：策略通过 `data.load_bars(codes, start, end, fields, adjust)` 拉数，返回 `{code: DataFrame}`；`fields` 仅声明本策略要用的列。
- **额外参数**：`ParamSpec(name, type, default, min, max, choices, label)`，`type ∈ {int, float, choice}`；前端据此动态生成控件；`base.run` 会用默认值填充缺失项。
- **输出**：`list[Signal]`（也容忍 `dict` / 元组 / `DataFrame`）。每条信号**必须带 `code`**。

```python
@dataclass
class Signal:
    code: str                                  # 股票代码（必填）
    time: str                                  # 事件日 YYYY-MM-DD
    weight: float = 0.0                        # 目标权重 = 占【组合净值】比例，>= 0
    reason: str = ""                           # 人读说明（进交易明细，用于归因）
    meta: dict = field(default_factory=dict)   # 机器读因子值（进交易明细，用于 IC/分层）
```

#### 修改点 ①：`action` 字段移除

旧版 `Signal.action ∈ {buy, sell}` 由策略手写，但**买卖是"变化"而非"状态"**，
策略手写变化会导致漏发 sell 就永久错仓。新契约下：

> **策略只输出非负目标权重；引擎对相邻两个调仓日的权重向量做 diff，自动派生买卖。**

| 层 | 语义 | 符号 | 谁产生 |
|---|---|---|---|
| 策略层 | 目标权重（绝对量，状态） | **恒 ≥ 0** | 策略文件 |
| 流水层 | 权重变化 delta（事件） | 正=买/加仓，**负=卖/减仓** | 引擎 `diff_trades()` |

负号**只出现在流水层**。若策略层允许负权重，引擎无法区分「卖出」与「做空」，而 A 股融券标的不全、门槛高，默认不支持。

#### 修改点 ②：`weight` 语义从「带内系数」改为「组合占比」

| | 旧 | 新 |
|---|---|---|
| 语义 | 该资金带内的建仓系数 | **占总组合净值的比例** |
| 约束 | `0..1`（带内） | `≥ 0` 且 **`Σweight ≤ 1`** |
| 分配 | `initial_capital / N` × weight | `组合净值 × weight` |
| 差额 | 无概念 | **差额即现金**（收益 0） |

🔴 **为什么必须改**：旧口径下 `N = 回测池股票数`，实测全市场 5559 只时每带仅 `100000/5559 = 17.99` 元，
平均占用资金 1721 元、**资金利用率 1.72%**，98.28% 本金全程闲置，
总收益 -0.36% 是假象（折算到动用资金约 **-25%**）。
且利用率随池子大小漂移——同一策略在 500 只池子与 5559 只池子结果**不可横向对比**，
直接违背"回测用于对比策略"的用途。新口径与池子大小彻底解耦。

> 代码依据（旧口径如何产生利用率塌陷）：
> `stats.compute` 里 `sret = w_prev * ret - turnover * commission`，再 `port = Σsret / n`（`n` = 有数据的股票数）。
> 于是组合日收益 = 各票 `w×ret` 的**均值**，某日只有 `top_n` 只有仓时，
> 收益幅度天然被压成 `top_n / n` —— 这就是 1.72% 的来源。

> **为什么不用「池子做分母」**（曾讨论后否决）：保留池子分母有两个硬伤。
> ① 跨池仍不可比：同一策略持 50 只，500 只池利用率 10%、5559 只池 0.899%，**差 11 倍**——
>    正是上面要废掉的那个漂移。② 对低 breadth 策略有系统性偏袒：
>    同为 N=5559，持 20 只的收益是 `(1/N)(20×avg)`、持 100 只的是 `(1/N)(100×avg)`，
>    per-name alpha 完全相同却差 5 倍——**测的是 breadth，不是选股能力**。
> 想要「每单位动用资金」的横向口径，用下面的 `return_per_utilized_capital`，而不是池子分母。

#### 修改点 ③：`meta` 结构化因子值（新增）🆕

- **用途**：把信号发生时点的因子值带进交易明细，供 **IC 分析 / 分层回测 / 阈值优化**。
- **与 `reason` 分工**：`reason` 给人读（调试、前端展示），`meta` 给机器算。**不要合并**——
  把因子值拼进 `reason` 字符串后无法做数值运算，且格式一改就崩。
- **取值约束**：value 必须是 `str/int/float/bool/None` 标量；`np.float64` 需 `.item()` 转换；
  `nan` / `inf` 在 `_as_signals` 归一化时**丢弃该字段并计 WARNING**（不拖垮整批）。
- **结构**：**扁平优先，最多一层嵌套**。`{"dif": 0.03, "rank": 3}` 可以，
  `{"indicators": {"macd": {...}}}` 不要——下游分组聚合会很痛。
- **空值**：用 `{}` 而非 `None`。下游 `for k, v in meta.items()` 少一层判空分支。
- **体积**：**信号侧远大于成交侧**——全市场日频调仓 × 100 只 × 700 天 ≈ **7 万条信号**，
  每条 3 字段 × 20 B ≈ 4.2 MB，是 3831 笔成交明细（+224 KB）的近 20 倍。
  `include_meta: bool = True` 开关同时作用于 `buy_meta`/`sell_meta` 与信号层，大批量任务可关闭。

#### 修改点 ④：`reason` 不再丢弃 🆕

旧链路中 `reason` 在 `signals → trades` 环节被丢掉，明细里完全没有。
新契约下 `reason` 与 `meta` **一起落进交易明细**（`buy_reason` / `sell_reason`）。

- 归一化由 `base._as_signals` 完成：`weight` 裁剪到 `≥0`、按 `(code, time)` 排序、**丢弃无 `code` 的信号并计 WARNING**、
  `meta` 清洗。
- 🔴 **`Σweight > 1 + 1e-6` 直接抛 `ValueError`，不再按比例归一化。**
  静默归一化会把"策略想满仓但算错了"变成"半仓运行"，结果不可解释且极难排查。
  报错信息须带上：超额总量、`Σweight` 实测值、贡献最大的前 5 个 `code`。
- 信号 → 权重：`base.signals_to_positions` 按 `code` 把事件日设为该权重，其余前向填充（首个事件前为空仓），
  序列对齐到该 code 自身的行情日期。
- **「调仓日」与「缺失即清零」（定稿）**：
  - `rebalance_dates = sorted({s.time for s in signals})`（全部信号日期的并集）。
  - 任一调仓日未出现的 `code`，该日权重记为 **0**。
  - **推论：策略无法表达"沉默持有"**，想继续持有就必须显式重发该票（哪怕权重与上期相同）。
  - 因此每个调仓日必须输出**完整目标组合**，这样幂等、可重放、任一天可直接读出完整持仓。
- 🆕 **保护：持仓骤降告警。** 某调仓日非零持仓数较上一调仓日下降超过 `position_drop_warn`
  （默认 50%）时记 WARNING。漏发一条信号 = 静默清仓，这个守卫能把 bug 从"结果诡异"变成"可定位告警"。

## 🆕 按策略声明的数据预检（`core/data_requirements.py`）

唯一实现是 `require_data(strategy_id, codes, start, end)`，`run_backtest` 与
`run_recommend` 共用；原 `_require_pool` 收敛为其中 `pool` 一档的兼容入口。

| 档位 | 本地落点 | 判据 | PIT |
|---|---|---|---|
| `bars` | `bars/bars_YYYY.db` | `universe.filter_available` + `backtest._prepare` | ✅ |
| `pool` | `stock_history.db::pool_members` | 与区间相交且覆盖结束日 | ✅ |
| `shareholders` | `factors.db::share_capital` + `lockup_cache` | 目标代码两表同时覆盖率 ≥ 80% | ❌ 当期快照 |
| `financial` | `state/financial_reports.db` | 库可用 + `announce_date < end` 覆盖率 ≥ 80% | ✅ |

- `@strategy(..., requires_data=("financial",))` 声明所需档位；`requires_pool=True`
  自动并入 `pool`。现有 33 套策略均无声明 → 不检查财报/股东表，照常运行。
- 任一档不达标 → 抛 `DataRequirementUnavailable`（`RuntimeError` 子类，
  经 `apiutil.guard` 转 HTTP 400 + 统一错误体），文案含具体覆盖率与可执行下一步
  （财报 `POST /api/system/financial/refresh`、锁仓 `kind=lockup` 等）。
  **禁止静默降级成空表 / 0 笔信号**。
- 逐档状态写进报告 `scope.data_requirements`（含 `coverage` / `pit` / `detail`），
  与 `scope.exclusion` 同级自证本次跑在什么数据上；`GET /api/strategies` 也返回
  `requires_data` 供前端展示。
- ⚠️ `shareholders` 两表都是**当期快照**（股本取最新 `as_of`、锁仓取最新报告期），
  且 `lockup_cache` 的 `r=0` 兜底行与真实零锁仓无法区分 → 声明该档位的策略
  必须在描述中声明前视偏差，结论仅观察级。要严格 PIT 需另建逐季快照表。

## 统计口径（`stats.py`）

> **口径 v5（2026-12-09）：显式资金 + 股数**。实现见 `strategies/core/shares_model.py`
> （记账层）与 `strategies/core/stats.py`（编排 + 指标 + 逐笔）。

- 输入：{code: 目标权重序列} + **{code: hfq 收盘价序列}** + **{code: raw OHLCV（仅权重变动过的 code）}**，均由编排层取好传入。
  - **净值与市值**用 raw close：持仓记**实际股数**、现金记**真实余额**，
    `nav = 现金 + Σ 股数 × 未复权收盘价` → 与实盘账户一致。
  - **策略信号**用 hfq close（消除除权跳空）；**除权**由 `dividends` 表显式处理
    （送转股加股 + 现金分红到账），故市值不会因除权凭空跳变。
  - **可行性判定**（涨跌停 / 停牌）必须用 **raw**：hfq 会平滑除权跳空，可能掩盖真实涨跌停。
  - **买入价与卖出价**都用 raw 的 `open`（默认档）：信号日 `s` 的目标在 `s+1` 执行，
    买入 = 卖出 = `open(s+1)` → 同一价格点 → 卖出所得当日即可用 → **严格无前视**。
  - 🆕 raw OHLCV **只对权重实际变动的 code 取**（实测全市场仅百量级），
    这是本方案不与既有内存优化冲突的关键——`run_recommend` 的 `_IdxOnly` 思路继续有效，
    不会重演 5585 只把常驻内存推到 2GB 的老问题。
    （「持仓过的票 ⊆ 权重变动过的票」：建仓本身就是一次 0→w 的变动。）
- **日线口径**：年化与夏普按 `252` 交易日/年折算（`stats.py` 中的 `252.0`），
  夏普的分母也用它做年化。因此**序列必须是日线**——这也是 `data.load_bars` 不开放
  period 的原因；若将来支持周 / 月回测，这里要改成按实际周期数/年折算。
- 次日生效：信号日 `s` 的目标权重在 `s+1` 执行；**每日再平衡到当日目标权重**
  （非调仓日也因价格漂移产生微调 → 换手与成本随之上升）。
  目标股数 = `floor(目标权重 × 开盘口径净值 ÷ 成交价 ÷ 整手) × 整手`
  （目标市值与成交价**同一基准**，不做事后修正）。
  `metrics.schema_version=5`，v3/v4（权重口径）报告**不可直接对比**。
- **现金语义**：持仓外的钱是**真实现金余额**（收益 0）。
  ⚠️ 新口径有**显式现金约束**：当日买入额 > 可用现金时**按比例削减**建仓
  （旧权重口径隐含「资金无限可用」）→ 削减次数与股数进
  `metrics.cash_capped_buys` / `cash_capped_shares` / `cash_blocked_buys`，
  并在 flags 里显式声明。
  由于 `Σweight > 1` 已在信号层抛错，`capital_utilization` 只会 ≤ 1；
  要提高利用率必须显式调 `position`，**不会被引擎自动改写**。

### 修改点 ④：资金分配模型 🔴

```
   目标市值_i(t) = 开盘口径净值(t) × weight_i(t)
   目标股数_i(t) = floor(目标市值_i(t) ÷ 成交价_i(t) ÷ 整手) × 整手
   净值(t)       = 现金(t) + Σ_i 股数_i(t) × 未复权收盘价_i(t)
```

| 项 | 说明 |
|---|---|
| 与池子大小解耦 | 500 只池子与 5559 只池子，同一 top_n 结果一致、可比 |
| 现金 | **真实余额**（买入减现金、卖出加现金、除权分红加现金），收益 0 |
| 现金约束 | 买入额 > 可用现金 → **按比例削减**（不放弃某几笔）；计数进 metrics + flags |
| `Σweight > 1` | **抛错**（校验阶段已拦，此处兜底） |
| 必报指标 | `capital_utilization` = `mean_t(持仓市值 ÷ 净值)`，**应接近 1.0，远低于 1 说明配置有问题** |
| 必报指标 | `return_per_utilized_capital` = `total_return / max(capital_utilization, 1e-9)`，**横向比策略用这个** |

### 修改点 ⑤：A 股交易约束（旧版完全缺失）🔴

> **定稿（v5）：一字板与整手都进 `equity`** —— 显式股数口径下它们都是**真实成交约束**：
> 一字涨停买不进 = 当日不建仓（该份额度当日是现金、不重分配）；跌停卖不出 =
> 继续持有、顺延到第一个能卖的日子；整手不足一手 = **余款留在现金里**（不消失）。
> 报告**必须**标注 `equity_model` 与 `schema_version`（默认档 =
> `"shares_cash_next_open_open_strict_fill_st_aware"` / `105`；更早依次是
> `"shares_cash_next_open_open_strict_fill"` / `5`、
> `"weight_next_open_close_strict_fill"` / `3`、`"weight_next_open_close_strict_fill"`+
> `sell_mode=open` 的 `/4`、`"weight_strict_fill"` / `"weight_idealized"`），
> 以便与历史报告区分。

| 约束 | 判定（用 **raw**） | 处理 | 是否进 `equity` |
|---|---|---|---|
| **整手** `lot_size=100` | 目标股数 `floor(目标市值 ÷ 成交价 ÷ 100) × 100` | 买入按整手成交；**不足一手的余款留在现金里** | ✅ |
| **涨停买不进** | `low ≥ 涨停价`，`涨停价 = round(prev_close × (1+幅度), 2)` | 当日不建仓 → 该份额度当日为现金、**不重分配给其他票** | ✅ |
| **跌停卖不出** | `high ≤ 跌停价`（与买入侧对称） | 继续持有，顺延到第一个能卖的日子 | ✅ |
| **停牌** | 当日无 bar | 当日不可交易（既不买也不卖），持仓按最后有效收盘价估值 | ✅ |
| **除权** | `dividends` 表（送转股 + 现金分红，只认「已实施」） | 股数增加 + 现金到账 → 市值不跳变 | ✅ |
| **退市** | 行情终止且不在当前代码表 | 按最后收盘价计提，标 `delisted: true` | ✅（末值仍在序列内） |
| **新股/ST** | 上市日期、ST 标识 | 上市 N 日内过滤；ST 涨跌幅单独判定 | ❌ |

> ⚠️ **涨跌停口径的唯一实现已下沉到 `core/limit_price.py`**（幅度 / 涨停价 / 一字板 /
> 炸板）：统计层（可行性判定 + 严格成交模型）与策略层（`jwzz_cross_safe` 的
> 「跳过炸板买入」）共用同一份 —— 两处各写一份就是「同一口径两个数、两边都不报错」。
> `stats._limit_pct` / `_limit_prices` / `_is_limit_up` / `_is_limit_down` 是**旧名转出**，
> 改口径请改 `core/limit_price.py`。
>
> ⚠️ **涨跌停幅度是分时段的，暂未精确实现**（见 `core/limit_price.py`）：
> ST 自 2025-04 起由 5% 改为 10%（现行口径一律按 10% 处理，跨 2025-04 的区间早期会偏松）、
> 北交所 30% 未覆盖、本地行情无 ST 标识字段（上市日期已另有真实数据源，见 `data.load_listing_dates`）。
> ⚠️ **买卖方向各判各的**：一字跌停时**买入是能成交的**（板上是卖单），一字涨停时
> **卖出是能成交的**（板上是买单）。旧写法「`high == low` 且 `|收盘涨跌幅| ≥ 幅度`」
> 买卖两侧共用绝对值涨跌幅，会把这两类**判反**。

**爆仓标记：事实与行为必须分开** 🔴（`metrics.bankrupt` / `metrics.bankrupt_truncated`）

| 字段 | 含义 | 类型 |
|---|---|---|
| `bankrupt` | **这次回测爆仓了**（阈值截断 **或** 净值真的跌到 ≤ 0，取**较早**的那个） | 事实 |
| `bankrupt_day` / `bankrupt_nav` / `bankrupt_ratio` | 爆仓那天及其净值（`bankrupt` 为 true 时有值） | 事实 |
| `bankrupt_truncated` | 是否**因阈值触发**了清仓冻结（`ruin_threshold` 非 None 且已跌破） | 行为 |
| `bankrupt_truncated_day` | 因阈值被截断的那天 | 行为 |

- ⚠️ **「标记」与「截断」不能共用一个门控**：截断是**行为**（要不要清仓冻结）→ 由
  `ruin_threshold` 控制（`None` = 不截断）；标记是**事实**（净值有没有变负）→ **必须无条件判定**。
  旧实现把检测藏在 `ruin_threshold is not None` 里 → 默认 `None`（不截断）时净值能一路
  跌到 −141 万，`bankrupt` 却仍写 `false`，与同报告的 `equity` **直接矛盾**
  （实测 YHDNS 12/7 报告：`equity` 末值 −797523，`metrics.bankrupt=false`）。
  报告读者靠这个字段判断「这份报告的绩效数字还能不能引用」—— 标记错了结论就错了。
- ⚠️ **不能只看「净值归零」**：`ruin_threshold=0.5` 这类「提前截断」会让净值冻结在 50%、
  永远不归零，只看归零会把明明被强制平仓的 run 标成 false（回归）。
  故 `bankrupt` 取「阈值截断」与「净值归零」中**较早**的那个。
- `bankrupt=false` 时**未启用截断** → 引擎**不冻结**净值，曲线继续算下去 →
  该报告的绩效数字（总收益 / 夏普 / 最大回撤）**不可用于横向对比**，仅可用于失败案例诊断。
  这条同时进 `flags`（`nav_negative: …`），不靠读者自己推。
- `metrics.schema_version` **不因本项改动而 bump**（净值曲线与全部绩效数字逐位不变，
  旧报告的绩效数字仍可比）；变的是**报告字段集合与语义** → bump 报告 `SCHEMA`（`/4`→`/5`）。
  ⚠️ 两条版本轴别混：`metrics.schema_version` 管绩效数字口径，`report.py::SCHEMA` 管报告结构。

**卖出止盈止损（v9）**：`stats.compute(sell_exit_mode=..., take_profit_enabled=..., stop_loss_enabled=..., take_profit_pct=..., stop_loss_pct=..., stopped_out_cooldown=...)`。四档仍单选；止盈/止损各有独立启用开关（默认两侧都开，旧请求只传档位时行为不变）。

| 档位 | 语义 | 强平成交价 | `metrics.schema_version`（默认买/卖组合，两侧都开） |
|---|---|---|---|
| `off` | 不启用；旧路径逐位不变，忽略开关与阈值 | — | 105-108 |
| `on` | 执行日触发 → 当日强平 | **触发价**（阈值价） | 157 |
| `t0_next` | 执行日触发 → 下一执行日强平 | 动作日的 sell_mode | 110 |
| `t0_ignore` | 执行日触发 → 只统计、不改仓位 | — | 111 |

- **独立开关**：关闭的一侧不判触发、不进命中统计，其阈值非法也不校验；只校验
  启用侧阈值（有限且 >0）。两侧都关时非 off 档不产生任何强制卖出（净值与 off
  一致），但仍独立标版本并落 `flags.sell_exit_no_side`，用于区分「勾了档位但两侧
  都关」与「直接关闭」。`off` 档忽略两个开关，按未启用记录。
- **触发口径**：执行日**未复权 high/low** 对当前持仓成本均价：
  `high ≥ cost×(1+tp)` 止盈、`low ≤ cost×(1−sl)` 止损。阈值为归一化小数
  （路由层把页面百分数 /100）。日线无盘中先后 → 同日双触按**止损优先**；
  有持仓但 high/low 缺失 → 计「判不出来」，不当没触发。
- **成交价 = 触发价**（`on` 档）：止盈 `cost×(1+tp)`、止损 `cost×(1−sl)`
  —— 触发的瞬间能成交的就是这个价（限价止盈单 / 止损市价单的成交价），
  且它**必然落在当日 [low, high] 内**（触发条件本身保证）→ 不是臆造的价格。
  实现：`stats.compute` 触发时算出触发价 → 强平那笔的 `px` 用它，
  **不再用 `sell_px`（sell_mode 的开盘/收盘价）**。
  `t0_next` 的成交在**下一执行日** → 那一刻只能按当日 `sell_mode` 取
  （拿前一天的触发价去成交不成立）→ 触发价只作**留痕**（写进逐笔 `sell_meta`）。
  口径来源唯一实现：`stats.sell_exit_fill_source(mode)` →
  `trigger` / `sell_mode` / `none`，报告与 scope 都用它自证。
- **成本基准**：唯一实现在 `shares_model.Ledger.cost_basis`，与累计额 `bought`
  分开：买入累加（不含费用/滑点，保持 raw 价量纲）、卖出按比例扣减、
  现金分红等额扣减、送转股不改总额（股数增加 → 每股成本自然下降）。
- **执行方式**：命中只把该票 `target[j]=0` → 复用既有卖出通道（整手 / 一字跌停
  顺延 / 成本 / 逐笔 / `sell_reason` 全部一致），**不新建卖出路径**；
  唯一差别是 `on` 档那笔的**成交价**用触发价（其余卖出仍按 `sell_mode`）。
  卖出所得当日仍按原再平衡投给其他票（不冻结资金、不抑制买回）。
  `stopped_out_cooldown` 仅占位：落盘报告自证，
  `sell_exit.cooldown_implemented=false`，true/false 净值完全相同。
- **版本**：`EXECUTION_PROFILES` 扩成四元组 `(buy_mode, sell_mode, sell_exit_mode,
  sell_exit_sides)`，侧 key 由 `resolve_sell_exit_sides()` 唯一生成：默认组合
  t0_next / t0_ignore 为 110/111（仅止盈 122/123、仅止损 125/126、两侧都关 128/129），
  **`on` 族为 157-160**（默认组合 157，仅止盈 169、仅止损 172、两侧都关 175）。
  ⚠️ 2026-12-16：涨跌停幅度改 point-in-time ST 口径 → **全部模型 = 旧号 + 100**
  （off 105-108；旧编号 5-96 **作废且不复用**）→ 旧报告与新报告不可直接对比。
  `t0_ignore` 不改变成交但按四档单选独立标记。报告 `SCHEMA` `/6`→`/7`→`/8`→`/9`
  只因字段集合增加；旧报告无 `sell_exit_mode` 字段 = off，无侧开关字段则按
  当时两侧都启用解释，无成交价来源字段则按当时口径（`sell_mode`）解释。
- **已知近似**：执行日 high/low 判触发 → 日线分不出盘中先后，「按阈值价足额成交」
  仍是**已知近似**（不模拟跳空与滑点不足）→ flags 必须显式声明。
  策略自己卖出的那部分仍按 `sell_mode` 定价：`sell_mode=open` 按开盘价成交
  偏乐观，`sell_mode=close` 偏悲观 → 两档都要靠对照实验判断。

**涨跌停幅度口径（v10）**：`core/limit_price.py` 的幅度按 **(板块, 交易日, 是否风险警示)** 判定。

- **规则**：主板非风险警示 10%；**主板风险警示股（ST/*ST）在 2026-07-06 之前 ±5%**
  （沪深北交易所《交易规则（2026年修订）》：2026-04-24 发布、**2026-07-06 施行**，
  主板风险警示股 5% → 10%；创业板/科创板 20%（含 ST）、北交所 30% 未覆盖）；
- **ST 状态**：point-in-time 区间表（唯一实现在 `core/st_intervals.py`；数据源 =
  数据目录 `state/st_intervals.json`）→ 同一只票戴帽前 10%、戴帽期间 5%、摘帽后 10%，
  **逐日**取当日幅度（`limit_pct_series`）；
- **落点**：`stats.compute` 的一字板掩码（买不进 / 卖不出）、逐笔可行性归因、
  涨停开盘应对三档、涨停触发买入诊断档、策略层「跳过炸板买入」—— 全部走同一份；
- **版本**：口径变了 → 净值可能变 → **全部执行模型换新编号 = 旧号 + 100**
  （旧编号作废不复用）→ **旧报告与新报告不可直接对比**；报告落
  `scope.limit_st_aware` / `metrics.limit_st_aware` 自证；
- **是物理约束，不是用户选项**：涨停买不进、跌停卖不出由交易所规则决定 →
  不给「用哪种口径」的开关。老口径一律按 10% → 历史 ST 的一字跌停漏拦 →
  按开盘价成交 → 收益偏乐观（这正是本项要修的）。

**可行性汇总指标**（必报，与 `equity` 并列）：

```
tradable_ratio      = 可成交笔数 / 总成交笔数
blocked_limit_up / blocked_limit_down / blocked_suspended   = 各自笔数（明细口径）
fill_blocked.buy_blocked / fill_blocked.sell_deferred
                    = 因一字板**根本没发生成交**的次数
                      （买不进的建仓没进 trades 明细，故单独统计）
build_failures.items[]  = **建仓失败逐条明细**（与上面的 buy_blocked 同源）：
                    {code, name, date(执行日=信号日的隔日), signal_date, reason}
                    count = 总次数；shown / dropped = 截断标注（上限 2000）
                    —— 引擎层面这些建仓没成交，所以**不在 trades 里**（那里一行 = 一次买卖）；
                       展示层把它们**逐条列进成交明细表**：收益 0、备注「买不进」，
                       与成交行一起按买入日期倒序排（不另开一张全是失败的表）
sell_deferrals.items[] = **清仓延后逐条明细**（与 sell_deferred 同源，但按「一次延后」记，
                    不是按「被挡的每一天」记）：
                    {code, name, planned_date(计划清仓日), date(实际卖出日=开板那天),
                     price(卖出价=实际卖出日的收盘价), deferred_days(被挡天数),
                     status(sold / cancelled), reason}
                    status=cancelled = 延后期间策略又改主意继续持有 → 那笔没卖成
                    —— 展示层：这些延后**是成交了的**（只是晚了几天），所以不另开表，
                       而是把「延后 N 天（计划清仓 YYYY-MM-DD）」写进成交明细那一行的
                       备注列（按 代码|实际卖出日 对应；cancelled 没有对应成交行，
                       直接略过）
                    ⚠️ 卖出价是**开板那天的开盘价**（默认档卖出按执行日开盘价成交），
                       不是跌停价；而日线数据取不到"开板后第一个能成交的价"；
                       代价是开盘冲高时偏保守（卖在开盘比收盘低）
limit_open              = 「涨停开盘应对」三档的**命中统计**（顶层字段，与 metrics 并列）：
                    {policy(keep/cancel/reseal),
                     canceled_builds(因撤单而没发生的建仓次数),
                     canceled_weight(这些建仓涉及的目标权重合计)}
                    —— 撤单是**策略主动放弃**，与 fill_blocked.buy_blocked
                       （**一字板物理买不进**）分开归因；逐条明细并进上面的
                       build_failures，reason = limit_up（买不进）/ limit_open_cancel（撤单），
                       展示层备注分别写「买不进」/「涨停开盘撤单」
```

⚠️ **实测提示**：整手约束下，10 万本金 + top_n=100（每只 1000 元，买 1 手需股价 ≤10 元）
**可成交率仅 38.9%**（实际成交价中位 13.08 元）。10 万本金建议 **top_n ≤ 30**（可成交率 85%）。
该数字是**可行性体检**，不是净值影响——净值侧不受整手约束。

**幸存者偏差（定稿）** 🆕：新增 `universe_mode`，三档：

| 模式 | 口径 | 说明 |
|---|---|---|
| `interval_data`（默认） | `universe = {code : 在 [start,end] 内有 ≥ universe.MIN_BARS 根行情}` | 含已退市但行情仍在库的票；仍不含"从未下载过"的票 |
| `pool_snapshot` | 用 `pool_members` 的**时点**成分 | 最严格，`requires_pool=True` 的策略必须用这档 |
| `index_constituent` | 历史指数成分股（中证全指等） | 最严格，**待接入**，见待办 |

🔴 **强制告警**：`interval_data` / `index_constituent` 模式下，报告的 `scope.warnings`
**必须**含一条幸存者偏差声明（写明模式、纳入只数、是否含退市票）。
**任何模式都不允许静默**——偏差存在是事实，藏起来才是问题。

### 修改点 ⑥：交易成本分层 🔴

> **定稿：按"能否用 `Δw × NAV` 精确表达"分层，而不是按"重要不重要"分层。**

| 项 | 参数 | 默认 | 能否用权重表达 | 归属 |
|---|---|---|---|---|
| 佣金 | `commission` | 0.0003 双边 | ✅ `notional × rate` | **进 `equity`** |
| **印花税** | `stamp_duty` | 0.001 卖出单边 | ✅ `sell_notional × rate` | **进 `equity`** |
| **滑点** | `slippage` | 0.0005 双边 | ✅ `notional × rate` | **进 `equity`** |
| **最低佣金** | `min_commission` | 5.0 元/笔 | ✅ `max(notional×rate, 5.0)` | **进 `equity`** |
| 整手 / 停牌 | `lot_size` 等 | — | ❌ 需股数与价格粒度 | **只进明细** |
| 一字板买不进 / 跌停卖不出 | — | — | ✅ 权重置 0 / 清零延后 | **进 `equity`** |

```
# 权重口径下逐笔、逐侧计算（t 时刻净值 NAV_t，Δw = w_t − w_{t-1}）
buy_notional  = NAV_t × max(Δw_i, 0)
sell_notional = NAV_t × max(-Δw_i, 0)
cost_t = Σ_i [ (buy_notional_i + sell_notional_i) × (commission + slippage)
             + sell_notional_i × stamp_duty
             + (buy_notional_i>0 ? max(buy_notional_i×commission, min_commission) : 0)
             + (sell_notional_i>0 ? max(sell_notional_i×commission, min_commission) : 0) ]
```

最低佣金**不需要股数**（`notional` 已含金额），因此可以留在净值里——
这一点很关键，否则修改点⑥的成本模型会整体退化成"只影响明细的摆设"。

**同口径要求**：trade 级的 `pnl` / `win_rate_trade` / `profit_factor` / `expectancy_pct`
必须与 `equity` **同口径**（权重口径、含上述比例成本），否则明细里 N 笔盈亏加总与
`total_return` 对不上，报告无法自证。整手可行性另成一组指标，不混进这批口径。

研究对比可用 `min_commission=0` 保持纯净，但报告须标注 `mode: research`。

### 修改点 ⑦：指标口径拆分与边界 🆕

| 指标 | 旧 | 新 |
|---|---|---|
| 胜率 | 单字段 `win_rate`（实为**日胜率** 53.86%，被误当交易胜率） | `win_rate_daily` 与 `win_rate_trade` **分开输出** |
| 盈亏比 | 无 | `profit_factor`（金额口径，**必看**） |
| 单笔期望 | 无 | `expectancy_pct` |
| 交易次数 | 含 0 股幽灵单、未平仓 | `weight_change_count`（权重变动次数）/ `num_trades_eff`（实际成交且已平仓） |
| 持仓数 | `num_stocks`（回测池大小，误导） | `avg_positions` / `max_positions` |
| 换手 | 无 | `turnover_annual`、`avg_holding_days` |
| 资金利用 | 无 | `capital_utilization`、`return_per_utilized_capital` |
| 基准 | 常为 `null` | 默认**等权全池买入持有**，可选指数 → `alpha`/`beta`/`IR`/`tracking_error` |

**指标定义（定稿）**：

```python
closed_eff = [t for t in trades if t.shares > 0 and t.sell_date and t.pnl is not None]
win_rate_trade   = mean(t.pnl > 0) over closed_eff
profit_factor    = Σ(pnl>0) / |Σ(pnl<0)|
turnover_annual  = 252 × mean_t( Σ_i |Δw_i(t)| )                  # 倍/年
expectancy_pct   = mean(t.pnl) / mean(t.buy_notional)             # 单笔期望收益率
avg_holding_days = mean(t.holding_days) over closed_eff          # 笔数加权
capital_utilization = mean_t( Σ_i w_i(t) )
```

**边界与空值约定（定稿）** 🔴 —— 一律返回 `None`，**绝不返回 `0` 或 `inf`**：

| 情形 | 返回 |
|---|---|
| `closed_eff` 为空 | `win_rate_trade` / `profit_factor` / `expectancy_pct` / `avg_holding_days` = `None` |
| `profit_factor` 分母为 0（全胜） | `None` + `flags += ["no_losing_trades"]` |
| `profit_factor` 分子为 0（全亏） | `None` + `flags += ["no_winning_trades"]` |
| `capital_utilization == 0` | `return_per_utilized_capital` = `None` |
| 基准不可用 | `alpha`/`beta`/`IR`/`tracking_error` = `None` + `flags += ["benchmark_unavailable"]` |

> `json.dumps(float("inf"))` 会产出 `Infinity`，**不是合法 JSON**，前端 `JSON.parse` 直接抛异常。
> 这是把 `inf` 排除在外的硬理由。

⚠️ **笔数盈亏比与金额盈亏比会背离**（实测 1.192 vs 0.944），说明亏损单平均持仓金额更大。
**只看笔数会误判为正期望，必须同时看 `profit_factor`。**

**老指标去留（定稿）** 🔴：**不保留 `win_rate` / `num_stocks` 的兼容别名**。
三者（`stats.py`、`report.py`、`launcher/StrategyPage.cs`）在同一提交内改完；
留兼容层只是把一次性的同步成本换成长期技术债。`metrics` 增加
`schema_version: 2`，报告落盘时据此标注口径版本。

**基准口径（定稿）** 🆕：

- **默认基准 = 等权全池买入持有**：`r_t = (1/N) × Σ_i ret_i(t)`。
  零数据依赖（直接复用已有 close）、永远可得、且与策略**同池**——
  排除了「池子选得不一样」这个干扰项，比挂中证1000 更适合横向对比。
- 若本地有指数行情（000852 / 000905 / 000300），**额外**输出对指数的
  `alpha` / `beta` / `IR` / `tracking_error`。
- 两者都取不到时：按上表返回 `None` + `benchmark_unavailable` flag，
  🔴 **不允许静默**。

#### 修改点 ⑧：逐票跳过必须登记（`data.record_skip`）🔴

策略逐票计算时，若某只票因**数据不可得**（筹码矩阵取不到、历史不足、缺流通股本等）
被跳过，**必须**登记原因：

```python
try:
    res = chip_formulas.compute_matrix(code, formula_id="tri_decay", ...)
except Exception as exc:
    data.record_skip(code, f"筹码矩阵不可得（{type(exc).__name__}: {exc}）")
    continue
```

编排层（`backtest._collect_skips`）把这些记录收进报告的 `data_errors`（逐票），
并在 `scope.warnings` 首位给一条**汇总**（跳过了多少只）。

⚠️ **不允许静默 `continue`**：静默跳过会让「参与统计 N 只」变成假话 ——
读者看不到「另有 M 只没参与」，于是「同一区间不同时间跑出完全不同的结果」
既解释不了、也发现不了。

> 实测事故：筹码矩阵缓存的增量判定曾把「缓存已是最新」误判成「数据推进了」，
> 增量取不到新 K 线就抛「行情数据不足」，而策略用 `except Exception: continue`
> 把它**静默**吞掉 → 绝大多数票被跳过 → KL 入池策略只交易到 **9 只**票，
> 且三次运行的交易标的全不一样。修好判定后同一区间跑出稳定的全池结果。

## 交易明细日志 🆕

`trades` 数组需支持**交易级归因**，单条结构：

```json
{
  "code": "000004", "name": "...",
  "buy_date": "2023-11-06", "buy_price": 16.73, "shares": 600,
  "buy_notional": 10038.0,
  "buy_reason": "DIF 上穿 DEA",
  "buy_meta":  {"dif": 0.0312, "dea": 0.0287, "rank": 3},
  "sell_date": "2023-11-13", "sell_price": 19.52, "sell_notional": 11712.0,
  "sell_reason": "跌出前20",
  "sell_meta": {"dif": 0.0244, "dea": 0.0301, "rank": 47},
  "ret": 0.1668, "pnl": 1674.0, "holding_days": 5, "open": false,
  "cost": 14.2,
  "feasible": true, "blocked_by": null, "delisted": false
}
```

要点：

- **买卖两端都要带 `meta`** 🆕：买入值算「因子 → 后续收益」（IC），
  **卖出值同样重要**——两者相减才是因子变化量，才能回答"是因为因子发散才卖、还是被别的票挤出去的"。
- `reason` 与 `meta` 并存，前者人读、后者机器读。
- ⚠️ **理由的归属日 = 信号日，不是执行日**（`common[t-1]`，`t` 为执行日）🔴
  归因索引 `_TRADE_REASONS` 由 `base.signal_meta_index` 建立，**键是信号发出日**；
  而 `stats.compute` 已把目标权重整体右移一格（`W[t] = W_sig[t-1]`），
  即**信号日 t-1 的权重在执行日 t 生效**。故查表必须用 `common[t-1]`。
  旧实现按执行日 `common[t]` 查 → **整体错位一天**：拿到的其实是**次日**才执行的那个
  信号的理由。实测 YHDNS 12/7 报告 51390 笔成交中，7540 笔「买入」挂着
  "跌出目标组合"、3622 笔「卖出」挂着"上穿阈值" —— 买入卖出理由互串，
  正是这个错位的产物。口径须与 `base.diff_trades` 一致（那边按信号日查），
  否则同一笔在两处显示不同理由。
  查不到时（调仓日未输出该票）落到 `_SELL_BY_ABSENCE` 兜底文案。
- **未平仓交易需 mark-to-market** 🆕：期末按最后收盘价虚拟平仓并标记 `"open": true`。
  ⚠️ 注意口径：`win_rate_trade` / `profit_factor` 只统计 `closed_eff`（**已平仓**），
  这部分浮盈浮亏**不进这两个指标**——此口径须写进报告。
- **可行性字段**（`feasible` / `blocked_by` / `delisted`）与 `pnl` **口径不同**：
  `pnl` 是权重口径的理想值，`feasible=false` 的那些笔**不改变净值**。
  报告里两组数必须分区展示，避免被读成"实际能赚到的钱"。
- `per_stock` **双向截断**：旧版只给 `total_return` 降序头部 500 条（共 5559），
  看不到亏损端，归因做不了；改为 top N + bottom N 各取。
- `data_errors` 与 `scope.skipped` 内容重复，去重。

### 逐笔明细的下发口径（页面「成交明细」表）🆕

页面上的成交明细表**一行 = 一次完整交易**（买入 → 卖出），与指标卡「交易次数」
（`num_trades_eff`）**同口径**。以前那张表一行 = 一只标的（`per_stock` 汇总），
用户会把「一只票」当成「一笔买入」——组合策略同一天买好几只、其中多数是同一只票的
再次买入，于是「每天只买一只」成了长期误读（实测 JWZZ 3 年日均买 4.78 笔）。

返回体新增三个字段（`run_backtest`）：

| 字段 | 含义 |
|---|---|
| `trades` | 逐笔明细（**内联下发**，不再是「点行展开再按票去拉」） |
| `trades_total` | **真实总笔数**（截断前的全部成交笔数） |
| `trades_truncated` | 因上限被丢掉的笔数 |

**为什么有上限、为什么必须标注**：全市场一次回测 15 万+ 笔，随响应下发是 24 MB
JSON、解析要 10 秒；页面端实测 `DataGridView` 填 2 万行要 **4.3 秒**（UI 线程卡住）。
故页面只带**最近** `stats.MAX_TRADES_RESPONSE`（5000）笔，**按买入日期倒序**取 ——
按 `(code, buy_date)` 截前 N 笔等于只留下代码靠前的票，用户想看的近期交易反而看不到。
截断**必须**伴随 `trades_total` / `trades_truncated` 一起下发并在页面写明，
否则等于静默改数据（看表的人会以为「这就是全部成交」）。

两个上限各司其职（别当成两处口径）：

| 位置 | 上限 | 顺序 | 谁看 |
|---|---|---|---|
| 响应内联（页面表格） | 5000 笔（`stats.MAX_TRADES_RESPONSE`） | 买入日期倒序 | 页面上「最近发生了什么」 |
| 报告落盘（`report.py`） | 20000 笔（`report.MAX_TRADES`） | `(code, buy_date)` | 报告文件里的完整逐笔 |

落盘报告的逐笔取 `backtest.last_trades()`（**全量**），**不**用响应里那份已截断的
`payload["trades"]` —— 否则报告会平白少一大截明细。报告的 `trades_total` 用回测给出的
真实值，`trades_truncated` = 总笔数 − 实际落盘笔数（两种取数路径下都成立）。

`GET /api/strategies/backtest/trades?rid=&code=`（按 result_id 拉单票明细）与
`backtest.trades_for()` / `stats.trades_for_code()` **已删除**：页面的「成交明细」表
一行就是一笔成交，逐笔随结果体下发，不再有「点主行展开 → 按需拉 → 1588 次请求」
那条链路，`result_id` 这个句柄也随之取消（回测结果体不再返回 `result_id`）。

## 改动波及面 🔴

资金口径与指标改名会外溢到框架之外，以下位置**必须同一次提交内改完**，
否则报告/页面静默变空：

| 位置 | 现状 | 需要做什么 |
|---|---|---|
| `strategies/core/stats.py` | `port = Σsret / n`；`metrics.win_rate` / `num_stocks`；`trade_detail` / `all_trades_detail` 带 `band` 参数 | 改为组合权重口径；删除全部 `band`；新增 ⑦ 指标组与边界约定；`schema_version: 2` |
| `strategies/core/backtest.py` | `run_backtest` 与 `run_recommend` **各一处** `band = initial_capital / len(usable)`，并透传给 `all_trades_detail`；`run_recommend` 返回体含 `band` 字段、`amount = band * cur` | 删除 `band`；改 `amount = target_capital × w`；返回体 `band` 字段删除、改为 `target_capital` |
| `strategies/core/backtest.py` | `_prepare` 只取 `fields=["close"]`；`run_recommend` 用 `_IdxOnly` 省内存 | 新增 `universe_mode` 与 `load_bars_raw_for(changed_codes)`，**保持 `_IdxOnly` 思路不变** |
| `strategies/report.py` | 摘要读 `metrics.win_rate`；`per_stock` 只留前 500 | 改读新指标名；`per_stock` 双向截断；写入 `scope.warnings` |
| `launcher/StrategyPage.cs` | 13 处引用指标 / 资金字段 | 逐处对齐新字段名与金额口径 |
| `strategies_routes.py` | 入参含 `commission` / `initial_capital` / `benchmark` | 新增 `stamp_duty` / `slippage` / `min_commission` / `lot_size` / `universe_mode` 入参 |
| `strategies/macd.py` / `scr90.py` / `rps_score.py` | 逐票独立发信号，`weight=1.0` | **全部重写为组合式**：维护 `held` 集合、每调仓日全量重发（见下节） |

> ⚠️ **三个现存策略必须全部重写，这不是可选项。**
> 「缺失即清零」+「`Σweight>1` 抛错」叠加后，逐票独立发信号的策略会自我摧毁：
> macd 在 D1 只有 A 金叉 → 发 A，Σw=1 → **100% 砸进 A**；
> D2 只有 B 金叉 → 发 B，A 缺失记 0 → **清掉 A，100% 砸进 B**。
> 每个发信号日就是一次全组合对倒。组合再平衡的语义本身没错（不在目标组合里就该卖），
> 但策略必须自己维护 `held` 并整组重发。

## 新增一个策略
1. 在 `strategies/` 下新建 `<id>.py`（**文件名即 id**）；
2. 用 `@strategy(...)` 声明 `inputs` / `params` / `outputs` / `requires_pool`；
   函数签名首参为 `ctx: StrategyContext`，其余为各 `ParamSpec` 同名参数：`def f(ctx, p1=.., p2=..) -> list[Signal]`；
3. 函数体内用 `data.load_bars(ctx.codes, fields=inputs)` 主动拉取所需字段，逐标的计算；
   **逐票跳过时必须 `data.record_skip(code, 原因)`**（见「修改点 ⑧」——静默跳过会让报告口径失真）；
4. **自己维护 `held` 持仓集合**，每个调仓日输出**完整目标组合**
   （`weight ≥ 0`、`Σweight ≤ 1`），并附 `reason` / `meta`；
5. 保存即生效（包加载时自动扫描注册，无需改任何其它文件）；
6. 前端「策略选择与编辑」页会自动出现该策略及其参数表单。

## 🆕 JWZZ 面板：状态机只有一份（`formulas/jwzz.jwzz_panel`）

多个 JWZZ 策略（`jwzz_cross` 取前 N / `jwzz_cross_all` 全量 /
`jwzz_hold` 持有到下穿 / `jwzz_htop` 强势区买入+破位清仓）
共用同一份「穿越判定 + 状态机 + 停牌沿用 + 统一交易日轴对齐」。
⚠️ 它们以前**各抄了一份逐字相同的代码** —— 改一处漏两处 = 同一口径两个数、
两边都不报错。现已下沉到中立内核包 `formulas/jwzz.py`：

```python
panel = jwzz_panel(bars, period=13, threshold=95.0, smooth_period=0)
panel.bull   # C×T 当日是否强势（停牌沿用上一有值；开头从空仓起步）
panel.val    # C×T 偏离度值（停牌沿用上一有值）
panel.up     # C×T 当日是否发生「上穿阈值」严格穿越（前值可用且 ≤ 阈值、当日 > 阈值）
panel.dn     # C×T 当日是否发生「下穿阈值」严格穿越（前值 > 阈值、当日 ≤ 阈值）
panel.bar    # C×T 当日是否有行情（停牌为 False → 不能占掉一次买入名额）
```

⚠️ `bull` 是**状态**、`up` / `dn` 是**事件**：「上穿」必须用 `up`，
不能用 `bull`（那样等于「JWZZ > 阈值就买」，不是穿越事件）。

⚠️ **严格穿越、首值不算上穿**（v2 口径，全部 JWZZ 策略统一）：
`up` 要求**前值可用且 ≤ 阈值**，序列开头从空仓起步，必须等一次真正的
「弱势→强势」穿越才建仓。首值即强势不算上穿 —— 否则低阈值（如 -150）
下回测首日会把全池「首值即强势」一次性买满，10 万被摊薄到连一手都买不起。
⚠️ 该口径变更已 bump 全部 JWZZ 策略 `version`，旧报告与新报告不可直接对比。

`jwzz_cross_all` 用 `up` 买 / `dn` 卖 + `bar` 过滤（v2 起，v1 误用 `bull`；v3 起严格穿越）；
`jwzz_hold` 用 `dn` 卖 + `bar` 过滤买入（卖出只看下穿、停牌的票买不进来）；
`jwzz_cross` 用 `bull` + `val`（每日横截面取前 N，本就不是事件驱动）。

> ⚠️ **统一轴是各标的交易日的并集**：某票停牌的那天，若没有别的票在那天交易，
> 那天就不在轴上 —— 单票场景下按位置断言会错位（要按日期定位，或补一只全勤票）。

## 🆕 ST/*ST 买入候选前置过滤（`strategies/core/st_filter.py`）

当回测范围勾选 `st` / `star_st` 且 `st_build_mode=block` 时，ST 动态剔除属于
**选股口径**，不是成交失败：

* 策略在生成目标权重、排名/截断**之前**调用 `st_buy_mask()` +
  `filter_buy_rows()` / `filter_buy_codes()` 过滤买入候选；
* 因此 ST 票不进成交表，也不生成 `build_failures`，排序策略由下一名自然补位；
* 已持有票不因戴帽被前置过滤强制卖出；卖出仍按策略卖信号 + 当日 ST 幅度处理；
* `st_build_mode=half` 是实验档，不做前置过滤，仍在成交层把戴帽票建仓减半；
* 判定按**执行日**（信号日 t 的下一交易日）取 point-in-time ST 状态，唯一实现仍为
  `core/st_intervals.st_day_types`；
* 报告 `st_dynamic` 记录 `mode=prefilter` / `prefiltered_candidates` / `codes`，
  与旧 `/11` 的成交层 `skipped_builds` 不可直接对比。

## 🆕 各策略的详细口径 → 看策略文件自身的 docstring

**本文不复制每个策略的规则细节**：同一份口径写两处 = 改一处漏一处、
两边都不报错。每个策略的**买入/卖出/仓位/边界/归因**逐条写死在
`strategies/<id>.py` 的模块 docstring（权威），改策略连文档一起改：

| 策略 | 详细口径位置 |
|---|---|
| `jwzz_cross` / `jwzz_cross_all` / `jwzz_hold` | 各自 `strategies/<id>.py` 顶部 |
| `jwzz_htop`（强势区买入 / 下穿或破 HTOP 清仓） | `strategies/jwzz_htop.py` |
| `jwzz_cross_safe`（跳过炸板买入） | `strategies/jwzz_cross_safe.py` |
| `jwzz_cross_timing`（大盘状态择时） | `strategies/jwzz_cross_timing.py` |
| `jwzz_limit_pre`（隔日涨停预判：用次日涨停价算偏离度并排序） | `strategies/jwzz_limit_pre.py` |

### 「隔日涨停预判」的口径要点（`jwzz_limit_pre`）

> 🔴 **状态：已知负期望，仅作对照基线 —— 不是候选策略（2026-12-09 用户确认）**。
> 回测结论：7 组参数/口径组合**全部负收益**（4 组破产），主因是**持有期段收益为负**
> （卖出价全程中位 −4.04%），不是执行口径、不是板块溢价。
> → **不调参、不补跑、不上线**。详见 `docs/archive/jwzz-limit-pre-analysis-2026-12-08.md`
> （状态 FAIL；该结论走 v3 收盘卖路径，不受卖出价公式缺陷影响，仍然有效）。

**信号（信号日 t 收盘当场可算，无前视）**：

```
成本线   X3(t) = 0.01 × EMA(amount, p)(t) / EMA(volume, p)(t)   ← 只用 t 及之前
次日涨停价 UP(t+1) ≈ close(t) × (1 + 幅度(code))                  ← t 收盘即可知
预测JWZZ(t→t+1) = (UP(t+1) − X3(t)) / X3(t) × 1000
```

- **为什么可执行**：交易所涨停价 = round(昨收×(1+幅度), 2)，昨收 = t 日收盘 →
  t 日收盘后就知道 t+1 的涨停价；成本线是 EMA 递推、截止 t 日 → **无未来信息**。
- **成交**：t 日收盘挂涨停价条件单 → t+1 盘中触及涨停价即成交
  （引擎 `buy_mode=limit_trigger` + `core/limit_price.limit_trigger_buy`；
  一字板买不进、日线分不出触板时刻 → 偏乐观）。
- **排序被板块污染**（已知局限）：20% 涨停的双创天生比 10% 主板多 100‰
  → 预测值偏向双创；要消除需按幅度归一化。
- **阈值在此口径下恒真**（涨停溢价本身值 100~200‰）→ **不设 threshold 参数**，
  筛选完全靠排序。
- 卖出按**预测**排名掉出前 N（与 `jwzz_cross` 结构对称，买卖同一套口径）；
  `meta` 同时带 `pred_jwzz` / `actual_jwzz` / `rank`，报告里可看「预判准不准」。

本文只保留**跨策略共享的内核与框架口径**（`formulas/jwzz.py` 面板、
`formulas/market.py` 大盘状态、涨跌停 `core/limit_price.py`、股票池层、统计引擎等）。

## 「大盘状态」口径为什么住在 `formulas/market.py`

这套口径被**两处**用到：① 统计层的默认基准（等权全池买入持有）② 择时策略的市场状态。
两处各写一份 → 同一口径两个数、两边都不报错。故下沉到中立内核包 `formulas/`
（依赖方向恒为「指标 → formulas ← 策略」）：

| 函数 | 作用 |
|---|---|
| `equal_weight_returns(R)` | 等权组合日收益（逐日对全成分取算术平均，NaN 按 0 计入）—— `stats.py` 的默认基准用它 |
| `pool_index_from_closes(closes)` | 由收盘价矩阵算等权池指数的日收益（先 pct_change → 归零 → 再平均，顺序不能换） |
| `pool_index_series(closes)` | 等权池指数的净值曲线 |
| `trend_state(close, period, lag=1)` | **无前视**趋势判定（`lag=0` 只用于事后画图，驱动仓位就是前视） |
| `align_to_days(series, days)` | 对齐到交易日轴（在「原序列 ∪ 目标轴」的并集上先 ffill，否则序列开头会变成一串 NaN） |

## 🆕 指数取数通道（`strategies/core/data.py`）

策略包内的指数取数只有一个出口，与个股行情分开：

| 函数 | 作用 |
|---|---|
| `load_index(code, start, end, fields)` | 读某条指数的日 K（独立表 `index_bars`），返回 `DataFrame[日期]`；取不到返回 `None`（**调用方必须显式报错**） |
| `index_codes()` | 本地已落盘的指数代码 |
| `load_benchmark(code, start, end)` | **基准收盘序列**：先查指数库、再查个股库 —— 回测的 `benchmark` 参数既可填指数代码也可填个股代码，路由收敛在数据层一处 |

⚠️ 指数**不在** `list_universe_codes()` 里（它只查个股日 K 表）→ 指数永远不会进回测池。

## HTTP 接口（`strategies_routes.py`，前缀 `/api/strategies`）
- `GET  ""` 策略清单（含 `inputs/outputs/params/requires_pool`）
- `GET  /codes` 本地已下载股票代码（按 `universe_mode` 过滤）
- `GET  /universe/summary` 回测范围预览。查询参数 `exclude`（**重复参数**形式
  `?exclude=a&exclude=b`）、`start`、`end`；返回 `base_count` / `filtered_count` /
  `excluded_count` / **`dropped`（每项剔除只数）** / `as_of` / `forward_looking` /
  **`available_count`（可注入只数）** / **`skipped_insufficient`（区间内行情不足剔除只数）** /
  **`window`（实际取数区间）** / `note`（口径说明，含前视偏差声明与可注入结论）。
  ⚠️ 必须与实跑用**同一个 spec**（含 `start`/`end`）——否则两边各算各的，
  界面显示与实跑不一致（曾经界面显示「剔除后 = 基池」而实跑剔掉一千多只）。
  ⚠️ `available_count` 就是实跑参与统计的只数：注入判定与取数区间口径都在
  `universe`（`filter_available` / `resolve_window`），预览与实跑用的是同一份实现。
- `POST /backtest` 运行回测；`use_all=True` 且超过上限（800）时抽样并回传 `scope.sampled`

  🆕 **抽样必须可复现**：旧版"自动随机抽样"导致同一请求两次结果不同。
  改为**规则化抽样**（按成交额/市值取头部）或固定 `seed`，并在 `scope` 回传抽样方式与 seed。

## 🆕 单股仓位上限（回测范围级设置）

「回测范围」页新增两个输入框：**单股仓位上限（% 占组合净值）** 与 **单股金额上限（元）**。
留空 = **不限** = 完全按策略自己给的仓位执行（此时行为与加这个功能之前**逐位一致**）。

| 项 | 口径 |
|---|---|
| 语义 | **上限**：策略给出的目标权重逐票取 `min(权重, 上限)` —— **只压低、绝不抬高** |
| 两个入口 | 取**更严**的那个；金额按**初始资金**折算成占比（`金额 / 初始资金`） |
| 落在哪一层 | `stats.compute` 构造**权重矩阵**时过滤（权重进入净值/成交/成本/明细的唯一入口） |
| 口径唯一实现 | `stats.cap_weight(value, cap)`；`compute` 里的向量化版同容差，单测断言两者一致 |
| 可见性 | `metrics.position_cap` / `position_capped_codes` / `position_capped_points` + flags 里一条 `position_cap:` 说明 |
| 推荐页 | `run_recommend` 用**同一个** `stats.cap_weight` 截断 → 界面金额与回测仓位一致 |

⚠️ **为什么截断只压低**：`Σweight ≤ 1` 是信号层的硬约束，截断只会让 Σ 更小，
不可能破坏它；反过来「抬高」则会突破上限。

⚠️ **为什么不提供「金额恒定」**：那意味着权重变成 `金额 / NAV`，净值一涨权重就降，
统计层会把这种漂移当成**卖出**而白付印花税+佣金 —— 与「省成本」的目标正好相反。
要那一档必须把交易派生与成本层从「权重差分」改成「金额差分」（独立的引擎改造）。

## 🆕 涨停开盘应对（三档，回测范围级设置 / 全局生效）

隔夜单挂涨停价，次日**涨停开盘**（开盘就封在涨停价）时怎么办 —— 三个选项，
在「回测范围」页选一个，**对所有策略生效**（参数落在**编排层**，不是策略参数）：

| 档位 | key | 语义 |
|---|---|---|
| 不撤单（照常买入） | `keep` | **现状**：涨停开盘照常建仓（涨跌停的物理约束另算） |
| 撤单（涨停开盘当日不买） | `cancel` | 涨停开盘当日**不建仓** → 该份额度当日是**现金**、**不重分配**给其他票 |
| 涨停条件单（炸板后回封才进） | `reseal` | 炸板票只有**收盘仍封住涨停价**才进，否则撤单 |

| 项 | 口径 |
|---|---|
| 口径唯一实现 | `core/limit_price.py` 的 `limit_open_action()`（与统计层的涨跌停判定同一份） |
| 落在哪一层 | `stats.compute` 的**严格成交模型**段（与「一字板买不进」同一个建仓日、同一份 raw 数据） |
| 参数位置 | `run_backtest(limit_open_policy=...)` → `scope.limit_open_policy` 落盘 |
| 可见性 | 响应 / 报告里的 `limit_open.canceled_builds` / `canceled_weight` + flags 一条说明；逐条明细在 `scope.feasibility.build_failures`（`reason=limit_open_cancel`） |
| 归因 | 与「一字板买不进」（`fill_blocked.buy_blocked`）**分开**：一个是策略主动放弃，一个是市场物理约束 |
| 推荐页 | **不适用**：实盘撤单时点是次日开盘，推荐页给的是「明早买什么」的清单，撤单要明早才做得成 |

⚠️ **撤单后引擎会每日重试**：撤单只拦「那一天」的建仓，目标权重还在 → 次日不再涨停开盘
就自动补上（与「一字板买不进」的既有语义一致）。撤单**不是**「永久放弃这只票」。

⚠️ **`reseal` 是日线下的近似**：本项目**无分钟级数据**，而涨停开盘的票 `high` **恒等于涨停价**
→ 日线**分不出**「炸板后回封过」与「炸板后再没回去」，更分不出「盘中第一次回封」的时刻。
故取日线下唯一可判的近似：**收盘仍封住涨停价**（此时引擎的收盘卖出价 = 涨停价，
与实盘「回封瞬间成交」的价格一致）。代价：实盘里「回封过又打开、收盘没封住」的票会撤单
——方向偏保守，属**已知近似误差**。

⚠️ **一字板不记成撤单**：全天封死（`low ≥ 涨停价`）是**物理买不进**，由引擎的严格成交模型
拦截并归 `buy_blocked`；若把它记成「策略撤单」，归因就错了（同一件事两个口径）。

## 当日推荐的三档口径（`run_recommend`）🔴

「当日策略」回答的是「今天怎么做」，三档 = **买入 / 卖出 / 持股**。口径有两条硬约定，
改动前先读这两条（都是用户可见的语义，改错了会让人按错建议下单）：

1. **三档的基线是「上一次推荐」，不是「策略信号的相邻两日差分」。**
   差分口径描述的是*策略*的仓位，不是*用户按建议建立的仓位*：昨天买入的票今天可能
   既不在持股、也不在卖出（凭空消失），建仓日也会随策略历史重算而漂移。
   实现：`start_reco_task` 在清空 `_RECO_RESULT` **之前**把上一轮结果作为 `baseline`
   传给 `run_recommend`；`run_recommend` 用它的 `buy + hold` 当持仓基线。
   - 基线必须**更早**（`baseline.execution_date < 本次执行日`）：往回改日期重跑时
     不能拿未来那次当过去；同一天重跑也不用基线（那会把「今天该买」显示成「已持有」）。
   - 没有基线（首次运行 / 换策略 / 往回改日期）→ 退回「信号相邻两日差分」，
     并在返回体的 `baseline.source` 里如实写 `signal_diff`。
2. **建仓日 = 执行日（信号日的下一交易日），不是信号日。**
   信号是「前一交易日收盘算出来的」，用户是**执行日**下单的。显示信号日会让
   「今天持股的成本价」与「昨天买入表里的价」差一天 —— 用户看到的正是
   「持仓的数据和前一天买入的对不上」。成本价取**执行日开盘价**（该日还没开盘
   就取该日之前最后一个开盘），卖出结算价取**本次执行日收盘价**；
   这与完整回测 v3 的「买开盘、卖收盘」口径一致。

另两条实现约定：

- **三档必须在同一个日期轴上比较**：信号日 = 各标的交易日的并集的最后一天，
  前一交易日 = 倒数第二天；每只票按「该日（或之前最后一个有效交易日）」取值 →
  停牌按「仍持有」处理。早期实现取的是*每只票自己序列的最后两根*，停牌票落在
  不同日期上，会错档甚至凭空消失。
- **取不到价不许静默丢票**：进 `data_errors`，并对卖出档退回基线里的成本价。

返回体字段（前端 `launcher/StrategyPage.cs` 已消费）：

```text
baseline: { source: "previous_recommend" | "signal_diff",
            execution_date: "YYYY-MM-DD",   # 基线是上一次推荐的执行日
            held_count: int }

buy / sell / hold  = 三档（变化视图）
today_holdings     = 执行前持仓全量（hold + sell）：
                     code/name/price/weight/amount/cost_price/buy_date/pnl/pnl_pct
                     weight 是**当前**权重（卖出票也保留原仓位），不是替换后的目标权重
tomorrow_holdings  = 执行后目标组合全量（hold + buy）：
                     code/name/price/weight/amount/cost_price/buy_date/action
                     action ∈ 建仓/加仓/减仓/持股
```

⚠️ 两张完整持仓表与三档共用同一轮取价、同一份基线与 `stats.cap_weight` 截断，
不是前端拿 buy/sell/hold 自己拼 —— 前端拼不出「当前权重」，
会把执行前 / 执行后两个口径混成一个。

## 已知待办（P2/P3）

- **幸存者偏差收口**：接入历史指数成分股（`index_constituent` 模式）。
  在此之前，所有非 `pool_snapshot` 模式的报告都带强制偏差告警。
- **并行加速**：全市场 5559 只约 25 分钟；逐标的计算彼此独立，可按 code 并行。
- **周期回测**：需先改 `stats` 的年化口径并重定义 T+1 与持仓天数语义。
- **`range_is_effective`**：请求区间被裁剪时（如请求 2023-10-07 实际 10-09 起）当前静默，应显式 WARN。

---

## 决策记录（2026-10-14）

本轮评审已定稿的项，附代码依据。诊断部分全部经核对成立。

| 议题 | 决定 | 依据 |
|---|---|---|
| 记账单位（v5） | **显式资金 + 股数**：持仓记实际股数、现金记真实余额 | 权重口径下「卖出价」只能翻译成收益因子（写错过一次）；整手余款会凭空消失；现金可用性无法表达 |
| 整手是否进净值 | **进**：买入按整手成交，不足一手的余款留在现金里 | 显式股数口径下整手是真实成交约束（不是事后折算）；余款消失 = 净值虚高 |
| 一字板买不进/卖不出是否进净值 | **进**：买不进即不建仓、卖不出即延后清仓 | 买不到就不买，不假设同一笔一定能成交；实测 top_n=1 的收益高度依赖这个假设 |
| 涨停买不进的处理方式 | **买不到就不买**（同一笔不顺延；引擎按实际持仓每日重试） | 顺延同一笔等于假设次日一定买得到；实测买不进的那批贡献了总盈亏的 +126% |
| 成交价（v5 默认档） | **信号日隔日执行**：买入 = 卖出 = 执行日未复权**开盘价** | 同一价格点 → 卖出所得**当日即可用** → 同日买卖严格无前视；目标股数按开盘价换算 → 与成交价同一基准 |
| 卖出价备选档 | `sell_mode=close`（执行日收盘价）→ 卖出所得当日收盘才到账 | 两档各有偏误方向、**不预设结论**，必须靠对照实验实测 |
| 调仓量基准 | **每日再平衡到当日目标权重** | 非调仓日也因价格漂移产生微调 → 换手与成本上升 → 与旧口径不可比（版本号已体现） |
| 成本模型 | **按真实成交额计**（佣金 / 印花税 / 最低佣金 / 滑点全部进净值） | 成交额是真实金额 → 成本与净值同源；旧版「按比例成本」在股数口径下已不适用 |
| 调仓日判定 | `rebalance_dates = union(信号日期)`，强制全量重发 | 组合再平衡语义要求；代价是三个策略全部重写（已记入波及面） |
| weight 分母 | **组合权重，废弃 `allocation` / `band`** | 池子分母会重引入跨池漂移，并对低 breadth 策略有系统性偏袒 |
| `Σweight > 1` | **抛错**，不再静默归一化 | 静默归一化会把策略 bug 变成半仓运行，极难排查 |
| 现金来源 | 只由 `position` 显式产生 | 归一化会吃掉现金语义，使 `capital_utilization` 恒为 1 |
| 涨跌停/停牌判定价 | **raw**（净值也用 raw + 显式除权） | hfq 平滑除权跳空，会掩盖真实涨跌停；除权由 `dividends` 表显式处理 |
| 幸存者偏差 | `universe_mode` 三档 + **强制告警** | 偏差存在是事实，藏起来才是问题 |
| 基准 | **默认等权全池买入持有** | 零数据依赖、与策略同池，排除池子选择差异 |
| 空值约定 | 一律 `None`，禁 `0` / `inf` | `json.dumps(inf)` → `Infinity`，非合法 JSON，前端解析直接抛异常 |
| 老指标兼容 | **不留别名**，同仓三处同步改 | 一次性同步成本 < 长期技术债 |

**核对通过、无需改动**：`meta` 与 `reason` 分工、日/交易胜率拆分、未平仓 mark-to-market、
`per_stock` 双向截断、印花税与最低佣金的必要性、抽样可复现、"历史结果作废重跑"的诚实声明。