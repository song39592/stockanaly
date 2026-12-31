# 个股时效性调研服务（FastAPI 后端）

纯本地后端：采集「巨潮公告 + 机构调研纪要 + 东财财经新闻」，把最新公开资料喂给大模型，
返回结构化的 markdown 调研文本。密钥放 `.env`，不硬编码。

## 一、环境要求

- Python 3.10+（本机可用 `py -3.11`）
- 项目虚拟环境目录为本仓库的 `venv/`（`launcher/install_env.ps1` 也兼容 `.venv/` 布局），
  依赖见 `requirements.txt`（fastapi / uvicorn / akshare / requests / beautifulsoup4 / pydantic / python-dotenv）

## 二、配置密钥

> 注意：这里（`backend_fastapi/.env`）是**后端专用**的一套配置，键名 `LLM_API_KEY`。
> 「红色小牛」用的是另一套（`agent_dsh/.env` 的 `DEEPSEEK_API_KEY`），两者互不影响——
> 只填了 dsh 那套时，本后端会因读到占位符而调用失败（`GET /health` 的 `llm_problem` 会说明原因）。

1. 复制 `.env.example` 为 `.env`；
2. 填写真实值（密钥只存本机，不要提交）：
   ```
   LLM_BASE_URL=https://api.deepseek.com/v1
   LLM_API_KEY=sk-你的密钥
   LLM_MODEL=deepseek-chat
   PORT=8000
   ```

## 三、启动

推荐一键启动：双击根目录 `stockpool.exe`（launcher 原生窗口程序），它会自动拉起后端（最小化窗口）并可在界面点「打开完整网页版」打开 `frontend/home/index.html`；
后端已在运行时不会重复启动。

手动启动（调试用）：

```bash
cd backend_fastapi
venv/Scripts/python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
```

## 四、接口

```
GET  /health              → {"ok":true,"llm_ready":true/false}
POST /api/stock/research  → 请求体 {"code":"300209","name":"行云科技"}
                            返回 markdown + evidence + coverage + data_as_of
GET  /api/market/global   → 外围环境（美股 / 亚太 / 港股 / 大宗商品 / 费城半导体）
GET  /api/market/capital  → 大盘资金（主力净流向 / 特大单 / 两市成交 / 涨跌家数）
GET  /api/market/sectors  → 板块β（行业与概念资金流 Top10、申万一级行业）
GET  /api/market/limit-up → 连板梯队（连板结构 + 晋级率，date 可选）
GET  /api/market/big-loss → 大面股（炸板池 + 跌停池，date 可选）
                            以上盘面接口均支持 ?force=1 跳过进程内缓存
POST /api/stock/valuation → 股票估值（简化 DCF：前 5 年 + 永续，乐观/中性/悲观三情景）
                            请求体 {"code":"600519","net_profit_forecast":1200}；只传 code 会自动抓取
                            股价（新浪）、总股本（腾讯）、期初净利润（东财，TTM 归母 → 年报扣非 → 年报归母）
                            net_profit_forecast 为可选，不传则三档按兜底 25% / 10% / 5% 计算
GET  /api/stock/quote     → 按代码查名称与当前股价（供输入代码后即时确认，不拉财务数据）
GET  /api/strategies                  → 策略清单（含 params 规格 / requires_data；
                                        params[].step = 数值参数滚轮步进，可选；
                                        None 时前端按范围自动选：int=1，float 大范围=1/小范围=0.01）
GET  /api/strategies/st-intervals/status → ST 区间表状态（来源/落盘时刻/指纹，只读不联网）
POST /api/strategies/st-intervals/refresh → 手动重拉 ST 区间表（校验通过才替换；失败保留旧表，502）
GET  /api/strategies/universe/summary → 回测范围预览（基池/剔除后只数 + 每项剔除只数 +
                                       **可注入只数**（= 实跑参与统计的只数）+ 口径说明）
                                       判定口径与字段含义详见 strategies/ARCHITECTURE.md「股票池层」
                                       ST/*ST 判定：**区间表** `state/st_intervals.json`（数据目录，
                                        首次联网拉取落盘、季度自动刷新；point-in-time，不用当前名单 → 无前视偏差）：
                                        ① 范围层按 `start_date <= 基准日 < end_date` 取基准日状态 →
                                        已戴帽票整票剔除；② 策略层**当日视角前置过滤买入候选**
                                        （`strategies/core/st_filter.py`，排名/截断前过滤，
                                        排序策略由下一名补位；ST 票不进成交表/失败表；
                                        已持有票按策略卖信号 + 当日 ST 幅度处理，不强制平仓）。
                                        SPEC_VERSION `2026-12-18.b` 起生效，报告 `st_dynamic`
                                        落 `prefiltered_candidates/codes`；
                                       当前 `stock_meta` 名称快照**不参与判定、也不做交叉校验**（区间表为唯一口径）。
                                       ⚠️ 区间表取不到 / 区间数不足 → **HTTP 400
                                       + 可操作提示**（POST /api/strategies/st-intervals/refresh 重拉 /
                                        重启后自动重试 / 取消该剔除项），不会静默降级（见 universe.ScopeDataUnavailable）
                                       `exclude` 可选值：chinext / star / bse / st / star_st /
                                       ipo / sub_new / micro / **delist**（剔除退市）；
                                       delist 按 `delist_date ≤ 区间起点` 判定，中途退市的票
                                       保留到行情自然结束；表取自客户端
                                       `app/delist_events/delist_events.json`，缺表/坏表同样 400。
POST /api/strategies/backtest      → 回测结果（含 metrics / per_stock / **trades 逐笔成交明细** /
                                       trades_total / trades_truncated）
GET  /api/strategies/backtest/progress  → 回测进度；GET /api/strategies/recommend/progress
                                       → 推荐进度。两者同一套字段（口径单一来源：
                                       strategies/core/progress.py）：`percent` 0~100
                                       **单调不减**、任务结束才到 100；`stage` /
                                       `stage_label` / `stage_index` / `stage_count`；
                                       `stage_done` / `stage_total` = **当前阶段**计数
                                       （不可细分阶段为 0/0）。旧字段 `done` 按总体
                                       百分比折算，仅为旧消费方保底，别再用它算比例。
                                       回测预检一次取齐标准列 → 策略取数命中缓存，
                                       全市场少读一轮盘（实测约省 26%）。
                                       成交口径 v5（schema_version=5 / metrics.equity_model=
                                       shares_cash_next_open_open_strict_fill）：**显式资金+股数**
                                       口径 —— 持仓记实际股数、现金记真实余额、净值 =
                                       现金 + Σ 股数 × 未复权收盘价。信号在收盘算出，
                                       **下一交易日执行**；买入价 = 卖出价 = 执行日未复权
                                       **开盘价**（同一价格点 → 卖出所得当日即可用，
                                       同日买卖严格无前视）；目标股数按**开盘价**换算
                                       （目标市值与成交价同一基准）；每个执行日都把组合
                                       **再平衡到当日目标权重**。整手约束在成交时生效，
                                       不足一手的余款留在现金里。⚠️ v3/v4（权重口径）
                                       报告与 v5 **不可直接对比** —— 净值逐位改变。
                                       ⚠️ 卖出所得**当日收盘才到账**的备选档（sell_mode=close）
                                       另有自己的 schema_version（见 metrics.sell_mode）。
                                       metrics.bankrupt = **这次回测爆仓了**（阈值截断**或**
                                        净值真的跌到 ≤ 0，取较早的）——**无条件判定**，
                                        与是否启用 ruin_threshold 无关。⚠️ 旧实现把检测
                                        藏在 ruin_threshold is not None 里 → 默认不截断时
                                        净值可跌到负数却仍报 bankrupt=false，与同报告的
                                        equity 矛盾。前端据此判断「绩效数字能不能引用」。
                                       metrics.bankrupt_truncated = 是否**因阈值**触发了清仓
                                        冻结（行为）：false = 未启用截断、净值继续算下去
                                        （此时该报告绩效数字同样不可横向对比，仅供失败诊断）。
                                       逐笔理由（buy_reason / sell_reason）取自**信号日**
                                        （common[t-1]），非执行日 —— 与
                                        strategies/core/base.py 的 diff_trades 同口径。
                                       逐笔口径、两个上限与「为什么内联下发」详见
                                       strategies/ARCHITECTURE.md「逐笔明细的下发口径」
                                       scope.feasibility.build_failures = **建仓失败明细**
                                       （隔日一字涨停 → 买不进；该份额度当日为现金、不计收益，
                                        这些建仓没有成交，故不在 trades 明细里；
                                        展示层逐条列进成交明细表：收益 0、备注「买不进」）
                                       scope.feasibility.sell_deferrals = **清仓延后明细**
                                       （隔日一字跌停 → 卖不出；顺延到开板那天按**开盘价**卖出，
                                        带计划清仓日 / 实际卖出日 / 卖出价 / 被挡天数；
                                        展示层并进成交明细那一行的备注列，不另开表）
                                       data_errors = **逐票**列出被跳过/失败的标的（取数失败、
                                        筹码矩阵不可得等），上限 2000 条；被截断时
                                        scope.warnings 里注明总数。前端按条数显示「跳过只数」，
                                        故必须是逐票而非汇总（汇总会让计数失真）
                                       scope.benchmark = **本次用的基准指数代码**
                                        （形如 sh000300；没选 = null）。它只喂
                                        alpha / beta / IR 的计算（数据层
                                        data.load_benchmark），**不影响
                                        equity_benchmark 曲线** —— 那条曲线恒为
                                        「等权全池买入持有」（同池等权、与选哪个
                                        指数无关）。两者别混成一个「基准」。
                                        指数本地无行情 → 取不到 → 三个指标置空
                                        并进 scope.warnings
                                       scope.data_requirements = **按策略声明的逐档数据预检**
                                        （bars/pool/shareholders/financial 的覆盖率与 PIT 声明，
                                        唯一实现 strategies/core/data_requirements.py；
                                        缺档即中止并给下一步，不静默产出 0 笔信号）
                                       scope.exclusion.available_count / skipped_insufficient /
                                        window = **注入判定**结论（可注入只数 / 区间内行情不足
                                        剔除的只数 / 实际取数区间）。口径在股票池层
                                        （universe.filter_available），预览与实跑同一份实现
                                       scope.exclusion.spec_version / spec_signature =
                                        **统计口径版本与指纹**（口径改一次，同区间同策略结果
                                        能差 10~30 倍 —— 没有这两个字段，两份报告无法自证
                                        能不能比）；strategy.version = **策略算法版本**
                                        （改了逻辑/参数默认值就 bump）。
                                         三者随报告一起落盘，读结果文件即可比对；
                                         复杂的抽象比对不在此处做
                                       scope.exclusion.pool_signature = **池子结果指纹**
                                        （as_of + 区间起止 + 每项剔除只数 + 池大小 +
                                         ST 区间表可用性）。spec_signature 只压常量，
                                        覆盖不到运行时差异 → 曾出现两份报告指纹相同、
                                        池子差 126 只、收益差 5% 却「看起来同口径」；
                                        比 pool_signature 不同 = 池子真的不同
                                       scope.exclusion.st_intervals =
                                        ST 判定**唯一口径**（应用端区间表）的来源 / 区间数 /
                                        生成日 / 指纹 / 本次是否使用（`used`）；
                                        当前 `stock_meta` 名称快照不参与判定、也不做交叉校验
                                        （两份口径并存迟早漂移；冲突属数据错误 → 重跑生成脚本，
                                        不在运行层加 warning 强跑）
                                       scope.exclusion.listing_date_source =
                                        上市日来源（exchange_listing_date = 交易所公布的
                                         **真实上市日**；旧口径 earliest_bar = 库里最早日K
                                         近似，已废止 —— 它等于本地下载起点，一次能剔掉
                                         5599 只）。listing_date_coverage / covered =
                                         覆盖率；listing_date_fallback = 不在交易所当前
                                         上市表（已退市等）走「库里最早日K」保守兜底的
                                         只数；listing_date_unknown = 上市日完全取不到
                                         → 未参与新股/次新股判定的只数
                                       scope.limit_open_policy + **limit_open** =
                                        「涨停开盘应对」三档（keep 不撤单 / cancel 撤单 /
                                        reseal 涨停条件单，**全局生效**，只作用于回测）。
                                        limit_open.canceled_builds / canceled_weight =
                                        因撤单而**没发生**的建仓次数与涉及的目标权重合计。
                                        ⚠️ 与 scope.feasibility.fill_blocked.buy_blocked
                                        （**一字板物理买不进**）分开归因：一个是策略主动放弃，
                                        一个是市场物理约束；逐条明细在
                                        scope.feasibility.build_failures 里，
                                        reason = limit_up（买不进）/ limit_open_cancel（撤单）
                                       scope.abnormal_filter + **abnormal** =
                                        请求体可选 `abnormal_filter` 数组（API 默认 `[]` =
                                        全关，与旧回测结果完全一致）：price 已触发价格异动 /
                                        turnover 换手率异动 / severe 严重异动 /
                                        near_price 将触发价格异动 / near_severe 将触发严重异动。
                                        ⚠️ 启动器回测范围页**默认勾选 near_severe**，
                                        故页面发起的回测默认带该值；直接调 API 不传仍为空。
                                        后两者拆分自预测页口径：near_price = 3 日偏离达阈值的
                                        80%（主板 20%、创业板/科创板/北交所 30%、ST 12%），
                                        near_severe = 10/30 日严重阈值达 85% 或 10 日内已 3 次
                                        同向异动事件；**只在买入建仓时判定**，用 lag=1 防前视，
                                        无法判定（valid=false）默认放行并计数，不当作「无异动」。
                                        abnormal.filters / scope.abnormal_filter =
                                        本次生效的类型；abnormal.skipped_builds / skipped_weight =
                                        被拦下的建仓次数与目标权重合计；
                                        abnormal.undecidable_passed = 无法判定而放行的次数；
                                        abnormal.active_dates = 实际生效过的日期。
                                        被拦下的建仓不成交，逐条并进
                                        scope.feasibility.build_failures，
                                        reason = abnormal（与 limit_up / limit_open_cancel
                                        分开归因）。
                                       scope.max_buy_price + **max_buy_price** =
                                        请求体可选 `max_buy_price`（元，**未复权**）：
                                        **信号日**(t-1)收盘价高于此值即放弃建仓；
                                        None / <=0 = 不限（与旧回测一致）。
                                        ⚠️ 只管建仓，已持有的不受影响（按原策略卖出）；
                                        拦下的目标权重当日为现金、不重分配，
                                        与 limit_up / limit_open_cancel / abnormal 分开归因。
                                        读数缺失 = 判不出来 → 默认放行并显式计数，
                                        不当作「没超过」。
                                        max_buy_price.skipped_builds / skipped_weight =
                                        被价格上限拦下的建仓次数与目标权重合计；
                                        undecidable_passed = 价格缺失而放行的次数。
                                        逐条明细在 scope.feasibility.build_failures，
                                        reason = price_above_max。
                                       scope.buy_mode + **limit_trigger** =
                                       请求体可选 `buy_mode`（API 默认 `open` =
                                       隔日开盘买入 = **默认档**）：
                                       open         隔日**开盘价**买入（默认档）
                                       limit_trigger 隔日**涨停价**买入 —— 语义是
                                       「信号日收盘挂出涨停价条件单，执行日盘中触及
                                       涨停价即成交」；未触及涨停价 → 条件单不触发
                                       → 当日不建仓；一字板（板上全是买单）→ 买不进。
                                       ⚠️ **诊断档位**：日线只有 OHLC，**分不出盘中
                                       触板时刻**，把「当天触及过涨停价」当成「在涨停价
                                       成交」→ **高估可达性**（实盘里「触及但整封死」的
                                       部分其实买不进）。仅用于回答「若改成涨停条件单买入，
                                       数字会差多少」，**不可用于生产结论**、不可与
                                       open 档数字直接对比。
                                       metrics.equity_model / execution_model 会随之变成
                                       `shares_cash_next_limit_trigger_open_strict_fill`
                                       （自证口径）；limit_trigger.missed_builds /
                                       missed_weight = 条件单未触发的建仓次数
                                       （**按交易日×票计**，引擎每日重试，与一字板拦截
                                       同一套语义）与目标权重合计；
                                       price_fallback_points = 触发了但拿不到涨停价 →
                                       **没成交**的次数；逐条明细在
                                       scope.feasibility.build_failures，
                                       reason = limit_trigger_missed（与 limit_up 物理
                                       拦截、limit_open_cancel 策略撤单分开归因）。
                                       一字板 / 撤单 / 异动 / max_buy_price 等既有约束
                                       **全部照旧生效**，本档位只改买入价与买入可达性，
                                       卖出价仍按各自的 sell_mode。
                                       scope.sell_mode + **sell_mode** =
                                       请求体可选 `sell_mode`（API 默认 `open` =
                                       执行日**开盘价** = **默认档**）：
                                       open  = 执行日**开盘价**（默认；卖出所得**当日即可用**
                                       → 同日买卖在同一价格点完成 → 严格无前视）
                                       close = 执行日**收盘价**（备选档；卖出所得当日收盘
                                       才到账 → 当日买入只能用昨收结转的现金）
                                       ⚠️ 两档各有偏误方向、**不预设结论**：open 档偏乐观
                                       （开盘集合竞价可能成交不到），close 档偏悲观
                                       （把隔日兑现的溢价吐回去）。哪一档更好**必须实测**
                                       （对照实验）。
                                       ⚠️ 与 `buy_mode` **正交**：四种组合都是**独立的
                                       绩效口径** → 报告靠 `metrics.buy_mode` /
                                       `metrics.sell_mode` / `metrics.equity_model` +
                                       `metrics.schema_version` 自证（四种组合各自一个
                                       版本号，见 stats.EXECUTION_PROFILES）。
                                       **涨跌停幅度（物理约束，不是可选项）**：
                                       `metrics.limit_st_aware` / `scope.limit_st_aware`
                                       = **point-in-time ST** —— 主板风险警示股在
                                       2026-07-06 新规生效前是 ±5%（之后 10%），
                                       创业板/科创板 20%（含 ST）、北交所 30%（未覆盖）；
                                       ST 状态取自 `core/st_intervals.py`（区间表
                                       `state/st_intervals.json`）→ 同一只票戴帽前 10%、
                                       戴帽期间 5%、摘帽后 10%，**逐日**取当日幅度。
                                       ⚠️ 老口径一律按 10% → 历史 ST 的「一字跌停
                                       卖不出」判不出来 → 按开盘价成交 → 收益偏乐观；
                                       **旧报告（无 limit_st_aware）与新报告不可直接
                                       对比**（执行模型版本号已全部 +100）。
                                       scope.sell_exit_mode + **sell_exit** =
                                       卖出止盈止损（四档单选，请求体可选，默认 `off`
                                       = 与旧回测逐位一致）：
                                       off        不启用；
                                       on         执行日 high/low 触及阈值 → 当日按
                                                  **触发价**（阈值价）强平；
                                       t0_next    执行日触发 → 下一执行日强平（成交价
                                                  按**那一日**的 sell_mode）；
                                       t0_ignore  执行日触发 → 只统计、不改仓位。
                                       请求体 `take_profit_enabled` /
                                       `stop_loss_enabled` 是**独立启用开关**（默认
                                       true，旧请求只传档位时仍是两侧都启用）；关闭的
                                       一侧不判触发、不进命中统计，其阈值即使非法也
                                       不校验。两侧都关时非 off 档**不产生强制卖出**
                                       （净值与 off 一致），但仍按独立口径标记版本，
                                       用于区分「勾了档位但两侧都关」与「直接关闭」。
                                       `take_profit_pct` / `stop_loss_pct` 是**百分数**
                                       （按 5% 步进，如 10 = 10%），路由层 /100 归一后
                                       交给引擎；**启用侧**必须有限且 >0。
                                       `stopped_out_cooldown` 是**参数占位**：落盘报告
                                       自证，引擎**不实现任何买回抑制**（true/false
                                       成交与净值完全相同，报告里 `cooldown_implemented=false`）。
                                       ⚠️ 触发用**执行日未复权 high/low** 对比当前持仓
                                       成本均价（成本随卖出按比例扣减、现金分红扣减、
                                       送转股不改总额）；日线分不出盘中触及时刻。
                                       **成交价**：on 档按**触发价**（止盈 = 成本×(1+阈值)、
                                       止损 = 成本×(1−阈值)，触发瞬间能成交的那个价，
                                       必然落在当日 [low, high] 内）→ 不再按 sell_mode
                                       的开盘/收盘价成交；t0_next 的成交发生在**下一执行日**，
                                       那一刻的价格只能按当日 sell_mode 取（触发价只留痕）。
                                       「按阈值价足额成交」仍是**已知近似**（不模拟跳空
                                       与滑点不足），必须用 flags 显式声明。
                                       ⚠️ 同日双触按**止损优先**（日线无先后），
                                       有持仓但 high/low 缺失 → 计为「判不出来」，
                                       不当没触发。命中只把该票 target 置 0 → 走既有
                                       卖出通道（整手 / 一字跌停顺延 / 成本 / 逐笔全部
                                       照旧）；卖出所得**当日仍按原再平衡投给其他票**，
                                       不冻结、不抑制买回。
                                       `sell_exit.hits` 给止盈/止损命中、实际卖出、
                                       一字跌停卖不出、t0_ignore 仅统计、`undecidable_points`
                                       判不出来次数；`sell_exit.sides` / `active` /
                                       `fill_price_source`（trigger / sell_mode / none）与
                                       `metrics.sell_exit_sides` /
                                       `metrics.sell_exit_fill_price_source` 自证口径。
                                       ⚠️ off 档 `metrics.schema_version` = **105-108**；
                                       默认组合 t0_next/t0_ignore = **110/111**
                                       （其余成交价组合 113/114/116/117/119/120，见
                                       EXECUTION_PROFILES）；**on 档 = 157**（默认组合；
                                       其余成交价组合 158/159/160），仅止盈/仅止损/两侧
                                       都关另有独立编号（默认组合 169/172/175）。
                                       ⚠️ 2026-12-16 涨跌停幅度改 point-in-time ST 口径
                                       → **全部模型换新编号 = 旧号 + 100**，旧编号
                                       （5-96）作废不复用 → **旧报告与新报告不可直接对比**；
                                       报告 SCHEMA 从 /6 升到 /12 仅因字段集合/语义变化
                                       （/10→/11：成交层 ST 拦截留痕；
                                        /11→/12：改为策略层前置过滤，`st_dynamic` 字段语义
                                        变为 `prefiltered_candidates/codes`；ST 剔除口径
                                        bump 到 SPEC_VERSION `2026-12-18.b`）。
POST /api/strategies/recommend          → 启动「单日策略」异步任务（目标执行日 → 信号日
                                        由后端反推；date-context 给默认执行日 / 数据状态）
GET  /api/strategies/recommend/result   → 三档 buy/sell/hold + 两张完整持仓表：
                                        sell 行带 cost_price / pnl / pnl_pct：
                                        成本统一取执行日开盘价（买入时落账，下次继承），
                                        结算 = 本次执行日收盘价；
                                        today_holdings    = 执行前持仓（= hold + sell），
                                                          weight 是**当前**权重，卖出的票也在；
                                        tomorrow_holdings = 执行后目标组合（= hold + buy），
                                                          weight/amount 是目标值，带 action
                                                          （建仓/加仓/减仓/持股）。
                                        两表与三档共用同一轮取价和基线计算，不额外取数；
                                        baseline 字段说明三档基线来源与执行日。
```

测试：
```bash
curl "http://127.0.0.1:8000/health"
curl -X POST "http://127.0.0.1:8000/api/stock/research" \
  -H "Content-Type: application/json" \
  -d "{\"code\":\"300209\",\"name\":\"行云科技\"}"
```

## 五、内部流程

1. 内存缓存（单股 12 小时）命中直接返回；
2. 采集（每个来源失败只降级、不崩溃）：
   - 公司基础信息（akshare，失败静默跳过）
   - 巨潮公告近 2 个月（akshare 拉列表 → 过滤程序性公告 → 重点公告抓正文做摘要压缩）
   - 机构调研纪要（从公告「调研活动」抓正文问答）
   - 东财财经新闻近 30 天（去重）
   - 请求间强制 sleep，防反爬
3. 拼 prompt（证据按不可信输入隔离 + 四板块结构 + 禁预测/禁荐股）→ 调 LLM → 追加固定风险声明。
4. 返回 markdown 以及可审计证据清单：证据 ID、来源链接、发布时间、采集时间、事件标签和覆盖状态。

首次使用或虚拟环境失效时运行 `setup_backend.bat`；启动脚本使用当前目录，不依赖固定盘符。

## 六、大佬策略实验室

从股票池页面顶部进入“大佬策略实验室”。它支持导入 PDF、TXT、Markdown 教学资料，按页保留 PDF 证据位置，并按以下流程管理策略知识：

1. AI 提炼资料或每日观点；
2. 人工批准、驳回或直接修订结构化内容；
3. 仅使用已批准内容生成候选 Skill；
4. 用股票池历史数据回测，并人工审批评估结果；
5. 审批通过后晋级为活动版本，再发布到红色小牛。

扫描版 PDF 如果没有文字层会标记为需要 OCR，不会伪造提炼结果。当前迭代方式是“知识库 + 规则版本 + 人工反馈”的可审计闭环，不会直接修改大模型权重。

## 七、股票池历史、K线与消息面

**模块分工**（股价已独立拆分，便于页面 / 估值 / 回测复用）：

| 模块 | 职责 |
|---|---|
| `core/db.py` | 共享 SQLite 基础设施：连接、库路径、建表调度、幂等加列 |
| `core/price_store.py` | **行情存储与复权计算**，纯数据、不发网络请求；对外入口 `load_bars(code, adjust, as_of)` |
| `core/price_service.py` | 行情采集：日 K（只落盘不复权原始价一份）、复权因子、除权明细，含数据源降级 |
| `features/history/{store,service}.py` | 股票池快照、消息面与后台同步任务编排 |

> 顶层同名文件（如 `price_store.py`）是**转发壳**，真实现都在 `core/` 与 `features/` 下；
> 目录地图见 `../.codebuddy/rules/project-structure.md`。

**数据落盘口径**：库里只存 **不复权原始价** 与 **后复权因子 `hfq_factor`**，复权价一律现算：

```text
hfq(t)        = raw(t) × hfq_factor(t)
qfq(t, as_of) = raw(t) × hfq_factor(t) ÷ hfq_factor(as_of)
```

`as_of` 是复权基准日，缺省为区间内最后交易日（等价于常规前复权）；**回测应传回测起点**，
使历史价格不含未来信息，且同一段历史每次回测结果一致。不存 `qfq_factor` 的原因正是它
以「最新日」为基准、每天都在变。实测 `raw × hfq_factor` 与数据源 hfq 价格偏差 **0.0000%**。

**同步与访问**：股票池页面确认导入后，把当天快照写入本地 SQLite，并在后台只为池内股票增量补齐
最近两年的日 K（只落盘不复权原始价，复权价现算）。东方财富行情不可用时自动降级腾讯行情；复权因子与除权明细来自新浪，
且默认只在首次采集（仅在发生除权时才需刷新）。单只股票失败不会阻塞整批导入。

点击股票可查看日 K、MA5/10/20/60、成交量、入池/出池标记、公告及新闻时间轴，以及历次在池区间。
行情在导入后后台更新，消息面在首次打开个股时按需抓取并缓存 12 小时。

**数据存放位置**：所有运行期数据集中在一个数据根目录，便于备份与迁移。
**默认为「程序上一级的 `stockanaly-data`」**，即与仓库并列：

```text
<上一级>/
├── stockanaly-main/     ← 程序
└── stockanaly-data/     ← 默认数据目录
    ├── stock_history.db   股票池快照 / 消息面 / 同步任务（体积小）
    ├── mentor_lab.db      大佬策略实验室
    ├── bars/
    │   ├── bars_YYYY.db   日K 原始价，按年分片（5000 只约 250 MB/年）
    │   ├── factors.db     复权因子 + 除权除息明细（全量，行数少）
    │   └── indices.db     **指数**日K（独立表：指数不是股票，不进回测池）
    └── chip/              SCR 选股数据（raw 原始文件、processed 计算结果、meta.json）
```

**日K 按年分片**：单文件体积可控、便于备份与归档（老年份可只读），跨年查询由 `price_store`
按年份逐库读取后合并排序。表使用 `WITHOUT ROWID`（主键即聚簇数据，省一份索引），
连接启用 `mmap_size` / `cache_size` 调优。库里**只存不复权原始价**，
复权价由 `hfq_factor` 现算——这比存三套复权价节省约 2/3 空间。

解析顺序为：`STOCK_DATA_DIR` > `.env` 的 `DATA_DIR` > 默认（程序上一级的 `stockanaly-data`）。
**启动时会自动把项目内旧位置的数据复制到新目录**（只复制、不删除源文件）。这些数据不提交到 Git。

启动器自己的**界面状态**（最近查看的个股）存在 `%APPDATA%\StockPoolLauncher\`，**不写数据目录**——
它属于界面状态，而数据目录是后端的、可能被改到别的盘，跟着写只会让旧目录留下孤儿文件。

```text
GET  /api/system/storage            查看当前数据目录与各项占用
POST /api/system/storage            修改数据目录（写入 .env，重启后生效）
GET  /api/system/integrity          重新校验数据完整性（签名 / 写入时间 / 结构版本）
GET  /api/system/financial/status   PIT 财报库状态（只读、零联网）
POST /api/system/financial/refresh  显式拉取财报落盘（codes/force/workers/limit/start_date，断点续跑）
```

**PIT 财报数据**：`state/financial_reports.db`（`financial_reports` + `financial_sync_state`），
东财利润表按 `code + report_period` 落盘；PIT 对齐唯一口径在 `core/financial_pit.py`
（`announce_date < day`，过滤异常滞后行）。业务路径只读、零联网；仅在显式刷新时出网，
逐票失败根因写入 `financial_sync_state` 与响应 `errors`。详见 `docs/financial-pit-proposal.md`。

**数据可信原则**：**丢数据可重拉，错误数据不可接受**——可用性可以让步，正确性不能让步。
完整说明见 `docs/database.md` 第八节。

**完整性校验**：每个库都有一张 `_meta` 表，记录结构版本与「程序最后写入时间」并做 HMAC 签名；
写事务提交时自动刷新（各 store 无需关心）。校验为**只读**操作，可发现有人绕过程序直接改库：
签名不匹配、或文件 mtime 明显晚于记录时间（容差 300 秒）都会报出来。
日 K 还额外有**按股指纹**（`_digests`，覆盖全部行情字段），能定位到具体哪只股票被改动。

发现日 K 不可信时**直接全量重抓该股并整体替换**（先抓取、后写入，失败则保留原数据），
绝不展示可疑数据；其余库只报告、不自动删除。密钥首次运行自动生成并写入 `.env`，
Windows 下由 DPAPI 密封（绑定本机 + 当前用户，不提供恢复码）。

```text
POST /api/history/pool/import       保存每日股票池并可启动行情同步
GET  /api/history/sync/{job_id}     查询后台同步进度
GET  /api/history/stock/{code}      查询个股 K线、消息和入池轨迹
GET  /api/history/indices           指数清单（code / 中文名 / 本地是否已落盘）
GET  /api/history/index/{code}      查询指数 K线（原始价、无复权；与个股接口同构）
```

**指数不是股票**：代码带市场前缀（`sh000001` / `sz399001`），落在独立表 `index_bars`
（独立库 `bars/indices.db`，见 `core/indices.py`）。个股接口仍只收裸 6 位数字 ——
两者语义不同（个股有股本 / 消息面 / 入池轨迹，指数都没有），别混在一个接口里。
指数接口的 `refresh=true` 会增量补最新交易日（本地没有该指数时从 1990 起拉全历史）。

## 八、历史数据遍历下载（`download_*.py` + `tdx_reader.py`）

启动器「历史数据下载」标签页（`launcher/DownloadPage.cs`）由 `/api/history/download/*` 驱动，
把「一堆股票代码」变成受控的后台任务：worker 池并发 + 限速、可暂停 / 继续 / 取消 / 重试失败项。

**模块分工**：

| 模块 | 职责 |
|---|---|
| `download_store.py` | 任务与队列持久化：`download_tasks` / `download_codes` / `download_settings` |
| `download_service.py` | 遍历编排：worker 池、令牌桶限速、失败退避重试、后台调度线程 |
| `download_routes.py` | HTTP 接口 |
| `tdx_reader.py` | 本机通达信 `.day` 文件解析（纯文件读取，不联网、不写库） |

**断点续传**：队列按 `(task_id, seq)` **逐行**存，领取即推进游标，因此暂停后**重启后端仍能接着跑**
（启动时自动把没跑完的任务标为「已暂停」）。计数按**股票只数**记，不因分段而虚高。

**下载顺序「由近到远」**：完整历史排两轮——全市场先补齐最近 3 年，再回头补更早的历史；
中途被打断，已跑完的部分也是最近几年的数据，先可用起来。

**更早段（第二轮）的「本来就没有历史」由实际抓取结果判定**：某只票在缺口段
（库内最早日之前）取不到数据 → 它在那一段确实没有交易（上市更晚 / 数据源没有更早数据）
→ 这一轮算完成，**不算失败、也不标停牌**（它近段数据是好的，标停牌会让它被后续
自动更新 / 闲时任务排除掉，等于凭空丢票）；但**全局故障**（数据源整体不可用）时不能
这么判，那时按普通失败走重试，否则一次故障就把更早历史永久跳过。
⚠️ 判据**不能**用「库内最早日 > 缺口起点」——缺口起点本身就是「库内最早日 − 1 天」
算出来的，那个比较恒为真，会让更早段被整体跳过（任务报「完成」而历史一条没补）。

**全市场代码清单统一用本地主数据表**：清单取数（`stock_info_a_code_name` 要翻 18 页）
实测 27~36 秒、数据源被限流时能到 **167 秒**、整体不可达时直接 SSL 失败，而它在
`/start` 的**同步路径**上（启动器超时 120s / 90s）→ 慢一点就报「任务启动失败」。
所以清单**不再联网取**（旧口径是「缓存 12 小时 + 后台重取」，而且取到的清单**只存缓存、
不进主数据** → 与主数据的名称迟早分叉，两份清单对不上）。现在直接读 `stock_meta`
（**全市场代码表 + 名称的唯一来源**），**刷新是显式动作**：每日调度或
`POST /api/stock/meta/refresh` → 刷新结果**落盘**；本地表为空（首次安装）才联网
刷新一次并落盘；都拿不到才明确报错。用户点「开始下载」因此**永远不等网络**。

**进度的口径分两层（两轮任务尤其重要）**：
股票级计数（`completed` / `failed` / `skipped`）按**股票只数**记，只有该股票的
**全部阶段都落定**才 +1（一只排两行，数行会让进度虚高一倍）。
但队列顺序是「先把所有股票的近期段跑完，再跑历史段」→ 第一轮跑完时股票级计数**仍是 0**，
只用它画进度条会出现「跑了 20 分钟、进度 0.0%、看着像卡死」。
因此进度条另用**阶段行**口径：`phase_settled / phase_total`（`phase_total = 只数 × 轮数`），
接口同时给出 `phase1_settled` / `phase2_settled` / `current_phase`，
界面显示成「已处理 N / 共 M 段（X 轮 × Y 只）…第 1/2 轮：近期段 954，历史段 0」。

**两种模式**：`full`（先近后远地攒历史）/ `incremental`（每只按库里最新日期 -14 天重叠只补最新，日常更新用）。
**两种范围**：`all`（全市场 A 股）/ `pool`（当前股票池）。

**默认下载窗口是「最近 5 年」，用户可改**：界面上只让选**起始年份**（默认当前年份 − 5，
统一按该年 1 月 1 日作为起始日；选 1990 即拿到上市至今，数据源会自动截断到上市首日）。
范围固定为**全市场 A 股**；并发与限速由后端默认值控制，界面不再暴露。
系统里最长的需求是 MA60（60 交易日）与 RPS（约 250 交易日），5 年绰绰有余；
容量提示与磁盘检查都按实际年数缩放，不会虚报。起始年份晚于 3 年分界点时只有一个阶段。

**「起始年份」只在完整下载（`full`）下生效**，这是两种模式的定义差异，不是 bug：
`incremental` 按定义只补「库内最新日之后的新增」，没有历史起点可言。
为避免用户改完年份才发现被静默吞掉，界面做了两件事：
① 把起始年份改到**当前已覆盖起点之前**（`auto-state.cover_begin`）时**自动取消「仅补最新」**，
切到完整下载去补那段缺口；② 页面常驻一行说明当前模式下起始年份到底起什么作用。
「仅补最新」的勾选状态持久化在 `settings.json`（`DownloadIncremental`），
与起始年份一起构成用户的下载意图，跨会话保留。

**请求区间的展示口径**（下载页「本次请求区间」一行）：

- 完整下载：`起始日 ~ 应有交易日`。终点用**应有交易日**而不是自然日 —— 今天还没收盘时
  并不存在今天的日线，显示到今天会被读成「要下今天的数据」。
- 增量：`各票窗口的并集`（起点 = 最早那只的库内最新日 + 1，终点 = 应有交易日）。
  库里最新日已经追到应有交易日时，本轮**没有新增可补**，此时起点会**大于**终点
  （今天未收盘：起点 = 明天、终点 = 昨天）——这不是区间，界面改为显示
  「已最新：无新增交易日可补」（字段 `requested_note`），不给起止颠倒的假区间。

**库里已足量则整只跳过**（「大于设定值不动作，小于才下载」）：下载前先看这只股票在库里的
首末日期，若已覆盖本次请求的窗口——起点不晚于起始日、且尾部在 `FRESHNESS_DAYS`(10) 天内——
就**整只不动作**：该股票的所有阶段一并标为完成，不打数据源、也不算失败，
进度里单列「跳过 N 只（库里已足量）」。因此重复跑一次完整历史下载，不会重复消耗数据源额度。
判定只比首尾、不逐日核对（日线是连续序列；零星缺失由增量同步的 14 天重叠窗口补齐）。
**增量任务不做这道判断**——它本来只拉最近几天，一旦跳过就永远拿不到当天的数据。

**两种数据来源**：

| source | 说明 |
|---|---|
| `online` | akshare 在线抓取（东财优先、降级腾讯），受令牌桶限速保护 |
| `tdx` | **本机通达信**日线，只同步本地已有的年份（实测约 5 年，1250 个交易日），**秒级完成且完全不联网** |

通达信目录在启动器「设置」页配置（会自动检测 `C:\new_tdx64` 等常见位置）。
系统里最长的需求是 MA60（60 交易日）与 RPS（约 250 交易日），5 年绰绰有余，
因此本地同步**不再联网补更早的历史**（筹码体系走的是另外上传的 SCR 周数据，不依赖日线库）。

**后台自动化**（开关持久化，重启后端仍生效）：

- **每天自动更新**：固定时刻（默认 18:00）给已下载的股票补最新数据。
  **要求历史基本到位**——「落后超过 10 天」的股票数需落在 10 只或已下载总数的 1% 以内（取大者）；
  这些落后股通常只是长期停牌 / 已无新数据，不该锁死开关。不满足时界面置灰并说明原因，服务端也会拦。
- **后台闲时下载**：固定 2 档低并发接着上次没下完的股票继续补，已跑过的不再重排。
  用户取消后**不会被自动拉起**，重新勾选开关才解除。
- 两者互斥，同时只有一个任务在跑。

> 后台开关与通达信路径都存在**数据目录**的 `stock_history.db`（`download_settings` 表），
> 所以**换数据目录等于换一套配置**（新目录是空库）。为免「配置凭空消失」，通达信路径
> 未配置时会自动回退到本机自动检测（`_resolve_codes` / `_tdx_root` / `tdx_status` 三处口径一致），
> 装了通达信的机器换库后依然能直接同步，不需要重新配置。

**启动前磁盘检查**：按范围与模式估算占用，数据目录放不下直接拒绝，并给出预估 / 可用 / 需保留的量。

```text
POST /api/history/download/start            启动任务（scope / mode / source / kind / 并发 / 限速）
GET  /api/history/download/{id}             进度 + 失败清单
POST /api/history/download/{id}/pause|resume|cancel|retry-failed
GET  /api/history/download/list             任务列表
GET  /api/history/download/universe         容量预估（多少只 / 多大 / 磁盘可用）
GET  /api/history/download/settings         后台开关 + 通达信路径
POST /api/history/download/settings         保存后台开关 + 通达信路径
GET  /api/history/download/auto-state       覆盖度检测（决定「自动更新」能否勾选）
GET  /api/history/download/tdx/status       通达信目录检测
```

`kind` 支持 `bars`（日 K）、`lockup`（锁仓系数）、`financial`（PIT 财报）、
`indices`（基准指数）。`kind=financial` 取本地 `stock_meta` 清单、跳过已成功票、
失败票自动重试，并发 / 限速固定 4 / 4.0，`start_date` 与日 K 起始年份一致
（只落公告日 ≥ 起始日的报告），与日 K 共用下载队列、暂停/继续/重试失败项和主进度条；
旧版同步接口 `POST /api/system/financial/refresh` 保留兼容（支持 `start_date`），
但正在运行时会拒绝新建财报下载任务以免并发写同一张库。

**本地通达信的数据口径**：`.day` 每 32 字节一条，小端——
日期 `uint32`（YYYYMMDD）、开 / 高 / 低 / 收 `uint32 ÷ 100` 得元、成交额 `float`（元）、
成交量 `uint32`（**股**，落盘前 ÷100 换成「手」，与在线口径一致）。
本地数据**没有换手率**（缺流通股本），导入时会把库里已有的值回填，不会被覆盖成空。
除权除息的本地 `gbbq` 是**加密**的（容器结构为「4 字节记录数 + N×29 字节」，但内容无可读日期），
`tdx_reader.read_xdxr` 只做带严格校验的尝试、解不出即返回 None，
**复权因子自动回落到在线新浪源**——绝不把猜出来的数据写进库。

### 数据齐否（运行前检查）的判据

`/api/history/download/freshness` 与 `/api/history/download/trading_day_context`
判定「信号日的数据齐不齐」用**逐票事实**，不用比例阈值：

- **豁免集**（本来就没有该日行情，不算缺口）：停牌/退市（`core/stock_status` 的逐票标记）、
  未上市（交易所真实上市日 > 信号日）。豁免数量随响应透出
  （`exempt_suspended` / `exempt_not_listed`）—— 别让「豁免」看起来像「没缺」。
- **缺口集**：落后于信号日且不在豁免集 → `gap` / `gap_codes`（前 20 只代码）。
  `need_refresh`（freshness）与 `data_ready`（trading_day_context）都按它判定。
- **任务依据**：`task_state` = 最近一次全市场下载任务（scope='all' / 'downloaded'）的
  完成状态、`span_end`、`covers_signal_day`、失败/停牌计数 —— 供界面说明「依据是哪一轮」。
  ⚠️ 任务状态**不是**唯一判据：现有任务都是「按缺口排队」的增量任务，
  「任务成功」不等于「全市场都齐」。
- **上市日表取不到** → 不豁免未上市（宁可误拦不误放），并透出 `listing_ready=false`。

## 九、说明

- 数据源均为公开接口，反爬/改版可能导致个别来源失败，已做优雅降级，不会导致整体报错。
- 「东方财富股吧高赞帖子」为可选原型逆向，尚未接入（akshare 1.18 已移除股吧函数），后续可单独扩展。

## 十、盘面及板块分析（`market_service.py`）

启动器原生「盘面及板块」标签页（`launcher/MarketPage.cs`；原前端网页版已删除）由 `GET /api/market/*` 五个接口驱动：
外围环境、大盘资金、板块β、连板梯队、大面股。

- 数据源：新浪行情（外围指数 / 大宗商品）、新浪指数（两市成交额）、乐咕乐股（涨跌家数）、
  同花顺（行业 / 概念 / 个股资金流、大单追踪）、申万（一级行业实时行情）、东方财富（大盘资金流、涨停 / 炸板 / 跌停池）。
- 降级策略：任一来源失败只写入响应的 `errors` 字段，其余模块照常返回；
  大盘资金在东财接口不可用时自动切换为同花顺汇总口径，并在 `main_flow.source` 中说明。
- 缓存：进程内 60–120 秒，`?force=1` 强制刷新；`limit-up` / `big-loss` 的 `date` 参数可指定 `YYYYMMDD`，
  留空时自动回溯到最近一个有涨停数据的交易日。

## 十一、数据盘与日志约定

> 本节只做**导航**：给「东西在哪、谁说了算」，**不复制规则**。
> 权威细节一律在代码注释里（`core/config.py` / `core/storage.py` / `core/logutil.py` / `cleanup.py`），
> 改实现请改那里。表结构见 `../docs/database.md`（同样以代码为准）。

### 1. 数据根目录怎么定

解析优先级（权威：`core/config.py` 的 `_resolve_data_dir`）：

```
环境变量 STOCK_DATA_DIR  >  环境变量 DATA_DIR  >  默认 <程序上一级>/stockanaly-data
```

默认值取自**程序自身位置**，不依赖盘符，整个目录换机器 / 移动都不受影响。
用户可在设置页或直接写 `.env` 的 `DATA_DIR` 改到别处（`storage.update_data_dir`，改完需重启）。

⚠️ 数据盘在**仓库外、不受 git 跟踪**：老用户升级后要拿到新结构，**只能靠启动时的自动迁移**，
不能指望「提交里带上新目录」。

### 2. 分区

数据根目录下按用途分区（常量在 `core/config.py`，建目录在 `core/storage.py` 的 `ensure_dirs()`）：
`state/`（SQLite 库与单实例锁）、`config/`（用户可改的配置）、`logs/`、`cache/`、
`bars/`（行情分片与因子）、`chip/`（SCR 原始文件与结果）。

`bars/` 与 `chip/` **刻意留在根目录不搬进子目录**：`bars/` 体积占绝对多数，搬动既慢又易中断。
新增分区：在 `core/config.py` 加常量 → 加进 `core/storage.py` 的 `ensure_dirs()` →
各模块**引用常量**，不要自己拼路径。

### 3. 迁移规则（一次性、非破坏）

由 `core/storage.py` 的 `migrate_to_subdirs()` 在启动时执行：仅当「源存在且目标不存在」才搬；
先复制 → 校验（大小一致 + SQLite `quick_check`）→ 通过才删源；库文件连同 `-wal` / `-shm` 一起搬；
幂等。另有 `migrate_legacy()` 把项目内旧位置 `backend_fastapi/data/` 的数据补进 `state/`（只复制、不删源）。

⚠️ 执行顺序**先 `migrate_to_subdirs()` 再 `migrate_legacy()`**，不能反：
迁移语义是「目标已有就不动」，必须让根目录的真数据先落位，否则项目内的旧副本会把它顶掉
（实测 `mentor_lab.db` 就出现过「项目内是空库、数据盘才是真数据」的分叉）。

### 4. 日志

- **位置**：`<data>/logs/backend.log`（INFO 及以上）、`<data>/logs/uvicorn-error.log`（WARNING 及以上）。
- **双写，不能只写文件**：stderr **必须保留** —— 启动器按输出流实时捕获并打 `[err]` 标签，
  停掉 stderr 界面上就什么都看不到了。文件只是给事后回溯用的副本。
- **具名 logger `stockpool`**（`core/logutil.py`），**不要改成直接配 root**：
  uvicorn 用 `--log-config` 调 `dictConfig()`，其配置不动 root 且带 `disable_existing_loggers: false`，
  自建具名 logger 并设 `propagate=False` 才不会被冲掉。
- **禁止写入**：密钥、`LLM_API_KEY`、DPAPI 密封值、`.env` 全文 —— 只写「已配置 / 未配置」这类状态。
- **日志不可写时降级为只写 stderr**，绝不让日志拖垮启动。
- **排障导出**：`POST /api/system/dump` 一键打包诊断信息到 `logs/dump-<时间戳>.zip`
  （含日志末尾与**脱敏**配置）。打包前会做密钥扫描，命中即拒绝生成 —— 详见 `dumplog.py`。

新模块要打日志时用 `logutil.logger`（`info` 常规 / `warning` 降级与异常并带 `exc_info=True` /
`critical` 致命打 stderr），**不要**再写 `print(..., file=sys.stderr)` —— 那样关掉窗口就没了。

### 5. 启动器侧的兼容

启动器「读取错误日志」按钮硬编码读**旧路径** `backend_fastapi/uvicorn-error.log`。
该路径**保持原样不动**（仍由 uvicorn 的重定向写入），`<data>/logs/` 下的同名文件只是副本，
所以启动器无需改动。

### 6. 清理（`cleanup.py`）

清理逻辑**刻意与「谁触发它」解耦**：定时清理跑在后端进程里，而「程序打不开」恰恰最需要
清理（日志撑爆、缓存损坏）—— 那时定时器根本没机会执行。所以 `cleanup.py` 做成
**零业务依赖**（不 import FastAPI / main / 任何 service），后端完全起不来也能跑。

**红线（不可改）**：`state/`（库与锁）、`config/`（用户配置）、`bars/*.db`（行情分片）、
`chip/raw`、`chip/meta.json` **永不清理**；`bars/*.db.bak` **默认不动**，需显式 `--bak`
—— 它是迁移失败时唯一的回滚退路，删了不可逆。宁可多占空间，也不能让清理变成数据事故。

清理对象与保留天数见 `cleanup.py` 顶部常量（轮转保留天数与 `core/logutil.py` 的 `KEEP_DAYS`
是**同一个口径，两个数字必须一起改**）。触发方式：手动 `python cleanup.py --dry-run` /
`--go` / `--bak` / `--days N`，或由 `features/download/service.py` 的调度 tick 每天调一次
（按**日期**去重，且放在 tick **最前面**，否则会被长任务「饿死」）。
每一项独立 try/except：日志清不掉也继续清缓存。
