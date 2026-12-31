# 变更日志

所有重要变更记录于此，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [未发布]

### 新增（PIT 财报落盘管线，2026-12-29）

- 新增 `core/financial_pit.py`（PIT 对齐唯一口径：`announce_date < day`、
  `0 <= lag <= 180d`、同期取最晚公告日、核心字段缺失回退）、
  `core/financial_store.py`（`state/financial_reports.db` 落盘与逐票同步状态）、
  `features/system/financial.py`（显式刷新、断点续跑、45s 超时、失败根因可见）与
  `GET/POST /api/system/financial/status|refresh`；`financial_reports.db` 纳入
  `core/db.py` / `features/system/integrity.py` 的 `_meta` 校验。
- 数据源实测（16 只，4 线程 71.7s，15/16 成功）：东财
  `stock_profit_sheet_by_report_em` 含 `NOTICE_DATE`，近年公告滞后 25~87 天
  → 不可用 `REPORT_DATE` 当可用日；新浪 `stock_financial_abstract` 无公告日期，
  巨潮 `stock_zh_a_disclosure_report_cninfo` 返回 `JSONDecodeError`。
  已知边界：重述前视（只给当期最新值）、当前在市清单的幸存者偏差、金融业缺收入列。
- `test_financial_pit.py` 14 项全通过；3 只真实票临时库冒烟 3/3 成功 280 行，
  2026-10-30/31 仍见 Q2、11-02 才切 Q3。本分支仅数据底座，不含财报策略。
  详见 `docs/financial-pit-proposal.md`、`docs/database.md` §3.5。

- **策略端按需求分档数据预检（2026-12-29，`feat/financial-pit` 续）**：
  `@strategy(..., requires_data=(...))` + `strategies/core/data_requirements.py`
  统一 `bars` / `pool` / `shareholders`（流通股本 + 前十大流通股东锁仓，当期快照非 PIT）/
  `financial`（PIT，`announce_date < end`）四档，`run_backtest` 与 `run_recommend` 共用；
  原 `_require_pool` 收敛为 `pool` 一档兼容入口。缺档抛 `DataRequirementUnavailable`
  → HTTP 400 统一错误体 + 可执行下一步，禁止静默产出 0 笔信号；未声明的 33 套既有策略
  不受影响。逐档状态落 `scope.data_requirements`，`GET /api/strategies` 暴露 `requires_data`。
  `test_data_requirements.py` 7 项与相关回归共 50 项全通过；见
  `docs/financial-pit-proposal.md` §七、`backend_fastapi/strategies/ARCHITECTURE.md`。
- **下载页新增 PIT 财报状态卡（`launcher/DownloadPage.cs`，2026-12-29）**：
  形态同锁仓系数卡，读 `/api/system/financial/status` 显示落盘行数/只数/失败数/
  上次更新时间；按用户反馈迭代为「一次拉完剩余股票，且不另写独立进度」——
  按钮改为 `kind=financial` 后台下载任务（`features/download/service.py`），
  进度、暂停/继续/重试失败项全部显示在主进度条上，已成功票跳过、失败票重试，
  4 线程约 6~7 小时；旧版同步刷新在跑时拒绝并发建财报任务。
  `  test_download_financial.py` 5 项、`csc.exe` 编译校验与
  `test-launcher-conventions.ps1` 通过；按用户选择，运行中的 `stockpool.exe` 暂未替换。
- **PIT 财报时间窗对齐基础日 K（2026-12-30）**：按用户要求，财报不再落上市以来
  全历史，改为只落**公告日 ≥ 日 K 起始年份**（`start_date`，下载页传 `DlStartDate()`，
  默认 `DEFAULT_HISTORY_YEARS` 年前的 `YYYY-01-01`；本机 2020-01-01）的报告；
  按公告日而非报告期末裁，避免窗口起点年初的财报空窗，PIT 可见性仍由
  `core/financial_pit.py` 判定。`kind=financial` 与 `/api/system/financial/refresh`
  均支持 `start_date`，已有远超窗口的旧行按同一口径清理。

### 回测验证补录

- **VCP 收尾两项（2026-12-24，打乱排序 5 轮 + 三档过滤漏斗，未改代码/参数）**：
  同池 seed `20261224` 1000 只、V4 默认参数，进程内把通过形态且 `score≥70` 的候选分
  随机化为 `U[70,100)`（候选集合/持有/卖出/成本全不变）：day 基线与 2 个随机种子、
  week 基线与 1 个随机种子**净值逐位一致**（`8900fe846298eeb4` / `c54462a8f3dce9cb`）
  → 形态候选稀缺，排序器几乎不做取舍，质量分排序无价值。
  漏斗同池统计：day 680,410 根→192 形态通过（0.0282%）、week 146,348→12（0.0082%）、
  month 34,766→**0**；月档淘汰集中在 `not_stage2_ma` 20,060（57.7%）、
  `ma_insufficient` 7,830（22.5%）、`last_too_deep` 3,691（10.6%）、
  `not_contracting` 2,945（8.5%），后段量能/突破过滤全部 0 触达 → 月档 0 笔为前段结构性卡死，
  非故障。`min_score=70` 在 day/week 档也从未真筛掉票（`score_lt_70=0`）。
  三道闸与漏斗全闭合，VCP 全族维持**观察级、不设默认**；
  月档若要保留须放宽形态参数并 bump `version`（另立方案）。
  详见 `docs/vcp-report.md` §七、`docs/vcp-strategy-proposal.md` §五、`docs/README.md` 同步。

- **② 高换手族「降换手」单变量对照（2026-12-24，13 轮，未改代码/参数）**：
  4 套策略共用 1000 只固定池 `rnd1000_668d5ff3`、`2023-12-23~2026-12-23`（726 日）、
  `2026-12-18.b` / `173de8d0`、同开关同成本，每组仅动一个降换手旋钮。
  `alpha191_topn` 的 `rebalance=1/5/10/20` 是**唯一单调有效**的旋钮：
  换手 118.71→22.54（−81%）、成本占比 42.89%→14.52%、夏普 −2.863→−1.143→−0.768→−0.243，
  但降到底仍为负夏普且三年全负 → 成本是大头，信号本身无正期望，继续拉长只趋近空仓；
  `vol_breakout` / `bias_revert` / `ma_cross` 减小 `top_n` **均不降换手**
  （年换手反升 167→255 / 72→131 / 44→63），夏普仍深度为负。
  → 参数扫描无法把高换手负期望族救回正夏普；要降换手必须改持有/退出机制并 bump `version`
  （另立方案，不属参数扫描）。四族均维持观察级/排除、不设默认。
  详见 `docs/alpha191-report.md`、`docs/vol-breakout-report.md`、
  `docs/bias-revert-report.md`、`docs/ma-cross-mean-revert-report.md` 各自补录，
  `docs/README.md` 同步。

- **`rpv_topn` 只读信号层 IC / 十分位分层 / Alpha191 相关性诊断（2026-12-24）**：
  4026 只合格池（有效 4003 只 / 704 个有效 IC 日）、hfq、`window=20`，
  `score=RANK(−RPV)`。Pearson IC（次日 `ret_cc`）+0.00633（t=2.282）、
  秩 IC +0.02784（t=8.645）、对齐 T+1 开盘买/次日开盘卖 +0.00593（t=2.273）
  → 原始 RPV 方向正确的负 IC 成立但极弱；**周频 IC 转负 −0.01481（t=−2.249）**。
  十分位 Q1 −0.0024%、Q2~Q10 全部 +0.051%~+0.087%（Q10 +0.0785% < Q9 +0.0873%），
  `Q10−Q1` +0.0809%（t=2.757）→ 价值集中在**避开 Q1** 而非选出 Q10，
  从信号层独立印证 §9.5 打乱排序结论。与 Alpha191 合成分 Spearman −0.1117
  （非同一信号），但与 `alpha_016` +0.2000（100% 日为正）、`alpha_052` −0.2941。
  本节为信号层诊断、不含成本/涨跌停/ST 约束，分层收益不是回测净值。
  RPV 维持**不设默认、停止日线 Top10 调参**。详见 `docs/rpv-report.md` §十，
  `docs/README.md` 同步。

- **P3-1 `sar_flip` / `turtle_breakout` 首轮 + VCP V4 day 同参复现（2026-12-24，4 轮，未改代码/参数）**：
  与 `dmi_adx` 同口径同池（`2023-12-23~2026-12-23`、726 日、7 项排除后 4026 只、
  `2026-12-18.b` / `173de8d0` / `bb6b763d`）：`sar_flip` 2973 笔、夏普 −5.880、
  总收益 −92.38%、回撤 −92.73%、年换手 83.24、成本占初始资金 39.80%、
  平均持有 1.04 天（「SAR 翻到价格上方」卖出 2950 笔）；`turtle_breakout` 2023 笔、
  夏普 −6.685、−93.49%、−93.61%、年换手 56.33、成本 26.20%、平均持有 1.27 天
  （「海龟跌破出场通道」1940 笔）。两策略亏损集中 2024，与 `dmi_adx`（−1.570）同向 →
  **P3-1 全族排除、不设默认、不进三道闸**。VCP V4 day 档 seed `20261224` 池两次复现
  与 #61 §6.2 逐位一致（`equity_sha=8900fe846298eeb4`、93 笔、夏普 −0.3074）→
  #61 引擎确定性闸已过，仅打乱排序与月档漏斗未做。
  详见 `docs/dmi-sar-turtle-proposal.md` §六补录与 `docs/vcp-report.md` §6.4，
  `docs/README.md` 同步。

- **`rpv_topn` 三道闸验证（2026-12-24，14 轮后台补跑，未改代码/参数）**：
  固定 `2023-12-23~2026-12-23`、7 项排除（4026 只）、`2026-12-18.b` / `173de8d0`。
  ① 同参复现：`repro_1`=`repro_2`=用户 `093844` base 净值逐位一致
  （`equity_sha=35ffaac0e4c181ef`，336 笔、夏普 +0.305）；
  ② 剔除项逐项拆解：少剔任意单项夏普仍在 0.271~0.316，全不剔（用户全池 `094220`）
  才降到 −0.053 → 差额来自多项叠加的横截面效应，非某一项值钱；
  ③ 5 组 1000 只随机池：夏普 +0.105 ± 0.155（4 正 1 负，跨零）；
  ④ 同池打乱排序：+0.284 vs 基线 +0.305，仅差 0.021 → **RPV 打分排序无独立选股价值**。
  结论：RPV 不设默认、停止沿默认参数堆换池；仅建议先做只读 IC/分层诊断。
  详见 `docs/rpv-report.md` §九，`docs/README.md` 同步。

- **#61 VCP V3/V4 同池 A/B 与换池配对验证（2026-12-24，9 轮，未改代码/参数）**：
  走 `backtest.run_backtest` 生产引擎，4 组 1000 只随机等规模池（seed `20261224~27`），
  `2023-12-21~2026-12-21`，统一 `version=4`、`SPEC_VERSION=2026-12-18.b`、
  `spec_signature=173de8d0`、成交模型 full strict ST-aware。
  唯一变量 `judge_period` 的同池 A/B：`day` 93 笔夏普 −0.307 / `week` 9 笔 −0.166 /
  `month` 0 笔（第 4 次复现「无信号」）；旧报告「周档明显弱于日档」因混了 V2→V4 两变量，
  在干净 A/B 下**未复现**，降级为单池观察。4 池分布：day 夏普 −0.004 ± 0.437
  （−0.348~+0.595）、week −0.255 ± 0.404（−0.636~+0.275），池间离散远大于周期效应 →
  单池净值是抽样产物。V4 同参复现、同池打乱排序与月档漏斗仍未做，VCP 全族维持**观察级**。
  详见 `docs/vcp-report.md` §六，`docs/vcp-strategy-proposal.md` §五与 `docs/README.md` 同步。

### 口径修正

- **`stock_rotation` 的 `requires_pool` 改为 `False`（2026-12-23，用户拍板）**：
  TODO P3-2 原写 `requires_pool=True`（指定标的池），但编排层
  `strategies/core/backtest.py::_require_pool` 据此预检池历史须覆盖回测结束日，
  本机 `pool_members` 仅 `2026-08-31 ~ 2026-09-11`（11 天），导致结束日
  2026-12-28 的回测直接 `RuntimeError` 中止，而其余 32 套策略皆为 `False`。
  改为 `False` 后与其余策略一致走默认 `interval_data` 池并声明幸存者偏差；
  版本维持 1（此前无任何成功回测报告）。`docs/stock-rotation-proposal.md` §四、
  `docs/README.md` 与 `test_stock_rotation.py` 同步。

- **ST/\*ST 动态剔除改为策略层前置过滤**（`SPEC_VERSION` 2026-12-18.a → 2026-12-18.b，
  报告 schema `/11` → `/12`）：原 `/11` 在成交层拦建仓，被拦的 ST 票会进
  `build_failures`（成交表显示「买不进」），排序策略也不会补位。现改为在策略生成信号、
  排名/截断之前从**新买入候选**里过滤：ST 票不进成交表/失败表，排名策略由下一名补位；
  已持有票不因戴帽被前置过滤强制卖出，仍按卖信号 + 当日 ST 幅度处理。
  统一入口 `strategies/core/st_filter.py`，所有涉及买入候选的策略已接入并 bump 版本；
  `st_dynamic` 字段改为 `mode=prefilter / prefiltered_candidates / codes`。
  `st_build_mode=half` 实验档不前置过滤，继续在成交层减半。`test_st_dynamic_exclude`
  改为前置过滤契约（含“已持有票保留”），全量单测与插件注册通过。
  ⚠️ `/11` 旧报告是成交层拦截，与 `/12` 新报告不可直接对比。

### 新增

- **`stock_rotation` 个股动量轮动 V1（已实现未回测）**：P3-2（TODO 最后一条），
  落 `formulas/momentum.py`（`momentum = close[t]/close[t−window]−1`，Series/面板
  同口径、窗口不足或零分母 → NaN、无前视）+ `strategies/stock_rotation.py`
  （`id=文件名`、`version=1`、`requires_pool=True`；默认 `momentum_window=60`、
  `top_n=10`、`exit_mult=3` 即 Top30 出、`rebalance=20`、`position=1`，
  固定等权、ST 前置过滤）+ `test_stock_rotation.py`（7 项）+
  `docs/stock-rotation-proposal.md`。
  组合逻辑直接复用 `strategies/core/topn.py::topn_rebalance_signals`（与
  `alpha191_topn` / `rpv_topn` 同一滞回骨架，单测验证同 scores 下目标组合逐位一致），
  面板抽取复用 `formulas/panel.py::panel_from_bars`，不另写第二份排序/滞回代码。
  ⚠️ `requires_pool=True` 触发 `strategies/core/backtest.py::_require_pool` 预检：
  池历史须覆盖回测结束日，本机当前仅 `2026-08-31 ~ 2026-09-11`（11 天），
  长区间需先在「股票池」页同步覆盖区间的池历史，或把结束日改到覆盖范围内
  （不静默降级成 `interval_data`）。`test_stock_rotation` 7/7、
  `test_alpha191_topn` / `test_rpv_topn` 共用骨架全绿、`indicators.golden` 逐位一致、
  `test_conventions` 5/5；全量 517 项唯一失败是既存 `test_market_symbol`
  （`810011`/`810014`），无关。`todo/strategy-candidates.md` 删除 P3-2，
  观察级、不设默认；`docs/README.md` 同步。

- **P3-1 `dmi_adx` / `sar_flip` / `turtle_breakout` 三套趋势信号层 V1（已实现未回测）**：
  先落方案 `docs/dmi-sar-turtle-proposal.md`，再下沉三份中立纯计算内核（单一来源）：
  `formulas/atr.py`（TR + Wilder RMA 平滑 + `atr_wilder`）、`formulas/dmi.py`
  （+DM/−DM/+DI/−DI/DX/ADX，ADX 首个有效下标 `2p−2`）、`formulas/sar.py`
  （Wilder 抛物线 SAR，区分当日生效 `sar` 与次日生效 `sar_next`、AF 上限）。
  从 `strategies/ma_cross.py` 抽出 `strategies/core/state_portfolio.py`
  （`build_state_matrices` + `state_portfolio_signals`：统一交易日轴、ST 前置过滤、
  整组重发、掉出显式发 0；`ma_cross` 改为调用它、行为逐位不变、版本维持 1）。
  三套策略 `version=1`、category=趋势、id=文件名、固定等权、ST 前置过滤：
  `dmi_adx`（+DI>−DI 且 ADX>阈值并上升进、`+DI<−DI` 或破阈值出，ADX 排序）、
  `sar_flip`（升态买/降态卖，离 SAR 距离排序）、`turtle_breakout`（前 N 日高进 /
  前 M 日低出，**ATR 仅用于突破强度排序与 meta，不做 ATR 仓位**）。
  `test_dmi_sar_turtle.py`（14 项，含 TR/Wilder/DMI/SAR 手算对拍与共用骨架一致性）+
  `test_ma_cross` 11/11、`indicators.golden` 逐位一致、`test_conventions` 5/5；
  全量 510 项唯一失败是既存 `test_market_symbol`（`810011`/`810014`），无关。
  `todo/strategy-candidates.md` 删除 P3-1，观察级、不设默认；`docs/README.md` 同步。

- **`rpv_topn` RPV 价量相关性因子 TopN V1（已实现未回测）**：P2-2，落
  `formulas/rpv.py`（20 日滚动 `CCOIV`=日内涨跌 vs 日内量、`COV`=隔夜涨跌 vs 昨日量，
  各自横截面 z 标准化相减得 `RPV=z(CCOIV)−z(COV)`；打分 `RANK(−RPV)`，越小越靠前）+
  `strategies/rpv_topn.py`（id=文件名、version=1；默认 Top10/Top30 出/rebalance=20/window=20）+
  `test_rpv_topn.py`（8 项全绿）+ `docs/rpv-proposal.md`。
  **共用骨架收敛**：从 `alpha191_topn.py` 抽出 `strategies/core/topn.py::topn_rebalance_signals`
  （排序、ST 前置过滤、老持仓先占槽滞回、整组重发、exit_type 落痕、checkpoint），
  `alpha191_topn` 改为调用它（行为不变，版本维持 1）；滚动相关 / 横截面 rank /
  z 标准化 / 面板抽取统一收敛到 `formulas/panel.py`（`alpha191.py` 与 `rpv.py` 共用）。
  日线近似显式声明：无开盘集合竞价换手率（日内量用全天量）、无流通股本表（量代换手率）、
  无分钟数据（不做 SRV 聪明版）、无 PIT 市值（不做中性化）；预热只需 `window+2`（默认 22 根），
  不像 Alpha191 固定 167 根。研报多空对冲收益不得当本项目预期，未做 IC/分层与回测，
  观察级、不设默认；`todo/strategy-candidates.md` 删除 P2-2，`docs/README.md` 同步。

- **`alpha191_topn` Alpha191 价量因子 TopN V1（已实现并完成首轮回测）**：P2-1，落
  `formulas/alpha191.py`（四因子 045/043/016/052 + 横截面百分位 rank + 等权合成）+
  `strategies/alpha191_topn.py`（TopN 滞回 + 全量重发 + ST 前置过滤 + 退出类型落痕）+
  `test_alpha191_topn.py`（11 项全绿）+ `docs/alpha191-proposal.md`。
  VWAP 口径下沉到 `formulas/market.py::vwap_series`，`indicators/data.py::get_vwap`
  改调同一函数，`python -m indicators.golden` 逐位一致——不在策略里另抄一份。
  因子原文经 JoinQuant / BigQuant 交叉核对：`RANK` 为当日横截面百分位，
  `CORR/TSMAX/MEAN/SUM` 为逐票时间序列；`alpha_045` 需 150 日均量 + 15 日相关，
  预热期较长。Top12 进、Top36 出（退出线倍数可调）；**老持仓先占槽**，
  剩余槽位才给排名更好的新候选，避免滞回被新票挤成每日重排。
  `factor` choice 支持单因子诊断；`sell_meta.exit_type` 区分
  `factor_drop`（超退出线）与 `cap_drop`（槽位不足）。
  `todo/strategy-candidates.md` 删除 P2-1；11 项单测、golden 逐位一致、
  `test_conventions` 5/5 通过。首轮已回测、观察级、不设默认；`docs/README.md` 同步。

- **`vol_breakout` 量价突破族 V1（已实现并完成首轮回测）**：P1-1，落
  `formulas/vol_breakout.py`（四选一纯计算：long_breakout / dryup_breakout /
  dry_low / vol_rise + 统一状态机；均线复用 `formulas.market.moving_average`）+
  `strategies/vol_breakout.py`（id=文件名、version=1；组合权重整组重发 + ST 前置过滤）+
  `test_vol_breakout.py`（11 项全绿）+ `docs/vol-breakout-proposal.md`。
  口径要点：① 缩量横盘用**固定窗口前高/前低 + 段量萎缩**，不用相邻 high pivot 配对
  （后者 ceiling 被后续高点覆盖、突破日反无箱体可依，实测踩坑后改）；② 地量地价用
  「此前窗口内出现过地量地价 + 当日放量反弹」，因反弹日量已放大不再满足地量；
  ③ 四种信号共用止损/最长持有退出，`vol_rise` 另有放量滞涨退出。
  golden 一致、约定 5/5；全量 472 项唯一失败是既存 `test_market_symbol`
  （`810011`/`810014`），无关。**首轮仅 `long_breakout` 已回测**（见分析段与
  `docs/vol-breakout-report.md`）；其余三档 + 与 VCP 同池对照 + 换池 + 打乱未做，
  观察级、不设默认。按 `todo/` 约定删除 P1-1 条目。
- **`bias_revert` BIAS 乖离率回归 V1（已实现并完成首轮回测）**：P1-2，落
  `formulas/bias.py`（BIAS 序列 + 事件驱动状态机，均线复用 `formulas.market.moving_average`）+
  `strategies/bias_revert.py`（id=文件名、version=1；组合权重整组重发 + ST 前置过滤）+
  `test_bias_revert.py`（10 项全绿）+ `docs/bias-revert-proposal.md`。
  口径：负乖离 `bias ≤ −8%` 后**回升穿越**才买，正乖离 `bias ≥ +8%` 或跌破 MA200 卖；
  排序强度 `max(0, −bias)`（负乖离越深越靠前）；`use_trend_filter=yes` 时趋势过滤
  **同时拦入场与退出**（探针发现初版只拦退出，已修）；`sell_meta.exit_type` 从第一版
  区分 `kernel_exit` 与 `rank_drop`，避免 P1-1 那种归因混写。
  与 `mean_revert` 的 BOLL 下轨回升同族：单测验证"有重叠但不是另一份副本"，
  回测后仍须做目标持仓 Jaccard 诊断，不得当独立 alpha 叠加。
  `todo/strategy-candidates.md` 删除 P1-2；`test_bias_revert` 10/10、
  `python -m indicators.golden` 逐位一致、`test_conventions` 5/5 通过。
  首轮已回测、观察级、不设默认；`docs/README.md` 同步。

- **P0-1 / P0-2 初版回测报告** `docs/ma-cross-mean-revert-report.md`：只读两份已落盘报告
  （`backtest-ma_cross-20261222-093717`、`backtest-mean_revert-20261222-095535`），未启动回测。
  同池同区间（4025 只、725 日、`spec 2026-12-18.b`/`173de8d0`、`pool 72a9cf79`、schema `/12`），
  但策略逻辑与参数全不同 → **非单变量 A/B，全部观察级、不设默认**。
  `ma_cross`：1039 笔、夏普 −3.451、回撤 −85.07%、成本占初始资金 16.31%（最低佣金占七成）、
  三年每年负；`mean_revert`：9 笔、夏普 +0.126、回撤 −44.24%、2025 单年 +35.66% 后转负，
  样本远低于事件驱动下限。附阶段拆分、逐笔集中度与「shares=0 是平仓后剩余股数」自查结论；
  下一步先做量能/趋势开关单变量 A/B、换池配对与打乱排序，并核对 70 笔卖出归因串味。

- **指标振荡器公式下沉 `formulas/oscillators.py`**：`indicators/boll.py` / `rsi.py` /
  `kdj.py` 改为只做展示包装，BOLL（rolling mean + std ddof=0）、RSI（Wilder ewm）、
  KDJ（RSV + 固定 1/3 平滑）三份公式原样搬到内核，与策略 `mean_revert` 共用一份；
  CCI 经典口径（TP/MA/MD=窗口内绝对偏离均值，MD=0 → NaN）同住该内核（无副图指标）。
  `python -m indicators.golden` 数值**逐位一致**，无需更新基准；
  `test_mean_revert.test_kernel_matches_old_inline_bitwise` 锁死逐位一致。

- **`mean_revert` 超卖反弹 V1（已实现未回测）**：P0-2 均值回归，落
  `strategies/mean_revert.py`（id=文件名、version=1；`signal` choice 四选一：
  BOLL/RSI/KDJ/CCI）+ `test_mean_revert.py`（13 项全绿）+ `docs/mean-revert-proposal.md`。
  口径：**超卖后回升穿越阈值才入场**（不是「正在超卖就买」），超买/KDJ 死叉退出，
  可选 MA200 趋势过滤（默认开，入场需在均线之上、跌破也退出）；组合权重整组重发、
  ST 前置过滤接入。Candidates 为空时仍走「掉出显式发 weight=0」，避免全部持仓同日
  退出时卖单丢失（与 `ma_cross` 同一处坑）。golden 一致、约定 5/5；全量 461 项唯一
  失败是既存 `test_market_symbol`（`810011`/`810014`），无关。
  **未回测**：四种信号横向对照 + 趋势开关单变量 A/B + 换池 + 打乱排序未做，
  观察级、不设默认。按 `todo/` 约定删除 P0-2 条目。

- **`ma_cross` 双均线 + 量能过滤 V1（已实现未回测）**：P0-1 趋势跟踪样板，落
  `formulas/ma_cross.py`（金叉/死叉状态、量比与强度纯计算；均线复用
  `formulas.market.moving_average`）+ `strategies/ma_cross.py`（id=文件名、version=1；
  组合权重、整组重发、ST 前置过滤）+ `test_ma_cross.py`（11 项全绿）+
  `docs/ma-cross-proposal.md`。口径：金叉进、死叉出、中间持有不每日重选；
  **放量确认（vol>1.5×MA20）与 MA200 趋势过滤只作用于入场**（默认量能开、趋势关），
  过滤不通过的金叉等下一次；已建仓票不受过滤影响，跌出前 N 或死叉才显式发 weight=0。
  实现时避开「全部持仓同日退出、候选为空提前 continue 导致 weight=0 发不出」的坑
  （`macd.py` 同类问题未修、不在本次范围）。单测 11/11、约定 5/5、golden 一致；
  全量 448 项唯一失败是既存 `test_market_symbol`（`810011`/`810014`），无关。
  **未回测**：同池量能 A/B + 换池配对 + 打乱排序未做，观察级、不设默认。

- **`macd_divergence` V1 → V2（已实现未回测）**：按用户要求加两项并 bump version：
  ① `judge_period`（day/week/month choice）控制形态判定周期，周/月线走
  `data.resample_bars_df` → `core/periods` 合样，**回测引擎仍日线**；
  根数按周期换算（cross_lookback 5→1/1、exit_ma 20→4/3 保底），day 档保持 V1 逐位行为；
  ② `top_n=0` = 不限槽位（当日触发候选全买、`w=position/持仓数` 动态等权），
  `top_n>0` 保持固定槽位。14 项单测全绿（新增周期注册 / week 合样 / top_n=0 全买 Σw=1），
  golden 一致；全量 435 项唯一失败是既存 `test_market_symbol`（`810011`/`810014`），无关。
  三档同池 A/B + 换池配对未做，观察级、不设默认。详见 `docs/macd-div-proposal.md` §五之一。

- **新增 `macd_divergence` 策略（V1，已实现未回测）**：MACD 底背离抄底，落
  `formulas/macd_div.py`（因果 zigzag 谷 + 背离判定 + 卖出判定纯计算）+
  `strategies/macd_divergence.py`（文件名即 id，version=1；复用 `formulas.macd.macd_series`
  与副图指标同一份）+ `test_macd_divergence.py`（11 项全绿）+ `docs/macd-div-proposal.md`。
  口径：股价一谷比一谷低而 DIF 不创新低抬升、DIF 需零轴下（假背离过滤）、
  第二个谷后 DIF 上穿 DEA 金叉买入；金叉时点口径为「谷确认日判定 + 金叉在谷位之后窗口内」
  （否则会漏掉谷底次日就出现的金叉，已单测锁死 117/118 日因果性）；
  持有到止损（谷底）/死叉/跌破 MA20，不每日重选。
  **未回测**：换池配对 + 同池打乱排序未做，观察级、不设默认。
  MACD 计算已在 `refactor/macd-single-source` 下沉为单一来源（本分支基于其合并后的 main），
  指标 golden 数值完全一致、无需更新；全量 432 项唯一失败是既存 `test_market_symbol`
  （`810011`/`810014` 前缀），与本次无关。

- **ST/\*ST 剔除升级为「当日视角动态」（`SPEC_VERSION` 2026-12-15.a → 2026-12-18.a）**：
  原口径只在基准日（区间起点）判一次 ST、整票剔除 → 区间中途戴帽的票仍可能在戴帽后
  被买入（实测截面里 ST万邦/\*ST三房/ST信源等在 2026-04~05 戴帽后仍进持仓）。
  新口径 = 范围层基准日整票剔（不变）+ **成交层当日视角逐日拦建仓**：
  `stats.compute` 新增 `st_exclude`（由 `scope.exclude` 含 `st`/`star_st` 传入），
  复用同一份 `core/st_intervals.st_day_types` 按组合交易日轴逐日判，戴帽日起不再建仓；
  **已持有票不强制平仓**，仍按策略卖信号 + 当日 ST 幅度（±5%/±10%）成交。
  判定无前视、无开关（勾了 `st` 即生效）。报告 schema /10 → /11 新增 `st_dynamic`
  （enabled/skipped_builds/skipped_weight）与索引字段，`scope.note` 显式声明两段语义；
  未启用时计数恒 0、与旧口径逐位一致。新增 `test_st_dynamic_exclude` 4 项覆盖
  （默认关闭/戴帽后拦建仓/戴帽前正常建仓/持有票戴帽后仍可卖），全量单测通过。
  ⚠️ 口径语义变更 → 新旧报告不可直接对比；`810011`/`810014` 的 `market_symbol`
  前缀不一致是既存独立问题（估值模块新代码段缺口），本次未触及。

- **新增 `jwzz_cross_all_asym` 策略（v1，上下穿阈值可分别调）**（JWZZ 抄底全量等权 +
  上穿 `buy_threshold` 买 / 下穿 `sell_threshold` 卖，两条线独立；默认均 −150 即对称退化）：
  两条穿越线都来自同一份 `formulas/jwzz.py`（同 bars/period/smooth，仅 threshold 不同），
  `up` 取买线面板、`dn` 取卖线面板，`val`/`bar` 两面板逐位相同；VALUE 门槛只掩 `up`。
  发单仍交共用的 `build_full_signals`，策略层不维护 `held`。`max_buy_value` 可切
  VALUE 底座 −140 / 无门槛底座 2000。
  **等价性已验证**：卖线=买线且无门槛时与 `jwzz_cross_all` 逐条信号全等、
  卖线=买线且 VALUE=−140 时与 `jwzz_cross_all_value` 逐条全等；
  插件注册 / `test_conventions` / 26 个单测全过。
  卖线扫描 + 换池共 25 份（买线 −150 / VALUE −140）见 `docs/jwzz-asym.md`：
  晚卖单调变差、早卖 −130~−110 单池平台（峰值 −120），但**换池后夏普 1.098→≈0、
  1 组转负 → 池特异、换池闸未过、不设默认**。单池观察非已验证 alpha，**未提交**。

- **新增 `jwzz_cross_all_value` 策略（v2，默认 VALUE 门槛 −140）**（JWZZ 抄底全量
  等权 + 买入 VALUE 门槛）：默认 `cp10 / threshold=-150 / smooth10 / position1 /
  max_buy_value=-140`，只买信号日 JWZZ 值（`panel.val`，与诊断 meta.value 同源）
  ≤ −140 的刚上穿票，卖出仍按下穿；门槛只作用于买入，不影响整组重发与卖出：
  在策略文件内把不达标的上穿事件从面板 `up` 矩阵掩掉，再交给原封不动的
  `build_full_signals`（共用内核零改动）。
  **定档过程**：起点是 2026-12-17 诊断 post-hoc（`value<=-145` 组 13 笔 /
  +10.97% / 胜率 69%）；随后单变量扫描 −150/−145/−140/−135（3 年两池 + 6 年单池），
  再 6 年两档随机换池配对各 10 组（同池种子 20261217）：两档均 10/10 正夏普，
  `−140` 逐组 10/10 胜过 `−145`（夏普均值 1.002 vs 0.881、笔数 34.7 vs 23.1）。
  据此 **v1 默认 −145 → v2 −140、版本 bump v1→v2**。仍是**跨池稳健的正面观察，
  非已验证 alpha**：少样本（每组 28~42 笔）、6 年成本占比偏高、持仓 20~40 只
  未过闸；详见 `docs/jwzz-dip.md` §10。
  新增 `test_jwzz_hold.TestJwzzCrossAllValue` 覆盖门槛只挡买、不挡卖、整组重发、
  关门槛与基线逐位一致、注册校验、默认门槛锁定 −140。

### 分析

- **新增 P3-2 个股动量轮动首轮回测报告 `docs/stock-rotation-report.md`（2026-12-23，1 份）**：
  只读 `backtest-stock_rotation-20261223-125849.json`（`momentum_window=60, top_n=10,
  exit_mult=3, rebalance=20, position=1`，4026 只/726 日 `2023-12-23~2026-12-28`，
  `spec 2026-12-18.b`/`173de8d0`/`pool 47b6de46`，`interval_data`），未启动新回测。
  148 笔有效交易、总收益 −44.60%、年化 −18.54%、夏普 −0.464、回撤 −48.24%
  （2026-12-18）、年换手 13.69、成本占初始资金 7.54%（年拖累 2.62%）、
  平均持仓 31.56 天、资金利用率 55.18%、Alpha −0.186 / Beta 0.540 / IR −0.675；
  等权全池基准 +27.83%。阶段拆分：2024 全年 −36.12% 与 2026H2 −17.71% 两段重亏，
  2025H2/2026H1 弱正但仍跑输全池。117 笔 `factor_drop` / `cap_drop=0`；
  交易胜率 43.24%、单笔期望 −3.32%、Top5 盈利仅 +21,596、Bottom5 −16,936
  → 普遍性负期望，非集中度事故，回加成本仍亏约 −37% 亦非费用主导。
  `data_errors` 空、`build_failures=40/40`（abnormal 36 + limit_up 4）未截断、
  `tradable_ratio=1.0`；51 笔明细 `buy_reason=""` 为引擎补单归因缺口。
  与 `rpv_topn` / `dmi_adx` 结束日差 5 天且 `pool_signature` 不同，不可直接对比。
  148 笔低于 300 笔样本下限，三道闸与参数扫描未做，观察级、不设默认；
  `docs/README.md` 与 `docs/stock-rotation-proposal.md` 状态同步。

- **新增 P3-1 DMI/ADX 趋势确认首轮回测报告 `docs/dmi-adx-report.md`（2026-12-23，1 份）**：
  只读 `backtest-dmi_adx-20261223-103856.json`（`period=14, adx_min=20, top_n=20,
  position=1`，4026 只/724 日 `2023-12-23~2026-12-23`，与 `rpv_topn` 同
  `spec 2026-12-18.b`/`173de8d0`/`pool 035b0cac`、同费率与基准），未启动新回测。
  1041 笔有效交易、总收益 −61.84%、年化 −28.49%、夏普 −1.570、回撤 −64.62%
  （2026-12-16 期末仍在谷底）、年换手 33.29、成本占初始资金 20.50%（最低佣金占
  57.8%）、平均持有 7.70 天、Alpha −0.339 / Beta 0.333 / IR −1.562；
  等权全池基准 +27.79%。**三年、六个半年全部为负**，2025 全池 +35.76% 时本策略
  仍亏 −21.96%。归因排除集中度事故（Top5 盈利仅 +14,522、Bottom5 仅 −8,417、
  交易胜率 31.70% → 普遍性负期望）与纯费用问题（回加成本仍深度亏损）；
  `data_errors` 空、`build_failures=149/149`（abnormal 114 + limit_up 35）未截断、
  `tradable_ratio=1.0`；但 12 个 >50% 异常价点待刷新复权，`sell_meta.exit_type`
  全 None 为归因盲点。同口径仅 RPV 一份（每类 1 份，只作这一组观察）；
  `sar_flip` / `turtle_breakout` 尚无回测。观察级、不设默认；`docs/README.md`
  与 `docs/dmi-sar-turtle-proposal.md` 状态同步。

- **新增 P2-2 RPV 价量相关性 TopN 首轮回测报告 `docs/rpv-report.md`（2026-12-23，1 份）**：
  只读 `backtest-rpv_topn-20261223-091651.json`（`top_n=10, exit_mult=3, rebalance=20,
  window=20, position=1`，4026 只/724 日 `2023-12-23~2026-12-23`，
  `spec 2026-12-18.b`/`173de8d0`/`pool 035b0cac`、schema `/12`），未启动新回测。
  327 笔有效交易、总收益 +17.02%、年化 +5.62%、夏普 0.336、回撤 −27.07%、
  年换手 25.65、成本占初始资金 18.77%（最低佣金占成本 39.3%，年拖累 6.53%）、
  Alpha 0.049 / Beta 0.62 / IR 0.084；基准 +27.79%。阶段拆分：2025 全年
  +26.68%（夏普 1.181）独撑，2024 −0.90%、2026 −15.20% 且上下半年全负。
  326 笔 `factor_drop` / `cap_drop=0`，平均持有 20.0 天；逐票 Top5 贡献
  +20,908.51（净利的 122.9%），剔前 5 大盈利票后转负。`data_errors` 空、
  `build_failures=0`、仅 2 次跌停延卖；但 `bad_price_data` 屏蔽 12 个 >50% 异常价点，
  需刷新复权因子后重跑。无同口径同区间对照；与 Alpha191 报告差 1 天/1 只，不可直接比。
  IC/分层与三道闸（复现/换池/打乱）未做，观察级、不设默认；`docs/README.md` 与
  `docs/rpv-proposal.md` 状态同步。

- **新增 P2-1 Alpha191 价量因子 TopN 首轮回测报告 `docs/alpha191-report.md`（2026-12-22，1 份）**：
  只读 `backtest-alpha191_topn-20261222-161429.json`（`factor=all`、`top_n=12`、
  `exit_mult=3`、`rebalance=1`，同池同区间 4025 只/725 日、`spec 2026-12-18.b`/
  `pool 72a9cf79`、schema `/12`），未启动新回测。1953 笔、夏普 −4.432、回撤 −92.69%、
  年换手 100.55、成本占初始资金 34.24%、平均持有 2.29 天；胜率 28.0%、
  profit factor 0.508、期望 −1.47%/笔。阶段拆分三年全负（2024 −62.71%、
  2025 −68.08% 且基准 +35.78%、2026 −38.51%）。
  `data_errors` 非空：固定预热 `need=167` 使 23 只短历史票被跳过（实际约 4002 只入池）；
  `per_stock` 只留 1000/1076；现金约束 4+7 次、异动拦截 88 次、27 条警告。
  `exit_type` 落痕显示 1901 笔 `factor_drop` 亏 87999（约占总亏损 95%），
  `cap_drop` 为 0——老持仓先占槽生效，但退出线太紧、持仓 2.28 天即被排名换掉；
  28 笔卖出归因串味未采信。TODO 要求的 IC/分层诊断未做，直接回测不能当因子有效性证据。
  一份报告一组参数、无单因子对照/同参复现/换池/打乱，全部观察级、不设默认；
  `docs/README.md` 同步。

- **新增 P1-1 量价突破族首轮回测报告 `docs/vol-breakout-report.md`（2026-12-22，1 份）**：
  只读 `backtest-vol_breakout-20261222-113929.json`（`signal=long_breakout`、同池同区间
  4025 只/725 日、`spec 2026-12-18.b`/`pool 72a9cf79`、schema `/12`），未启动新回测。
  2437 笔、夏普 −5.222、回撤 −96.79%、年换手 139.18、成本占初始资金 36.41%、
  平均持有 1.14 天；三年分段全负。`per_stock` 只留 1000/1625 只、逐票归因不完整；
  `shares=0` 是平仓后剩余股数字段语义，非放宽口径。
  ⚠️ 报告初稿曾把 1 日持有归因成「内核 state 逐日重算、退化为次日卖」——已核对源码与
  独立探针更正：`formulas/vol_breakout.py` 是事件进、止损/`max_hold=20` 出，中间持有 20 日；
  高换手来自 `strategies/vol_breakout.py` 每日按 `strength` 重排取 `top_n=10`，
  2413/2437 卖出标为「量价信号退出/跌出前N」。但策略把内核退出与排名退出合并到同一原因，
  精确拆分需补 `sell_meta.exit_type` 后重跑；11 笔卖出归因串味仍未采信。
  一个信号一个池、无同参复现/换池/打乱，全部观察级、不设默认；`docs/README.md` 同步。
- **新增 P1-2 BIAS 乖离率回归首轮回测报告 `docs/bias-revert-report.md`（2026-12-22，1 份）**：
  只读 `backtest-bias_revert-20261222-150841.json`（默认参数 `period=20`/`buy=−0.08`/
  `sell=+0.08`/`trend=yes`、同池同区间 4025 只/725 日、`spec 2026-12-18.b`/
  `pool 72a9cf79`、schema `/12`），未启动新回测。2630 笔、夏普 −1.082、回撤 −46.03%、
  年换手 78.88、成本占初始资金 46.60%、平均持有 2.68 天；胜率 50.6% 却亏损，
  profit factor 0.777。阶段拆分：2024 −14.81%、2025 +2.45%（大幅跑输基准 +35.78%）、
  2026 −36.97%。`per_stock` 只留 1000/1356 只、逐票归因不完整；12 笔区间末未平仓，
  `shares=0` 2618/2630 非放宽口径。
  **`exit_type` 从第一版就拆开，直接定位到问题**：292 笔 `kernel_exit`（正乖离/跌破 MA200）
  亏 72782（胜率 4.8%、均值 −6.81%），2307 笔 `rank_drop` 反赚 30174——亏损来自退出规则，
  不是 `top_n` churn；但 `kernel_exit` 仍合写两种原因，需再拆 `bias_take/trend_break`。
  与 `mean_revert` 入场事件重叠 0/2639，但后者仅 9 笔，**不能据此判定独立**。
  一份报告一组参数、无同参复现/换池/打乱，全部观察级、不设默认；`docs/README.md` 同步。

- **新增 MACD 背离回测报告 `docs/macd-divergence-report.md`（2026-12-21，4 份）**：
  磁盘实际 4 份（用户说 3 份；V1 `160240` + V2 day `170302`/week `171047`/month `171320`），
  全部同池 `cfce8127`、同 spec/成本/引擎口径、完整无错。① **4 份全部负夏普、
  全部跑输基准 +25.9%**（alpha/IR 全负、PF 全 <1、单笔期望全负），本组无可辨识正期望；
  ② **V2 day 最差**（夏普 −2.230、回撤 −45.5%、成本占比 0.371、平均持仓 15 只最多 51，
  `top_n=0` 不限槽位日线把信号稀释成高频试错，1034 笔占 43% 是「跌出组合」而非三类卖出）；
  ③ week −0.805 / month −0.650 稍好但仍负，month 回撤最深 −56.5%、单笔期望 −2.22% 最差，
  「少交易」未换来质量；④ **止损退出四份皆亏**（均值 −3.8%~−10.4%、−2.7 万~−6.8 万）；
  ⑤ **死叉 V1 正贡献 +8.2 万、V2 转负**——但 V1/V2 同时变了 version 与 top_n，
  **非干净单变量**，只能推测「不限槽位降低入池质量」；⑥ 阶段拆分 2026 共同恶化
  （week −26%、month −51%），行情依赖观察。结论：**不设默认、不进现行结论文档**，
  保持观察级；下一步补 V2 day+top_n=10 单变量 A/B、换池配对、同池打乱排序、
  以及「关掉止损/只留死叉」退出条件对照。`docs/README.md` 同步。

- **新增 VCP 回测报告 `docs/vcp-report.md`（2026-12-21，7 份）**：V1→V4 的版本演进 +
  V4 周/月判定周期判读。① **V1→V2 持有逻辑修复成立**（同池 4050 只：持有 1.79→7.27 天、
  824→276 笔、夏普 −0.830→+0.153、回撤 −76.8%→−13.0%）；V2 同参复现逐位一致。
  ② **V3 卖出顺序调整在本池未改变任何核心指标**（V2/V3 逐位一致）；
  ③ **V4 周档 `150427`**（同池，24 笔，夏普 −0.515、回撤 −8.2%、胜率 0.25、
  年换手 1.74、资金利用率 0.0383）**弱于日档、跑输基准 +25.9%**，回撤更小靠几乎不持仓换来；
  卖出归因 `below_ma_short` 13 笔为主要拖累，stall 在周档未复现日档正贡献（10 笔胜率 30%、
  均值 −0.58%），阶段拆分 2024 0% / 2025 −6.53% / 2026 +0.48% 与日档方向不一致。
  ④ **月档两份报告 0 笔**（`150644` 同池 3 年、`152130` 换池 2921 只 6 年）：
  `errors`/`data_errors` 空、资金利用率 0 → **无信号，非运行错误**；
  具体卡点在严格形态过滤 + 月线样本少（推测，未做信号级漏斗诊断），**月线档当前不可用**。
  口径：周/月只用于策略内部形态判定，回测引擎仍日线；`buy_meta.stop` 为 hfq、`buy_price` 为
  raw，不可相减。结论边界：`104828`(V2 day) vs `150427`(V4 week) 差两个变量，
  **不是干净单变量**；三档同池 A/B + 换池配对 + 同池打乱排序 + 月档漏斗诊断均未做，
  VCP 全族保持**观察级**，不设默认。`docs/README.md` / `docs/vcp-strategy-proposal.md` 同步。

- **抄底不对称上下穿阈值分析（`docs/jwzz-asym.md`，2026-12-18，11 份）**：同池
  `07e6a582`（4045 只）、买线 −150 / VALUE −140，只扫卖线 −300~0。晚卖方向
  （−150→−200→−250→−300）夏普 0.757→0.705→0.669→0.667、资金效率 0.688→0.577
  单调变差、回撤反略恶化，方向可判负；早卖补扫邻档后 −130/−120/−110 三档夏普
  0.920/0.925/0.920（较基线 +22%）、回撤 −29.2%/−29.1%/−29.8%、资金效率
  0.939/0.968/0.947，形成**平台状甜点区**（峰值 −120，收益 80.7%）；−90 回落
  0.746、−50 崩到 0.346、0 转负 −0.287，边界清晰。追加 1 份 6 年同参 −120：
  夏普 1.098、分年 2021~2025 连续正、2026 −24.2%，但**成本占比 0.870**（最低佣金
  6.5 万）、笔数 53、池不同不可混算。随后追加 13 份 6 年换池（复测/基线逐位全等）：
  **−120 跨池不稳**——基准池 1.098，换全池/单特征剔除池后普遍 0.0 上下、1 组转负，
  只剔 ipo（窄池）保持 1.045 → 收益是"剔新股后窄池"特异、非阈值 alpha，
  **换池闸未过、不设默认**。单池 56~100 笔少样本。数字只在该文档维护。
  同日追加两项实验（详见 `docs/jwzz-asym.md` §六/§七）：
  ① **无门槛底座 A/B（11 份）**：同 3 年池唯一变量 gate，VALUE(−140) 在 11/11 档
  夏普高于无门槛(2000)，峰值档 −120 为 0.925 vs 0.840 → **底座确定用 VALUE 版**；
  ② **严格随机等规模换池（16 份）**：全池按 seed 抽 8 组各 2915 只、每组配对 −120/−150，
  夏普差 Δ **8/8 全为正**（+0.067~+0.203、中位 +0.14）→ **早卖 −120 相对 −150 的
  小幅优势跨池稳健**，修正此前"换池失败=−120 无效"的过强表述；但 −120 绝对夏普
  仅 0~0.75、1 组转负，远低于窄基准 1.098 → 绝对高收益仍是"剔新股窄池"特异。
  结论边界不变：两档都**观察级**、少样本（265~574 笔），不设 −120 默认、不 bump
  版本、不写进 `jwzz-dip.md` 现行结论。
  2026-12-18 再追加 §八「新 ST 口径跨池 + 戴帽半仓」70 份（`schema/11`、
  `SPEC_VERSION=2026-12-18.a`，与前面 `/10` 报告不可直接比）：10 组随机等规模池
  （seed 20261218..20261227，与 §七 8 组不重叠），同池配对唯一变量逐节隔离。
  结论：① **−120 相对 VALUE 的优势在新口径下仍 10/10 全胜**（block 均值差 +0.049、
  half +0.129），§七的相对优势复核通过；② **ST 动态全禁买在随机池上代价很小**
  （VALUE +0.025 6/10、asym −0.054 3/10），与窄池单点剧变（1.077→0.328）不矛盾，
  不可外推；③ **half 不支持改默认**（VALUE −0.035 4/10、asym +0.045 8/10，方向
  不一致）→ 生产档维持 `st_build_mode=block`；④ 绝对夏普仍 −0.147~0.751、多组转负，
  池特异结论不变。10 组、单区间、218~565 笔（<1000）为观察级；数字只在
  `docs/jwzz-asym.md` §八维护。新增实验档代码已提交（half 参数默认 block），
  但默认/版本/`jwzz-dip.md` 现行结论均不变。

- **`jwzz_cross_all` 口径对照分析（`docs/jwzz-dip.md` §八）**：读 2026-12-14 落盘的
  17 份 `backtest-jwzz_cross_all-20261214-*.json`，按 `2026-11-23.a`→`2026-12-14.b`
  →`2026-12-14.c` 三档口径分组。新口径唯一报告 `114837` 同参同区间账面
  **−1.45% / 夏普 0.099 / 227 笔**，跑不赢 benchmark +20.79%，且 `forward_looking=[]`；
  旧口径 `085234` 的 +200.89% 含 ST 前视偏差，不可继承。A 组同池止盈阈值扫描
  （tp 10%→100% 账面 +31%→+171%，tp≈80% 见顶）为唯一干净单变量。新口径仅 1 份报告，
  未达换池/复现门槛 → 只作观察，暂缓沿用旧默认参数 `cp10 / -300 / 仅止损`。
  未启动新回测。

### 新增

- **成交明细表按报告字段自适应列数**：仅当逐笔带 `buy_meta.PEAKDEV/WIN/SCR`
  时显示三列诊断因子，普通报告保持原 10 列；切换列结构时重置排序，盈亏着色
  改按列名定位，避免列数变化导致串列。
- **新增 `jwzz_cross_all_diag` 策略**：沿用 `jwzz_cross_all` 全量上穿买入 / 下穿卖出口径，
  默认取抄底稳健参数 `cp10 / threshold=-150 / smooth10 / position1`。新买入信号的
  `buy_meta` 增加信号日 `signal_date / PEAKDEV / WIN / SCR`，按截止日重算筹码指标、
  只做归因不改仓位。全量发单逻辑抽到 `strategies/core/jwzz_full.py`，两个策略共用；
  峰位价纯计算移到 `formulas/peak.py`，指标层保留兼容转发。
- **ST 区间表从静态分发改为运行期联网拉取**（`strategies/core/data.py` +
  `universe.py` + `strategies_routes.py` + `main.py`）：表从 `app/st_intervals/`
  迁到数据目录 `state/st_intervals.json`，不再随分发单元拷贝 —— 换设备首次启动时
  联网拉取落盘（原 app/ 表若存在会一次性迁移，老用户平滑升级）。刷新三路径：
  ① 启动后台预热；② 超过 90 天季度自动重拉；③ 手动接口
  `POST /api/strategies/st-intervals/refresh`（配 `GET .../status` 只读）。
  生成逻辑从 PowerShell 脚本收敛为 `data.py` 内**一份** Python 实现（东方财富
  `RPT_IPO_ABSTOCK` 历史简称序列 → ST 状态区间，纯字符串判定，不用大模型/人工核对）；
  拉取校验通过才原子替换旧表，失败保留旧表并留根因、上层仍中止不静默降级。
  判定口径不变（`start_date <= 基准日 < end_date`，point-in-time），
  但来源与新鲜度机制变了 → `st_interval_source` 落盘值 `client.app/st_intervals`
  → `local.state/st_intervals`，`spec_signature` 的 `ST=` 标识同步改变，
  `SPEC_VERSION` 2026-12-14.c → **2026-12-15.a**，旧报告不可直接比。
  同步移除 `app/st_intervals/` 与 `scripts/generate-st-intervals.ps1`，更新分发单元规则
  （`cross-device-portability.md` §七）与目录地图（`project-structure.md`）；
  新增 `test_st_intervals_refresh.py` 覆盖展开/原子写/失败保留/TTL/迁移。

- **ST/\*ST 改为 point-in-time 判定**（`app/st_intervals/st_intervals.json` +
  `scripts/generate-st-intervals.ps1` + `strategies/core/data.py` +
  `strategies/core/universe.py`）：从东方财富 `RPT_IPO_ABSTOCK` 历史简称生效序列
  展开 **2431 段区间 / 1115 只曾戴帽票**（2005 年起，实测 14760 条名称记录），
  按 `start_date <= 基准日 < end_date` 取当天状态，`end_date` 为 exclusive。
  区间表是 ST 判定的**唯一口径**：当前 `stock_meta` 名称快照**完全退出**（不参与判定、
  也不做交叉校验 —— 两份口径并存迟早漂移，快照滞后于摘帽日时运行层无论放行还是
  warning 都是在容忍坏数据）→ ST 前视偏差已移除（`forward_looking` 不再含 ST）。
  表缺/区间数不足 → 中止并提示重拷目录或重跑生成脚本；若表与现状冲突属数据错误，
  重跑生成脚本刷新表，**不在运行层加 warning 强跑**。
  数据源不是交易所公告原文，`ann_date` / `reason` 不可得；历史 ST 5% 涨跌停幅度
  仍未覆盖（见 `todo/backlog.md` 第 4 条）。`SPEC_VERSION` 2026-12-14.b →
  **2026-12-14.c**，`spec_signature` / `pool_signature` 纳入区间表指纹，旧报告不可比。
- **应用端退市事件表接入 ST 判定**（`app/delist_events/delist_events.json` +
  `strategies/core/data.py` + `strategies/core/universe.py`）：表由沪深交易所公开接口生成
  （沪 163 行、深终止 214 行，去重后 **371 只**；深交所暂停上市当前为空表），
  随客户端整目录分发；后端只读这一份 JSON，**不另建数据库副本**。
  ST/\*ST 判定遇到「当前名已改成 XX退」的票，改用表中**退市时名称**，消除
  「摘帽改名 → 池子从 3928 变 3946」的口径漂移；缺表/坏表直接中止并提示重拷目录。
  `SPEC_VERSION` 2026-11-23.a → **2026-12-14.a**，`spec_signature` /
  `pool_signature` 纳入退市表指纹与修正只数，旧报告不可直接比。
  历史 ST/\*ST 生效区间表仍未做，已记入 `todo/backlog.md` 第 5 条。
- **回测范围新增独立「剔除退市」**（`launcher/StrategyPage.cs` + `strategies/core/universe.py`）：
  勾选后按应用端退市事件表判定 **`delist_date ≤ 判定基准日（区间起点）`** 才剔；
  区间中途才退市的票**保留到行情自然结束**，不用未来信息提前删掉它还在交易的行情。
  勾选框排在 8 个原选项之后，`scope_exclude` 从 8 位扩到 9 位、旧 8 位配置继续可读。
  单独勾退市也会落盘退市表来源/指纹，表缺失/损坏 → HTTP 400 中止并提示重拷整目录。
  `SPEC_VERSION` 2026-12-14.a → **2026-12-14.b**；旧报告无该剔除项，不可直接比。
- **启动器等待 Uvicorn 监听横幅后再探活**（`launcher/StockPoolLauncher.cs`）：后端 stdout 出现
  `Uvicorn running on` 后才开始 `/health` 轮询，并给 Windows asyncio 0.7 秒稳定窗口，
  规避 Windows Proactor 在监听最初瞬间 accept 到取消连接时抛 `WinError 64` 并关闭监听 socket 的问题。
  45 秒提示文案未改。
- **集中度规则改为稳健综合评分**：删除“前 5 大盈利票占正收益 >80% 硬门槛”，改为同批相对比较
  剔除前 5 大后的收益下降幅度 / 剩余收益，并综合夏普、回撤、单笔期望、成本、笔数；
  避免 `80.6% vs 79.9%` 这类阈值过拟合。`.codebuddy/rules/report-analysis.md` 与
  `docs/backtest-credibility.md` §7.5 同步。抄底报告据 `cp=3/4/5/6/8/10/13` 扫描改选
  `cp=10` 为均衡候选；`cp=4` 是账面峰值但剔除前 5 大后收益转负，`cp=5` 综合排名靠后。
- **同池打乱排序改为按策略形态适用**（`.codebuddy/rules/data-analysis.md` +
  `report-analysis.md` + `docs/backtest-credibility.md` §4/§7.5）：排序取子集策略继续做打乱对照；
  全量信号等权策略（`jwzz_cross_all`）标「不适用」，用同参复现、换池重复、集中度检查替代，
  不把 N/A 写成“通过”。`docs/jwzz-dip.md` 同步：9 组换池 9/9 正但收益中枢更低，
  打乱探针基线/seed 的 equity 与 metrics 逐位一致；结论仍不升级。
- **`docs/jwzz-dip.md` 扩为 18 份报告的两批口径**：新增 `cp=5` 11 份（`−300/−350/−400`
  的 stop/none 配对、三次 −300+止损复现、两次 −350+止损复现、一份误跑成仅止盈的对照），
  与原有 `cp=13` 7 份分节记录；新增状态 α、阶段拆分、收益集中度与“止损改善净值路径、
  恶化单笔质量”的跨阈值结论。三组同参逐位复现通过，换池重复/同池打乱仍缺，
  结论维持“这一组的观察”。`docs/README.md` 同步。
- **`docs/jwzz-cross.md` 新增 §十：抄底方案（jwzz_cross_all 负阈值）**：
  明确“追高 vs 抄底”的口径边界 —— §一~§九 是正阈值追高 `jwzz_cross`，
  §十 是 `threshold=-150~-400‰` 的 `jwzz_cross_all` 深跌修复方案，两者结论不互相继承。
  录入 2026-12-12 的 7 份同池同区间报告：−300 最均衡、−350/−400 账面更高但高度集中，
  −400+仅止损账面最好但未过三道闸；`docs/README.md` / `docs/requirement.md` 同步区分口径。
- **更正：追高/抄底拆为两份独立报告**。新增 `docs/jwzz-dip.md`，独立维护抄底方案
  （7 份报告、大盘状态 α、结论边界）；`docs/jwzz-cross.md` 回归单一追高口径，仅留指针。
  `docs/README.md` / `docs/requirement.md` 同步为“追高看 cross、抄底看 dip”；
  上一条“§十收录抄底”的记录以本条为准。
- **样本下限改为分档**（`.codebuddy/rules/report-analysis.md` §四 +
  `docs/backtest-credibility.md` §7.5）：高频日频重排仍按 ≥1000 笔；
  中低频/事件驱动按 ≥300 / ≥100 独立建仓周期只给观察级结论。强结论仍需三道闸 +
  集中度检查（前5大盈利票占正收益 >80% 不得升级）。规则区同步压缩重复表述，守住 2.8 万字符上限。
- **新增 `docs/jwzz-cross.md`（JWZZ 现行口径结论文档）**：基于 5 份修复后引擎的报告
  （`164256` 卖收 schema 6；`160018`/`095007`/`100024`/`100750` 卖开 schema 5），
  按 `report-analysis.md` 落盘三档结论、可比性清单、4 段阶段拆分与样本下限声明。
  核心：5 份单笔期望全为负（−1.87%~−5.63%）、总收益 −93.4%~−99.0%、
  上涨日捕获率多数为负；三条假设（现金约束买不进、跌到 −90% 后空仓、开盘/收盘价差不大）
  均被配对数据反证；调高阈值 150/200 与平滑周期 5+阈值 25 在交易频率上有变化但
  未修复单笔期望（后者夏普 −2.43→−4.53、胜率 38%→24%）。止盈止损引擎已实现但
  这 5 份全是 `sell_exit_mode=off`，有效性列为「推测」，建议先跑 `t0_ignore` 诊断档。
  `docs/README.md` 同步登记该文档并更新 JWZZ 族状态；旧归档件数字仍不得引用。
- **`docs/jwzz-cross.md` 补充 2 份 `buy_mode=limit_trigger` 诊断档报告**
  （`102119` top_n=10 / `102440` top_n=5，schema 7）：单笔期望 −9.45% / −7.59%，
  比开盘买档更差；1017~1444 次挂单未触发 → 买入价/时点不是亏损主因。
  F vs G 是干净单变量（唯一变量 `top_n`）：单笔质量改善但总收益/回撤更差，
  收益与夏普背离，两者都写。两档不可与生产档（schema 5）直接对比。
  §9 改为分优先级的 5 组测试方案：止盈止损 `t0_ignore` 命中诊断（4 份）、
  生产档 `top_n` 10→5→3、同池打乱、换池重复、最小持有天数（需改代码）。
- **`docs/jwzz-cross.md` 补充 4 份止盈止损 `on` 档实测**
  （`103826` 双侧10%/10%、`105336` 双侧20%/20%、`110109` 仅止损15%、`110853` 仅止盈20%，
  schema 15/15/42/33）：命中判定稳定（`undecidable` 0~7），止盈卖出均赚 +5.7%~+13.0%、
  止损卖出均亏 −11.6%~−21.6%；四份内部仅止损档夏普最好（−4.07）、仅止盈最差（−5.01），
  配对反事实显示止损少亏 1.52 个百分点、止盈早卖与继续持有只差 0.09 个百分点。
  ⚠️ 这 4 份跑的是 `on`（非 `t0_ignore`）且 `buy_mode=limit_trigger`、缺同口径 off 基准
  → 只能做四份内部比较，不能干净回答「开 vs 不开」。  §9 测试方案改为**按前端控件名**
  （买入价按 / 卖出价按 / 止盈止损下拉 / 止盈·止损勾选与阈值% / 持仓数量上限 等），
  并把「先补 off 基准 + t0_ignore」列为第 1 组。
- **`docs/jwzz-cross.md` 补 5 份（共 16 份），补齐归因缺口**：
  `112852`(同口径 off 基准) 与 `113618`(t0_ignore) 的 `equity` 数组**逐位一致**、
  笔数同为 609、命中止盈 358 / 止损 314 / 实卖 0 → 引擎自检通过；
  从该基准归因 H/I/J/K：仅止损档夏普 −4.071 略优于 off 的 −4.159，仅止盈档 −5.01 最差，
  配对反事实（以 t0_ignore 未强平路径为对照）显示 10% 止损少亏 1.49 个点、
  止盈早卖少赚 0.23 个点 → 止盈止损方向结论明确但救不回负期望。
  `114405`/`124440`/`124909` 生产档 `持仓数量上限` 10→5→3：成本/本金 14.0%→9.5%、
  最低佣金占比 50%→30%（符合预期），但单笔期望 −3.55%→−3.79%、总收益 −96.8%→−98.9% 更差。
  §9 第 1~3 组标记完成；**随机种子打乱经评估跳过**（已确定无正期望，打乱排序不改变结论）；
  唯一剩余缺口是**换池重复**（1 池 1 区间不足以支撑「策略无效」的普遍结论）。
- **`docs/jwzz-cross.md` 补 3 份换池报告（共 19 份）**：`130207`(剔创业板, 2979 只, `db62a70f`) /
  `131024`(剔科创板, 3492 只, `a0f8d15c`) / `133721`(无剔除, 5630 只, `ee5cb8bd`)，
  加基线 `124909`(3902 只, `e4ffb732`) 构成 4 池换池重复：单笔期望 −3.62%~−4.50%
  （跨度 0.88 个点）、上涨捕获 −0.23~−0.35，全部为负 → 无池子依赖的正期望。
  ⚠️ 四池是剔除特征构造的嵌套子集（2979/3492 ⊂ 3902 ⊂ 5630）、同区间、样本 <1000 笔，
  只能下「这一组的观察」，不足以支撑「策略无效」的普遍结论。§9 第 4 组标记完成。
- **`docs/jwzz-cross.md` 补 9 份 `top_n=10` 单特征剔除池报告（共 28 份）**：
  `140315`(无剔除, 5630 只, `ee5cb8bd`) / `141119`(微盘, 4688, `1d5f18f7`) /
  `142012`(次新, 5337, `c46a594b`) / `142951`(新股, 5174, `e622cb0b`) /
  `143856`(\*ST, 5527, `54c32612`) / `144806`(ST, 5522, `a695ab2a`) /
  `145703`(北交所, 5275, `d4aec218`) / `150735`(科创板, 5011, `d885fb40`) /
  `153128`(创业板, 4210, `c6bf4a4c`)；同 `thr=95` / 开盘买卖 / `t0_ignore` 仅止损 10%/15% /
  schema 26。九池单笔期望 −4.00%~−4.49%（跨度 0.49 点）、上涨捕获 −0.189~−0.259，
  全部为负；与第一批 4 池合计 13 组对照、12 个不同 `pool_signature`，仍无池子依赖的正期望。
  `150735` 有效末日 12-04（723 天）只进分布、不算严格单变量；T1 与 S 同一池指纹但 `top_n` 不同。
  §3/§4/§6.6/§8/§9 与 `docs/README.md` 同步为 28 份口径；样本仍以 <1000 笔为主，
  结论保持「这一组的观察：无正期望」。

- **卖出止盈止损（四档单选 + 双阈值 5% 步进）**：
  - 四档 `off` / `on`（执行日触发当日卖）/ `t0_next`（执行日触发下一执行日卖）/
    `t0_ignore`（只统计不卖）；阈值 `take_profit_pct` / `stop_loss_pct` 页面按 5% 步进，
    路由层 /100 归一后交给引擎。
  - 触发用**执行日未复权 high/low** 对比当前持仓成本均价；成本基准独立于累计买入额：
    买入累加、卖出按比例扣减、现金分红扣减、送转股不改总额。缺 high/low 显式计数，
    同日双触按止损优先。
  - 命中只把该票目标清 0、走既有卖出通道（整手 / 一字跌停顺延 / 成本 / 逐笔 /
    `sell_reason` 全部照旧），卖出所得当日仍按原再平衡投给其他票（不冻结、不抑制买回）。
    `stopped_out_cooldown` 仅做参数占位并落盘 `cooldown_implemented=false`，
    true/false 净值完全相同。
  - 版本：`off` 保持 `schema_version` 5-8（旧报告无字段 = off，仍可比），
    默认组合 on/t0_next/t0_ignore 为 9/10/11（其余成交价组合 12-20）；
    报告 `SCHEMA` `/6`→`/7`，新增 `sell_exit` 命中统计块与索引字段。
  - 启动器「卖出设置」加四档下拉、两个 5% 步进框、cooldown 勾选；两处请求体与
    结果头部 / 状态行同步回显（含命中数、实卖数、判不出来数）。
  - ⚠️ 执行日 high/low 判触发 + `sell_mode=open` 按开盘价成交属**已知近似**，
    flags 与文档均显式声明；不可当成触发价精确成交。
- **卖出止盈止损：止盈/止损独立启用开关**：
  - 请求体新增 `take_profit_enabled` / `stop_loss_enabled`（默认 true，旧请求只传
    档位时仍是两侧都启用）；关闭的一侧不判触发、不进命中统计，其阈值即使非法
    也不校验，只校验启用侧阈值（有限且 >0）。
  - 两侧都关时非 off 档不产生强制卖出（净值与 off 一致），但仍独立标版本并落
    `flags.sell_exit_no_side`；off 档忽略开关与阈值，保持旧口径与旧报告可比。
  - `EXECUTION_PROFILES` 扩成四元组，侧 key 由 `resolve_sell_exit_sides()` 唯一生成；
    默认买/卖组合仅止盈 21/22/23、仅止损 24/25/26、两侧都关 27/28/29，其余
    成交价组合另有编号且不复用。
  - 报告 `SCHEMA` `/7`→`/8`：`scope.sell_exit_sides` / `take_profit_enabled` /
    `stop_loss_enabled` 与 `sell_exit.sides` / `active` 落盘；索引行同步带侧开关，
    旧报告无侧开关字段时按当时行为（非 off 两侧都启用、off 两侧都未启用）解释。
  - 启动器「卖出设置」加止盈/止损两个勾选，未勾选侧阈值框禁用；两处请求体与
    结果头部 / 状态行同步回显启用侧（双阈值 / 仅止盈 / 仅止损 / 两侧未启用）。
- **新增两个筹码指标：`PEAKPX`（峰位价）与 `PEAKDEV`（峰位价偏离）**：
  - `PEAKPX`：主图，当日筹码分布中**占比最高的分箱**的中心价格，与 `COST` 中原有
    「峰位价」序列同口径（不是价格位置最高的峰，那是 `HTOP`）。
  - `PEAKDEV`：副图，`(峰位价 − 当日收盘价) / 当日收盘价 × 100`（%）；正=筹码峰在
    当前价上方（套牢盘），负=下方（支撑）。分母选当前价而非峰位价：当前价是同一时点
    所有个股的共同基准，不会被峰位价自身高低扭曲，且峰位价可能缺失。
  - 两者共用 `indicators/chip_peak_price_core`；`COST` 的峰位价也改从该内核取数，
    真实行情（600000）逐点比对与改前完全一致。`_golden.json` 已更新（两个新指标因
    依赖股票代码，在合成数据上按既有规则记为 skipped）。`docs/requirement.md` 同步。

### 修复

- **滚轮选择器：负值排序（负值在上、负值区最上面是最小的）**。
  - **症状**：参数取值范围含负数时（如 JWZZ 触发阈值 `-500~2000‰`），浮层里两个控件
    指向相反方向 —— 左侧数字列把 `-499` 放在**最上**（负值整段在上），右侧竖滑条却把
    负值整段压在**下面**（原口径「顶端=最大值」），滑块贴在最底。用户报「负值排序有问题」。
  - **改法**：竖滑条翻成「**顶端 = 最小值**」（负值整段在上，值域最小值 `-500` 在最上端），
    与数字列完全一致；数字列的**拖动方向同步反向**（往上拨 = 数值变小），使两个并排
    控件的手势同结果（同一个手势不能一边变大一边变小）。
  - **口径统一为**：空间方向「小的在上」（负值在上、正值在下、负值区最上面是最小的）；
    鼠标滚轮两边都是「往下滚 = 数值变大」；方向键仍是**数值微调**（↑ 变大，与所有数字
    控件一致，不跟空间走）；滑条上下箭头按钮是**空间**箭头（点上面 = 往小值走）。
  - **代价（用户拍板接受）**：数字列不再「内容跟手」（往上拨时数字列往下走）。
  - 数字列本身的排布规则未变（一直就是「小的在上」，与 `16c4a33` 确认过的约定一致），
    可见列顺序恒为 `-500 → … → -1 → 0 → 1 → … → 2000`。
  - 改动仅在 `launcher/WheelSlider.cs`（空间映射 / 位置反算 / 箭头按钮）与
    `launcher/WheelRoller.cs`（拖动方向 + 注释口径），未新增顶层 `.cs` → `build_exe.bat`
    清单不变，发布版 `stockpool.exe` 已重编入库。
- **ST 区间表一致性校验不再被旧名称快照误伤**（⚠️ 已被本节顶部 2026-12-14.c 的
  「快照完全退出 ST 判定」取代，**仅作历史记录**）：000698 / 300366 于 2026-12 初摘帽，
  区间表已正确记录结束日，但本地 `stock_meta` 快照仍存旧 ST 名 → 当时的校验直接中止。
  临时修法是「快照不早于摘帽日才判表残缺、旧快照落 `st_name_stale`」；最终决定是
  **区间表单口径**，`st_names` / `st_name_coverage` / `st_name_stale` 字段已移除。
- **`jwzz_cross_all` v1→v2：买入从「强势状态」改为真正的「上穿事件」**。
  - v1 用 `panel.bull`（当前 JWZZ > 阈值）构造买入集合，文档写着「上穿买」而代码是「大于即买」；
    v2 改用 `formulas/jwzz.jwzz_panel` 新增的 `up` 矩阵 —— 只在**上穿当天**买入、
    **下穿当天**卖出；停牌票（`bar=False`）不产生事件、不占买入名额。
  - 受引擎「调仓日未输出的 code 记 0」契约约束，事件日仍**整组重发**全部持仓，
    按 `position / 持仓数` 等权（无持仓数量上限）——**没有**改成「只发变化票」。
  - 策略 `version` 从 `1` bump 到 `2`；按规则 **v1 与 v2 报告不可直接对比**。
  - `strategies/ARCHITECTURE.md` 同步区分 `bull`（状态）与 `up`/`dn`（事件）；
    `test_jwzz_hold.py` 新增 `TestJwzzCrossAllEvents`（3 项：无事件日不发单、整组等权、
    注册校验与版本），JWZZ 相关 23 项单测 + 约定 5 项全通过。
- 🔴 **JWZZ 上穿改为严格穿越：序列开头从空仓起步（全部 JWZZ 策略口径变更）**。
  - **起因**：`jwzz_panel` 原把「首个有效值 > 阈值」也算上穿，导致低阈值下
    （实测 `jwzz_cross_all`，`threshold=-150`、10 万本金）回测**首日全池 5635 只同时
    「上穿」满仓建满** → 每只仅分到约 20 元，整手取整后全部买不进，727 天只成交
    1 笔（0.2 元退市股）。全量诊断：持仓中位 5393/5635、720/727 天持仓 ≥4000。
  - **新口径**：`up` = 当前 > 阈值 且**前值可用且 ≤ 阈值**（严格穿越）；
    `bull` 状态机同源从空仓起步，首个有效值即便强势也不建仓。
    `dn` 本就是严格穿越，不变。全部 7 个 JWZZ 策略共享该内核，故**统一 bump version**：
    `jwzz_cross` 3→4、`jwzz_cross_all` 2→3、`jwzz_cross_safe` 1→2、
    `jwzz_cross_timing` 1→2、`jwzz_hold` 2→3、`jwzz_htop` 1→2、`jwzz_limit_pre` 1→2。
  - **效果抽样验证**（400 只、`threshold=-150`）：上穿事件 1616→1235，
    持仓首 12 天为 0（原首日即满池）、中位 366→263 —— 从空仓逐步建仓。
  - ⚠️ **所有旧报告与本次口径不可直接对比**（策略版本已变）；按规则需同版重跑。
  - 测试新增首值强势不算上穿 / 弱势起真穿越两条；JWZZ + 约定 30 项单测全通过。
    `strategies/ARCHITECTURE.md` 同步严格穿越说明。
- **止盈阈值上限 100%→500%**（步进 5% 不变，止损仍 100%）：100% 封顶看不到
  翻倍后收益曲线的拐点。两处守卫同步放开：前端 `launcher/StrategyPage.cs`
  控件 `WheelValueBox(5,100,5,10)`→`(5,500,5,10)`；后端 `strategies_routes.py`
  `_fraction` 上限改为按侧传入（止盈 500 / 止损 100），引擎层 `stats.py` 本就
  只校验有限正数、无上界。`test_sell_exit.py` 新增止盈 500 合法 / 止损 500 非法。
  ⚠️ 改了 `launcher/*.cs` **必须重编 `stockpool.exe` 并同步分发整个目录**才生效；
  ⚠️ 正在运行的旧 uvicorn 不重启会继续用旧守卫，改后端后须先结束再重启。

### 变更

- **MACD 计算下沉为单一来源（`formulas/macd.py`）**：此前副图指标
  `indicators/macd.py` 与金叉/死叉策略 `strategies/macd.py` 各写了一份
  `ewm → DIF → DEA → 柱`（数值本就一致，但属「同一口径两份实现」，改一处漏一处会
  悄悄漂移且都不报错，违背 `project-structure.md` §四「同一份内核」纪律）。
  现把 DIF/DEA/HIST 收敛到中立的 `formulas/macd.macd_series`，指标与策略都改为
  复用（依赖方向「指标 → formulas ← 策略」），指标文件只留取数与展示包装。
  为后续 MACD 背离策略铺路（第三个消费者不必再抄一份）。
  **数值逐位一致**：`python -m indicators.golden` 报「完全一致」，`_golden.json` 无需更新；
  新增 `test_macd_single_source` 4 项（静态守住两处不再出现 `ewm(` + 内核与旧内联逐位一致 +
  指标输出 == 内核 + 策略 strength == 内核）全绿，`test_conventions` 5 项、全量 419 项通过。
  全量唯一失败是既存独立问题 `test_market_symbol`（`810011`/`810014` 前缀判定不一致），
  与本次无关、未触及。

- 🔴 **涨跌停幅度改为 point-in-time ST 口径（历史 ST 的 5% 涨跌停不再漏判）**。
  - **动机**：主板风险警示股（ST/*ST）的日涨跌幅在 **2026-07-06** 之前是 ±5%
    （沪深北交易所《交易规则（2026年修订）》：2026-04-24 发布、**2026-07-06 施行**，
    主板风险警示股 5% → 10%；创业板/科创板 20%（含 ST）、北交所 30% 不变）。
    老口径一律按 10% → 历史 ST 的「一字跌停卖不出 / 一字涨停买不进」**判不出来**
    → 引擎按开盘价全额成交 → 建仓可行性与收益**偏乐观**
    （实测：`600589` 2024-01-03、`603030` 2023-12-28 两笔涨幅约 5.07% 的建仓）。
  - **改法**：ST 状态用 **point-in-time 区间表**（`state/st_intervals.json`，
    判定唯一实现下沉到 `core/st_intervals.py`，股票池层与成交模型层共用）→
    幅度**逐日**取当日值（戴帽前 10%、戴帽期间 5%、摘帽后 10%）；
    涨跌停规则与幅度计算仍在 `core/limit_price.py`（唯一实现）。
  - **落点**：一字板买不进/卖不出的掩码、逐笔可行性归因、涨停开盘应对三档、
    涨停触发买入诊断档、策略层「跳过炸板买入」—— 全部同一份口径。
  - **是物理约束、不做开关**：涨停买不进、跌停卖不出由交易所规则决定，
    不给用户选（用户明确要求）。
  - **版本**：口径变了 → 净值可能变 → **全部执行模型换新编号 = 旧号 + 100**
    （off 105-108；t0_next/t0_ignore 110/111；on 157-160；旧编号 5-96 作废不复用）
    → **旧报告与新报告不可直接对比**；报告 `SCHEMA` `/9`→`/10`，新增
    `scope.limit_st_aware` / `limit_st_rule_date` 与 `metrics.limit_st_aware`，
    flags 增加 `limit_st_aware` 声明。
  - **顺带修正**：项目文档里「ST 自 2025-04 起改 10%」是**错的**（真实 2026-07-06）。
  - 仍存的缺口：**北交所 30% 未覆盖**（默认回测范围已剔除）；
    `features/stock/profile.py` 的涨停连板统计仍是**第二份实现**（含北交所 30%、
    不认历史 ST 5%）→ 个股档案展示口径与回测不同，本版未合并。
- 🔴 **卖出止盈止损：强平成交价改为「触发价」（阈值价），不再按 sell_mode 的开盘/收盘价**。
  - **症状**：开启止盈止损后，触发卖出那一笔仍按「卖出价口径」（开盘价 / 收盘价）成交
    → 等于**用盘中信息在开盘价成交**，是已知近似（`sell_mode=open` 还偏乐观）。
  - **新口径**：触发瞬间能成交的就是**阈值价** —— 止盈 = 成本×(1+阈值)、
    止损 = 成本×(1−阈值)；该价**必然落在当日 [最低价, 最高价] 区间内**
    （触发条件本身保证）→ 不是臆造的价格。实现：`stats.compute` 触发时算出触发价 →
    强平那笔的成交价用它；**策略自己卖出的那部分仍按 `sell_mode`**。
  - **T0触发隔日动作不变**：它的成交发生在**下一执行日**，那一刻的价格只能按当日
    `sell_mode` 取（拿前一天的触发价去成交不成立）→ 触发价只作**留痕**。
  - **版本**：`on` 族换新编号（当轮 57-60；随 2026-12-16 的 ST 幅度口径再 +100 →
    **157-160**，默认组合 157；仅止盈 69→169、仅止损 72→172、
    两侧都关 75；其余成交价组合 58/59/60 及各自变体），旧的 9/12/15/18 及其侧开关
    变体**作废且不复用** → **旧 on 档报告不可与新 on 档直接对比**；
    `t0_next` / `t0_ignore` 的成交价口径没变 → 当轮编号（10/11 等）不动
    （后随 ST 幅度口径统一 +100 → 110/111）。
  - **报告**：`SCHEMA` `/8`→`/9`；新增 `scope.sell_exit_fill_price_source`、
    `sell_exit.fill_price_source`（trigger / sell_mode / none）与
    `metrics.sell_exit_fill_price_source`；逐笔 `sell_meta` 带 `sell_price_source`
    与 `trigger_price`；flags 的 `sell_exit_timing` 改写成交价口径。
  - **前端**：「开启」档文案改为「按触发价卖」；结果状态行在
    `fill_price_source=trigger` 时显示「按触发价成交」。
- 🔴 **统计层换口径：显式资金 + 股数（`schema_version` 3/4 → 5/6/7/8）**。
  - **动机**：旧口径把持仓记成「目标权重 × 净值」，每日成交额 = `Δ权重 × 净值` →
    三个结构性缺陷：
    1. **卖出价只能翻译成收益因子**（`sell_ret` 公式写错过一次，
       见下方「修引擎缺陷」条）—— 权重口径下卖出价不是现金流，翻译过程极易出错；
    2. **整手约束的余款凭空消失**（实测 100% 的买入都留有不足一手的余款，
       中位 629 元/笔）—— 这部分钱在净值层面按全额参与收益，实际一股没买；
    3. **没有现金账户** → 「卖出所得当天能不能再买入」在引擎里无法表达。
  - **新口径**（`strategies/core/shares_model.py` 是记账层，`strategies/core/stats.py`
    是编排层）：
    - 持仓记**实际股数**（买入整手、卖出可零股），现金记**真实余额**；
      `nav = 现金 + Σ 股数 × 未复权收盘价`（与实盘账户一致）。
    - 每日时序：除权（送转股加股 + 现金分红到账）→ **开盘价口径定目标**
      （`nav_open = 现金 + Σ 股数×开盘价`；目标股数 =
      `floor(目标权重 × nav_open ÷ 成交价 ÷ 整手) × 整手`）→ **先卖后买** →
      收盘估值。
    - **买入价 = 卖出价 = 执行日未复权开盘价**（默认档）：同一价格点 →
      **卖出所得当日即可用** → 同日买卖**严格无前视**；目标股数按开盘价换算 →
      目标市值与成交价**同一基准**。
    - **每日再平衡到当日目标权重**（非调仓日也因价格漂移产生微调 → 换手与成本上升）。
    - **除权显式处理**（`dividends` 表，只认「已实施」的记录 → 防前视）：
      不处理则 10 送 3 的除权日市值凭空跳变（看起来像亏损）。
  - **口径自证**：`stats.EXECUTION_PROFILES` 是「买入档 × 卖出档 →
    (schema_version, equity_model)」的**唯一登记表**（默认档 =
    `5` / `shares_cash_next_open_open_strict_fill`；close 卖 = `6`；
    涨停触发买 = `7`/`8`）。⚠️ **旧号 2/3/4 已被历史报告占用**（4 = 旧权重口径 +
    开盘卖那批）→ 新口径**一律从 5 起，绝不复用**。
  - **下游默认值同步**：API `sell_mode` 默认 `close` → **`open`**；
    启动器「卖出价按」下拉框默认项同步改为「执行日开盘价」。
  - **新增 metrics**：`cash_capped_buys` / `cash_capped_shares` /
    `cash_blocked_buys`（现金约束削减次数与股数 —— 旧口径隐含「资金无限可用」，
    不暴露就看不出仓位为何低于预期）、`no_raw_price_codes`（有目标权重却拿不到
    raw 行情 → 目标无法执行的票数）。
  - **新增 flags**：`no_raw_price`（目标无法执行）、`cash_constraint`（现金约束生效）、
    `sell_price_close`（非默认档声明）；`open_price_fallback` 更名为
    `open_price_missing` 并**改正文案**（新口径下缺开盘价 = **整日不可交易**，
    不是「退回收盘价成交」）。
  - **逐笔明细**改为直接来自净值递推产生的成交事件（`trades_shares.py`）→
    与净值**同源**，不可能漂移（旧版从 `W/Δw` 反推，金额与 `shares × price` 对不上）；
    `per_stock` 补回 `total_return`（`truncate_per_stock` 按它排序，缺了就静默失效）。
  - **测试**：`test_shares_model.py`（14 项，按数组版 API 重写）、
    新增 `test_engine_shares_caliber.py`（6 项：现金闭环 / 先卖后买 / 现金约束 /
    每日再平衡 / 除权不跳变 / 引擎确定性）；
    `test_stats_fill` / `test_position_cap` / `test_sell_mode` / `test_limit_open_policy` /
    `test_max_buy_price` / `test_backtest_fill_limits` / `test_limit_trigger_buy` /
    `test_engine_defects` 的期望值**按新口径独立重算**（算式写在测试注释里）。
    全量 333 项：**仅剩基线既有失败** `test_market_symbol.test_whole_universe_agrees`
    （市场前缀判定，与回测引擎无关）。
  - ⚠️ **旧报告全部不可与新报告直接对比**（净值逐位改变）→ JWZZ 族重跑尚未进行。

### 文档

- 🔴 **JWZZ 族旧口径结论全部作废并归档**（2026-12-09）。
  - **起因**：统计层「卖出改开盘」档位的**收益因子公式写错** →
    该档位虚高约 **+2.9%/笔**（真实值 **−1.1%**）→ 依赖它的结论全部不成立。
    详见下方「变更」第一条。
  - **归档动作**（`git mv`，数字原文保留供对照留档）：

    | 原路径 | 现路径 | 状态 |
    |---|---|---|
    | `docs/jwzz-backtest-2026-11-16.md` | `docs/archive/jwzz-backtest-2026-11-16.md` | ❌ 口径错误 + 整体 FAIL |
    | `docs/jwzz-limit-pre-analysis.md` | `docs/archive/jwzz-limit-pre-analysis-2026-12-08.md` | ✅ **FAIL 仍成立**（走 v3 收盘卖路径，不受该 bug 影响） |
    | `docs/jwzz-hold-analysis.md` | `docs/archive/jwzz-hold-analysis-2026-12-08.md` | ❌ 数字作废，待重跑 |
    | `docs/jwzz-cross-open-sell-analysis.md` | `docs/archive/jwzz-cross-open-sell-analysis-2026-12-08.md` | ❌ 数字作废，待重跑 |
    | `docs/yhdns-backtest-2026-12-06.md` | `docs/archive/yhdns-backtest-2026-12-06.md` | ❌ 同口径，数字作废 |

  - **新增 `docs/README.md`**（目录地图）：现行文档 / 归档件清单 / 当前状态
    （JWZZ 族**现无权威结论文档**）/ 纪律位置。
  - **指针同步**（17 处）：`.codebuddy/rules/data-analysis.md`、
    `.codebuddy/rules/report-analysis.md`、`docs/backtest-credibility.md`（新增 §归档状态）、
    `backend_fastapi/strategies/ARCHITECTURE.md`、`docs/requirement.md`、
    `scripts/jwzz_audit.py`、`scripts/jwzz_market_state.py`。
    规则区原本写「JWZZ 结论与数字（唯一权威）→ `docs/jwzz-backtest-2026-11-16.md`」
    → 已改为「**现无权威结论文档**，重跑前不要引用旧数字」。
  - ⚠️ **同批被撤回的结论**（写在归档件里，现已失效）：
    「`jwzz_hold` 正收益 +174.43%、α/β 最高、三道闸全过」、
    「`jwzz_cross` +1207% / +21108%、激进策略」、
    「开盘卖两族两组单变量对照都成立」、
    「开盘卖 → 资金提前一天回笼 → 复利放大」（该机制解释建立在错误净值上）。

### 变更

- 🔴 **修引擎缺陷：卖出改开盘档位的收益因子公式写错（虚高 +2.9%/笔）**。
  - **缺陷**：`strategies/core/stats.py` 的 `sell_mode=open` 分支写
    `sell_ret = OC[t] * (1.0 + R[t]) - 1.0`，但 `OC[t] = close/open`、
    `1+R[t] = close/close_prev` → 该式等于 `close²/(open·close_prev)`，
    **把「开盘→收盘」的涨幅重复算了一遍**。
    注释写的目标（`open(t)/close(t-1)`）对应的正确式是
    `sell_ret = (1.0 + R[t]) / OC[t] - 1.0`。
  - **实测证据**（`000058` 卖出日 2024-09-06，O=6.75 / C=7.43 / P=7.14）：
    引擎给 **+14.54%**，正确值 **−5.46%**（= `open/close_prev−1`）。
    逐笔加权（1270 笔 hold / 4183 笔 cross）：引擎多算 **+2.88% / +2.42%**，
    而正确口径下这些卖出的当日收益是 **−2.05% / −1.56%** → **方向相反**。
  - **影响面**：`sell_mode=close`（**v3 默认路径**）走 else 分支，**不受影响**；
    仅 `sell_mode=open` 诊断档位受影响 → 但该档位产出的所有结论均作废
    （见上方「文档」条）。
  - **为什么一直没被测出来**：`backend_fastapi/test_sell_mode.py` 第 3 条
    只在**注释**里声明了正确口径，**没有任何数值断言**；
    `test_equity_differs_between_modes` 只断言「两档净值必须不同」
    → 错公式也给出不同净值，测试照样全绿。
- 🔴 **修引擎缺陷：爆仓标记与 `equity` 矛盾 + 逐笔理由错位一天**。
  - **缺陷 ①（标记错）**：`stats.compute` 的破产检测被门控在
    `ruin_threshold is not None` 里，而 `ruin_threshold` 默认 `None`（= 不截断）
    → 净值转负时 `bankrupt_idx` 恒为 −1 → `metrics.bankrupt` 写 `false`，
    **与同一份报告的 `equity` 直接矛盾**。实测 YHDNS 12/7 报告：
    `equity` 末值 −797523、最低 −1414560，而 `metrics.bankrupt=false`。
    报告读者靠这个字段判断「绩效数字还能不能引用」—— 标记错了结论就错了。
  - **修法**：把「标记（事实）」与「截断（行为）」拆成两个独立判据 ——
    `bankrupt` = 阈值截断 **或** 净值真的跌到 ≤ 0（取较早的），**无条件判定**；
    `bankrupt_truncated` = 是否**因阈值**触发了清仓冻结（新增字段，行为）。
    ⚠️ 不能只看「净值归零」：`ruin_threshold=0.5` 这类提前截断会让净值冻结在 50%、
    永远不归零，只看归零会把明明被强制平仓的 run 标成 false（回归）。
  - 未启用截断且净值归零时，`flags` 新增 `nav_negative: …`，明写
    「该报告的绩效数字（总收益/夏普/最大回撤等）**不可用于横向对比**」，
    仅可用于失败案例诊断 —— 不再让读者自己从负净值里推。
  - **缺陷 ②（逐笔理由错位一天）**：`_build_trades` 用**执行日** `common[t]` 查
    按**信号日**建立的 `_TRADE_REASONS`，而 `compute` 已把目标权重右移一格
    （`W[t] = W_sig[t-1]`）→ 拿到的其实是**次日**才执行的那个信号的理由。
    实测 YHDNS 12/7 报告 51390 笔成交中，7540 笔「买入」挂着"跌出目标组合"、
    3622 笔「卖出」挂着"上穿阈值"（买卖理由互串）。买入侧与卖出侧都改查
    `common[t-1]`，口径与 `base.diff_trades`（按信号日查）一致。
  - **版本**：`metrics.schema_version` **不 bump**（净值循环与全部绩效数字
    `total_return` / 夏普 / 回撤 / 换手**逐位不变** → 旧报告绩效数字仍可比）；
    报告 schema `backtest-report/4` → `/5`（新增 `bankrupt_truncated*` 字段
    + `bankrupt` 语义变更 + 逐笔归因日期口径变更）。
  - **报告索引新增** `bankrupt` / `bankrupt_truncated` / `bankrupt_day`：
    横向对比时负收益报告光看 `total_return`（实测 −797523%）看不出「这数字不能用」，
    索引是筛选入口，得标出来。
  - **前端**：启动器**主结果页**与「近期回测」区的破产提示收敛为同一份
    （`StBankruptNote`），区分「后续交易日已截断」与
    「**未启用截断，净值继续计算** —— 绩效数字不可用于横向对比」。
    ⚠️ 主结果页原先**完全没有**爆仓提示，而它恰恰把总收益率/夏普做成卡片摆在最上面
    → 爆仓 run 的「总收益率 −797523%」看着像个正常数字，用户会直接拿去横向比策略。
  - 测试：新增 `backend_fastapi/test_engine_defects.py` 9 项（爆仓标记无条件生效 /
    健康 run 不误标 / 提前截断不回归 / 归零截断 / `nav_negative` flag /
    理由取自信号日 / 不串到次日 / 卖出无信号时兜底）。
    （旧代码复跑该文件 → FAILED 5 + ERROR 3，证明测试确实锁住两处缺陷。）

- 🧪 **回测新增「卖出价口径」档位（执行日开盘价），默认不变**。
  - 动机：v3 的卖出价是「信号发出后的隔日**收盘**价」，而涨停票的溢价通常在
    **次日开盘**就兑现（开盘冲高）→ 隔日收盘卖等于把兑现的溢价吐回去。
    本档位让卖出改在**执行日开盘**成交，用来检验这个假设（**动机不是结论**）。
  - 口径（`stats.py`）：`sell_mode` ∈ {`close`（默认，= v3 现状），
    `open`（执行日开盘价）}；与 `buy_mode` **正交**，四种组合各自独立。
  - ⚠️ 收益口径不是「整仓按开盘价」：`open` 档下**被卖出的那部分**在执行日开盘
    成交 → 只吃 `open(t)/close(t−1)`；剩余持仓照旧吃 `close(t−1)→close(t)`。
    实现上 `open(t)/close(t−1) = OC(t) × (1+R(t))` → 拿不到开盘价时自动退回
    close→close（优雅降级）。
  - ⚠️ 诊断档位：日线下「开盘卖」= 集合竞价瞬间成交，实际可能成交不到
    （开盘即跌停 / 涨停价被抢）→ **偏乐观**；flags 里显式声明。
  - ⚠️ 口径自证：选 `open` 时 `metrics.schema_version` 3 → 4（旧新不可直接对比），
    并落 `metrics.sell_mode` / `scope.sell_mode`。
  - **默认路径逐位不变**：`sell_mode` 不给时净值 / 指标 / 逐笔与改动前完全一致
    （`test_sell_mode.py` 断言 + 既有 313 项测试全过）。

- 📌 **操作纪律（已踩两次，建议做成自动检查）**：**跑回测前必须确认 raw 行情已落盘**。
  实测两次假正收益：`backtest-jwzz_hold-20261208-135507.json`（+3138%，逐笔
  `buy_price`/`sell_price` **全为 null**）与 `backtest-jwzz_hold-20261208-135917.json`
  （+17.4%，而正确值是 +174.4%，**差 10 倍**）。两次都是 raw 行情未就绪时跑的。
  **判别三条**：① 逐笔 `buy_price`/`sell_price` 是否为 `null`；
  ② 用当前 raw 行情回算买价能否对上（对不上的就是退化定价）；
  ③ 报告 `warnings` 有无 `open_price_fallback`
  （⚠️ **v5 口径已更名为 `open_price_missing`**，语义也变了：缺开盘价 = **整日不可交易**，
  不再是「退回收盘价成交」；另新增 `no_raw_price` flag = 有目标权重却拿不到 raw 行情）。
  ⚠️ 这三条目前靠人工看 → **建议在启动器发起回测前自动检查并提示**。

- 📄 **新增分析报告 `docs/jwzz-limit-pre-analysis.md`**（`jwzz_limit_pre` 的回测分析）。
  - 结论：**机制完全按设计跑通，策略本身不成立**。逐笔核对：买价 **100% = 涨停价**、
    **100% 触及涨停**、无一字板误成交、无前视 → 「DAY1 假设 DAY2 全部涨停 → DAY2 条件单
    涨停买入」这条链路一笔都没走样。
  - 绩效：top_n=10/20/30 三组同池（`pool_signature=825df39a`）全负
    （−90.7% / −80.3% / −69.9%），四段净值拆分**全段为负**。
  - **主因 = 隔夜段为负**：逐笔拆「涨停价→当日收盘」与「当日收盘→次日收盘」，
    段B（隔夜）中位 **−2.31%**（仅 45% 的笔为正）→ 「追涨停吃隔夜溢价」在本池本区间不成立；
    段A（当日回落）中位 0.00% 但均值 −2.40%（少数炸板巨亏）。
  - **「双创 20% 溢价」不是主因**（用户判断正确 → 数据核对）：双创每股比主板**好 +3.25%**
    （−1.12% vs −4.37%）→ 统一幅度 / 去板块溢价救不了这个策略。
  - 成本占亏损 14.2%~33.0% → 次要因素；价格部分才是主因。
  - 预测排序**无区分力且方向反**：rank1 中位 −6.25% 比 rank2-5（−3.11%）更差；
    根因 = 预测值把涨停溢价算进去（成交样本 pred 中位 349 vs actual 175）→
    溢价淹没了「多大概率涨停」的区分力。
  - 建议：**关闭这条路线**（负期望上的参数搜索无意义）；真正的缺口在**数据**
    （日线分不出盘中触板时刻，而该 alpha 依赖盘中时点）→ 需先确认本地有无分钟级数据。
  - **追加批次（7 份报告）**：新增「卖出价口径」对照 + 池子变化，结论有两条重要修正：
    ① **卖出改开盘没有改善**，但**这批数据无法把卖出口径单独归因** —— 4 份新报告同时改了
    **池子 / 买入价 / 卖出价**三个变量（池 3899→2568 多剔了 chinext+star；
    买入价也从涨停价改成开盘价）→ 缺「池 2568 + buy=limit_trigger + sell=open」那一格；
    ② **剔除双创换池反而大幅变差**（−69.9% → −111.2%）→ 归因：**建仓笔数 2.8 倍
    （1355→3851）→ 年换手 31.4→89.5 倍 → 成本占亏损 33%→54.5%**；
    即「剔除双创」同时换掉了个股构成**并放大了交易频次**，后者是主要损失来源。
    → **追涨停策略真正的成本杀手不是「买贵」，而是「买不到 → 频繁重试 → 换手爆炸」**，
    而它**与卖出价无关** → 改卖出口径动不了主因（故建议不必再补那一格）。
    ③ 「开盘买+开盘卖」组合胜率 41~42% 明显更高但期望更负 → 赚小钱亏大钱。
  - **追加批次（`jwzz_hold` 持有到下穿）→ JWZZ 族的改善方向确立**：
    - 🔴 **排雷**：3 份 `jwzz_hold` 里的 `135507`（total **+3138%**、sharpe 3.45）是
      **假正收益** —— 跑的时候 **raw 行情尚未落盘** → 逐笔 `buy_price`/`sell_price`
      **全为 `null`**、726 个建仓退回收盘价口径（报告自己的 warnings 里写着
      `open_price_fallback`）；用当前 raw 行情回算其 726 笔买价**一个都对不上**
      （可信那份 670/670 全对）→ **不可引用**。
      ⚠️ **操作纪律：跑回测前必须确认 raw 行情已落盘**，否则会拿到假正收益。
    - **可信的三份（同池 3899 / `pool_sig=825df39a`）**：
      `jwzz_hold`（slots=10, buys=1）total −12.79% / sharpe −0.008 / 换手 46.6；
      `jwzz_hold`（slots=15, buys=2）total **+17.42%** / sharpe +0.334 / 换手 63.0；
      `jwzz_cross`（每日重排 top10）total −119.27% / sharpe −2.153 / 换手 **327.9** / 破产。
    - **机制证据**（`jwzz_cross` v3 逐笔 4218 笔）：新建仓（905 笔）中位 **+6.53%**、
      卖出换仓（3300 笔）中位 **−2.90%**；排序**单调有效**（rank1 +9.63% →
      rank6-10 +4.48%）；**持有 1 天 −2.78%（占 77% 交易）、2-3 天 +3.40%、
      4-7 天 +26.99%、8 天+ +54.76%**；成本占亏损 **130%**（换手 328 倍/年）。
      → **JWZZ 的选股与排序有效，毁在「每天都重排」**（平均持有 1.9 天）。
    - **A 批次变量隔离完成（第十节）**，三变量方向自洽：
      | 组 | slots | buys | 卖出价 | total | sharpe | 单笔期望 | 年换手 |
      |---|---|---|---|---|---|---|---|
      | `135237` | 10 | 1 | open | −12.79% | −0.008 | −0.46% | 46.6 |
      | `143930` | 15 | 1 | open | +68.64% | 1.033 | −0.10% | 28.6 |
      | `144147` | 20 | 1 | open | +47.23% | 0.997 | −0.21% | 21.4 |
      | `144525` | 15 | 2 | open | **+174.43%** | **1.258** | **+0.21%** | 59.5 |
      | `150046` | 15 | 2 | open | +174.43% | 1.258 | +0.21% | 59.5 |
      | `144859` | 15 | 2 | **close** | −38.40% | −0.582 | −0.67% | 59.5 |
      - **卖出价是干净的单变量对照**（`144859` vs `144525`：**笔数完全相同 1283**，
        只差卖出价）→ 收盘卖 −38.40% → 开盘卖 **+174.43%**（夏普 +1.84、回撤 −47.9%→−26.8%）。
      - `slots=15` 是甜点；`buys=2` 是**唯一让单笔期望转正**的参数。
    - ✅ **第一道闸（引擎确定性）通过**：同参复现 `150046` 与 `144525`
      **12 项指标逐位一致、净值 725 点零差异、逐笔 1283 完全相同**。
      → 此前 `135917`（同参数却 +17.42% vs +174.43%）判定为**早期 raw 行情未就绪**，
      **作废**（与 `135507` 同类坑，**已踩两次**）。
    - ⚠️ `jwzz_cross`+开盘卖的 **+21108%** 不可直接引用：含破产存活偏差
      （收盘卖那份 2025-01-22 破产、只活 1 年多；开盘卖活满 2.9 年 → 多吃 1.8 年行情），
      前 100 日本身也是亏的（中位 −2.62% vs −4.02%）→ 差异是复利放大出来的。
    - **还缺两道必做闸**：① 换池重复（8 组随机池，只报分布）；
      ② 同池打乱排序（`cp=5`，历史上从未做过；v2 口径那个 92.7% 是 `cp=13` 的、已作废）。
      → **① 已完成**（1500 只子池 × 8 seed，与历史 §4.2 同口径）：
      | seed | total | sharpe | 回撤 | 胜率 | 单笔期望 | 换手 | 破产 |
      |---|---|---|---|---|---|---|---|
      | 1 | +433.87% | 1.976 | −20.6% | 51.0% | +0.59% | 56.9 | 否 |
      | 2 | +163.64% | 1.271 | −26.8% | 47.0% | +0.08% | 57.5 | 否 |
      | 3 | +50.19% | 0.598 | −34.0% | 43.6% | −0.05% | 57.2 | 否 |
      | 4 | +47.99% | 0.587 | −31.5% | 47.8% | −0.07% | 58.1 | 否 |
      | 5 | +50.43% | 0.622 | −24.7% | 45.2% | −0.23% | 58.0 | 否 |
      | 6 | +284.94% | 1.707 | −22.3% | 51.3% | +0.23% | 57.6 | 否 |
      | 7 | +112.92% | 1.068 | −23.7% | 46.4% | +0.08% | 56.9 | 否 |
      | 8 | +102.18% | 0.982 | −31.0% | 47.7% | +0.16% | 57.1 | 否 |
      → **方向稳健**：总收益与夏普 **8/8 全为正**（total 最小 +47.99%、sharpe 最小 0.587）、
      **0 组破产**、换手稳定在 56.9~58.1（换池后依然稳 → 不是单池偶然）。
      ⚠️ **但单笔期望只有 5/8 为正**（3 组为负）而总收益仍 +47%~+50%
      → **收益靠少数大赢家（尾部）支撑**，不是「每笔都赚一点」的稳定结构
      （与 §四.3 的收益集中度一致）。
      ② **打乱排序跑中**。
    - **两道闸全部完成（池口径修正后重跑）**：
      - ⚠️ **脚本踩坑**：第一版 `build_pool(0,0)` 直接取 `list_universe_codes()`
        = **5630 只未剔除池**（含北交所/微盘/ST/新股），与生产报告的 3899 只差 1731 只
        → 基准 sharpe 只有 0.245（生产是 1.258）→ **该轮结论作废**；
        已改为走 `universe.build_detail(spec)` → 3899 只（与生产一致）后重跑。
      - **① 换池重复**（从 3899 只里抽 1500 只 × 8 seed）：
        total **8/8 全为正**（最小 +36.56%、中位 +119.24%、最大 +359.21%）、
        sharpe **8/8 全为正**（最小 0.537、中位 1.138）、**0 组破产**、
        年换手 54.9~56.4 极稳 → **方向稳健，不是单次抽样运气**；
        ⚠️ **单笔期望 6/8 为正**（2 组 −0.04%/−0.17%）而总收益仍 +36%~+117%
        → **收益仍靠少数大赢家（尾部）支撑**。
        全池基线 +174.43% / sharpe 1.258 与已落盘报告 `150046` **逐位一致**
        （脚本与生产口径对齐 + 引擎确定性再次确认）。
      - **② 同池打乱排序**（全池 3899，只把「候选按 JWZZ 降序」换成「前 30 名内随机取」，
        **不同时改候选范围** → 纯排序对照；`cp=5` 下**首次做**）：
        | 组 | total | sharpe | 笔数 | 单笔期望 |
        |---|---|---|---|---|
        | 基准（降序） | +174.43% | 1.258 | 1283 | +0.21% |
        | 打乱 seed101 | +75.94% | 0.856 | 1326 | **−0.06%** |
        | 打乱 seed202 | +112.84% | 1.064 | 1333 | **−0.03%** |
        → **排序贡献 68.0% / 84.6%**（远低于 v2 口径那个 92.7%，那是 `cp=13` + v2 不可执行口径）
        → **排序有效，但只有一部分**；收益另一部分来自「只集中持有一小批强势股」这个动作本身。
        → **排序的价值精确体现在「单笔期望」**：基准 +0.21% → 打乱后转负
        → **JWZZ 偏离度确实能挑出单笔期望更高的票**（也解释了 §四.3 的收益集中度现象）。
    - **合并结论**：`jwzz_hold`(slots=15, buys=2, buy=open, sell=open) **通过全部三道闸**
      （确定性 / 换池 / 打乱排序）→ 方向成立。但**仍不能直接上线**：① 单笔期望靠尾部支撑；
      ② 幸存者偏差 + ST 前视偏差；③ §七「实盘前必须单独估的四件事」未做；
      ④ `sell_mode=open` 本身是诊断档位（开盘集合竞价瞬间成交 → 偏乐观）。
    - **补跑 `jwzz_cross` 的完整变量隔离**（同池/同参数/同 buy=open）：
      | 报告 | 卖出价 | limit_open | total | sharpe | 回撤 | alpha | beta | 年换手 |
      |---|---|---|---|---|---|---|---|---|
      | `133333`/`142049` | 收盘 | keep | −119.27% | −2.153 | −132.3% | −2.87 | 1.85 | 327.9 |
      | `152502` | **开盘** | keep | **+1207.42%** | 1.364 | −77.1% | 1.27 | 2.35 | 327.9 |
      | `142727`/`151811` | 开盘 | **reseal** | **+21108.51%** | 2.306 | −67.2% | 2.21 | 2.20 | 314.7 |
      - **卖出价净贡献**：−119.27% → +1207.42%（+1327pp、夏普 −2.153→+1.364）；机制推测为
        「避开强势票次日的收盘回落」—— 但实测卖出日 open vs close 差 **−0.69%**
        （开盘价反而更低），机制**尚未完全解释**（推测档）。
      - **涨停开盘 keep→reseal** 再 +207 个百分点（夏普 1.364→2.306）。
      - ⚠️ **`+21108%` 不可作收益预期**：成本 = 初始资金的 **3896%**（年换手 314.7 倍）、
        **beta 2.20**（基准等权全池只 +26.07%）、幸存者偏差 + ST 前视偏差。
      - ⚠️ 截图里「等权全池收益 24907.76%」是误读 → 那是 `return_per_utilized_capital`
        （=249.08），**基准实际只有 +26.07%**。
      - **hold 那组质量高得多**（同开盘卖+reseal）：回撤 −26.8% vs −67.2%、
        beta 0.40 vs 2.20、换手 59.5 vs 314.7、成本 39% vs 3896%。


- 🆕 **新增策略 `jwzz_limit_pre`（JWZZ 隔日涨停预判）**。
  - 动机：JWZZ 族此前「信号日收盘成交」的假设不可执行（v2 口径错误）。
    改成「信号日收盘挂**涨停价条件单**，次日盘中触板即成交」后假设**可执行**，
    本策略把「预判」做进**信号**里：用**次日涨停价**替代信号日收盘价算 JWZZ 偏离度并排序。
  - 时序（**无前视**）：成本线 `X3(t) = 0.01×EMA(amount,p)(t)/EMA(volume,p)(t)`
    **只用 t 日及之前**的完整量额；次日涨停价 `UP(t+1) ≈ close(t)×(1+幅度)`
    —— 交易所涨停价 = round(昨收×(1+幅度),2)，昨收 = t 日收盘 → **t 日收盘当场可算**。
  - 执行：t 日收盘挂条件单 → t+1 盘中触板成交（引擎 `buy_mode=limit_trigger` +
    `core/limit_price.limit_trigger_buy`；一字板买不进、日线分不出触板时刻 → 偏乐观）。
  - 卖出按**预测**排名掉出前 N（与 `jwzz_cross` 结构对称）；`meta` 带
    `pred_jwzz` / `actual_jwzz` / `rank` → 报告里可看「预判准不准」。
  - ⚠️ 三个已知局限：① 阈值在此口径下恒真（涨停溢价本身值 100~200‰）→ **不设
    threshold 参数**，筛选全靠排序；② 排序被板块污染（双创 20% vs 主板 10%
    → 预测值天生多 100‰，偏向双创）；③ 涨停价取整到分在复权空间无意义 →
    用比例近似（误差 ≤0.2%），引擎侧用精确 raw 涨停价成交。
  - 顺带修掉 `limit_trigger_buy` 的两个真 bug（详见下文「涨停触发买入」条目）：
    ① 函数不支持 numpy 数组 → 统计层向量化路径被静默吞掉 → 成交价退化成开盘价；
    ② `high` 分支不可达 → 实际口径成了「收盘必须封住涨停价」，与实盘
    「盘中触及即成交」不符 → 未触发次数被严重高估。

- 🧪 **回测新增「买入价口径」诊断档位（隔日涨停触发买入），默认不变**。
  - 起因：用户设想「信号日挂涨停价条件单」能否替代 v3 的隔日开盘买入。
    实测两个前置事实（探针，只读）：JWZZ 信号日**收盘涨停占 77.2%**（其中一字板 26.7%
    买不进、炸板 73.3% 可成交）；若改成「用 day2 涨停价算 JWZZ」，阈值 95 会
    **99.8% 通过**（涨停溢价本身就值 100~200‰）且排序被板块污染（双创占 77%）→ 改信号不可行。
  - 本次只做**改执行**的诊断：信号逻辑与策略公式**一行未改**，只把买入价从
    「执行日开盘价」换成「执行日涨停价」（信号日收盘挂条件单、执行日触板即成交；
    未触发 / 一字板买不进 → 当日不建仓，该份额度为现金、不重分配）。
  - 实现：`core/limit_price.py::limit_trigger_buy`（唯一判据）+ `stats.py` 新增
    `buy_mode` 参数与 `EXEC_MODEL_LIMIT_TRIGGER`；`OC`（开盘→收盘）与
    `OC_TRIGGER`（涨停→收盘）**并列**，v3 路径一行未动。
  - ⚠️ **默认路径逐位不变**：不给 `buy_mode` 时净值 / 指标 / 逐笔与改动前完全一致
    （`test_limit_trigger_buy.py` 断言 + 既有 299 项测试全过）。
  - ⚠️ 日线口径分不出盘中触板时刻 → 把「当天触及过涨停价」当成「在涨停价成交」
    → **高估可达性**，报告 flags 里显式声明；`metrics.equity_model` 随之变成
    `weight_next_limit_trigger_strict_fill`（自证口径，**不可与 v3 数字直接对比**）。
  - 🐛 **修掉两个真 bug（本条早期报出的数字全部作废）**：
    ① `limit_trigger_buy` 不支持 numpy 数组 → 统计层向量化路径抛 ValueError
    被 `except` **静默吞掉** → `OC_TRIGGER` 全为 1.0、逐笔买入价退化成开盘价
    → **整个新口径的净值与逐笔都是错的**；② `high` 分支不可达（前一个
    `if close < 涨停价 → return False` 提前返回）→ 实际口径成了「收盘必须封住
    涨停价」，而实盘是「盘中触及即成交」→ 未触发次数被严重高估。
    另修：`limit_prices` 同样数组不安全；`sane` 判据 `abs(ratio-1)≤0.5` 会误杀
    「触板后收盘回落」的合法成交；涨停价在 `stats.py` 里被**重复实现 3 份**
    → 收敛到唯一权威函数。
  - 接口：请求体可选 `buy_mode`（`open` / `limit_trigger`），落 `scope.buy_mode`
    与 `limit_trigger` 统计段；启动器回测范围页加了对应下拉框。
  - **诊断结果（严格单变量对照，同池 3973 只 / pool_signature=3ef855c5 / spec e0c58109）**：
    v3 隔日开盘 = **破产**（total_return −118.17%、sharpe −1.62、后两段起点 ≤0 不可解读）；
    新口径涨停触发 = +479.60% / sharpe 2.10 / 回撤 −33.32%，但
    **资金利用率 87.45% → 29.63%**、成交笔数 4225 → 944（−78%）、条件单未触发 3743 次、
    1053 次涨停价取不到退回收盘价、换手 326 → 77 倍/年。
    阶段拆分：新口径第 1 段仍为 −21.12%，收益集中在后三段。
    ⚠️ **不能说「新口径更好」** —— v3 侧是破产路径（绩效数字不纳入对比）；能并列比的只有
    利用率 / 笔数 / 未触发次数。且日线分不出触板时刻 → **高估可达性**，真实更差。
    结论：这是「另一种执行方式」（少量、买在涨停价、换手低），不是「更好的策略」；
    §零·补的裁定（JWZZ 期望收益为负、不再作默认候选）**依然成立**。
    详见 `docs/jwzz-backtest-2026-11-16.md` §零·补二。

- 🔧 **回测进度条「跳动」+ 合并提速**（根因与证据见 `docs/progress-bar-jump-diagnosis.md`）。
  - 根因：一次回测读盘 4 轮，只有第 1 轮报进度 → 371 秒就到 100%、之后 700 多秒静默；
    `total` 三个写入点口径不同 + 前端每轮重设 `Maximum` → 比例尺被重设（跳动）。
  - 修法：阶段化进度（`strategies/core/progress.py`，回测 6 阶段 / 推荐 5 阶段），
    `percent` **单调不减**、任务结束才到 100%；每轮取数都上报（策略内部走线程局部
    接收器）；前端进度条固定 0~100、只认 `percent`。
  - 提速：取数缓存键去掉 `fields`，按「所需列 ⊆ 已缓存列」命中；预检一次取齐标准列
    → 策略取数零 I/O（150 只实测 20.07s → 12.74s）。缺列必须补读；**取数失败不入缓存**。
  - 接口：`/backtest/progress`、`/recommend/progress` 新增 `percent` / `stage` /
    `stage_label` / `stage_index` / `stage_count` / `stage_done` / `stage_total`；
    旧 `done` 改为按总体百分比折算（`total` 不变）。启动器已同步，需重新构建 exe。
  - 诊断日志已全部清理。待用户实跑一次全市场回测做端到端确认。

- 🔴 **回测成交口径 v3：信号日隔日执行，买入=执行日开盘价、卖出=执行日收盘价**。
  - `stats.compute` 把目标权重整体右移一格：信号在收盘算出，`s+1` 才建仓/清仓；
    新建仓只吃 `open(s+1)→close(s+1)`，存量持仓继续吃 `close(s)→close(s+1)`，
    避免把隔夜跳空算给当时还没买入的资金。
  - 逐笔 `buy_price` 取执行日未复权开盘价、`sell_price` 取执行日未复权收盘价；
    停牌/缺 open 时显式计数并告警 `open_price_fallback`，不静默降级。
  - 一字板物理买不进、涨停开盘撤单、异动过滤、买入价上限的判定仍在**执行日**，
    信号日仍是 `common[t-1]`；`max_buy_price` 依旧比信号日收盘价。
  - `metrics.schema_version` 2 → `3`，`equity_model` 改为
    `weight_next_open_close_strict_fill`；**v2 与 v3 报告不可直接对比**。
  - 单日策略推荐同步为「成本=执行日开盘价，卖出结算=执行日收盘价」，卖出档显示浮盈亏。
  - 单测覆盖新成交价、权重右移、一字板/撤单/延后清仓/价格上限的日期对齐。

- **回测新增「买入价上限」**（执行层约束，**不是**范围口径，故不 bump `SPEC_VERSION`）：
  - 请求体可选 `max_buy_price`（元，**未复权**）：**信号日**(t-1)收盘价高于此值即放弃建仓；
    `None` / `<=0` = 不限（与旧回测完全一致）。**只管建仓**，已持有不受影响（按原策略卖出）。
  - 口径：信号日收盘价用 `raw_by_code` 的**未复权**价（与用户看到的股价同量纲），
    不能拿 hfq 复权价去比绝对阈值；读数缺失 = 判不出来 → 默认放行并显式计数，
    不当作「没超过」。拦下的目标权重当日为现金、不重分配。
  - 归因：与 `limit_up`（一字买不进）/ `limit_open_cancel`（撤单）/ `abnormal`（异动滤除）
    **分开计数**；逐条明细进 `scope.feasibility.build_failures`，`reason = price_above_max`。
    报告 schema `backtest-report/3` → `/4`，索引新增 `max_buy_price` /
    `price_skipped_builds` / `price_undecidable_passed` 三个字段。
  - 前端：启动器回测参数区加「买入价上限(元)」输入框，留空 = 不限；结果头部回显本次上限。
  - 测试：`test_max_buy_price` 6 项（建仓拦截 / 只管建仓不管持有 / 卖出后重建仍拦 /
    判不出来放行 / 默认关闭 / 恰好等于上限放行）。

- 🔴 **全市场清单 / 名称统一走本地，「取到就落盘」**（承接上一条「ST 名单本地优先」）：
  - **下载侧**：全市场 A 股代码清单**不再联网取**。旧口径是「`download_settings` 缓存
    12 小时 → 过期在后台重取 `stock_info_a_code_name`」（实测冷启动 27~36 秒、
    被限流时 **167 秒**），而它在 `/start` 的**同步路径**上 → 用户第一次点「开始下载」
    必然撞上 60 秒预算（超时 → 「A 股代码列表获取失败（数据源无响应）」）。
    现在直接读**本地主数据表 `stock_meta`**（`price_store.all_stock_codes()`，零网络）；
    **刷新是显式动作**：每日调度或 `POST /api/stock/meta/refresh` → 结果**落盘**；
    本地表为空（首次安装）才联网刷新一次并落盘；仍为空才明确报错，不给空清单。
  - **顺带删掉第二份副本**：`download_settings.universe_codes`（只存代码、**不存名称**
    → 与主数据迟早分叉）+ 那条后台刷新线程。清单与名称现在**同一份**。
  - **回测侧**：ST 名单的在线兜底**取到就落盘**（`price_store.upsert_stock_names`
    → 并入 `stock_meta`）→ 不再「每次都重新来一遍又不存」（那张表冷启动 27~50s，
    只放进程内缓存的话**每次启动都要重取一遍**）。
  - **主数据刷新加超时 + 保留失败原因**：`refresh_stock_meta()` 原先直接调
    `ak.stock_zh_a_spot_em()`（akshare 多数接口**不设 timeout** → 数据源无响应时
    长时间阻塞，而它在调度线程与用户点击路径上都会跑）→ 改走 `_ak(..., timeout=120)`；
    `_ak` 顺带加 `raise_on_error` 选项（**失败原因不再被吞掉**）：默认仍返回 None
    （页面侧要「降级不报错」），需要写清根因的调用方（主数据刷新）改成抛异常 →
    实测数据源 502 / 代理失败时，报错能直接看出是哪一层坏了，而不是一句
    「A股列表为空」。
  - **测试**：`test_settings_download` 的清单用例改写为「本地优先 / 本地为空才刷新并
    落盘 / 刷新失败明确报错」；`test_data_names` 新增「在线兜底必须落盘」
    +「本地够用时不联网也不写库」。

- 🔴 **回测的 ST / *ST 名称名单改成本地优先**（统计口径 `2026-11-20.a` → `2026-11-23.a`）：
  - **旧口径**：每次都联网取 `akshare.stock_info_a_code_name` 全市场表（冷启动实测 **50.8s**、
    5581 行），进程内缓存 24h。两个硬伤：① 断网 → 回测**直接跑不了**（名单取不到 →
    中止，`universe.ScopeDataUnavailable`）；② 在线表比本地主数据表 `stock_meta`
    （**5931 只、名称 100% 有**）少 **350 行** → 缺名称的那 57 只在 ST 判定里
    被当成「非 ST」放进来。
  - **新口径**（`strategies/core/data.py`）：**本地 `stock_meta` 优先**（零网络、离线可跑、
    覆盖更全）；本地对目标池覆盖 <95% 才联网**只补缺口**（不覆盖本地已有项）；
    两边都取不到 → 仍然**中止**（纪律不变，绝不静默当成「没有 ST」）。
  - **快照要落盘**：本地名称表记 `stock_meta_synced_at`（最近一次成功同步时刻，
    由 `price_store.refresh_stock_meta()` 写入）→ 报告落 `st_names.source` /
    `st_names.updated_at` / `st_name_source` / `st_name_updated_at`；
    口径说明写明「名单来源 + 快照时刻」，快照超 24h 未更新显式声明「ST 状态可能滞后」。
  - **口径确实变了**（实测：同一区间 2023-11-13~2026-11-13、全池 5637 只）——
    在线表当场取 → ST 剔 **195** 只；本地快照（2026-11-20）→ ST 剔 **211** 只
    （差的 16 只是快照之后**撤销**了 ST 的，如 `*ST康佳A` / `*ST吉药`）→ 池子真的不同
    → 故 `SPEC_VERSION` bump 到 `2026-11-23.a`，**旧口径报告不可与新报告直接对比**；
    池子指纹新增 `st_src` / `st_at` → 同口径不同来源一眼可辨。
  - **实测**：本地取名耗时 **15ms**（在线 50.8s）；`st_name_coverage=1.0`、
    `source=local.stock_meta`；全池 ST 剔除 106 + *ST 105 = 211 只。
  - **测试**：新增 `test_data_names.py` 7 条（本地优先不发网络 / 本地空才联网兜底 /
    覆盖不足只补缺口且不覆盖本地项 / 两边都没有则记原因 / 来源与快照时刻透出 /
    名单取不到仍中止 / 来源与快照回传给报告层）。

- 🔴 **单日策略「数据齐否」不再用比例阈值，改成逐票事实 + 豁免集**：
  - **旧判据（脆弱）**：「全库逐票算落后于信号日的只数，超过 `max(5, 总数×1%)` 就算没齐」
    （`features/download/service.py` 的 `_staleness_tolerance`，`freshness()` 与
    `trading_day_context()` 两处共用）。2026-11-20 实测顶不住：全市场 5637 只里
    **5572 只已更新到信号日**，剩下 65 只与 `core.stock_status.suspended_like_codes()`
    **完全重合**（交集 65、剩余 0）—— 全是**停牌/退市**票，本来就没有信号日行情、
    **补也补不到**，却把阈值（当时 56 只）顶穿 → 单日策略被拦，还提示
    「收盘数据未下载完成 / 等待补齐」（那 65 只永远补不齐）。临时止血（阈值 5%）随之删除。
  - **新判据**（`market_gap()`，单一来源，逐票三层）：
    ① **豁免集** =「本来就没有」的票 —— 停牌/退市（`core/stock_status` 逐票标记）、
       未上市（交易所**真实上市日** > 信号日）→ 补也补不到，不算缺口；
    ② **缺口集** = 落后于信号日且不在豁免集 → **非空即「没齐」**，并给出**缺口清单**（代码）；
    ③ **下载任务结论**作为**依据**透出：最近一次全市场任务（scope='all'/'downloaded'）的
       完成状态、`span_end`、是否覆盖信号日、失败/停牌计数 → 让人知道该等还是该重跑。
  - ⚠️ **任务状态不是唯一判据**（实测反例）：现有任务都是「按缺口排队」的增量任务
    （只排当时落后的票），**不是**「全市场覆盖」任务 → 「任务成功」≠「全市场都齐」。
    实测 2026-11-20 那轮任务 `completed=5572 / failed=294 / suspended=65`，
    而现在判缺口为 **0** —— 那 294 只后来都补上了 → 任务清单只能当佐证。
  - **实测**（信号日 2026-11-20）：`data_ready=true`、`gap=0`、`exempt_suspended=65`、
    `exempt_not_listed=0`、`listing_ready=true`；任务 `dl-394ba4b9…` completed、
    `span_end=2026-11-20`、覆盖信号日。
  - **前端**：前置检查弹框改说「还差 N 只：代码…」+「另有 N 只停牌/退市、N 只未上市，
    本来就没有该日行情，不计入」+「最近一次全市场下载：补到 X（失败 N 只）」；
    等待文案从「covered/total」改成「还差 N 只」（原来把停牌票也算成没覆盖）。
  - **测试**：新增 `test_settings_download.DataGapTests` 8 条（停牌豁免 / 未上市豁免 /
    真缺口仍拦得住 / 上市日表取不到不豁免 / 任务结论透出 / 无任务时明确说明 /
    freshness 走缺口口径）；`test_conventions` + `test_universe_scope` +
    `test_settings_download` 共 **75 条全过**。
  - ℹ️ 这**不是**回测范围口径（不改池子 / 基准日 / 剔除），故**未** bump
    `universe.SPEC_VERSION`。

- 🔴 **统计口径 `2026-11-18.a` → `2026-11-20.a`：「上市日」不再用「库里最早日K」近似**：
  - **旧口径（错）**：`strategies/core/data.code_first_dates()` 取的是**本地库最早日K**，
    而本地库的下载起点是 `2021-08-02` → 实测 5601 只里 **4283 只**的「最早日K」= 那天
    （连 `000001` / `600519` 都被记成那天上市）→ 判定基准日改成区间起点后
    「天龄 = 0 ≤ 90」→ `ipo` 一次剔掉 **5599 只**、实跑只剩 2 只；
    而页面预览按「今天」算只剔 430 只 → **预览与实跑口径分叉**。
    根因不是阈值，是**用错了量**：那不是上市日。
  - **新口径**：上市日取**交易所公布的真实上市日** —— akshare 封装的交易所官方批量表
    （沪主板 `stock_info_sh_name_code("主板A股")` + 沪科创 `("科创板")` +
    深市 `stock_info_sz_name_code("A股列表")` + 北交所 `stock_info_bj_name_code()`），
    四个接口并行、实测合计 **5580** 只（与本地主数据 `stock_meta` 的 5580 一致），
    单接口 2~19s。落盘到新表 `price_store.stock_listing_dates`
    （**独立于 `stock_meta`**：那张表按「当前在市清单」差量同步、退市票会被 DELETE，
    而退市票的上市日恰恰要留着）→ 冷启动约 20s 一次，之后**本地命中、零网络**。
  - **取不到 = 中止，不静默降级**（与 ST 名单同一纪律，`universe.ScopeDataUnavailable`）：
    上市日表整体取不到、或对目标池子覆盖 <95% → **中止回测**并给可操作的下一步
    （恢复网络 / 取消「剔除新股·次新股」）。「勾了剔除却一只没剔」会让报告的剔除明细
    看起来像「本来就没有新股」，口径指纹也算不出差别。
  - **兜底**：少数票不在交易所**当前**上市表（已退市等）→ 用「库里最早日K」**保守兜底**
    （最早日K ≥ 真实上市日 → 天龄偏小 → 偏多剔，不会让新股期行情漏进池子）；
    兜底只数与「完全取不到」的只数都落盘，读者能分开看「真实数据」与「兜底」。
  - **实测对照**（全池 5590 只）：

    | 判定基准日 | 旧口径剔 | 新口径剔 | 新口径剩 |
    |---|---|---|---|
    | 2020-11-20 | **5590 只（池子归零）** | 2088 只 | **3502 只** |
    | 2021-11-20 | 1653 只 | 1688 只 | 3902 只 |
    | 2022-11-20 | 1147 只 | 1147 只 | 4443 只 |

    → **全市场池不再被误杀**；`as_of` 越早，旧口径的杀伤力越大（越早的区间池子归零）。
  - **配套**：`data.code_first_dates()` 更名 `earliest_bar_dates()`（语义澄清：
    它**不是**上市日，只作兜底）；新增 `data.load_listing_dates()` /
    `listing_source_status()`；`scope.exclusion` 落盘 `listing_date_source` /
    `listing_date_coverage` / `listing_date_covered` / `listing_date_fallback` /
    `listing_date_unknown`；`spec_signature` 的 `LISTING=` 项同步改为
    `exchange_listing_date`（指纹随口径变 → 旧报告一律视为旧口径，不可直接对比）。
- 🔴 **单日策略被「收盘数据未下载完成」误拦（2026-11-20 实测）**：
  判据是「全库逐票算落后于信号日的只数 > max(5, 总数×1%)」。实测全市场 5637 只里
  **5572 只已更新到信号日**，剩下 65 只与 `core.stock_status.suspended_like_codes()`
  **完全重合**（交集 65、剩余 0）—— 全是**停牌/退市**票，本来就没有信号日的行情、
  **补也补不到**，却把阈值（5637×1% = 56）顶穿 → 单日策略被拦，还提示
  「收盘数据未下载完成 / 等待补齐」（那 65 只永远补不齐）。
  - **临时**把容忍阈值放大到 5%（`_staleness_tolerance`：下限 20 只 / 5%）：
    放大是安全的 —— 真故障（下载任务挂了 / 网络断 / 数据源挂了）会让**成千上万只**
    一起落后，几十只这个量级只可能是「本来就没有」。
  - 🔴 **这是临时值，不是最终判据**：正事见 `todo/backlog.md` —— 改成按
    **下载任务状态**（任务表里的完成结论 / `span_end`）判断「信号日的数据有没有取齐」，
    不再全库逐票扫（每次判一次 2~6 秒）+ 按比例猜。
  - 两处判据（`freshness()` 前端守卫 / `trading_day_context()` 后端 409）现在
    **共用同一个** `_staleness_tolerance()`，不再各写一份。
- **前端：回测的「基准（指数）对比」从「回测范围」页搬到「回测结果」页**
  （待办清单第 1 条）：
  - 范围页不再有基准输入（基准是**结果的对照物**，不是回测的输入条件）；
    范围页留一行**只读回显** + 「去选择」按钮 —— 免得用户在范围页点「开始回测」时
    不知道到底带没带基准。
  - 结果页新增「基准对比（指数）」下拉，指数清单**复用个股页那份**
    `GET /api/history/indices`（实测 11 个指数；本地无行情的标「· 本地无行情」），
    选择持久化到 `settings.json` 的 `bench_code`（跨会话保留：它恰恰是**下次回测**
    才生效的选项，每次进页面重选太烦）。
  - 🔴 **修掉一个静默错算**：旧默认值 `"000300"` 不符合指数代码形态（后端认的是
    「市场前缀 + 6 位数字」，如 `sh000300`）→ 后端会把它当**个股**去取（000300 是只个股）
    → **算出来的 alpha/beta 是个股的，界面上却毫无提示**。现在从指数清单里选，
    形态不会错。
  - 🔴 **两个口径不再混**：净值图上那条金线**恒为**「等权全池买入持有」
    （后端 `equity_benchmark` 的口径），与选哪个指数无关 —— 卡片名由「基准收益」改成
    「等权全池收益」、图例由「基准」改成「全池等权」；alpha / beta / IR **有值才显示**
    （摆一张空卡片比不摆更让人以为「结果是 0」）。
  - 完整回测请求体的 `benchmark` 改为取结果页的选择；`/api/strategies/recommend`
    那一路**删掉** `benchmark` 字段（后端签名里根本没有，传了也是忽略 —— 留着
    会让人以为它生效）。
  - 历史报告重放按**报告里记录的** `scope.benchmark` 渲染（新增「本次报告：…」行），
    **不依赖当前页面选择**；换一份结果时该行一起清空。
  - 🆕 **结果页的净值图上叠加所选指数的收盘曲线**（只画收盘价、**一条线**）：
    - 数据前端自算（`GET /api/history/index/{code}` 取日K 的收盘价）—— **不动后端口径**：
      后端 `equity_benchmark` 恒为「等权全池买入持有」，要改成「某条指数曲线」就是改口径，
      会影响所有历史报告的可比性；前端只多画一条线，报告一个字节都不变。
    - 归一化用报告的 `scope.initial_capital`，起点 = **报告区间内**指数的第一根收盘价
      → 与组合同起点、同纵轴，可直接比高低。
      ⚠ 踩过坑：归一化基准若取「指数序列的第一根」（能到 2005 年），整条曲线会放大几十倍
      （实测首值 383513 而不是 100000）——真实验证抓到的，不是想出来的。
    - 日期对齐用**前向填充**（取 ≤ 该日的最近一根收盘价），不插值、不外推；
      指数行情比报告区间短时（实测只到最后一个已落盘的交易日）末尾会是平线，
      **并在界面上写明「行情只到 X，末尾几天是平的」** —— 不说明会被当成「指数没涨」。
    - **换指数不重跑回测**：下拉一切就重画（指数日K 进程内缓存，来回切不再打后端）。
    - 图例三条线各说各的：`组合` / `全池等权`（恒为等权买入持有）/ `指数 沪深300`。
      「本次报告」那行文字写的是**报告里记录的**基准，图上画的是**当前选择的**指数 ——
      两者可以不同（重放一份用别的指数跑出来的历史报告），各说各的、不混。

### 新增

- **策略 `jwzz_htop`（JWZZ 强势区买入 / 下穿或破 HTOP 清仓）**：
  - 买入：JWZZ 处于强势区时按偏离度降序取前 `top_n`（默认 10）作候选，
    对尚未持仓的票每只固定 `M`（默认 0.05 = 1/20）——**不是总仓位均分**；
    候选里已持仓/停牌/无 HTOP 的名额留成现金，**不向后补位**。
  - **持有不因跌出前 N 卖出**（与 `jwzz_cross` 的根本差别，持仓数可累积超过 N）；
    只在两个事件清仓：JWZZ 收盘下穿阈值（默认 95‰）或当日**最低价下破 HTOP**。
  - 🔴 HTOP 与回测**同复权口径**（`compute_matrix(adjust=ctx.adjust)`）：
    拿 qfq 的 HTOP 比 hfq 的 low 会在除权日凭空「下破」；内核复用
    `formulas.peak.top_price_peak_price_series`（与副图指标 HTOP 同一份）。
    HTOP 参数固定（tri_decay / 10% / 0 / 80 箱），不暴露为策略参数；算不出则不买。
  - 触发条件用最低价，**成交仍按引擎收盘价**（实盘可用条件单在 HTOP 价位挂单，差异写进文档）。

### 变更

- **修复：历史数据下载页「起始年份」被静默吞掉 + 请求区间起止颠倒**：
  - **旧行为（错）**：①「仅补最新」勾选时**不传** `start_date`，且起始年份控件被置灰 →
    用户把起始年份改成 2020 再点开始，跑的仍是「只补库内最新日之后的新增」，
    **2020 起的历史根本不执行**（用户反馈原文：「前面的又不执行？」）；
    ② 增量任务在库里已是最新时，`span_begin`（= 最新日 + 1 = 明天）**大于**
    `span_end`（= 应有交易日 = 今天未收盘时的昨天）→ 界面显示
    **「本次请求区间：2026-11-18 ~ 2026-11-17」**这种起止颠倒的假区间，
    看着像「要下今天（还没收盘）的数据」。
  - **新行为**：
    - 起始年份**始终可用**；把它改到当前已覆盖起点（`auto-state.cover_begin`）之前时
      **自动取消「仅补最新」**，切到完整下载去补那段缺口；页面常驻一行说明
      「当前模式下起始年份到底起什么作用」，不再让用户猜。
    - 「仅补最新」的勾选状态持久化到 `settings.json`（`DownloadIncremental`），
      与起始年份一起构成下载意图，**跨会话保留**（原先每次进页面都退回默认值）。
    - 顺带修掉「**起始年份被页面重置**」：构建页面时的默认赋值会触发
      `SelectedIndexChanged` 并**立刻存盘**，用户改好的 2020 一进页面就被写回默认年。
    - 增量任务「已追到应有交易日」时不再编区间，改显示「已最新：无新增交易日可补」
      （新增字段 `requested_note`）；完整下载的请求区间终点改用**应有交易日**
      而不是自然日（今天未收盘时不该显示要下今天的数据）。
  - 口径：增量 = 只补库内最新日之后的新增（**没有历史起点**）；
    补更早历史 = 完整下载（阶段 2 只下「起始日 → 库内最早日 − 1」这段缺口，
    不重下已有区间）。回归见 `test_settings_download.py`。
  - **顺带修：后端重启后第一次「开始下载」必然报「数据源无响应」**：
    全市场代码清单（`stock_info_a_code_name` 要翻 18 页）冷启动实测 **27~36 秒**，
    而取数预算只有 20 秒 → 首次调用必然超时（数据源其实好好的）。取数预算放宽到
    60 秒、前端 `/universe` 预估的探测超时放宽到 90 秒；**根治办法是下面的
    「清单缓存优先」**（预算只是兜底）。
  - **修：两轮任务的进度条长时间停在 0%（看着像卡死）**：
    股票级计数（`completed`）按股票只数记，只在**两个阶段都落定**后才 +1；
    而队列顺序是「先把所有股票的近期段跑完，再跑历史段」→ 第一轮跑完时计数仍是 0。
    实测：跑了 8 分钟、近期段已就位 1384 只，界面仍显示
    「已处理 0 / 共 5580　进度 0.0%　已用 01:53」。
    进度条改用**阶段行**口径（`phase_settled / phase_total`，总行数 = 只数 × 轮数），
    并显示「第 1/2 轮：近期段 954，历史段 0」；接口新增
    `phases` / `phase_settled` / `phase_total` / `phase1_settled` / `phase2_settled` /
    `phase_percent` / `current_phase`。

- **修：更早段（补更早历史）被整体跳过 —— 起始年份设了也白设**（本次最严重的一个）：
  - **现象**：起始年份改成 2020，任务 5580 只「全部完成、0 失败」，但库里
    **最早日 K 仍是 2021-08-02** —— 2020 起的历史一条没补（用户原话：
    「前面的又不执行？」）。
  - **根因**：更早段的跳过判断 `_no_older_history(code, stop)` 里，`stop`
    （缺口终点）本身就是「**库内最早日 − 1 天**」算出来的，于是
    「库内最早日 > stop」**恒为真** → 每只票的更早段都被判成「本来就没有历史」
    而直接标完成（一次网络请求都没发）。
  - **修法**：
    - 删掉这个恒真判断，改为**实际抓一次缺口段**；
    - 抓到 → 更早历史真正入库（实测股票池 42 只 → 39 只已补到 2020-01-02）；
    - 抓不到 → 这只票在缺口段确实没有交易（上市更晚 / 数据源没有更早数据）
      → 算完成，**不算失败、也不标停牌**（它近段数据是好的，标停牌会让它被
      后续自动更新 / 闲时任务排除掉，等于凭空丢票）；
    - **全局故障**（数据源整体不可用）时不能这么判 → 那时按普通失败走重试，
      否则一次故障就把更早历史永久跳过；
    - 顺带删掉已无用的 `_no_older_history`（拿库自己的覆盖起点比自己，语义不成立）。
  - 回归：`test_settings_download.py` 新增 3 条（更早段必须真的去抓 / 空结果算完成
    且不标停牌 / 全局故障算失败）。**原来那条测试恰好把 `_no_older_history`
    打了假桩（返回 False）才通过** —— 已去掉该桩，让测试走真实逻辑。

- **修：全市场代码清单每次都要现取，慢一点就「任务启动失败」**：
  `stock_info_a_code_name` 要翻 18 页，实测耗时随数据源状态剧烈波动
  （冷启动 27~36 秒，被限流时 **167 秒**），而它在 `/start` 的**同步路径**上、
  启动器超时有限（120s / 90s）→ 报「A 股代码列表获取失败（数据源无响应）」，
  而数据源其实是好的、只是慢。
  - 清单改为**缓存优先**（存 `download_settings`，随数据目录走，12 小时有效），
    调度器在**后台线程**刷新 → 用户的点击几乎总是命中缓存（毫秒级）；
  - 联网失败但有陈旧缓存 → 用陈旧缓存兜底并打印缓存年龄（**不静默**）；
  - 既没缓存又取不到 → 明确报错。
  - 口径不变：缓存里存的就是同一份网络清单（**没有**改用本地 `stock_meta` ——
    它有 5931 条、含已退市的票，与网络清单 5580 条语义不同）。

- **修复：偶发测试失败（约一半概率）与「空壳分片库」**：测试把全局数据目录
  （`db.BARS_DIR` 等）指向临时目录后**不恢复** → 后续用例继承已删除的目录，
  `db.connect()` 在那里重建「空壳分片库」（只有 `_meta`、没有 `daily_bars`）→
  读路径查 `daily_bars` 报「no such table」、完整性校验误报「缺少数据表」，
  Windows 上临时目录还删不掉（WinError 32 / 145）。
  - `_shard_years()` 现在只认**真的有 `daily_bars` 表**的分片
    （`db.is_bars_shard`：只读探测，且只探测「小到不可能含表」的小文件，
    不碰大库句柄 → 不产生 Windows 锁竞争）。
  - 测试基建：新增 `test_support.isolate_data_dir()`，统一「指向临时目录 +
    用完恢复原值」。
  - ⚠️ **用户数据盘未受影响**（已核查 6 个分片库表结构完整、无多余空壳文件）。

- **新增主图叠加指标「筹码密集上沿」（HTOP）**：当日筹码分布沿价格轴看往往**不止
  一座山**。本指标取**位置最靠上**（= 价格最高）的那座山的**峰顶价位** ——
  判据只看**位置**、**不看筹码高度**（哪怕它比别的山矮得多也算数），
  等价说法是「从最高价往低价走，遇到的第一座山的峰顶」。
  画成主图上的一条水平线，即可在 K 线上直接看到「筹码密集区的上沿在什么价位」。
  - ⚠️ **与 `COST` 的峰位价是两个不同的点**：峰位价取**最胖**的那座山（占比最高），
    本指标取**位置最高**的那座山 —— 同一张分布图上可以是完全不同的两个价位。
    实测（上海电影 601595，2026-11-17）：峰位价 36.30，本指标 43.33；
    历史 1282 天里两者仅 31% 同日相等，本指标**永远不低于**峰位价。
  - 口径唯一实现处：`formulas/peak.py::top_price_peak_price_series`（中立内核包）。
  - 新增图元 `kind="hline"`（主图水平阶梯线）：与 `line` 数据同构，只是渲染成
    **每日期一段水平线**（step line）而非折线 —— 「价位参考线」必须保持水平，
    用折线画会在价位变动处变斜，读起来不像参考线。
  - 参数 `min_pct`（峰最小占比 %，默认 0）：价格轴高端由噪声造成的零星小峰会
    成为「位置最高的峰」，需要时可用它抬高门槛。
  - ⚠️ **噪声门槛 `min_ratio`（占主峰比例 %，默认 10）**：「不看胖瘦」不等于
    「不看噪声」—— 分布高价端常挂着占比 0.0000x% 的**残留尖刺**（早被换手稀释
    的历史持仓），只看位置会把它选成「位置最高的峰」→ 画出的价位**远高于当日
    真实密集区**（实测 601595 / 2026-07-14：选到 37.81，而那天收盘才 15.83）。
    故要求峰的占比 ≥ 本帧主峰的 `min_ratio` 倍才算一座「山」；主峰自身恒满足
    门槛，候选永不为空。门槛**只挡噪声，不参与「挑哪座山」**（挑山仍只看位置）。
  - 没有峰的交易日 → 序列留空（不画），不拿 0 或峰位价顶替。

- **勾了「剔除 ST/\*ST」但名单取不到 → 明确中止，不再静默降级**：
  - **旧行为（错）**：ST 名称名单（akshare 全市场表）联网失败时被 `except: pass`
    吞掉 → 一只 ST 都没剔，但报告的「剔除明细」里只是**没有 st 这一项** →
    看起来像「本来就没有 ST」，口径指纹也算不出差别。
    实测后果：两份报告 `spec_signature` **完全相同**，池子却差 **126 只**、
    收益差 5% → 「同口径」的结论直接失效。
  - **新行为**：取不到 → `universe.ScopeDataUnavailable` → **HTTP 400 + 可操作提示**
    （取消该剔除项 / 恢复网络）；覆盖不足 95% 同样中止（未覆盖的票会被当成「非 ST」）。
    口径版本 `SPEC_VERSION` bump 到 `2026-11-18.a` → 旧口径产出的报告一律视为旧口径。
  - 报告口径说明**显式声明**「本次未剔除 ST/\*ST」→ 分得清「没勾」与「勾了但没取到」。
  - 🆕 **池子结果指纹** `scope.exclusion.pool_signature`（`as_of` + 区间起止 +
    每项剔除只数 + 池大小 + 名单可用性）：`spec_signature` 只压常量，覆盖不到运行时
    差异 → 两份报告一比 `pool_signature` 就知道**池子是不是真的同一个**。
    配套落盘 `st_names` / `st_name_coverage`。
  - 前端：回测范围页的预览此前把 4xx 响应体**丢掉**（只显示「共 N 只」这种骗人的数字）
    → 现在把后端的中止提示原文显示出来。
  - 取数层加失败退避（5 分钟内不重试）+ `names_source_status()`（可用性能被判定）。

- **「涨停开盘应对」三档（全局生效，回测范围页切换）**：
  - 隔夜单在次日**涨停开盘**时的三选一：**不撤单**（照常买入，现状）/ **撤单**
    （涨停开盘当日不买）/ **涨停条件单**（炸板后收盘仍封住涨停价才进，否则撤单）。
  - 口径唯一实现落在 `core/limit_price.py` 的 `limit_open_action()`；引擎接线在
    `strategies/core/stats.py` 的**严格成交模型**段 —— 与「一字涨停买不进」**同一个建仓日、
    同一份 raw 数据**（口径同源）。
  - 参数落在**编排层**（`run_backtest(limit_open_policy=...)`，回测范围页选），
    **对所有策略生效**；推荐页**不适用**（实盘撤单时点是次日开盘）。
  - 撤单 = 该份额度当日是**现金**、**不重分配**给其他票；引擎次日仍会重试建仓
    （与「一字板买不进」同一语义，撤单≠永久放弃这只票）。
  - **单独统计**：结果与报告里给一组 `limit_open`（撤单笔数 / 涉及的目标权重合计），
    逐条明细并进成交明细表（备注「涨停开盘撤单」）—— 与「买不进」（物理约束）**分开归因**。
  - ⚠️ `reseal` 是**日线下的近似**：本项目无分钟级数据，涨停开盘的票 `high` 恒等于涨停价
    → 日线分不出「炸板后回封过」与「炸板后再没回去」，故取「收盘仍封住涨停价」，
    方向偏保守（已知近似误差）。

- **指数像个股一样看 K 线（个股分析页新增「指数模式」）**：
  - 指数**不是股票**：代码带市场前缀（`sh000001` / `sz399001`），落**独立表 `index_bars`**
    （独立库 `bars/indices.db`），无复权概念（没有除权除息）。
  - 新增 `core/indices.py`：指数清单与「是不是指数」的**唯一判定**（前端只做形态镜像，
    清单与名称一律走接口，不在 C# 里再抄一份清单 —— 两份清单迟早漂移）。
  - `core/kline_service.py` 取数按判定分流：指数走 `index_bars`（忽略 `adjust`），
    个股走 `daily_bars` → **指标计算自动支持指数**（`/api/indicators/batch?code=sh000001` 可算 MA）。
  - 新增两个接口：`GET /api/history/indices`（清单：code / 中文名 / 本地是否已落盘）、
    `GET /api/history/index/{code}`（K 线，原始价，与个股接口**同构**；`refresh=true` 增量补最新，
    本地没有该指数则从 1990 起拉全历史）。个股接口仍只收裸 6 位数字。
  - 前端：个股分析页进指数模式 —— K 线 / 主副图指标 / 周期 / 范围照常，
    个股专属页（基本信息 / 记录·消息 / 估值 / 扫雷 / AI 分析）与右侧筹码窗口自动隐藏；
    输入框直接敲指数代码、或从联想下拉选指数均可打开。
  - 修一处会直接打不开的坑：指数全历史日线响应约 **4.3 MB**，超 `JavaScriptSerializer`
    默认 2 MB 上限 → K 线与指标反序列化改用 `J.Ser()`（放开上限）。

- **RPS 强势池新增「选择日期查看」**：
  - 后端 `GET /api/history/rps-pool` 新增可选 `date`（YYYY-MM-DD）参数：指定查看某交易日的
    强势池（在池 / 入池 / 出池 仍相对该日的上一交易日计算）；省略时默认最新。
  - 所选日期不在已落库范围内时自动对齐到最接近（优先不晚于该日）的交易日，并返回
    `date_matched=False`、`requested_date` 告知前端；响应额外返回 `dates`（可用交易日序列）供前端做下拉。
  - 前端 `RpsPoolPage` 增加「查看日期」下拉框（顶部「最新」+ 已落库交易日降序），切换即按
    `?date=` 重载；每次加载后用后端返回的 `dates` 重建下拉并定位到当前查看日。

- **策略回测「股票池」改为「排除特征」筛选（去掉手动输入）**：
  - 基池固定为「全部本地已下载股票」；勾选即**剔除**对应特征的票。分类键：
    创业板 / 科创板 / 北交所（代码前缀）、ST / \*ST（名称）、新股（上市 ≤90 自然日）/
    次新股（90~365 自然日）、微盘股（最新总市值 ≤30 亿）。
  - 新增独立**股票池层** `strategies/core/universe.py`：`build(spec)` 按规则生成回测代码，
    `summary(spec)` 给预览；**小型键值缓存**（最多 8 种范围，范围不变直接复用，TTL 1h）。`backtest` 只消费
    codes、不感知规则；`routes` 只转发。原始数据（名称/上市日/市值）下沉到
    `data.load_names / code_first_dates / market_caps`，`backtest._load_names` 改为其兼容别名。
  - 后端 `BacktestRequest` 新增 `exclude: list[str]`，三个回测/推荐入口统一经 `_resolve_codes`
    调 `universe.build` 解析。
  - 新增 `GET /api/strategies/universe/summary?exclude=...` 返回基池/剔除后只数（复用同一缓存），
    前端勾选时实时显示「本地共 N 只 · 剔除后 M 只」。
  - 数据源：板块=纯代码；ST/*ST=`data.load_names`（akshare 全市场名称表，24h 缓存）；
    上市日=`data.code_first_dates`；市值=`data.market_caps`（`share_capital` 总股本 ×
    `bulk_latest_close`）。依赖外部数据的特征取数失败时静默降级（不剔除），不会把整池搞空。
  - 移除原先「自定义代码」文本框与解析（手动输入不再支持）。

- **策略 `peak_top` / `peak_thresh`：选股变量由 PEAK 改为 PEAKB（主峰簇占比）**：
  - 原来取「每日筹码分布最高单箱占比」(PEAK)；现改为与副图 **PEAKB 指标同口径**的
    「主峰簇占比 %」——沿主峰两侧累加**连续衰减**的箱（遇回升 / 超出峰位 ±`band_pct`% 即停）。
    数值更大、门槛更合理（不只看最尖的一箱）。
  - 新增两个可调参数：**峰宽 `band_pct`（价格 ±%，默认 20）**、**衰减容差 `tol`（%，默认 0.5）**，
    与 PEAKB 指标一致；信号 `meta` 字段 `peak` 改名 `peakb`，文案统一为「峰簇占比(PEAKB)」。
  - **计算层抽到 `chipformulas/core/peak.py`**（`peak_band` / `peak_band_series`），PEAKB 指标
    （`chip_peak_band`）只做展示包装、策略直接复用同一份实现 —— 策略选股结果与副图显示同源，
    可逐日直接对照，不再需要手动两边同步；同时消除了 `strategies → indicators` 的反向依赖。
  - 与 `/api/chip/rank` 周榜（SCR90）口径不同：批量走 `offline=False`（带锁仓修正），
    故对锁仓系数敏感的票会有差异；池子大建议用「股票池」跑，别直接挂全市场。

- **修复：锁仓比例不再拿「上市前快照」充数（次新股 r=0、不修正）**：
  - `_fetch_lockup` / 落盘命中路径新增**次新闸门**：十大流通股东报告期 **< 上市日**（用
    `price_store.earliest_bar_date` 近似）时，视为「尚未披露上市后流通股东」，按全流通兜底
    r=0、L=1.0（不放大换手），并标记 `fallback=True`。
  - 背景：次新股（如 920238，2026-07-24 上市）的首份「十大流通股东」季报要等到上市后一个
    季度才出；`_first_report_frame` 取到的 2026-06-30 是**上市前快照**（招股 / 挂牌期股东），
    两人占满 100% 流通股 → r 被封顶 95% → 1/(1-r)=20 把换手放大 20 倍，筹码塌成针尖，与
    通达信宽峰（90% 成本 51.93–67.77）严重不符。修正后 r=0，形态对齐通达信。
  - `features/stock/profile.py`：`_listing_date`（进程内记忆）、`_lockup_stale(row, code)`
    闸门前置、磁盘命中与 `sync_lockup` 同步接入；老股（报告期远晚于上市日）不受影响。

- **筹码矩阵缓存落地（磁盘 + 内存两级）**：
  - `compute_matrix` 的缓存由 `lru_cache(24)` 升级为 **磁盘持久 + 内存热缓存**：矩阵落盘到
    `<data>/cache/matrices/`（仓库外的数据盘，不进 git），键沿用原有 10 元组（含 `offline` 与
    `start/end/window`，保证锁仓修正等口径不混）。
  - 矩阵只由 `(code, formula, bins, start/window, offline)` 决定，**选股参数
    `band_pct/tol/top_n/threshold` 不动矩阵**；故「全量回测多次改时间参数」只重跑 4.4ms/只的
    `peak_band_series`，从 ~20 分钟降到分钟级。实测 3 只票改 `band_pct` 由 1.13s → 0.06s。
  - `end=None`（取最新）的键额外带「当日日期」令牌，按天自失效，避免拿到过期的「最新」矩阵。
  - 内存热缓存限 512 条（避免全市场 ~4.5GB 驻留），全量由磁盘兜底；`clear_matrix_cache()`
    一并清内存与磁盘。

- **筹码矩阵每日增量落盘（SQLite，复用价格库格式）**：
  - `tri_decay` 抽出核心 `_tri_decay_core`（额外返回末日筹码状态 seed）；新增 `chip_matrix_store`
    （`<data>/cache/chip_matrix.db`，与 price_store 同款 SQLite）按
    `(code, formula, bins, adjust, offline, period, params)` 存**全历史矩阵 + 末日 seed + 末日日期**。
  - `compute_matrix` 改为「内存热缓存 + 磁盘增量持久」两层：数据推进时只从 seed 续算新增的天，
    不再重算全历史（实测：1258 帧全量 ~0.10s，只算后半增量 ~0.07s；真实每日新增 1 天近乎 0 成本）。
  - 复用 `price_store.latest_bar_date` 判定数据是否已推进；价格突破历史价格轴（±5%）或锁仓系数
    中途变化则自动整体重建，保证口径正确。窗口/选股参数（`band_pct/tol/window/...`）改动只切存量、
    不重建矩阵。`matrix_cache` 退化为纯内存热缓存（进程内 512 条），磁盘持久交给 SQLite。

- **新增：SCR90 周榜表格增加「行业」与「流通市值」两列**：
  - **两列都是零成本本地取的，没有新增任何网络请求**：
    - 行业 ← `board_index`（个股页「所属板块」用的同一个本地 SQLite 索引，24h TTL）。
      新增 `board_index.industries_of(codes)` 批量版：一次 `IN` 查询（分批 500，
      避开 SQLite 999 变量上限），取分板块里**成分股最少**的那个（与 `boards_of`
      的「成分越少越专属」排序一致，如 600664 取「化学制药」而非「医药商业」）。
      ⚠️ **没有**走 `/api/stock/profile` 的行业：那个来自巨潮、**单票 16.4s**，
      100 行要 27 分钟，且超时就整列空白。走本地索引是毫秒级。
    - 流通市值（亿）← `收盘价 × 流通股本`。股本在 `compute_matrix` 的结果里本就有
      （`offline=True` 时只从本地库读、`auto_sync=False`，不联网），
      `_compute_one` 顺带带出即可。市值算不出时给 `None` 而非 `0` ——
      `0` 会被前端显示成「市值 0 亿」的假数据。
  - 前端加两列 + 表格宽度 900→1180、摘要行上限 820→1100；缺值显示「—」。
  - 实测：`current` 100 行 —— 行业 96 有值（4 只新股/未收录）、市值 100 有值；
    三档（磨主峰/上涨离榜/下跌离榜）同样带新字段。

- **修复：周榜/回测的「名称」整列空白**（顺带发现，与上面同一次排查）：
  `_load_names` 的 akshare 超时给的是 **30s**，而实测那张全市场表
  `stock_info_a_code_name` **冷启动要 50.8s**（5572 行）→ 接口变慢时就超时，
  失败后返回空映射，于是**名称整列空白**（同一接口实测 31.4s 超时失败、
  50.8s 成功）。已把超时提到 90s 并在代码里写明实测值。
  这个缺陷先前一直存在：只要接口偶尔变慢，周榜重算出来的名称就是全空的
  （名称是「锦上添花」字段，失败时静默降级，所以从没有人发现）。

- **修复：`.gitignore` 里有 3 条规则一直是失效的**（第 19 项，按五类重写时挖出）：
  原文把 3 行写成了「规则 + **行尾注释**」形式（`.runtime/`、`cache/`、`dump-*.zip`）。
  gitignore 只认**行首**的 `#`，行尾的 `#` 被当作**字面量** —— 整行模式变成
  「路径 + `#` + 文字」，匹配不到任何东西。
  - ⭐ `.runtime/` 之所以**看起来**在生效，是因为被 `.git/info/exclude` 兜住了
    （`check-ignore -v` 报的是 `.git/info/exclude:9:/.runtime/`）。一旦那条被清掉，
    `.runtime/` 就会突然开始暴露。
  - 本项新加的 `cache/` 与 `dump-*.zip` 若带着行尾注释发出去，等于**没写**。
  - **教训**：改 `.gitignore` 后必须跑**行为验证**（造临时文件 +
    `git check-ignore -v` 看命中的规则行号）。只对比「跟踪文件数没变」会漏掉
    「规则没生效」这一类 —— 前者查的是"没丢文件"，后者查的是"规则是否真的在起作用"。
  - 另纠正原文两处误判：`agent_dsh/skills_library/*.skill` **不该忽略**
    （三个都是手写技能定义、已被 git 跟踪，属源码；原文误当成运行期产物）；
    `*.db` / `*.sqlite*` **不加**全局忽略（仓库里唯一的 db 已被
    `backend_fastapi/data/` 覆盖，理由已写进文件防止以后被「补全」）。
  - 补两条防御性规则 `cache/` `dump-*.zip`（目标当前都在仓库外，为防将来
    产物落到源码树）；更新过时注释（`chip_formulas` 已于第 34 项搬入
    `features/chip/formulas/`，补上第 18 项新增的 `AsyncKit.cs`）；
    第 2 类记下一条实测结论：venv 有 9668 文件 / 230MB，若日后改目录名，
    **venv 不要留在旧目录**（会让 venv 与源码分属两个目录，比现在更难维护）。
  - 验证：`git ls-files` = 207 与改动前一致（没丢文件）；`check-ignore -v`
    实测 `cache/`→`:110`、`dump-*.zip`→`:112`、`.runtime/`→`:47` 全部命中，
    且 `_probe.db` 确认未被忽略；全文件行尾注释残留 0 处。

- **评估：`backend_fastapi` 目录改名决定不做**（第 35 项，实测评估）：
  实测引用面 —— 代码/脚本 **44 处 / 19 文件**、文档 **113 处 / 29 文件**、
  venv **9668 文件 / 230MB**（`pyvenv.cfg` 硬编码绝对路径）。四条不做理由：
  ① 验收要求「删 `.venv` 从零重装」，一旦某个包装不上用户系统直接不可用；
  ② 待办自己建议的「venv 不动」折中方案**本身有害** —— 源码与 venv 分属两个
  目录比现在更糟，等于必须整体迁移 9668 文件，**没有低成本版本**；
  ③ 启动器 16 处 `Path.Combine` 拼路径，桌面 exe 是已编译产物，用户正运行时
  覆盖会失败；④ 改名不解决真问题 —— 将来真换框架时 157 处照样要改，
  **改名只是把成本提前支付**；真正的结构收益在 27~34 项按功能分层，已拿到。
  **已交付其中低成本高价值部分**：`config.py` 三处用户可见提示文案硬编码
  `backend_fastapi/.env`（漏改的后果是提示用户去不存在的路径填密钥，
  用户照做后 LLM 依然不通且极难归因），改为 `_ENV_HINT = f"{PROG_DIR.name}/.env"`
  动态派生 —— 现在改名只需移动目录，文案自动跟随。将来重做的 5 个前置条件
  已记入当时工单（见 git 历史）。

- **重构：异步加载骨架 `AsyncKit.RunUi`**（第 18 项，前端）：
  `Task.Run(请求)+Invoke(渲染)` 这套骨架前端有 20+ 处。新增 `RunUi<T>(work,
  onOk, onFail, stillValid)` —— **只负责线程，竞态守卫作为回调留在调用侧**。
  ⭐ 守卫刻意不内置：本项目有三类互不相同的守卫（round 比对 / 代码比对 /
  busy 标志），硬凑成一种必然出**交叉刷新**（旧请求后返回把新股票的数据盖掉）。
  `stillValid` 固定在 **UI 线程**（`Invoke` 内部）求值 —— 守卫要读
  `_stockCode.Text`，WinForms 控件只能在 UI 线程访问。迁移三类守卫各一个
  代表点（`StockLoadHistory` round / `ScrLoadResult` busy /
  `FetchStockName` 无守卫），其余 17 处保持原样 —— `StockLoadChip` 那类
  三态分支要引入三态结果类型，属系统性重写时一起做。
  验证：`csc` exit 0；用 `AsyncKit.cs` 逐字副本（仅把 `Invoke` 换成直接执行）
  编译成控制台程序跑 5 场景 —— 其中「3 轮并发故意让第 1 个最后返回 →
  只有 stock3 生效」是交叉刷新的直接反证；「守卫 false 时 onOk 与 onFail
  都被丢弃」验证了失败路径同样受约束。GUI 连点未自动化，已在当时工单标注。
  踩坑：`delegate(Exception){...}` 省略参数名在新版 csc 报 CS1001。

- **重构：后复权与周/月分桶各收敛为一份实现**（第 17 项，`kline_service` 出口收口）：
  待办指控 `kline_service` 自称「全项目唯一取数出口」但有 4 处绕过。
  ① 宣传语改准确（「行情消费方唯一」）并登记两处**刻意**绕过
  （`history.load_trusted_bars` 要捕获 `UntrustedDataError` 做全量重抓；
  `stock.profile` 涨停统计日线专用）；② **后复权收敛**：`indicators/data.py::
  _apply_hfq` 原先**自己复刻了一遍** `load_bars` 的 hfq 算法、两条链无交叉
  验证，`price_store` 一改 RPS 就静默算错 —— 抽出 `hfq_steps(factors, dates)`
  产出 (起始下标, 因子) 变化点供两侧共用（能共用是因为条数=事件数每票中位数
  10 条而非天数，5585 列面板仅 0.61s）；③ 分桶共用：新增
  `periods.bucket_last_indices`，但**保留**「只取每桶最后一行」的优化
  （面板聚合 OHLCV 会慢一到两个数量级）。
  验证：面板 vs `load_bars(hfq)` **10 票 × 250 日 = 2500 值零不符**；
  RPS 面板用 `git stash` 回改动前采基线，日/周/月三期 × 1453 行 × 5585 列
  **逐值一致**；57 测试全绿。
  ⭐ 踩坑：`load_bars` 对价格 `round(...,4)`（JSON 展示口径）而面板保持全精度，
  对拍时 601398 报 157 处「不符」，逐个查是 `18.361877` vs `18.3619` 的
  **舍入差异而非算法分歧** —— 做逐值对拍前必须先确认两条链路的输出契约。

- **评估：`market_symbol` 三份口径判定不统一，保持并存**（第 16 项）：
  待办建议「收敛为一份」，评估后**不照做**：真实股票池 5585 只的 2 位前缀
  只有 `00/30/60/68/92` 五种，三份实现**全量零分歧**；出现分歧的段（可转债、
  B 股）实测 0.1s 内以 `ok=false` 提前结束，**根本走不到判市场那一步**。
  且待办**低估分歧范围**（原文只说北交所，实测 70 个 2 位段两两不一致），
  **没有一份在所有类别上都对**，「以谁为准」没有唯一答案 —— 这正是不能
  取并集的理由。唯一真实风险：`valuation` 兜底 `sh`，北交所开新号段时会
  判错，已写进它自己的 docstring。行为由 `test_market_symbol.py` 锁定。

- **修复：周榜每次重算都在最后一步 `NameError`、结果永不落盘**（`bug-06`）：
  用户报「SCR90 一直提示刷新本周」。根因是 payload 构造里一行引用了
  **本模块里从来就不存在的变量**：`"names_resolved": sum(1 for r in rows if
  r["name"])` —— `e706176` 删掉旧结构时漏改了引用它的这一行，于是**每次
  周榜重算都在最后一步抛 NameError、结果文件永不写盘**。症状极具误导性：
  status 里 `done=100%` 但 `computed=0`/`error=None`，因为异常发生在状态更新
  之前的 payload 构造里，except 把它记成 error 后 `status()` 又因文件不存在
  改写成 idle，**把真正的错误信息盖掉了** —— 从接口上完全看不出出了错。
  只要结果文件在（跨周重算前）就一直能读，一旦需要重算就永远失败 ——
  这才是「一直提示刷新本周」的长期成因。修法：按注释原意统计 `names`
  里非空的条数。同批提交第 13 项（ParamSpec 三份合一，见下）。

- **重构：`ParamSpec` 三份合一**（第 13 项）：三处**逐字段相同**的 dataclass
  收敛到 `core/paramspec.py`。放 `core/` 而非待办建议的 `common/spec.py`，
  因为它必须**零依赖**（只 import 标准库），否则三边 import 它会构成循环依赖。
  ⚠️ `strategies/core/` 与 `features/chip/formulas/core/` 里的 `core` 指各自
  子包，故三处 import 一律用**绝对路径**；写相对导入会去子包里找不存在的模块。
  三处再导出按待办要求保留（合并的是定义，不是名字）。
  验证：7 个 import 路径拿到**同一个类对象**（`is` 为真）、字段顺序不变、
  位置与关键字两种调用形式都正常、三个注册中心 `invalid=0`、全仓只剩 1 处定义。

- **重构：筹码阈值常量接上引用、去掉内联 makedirs**（第 12+14 项）：
  `DEFAULT_WEEKS`/`DEFAULT_LAUNCH` 改为**直接引用** `scr_service` 的常量
  （改上游会联动，实测验证），「对齐 chip_service」的人工承诺注释归零。
  ⭐ **`DEFAULT_CHG_DAYS` 判定「不该对齐」** —— 待办建议在 `scr_service` 补
  `CHG_DAYS_DEFAULT` 再引用，**照做会造一个自己零调用点的骗人常量**：
  本侧的 30 是**交易日窗口**（`s.iloc[-1-days]`），`scr_service` 的 `chg30`
  是**导出文件里现成的列名**「30日涨幅%」（行情软件口径，本项目无从控制，
  且它根本没有「天数」参数）。数值同为 30 纯属巧合。理由就地写在代码里。
  ⚠️ **本项实测教训**：验证「删 processed 能否自动重建」时误删了**生产数据盘**
  的 `<data>/chip/processed/`，清空了用户周榜缓存 —— 正是 `bug-04`（测试夹具
  污染生产库）同形态的错误。已触发 force 重算恢复。**教训：验证「目录能自动
  重建」前，先问「删的是谁的数据」。**

- **重构：路由错误体形状统一**（第 11 项，后端+前端）：
  统一为 `{ok:false, detail, error:{code,message}}`；状态码不动（「状态码=请求
  是否合法 / ok=业务是否成功」二分），周榜仍恒 200。新增 `apiutil.py`
  （`ok/fail/soft_fail/guard/http_error/install`）。
  ⭐ 主力杠杆是 `install(app)` 挂**全局异常处理器** —— 全仓 90 余处
  `raise HTTPException(detail=…)` **一行未改**即生效（待办只列了 4~5 个路由
  文件，实际遍布 5 个 features 包）。`detail` 字段必须保留：前端 8 处直接读它。
  ⭐ 必须注册 `starlette.exceptions.HTTPException` 而非 fastapi 的：404/405
  抛的是 starlette 版（fastapi 的是其子类），只注册 fastapi 的会漏出去又是
  裸 `{detail:"Not Found"}`。422 校验错误一并接管。
  ⭐ **真实踩坑**：`raise apiutil.fail(...)` 是错的 —— `fail()` 返回
  JSONResponse 不是 Exception，raise 它会让 FastAPI 落到兜底处理器回
  `500 Internal Server Error`（比改前更糟，连错误体都没有）；正确是
  `return apiutil.fail(...)`。
  前端：新增 `J.ErrMsg()` 兼容三种形状（error 对象/字符串/只有 detail），
  替换 9 处。`J.Str()` 拿到 Dictionary 会输出**类型名垃圾串**，必须先判类型。
  验证：8 类失败（400×5、422×2、404×1）全部带统一形状；成功路径 5 条
  响应体零变化；`csc` exit 0；52 测试全绿。

- **修复：筹码分布接口 500**（`bug-05`）：
  上一版把 `_percentile` 收进 `scr.py` 时删了定义，`base.py` 的 `compute()`
  里还有 5 处调用没跟着删 → `NameError` → `/api/chip/dist` 直接 500。
  关键判断：那 5 个分位值和局部 `scr()` **从未写进返回字典**，是死代码，
  直接删除而非把分位计算搬回来。只有走 `base.compute` 的 dist 接口受影响，
  走 `scr_series` 的周榜与策略一直是好的 —— 这解释了「只有筹码无响应」。
  环境无 pyflakes/ruff，写了 AST 扫描找同类「删定义漏删调用」，全仓 12 处
  疑似点逐条核对均为误报。验证：dist 三种口径正常、JSON 序列化 70 万字符
  通过（bug-04 当年就崩在这步）、scr 内核四条路径全通、52 测试全绿。


  新增 `features/chip/formulas/core/scr.py`（107 行），**四处调用方共用**
  （周榜 `rank_service` / 策略 `strategies/scr90.py` / 副图 `indicators/chip_scr.py` /
  单帧统计 `formulas/core/base.py`）—— 原先是 2 份**逐字符雷同** + 2 份各自实现，
  函数体**净删约 45 行**。
  - `scr_series`（**NaN** 语义，给序列类消费者）与 `scr_frame`（**None** 语义，给要
    JSON 序列化的单帧统计）**刻意不同** —— JSON 里没有 NaN，`null` 比 NaN 诚实。
  - **只合并算法内核，调用参数一律不动**：周榜与策略用 `offline=True`（无锁仓修正），
    副图与单帧用 qfq（带锁仓修正），这是**业务口径差异**，内核 docstring 用表格写明，
    并注明「合并时把参数也统一会让数值整体偏移」。
  - ⭐ **修掉判空缺陷** `if p5 and p95` → `den == 0`：分位价格**可以是 0**
    （分箱下沿正好落在 0 的低价股），旧写法为假 → 静默返回 `None`。
    对照实验：同一输入（`P5=0.0`、`P95=1.8`）旧逻辑给 `None`、新内核给 `1.0`（正确值）；
    另三个极端样本与 1252 日副图序列的 `None` 分布**全部与修复前一致**，无新增 null。
  - 验证：周榜 `/api/chip/rank?weeks=1` **100 条逐行逐值零差异**（含 rank 列）；
    进程内对 600519/000002/000001 做 120 帧序列的首 5 / 末 5 / NaN 数 / nansum 对比全一致；
    策略 `/api/strategies/recommend` 8 只票端到端正常（持仓 3、买卖 0）；
    `chip_scr` 真实入口 1252 点非空；`validation_report()` invalid=0
    （`scr.py` 在 `core/` 下被注册器 `_EXCLUDE` 正确排除，不会被当成公式）；
    `/health` 无模块错误、integrity 无 issues；52 个单元测试全绿。

- **修复：污染清理时挖出两层更深的数据污染**（`bug-04` 续集，见该文档）：
  - `adjust_factors` / `dividends` 里还有 **4 行夹具**（同源、同污染时段），
    其中 **`000001 / 2026-06-11 / hfq_factor=2.0` 会让后复权从该日起价格翻倍** ——
    **第一轮只扫了 `daily_bars`，没扫 factors 库**，已全部删除。
  - `000001` 有 **177 行 `close=8888.0`**（O/H/L 正常，close 单独错位）——
    腾讯接口在某次拉取返回的临时异常值，**今天重拉已正常**。第一轮扫描条件
    （空值 / 非正数）**一条都不匹配**这种行，靠「close 必须落在 [low, high] 区间」
    才挖出来。已用 `price_service.fetch_daily` 重拉 2026 全年覆盖（181 行），畸形归零。
  - 因此把 `_bad_bar` **加严一档**：新增一致性检查「开收盘必须落在当日高低区间内」，
    拒收 `close=8888` 型字段错位（实测拒收并给出区间诊断信息）。
  - 用裸 sqlite3 删 factors 夹具会绕过 `_meta` 记账，已用 `db.meta_set` 补记，
    integrity 恢复 `ok=True`（该坑与第 32 项的 `-wal` 误报同源）。
  - 教训补一条：**清理污染时扫描条件要按「数据的物理约束」写，不能按「我这次知道的
    症状」写** —— 第一轮按症状写，漏掉了「字段错位」与「另一个库」两类。


- **修复：测试夹具曾污染生产数据库，000002 图表坏柱与「筹码接口无响应」**（`bug-04`，
  bug-03 修复后用户回访截图引出）：
  - 现象：000002 万科 A 图表一根红竖线贯穿、纵轴最底刻度 **-0.28**、
    右侧筹码面板「筹码接口无响应」，该股怎么操作都不恢复（其他票正常）。
  - **根因是第 27 项首跑的兼容转发（`import *` 副本）令测试隔离静默失效**：
    `setUp` 的路径重绑打在副本上，测试夹具（`upsert_bars("000002", [{"date":
    "2026-09-01", "close": 10.0}] …)`）**直接写进了用户真实分片库**——
    7 根夹具柱（含 close=8888 的指纹篡改测试行）+ 池成员「测试」×3 +
    「测试新闻」事件×1，`fetched_at` 与第 27 项首跑时刻吻合。
    随后别名转发重跑全绿，但**坏那次写入的行没人清理**。
  - 危害链：前端把 NULL 解析成 0 → 价格刻度被撑到负值（红烛贯图）；
    `turnover=None→NaN` 传染筹码全部 240 个字段 → `json.dumps` 抛
    `ValueError: Out of range float values are not JSON compliant` → **HTTP 500**
    → 前端「筹码接口无响应」。
  - 修复：① `price_store` 新增 `_bad_bar()` 入库校验（缺 O/H/L/C 或价格非正拒收，
    `upsert_bars`/`overwrite_bars` 加 `validate=True`，测试显式关）；
    ② dist 路由出口 `_finite()` 净化 NaN/Inf（接口不再 500）；
    ③ 前端 K 线解析跳过坏柱；④ `test_support.require_data_isolation()` ——
    三个 DB 测试 setUp 断言**实现模块自己持有的 `db.DB_PATH`** 在临时目录内，
    转发方式再怎么变，隔离失效当场报错。
  - **数据修复**：7 根夹具柱删除（走 `db.connect` 事务 + 逐码 `refresh_digest`），
    池成员/事件夹具删除，**6 个空洞用真实行情定向回补**
    （000002/2026-09-01 真实值 O=3.10 H=3.19 L=3.10 C=3.16）。
    清理后全分片可疑行 **0**、integrity 无 issues。
  - 验证：000002 K 线 1252 根坏柱 0、最低价 2.88（正值）；筹码分布 **ok=true**
    （1.3s，之前 500）；000001 同过；52 个单元测试全绿，
    **测试跑完后真实库可疑行仍为 0**（隔离断言有效）。
  - 教训：**「测试全绿」必须附带「生产库没被写」的核对**——隔离失效的危害不在
    测试失败，而在它失败的方式是写穿到生产；store 层要设最低入库标准，
    不能只靠 service 层的校验「有的调用方会调」。

- **修复：K 线图偶发整块变白、重启才恢复**（`bug-03`，用户报告附截图）：
  深色主题下图表整块变白（黑字白底图例 = 控件处于**从未被换肤**的默认配色），
  左轴两套刻度叠印、09-04 巨红柱为旧帧残影；点「分析」切股票后偶发、几天一次。
  排查把线程竞争 / 叠加控件 / 绘制逻辑 / ResizeRedraw 全部排除，卡在
  「`Select(0)` 会 `Skin(page)`」与「实际未换肤」的矛盾上，**无法静态确证漏染路径**，
  转为「保险丝 + 证据 + 硬化」三层修复（详见 git 历史中的 bug-03 工单，已归档）：
  - **保险丝**：`StockRenderHistory` 每次数据渲染前对 `_stockKline` / `_stockChip`
    补一次 `Skin`（幂等）—— 无论根因是什么，图表最多白一帧，不可能白到重启。
  - **对称补齐**：顶层 `SelectTab` 原先只切 `Visible` 从不重染（二级页挂载会 Skin、
    顶层不会）—— 页内**后加**的控件永远漏染。现在切页即 `Skin(_tabPages[index])`。
  - **实锤 bug ①**：每次点「分析」都会异步重建指标勾选框（`BuildIndicatorToggles`），
    `Check()` 不设 BackColor（默认白底）、`Lbl()` 硬编码黑字 —— 之前无人补染，
    深色下「主图：/副图：」标签直接不可见。重建后补 `Skin(_stockIndFlow)`。
  - **实锤 bug ②**：悬停 OHLC 浮窗 `_tip.Show(text, this, x, y)` **没给时长参数**，
    滚轮缩放（`Zoom`）与换股（`SetData`）都不关 —— 浮窗冻结在旧位置显示旧数据，
    深色下就是白色小方块（用户「白块」症状之一）。两处补 `_tip.Hide(this)`。
  - **取证 + 硬化**：`Skin` 拆出 `SkinColors`，染色与逐子递归全部 try/catch ——
    任何控件换肤抛异常只牺牲自己、不再拖累**排在后面的兄弟控件**漏染（正是
    「图表未换肤」的候选机制），并落 `launcher 目录 skin_error.log`（已被 `*.log` 忽略）。
    若根因再现，日志里有控件类型与堆栈。
  - 验证：`csc` exit 0、无 lint；实跑 45 秒窗口正常、无 .NET Runtime 事件、
    正常关闭后 8000 随之释放；期间 `skin_error.log` 未生成（换肤路径无误报）。
    待用户实跑数日观察。

- **筹码体系归位 `features/chip/`**（待办 34，**阶段 C 收官**，全仓耦合面最大、所以最后搬）：
  ```
  features/chip/
  ├─ __init__.py
  ├─ scr_service.py    <- 原 chip_service.py       SCR 导入/合并/三档分类（529 行）
  ├─ rank_service.py   <- 原 chip_rank_service.py  SCR90 周级三档（439 行）
  ├─ scr_routes.py     <- 原 chip_routes.py        /api/chip/scr/*
  ├─ dist_routes.py    <- 原 chip_dist_routes.py   /api/chip/dist/*
  ├─ rank_routes.py    <- 原 chip_rank_routes.py   /api/chip/rank/*
  └─ formulas/         <- 原 chip_formulas/ 整包（含 ARCHITECTURE.md，7 个 .py）
  ```
  顶层保留 **6 个别名转发**。**5 个模块改名**（三个 routes 否则会撞名），
  但**转发名一律保持原样** —— `main.py` 的 `ROUTE_MODULES` 字符串引用与
  `cleanup.py:140` / `dumplog.py:141` 等既有调用方**一行都不用改**。
  - ⭐ **发现「转发做不到的事」（本项最关键的认知）**：
    `sys.modules` 别名转发能覆盖「import 该模块后用它的公开名」，
    但**覆盖不了「按包名动态导入它的子模块」**。
    `formulas/core/registry.py:34` 原本**硬编码** `_FORMULA_PACKAGE = "chip_formulas"`，
    `:69` 用 `importlib.import_module(f"{_FORMULA_PACKAGE}.{mod_name}")` 拼公式子模块名。
    硬编码在搬家后会去 import 一个已不存在的顶层命名空间；
    而只靠转发的话，`importlib.import_module("chip_formulas.tri_decay")`
    会因父模块被换成别名对象而**把同一个文件当成两个模块各加载一次**
    （`sys.modules` 出现两个键，公式注册表与 `__module__` 全乱）。
    改为 **`_FORMULA_PACKAGE = __package__.rsplit(".", 1)[0]`**（本文件位于 `<包>.core`，
    去掉最后一段即包名）—— **以后再搬也不必手工同步**。
    验证：公式 `__module__` 由 `chip_formulas.tri_decay` 变为
    `features.chip.formulas.tri_decay`，**这正是修复生效的证据**。
  - **函数体零改动**：12 个搬入文件里 **11 个零差异**；唯一改动是上面那个常量
    （+4 行注释）。`formulas/` 其余 6 个 .py 与 `ARCHITECTURE.md` 原样迁移，
    注册机制（`@chip_formula` / 文件名即 id / LOAD 五步校验）完全未动。
  - **周口径权威定义方仍是 `scr_service`**：`MARKET_CLOSE_HOUR=15` / `_as_moment` /
    `week_start` / `expected_weeks` —— `week_start` 5 个样本、`expected_weeks(3)`/`(5)`、
    函数签名、9 个模块级常量（含 `MIN_MARKET` / `LAUNCH_THRESHOLD`）**全部与基线一致**。
    `rank_service._week_nodes` 仍走 `scr_service.expected_weeks`（源码断言），未改成各算一份。
    *文档小误*：它说 `_as_date` 也是薄封装，实际 `_as_date` 只是 `datetime→date` 转换器
    （`dt.date.fromisoformat`），从不调 `_as_moment` —— 原有实现，未改动。
  - **三方依赖零循环导入**：`rank_service` 的 `:52` 依赖 `strategies.core.data`、
    `:54` **模块级**读 `chip_service.PROCESSED_DIR`（实测与 `scr_service` 同一值）、
    `:140` **函数内**延迟 import `strategies.core.backtest` —— **刻意没提到顶层**
    （`strategies.scr90` 依赖 `chip_formulas`，提到顶层会立刻成环）。
    11 个引用方逐个单独导入全部 OK。
  - **`indicators/data.py:190` 的延迟 import 一个字没动**（踩坑点 5）——
    提到顶层会立刻触发它与 `formulas/core/data.py` 的循环依赖。
  - 验收实测：`/api/chip/rank/status` → **`state=ready`**；
    `/api/chip/rank?weeks=1` → 100 条字段完整（`week=2026-09-28`）；
    `/api/chip/dist?code=600519` → 80 分箱 × **1252 帧**、峰位 `1299.84`（高于收盘 `1235.58`，
    三角形峰形合理）、峰占比 `6.51%`、**锁仓已应用**（`ratio=0.544991`）；
    `strategies.scr90` 导入正常；`/api/chip/*` **12 条路由全挂上**；
    `validation_report()` → `total=1 valid=1 invalid=0`；
    `/health` 无模块错误、11/11 路由、stderr 无告警。
  - **筹码矩阵用加权校验和验证，不是抽样** —— 13 个统计量
    （`pct.shape` / `pct.max` / **`pct.hash` 加权校验和** / `centers.hash` /
    `close.hash` / `turnover.hash` / `float_shares` / `lockup_ratio` /
    `lockup_factor` / `warm` / `dates.len` …）**与基线零差异**，
    避免「形状对、数值错」的漏网。
  - 全仓 **132 个** `.py` 三引号成对 + `ast.parse` 全部通过；52 个单元测试全绿；
    `.env` 未被改动；HTTP 路径零变化（三组 prefix 各自不变）。
  - **转发暂不删**：`indicators/data.py` / `indicators/registry.py` / `strategies/scr90.py`
    三个**尚未搬**的模块仍 import `chip_formulas`，转发要继续服役；
    等它们各自搬家时改指 `features.chip.formulas` 后再删。
  - 执行方式：按原建议 4 步走（formulas 整包 → scr_service → rank_service → 三个 routes），
    **每步搬完立刻验证再继续**，每步的验证结果都记进了待办文档。

- **大佬策略实验室归位 `features/mentor/`**（待办 33，后端按功能搬家倒数第 2 项）：
  ```
  features/mentor/
  ├─ __init__.py
  ├─ routes.py       <- 原 mentor_routes.py  15 条路由，前缀 /api/mentor
  ├─ store.py        <- 原 mentor_store.py   人物/素材/技能/评估（321 行）
  ├─ collectors.py   <- 原 collectors.py     东财摘要等采集
  └─ llm_client.py   <- 原 llm_client.py     LLM 调用封装
  ```
  - ⭐ **原文档漏列了 `store.py`**（`mentor_store`，321 行）。它显然属于本功能 ——
    `main.py:30` 模块级 import、`:175` 调 `init_db()`（失败以「大佬策略实验室（本地库初始化）」
    为 label 记入 `_module_errors`），`mentor_routes.py:14` 与 `test_mentor_store.py:8` 也 import 它。
    按 4 模块搬，否则顶层会留一个孤立文件。
  - **函数体零改动** —— difflib 逐行对比 HEAD：7 个文件 20 行差异**全是 import**。
  - ⭐ **`collectors` 与 `llm_client` 是跨功能共享的**（个股页 / 股票池历史 / 盘面页都在用），
    **3 个已搬文件**（`features/history/service.py`、`features/market/routes.py`、
    `features/stock/routes.py`）共 4 处引用**一并改到规范位置**。理由：这些文件已经在
    `features/` 里，再指向顶层转发等于**在新架构内部留反向依赖**；趁本项清掉只有 3 行。
  - ⭐ **原文档踩坑点 1 写错了位置**：`_ai_cache` / `_ai_cache_lock` / `AI_CACHE_TTL = 600`
    在 **`features/market/routes.py:37-39`**（**盘面页**），**不在** `mentor_routes`；
    全仓在 `mentor_routes` 里搜不到这两个名字。实验室页**根本没有 AI 缓存**。
    两套 TTL 实现（market 的进程内 600s vs `board_service._TTL_HOURS` 的 DB 持久化）
    在**第 28 项**就已按「不统一」原则原样保留，本项无需处理。
    故原验收「`force` 绕过 AI 缓存」改为**对第 28 项做回归**。
  - 踩坑点 2（超时语义）：`call_llm(prompt, timeout=180)` **显式传 timeout** 给
    `core.httpclient.post`（后者 timeout 是必填参数，正是为了防止误用行情口径）。
    本项只改 `import config` 的指向，**一个字没动 timeout**。
  - 踩坑点 3（不打印密钥）：`config.LLM_API_KEY` 只进 Authorization 头。
    验证方式：把真实密钥取出来在启动日志里全文检索 —— **0 处命中**。
  - 踩坑点 4：`agent_dsh/` **在本仓库不存在**（原文档提到它含 node_modules 32843 文件），
    本项无对象、未移动任何目录。
  - 验收实测：**真实调了一次 LLM**，`call_llm('只回复两个字：收到')` **2.5 秒**返回 `'收到'`；
    `/api/mentor/list` `ok=true`（1 个人物）、`/api/mentor/state` `ok=true`；
    **第 28 项回归三连**：`force=false` 首调 `cached=false` 52.9s → 再调 `cached=true` **0.0s**
    → `force=true` `cached=false` 54.8s，把缓存语义钉死。
    基线逐项对照**零差异**（15 条路由 / `mentor_store` 44 个公开名 / `collectors` 26 个 /
    `llm_client` 5 个 / `call_llm` 签名 / LLM 配置状态）。
    4 个转发与实现是同一对象；13 个模块全部导入成功；11/11 路由挂载、stderr 无告警；
    全仓 .py 三引号成对 + `ast.parse` 全部通过；52 个单元测试全绿；`.env` 未被改动。

- **系统设置 / 完整性 / 修复归位 `features/system/`**（待办 32，后端按功能搬家第 5 项）：
  ```
  features/system/
  ├─ __init__.py
  ├─ routes.py     <- 原 system_routes.py   数据目录/存储信息/完整性/诊断包/重建
  ├─ integrity.py  <- 原 integrity.py       启动期数据完整性校验
  └─ repair.py     <- 原 repair_digests.py  指纹修复（独立 CLI）
  ```
  - **函数体零改动** —— difflib 逐行对比 HEAD：18 行差异**全是 import**，0 行非 import：
    `integrity.py` 的 `crypto`/`db`/L215 函数内 `price_store` → `core`；
    `routes.py` 的 `config`/`crypto`/`storage`/L138 函数内 `price_service` → `core`，
    `integrity` → 同包；`repair.py` 的 `price_store` → `core`。
    `import dumplog` 不动（`dumplog` 还在顶层）。
  - ⭐ **`repair_digests.py` 是独立 CLI，转发额外带 `__main__` 守卫**：
    全仓无人 import 它，它原本靠 `__main__` 跑，docstring 记载了
    `python backend_fastapi/repair_digests.py [--apply]`。
    **只做别名转发会让这条已写进文档的用法静默失效**，所以比第 27 项 `storage.py`
    多做一步。实测干跑输出「失配 1 处」、`--help` 的 prog 名仍是 `repair_digests.py`、`EXIT=0`。
  - 踩坑点四条：① `main.py:28` 的模块级 `import integrity` 走转发拿到同一模块对象，
    `_integrity_state` 仍是「启动算一次并缓存」，实测 `/health` 的 `integrity.ok=True`；
    ② `APIRouter(prefix="/api/system")` 一字未改，启动器
    `StockPoolLauncher.cs:1535/1576/1589` 的 `Probe`/`PostJson` 照旧可用；
    ③ 启动器 `storage.py --set-data-dir-base64` 那条离线链路（第 27 项的 core）
    实测 `EXIT=0`；④ `POST /api/system/storage` 幂等实测 `ok=true`，`.env` 值未变。
  - 基线逐项对照全部一致：`STATE_DIR` / `ENV_PATH` / `DB_PATH` / `storage.STATE_DIR` /
    `integrity.ensure_signed()` / `router prefix` / **11 条路由清单** /
    **`integrity` 全部公开名（含 `_all_targets` 等 3 个私有名）**。
  - ⚠️ **排查出一处既有误报并证明与本项无关**：核对基线时 `integrity.summary()` 报
    「`bars_2021` 文件修改时间明显晚于程序记录」。用 `git stash` 回到搬家前
    （HEAD = 第 31 项、本项零改动）跑同样调用，**稳定复现同一条**（4/4 次）；
    真实服务端流程下 `/health` 的 `integrity.ok=True`。
    成因是 `integrity.py` **自己 docstring 就写明**的陷阱 —— 打开 WAL 库会创建 `-wal`，
    其 mtime 是「此刻」，若在连接之后取值会把「打开库」误判成「被外部写入」。
    属既有时效性敏感点，**不在纯搬家项里修**，需单独立项。
  - 流程教训两条：① 转发生成器首版把「转发名」当「实现文件名」（`repair_digests` 的实现是
    `repair.py`），**`ast.parse` 查不出**（运行期 `ImportError`），靠导入自检才暴露
    —— **语法校验必须再配一个导入自检**；
    ② import 扫描器的判据不该是我记得的那几个模块名，应对照「所有项目内模块」的完整清单
    （先前漏掉了 `routes.py` 的 `crypto` 与 L138 的 `price_service`）。
  - 验证：10 个模块全部导入成功；3 个转发与实现是同一对象；11/11 路由挂载、
    stderr 无告警；全仓 .py 三引号成对 + `ast.parse` 全部通过；52 个单元测试全绿。

- **下载与调度归位 `features/download/`**（待办 31，后端按功能搬家第 4 项）：
  ```
  features/download/
  ├─ __init__.py
  ├─ service.py   <- 原 download_service.py  任务引擎 + 调度循环（975 行）
  ├─ store.py     <- 原 download_store.py    任务落库、断点续跑、暂停/继续/取消
  └─ routes.py    <- 原 download_routes.py
  ```
  - **函数体零改动** —— `git diff` 只有 **9 行 import**：
    `service.py` 的 `db`/`price_service`/`price_store`/`tdx_reader` 改指 `core`、
    `download_store` 改指同包、`history_store` 改指 `features.history.store`、
    `from market_service import _ak` 改指 `features.market.service`；
    `routes.py` 的 `download_service` 改指同包；`store.py` 的 `db` 改指 `core.db`。
    L682 函数内 `import cleanup` 不动（`cleanup.py` 仍在顶层）。
  - ⭐ **踩坑点 1「模块级 `_start_background()`」是本项最大风险**，用**两条独立证据**验住：
    ① 沿转发链导入后进程内出现 **`Thread-1 (_scheduler_loop)`** 线程；
    ② 把 `download_store` 的 `last_cleanup_date` **清空**再起后端，
    **85 秒内被调度线程写回 `2026-10-06`**（`SCHEDULER_INTERVAL = 60`）——
    不只是"线程在"，而是真的跑完一轮并触发了 `cleanup.schedule_tick()`。
    **这同时也证通了第 24 项的定时清理链路**（`cleanup.py` 本身未搬动）。
    触发链一环未改：`main.py` 的 `ROUTE_MODULES` 字符串 `"download_routes"` → 转发 →
    `features.download.routes` → import service → 模块级 `_start_background()`。
  - ⭐ **先查后搬**：三个文件里 `__file__` / `Path()` / `os.path` 检索为**空**。
    这是第 27 项 `config.PROG_DIR` 踩过的坑（多退一级否则静默指错目录），本项提前排除。
    DB 路径来自 `core/db.py` 的 `config.STATE_DIR`，落在数据盘
    `E:\stockanaly-data\state\stock_history.db`，搬家前后一致 ——
    **运行中的任务不会因搬家"丢失"**（`download_tasks` 25 行 / `download_settings` 8 行健在）。
  - **下载页任务引擎完整跑通一遍生命周期**：
    `新建 → queued(total=100)` → `进度 → running` → `暂停 → paused` → `进度 → paused` →
    `继续 → running` → `取消 → cancelled`，每步 `ok=true`
    （用 `scope=pool` + `mode=incremental` + `source=tdx` 本机数据，不打外网）。
  - **`recover_stale()` 单独构造实验**：把任务在库里写回 `running`（模拟进程被强杀、
    内存 worker 已消失），调 `recover_stale()` 返回 **1**、状态变回 **`paused`**。
  - 启动器退出码文案（`requirements.txt` / `.venv` 硬编码路径）属第 35 项，本次**不含任何 .cs**。
  - 按数据源并发（`ThreadPoolExecutor(max_workers=len(jobs))`，5 个 block 各一线程）
    与第 07 项的按标的批量并发语义不同，本项只改 import、未触碰该段。
  - 验证：10 个模块全部导入成功（含 `cleanup`、`core.db`、`test_settings_download`、`main`）；
    3 个转发与实现是同一对象；`settings_map` 8 个键**零差异**；
    全仓 .py 三引号成对 + `ast.parse` 全部通过；4 个只读端点全 `ok=true`；
    `/health` 无模块错误、11/11 路由挂载、stderr 无告警；52 个单元测试全绿。

- **股票池历史归位 `features/history/`**（待办 30，后端按功能搬家第 3 项）：
  ```
  features/history/
  ├─ __init__.py
  ├─ service.py   <- 原 history_service.py   （K线 / 入池出池轨迹 / 消息面）
  ├─ store.py     <- 原 history_store.py     （pool_snapshots 快照）
  └─ routes.py    <- 原 history_routes.py
  ```
  - **只改了因搬家失效的 import，函数体一行未动**：`service.py` 的 `history_store`
    改指包内、`kline_service`/`price_service`/`price_store` 改指 `core`；
    `routes.py` 的 `periods` 改指 `core.periods`；`store.py` 的 `db` 改指 `core.db`。
    `from collectors import ...` 未动（`collectors` 还在顶层）。
  - 顶层保留 3 个**别名转发**（`sys.modules[__name__] = _impl`），其中 `history_routes`
    尤其关键 —— `main.py` 的 `ROUTE_MODULES` 与 `/health` 模块清单都按**字符串**
    `"history_routes"` 引用它。
  - ⭐ **踩坑点 1 用源码断言验住**（而不只是"没改"）：
    `load_trusted_bars` 里 `price_store.load_bars` 仍在（True）、
    `UntrustedDataError` 捕获仍在（True）、**`kline_service.get_bars` 不在**（True）
    —— 「脏数据自动重抓」能力完整保留，没有被"顺手优化"掉。
    周/月合样仍走 `kline_service.resample`（已断言）。
  - **HTTP 路径零变化**：prefix 仍是 `/api/history`。
  - ⚠️ **发现一处层级倒置（未修）**：`core/db.py` 的 `init_db()` 里有函数内
    `import history_store`（原注释「避免与 db 形成模块级循环依赖」），
    本项之后它指向 `features.history.store` —— 变成 **core 依赖 features**。
    这是既有状况（`db.init_db()` 本就要编排上层三家的建表），本项只做位置移动、
    `core/db.py` 一行未改。要治需把「建表编排」挪出 `core/db.py`，
    属职责边界变更，不该塞进纯搬家项。
  - 验证：11 个模块全部导入成功（含 `core.db`、`download_service`、两个测试模块、`main`）；
    3 个转发与实现是同一对象；**日线 1252 根 / 周线 264 根 / 月线 62 根**，
    `events` 73 项（轨迹/消息面）、`pool` 字段齐全；
    `/api/history/download/universe`（`latest_snapshot_codes()` 唯一的消费方）`ok=true`；
    `/health` 无模块错误、11 个路由全挂载、stderr 无告警；52 个单元测试全绿。
  - 流程改进已见效：第 29 项连续踩三次 PowerShell here-string 吞掉 docstring 收尾的坑，
    本项**全程改用 Python 脚本 + 脚本内自带双校验**（`"""` 个数为偶 + `ast.parse` 通过）
    才落盘，**一次事故都没出**；事后另跑全仓 `.py` 扫描确认 0 问题文件。

- **个股 / 估值 / 板块归位 `features/stock/`**（待办 29，后端按功能搬家第 2 项）：
  ```
  features/stock/
  ├─ __init__.py
  ├─ profile.py       <- 原 stock_profile.py
  ├─ routes.py        <- 原 stock_routes.py
  ├─ valuation.py     <- 原 valuation_service.py
  └─ board_index.py   <- 原 board_service.py
  ```
  - **只改了因搬家失效的 import，函数体一行未动**：
    `profile.py` 的 `price_service/price_store/share_service` 改指 `core`（第 27 项已搬）、
    `_ak` 改指 `features.market.service`；`valuation.py` 的 `ms` 同理；
    `board_index.py` 的 `db` 改指 `core`；
    `routes.py` 顶部 `valuation_service` 与**两处函数内延迟导入**
    （`stock_profile` / `board_service`）改为包内引用。
  - **待办 5 个踩坑点逐条遵守**：没有重构 `stock_profile` 任何函数（第 09/10 项的事）；
    没有统一 `_cached`（失败也缓存）与 `lockup_ratio`（失败不缓存）的矛盾语义；
    没有动估值出口清洗（第 09 项已补）；没有统一三份 market 前缀规则（第 16 项）；
    `board_index` 的 TTL 仍是 **DB 持久化**（`_TTL_HOURS=24`），没改成进程内缓存。
  - **转发必须用别名的理由多了一条**：除下划线私有名外，`stock_profile` 还有模块级
    可变状态 `_CACHE`（6 小时 TTL 的股东/行业缓存）。`from x import *` 复制出的名字
    **不含同一份缓存**，`clear_cache()` 就清不到实现里那份、缓存永远清不掉。
    已验证 `stock_profile._CACHE is features.stock.profile._CACHE` 为 `True`。
  - **HTTP 路径零变化**：`router` 的 prefix 仍是 `/api/stock`，
    `main.py` 仍按字符串 `"stock_routes"` 引用（靠转发），启动器与网页端不需要改。
  - 验证：10 个模块全部导入成功（含 `chip_formulas.core.data`、`main`）；
    4 个转发与实现是**同一对象**；私有名 `lockup_ratio` / `_market_prefix` / `_TTL_HOURS` 照常可见；
    个股页 4 条验收全通（基本信息 1.2s / 所属板块 0.0s / 重取名称 0.3s / 筹码分布 1.0s
    且 `lockup_applied=true`）；估值三档情景齐全 0.7s；连带回归 K线 0.4s、盘面板块β 1.0s；
    `/health` 无模块错误、stderr 无告警；52 个单元测试全绿。
  - 踩坑：同一个 PowerShell here-string 陷阱连续踩三次（docstring 收尾 `"""` 缺失），
    其中一次还用 `.Replace()` 把 `valuation.py` 整个改成
    `rrom __ruture__ mmport annotatmons`（`f`/`i`/`c` 被系统性替换），靠 `git diff` 才发现。
    **改进已落实**：批量生成/修改 Python 文件的脚本自带两道检查（`"""` 个数为偶 +
    `ast.parse` 通过）才落盘，事后又跑全仓 .py 扫描确认 0 个问题文件。
    > 结论：在这个环境里改 Python **不要用 PowerShell 的 `.Replace()`** ——
    > 它的编码/转义处理已坏过两次；用 Python 脚本替换并在脚本内自带校验。

- **盘面/板块归位 `features/market/`**（待办 28，后端按功能搬家的第一项）：
  ```
  backend_fastapi/features/
  ├─ __init__.py
  └─ market/
     ├─ __init__.py     说明这一层定位 + 为什么旧路径必须留别名转发
     ├─ service.py   ← 原 market_service.py   （纯 rename，内容零改动）
     └─ routes.py    ← 原 market_routes.py    （只改 1 行 import）
  ```
  - **`service.py` 是纯移动**：`git diff --stat -M` 显示为 `} | 0`。
    它唯一的项目内 import `from core import httpclient` 是绝对导入，搬后仍可用；
    TTL 缓存范式（`_cached` / `_ttl` 盘后延长到 23:59:59）**原样保留，未顺手「统一」**；
    `_MARKET_CLOSE_MIN = 15*60` 与 `chip_service.MARKET_CLOSE_HOUR` 的两份定义
    也按待办要求**留给第 12/16 项**。
  - `routes.py` 只改 1 行：`import market_service` → `from features.market import service as market_service`。
  - **顶层保留别名转发**（`sys.modules[__name__] = _impl`）—— 待办预警的坑成立：
    `_ak` 是下划线私有名，`from x import *` **不会**导出，那 7 处会全部 AttributeError。
    用别名后 **7 个依赖方一行都不用改**（6 处 `from market_service import _ak`
    + 1 处 `valuation_service` 的 `ms._ak(ms.ak...)` 属性访问），已逐个验证。
  - **HTTP 路径没有任何变化**：`router` 的 `prefix` 仍是 `/api/market`；
    `main.py` 的 `ROUTE_MODULES` 仍按**字符串** `"market_routes"` 引用（靠转发），
    启动器与网页端不需要改。
  - `board_service.py`（板块成分股索引）**留在顶层**：它服务个股页的 `/api/stock/boards`，
    只在 `stock_routes` 里被调用，归给第 29 项（features/stock）更合适。
    待办提到的 `bars.py` 不存在 —— `MktBars` / `MktRatioBar` 是启动器里的**前端控件**。
  - 验证：8 个模块（含 `main`）全部导入成功、`ms is features.market.service` 为 `True`；
    盘面 5 个接口全 `ok=true`（外围环境 0.6s / 大盘资金 14.3s / 板块β 0.8s /
    连板 0.6s / 涨跌停炸板 0.6s）；连带回归筹码分布、基本信息、个股板块、K线均正常；
    `/health` 无模块错误、11 个路由全挂载、stderr 无 import 错误；52 个单元测试全绿。
  - 踩坑：PowerShell here-string 吞掉了 `features/market/__init__.py` docstring 的闭合 `"""`，
    导致 `import market_service` 直接 SyntaxError。批量写 Python 文件时
    应加「三引号成对 + `ast.parse`」两道自动检查。

- **系统性排查并硬化「多数据源串行回退」**（`bug-02`，`bug-01` 的同类模式）：
  `bug-01` 修的是 `stock_profile` 两处，但根因是一类模式 —— 「多源 / 多报告期**串行**回退，
  每源各自带超时、整条链没有**总时间预算**」。代码里几乎所有降级注释都写着
  「失败一律回退，不该拖垮主流程」，但那只防住了「**失败**」，没防住「**变慢**」。
  - ⭐ **排查后必修项从 10 处缩到 3 处** —— 立项清单是 AST 扫的**候选**
    （「同一函数里有 ≥2 个 `_ak` 调用」），逐处读控制流后发现**一半不是串行回退**：
    - `market_service._hist_frame` 是 `source` 的**互斥分支**（us/hk/ff 三选一）且**不在循环里**；
    - `core/price_service.fetch_daily` 的北交所 / 其余分支也是**互斥**，
      每次只跑 2 源 → 最坏 **65s** 而非估算的 130s；
    - `strategies/core/data.list_universe_codes` **读本地库**，本就不是数据源回退。
    > AST 只能回答「函数里有几个 `_ak` 调用」，**回答不了「它们会不会串行执行」**。
    > 我自己立的规矩「待查项必须实测确认，不许照抄估算」，这次先遵守了才算数。
  - 单次上限用 `_uses_v8()` **实测**判定：依赖 py_mini_racer 的接口走 60s、其余 15s；
    **19 个接口里 6 个走 V8**，且 `stock_fund_flow_*` 全是 V8 —— 意味着「并行发起」也会因
    `_V8_LOCK` 全局锁而退化成排队串行。
  - **新增公共件 `core/fallback.py`**：`first_ok(sources, budget, per_call, is_ok)`
    给出**与源数量无关的总时间预算**，每次实际传 `min(per_call, 剩余预算)`；
    预算用尽立即停并由调用方按**既有约定**降级（本次未改变任何降级语义）。
  - 接入 3 处：`download_service._universe_codes`（**180s → 20s**）、
    `core/price_service.fetch_daily`（**65s → 45s**）、
    `stock_profile` 两个报告期遍历（bug-01 已加预算，本次**并入公共件**、删掉手写那份）。
  - **低于阈值的一律不改并写明理由**：`company_info` 40s、盘面各接口 30~40s
    （调用方 `VRequest` 默认 90s）、`sector_beta` **早已有 35s deadline**（别人修过）、
    `board_service._sync_worker` 在**后台线程**不阻塞 HTTP。
  - 另发现未修（需独立决策）：后台板块重建可能跑数十分钟且期间索引一直是旧的；
    V8 全局锁让并行退化、两处各写一遍 `join` 土办法没有公共件；
    `first_ok` 只解决串行，不覆盖「多线程 + 逐个 join」形态。
  - 验证：公共件 6 项单元测试（含**断言每次收到的 timeout 递减** ——
    这是预算能传导到底层 `_ak` 的唯一途径，第一版测试漏了这项）；
    真实上游 6 个函数全部正常（0.36~10.7s，取数与改动前一致）；
    接口冒烟 8 条全 `ok=true`；`/health` 无模块错误、stderr 无告警；52 个单元测试全绿。

- **`_json_safe` 提公共层 + 给缺清洗的出口补调用**（待办 09）：
  NaN / ±Inf / numpy 标量一旦到达响应层，FastAPI 的 `JSONResponse` 是严格模式
  （`allow_nan=False`），会抛 `ValueError: Out of range float values are not JSON compliant`，
  Starlette 兜底返回**纯文本 500** —— 前端只看到「无效的 JSON 基元: Internal」，
  完全指不到真正出问题的字段。
  - ⭐ **关键发现：待办的建议做法照原样做是空操作。**
    `_json_safe` 遇到 `dict` / `list` 是**原样返回**（`float(dict)` 抛 TypeError，
    走 `return v if isinstance(v, (list, dict)) else None`）——
    实测 `out is body` 为 `True`、嵌套 NaN 全部保留。
    现有代码一直是**逐字段**调用（`stock_profile` 12 处，全在列表推导里），所以从未暴露；
    一旦按建议改成「整块清洗」，会得到一个**看起来加了、实际没加**的假修复。
    故新增**递归版** `json_safe_deep` 供 HTTP 出口用，并在注释里写明两者分工
    （`json_safe` 单值 / 对 dict 恒等映射；`json_safe_deep` 整块 / 递归）。
  - 新增 `core/jsonutil.py` + 旧路径 `jsonutil.py` 别名转发；
    `stock_profile._json_safe` 改为薄封装，12 处既有调用一行未改。
  - **7 个 HTTP 出口**接入递归清洗：`/api/stock/valuation`、`/api/stock/quote`、
    盘面 5 个 GET（global / capital / sectors / limit-up / big-loss）。
  - 另统一 2 处**语义等价**的半成品：`core/kline_service.to_records`（内联 `pd.isna`）
    与 `indicators/base.py` 指标序列。
  - **两处刻意不统一**（待办归类有误，已在文件里说明）：
    `strategies/core/stats.py:_num` 带 `round(f, 3)`，替换会悄悄丢掉四舍五入；
    `chip_service.py` 那 4 处内联是**输入侧解析守卫**（`clean_code` 命中 NaN 返回 `""`
    而不是 `None`），不是出口清洗，替换会改变其返回值。
  - 踩坑点落实：`int` 分支仍在 `float` 之前（就地注释说明 numpy `bool_` 的原因）；
    只在出口洗一次、service 层不动；对已 JSON 安全的值是恒等映射。
  - 验证：6 类异常值（嵌套 NaN/Inf、numpy 标量、顶层 NaN、list 内 NaN、tuple、正常响应）
    用 `json.dumps(allow_nan=False)` 验证**全部由非法变合法**；
    9 个接口改前/改后逐字段对比，**确定性接口 `kline`/`profile`/`quote` 完全一致**。
    > 取证方法记档：盘面是实时数据，改前/改后快照的 24 处差异**不能**直接当成回归 ——
    > 另抓一份**噪声基线**（同代码、间隔 20s、自比）得到 17 处差异，位置与之完全重合，
    > 证明那些是数据源波动。验证「输出没变」必须先建立噪声基线。
    > 另发现**第二个失败模式**：numpy 标量在严格序列化下是 `TypeError` 而非 `ValueError`。

- **修复：筹码分布偶发「筹码接口无响应」**（`bug-01`）：
  个股页 K 线正常但筹码区域报红字「筹码接口无响应」，**重开即不复现**，后端日志无任何错误。
  - **根因**：`/api/chip/dist` 的冷路径上，锁仓修正要取「十大流通股东」，
    而 `stock_profile.free_top_holders` 是**无上限的串行回退** ——
    `_report_periods()` 给 **8 个**报告期，每期 `_ak(..., timeout=20)` 由看门狗硬切断，
    **串行累加最坏 8×20 = 160s**，而启动器只等 **30s**（`StockPage.cs:1147`）。
    平时第一个报告期就命中（实测 0.4~0.9s）所以看不出；只有东财股东接口**变慢或返空**时
    才逐期往后试，耗时堆过 30s 被判「无响应」。后端仍会跑完并写入
    `stock_profile._CACHE`（TTL 6 小时）——**这就是重开即好的原因**。
  - 值得注意的是 `lockup_ratio` 的注释本就声明「失败一律回退 (0.0, 1.0)，
    任何异常都不该拖垮筹码主流程」，但它只防住了「失败」、没防住「变慢」：
    上游卡住时不抛异常也不返回 None，只是每次都慢 20 秒，保护形同虚设。
  - **修法**：新增 `_walk_report_periods(fetch, budget)`，为「往回试报告期」加
    **总时间预算** `_HOLDERS_BUDGET = 6.0s`，每期实际超时取 `min(20, 剩余预算)`，
    预算用尽立即停并按既有约定降级（筹码页不做锁仓修正、系数 1.0）。
  - **同形态的第二个受害者** `top_holders`（十大股东，供 `/api/stock/profile`）
    是一模一样的 8 期 × 20s 结构，一并修掉。
  - 验证：模拟上游每期都卡满 20s 时，`free_top_holders` / `top_holders` / `lockup_ratio`
    均收敛到 **6.0s**（改前最坏 160s）并正确回退 `ratio=0 factor=1`；
    真实上游 3 只票仍 **0.39s** 命中首期、锁仓系数照常算出；
    冷启动后首次 `/api/chip/dist` **0.8s**、`lockup_applied=true`；
    52 个单元测试全绿；`/health` 无模块错误。
  - **验证时踩的坑（已记档）**：第一次 mock「数据源卡死」时写成「无视 timeout 睡死 20s」，
    预算没生效 —— 真实 `_ak` 是按传入 timeout 硬切断的，mock 没对齐这个语义，
    等于测了个不存在的行为。改成「按传入 timeout 睡满」后才忠实还原。

- **raw HTTP 收敛为 `core/httpclient.py`**（待办 15）：改之前 raw HTTP 有 **6 份**独立实现
  （待办只记了 4 份），UA **4 个变体**混用（Chrome `120.0`、`120.0.0.0`、`124.0.0` ×2），
  只有盘面那一份有重试 + 退避，也只有它复用连接。
  - 新增 `core/httpclient.py`（98 行）：UA / referer 常量唯一、进程内共用 `requests.Session`、
    `get()` 带重试与线性退避、`post()` 的超时必填。旧路径留 `httpclient.py` 别名转发。
  - 6 处接入：`market_service._http_get`（→ `retries=3`，全仓唯一允许重试的调用点）、
    `valuation_service._get`（→ 默认 `retries=1`）、`core/share_service` 内联、
    `collectors` 内联（东财公告）、`stock_routes` 的通达信扫雷宝 GET + POST、`llm_client`。
    原先各自携带的 UA 副本与常量的重复定义全部删除。
  - **akshare 侧按要求未动** —— `market_service._ak` 已是唯一封装、7 个模块在用。
  - ⭐ **`retries` 默认定 1 而不是 3**：待办点出的风险（估值页最坏耗时 12s → 38.5s）已规避。
    反过来让调用方**显式**传 3，这样「默认重试」这个坑不会再被无意踩到。
  - **`post` 的 `timeout` 必填、无默认值** —— LLM 是分钟级语义，与行情十秒级完全不同，
    强制显式传参是唯一可靠的防呆手段。
  - **顺带修掉改的过程中自己引入的一处行为回退**：`httpclient.post` 最初没加 `referer`，
    接过去后通达信扫雷宝的 `Referer` 头丢了（该接口要求 referer 带 code），已补上并复验。
  - 验证：改前/改后**逐个数据源实况对照**，7 条链路取值完全一致
    （新浪 200/570 字符、估值 price 1258.62 & shares 12.5008、
    流通股本 1,250,081,836 & turnover 0.31、东财公告 6 条、东财新闻 9 条、
    通达信 JSON 4 键 + POST 正常）；`/health` 无模块错误、stderr 无告警；
    接口冒烟 8 条全 `ok=true`；**单元测试 52 个全绿**；真实 `.env` 未被改动。

- **后端新增 `core/` 子包，基础设施层归位**（待办 27，后端搬家的第一步）：
  `backend_fastapi/` 原为扁平结构（约 87 个 `.py` 同层），现把**依赖图底部**的 14 个模块
  `git mv` 进 `core/`（保住历史）：`config` `crypto` `dpapi` `envfile` `storage` `db`
  `instance_lock` `logutil` `periods` `tdx_reader` `share_service` `price_store`
  `price_service` `kline_service`。
  - **比原清单多收 `crypto`**：`db` 与 `price_store` 都依赖它、它只依赖 `config`/`dpapi`/`envfile`，
    留在外层会让 core 反过来依赖顶层。
  - core 内部 17 处 import 改**相对导入**（`from . import config`）。
  - **踩坑点 1（最大的雷）**：`config.py` 移进子包后 `Path(__file__).parent` 变成了 `core/`。
    真正会静默出错的不只 `BASE_DIR` —— `ENV_PATH` 在文件顶部**直接**用
    `Path(__file__).resolve().parent` 取值、并不经过 `BASE_DIR`；漏改它会导致
    **`.env` 找不到、LLM 配置全丢且毫无报错**。修法是新增
    `PROG_DIR = Path(__file__).resolve().parent.parent`，让 `ENV_PATH` 与 `BASE_DIR`
    都由它派生，「多退一级」全文件只出现一次。
  - ⭐ **兼容转发用 `sys.modules` 别名，而不是 `from core.x import *`**（与原建议不同）：
    `import *` 只是**复制**一份名字，而测试里大量 `patch.object(config, "DATA_DIR", ...)`、
    `patch.object(storage, "ENV_PATH", ...)` —— 补丁打在**副本**上、实现仍读真实值，
    **补丁静默失效**。实测后果是 52 个测试里 26 个失败，且 `update_data_dir` 去改**真实 `.env`**，
    把临时目录路径写了进去（`.env` 与 `.env.bak` 双双被污染、`DATA_DIR` 一度指向已删除的 Temp 目录）。
    改成别名（`sys.modules[__name__] = _impl`）后 52 个全过，且下划线私有名自动可见
    （`price_store._shard_years`、`crypto._key` 这 4 处跨模块引用不必再手工补清单）。
  - **踩坑点 3**：启动器把 `backend_fastapi/storage.py` 当脚本跑
    （`--set-data-dir-base64`，`StockPoolLauncher.cs:1579` 路径写死），故该文件保留同名入口，
    `__main__` 分支显式调 `_impl.main()`；实测合法值返回 `ok:true`/退出 0、非法路径 `ok:false`/退出 1。
  - **踩坑点 2**：`main.py` 的 `ROUTE_MODULES` 里 11 项全是 `*_routes`，不含任何 core 模块。
  - 已知**反向依赖 1 条**（不影响运行，因 `market_service` 是叶子模块、不成环）：
    `core/price_service.py` 的 `from market_service import _ak`。
    顺带发现 `_ak` 其实是通用的 akshare 调用包装（带超时与降级），被从盘面页借走属于放错位置 ——
    **第 28 项搬 `market_service` 时必须一并处理**。
  - 验证：搬家前落 57 项基线（全部路径常量 / 分区目录 / 库常量 / `.env` 读取结果 /
    跨模块私有名 / 各模块公开名清单），搬家后**零差异**；`/health` 无模块错误、11 个路由全挂载；
    个股 / 盘面 / 下载三页冒烟全 `ok=true`；**单元测试 52 个全绿**；
    测试前后真实 `.env` 哈希一致。

- **日志保留期文档纠错**：第 22 / 24 项文档里写的「保留 14 天」与代码不符 ——
  `logutil.KEEP_DAYS` 与 `cleanup.DEFAULT_RETAIN_DAYS` **都是 7**（注释明确要求两者同口径）。
  已把 4 处「14 天」改为「7 天」。注意别与 `price_service.OVERLAP_DAYS = 14`
  （增量同步的重叠窗口）混淆，那是另一个常量。

- **后端日志落盘到 `<data>/logs/`**（待办 22）：原先全仓没有用 `logging`，后端靠
  `print(..., file=sys.stderr)` 输出，启动器一关窗口日志就没了、事后无法回溯。
  - 新增 `logutil.py`：具名 logger `stockpool` **双写** —— stderr 保持原样
    （启动器按输出流打 `[err]` 标签的行为不变）+ `<data>/logs/backend.log`（INFO+）
    与 `<data>/logs/uvicorn-error.log`（WARNING+），按天轮转、保留 7 天、UTF-8。
    日志文件不可写时**降级为只写 stderr**，不让日志拖垮启动。
  - `main.py` 11 处 `print` 换成 `logger.info/warning/critical`；`_record_error` 改带
    `exc_info=True`，**异常堆栈随之进文件**（原先只 `traceback.print_exc()` 打到 stderr）。
  - 用具名 logger + `propagate=False` 而非直接配 root：uvicorn 的 `--log-config` 会调
    `dictConfig`，其配置不动 root 且带 `disable_existing_loggers: false`，因此不会被冲掉。
  - 启动器**零改动**：`backend_fastapi/uvicorn-error.log` 旧路径保持不变（兼容方案 A）。
  - 约定文档：`backend_fastapi/README.md` 新增「十一、数据盘与日志约定」，一次写全
    第 21~24 项共用的那份契约 —— 数据根目录解析优先级、分区表（各放什么 / 谁在写 / 能否重建）、
    迁移规则（非破坏、幂等、执行顺序）、日志规则（位置 / 双写 / 轮转 7 天 / 级别 / 禁止写入内容）、
    新模块打日志的写法。该节**只做导航**，权威细节仍以 `config.py` / `storage.py` / `logutil.py`
    的注释为准，避免变成第二份需要同步的真相。

- **二级页机制收成 `SubTabStrip` 控件**（待办 05）：个股页 / 盘面页 / 策略页原先各写一套
  「顶部一排小按钮 + 一个内容容器」，`Add` / `Select` / 换肤循环三份近乎逐字重复，
  外加三份几乎一样的字段组与标签栏搭建代码。现收成 `launcher/SubTabStrip.cs` 一个控件
  （持有 bar / body / btns / pages / index），三页各持一个实例。
  - **`Add` 两个重载都保留**：`Add(title, Panel)` 供个股页（7 个子页外部先建好再传入，
    不改成委托式，否则要动 7 个调用点）；`Add(title, Action<TLP>)` 供盘面 / 策略（内部套 Stack）。
  - **两处懒加载特例靠 `OnSelected` 钩子承载**，不写死进 `Select`：
    盘面页「AI 分析」子页首次切到才生成（避免应用启动瞬间抢跑请求后端）、
    个股页切到 K 线子页把键盘焦点交给图表。钩子设计不到位 AI 页就会在启动时开始生成。
  - ⭐ **顺手修 bug**：`ApplyTheme()` 原先只调 `SkinMktSubTabs()` + `SkinStockSubTabs()`，
    **漏了策略页** —— 策略页二级页按钮在浅色↔深色切换后不会重新上色。现三条都挂上。
  - 策略页按钮原先误用 `"mkt-subtab"` 作 `Tag`（复制粘贴错标），改为 `"st-subtab"`；
    已确认全仓对这两个 `Tag` **只赋值、从不读取**（`Skin()` 只按 `"muted"` 分支），零影响。
  - **两处刻意保留的差异**（文档未记，实际存在）：策略页按钮没设 `AutoSize/Height/Width`，
    走默认紧凑形态；其内容容器另有 `AutoScroll = true`。统一前者会让策略页按钮整体变大，
    属视觉变化，故各留一个开关（`FixedButtonSize` / `BodyAutoScroll`）并注释「不要顺手统一」。
  - `build_exe.bat` 源文件清单加入 `SubTabStrip.cs`。

- **股票名称获取合一**（待办 04）：新增 `Http.FetchStockName(code, onOk, onFail)` 与
  `PriceSuffix(price)`，个股页 `StockLoadName` 与估值页 `ValuationLookupName`
  由各 32 行降到各 15 行，`api/stock/quote?code=` 全仓只剩一处。
  - **三处差异按踩坑点全部留在调用方**：竞态守卫（各自比自己的输入框 `_stockCode` / `_vCode`）、
    估值页独有的失败兜底「未找到该代码对应的股票」、个股页的副作用 `StockAddHistory(code, name)`。
  - **一处有意偏离建议做法**：回调签名由 `(name, price)` 改为 `(name, display)` ——
    「名称 + `  ` + 现价 + ` 元`」这段拼接格式两处也逐字相同，收进共享方法才真正消除最后一点重复；
    现价已格式化进 `display`，两个调用方都没单独用到裸 `price`，不损失信息。
  - 归位到 `Http.cs`：那里已有 `Probe`/`GetText`/`PostJson`，加业务级请求属同一层；
    `VRequest` 本身也是 HTTP 封装（只是"抛异常"那一 flavor），不算跨层。

- **小样板合集（3/6 类）**（待办 08）：`J.IsOk`(12 处) + `J.IsFailed`(3 处)、
  `UiKit.SetErr`(20 处)、`UiKit.Debounce`(2 处)。
  - ⚠️ **策略页那 3 处刻意没有合并**：它们是**取反且不容错**的写法
    （`TryGetValue` + `!(bool)okv`），与 `!IsOk(j)` 不等价 —— `ok` 字段缺失时
    `IsOk` 返回 false、取反就变成「失败」，而原写法不成立。故另给 `J.IsFailed(j)`。
  - `SetErr` 只替换**严格同构**的 20 处（`.Text = X;` 紧邻 `.ForeColor = C.UpErr;`）；
    剩下 8 处中间夹 `Tag = "bad"` 或是表格单元格（还要改字体），逐处判断风险大于收益，保留。
  - **另 3 类经核查判定不该做**：`ErrOf`（前提已被第 02 项改变 —— 那些地方现在已是单键读取，
    再抽会**给没有兜底的路径加上兜底 = 改变行为**）、`ToggleVisible`（收益低、控件类型不同）、
    `FlatBtn`（3 个 subtab 按钮形态确实不同，策略页走默认 `AutoSize`，强行统一会改变外观；
    且第 05 项 SubTab 抽取会一并吃掉）。

- **自绘表面抽公共基类 `ChartControl`**（待办 07）：新增 `launcher/ChartKit.cs`，
  `MktBars` / `MktRatioBar` / `ChipPanel` / `KLineChart` 改为继承它。
  - `SetStyle(...)` 从 4 份逐字相同 → 1 处（基类）；`GetPreferredSize` 3 份 → 1 处。
  - **抗锯齿现在 5 个表面全开** —— 原先只有 K 线与筹码面板开，条形图 / 分段条 / 净值曲线没开，
    观感不一致。这是本项**唯一有意的视觉变化**。
  - `StringFormat` 全部改用基类的 3 个静态缓存（`StockPage` 原先每帧 new 5 处 → 0）。
    踩坑点提醒过：静态缓存是**正确**写法（`StringFormat` 不可变但非线程安全），别改回每帧 new。
  - `StEquityPaint` 是 `PictureBox` 的事件处理器、不是 `Control` 子类，进不了基类，
    按文档例外处理：手工设一次 `SmoothingMode`。
  - **价格轴协作未被打断**：`ChipPanel` 依赖 `KLineChart` 的 `TryGetPriceAxis` /
    `PriceAxisChanged` 来对齐，两处一行未改。
  - 网格色 / 值域映射 / min-max 扫描**按建议不收**（网格色两套深色值差 4，留给调色板统一）。
  - 附注：`sealed` 不影响「继承基类」（它禁止的是被继承），4 个控件的 `sealed` 全部保留。

- **HTTP 封装补齐三行配置 + 归位到 `Http.cs`**（待办 03）：新增 `launcher/Http.cs`，
  `Probe`(×3) / `GetText` / `PostJson` 从骨架文件原样搬入，并补齐缺失的配置。
  - **修一个真 bug**：`GetText` 以前只设了 `Timeout`，而 `Timeout` **只保护到「收到响应头」**，
    之后读取响应体完全不受保护 —— 请求 `/api/chip/rank?limit=100` 这类大响应时，
    服务端中途卡住会一直挂着。补上 `ReadWriteTimeout` 后才与 `VRequest` 对齐。
  - 另补 `Proxy = null`（本机直连，绕开系统代理 / PAC 自动发现，否则同一台机器上
    一半请求走代理一半不走）与 `Expect100Continue = false`（少一个往返）。
    `GetText` 补 3 处，`PostJson` 补 2 处。
  - **刻意不做**：统一「抛异常 vs 返回 bool」的错误契约 —— 要动 20 余处错误处理分支，
    改动面最大，须单列评估。`VRequest` 把 4xx/5xx 响应体当正常返回的语义完整保留。
    超时值仍由调用方显式传入（15s/30s/120s/300s 各有业务原因，不设默认值）。
  - 留了一处不一致待定：`Probe` 仍缺 `Proxy = null`（本项收窄范围），它打的是本机健康检查。

- **KPI 卡片公共件归位**（待办 06）：新增 `launcher/Cards.cs`，
  `VKpiRow` / `AddKpi` 从 `ValuationPage.cs` **原样搬入**（`ValuationPage.cs` 722 → 593 行）。
  - **零行为改动**：两个函数自包含，且是 `partial class MainForm` 成员，
    **调用点一行未改**。调用数量与搬家前完全一致：`AddKpi` 24 处、`VKpiRow` 7 处。
  - 保留了 `card.Tag = "kpi"` —— `Skin()` 靠它给卡片上底色，丢了卡片就没底色。
  - **刻意不并入**：`StKpiCard` / `StCardRow`（150×66、**有边框**、值在上标签在下，
    并进来会让原本无边框的 24 张卡长出边框，42 处调用点视觉回归）、`MktRow`（单行形态不同）。
    两个行容器的 `WrapContents` / `MaximumSize` 差异是有意的，未统一。

- **启动器 JSON 工具收敛**（待办 02）：新增 `launcher/J.cs`（20 个方法），
  **删除 27 个重复定义、替换 829 处调用点**。
  - 4 份逐字等价的取键（`VSafe`/`StGet`/`DictVal`/`DlVal`）→ `J.Get` / `J.GetFrom`；
    6 份转 double → `J.NumOrNull` / `J.NumOr` / `J.Num` / `J.NumAt`；
    3 份转 int → `J.Int`；4 份转 string → `J.Str` / `J.StrOr` / `J.StrAt`；
    4 份百分比 → 3 个口径函数；金额/亿 → `J.Money` / `J.Yi` / `J.YiSigned`。
  - `VArr` 也一并搬进 `J.Arr`：它当时住在 `ValuationPage.cs` 却被 4 个文件使用，
    属于第 26 项说的「公共件住在页面文件里」，纯搬家、逻辑未变。
  - **三处故意不合并**（合并就是改口径）：`NumOrNull` 的 `null` 语义（估值页靠它显示「—」）、
    `PctRaw` **不乘 100**（盘面涨跌幅本身已是百分数，乘 100 会静默放大 100 倍）、
    `VNum` 对 `decimal` 的显式分支（JavaScriptSerializer 会把 JSON 小数解成 decimal）。
  - 一处有意的口径统一：转 double 统一用 `InvariantCulture`（原先只有下载页这么做；
    JSON 数字与数字字符串一律以 `.` 作小数点，zh-CN 下行为完全相同）。
  - 逐文件替换：StockPage 320、MarketPage 206、ValuationPage 132、StrategyPage 88、
    DownloadPage 45、ChipRankPage 32、StockPoolLauncher 6。`csc` 一次编译通过。

- **启动器色彩常量集中**（待办 01）：新增 `launcher/Palette.cs`（`internal static class C`），
  **31 个语义色常量**，硬编码 `Color.FromArgb(r,g,b)` 从 **171 处降到 37 处**（减少 134）。
  - 覆盖涨/跌、平/灰、警告、主题蓝、副图指标线（RPS / DIF / DEA）、筹码峰深浅七组。
  - **视觉零变化且可证明**：替换前先校验「常量取值 == 原字面量」，再按字面量精确匹配替换；
    事后逐文件核对「替换处数 == `C.xxx` 引用数」，全部对应。
  - **刻意没做**：① 没有把同语义的多套值合并（`Up` 与 `UpErr` 都是红的）——
    统一成一个值就是**改设计**，需要另外决策；好处是从此改一处即可全局生效。
    ② 没有纳入 `BuildPalette()` 换肤（语义色与主题底色仍是两套，互不影响）。
    ③ `Skin()` 里 `tag == "mkt-dir"` 那个跳过换肤的分支没动 —— 它保涨跌色，动不得。
  - 剩余 37 处都是应该留的：`BuildPalette()` 换肤底色 31、图表网格线 4、`Color.FromArgb(0)` 透明占位 1、
    以及 1 处既有的 `C.ToString` 链式调用。

- **启动器公共件归位 · 新增 `launcher/UiKit.cs`**（待办 26）：把散在骨架文件里的
  页面骨架与控件工厂搬到独立文件，`StockPoolLauncher.cs` 由 2778 → 2606 行。
  - 搬出 11 个方法：`NewPage` `Stack` `AddRow` `Row` `Group` `Dot` `Mute` `Lbl`
    `MiniBtn`(×2) `Check` —— 即「页面骨架 + 控件工厂」。
  - **零风险**：这些都是 `partial class MainForm` 的成员，**调用点一行没改**；
    唯一动的是 `build_exe.bat`（新增文件必须登记才参与编译）。以 `csc` exit 0 验证。
  - **刻意没建** `Palette.cs` / `J.cs` / `Http.cs` / `Cards.cs`：本项踩坑点明确说
    「别做这一项搬空壳」，它们分别是第 01/02/03/06 项的落点，做那几项时顺手落。
- **合并分支 `refactor/ui-grid-kit`**：`GridKit.cs`（`StockGrid` + `GridColumn`，
  13 张表统一、删除 9 份重复实现）此前**只存在于那条分支**、不在本分支，
  而待办 README 却把它记为「已完成」。按「所有改动放在一个分支」的要求合并进来
  （仅 exe 二进制冲突，按 ours 解决后重新编译）。

- **`frontend/` 按页面分子目录**（待办 25）：从「7 个文件平铺」改为
  `home/` `mentor-lab/` `chip-scr/`（各目录下统一 `index.html`）+ `shared/`（共享 js）。
  - 用 `git mv` 移动，git 状态显示为 `R`，**文件历史完整保留**。
  - `analysis-engine.js` 先确认过引用关系：被 `index` 与 `mentor-lab` **两个**页面引用，
    故放 `shared/`（不是盲目归类）；`theme.js` / `theme-state.js` 同样共享。
  - 同步改的引用（4 类）：HTML 内 `src=` → `../shared/...`；启动器 C# 四处
    （`OpenWebPage` 签名由「文件名」改「子目录名」、`OpenWeb()`、**`FindRoot()` 根目录探测**、
    `ToggleTheme()` 写主题状态）；`.gitignore` 的 `frontend/theme-state.js` → `shared/`；
    以及两处原计划外但必须改的 —— `启动系统.bat` 直接 `start` 打开 `index.html`、
    `agent_dsh/package.json` 的测试 glob `../frontend/*.test.cjs`（不改会因 glob 失配而**静默不执行**）。
  - 三份 README（根 / backend_fastapi / agent_dsh）的路径引用一并更新。exe 已重新编译。
  - 注：`chip-scr` 里指向 `stock-analysis.html` 的链接是**历史死链**
    （该页在 `3ed9e6f` 改为原生实现时已删除），非本次引入，未擅自改动。

- **数据盘按用途分区 + 一次性自动迁移**（`config/ state/ logs/ cache/`，待办 21）：
  原先用户配置、数据库、锁文件全部平铺在数据根目录，现在分区存放：
  `config/`（用户配置）、`state/`（库与单实例锁）、`logs/`、`cache/`；
  `bars/`（行情分片，2 GB）与 `chip/` **刻意留在根目录不搬**（体积大、搬动易中断且无收益）。
  - 分区常量集中在 `config.py`（`CONFIG_DIR / STATE_DIR / LOGS_DIR / CACHE_DIR`），
    各模块一律引用常量，不再各自拼路径。
  - 新增 `storage.migrate_to_subdirs()`：启动时**一次性、非破坏**搬迁 ——
    仅当「源存在 **且** 目标不存在」时搬，先复制 → 校验（大小一致 + SQLite `quick_check`）
    → 才删源，库文件连同 `-wal` / `-shm` 一起搬；任一步失败就保留原状。
    数据盘在仓库外、不受 git 跟踪，老用户升级**只能靠这段逻辑**完成搬迁。
  - `stock_history.db`、`mentor_lab.db` 与单实例锁均落到 `state/`；
    根目录的陈旧 `instance.lock` 在拿到 `state/` 新锁后自动清理。
  - `/api/system/storage` 新增 `dirs` 分区一览，`items` 路径同步为 `state/...`。
  - **顺带修 bug**：`mentor_store.py` 原先指向**项目内** `backend_fastapi/data/`，
    实测那是一份**空库**、真数据在数据盘 → 大佬实验室看起来是空的、数据被孤立。
    改到 `state/` 后两边归一，迁移前后逐表行数一致
    （1 位导师 / 1 份材料 / 1 份提取 / 1 份评估 / 1 个技能版本）。
  - 启动器「最近查看」的遗留读取同步加上 `<data>/config/` 候选位置（该文件本身已迁到
    `%APPDATA%\StockPoolLauncher\`，数据盘这份是旧版遗留但予以保留）。

- **筹码峰接入「锁仓修正」**：`k = 换手率 × 衰减系数 × 锁仓系数` 里的锁仓系数不再固定 1.0。
  口径对齐「原则上扣除前十大流通股东超 5% 的即可」：r = 前十大**流通**股东中
  「占流通股比例 > 5%」者的合计占比，锁仓系数 = 1/(1-r)
  （例：15.00% + 9.35% → 1/(1-24.35%) = 1.32）。
  **阈值取 5% 的依据**：5% 是举牌线（要约收购 / 权益变动披露界限），超限股东受减持规则
  约束、属长期持有人，其筹码不进入日常流通，故不计入可自由流通部分。
  **方向与预期一致**：存在非流通筹码 → 同样的成交量只能在剩余自由筹码内部倒手 →
  实际换手更快，故名义换手率放大 1/(1-r) 倍（>1，衰减加快），筹码交换更快符合预期。
  取数走新增的 `stock_profile.free_top_holders` / `lockup_ratio`（akshare 东财「十大流通股东」，
  带 6 小时 TTL 缓存），在 `chip_formulas/core/data.py` 装配进
  `ChipContext.lockup_ratio / lockup_factor`；**任何取数失败都回退 r=0、系数=1.0**，不影响主流程。
  `tri_decay` 原有的 `lockup_decay` 占位参数已移除（改为自动），响应新增
  `lockup_ratio / lockup_factor`（`lockup_applied` 随之反映真实状态），K 线右侧筹码区显示
  「已做锁仓修正（占流通股 xx.x%，系数 x.xxx）」。
  注：「5% 以下但属于锁仓」的情形需人工判断，本次只自动处理 >5% 的部分。

- **筹码窗口画面改为三角形分布**（`launcher/StockPage.cs::ChipPanel.OnPaint`）：
  原先每个价格分箱画一条从左轴伸出的**方块横条**，现改为取各分箱的「占比宽度 + 中心价」
  作为顶点、**相邻顶点直线相连**成峰形轮廓（`FillPolygon`），峰形自然呈三角形山脊而非阶梯方块；
  占比为 0 的分箱也参与连线，使峰间谷底真正归零。获利 / 套牢配色规则不变，
  且按「连续 + 同色」分段成面（配色对价格单调，实际最多两段），避免逐格填充产生接缝。
- **筹码窗口新增横坐标刻度**：横轴（占比轴）四等分画短刻度，**只标最高峰的百分比**
  （＝满刻度值，右对齐贴横轴显示，如 `10.69%`）；其余刻度不标数字，
  避免 172px 宽的小面板被文字挤满。取不到足够绘制高度（`plotH <= 30`）时不画。

- **移除「筹码体系」标签页**（`launcher/StockPoolLauncher.cs`）：该页只是个壳 ——
  一段使用说明 + 一个跳 `frontend/chip-scr.html` 的「进入系统」按钮。筹码相关的实际能力
  现在由「SCR90周榜」页（本地全市场自算、按周更新）和个股 K 线右侧的筹码分布承担，
  故删掉这层中间跳转。同步移除 `BuildChipPage` / `FillChipDoc` 与换肤钩子 `doc-chip`，
  并修正引用它的两处文案（分析工具页提示、个股页入口提示）。
  注：后端 `chip_service.py`（SCR 选股，导入 xls 三档分类）本轮**保留**——
  新增的 `chip_rank_service` 仍复用它的 `<data>/chip/processed` 目录与周口径工具。

- **前端表格抽象统一**：新增 `launcher/GridKit.cs`，把 13 张表格的显示收敛到一个
  自定义控件 `StockGrid`（已加进 `build_exe.bat`）。
  - 此前「只读 / 禁排序 / 禁选中高亮 / 自适应列宽列高 / 点击代码跳个股页」这套组合被
    **复制了五遍**（`MktGrid` / `StGrid` / `ScrGrid` 及两处内联），高度自适应也有四套算法。
    现在外观与行为内聚在控件里，各页只声明「有哪些列 + 每行是什么值」。
  - 列用**稳定标识**（`GridColumn.Name`）而非中文表头取单元格：此前有表用表头当列标识、
    有表叫 c0..cn、有表压根没设 Name，`Cells["代码"]` 换个表就炸。
  - 列宽**逐列控制**（AllCells / Fill / 固定宽），不由整表二选一——Fill 会把「名称」这类
    短列撑得很宽，AllCells 更适合窄列，两者各有场景。
  - 高度按内容撑开、封顶 620 才出滚动条；填完行调 `Fit()` 统一重算（避免逐行 Add 把列算窄）。
  - 「点击代码跳详情页」内置到控件（声明 `IsCode`/`Jump` 即可），跳转统一走新增的
    `OpenStock(code)`——原先「写 `_stockCode` + `SelectTab`」的两步式在盘面页、
    快捷搜索、历史导航各抄了一遍。回测明细表不设 Jump（它的点击是展开逐笔交易）。
  - 现价沿用各表自己数据里的价格（策略取 recommend 的 price、周榜取 close …），
    这一层不代为取数，保持「表格只负责显示」。
  - 删除：`MktGrid` / `StGrid` / `ScrGrid` / `MktFit` / `StFitGridHeight` /
    `StAutoWidth` / `StAdjustHeight` / `MktWireStockJump` / `MktJumpToStock`。
  - 表格**不要设 `BackgroundColor = Color.Transparent`**：DataGridView 不支持透明背景，
    运行时会抛 `ArgumentException`；建表发生在窗体构造期，表现就是「编译通过但打不开」。

- **修复 SCR90 周榜「名称列全空」**：名称原先在 6 线程跑满 CPU 之后才去取，akshare 请求
  容易超时；而 `_load_names` 是「拿不到就算了」的静默降级，结果是一整列名称全空且查不出原因。
  - 名称改为**计算前先取**（趁机器还空着），并新增 `names_resolved` 字段如实反映取到几条。
  - 名称与计算**解耦**：新增 `POST /api/chip/rank/names`，可给已算好的结果**单独补齐名称**，
    不必重跑十几分钟的重型计算；页面加了「重取名称」按钮，取不到时状态行给出提示。

- **表格「名称」列加宽度下限**：新增 `GridColumn.MinWidth`。名称会带 `*ST` / `XD` / `XR` /
  `DR` / `N` 这类前缀，纯按内容自适应在名字都较短（或全为空显示「—」）时会窄到看不全。
  统一由 `NameColumn()` 提供（点击跳转 + 92px 下限），周榜 / 策略 / 盘面各表的名称列都用它。

### 新增

- **清理：手动脚本 + 定时调用同一套逻辑**（待办 24）：按你的意见**先做「手动清理」本体，
  定时只是调用它** —— 定时清理跑在后端进程里，程序起不来时它根本没机会执行，
  而「程序打不开」恰恰最需要清理。
  - 新增 `cleanup.py`：**零业务依赖**（不 import FastAPI / main / 任何 service），
    连 `config` 都读不了时退回默认数据目录照常工作，因此**后端完全起不来也能跑**。
    清理对象：轮转旧日志 / 旧诊断包（均保留 7 天）、`cache/`（可重建，全清）、
    跨周周榜结果（**当前周那份保留**）。每一项独立 try/except，单项失败不影响其它，
    支持 `--dry-run` 先预览。
  - 新增 `清理日志与缓存.bat`（GBK 编码）：双击 = 预览，加 `--go` = 真删。
  - 定时：`download_service._scheduler_tick()` 里每天调一次 `cleanup.schedule_tick()`，
    按**日期**去重（不是每 tick）；调用位置**刻意放在 tick 最前面**，
    否则会被长时间运行的下载任务「饿死」，而有任务时最该清日志。
  - 保留天数统一为 **7 天**：`logutil.KEEP_DAYS` 由 14 改为 7，
    与 `cleanup.DEFAULT_RETAIN_DAYS` 对齐（两处必须一起改，已写进注释）。
  - `bars/*.db.bak`（6 个、**1.02 GB**）**默认不动**，仅 `--bak` 显式清：
    查过全仓当前代码不生成它（应是早期分片迁移遗留），是迁移失败时唯一的回滚退路。
  - **永不清理** `state/` / `config/` / `bars/*.db` / `chip/raw` / `chip/meta.json`
    —— 宁可多占空间，也不能让清理变成数据事故。

- **dumplog 诊断包：一键导出排障信息**（待办 23）：`POST /api/system/dump` 生成
  `<data>/logs/dump-<YYYYMMDD-HHMMSS>.zip`（实测 2.8 KB，8 项）——
  两类日志末尾各 500 行、`system.json`（数据目录 + 完整性）、`health.json`（模块挂载错误）、
  **脱敏** `config.json`、`env.txt`（Python + `pip freeze`）、`chip_rank_status.json`、`meta.json`（含 git commit）。
  - **密钥扫描兜底**：打包前对每份待写入文本扫 `sk-` / `LLM_API_KEY=` / `LLM_API_KEY_SEALED=` /
    `DATA_SECRET` / `api_key=`，命中即**拒绝生成整个包**并返回 500 说明命中位置 ——
    不能只靠「记得脱敏」，因为日志内容是别的模块写进去的、本模块控制不了。
    `sk-` 带左边界且要求长度 ≥16，否则 `task-` / `disk-` / `risk-` 会被误判导致永远导不出包。
  - **只写状态不写值**：密钥只出现 `llm_key_state()` 的三态；`crypto.seal_state()` 的
    `error` 详情刻意不带（DPAPI 异常信息可能含密文片段）。
  - **修掉一个自身缺陷**：初版拒绝生成时把命中的**密钥样本**写进了日志，
    等于把密钥从一个地方抄到另一个地方；现只记录「哪个文件命中哪类模式」，绝不回显值。
  - 不含数据库文件（只记录路径与体积）；启动器按钮等第 26/35 项编译 exe 时再加。

- **筹码体系 · SCR90 周级三档**：本机用**本地日线**给全市场算筹码分布，按 SCR90 升序
  每期取前 100，**按周**做三档分析（新增原生表格页签）。
  看的是**周级变化**而不是静态榜单：连续 5 周都还在前 100 里的有多少（磨主峰）、
  本周离开的是哪些、以及是**上涨离开**（启动型）还是**下跌离开**（破位）。
  三档沿用 `chip_service` 的命名与阈值语义（第一档全勤 / 第三档启动型离榜 / 第二档破位离榜），
  差别只在数据源：那边导入外部 xls，这里本地自算。
  离榜用**严格口径**：只看「**上一期在榜、本期才走**」。原 `chip_service` 是
  「曾入选但最新一期不在榜」，会把两三周前就走了的票一直留在榜里、越攒越多，
  淹没真正「本周离开」的那几只，故改为只统计本期新增的离榜。
  - 后端新增 `chip_rank_service.py` + `chip_rank_routes.py`（挂 `/api/chip/rank`）：
    `GET /status`（进度）/ `GET ?limit=`（本周榜）/ `POST /refresh`（触发计算）。
    「周」沿用 `chip_service.expected_weeks` 的口径（含「周五 15:00 收盘才算本周」），
    结果落 `<data>/chip/processed/scr90_rank_YYYYMMDD.json`，当周命中、跨周重算。
  - 计算走 `chip_formulas.compute_matrix(offline=True)`：为绕开两个隐藏联网点
    （锁仓比例走 akshare、缺流通股本走腾讯行情现采），批量**不联网**——几千只逐一打到
    外部接口会被拖垮并触发限流。`offline` 是**按次传参**而非全局开关，
    后台跑榜时交互式单票请求仍能拿到完整的锁仓修正。
    代价：榜单的 SCR90 **未做锁仓修正**，结果里 `lockup=false` 如实标注。
  - `chip_formulas` 的 `load_input` / `compute_matrix` 相应新增 `offline` 参数
    （ARCHITECTURE.md §2 已记录）。
  - 性能：6 线程约 0.25 s/只（200 只实测），全市场 5585 只约 **24 分钟**，
    故做成后台线程 + 进度轮询 + 落盘缓存，页面按钮不阻塞。
  - 前端新增 `launcher/ChipRankPage.cs`（原生表格页签，已加进 `build_exe.bat`）：
    列 = 排名 / 代码 / 名称 / SCR90 / 收盘 / 峰位价 / 平均成本 / 获利比例 / 数据日期；
    名称复用 strategies 里「一次拉全市场」的 24h 缓存（拿不到显示「—」，不影响榜本身）。

- **策略：筹码集中度90 · 升序选股**（新增 `strategies/scr90.py`）：每 N 个交易日在池内
  按 SCR90 升序排名，取最集中的前 K 只持有，跌出榜单即卖出。
  参数：持仓数量 / 调仓间隔 / 筹码窗口 / 价格分箱 / 建仓系数。
  - **能回测的关键**：筹码矩阵是**因果**的（第 i 帧只由前 i 天推出），一次算完某只票
    就得到整段 SCR90 序列，可逐日做横截面排序，不存在未来函数；取数区间在 start 之前
    再往前多取约 1.5×window 个自然日养状态，这些帧不参与选股。
  - 与 `/api/chip/rank` 周榜同口径：批量走 `offline=True`（不联网），故**未做锁仓修正**。
  - 已通过策略注册中心 LOAD 五步校验（导入 / 唯一性 / 元数据 / 签名 / 冒烟），
    「大佬策略实验室」的下拉会自动出现，无需改前端。实测 12 只 / 半年 0.4s 出 25 条信号。

- **后端启动日志不再把 uvicorn 的启动横幅标成 `[err]`**：新增
  `backend_fastapi/uvicorn_logging.json`，经 `--log-config` 传给 uvicorn，把默认日志器的
  输出流从 stderr 改成 stdout（访问日志本来就在 stdout）。启动器按**输出流**打标签，
  而 uvicorn 默认把启动横幅写 stderr，于是每次启动都显示 `[err] INFO: ...` 像报错。
  ⚠️ 该 JSON **必须纯 ASCII 无 BOM**：uvicorn 用 `json.load(file)` 读它且**不指定编码**，
  在中文 Windows 上按 GBK 解码，含中文会直接让后端启动崩溃（实测踩到）。
  真正的告警 / 异常仍写 stderr、仍带 `[err]`——那是对的。
  启动器、`run_backend.bat`、`start_backend.bat` 三处均已接上，且都做了文件存在性判断
  （文件缺失则退回 uvicorn 默认配置，不会因此启动失败）。

- **K线周期选项：日线 / 周线 / 月线**（工具栏新增「周期」三按钮）。
  - 日线是**唯一落库口径**，周 / 月由新增的 `periods.py` **读取时现算**（不另存一份，
    与「不存 qfq_factor」同理）：按自然周 / 自然月合样，日期取组内最后一个交易日，
    open 取首、close 取末、high/low 取极值，volume/amount/turnover 取**合计**，
    涨跌幅 / 振幅按聚合后 OHLC 现算；必须在**复权之后**再合样。
  - **新增 `kline_service.py`：全项目唯一的「取数 + 周期合样」出口**。
    此前 `resample_bars` 在个股历史 / 指标 / 筹码三处各调一遍，等于「同一根 K 线定义了三遍」，
    任一处改规则就会出现「蜡烛是周线、指标按日线算」这类**看着正常实则错位**的问题。
    合并后三处共用同一序列（实测日 / 周 / 月下"指标序列 == K线序列"均为 True，
    日换手率合计 == 周换手率合计），且只合样一次并缓存。
    分层单向无环：`history / indicators.data / chip_formulas → kline_service → price_store / periods`。
    **不落盘**：周 / 月 K 是派生口径，落盘就要处理失效与陈旧，与项目「只存不可变数据」相悖。
  - `strategies/core/data.py` 同步改为经 `kline_service` 取数（此前绕道 `indicators.data`，
    让策略为了拿行情而依赖"指标"包，分层不对）；对外仍只给 OHLCV 五列、仍以 2 根为最小可用，
    与旧路径逐值对拍一致。**回测固定日线**并写明原因：`stats.py` 的年化 / 夏普按 `252`
    交易日/年折算，换周期会静默算错，故不开放 period（ARCHITECTURE 已记录这一约束）。
  - **指标与筹码同步换周期**：`GET /api/history/stock/{code}?period=`、
    `POST /api/indicators/batch`（body 加 `period`）、`GET /api/chip/dist?period=`。
    周线蜡烛配周线 MA（MA5 = 5 周，实测日 11.37 / 周 11.49 / 月 10.92），
    周换手率 2.69% ≈ 日换手率 0.53% × 5，口径自洽。图例同步显示 日K / 周K / 月K。
  - 「范围」从**固定根数**改为按周期换算（近1年：日 250 / 周 52 / 月 12），
    否则周线下点「近1年」会画出 5 年，标签是骗人的；滚轮缩放时范围按钮取消高亮。
  - 渲染完 K 线后按当前周期重载指标，顺带修掉「换股后指标残留上一只票」。
  - 已知取舍：入池 / 出池标记按精确日期匹配，周 / 月下只在标记日恰为该周期最后一天时显示。

- **筹码分布（筹码峰）**：个股页 K 线**右侧新增一个窗口**，横轴筹码占比、纵轴价格，
  与 K 线主图共用价格轴（同一 lo/hi 映射到同一纵向区间），并给出平均成本 / 获利比例 /
  峰位价 / 集中度 90。
  - 算法在新增的 `chip_dist_service.py`：**换手率衰减 + 三角形分布**（峰值取当日均价），
    `k=换手率×衰减系数×锁仓系数`，存量 `×=(1-k)`、新增按三角形分布的 CDF 差值精确落到各价格箱。
    接口 `GET /api/chip/dist`（`chip_dist_routes.py`，已挂到 `main.py`）。
  - **不进指标体系**：指标框架输出「与 K 线同 date 的序列」，筹码分布是「按价位的直方图」，
    两者结构不通用，故独立取数、独立渲染，前端按 `panel` 路由的指标面板不受影响。
  - **新增流通股本数据源**（`share_service.py`，腾讯行情市值 ÷ 现价反推）并落库
    `price_store.share_capital`（按生效日存序列，读时前向填充、不足则回退最近已知值）：
    本地通达信日线没有股本，换手率（= 成交量 ÷ 流通股本）算不出来，而衰减完全由它驱动。
    `indicators/data.py` 相应扩展 `get_float_shares` / `get_turnover` / `get_vwap`。
  - **锁仓修正**：`k = 换手率 × 衰减系数 × 锁仓系数`，锁仓系数由前十大流通股东
    「占流通股比例 > 5%」自动算得（见上方「变更」）；无数据时回退 1.0，
    结果带 `lockup_applied` 与 `lockup_ratio / lockup_factor`，界面标注「已/未做锁仓修正」。
  - **光标跟随**：光标在 K 线上左右移动，窗口切到那一天的分布（标题右侧显示该日日期，
    获利 / 套牢按**当日**收盘价着色）。做法是后端**一次算完窗口内每个交易日的快照**
    （`frames.dates/pct/stats` 一一对应，与 `bins` 共用价格轴），前端按日期本地切片，
    光标移动不再发请求。并加 **warmup**：迭代区间在窗口之前再取等长的一段把筹码状态养熟
    （否则窗口首日只累积了一天，光标移到最左会退化成一根尖刺——实测首帧 90% 集中度
    0.009、获利比例 0.88%，加预热后为 0.09 / 38%）。
  - 窗口随个股打开 / 区间切换 / 复权切换重新计算，滚轮缩放**防抖 400ms** 后重算；
    加载失败只影响该窗口，不拖累 K 线。

- **K 线键盘操作**：`↑↓` 缩放（上=放大 / 下=缩小，与滚轮同一步进与同一实现）、
  `←→` 移动光标（每次一根，并显示该根 OHLC 浮窗）。
  - 光标走到可视区**边缘会自动平移窗口**（露出更早 / 更新的 K 线），与行情软件一致；
    缩放后光标越界会自动收回。右侧筹码窗口随光标同步回溯。
  - 复用 `OnPreviewKeyDown` 声明方向键为输入键，避免被外层容器当「移动焦点」吞掉；
    切到 K线 页、点过范围 / 复权按钮后都把焦点还给图表，键盘操作不被打断。
  - 工具栏「范围」行末尾加了 `↑↓ 缩放 · ←→ 移动光标` 提示。

- **K线页精简、图表加高**：移除「个股概况（在榜统计 KPI）」分组（连同 `StockRenderStats`
  与其调用），顶部只保留指标勾选与筹码公式下拉；row1 是 `Percent 100`，
  省下的高度**全部**归 K 线。在榜明细仍可在「记录 · 消息」页的入池出池表查看。
  - 顺带修掉一个被概况分组"遮住"的布局缺陷：K线页顶部那个 `Stack()` 的列宽是
    `Percent 100`，在 `AutoSize` 表里会绕成「列宽 ← 表宽 ← 子项首选宽」的循环，
    指标勾选行（`WrapContents` 的 FlowLayoutPanel）被用 ~98px 测量 → 8 个控件各占一行
    → 首选高度 208px，而 `AutoSize` 行取的正是它，于是 K 线上方空出一大块。
    以前有概况分组的高首选宽度顶着才没暴露。修法：把该列宽改成 `Absolute`
    （测量有确定宽度），实测 520~1400 窗口宽度下**空余均为 0** 且不横向溢出，
    K 线由 293px → 465px。诊断用离屏 `PerformLayout` 打各控件几何，定位后已删除临时程序。
  - 同一原因导致的另一处不一致：`SetData()` 不重置可见根数，加载新股票后"范围按钮高亮"
    与图表实际根数可能对不上（筹码帧窗口也会跟着对不上光标），现在加载后补 `SetRange(_stockRange)` 同步。

- **筹码峰改为「公式」形式载入**（新增 `chip_formulas/`，与 `strategies/` 同构）：
  一个文件一个公式、**文件名即 id**、包加载时自动扫描 + 5 步校验（导入 / 唯一性 /
  元数据 / 签名 / 冒烟），未通过者直接剔出注册表——既不出现在清单也不可被计算，
  运行期不做冗余兜底。现有算法落为默认公式 `tri_decay.py`，结果与原实现完全一致。
  - 公式契约：`(ctx) -> (交易日数, 分箱数)` 的**相对**筹码量矩阵（core 按行归一化到 100%），
    逐日留档以支持光标回溯；价格轴 / 预热由 core 统一负责，公式不碰取数与 bin。
  - 新增 `core/spread.py` 提供 `triangle_cdf` / `uniform_cdf` 摊布原语，供后续公式复用；
    `core/data.py` 是包内唯一取数入口。
  - 接口：`GET /api/chip/dist/formulas`（清单 + 默认 id）、`GET /api/chip/dist?formula=&params=`；
    前端新增公式下拉（≥2 个公式才显示），新增公式无需改前端。

- **筹码峰的延伸量拆成独立指标文件**（`indicators/` 下）：凡是「按日期的序列」就进指标体系，
  非序列的中间量（分布矩阵 / 价格轴 / 流通股本）留在公式包。
  - `chip_cost.py`（panel=main，平均成本 + 峰位价，与价格同量纲故叠加主图）、
    `chip_profit.py`（panel=lower，获利比例%，以**当日**收盘为界避免未来信息）、
    `chip_scr.py`（panel=lower，集中度 90/70）、
    `turnover.py`（panel=**none**，换手率%：能枚举、能算、不显示，供导出 / 内部复用）。
  - 经 `indicators/data.py` 的 `get_chip_frames()` 复用公式包算出的矩阵（带缓存，
    同一票叠加多个筹码指标只算一次）；与公式直算对拍一致（获利比例 92.5197 == 92.5197）。
  - `df.attrs["code"]` 由 `compute()` 挂上，指标需按代码再取数时经 `data.code_of(df)` 取；
    依赖单向：`chip_formulas.core.data` → `indicators.data`，反向只在 `data.py` /
    `registry.py` **函数内延迟 import**，避免模块级循环。

- **数据可信原则写入注释与文档**（`docs/database.md` 第八节 + 相关模块 docstring）：
  确立「**丢数据可重拉，错误数据不可接受；可用性可以让步，正确性不能让步**」为第一原则，
  并派生四条：不展示可疑数据、不静默丢弃数据、可信优先于完整、其余库只报告。
  - 新增 **8.0 可信原则**与**分层防护表**：日K 有按股内容指纹；池快照 / 消息面 / 复权因子
    只有 `_meta` 结构级保护（300 秒容差内无感，且定位不到具体记录）。
    **并点明最大遗留风险**：`pool_members.import_price` 是唯一不可再生的数据
    （数据源没有「那天的选股结果」），却恰好属于无内容 fingerprint 的那一类——
    一旦被改，既发现不了也补不回来。
  - 修正多处**过时 / 错误**描述：容差 `120 → 300` 秒；时间校验**不含 `-shm`** 且
    **必须早于打开库**（否则必然误报，见 8.2）；`stock_detail` 的行为由
    「拒绝返回 + 提示重新抓取」改为**自动全量重抓并整体替换**；
    `_digests` 补上 `version` 列与「参与字段覆盖**全部**行情列」的说明。
  - 补记**「增量写入洗白篡改」**这一踩过的坑、指纹版本号为何必需、
    重抓冷却（60 秒）、**8.8 单实例锁**，以及「整体替换」的刻意取舍
    （数据源返回不全时会删除未覆盖的历史数据——按第一原则，可信优先于完整）。
  - 修正编号重复：末尾的「能力边界」由 8.5 改为 **8.9**。
  - `price_store.py` / `integrity.py` 的模块 docstring 同步写入该原则。

- **代码审核后的加固（数据可信优先于数据完整）**：对整批未提交改动做了一轮审核，按结论修复三处。
  - **`.env` 改为原子写**（新增 `envfile.py`）：原先 `seal_llm_key` 与 `crypto` 写密钥都直接用
    `write_text`（打开即截断），写入中途失败会**损坏整个 `.env`**——那里还有 `LLM_BASE_URL`、
    `DATA_DIR`、`DATA_SECRET_SEALED`，配置全丢比单个密钥丢失严重得多（密钥丢了指纹全失效，
    全库都要重拉）。现统一为「先备份 `.env.bak` + 写临时文件 + `os.replace` 原子替换」。
  - **自动重抓加冷却**（`history_service.REFETCH_COOLDOWN_SECONDS = 60`）：重抓要打数据源
    （东财不可用时还会降级腾讯，一次几秒），若不冷却，反复刷新或批量导入会把请求放大成几百次。
    `force=True`（用户点「重新抓取」）跳过冷却立即执行；冷却期内仍如实报告原因、库中数据保留。
  - **`instance_lock` 锁区偏移 `1024 → 65536`**：实测不同读取方式行为不一致
    （Python `read_text` 能读，按块读取的工具会撞上锁区报错），留足余量让占用者信息稳定可读。
  - **刻意保留项**：`overwrite_bars` 在数据源只返回部分年份时仍**整体替换**
    （实测会删除未被覆盖的历史数据，见审核结论）。取舍是**数据可信优先于数据完整**——
    宁可整体重拉，也不保留来源存疑的数据。

- **单实例锁：同一数据目录只允许拉起一个后端**：新增 `instance_lock.py`，
  在 `main.py` **任何「写数据目录」的动作之前**取排他文件锁（`<数据目录>/instance.lock`），
  取不到则打印中文说明并以**非 0 退出码**结束（`[fatal] 启动被拒绝：程序已在运行…`）。
  - **为什么必须早于初始化**：第二个进程若已开始迁移、建表、刷新指纹，就会与第一个进程
    互相覆盖指纹与签名——属「静默损坏」，事后无法分辨谁是对的，必须在入口拦住。
  - **用操作系统锁，而不是「PID 文件 + 判断进程是否存在」**：进程退出（含崩溃、被强杀）时
    锁由操作系统释放，不会留下陈旧 PID 造成「没人运行却启动不起来」。实测强杀持有者后
    可立即获取；反之持锁期间第二个实例被拒绝并报出占用者 `PID xxx 启动于 …`。
  - **占用者信息可读**：锁区刻意放在内容区**之后**（Windows 文件锁是强制锁，会阻止其他进程
    读写被锁区间），因此后来者仍能读到是谁占着。
  - 新增 `test_instance_lock.py`（4 个用例：跨进程拒绝、强杀后自动释放、同进程幂等、占用者可读）。

- **可信链路强化：指纹覆盖全部字段 + 检测到不可信直接重拉 + 密钥不留明文**：
  在既有「按股指纹 + 读时拒绝」基础上补齐三处薄弱点。
  - **指纹字段从 6 个价格列扩到全部行情列**（`DIGEST_VERSION = 2`）：原先只算
    `trade_date/open/high/low/close/volume`，因此改 `amount`（成交额）、`turnover`（换手率）、
    `amplitude`、`change_pct`、`change_amount` 或 `source`（数据来源）**都不会被发现**。
    现覆盖全部行情字段（仅排除 `code` 查询键与 `fetched_at` 采集时间戳）。
    配套引入**指纹版本号**：字段集合一变，新旧摘要无法比对，会把正常数据整体误判成「被篡改」；
    `_digests` 增 `version` 列，启动时 `ensure_digests()` 自动整体升级（实测重算 15 只）。
  - **检测到不可信后直接重新抓取**（不再只是拒绝 + 提示）：`price_service.refetch_bars()`
    从库中**既有最早日期**开始全量重抓，并由 `price_store.overwrite_bars()` **整体替换**
    （写入后删除不在新日期集合内的旧行）。关键点：原 `sync_bars` 是**增量**的
    （只从最新日期往前重叠 14 天），**碰不到更早的历史行**，所以历史区间被改动时永远修不好——
    这正是原 `POST /api/system/rebuild` 失效的原因，现一并改为全量。
    **先抓取、后写入**：数据源失败时抛错并保留库中原数据，不造成丢失。
  - **密钥不留明文**：DPAPI 原语抽为独立模块 `dpapi.py`（避免 `config` 与 `crypto` 循环导入），
    `LLM_API_KEY` 支持以 `LLM_API_KEY_SEALED` 密封存放（读取时**密封优先、明文回退**）；
    新增 `GET /api/system/llm-key` 查看状态与 `POST /api/system/llm-key/seal` 执行密封。
    **刻意不自动改写 `.env`**：密封值绑定本机，换机器后解不开需重填，故由使用者显式触发。
    **行情数据本身保持明文**（不做全库加密）。
  - **修复完整性校验的另一处同源误报**：此前已排除 `-shm`、只比较主库与 `-wal`，
    但实测**打开 WAL 库（哪怕纯读查询）也会创建 `-wal`**，其 mtime 就是「此刻」；
    而 `check_library` 恰好先连接后取值，于是只要库有年龄就必然报「文件修改时间晚于程序记录」。
    现将取时间提前到**打开库之前**，实测告警消失（`ok=True`，此前稳定报 9~10 分钟偏差）。
  - **实测闭环**：真实篡改 `600519` 一条 close → 请求个股详情 → 自动重拉修复
    （`before=486 after=494 来源=腾讯证券`）→ 修复后读数正确；重抓失败时 `bars=0` 且库中数据完好。
  - **顺带修掉一条历史脏数据**：该股 `2026-01-05` 的 close 此前被写成 `99999.0`
    （早期人工测试残留），一直未被发现，本次由自动重拉修正为真实值 `1426.0`。
  - **修复「增量写入洗白篡改」漏洞**（实测发现，此前会绕过整条防线）：`upsert_bars` 写入后会
    **重算整只股票**的指纹，而增量写入只覆盖「有数据的那几天」——于是
    「改历史行 + 等一次日常同步」就会把**本次没覆盖到的历史改动**一并纳入新基线，
    篡改从此**永久隐身**。现改为**写入前先判定旧指纹，已损坏则不重算**
    （保留旧指纹使问题继续暴露，读取仍报「行数 / 内容不一致」→ 继续触发全量重拉）。
    实测：正常增量同步照常通过、篡改后同步仍被拒、重拉后恢复；已补 2 个回归测试。
  - **加密边界（现状）**：`_meta.hmac` 与 `_digests.checksum` 为 HMAC-SHA256 摘要（不可逆，非明文）；
    日志文件经检查**不含密钥明文**；`DATA_SECRET` 已由 DPAPI 密封。

- **数据目录可配置（与代码分离 + 旧数据自动迁移）**：所有运行期数据集中到一个数据根目录，
  **默认是「程序上一级的 `stockanaly-data`」**，即与仓库并列：

  ```text
  <上一级>/
  ├── stockanaly-main/     ← 程序
  └── stockanaly-data/     ← 默认数据目录
  ```

  做到了数据与代码分离，同时跟随程序自身位置（换机器、整体移动都不受影响），也不依赖盘符；
  需要放到别处时用 `.env` 的 `DATA_DIR` 或环境变量 `STOCK_DATA_DIR` 指定，
  **首页「数据管理」中可查看与修改**。
  - 目录结构：`stock_history.db`（池快照 / 日K / 因子 / 除权 / 消息 / 任务）、`mentor_lab.db`、
    `chip/`（`raw/` 原始导出文件、`processed/` 计算结果、`meta.json`）。
  - **解析顺序**：`STOCK_DATA_DIR` > `.env` 的 `DATA_DIR` > 默认（程序上一级的 `stockanaly-data`）。
    默认值取自程序自身位置，因此不依赖盘符与当前工作目录。
  - **旧数据的自动迁移**：启动时若当前目录缺少数据而项目内旧位置有，则**复制**过去（含 SQLite 的
    `-wal` / `-shm` 附属文件，以及整个 `chip_data/`），**只复制、不删除源文件**，
    避免出现「数据看起来丢了」的情况。
  - 新增 `storage.py`（路径解析、迁移、用量统计）与 `system_routes.py`
    （`GET /api/system/storage` 查询、`POST /api/system/storage` 修改——只写 `.env`，重启后生效，
    并校验目标目录可写）；`.gitignore` 相应收敛为通用规则。
  - `chip_service` 的 `chip_data/` 同步并入数据根目录下的 `chip/`。

- **可信链路：按股指纹 + 读时拒绝 + 密钥绑定本机**：在「错误数据不可接受」的原则下，
  把防线从「能发现库被改过」推进到「**能定位到哪只股票、且拒绝把可疑数据交出去**」。
  - **按股指纹**（`_digests`，每个日K分片库一张，每股一行）：记录行数、日期范围与
    全部原始值的确定性 HMAC。**写入时只重算受影响的那几只**（毫秒级），
    `ensure_digests()` 为既有数据补算一次。
  - **读时拒绝**：`list_bars` / `load_bars` 默认先校验指纹，不一致抛 `UntrustedDataError`，
    **不把可疑数据交给上层计算**（后续已升级为「检测到即自动全量重拉」，见上方条目）。
  - **深校验** `GET /api/system/integrity/deep`：逐股重算指纹，输出不可信清单（可指定单只）。
  - **重新抓取恢复** `POST /api/system/rebuild`：用数据源真实数据覆盖并刷新指纹，
    是「恢复可信」的正规途径；与 `resign`（接受现状）语义明确区分。
    **注**：该接口起初调用的是增量 `sync_bars`，**修不了历史区间**，现已改为全量重抓（见上方条目）。
  - **密钥绑定本机**：改用 Windows DPAPI 密封（`DATA_SECRET_SEALED`），密文只能被
    本机 + 当前用户解开，拷到其他机器即失效。启动时自动把明文密钥改为密封；
    **按设计不提供恢复码**（丢数据重拉即可）。
  - **实测闭环**：改一条 K 线 → 读取被拒（`bars=0 untrusted=True`）→ 深校验定位到
    `600519/bars_2026` → `rebuild` 重抓 → 恢复 `ok`。
  - **修复一个会自伤的缺陷**：`db.connect()` 原先每次都执行 `PRAGMA journal_mode=WAL`，
    而库已是 WAL 时该 PRAGMA 仍会改写文件头（改时间但不算 DML），
    导致**每次启动都误报「被外部改动」**。现改为「只在需要时切换」，容差放宽到 300 秒。
  - 新增 5 个测试：指纹放行正常读取、篡改后拒绝返回、深校验定位、DPAPI 密封往返、
    密钥写入不留明文。

- **数据可信性加固（正确性优先于可用性）**：确立「**丢数据可重拉，错误数据不可接受**」的原则。
  - **修复采集层仍拉三口径**：存储结构早已收敛为只存原始价，但采集仍同步 qfq / hfq / raw 三套，
    导致库里白占约 2/3 空间（与"省 2/3"的目标相悖）。现 `SYNC_ADJUSTS` 只保留 `raw`，
    并新增 `price_store.drop_redundant_adjusts()` 清理已有冗余：实测三个分片 0.692 MB → 0.352 MB，
    删除 1942 行；复权价改由 `hfq_factor` 现算，读数验证 `qfq` 末端恰等于 `raw`（符合前复权定义）。
  - **入库前质量校验**（`price_service.validate_bars`）：对每根 K 线检查 OHLC 是否齐全、
    价格是否为正、最高价是否低于最低价、开收盘是否超出当日区间——**不合格的行拒绝入库**并给出原因。
    宁可该股当日缺数据（可重拉），也不让不可信数据进入后续计算。
    刻意只做**绝对可靠**的日内关系校验，跨日跳变易与除权混淆，不在入库处拦截。
  - **修复完整性校验的误报缺陷**：原先把 SQLite 的 `-shm` 文件也算进"最后修改时间"，
    而 `-shm` 只是共享内存索引、**任何一次打开库（哪怕纯读）都会更新它**，造成误报。
    现只比较主库与 `-wal`。
    **注**：`-wal` 其实有同样性质——打开库即被创建（实测），因此当时并未真正修好，
    残留问题已在后续条目中进一步修复。
  - **`VACUUM` 后同步记录时间**：`VACUUM` 会刷新文件时间但不产生 DML，
    原先会导致记录时间不更新而误报；`db.connect()` 新增 `force_touch` 参数用于这类操作。
  - 新增 `POST /api/system/integrity/resign`：把当前状态**重记为可信基线**，
    并明确标注「这会接受当前数据状态，仅当清楚变动来源时使用」。
  - 新增 `test_validate_bars_rejects_bad_rows`（入库质量校验）。

- **数据完整性保护（入库格式版本化 + HMAC 防篡改）**：
  新增 `_meta` 表记录「结构版本 / 程序最后写入时间」并对内容做 HMAC 签名，
  可发现有人绕过程序直接用数据库工具改数据。
  - **入库格式定版**：`db.SCHEMA_VERSION` 与代码同步递增并写入每个库的 `_meta`；
    启动时比对，不一致即提示需要迁移。
  - **零侵入的写入记录**：更新发生在 `db.connect()` 的事务提交出口——
    任何写事务（`total_changes > 0`）提交前自动刷新元信息，**各 store 无需关心**。
  - **三层检查**（`integrity.check_library`，全程只读）：
    ① `_meta` 签名是否匹配（能发现只改值不改签名）；② 库文件（含 WAL/SHM）的 mtime
    是否明显晚于 `last_write_at`（能发现**程序之外**的写入，容差 120 秒以免误报）；
    ③ 结构版本与期望表是否齐全。
  - **实测检出效果**：直接改数据并推后文件时间 → `tampered`（提示相差 120 分钟）；
    只改 `_meta` 值 → `tampered`（签名不匹配）；恢复后 → `ok`。
  - **密钥**：首次运行自动生成 256 位随机密钥写入 `backend_fastapi/.env`（不进版本库），
    可用 `DATA_SECRET` 环境变量覆盖。`ensure_signed()` 为既有数据补一次签名。
  - **接口**：`/health` 增加 `integrity` 字段（启动校验一次并缓存）；
    新增 `GET /api/system/integrity` 可随时重新校验。
  - **原则：只报告、不自动删除**——数据不该由程序在用户不知情时丢弃，
    「删库重拉」由使用者决定。
  - 新增 `test_integrity.py`（6 个用例：正常通过、签名篡改、外部写入、缺表、不误报、只读性）。

- **行情存储分片化 + 单库调优（为 5000 只 × 10 年规模做基础）**：
  实测单条日K含索引约 203 字节，据此外推 5000 只 × 10 年：三口径需 **7.4 GB**，
  而只存一份原始价只要 **2.5 GB**——**三分之二的体积是自己多存出来的**。
  因此把基础结构一次建对，避免数据长到千万行后再停机迁移：
  - **日K 按年分片**：`bars/bars_YYYY.db`，单文件约 250 MB/年（5000 只），
    便于备份、归档与老年份只读；跨年查询由 `price_store` 按年份逐库读取后合并排序。
  - **复权因子与除权明细独立库**：`bars/factors.db`（全量仅几十 KB）。
  - **只存一份原始价**：删除 qfq / hfq 冗余存储，复权价一律由 `hfq_factor` 现算，
    存储从 7.4 GB 降到 2.5 GB。
  - **单库调优**：行情表改用 `WITHOUT ROWID`（主键即聚簇数据，省一份 rowid 索引，
    约省 20~30% 空间且读更快）；连接启用 `mmap_size=256MB`、`cache_size=64MB`、
    `synchronous=NORMAL`（WAL 下依然安全）。
  - **一次性迁移**（`price_store.migrate_legacy_shards()`）：把旧主库单表里的
    **`adjust='raw'`** 按年拆入分片、因子与除权搬到 `factors.db`；
    老数据只有 qfq（以当时「最新日」为基准烘焙而出，无法还原真实成交价）一律丢弃，
    由访问时自动重新同步补齐。
  - **旧表清理**（`price_store.drop_legacy_tables()`）：迁移验证无误后删除主库中的
    `daily_bars` / `adjust_factors` / `dividends` 三张旧表并 `VACUUM` 回收空间。
    带安全校验——分片库为空或没有日K数据时拒绝执行，避免误删唯一副本。
    实测主库 **5.23 MB → 0.44 MB**（回收 4.80 MB），总占用降至 **1.24 MB**。
  - 迁移完成后清理了历史副本（迁移前备份、D 盘旧目录、项目内 `backend_fastapi/data`
    与 `chip_data`），共释放约 15.8 MB。行情均可按需重新抓取，无需长期保留副本；
    `.gitignore` 中的旧路径规则保留作为兜底。
  - 测试新增 `test_sharded_by_year`（分片写入与跨年合并查询）与
    `test_factors_live_in_separate_db`（因子独立库）。

- **股价模块独立拆分（`price_store` / `price_service` / `db`）**：
  原先行情与「股票池历史 + 消息面」混在 `history_service` / `history_store` 里，职责过载且难以复用。
  现按「存储 / 采集 / 编排」三层拆开：
  - **`price_store.py`** —— 行情存储与**复权计算**：表结构、读写、`load_bars(code, adjust, as_of)`。
    **纯数据模块，不发起任何网络请求**，因此页面、估值、回测都可直接依赖；
  - **`price_service.py`** —— 行情采集：日 K 三口径、复权因子、除权明细的拉取与数据源降级；
  - **`db.py`** —— 共享 SQLite 基础设施（连接、库路径、建表调度、幂等加列），
    避免行情与股票池两个存储模块各自重复一份连接逻辑；
  - `history_service` / `history_store` 相应瘦身，只保留**股票池快照、消息面与后台任务编排**。
  - **表结构与数据零迁移**：表名、主键、库文件均不变，仅代码归属调整；`db.init_db()` 统一建表。
  - 顺带修复：`load_bars` 的复权换算改为**指针单次遍历**（O(bars + factors)），
    避免回测批量读取时逐日重复扫描因子表。
  - 新增 `test_price_store.py`（5 个用例，覆盖中英文列兼容、读写、
    **复权计算与滚动复权**、缺因子退化、不复权直返）。

- **复权因子与除权除息明细独立落盘（「原始价 + 因子」方案 · 阶段 1）**：
  新增 `adjust_factors`（复权因子）与 `dividends`（分红送转明细）两张表，`daily_bars` 幂等补一列 `source`。
  **现有表结构与数据均无需迁移**（`daily_bars` 主键本就含 `adjust`，原始价直接以 `adjust='raw'` 存放）。
  - **只存 `hfq_factor`，不存 `qfq_factor`**：前者以「上市首日」为基准、历史值不随新的除权变化；
    后者以「最新日」为基准、每天都在变，入库等于又引入会变的数据。前复权价读取时现算：
    `raw(t) × hfq_factor(t) ÷ hfq_factor(基准日)`，基准日可取「回测起点」，从而**避免把未来信息烘焙进历史**。
  - **对拍校验通过**：600519 实测 `raw × hfq_factor` 与数据源 hfq 价格的**最大偏差 0.0000%**（浮点误差级），
    口径确认无误；另实测 `stock_zh_a_daily` 默认返回不复权价、`hfq_factor` 单调递增。
  - **跨源一致性**：腾讯与新浪的**不复权原始价完全一致**（4 只股票 × 13 个交易日，差异 0.0000%），
    因此原始价可跨源混用；但**复权价必须同源**（已实测腾讯的 qfq/hfq 收益率并不相等）。
  - 采集策略：复权因子与除权明细只在**首次**采集，已有数据则跳过（`sync_reference`），
    避免每次导入股票池为每只股票多发两次请求；需要补救时用 `force=True`。

- **日 K 三口径落盘（为策略回测做准备）**：`history_service` 一次同步 **qfq / hfq / 不复权（raw）** 三种口径，
  同表并存（`daily_bars` 主键含 `adjust`），各口径独立增量补齐，单口径失败不影响其余口径。
  - 动机：原实现只存前复权。而**前复权以最新日为基准，每发生一次除权就会重写整段历史**，
    导致同一段历史在不同时间回测得到不同结果、无法复现；
    **后复权（hfq）以上市首日为基准，历史数据不随新的除权变化**，因此策略回测应固定使用 hfq。
  - 不复权（raw）用于准确还原当时的成交价与持仓成本（hfq 数值失真，不宜直接展示给用户）。
  - 实测（600519，2024-09-19 ~ 2026-09-18，腾讯源）：三口径各 486 条；
    `qfq` 末日价恰等于 `raw` 末日价（符合"前复权以最新日为基准"的定义）。
  - ⚠️ **注意**：实测 **`qfq` 与 `hfq` 的全区间收益率并不相等**（+8.60% vs +6.74%），
    说明该数据源的两种复权算法并非只差一个常数因子。**回测应固定单一数据源并记录口径与来源，避免混用。**

- **股票池个股 K线与消息面**：每日导入快照同步至 SQLite，后台增量缓存前复权日 K；东方财富行情不可用时自动降级腾讯行情。点击股票可查看 K线、MA5/10/20/60、成交量、进出池标记、公告和新闻时间轴，既有浏览器历史会自动补录到后端。

- **股票估值计算（简化 DCF · 自动拉取参数）**：新增 `frontend/valuation.html` 与 `backend_fastapi/valuation_service.py`，
  从股票池页顶部「📈 股票估值计算」按钮打开；接口 `POST /api/stock/valuation`。
  - 方法口径对齐《股票估值_单文件模板.py》：前 5 年净利润贴现 + 永续增长（贴现率 10%、永续增长率 0）。
  - **三项参数全自动拉取**：股价（新浪行情）、总股本（腾讯行情总市值 ÷ 股价 反推）、
    期初净利润按 **TTM 归母 → 年报扣非 → 年报归母** 三级兜底（东财财务摘要，TTM 由「最新累计 + 上年年报 − 上年同期累计」折算）。
    实测与模板样例一致：巨人网络股本 19.0056、TTM 归母 31.2177 分毫不差。
  - **机构预测净利润为可选项**：提供时按复合增长率推算，三档为乐观 ×1.5 / 中性 ×1 / 悲观固定 5%；
    未提供时按模板兜底 25% / 10% / 5%，不再要求必须填写。
  - 输入代码后自动显示股票名称与当前股价用于确认（新增轻量接口 `GET /api/stock/quote`，只拉行情、不拉财务数据）；
  - **修复「第二次计算数据不更新」**：自动拉取的股价 / 总股本 / 净利润会回填到参数输入框，
    下一次计算时被当作「用户手动输入」回传后端，覆盖新股票的自动拉取（表现为换了代码、名称变了但数据没变）；
    现给自动填入的值加 `data-auto` 标记——自动值不回传后端、换代码时清空，仅用户手改过的值才优先使用。
  - 输出每股价值、股价/价值（低估程度）、预测 N 年价与收益率，并标注各档增长率来源；
    页面含「① 输入参数（机构预测等为可展开选填项）→ ② 计算结果（三情景对比表）→ ③ 计算过程（按情景切换、逐步展示公式与中间值）」。

### 变更（估值计算改为原生内嵌页）

- **股票估值计算由网页改为启动器原生页面**：新增标签页「估值计算」，直接嵌在启动器窗口内，不再新开浏览器窗口；
  布局沿用启动器自有的 `Stack / Group / Row` 体系，随「主题」按钮切换浅色 / 深色（换肤已覆盖 `DataGridView` 与 KPI 卡片）。
- **代码拆分**：估值页独立为 `launcher/ValuationPage.cs`（`MainForm` 改为 `partial class` 的同一份类），
  复用主文件的页面组件与换肤逻辑，主文件 `StockPoolLauncher.cs` 减少约 660 行；`build_exe.bat` 已加入该文件。
- **删除 `frontend/valuation.html`**：原网页版估值页不再使用；页面入口改为启动器标签页，
  「分析工具」页的估值卡片「进入」按钮改为切到该标签页。
- 个股分析页 `stock-analysis.html` 的「打开完整计算过程 ↗」链接随之移除（原指向 `valuation.html?code=xxx`），
  改为页面内提示「完整计算过程见启动器「估值计算」标签页」；该页的估值结果本身仍直接调用 `POST /api/stock/valuation`，不受影响。

### 变更（盘面及板块分析改为原生内嵌页）

- **盘面及板块分析由网页改为启动器原生页面**：新增标签页「盘面及板块」，嵌在启动器窗口内，不再新开浏览器窗口；
  五块数据分区展示：① 外围环境 ② 大盘资金 ③ 板块β ④ 连板梯队 ⑤ 大面股，沿用 `Stack / Group / Row` 布局并跟随主题换肤。
- **数据获取**：并发拉取 `GET /api/market/{global,capital,sectors,limit-up,big-loss}` 五个接口，
  每块有独立状态与失败提示（任一块失败不影响其他块）；顶部可选交易日（勾选按所选日期取数，不勾选为实时）+ 刷新 / 实时按钮。
- **图表改为数据表**：网页里 echarts 画的行业 / 概念资金流 Top10、连板结构条形图，原生版改为同数值的表格展示
  （按净额 / 涨跌幅排序一致）；涨停明细、炸板 / 跌停表支持点击表头排序；涨红跌绿按单元格着色。
- **代码拆分**：盘面页独立为 `launcher/MarketPage.cs`（仍是 `MainForm` 的 `partial class`），
  复用估值页已有的 `VRequest`（`HttpWebRequest`，`Proxy=null` / UTF-8）与 JSON 取值辅助、`AddKpi` / `VKpiRow` 控件辅助；
  `build_exe.bat` 已加入该文件。
- **删除 `frontend/market-sector.html`**：入口改为启动器标签页，「分析工具」页的盘面卡片「进入」按钮改为切到该标签页；
  `README.md` 与 `backend_fastapi/README.md` 中对该页面的引用已同步更新。

## [v0.3.0] - 2026-09-11

### 新增

- **盘面及板块分析页面**：股票池页顶部「📊 盘面及板块分析」按钮打开 `frontend/market-sector.html`，
  含外围环境、大盘资金、板块β、连板梯队、大面股五大模块，数据缺失时按模块降级提示。
- **后端采集服务**：新增 `market_service.py` 与 `GET /api/market/global|capital|sectors|limit-up|big-loss`，
  数据源为新浪行情 / 同花顺 / 乐咕乐股 / 申万 / 东方财富等公开接口；单源失败自动降级并记录 `errors`，
  进程内 60–120 秒缓存，支持 `?force=1` 强制刷新。

### 修复

- **盘面页切换交易日后图表与数据丢失**：图表容器每次渲染都会重建，但 ECharts 实例被复用并绑定在已被移除的旧节点上，
  导致第二次渲染（改日期 / 刷新）图表永远空白；现校验 `inst.getDom() !== el` 时先 `dispose` 再重建。
- **切换交易日改为整页刷新**：选日期即重新加载五个模块（④⑤ 按所选交易日取数），
  刷新期间保留已有内容、失败只在顶部追加提示。日期框除 `change` 外同时监听 `input`，
  键盘改日期无需失焦也会触发刷新。
- **接口无超时导致页面长时间“加载中”**：前端单接口增加 45 秒超时，并显示 `加载中… n/5` 进度与未返回项；
  后端 `_ak()` 调用 akshare 增加 15 秒硬超时，超时按该数据源不可用降级，不再无限阻塞。

### 性能

- **② 大盘资金 20.8s → 6.0s**：成交额 / 涨跌家数 / 主力资金流三个独立数据源由串行改并行；
  同花顺降级链路（个股资金流 + 大单追踪）并行请求，5000+ 行累加改为列向量化，去掉 `iterrows` 开销。
- **③ 板块β 三源并行**（行业 / 概念 / 申万一级），实测 0.6s；④⑤ 分别 1.1s / 0.5s。

### 新增与修复（历史交易日）

- **①②③ 支持按所选交易日取历史数据**：
  - ① 外围环境：道琼斯 / 纳斯达克 / 纳斯达克100 / 费城半导体（新浪美股日线）、恒生指数（新浪港股指数日线）、
    纽约原油 / 黄金 / 白银 / 美铜（外盘期货日线）按该交易日收盘与涨跌幅展示；日经225、韩国综合指数暂无历史数据源。
  - ③ 板块β：申万一级行业（31 个）按该交易日收盘计算涨跌排行；行业 / 概念板块资金流仅提供实时值。
  - ② 大盘资金：**主力资金流已支持按交易日回溯**——东财 `stock_market_fund_flow` 一次返回约 120 个交易日历史，
    原实现只取 `iloc[-1]` 把这段序列浪费了，现按所选交易日取对应行（日期超出区间时回退最新一期并在 errors 中说明）；
    成交额 / 涨跌家数仍无可用历史数据源（东财相关接口失效，新浪/腾讯日线只有成交量不含成交额，乐咕仅提供当日快照），
    历史日期下这两项返回实时快照并在卡片上提示。
  - ② 的进程内缓存键补上日期（`capital_flow:{date|rt}`），避免查询历史交易日时命中实时缓存。
  - 历史数据不再变化，进程内缓存 6 小时；卡片状态标签会显示数据所属交易日。
- **修复 akshare 并发调用崩溃**：`py_mini_racer`（新浪、同花顺系接口依赖）并发初始化会触发
  `FATAL: partition_address_space` 直接杀掉后端进程；现按模块自动识别这类接口并串行化执行，其余接口保持并行。

### 新增（个股分析独立页面）

- **个股分析独立成页面**（`frontend/stock-analysis.html`）：原先只在 index.html 的「个股详情弹窗」里，
  现拆为独立页面，支持通过 URL 参数 `?code=600519` 直接打开与分享。页面内容：前复权日 K
  （含 MA5/10/20/60、成交量、入池/出池与公告/新闻标记点）、在榜统计卡、入池出池轨迹表、消息面时间轴；
  数据来自 `GET /api/history/stock/{code}`，名称与现价来自 `GET /api/stock/quote`。
- **SCR 选股页个股可点击跳转**：三档结果表格中的「代码 / 名称」改为链接，
  点击在新标签页打开该股的个股分析页（`stock-analysis.html?code=xxxxxx`）。
- **个股分析页底部新增「估值计算」区块**：展示三档情景的结果（增长率、每股价值、股价/价值、
  低估/合理/高估判断、预测 N 年价与收益率）与关键输入（现价、期初净利润、复合增速、贴现率）。
  数据**直接调用 `POST /api/stock/valuation`**（与估值页同一接口），本页不复制任何公式或口径说明；
  另提供「打开完整计算过程 ↗」跳转 `valuation.html?code=xxxxxx`。
- **估值页支持 URL 参数直达**：`valuation.html?code=600519` 会自动填入代码、查询名称并计算，
  便于从个股分析页等处直接跳转。
- **个股详情弹窗已从 index.html 彻底移除**：原 `#detailModal` 的 HTML（约 30 行）与详情专用脚本
  （K 线渲染 `renderStockKline`、消息渲染 `renderStockEvents`、历史加载 `loadStockHistory`、
  入池时间轴、状态变量等约 150 行）全部删除，相关 CSS 保留不影响其他弹窗。
  `openStockDetail()` 改为直接跳转独立页面，因此顶栏搜索、三个列表表格、变动分析的入池/出池列表、
  AI 弹窗的「进出池时间轴」共 6 处入口无需改动，行为统一为「新标签页打开个股分析」。

### 重构

- **业务接口全模块化 + 容错挂载**：
  - 盘面及板块分析 → `market_routes.py`（5 个接口）；大佬策略实验室 → `mentor_routes.py`（15 个接口）；
    个股调研与股票估值 → `stock_routes.py`（3 个接口）；LLM 调用抽为公共模块 `llm_client.py`。
    main.py 从约 600 行精简到约 100 行，只剩「应用创建 + 容错挂载 + /health」。
  - 统一分层：`*_routes.py` 只管 HTTP（路由、参数校验、缓存清理），`*_service.py` / `*_store.py`
    管数据采集与计算，`llm_client.py` 管模型调用；后续新增接口不必再改 main.py。
  - **容错挂载**：改用 `importlib` 逐个导入并捕获异常——**单个模块导入失败（依赖缺失、语法错误等）
    只让该模块的接口不可用，不影响主页与其他模块**；失败原因写入 `/health` 的 `route_errors`，
    `modules` 列出各模块可用性，`mentor_lab` / `market_board` 保留以兼容前端（mentor-lab.html）版本检测。
  - 已实测：临时移除 `market_routes.py` 后服务照常启动，`/health` 报 `market_board=false` 与
    `ModuleNotFoundError`，盘面接口 404，而筹码体系 / 大佬实验室 / 估值接口全部正常。
  - 接口路径与参数（`date` / `force` 等）保持不变，前端无需改动。

### 新增（筹码体系 · SCR 选股）

- **SCR 选股页**（`frontend/chip-scr.html`，股票池页「筹码体系 · SCR 选股」进入）：
  顶部导入行情软件导出的多期「临时条件股YYYYMMDD.xls」，文件名中的 8 位日期自动解析为默认日期并**支持手动修改**；
  跨期合并后输出周级三档分类——第一档磨主峰（最新一期在榜 ∩ 连续 5 期全勤 ∩ 流通市值 100–800 亿 ∩ PE>0）、
  第二档向下破位离榜、第三档启动型离榜；阈值可在页面调整，点「🔄 刷新计算」手动触发计算。
- **新增「最少在榜期数」阈值（默认 2）**：只出现过 1 期的标的多为一次性噪音，直接过滤；
  阈值在页面「展开阈值」中可调（设为 1 即不启用）。该门槛对三档统一生效。
- **过滤统计闭环**：结果区分「在榜期数不足」「市值不符」「在榜但未满全勤期数（暂不入档）」三类并各自计数，
  三者之和与跨期去重总数一致（本地实测 6 + 161 + 16 = 183）。
- **三档统一市值过滤（口径可调）**：第二档「向下破位离榜」/ 第三档「启动型离榜」原先未做市值过滤
  （参考脚本仅过滤了第一档），导致中金公司（935 亿）、同花顺（907 亿）等大盘股混入离榜池；
  现三档统一按流通市值区间过滤，区间可在页面「展开阈值」中手动调节（默认 100–800 亿）；
  PE > 0 仅第一档要求，离榜池不排除亏损股。页面会统计因市值不符被排除的标的数。
- **三档表格支持折叠与排序**：点档位标题收起/展开；点表头按列排序（数值列首次降序、文本列首次升序，
  同列再点反序），每档排序状态独立，排序 / 折叠时不丢失页面滚动位置。
- **运行需最近 5 周数据，缺失直接报错**：数据按周归组（同一周内多份文件只取日期最新的一份），
  窗口以「周一 ~ 周日」为单位——**周一~周四及周五收盘前最新一期为上一周，周五 15:00 收盘后及周末为本周**
  （修复「周五盘后仍按上一周计算、要等到周六才切换」的问题：A 股 15:00 收盘后当日数据即已生成，
  数据也是周五盘后导出的，故收盘后立即切换，不必等周末）；
  缺少任一期的数据会拒绝计算并列出缺口周区间与应有窗口，不做静默跳过；窗口之外的更早文件不参与计算。
- **后端**：新增 `chip_service.py`（计算逻辑）与 `chip_routes.py`（HTTP 接口，独立 `APIRouter`，不写在 main.py 内），
  提供 `POST /api/chip/scr/upload|date|delete|analyze`、`GET /api/chip/scr/files`；
  导入的原始文件存放于 `chip_data/raw/`，计算结果（JSON 明细 + CSV 汇总）写入 `chip_data/processed/`，两者独立于其他数据。
- **格式兼容**：行情软件导出的「.xls」实际多为 GBK 制表符文本（直接 `read_excel` 会报 BOF 错误），
  现兼容 GBK 制表符文本、真 Excel（.xls/.xlsx）与 CSV 三种来源。

### 新增（交互）

- **涨停明细表支持点击表头排序**：④ 连板梯队的涨停明细可按 代码 / 名称 / 连板 / 行业 / 涨幅 / 封板资金 /
  换手 / 首封 / 涨停统计 排序；点击同一列切换升序与降序，数字列默认降序、文本列默认升序，空值恒排最后，
  表头用 ▲▼ 标记当前排序，标题同步显示“按 XX 降序，共 N 只”。

### 修复（LLM 配置体验）

- **未配置 API Key 时不再长时间 loading**：`/health` 新增 `llm_problem` 字段，`llm_ready` 改为“真正可用”
  （缺项与占位符均为 false）。前端个股调研入口先查 `/health`（4 秒超时、60 秒缓存、页面打开即预热），
  后端未启动或未配置 LLM 时立即提示具体原因，不再进入等待；调研请求自身也加了 3 分钟上限。
  后端各 LLM 接口在密钥缺失时返回 503 + 明确文案（此前是难以定位的 `latin-1` 编码错误）。
- **`.gitignore` 补充密钥类文件**：新增 `*.key` / `*.pem` / `*.p12` / `*.pfx` / `secrets.*` / `credentials.*` /
  `*apikey*` / `*api_key*`；`.env`、`.env.*` 保持忽略，`.env.example` 模板仍可提交。
- **LLM 报错附带上游原始说明**：`_llm_error_detail()` 解析上游 `error.message` 并追加在 401 / 402 / 429 提示之后，
  可直接判断是哪家平台、什么原因（例如把腾讯云 TokenHub 的 Key 配到混元域名时，会明确提示走错平台并给出控制台地址）。
- **文档补充多平台配置对照**：README 新增 DeepSeek 官方 / 腾讯云 TokenHub（广州 · 新加坡）/ 腾讯混元的
  `LLM_BASE_URL` 与 `LLM_MODEL` 对照表，并注明 BASE_URL、KEY、MODEL 必须来自同一平台，TokenHub 还区分地域。

## [v0.2.0] - 2026-09-02

### 新增与修复

- 新增无未来函数的策略评分引擎与 1/3/5/10 数据日复盘。
- 新增分析快照持久化、备份恢复和 Agent 结构化分析快照。
- 个股调研升级为带证据 ID、来源链接、覆盖状态和事件标签的可审计响应。
- Skill 升级至 v2，修复编辑正文丢失、重复 ID、启动加载竞争和删除绑定残留。
- Markdown 改用 DOMPurify 清洗；FastAPI 增加输入校验与标准状态码。
- 启动脚本移除 `D:\ai` 硬编码，新增后端环境初始化脚本与自动化测试。

## [v0.1.0] - 2026-08-15

### 新增

- **frontend**：股票池追踪单页（Excel 导入、变动分析、连续在榜、ECharts 图表、数据管理、个股详情、个股 AI 调研弹窗）。
- **backend_fastapi**：FastAPI 个股调研后端（巨潮公告 + 机构调研纪要 + 东财新闻 → LLM → markdown），`/api/stock/research` + `/health`，12h 缓存。
- **agent_dsh**：红色小牛问答 Agent（基于 deepseek-harness），两个自定义 Tool（`getStockPoolSnapshot`、`fetchStockResearch`）、Skill 角色规则库、`/api/bull/*` REST 网关。
- 前端红色小牛 UI：悬浮按钮、聊天窗、Skill 管理（新建/编辑/删除/导入/导出）。
- 工程化：目录重构（frontend / backend_fastapi / agent_dsh / docs / examples）、统一 `.gitignore`、Git 规范与文档。
