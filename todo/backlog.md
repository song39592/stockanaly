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
    ① 改完后 `python -m unittest discover` 全过（当前 333 项；
       ⚠️ 已知基线失败 1 个：`test_market_symbol.test_whole_universe_agrees`
       —— 市场前缀判定 `['810011','810014']`，与本条无关，属既有问题）；
    ② **默认路径（v3 口径）净值与指标逐位不变** —— 用已落盘的 v3 报告
      （如 `backtest-jwzz_cross-20261208-133333.json`，schema 3 / sell=close / keep）
      做对照，逐位比对 `equity` 与关键 metrics；
    ③ 跑一轮回测确认**不再有该 FutureWarning**；
    ④ ⚠️ **不要在同一轮实验中途改**（会与在跑的实验口径不一致）——
       2026-12-08 那一轮就因为实验在跑而推迟了修复。

- [ ] **2. 除权日的涨跌停价基数用了未复权前收，交易所用除权参考价**
  - 背景：涨跌停价 = `round(昨收 × (1 ± 幅度), 2)`（唯一实现见
    `backend_fastapi/core/limit_price.py`）。除权除息日交易所的基准是**除权参考价**
    = `(前收盘 − 每股现金红利) / (1 + 送转比例)`，而引擎的「昨收」取该票
    **自己上一根 K 线的收盘**（`strategies/core/stats.py` 的 `prev_close`，
    喂给 `limit_prices`）→ 除权日按**未除权**的价算涨跌停价 → 判定偏松。
  - 实测（`backtest-jwzz_cross-20261209-160018.json`，区间 2023-12-09~2026-12-09）：
    948 个除权日中 **77 次（8.1%）涨跌停判定结论不同**：
    「引擎判一字跌停→实际不是」69 次（**误拦卖出**）、
    「实际一字涨停→引擎没判」8 次（误判可买）；落到**实际成交日**上只有 2 个除权日、
    1 次结论不同 → **当前样本影响很小**，故列待办而非立即修。
  - 数据已齐备：`bars/factors.db` 的 `dividends` 表有 `bonus_per_10` /
    `transfer_per_10` / `cash_per_10`，且 `stats._load_ex_dividends` 已在解析
    「只认已实施」（防前视）→ 可直接复用，不需新增取数。
  - 目标：除权日把 `prev_close` 换成除权参考价；注意与 `limit_price.py`
    docstring 里「复权不变性」那段（讲策略层用 hfq 判定炸板）**不是同一处**，
    别改错层。
  - 验收：① 改完后上述 77 次差异应归零（同口径重算）；
    ② 命中股数与净值变化逐笔核对、报告里 `spec_signature` 随之变化；
    ③ **口径变了 → bump `metrics.schema_version` 与报告 `SCHEMA`**，
       旧档报告不可与新档直接比（见 `rules/data-analysis.md` §四）。

- [ ] **3. 交易费率与现实不符：印花税仍按 0.1%、过户费未建模**
  - 背景：证券交易印花税自 **2023-08-28 起减半为 0.05%（卖出单边）**
    （财政部/税务总局公告）；**过户费 0.001%（双边）**由中登收取。
    引擎的 `stamp_duty` 默认仍是 **0.001**（`strategies_routes.py` /
    `strategies/core/backtest.py` / `strategies/core/stats.py` 三处默认值），
    且**没有过户费这个科目**。
  - 实测（同一份报告）：卖出总额 2,648,363 元 → 印花税多计 **1,324 元**；
    买卖总额 5,379,624 元 → 过户费少计 **54 元** → **净多计 1,270 元**
    （初始资金 100,000 元的 **1.27%**）→ 影响小，故列待办。
  - 另有一个**更实际**的问题：费率是硬编码默认值，**启动器没有费率输入框**
    （`launcher/StrategyPage.cs` 只暴露「单边佣金比例」）→ 用户无法按自己的
    券商实际费率调整 → 修默认值的同时应把印花税/过户费也做成可输入项。
  - 目标：印花税默认改 0.0005；新增过户费科目（双边 0.00001）；
    启动器补费率输入；费率进报告 `scope`（当前已有 `commission` /
    `stamp_duty`，**过户费要新增字段** → 报告 `SCHEMA` 需 bump）。
  - 验收：① 同一份信号重跑，净值的成本项与手算一致（成本总额降幅 ≈ 1.27%）；
    ② 费率可从启动器调整并落进报告；
    ③ **口径变了 → bump `metrics.schema_version` 与报告 `SCHEMA`**。
  - ⚠️ **跨 2023-08-28 的区间不能一刀切 0.0005**：8 月前的单边税率是 0.1%
    → 需要按成交日期分段计费，或在报告里声明「全区间按现行税率」。

- [ ] **4. 历史 ST（5% 涨跌停）判定缺失 —— 当前做不到，先记着**
  - 背景：`core/limit_price.py` 的涨跌停幅度按**现行**口径（主板 10%）算。
    2025-04 前 ST 股是 5% → 引擎把**历史 ST 一字板**判成「非一字板」→
    按开盘价全额成交 → 建仓可行性与收益偏乐观。
  - 实测：`backtest-jwzz_cross-20261209-160018.json` 里
    600589（2024-01-03，占比 20.84%）、603030（2023-12-28，占比 14.65%）
    两笔即属此类：当天 `open=high=low=close`、涨幅约 5.07%、成交额极小
    （13.9 万 / 13.0 万元）→ 按 10% 算不是一字板，按 5% 算是一字板。
  - **为什么现在做不到**：ST 名单取自**当前** `stock_meta` 名称
    （`stock_meta` 更新于 2026-11-30），历史上是 ST、后来摘帽的票
    （600589 现名「大位科技」、603030 现名「全筑股份」）**查不出来** →
    要区分历史 ST 必须有**历史 ST 名单**（当前无此数据源）→ **已确认暂不实现**。
  - 因此**只能靠声明规避**：写分析报告时按
    `rules/data-analysis.md` §四之二 显式声明「未覆盖历史 ST 5% 幅度」，
    不把涨跌停相关结论说成准的（规则区已写明这条要求）。
  - 若将来拿到历史 ST 名单：判定口径仍要在 `core/limit_price.py` **一处**实现
    （按日期 + 板块取幅度），不要在策略层或统计层另写一份。

- [ ] **5. 历史 ST/\*ST 生效区间表（触发时间段）—— 当前不做，先挂待办**
  - 背景：回测范围现在只按**当前** `stock_meta` 名称判定 ST/\*ST
    （`strategies/core/universe.py:303`，前视偏差已显式声明），拿不到
    「某代码何时被实施 ST/\*ST、何时撤销」的生效区间 → 中途才戴帽的票
    会被整段历史纳入，无法做真正的 point-in-time 剔除。
  - 数据源结论（2026-12-14 核对）：Tushare `pro.namechange()` 的输出
    `start_date/end_date/change_reason`、`pro.st()` 的 `imp_date/st_type`、
    `pro.stock_st(trade_date=...)` 可取历史；但**当前无 Tushare 资源**。
    AKShare `stock_zh_a_st_em()` 只有当日快照；`stock_info_change_name()`
    只有名称序列、无起止日/原因；`stock_info_sz_change_name()` 文档标注
    暂无上交所数据 → **不能冒充完整历史区间表**。
  - 目标：若将来要做，以上交所/深交所/巨潮公告为权威源，抽
    `ann_date / effective_date / end_date / event_type / name_before /
    name_after / reason / source_url`，展开成 `st_interval`；用当前
    `stock_zh_a_st_em()` 校验最新状态；覆盖率不足必须中止，不得静默当
    「本来就没有 ST」。判定统一收敛到 `core/` 单一来源，口径变更 bump
    `universe.SPEC_VERSION`。
  - 验收：① 随机抽 20 只历史戴帽票，公告生效日与区间逐条一致；
    ② `stock_zh_a_st_em()` 当前名单与区间表最新状态一致；
    ③ 回测报告写出状态源、覆盖率与不可比标记；
    ④ 未覆盖时回测中止并给可操作下一步。
