# PIT 财报落盘管线方案与实现

> 状态：**数据管线已实现**（2026-12-29，`feat/financial-pit`）；**尚无财报类策略**。
> 分支只交付数据底座与对齐口径，不涉及任何策略回测结论。
> 纪律：分层见 `.codebuddy/rules/project-structure.md`；取数「本地优先 + 取到就落盘」
> 与「取不到就中止」见 `backend-conventions.md` §三；表结构权威见 `docs/database.md`。

## 一、为什么要先建管线（而不是在策略里直接调 akshare）

2026-12-29 小样本探针（沪深非 ST/退 16 只，seed `20261224`，4 线程）：

| 接口 | 耗时 | 公告日期 | 结论 |
|---|---|---|---|
| `stock_profit_sheet_by_report_em(symbol='SH600519')` | 9.7~30.5s/只（均值 16.65s） | ✅ `NOTICE_DATE` 100% 非空 | 可作 PIT 唯一数据源 |
| `stock_financial_abstract(symbol='600519')` | 2.5~3.0s/只 | ❌ 无公告日期 | 只能做指标对照，不能单独防前视 |
| `stock_zh_a_disclosure_report_cninfo` | 失败 | — | `JSONDecodeError`，当前不可用 |

15/16 成功（`688579` 一次连接中断，可重试）；`REPORT_DATE` / `NOTICE_DATE` /
`PARENT_NETPROFIT` 全部非空；银行股（`603323`、`000001`）缺 `TOTAL_OPERATE_INCOME`
列，`DEDUCT_PARENT_NETPROFIT` / `BASIC_EPS` 在老年份有少量空值。

**PIT 必要性实测**：`NOTICE_DATE − REPORT_DATE` 无负值；近年一季报/三季报滞后
25~29 天、中报 57~59 天、年报 86~87 天。若按报告期末当作可用日，会提前 1~3 个月
偷看未来财报，且回测照常跑出好看收益、不报任何错。`UPDATE_DATE` 是修订日
（63% 行不等于 `NOTICE_DATE`），防前视必须用 `NOTICE_DATE`。早期年份个别
`NOTICE_DATE` 滞后 900+ 天，需过滤。

## 二、分层与文件清单（单一来源）

| 职责 | 唯一权威 | 约束 |
|---|---|---|
| PIT 对齐口径 | `core/financial_pit.py` | 纯函数、无 IO；`announce_date < day` |
| SQLite 落盘 | `core/financial_store.py` | 纯本地持久化、不联网；`_meta` 走 `core/db.py` 签名 |
| 联网抓取与续跑 | `features/system/financial.py` | 显式刷新才出网；`ms._ak(..., raise_on_error=True)` |
| HTTP 管理接口 | `features/system/routes.py` | `/api/system/financial/status`、`/refresh` |
| 完整性校验纳管 | `core/db.py` + `features/system/integrity.py` | `financial_reports.db` 纳入 `_meta` 校验 |
| 单测（零联网） | `test_financial_pit.py` | 对齐口径 / 落盘 / 刷新续跑与失败根因 |

**分层纪律**：`core/` 不 import `features/`，业务路径（回测 / 个股页）只读本地库、
零联网；`formulas/` 保持中立，不塞入财报 IO。

## 三、落盘表结构

库位于 `<DATA_DIR>/state/financial_reports.db`（详见 `docs/database.md` §3.5）：

- `financial_reports`（主键 `code + report_period`，`WITHOUT ROWID`）：
  `report_period`（报告期末）、`announce_date`（首次公告日）、`report_type`、
  `total_operate_income`、`operate_income`、`parent_netprofit`、
  `deduct_parent_netprofit`、`basic_eps`、`source`、`fetched_at`。
- `financial_sync_state`（主键 `code`）：`status`（ok / failed）、`rows`、`error`、`fetched_at`。
  长耗时全市场刷新靠它**断点续跑**，失败根因逐票可见；已 ok 的票后续刷新失败时
  状态仍为 ok、`error` 记录本次失败，既不误删历史数据也不触发无谓重抓。

## 四、PIT 口径（`core/financial_pit.py`）

1. `usable_reports`：过滤无报告期/公告日、`0 <= announce_date − report_period <= 180`
   的脏行；同一 `report_period` 取 `announce_date` 最晚的一行。
2. `pit_at(rows, day)`：仅取 `announce_date < day` 的最新一期；公告日期只有日粒度，
   盘后公告保守按次日可用，故用**严格小于**。缺 `parent_netprofit` 的行不作为
   可用快照（宁可返回 `None`，不静默填 0）。
3. `pit_series` / `pit_field_series`：按交易日序列逐日对齐，供未来策略调用。

**已知边界（诚实声明）**：

- **重述前视**：东财该接口只给每期当前最新值，不给首次公告原始值；若公司事后重述
  财报，重述后的数值会贴原 `NOTICE_DATE` 使用。本管线消除「公告前可见」这一类前视，
  不能消除重述前视，需逐期公告原文快照才能彻底解决。
- **幸存者偏差**：刷新代码清单默认取本地 `stock_meta`（当前在市 A 股），与项目其他
  全市场回测一致；退市票的历史财报无法通过该清单补齐。
- **无分钟 / 无公告原文**：不支持盘中公告时点、业绩说明会文本或公告措辞因子。
- **行业字段差异**：金融业（银行/保险）缺 `TOTAL_OPERATE_INCOME`，做收入类因子
  须以 `PARENT_NETPROFIT` 为主并显式处理缺列。

## 五、刷新纪律与成本

- **业务路径零联网**：`status()` 只读本地库；库为空返回 `ok=False` + 明确下一步
  「请显式调用刷新接口拉取」，绝不把「没有数据」当成「没有财报」。
- **显式刷新（两条入口，同一口径）**：
  * 下载页按钮 / 主进度条：`POST /api/history/download/start` 的 `kind=financial`
    （并发 / 限速固定 4 / 4.0，`force=true` 可强制重拉；`start_date` 由界面
    「起始年份」传入，与基础日 K 同一起点），队列取本地 `stock_meta`
    减去已成功票，失败票自动重试，复用暂停/继续/重试失败项与主进度条；
  * API 直接刷新（兼容入口）：`POST /api/system/financial/refresh`，可选 `codes` /
    `force` / `workers`（1~16，默认 4）/ `limit` / `start_date`。
  两者都只写 `core/financial_store.py`；旧版同步刷新在跑时会拒绝新建下载任务，
  避免并发写同一张库。
- **时间范围与日 K 一致**：只落**公告日 ≥ 起始日**的报告（默认 `DEFAULT_HISTORY_YEARS`
  年前的 `YYYY-01-01`，下载页直接传 `DlStartDate()`；本机为 `2020-01-01`，
  与本地日线 `2020-01-02` 起对齐）。按公告日而非报告期末裁，是为了让窗口起点的
  年初仍能拿到上一年年报 / 当年一季报，不出现财报空窗；真正可见性仍由
  `core/financial_pit.py` 的 `announce_date < day` 在回测时判定。
  东财接口一次返回上市以来全表（无区间参数），因此裁剪减少落盘量与后续重算，
  单票请求耗时不随区间缩短。
- **超时**：实测单票 9.7~30.5s，`market_service.AK_TIMEOUT=15` 会误杀近半请求，
  因此 `FETCH_TIMEOUT=45.0` 显式放宽。
- **全市场成本估算**：按实测 16.65s/只，5931 只 4 线程约 6.9 小时；8~12 线程
  理论约 2.3~3.4 小时，但有失败重试与限流风险。建议先按 `codes` 小批量试刷，
  再分批续跑全市场，**不要在回测请求里顺带触发**。

## 六、落地验证与下一步

- 单测：`test_financial_pit` 14 项（含 `test_conventions` 5 项）全通过，零联网。
- 真实数据源冒烟（临时库，3 只票）：`600519` / `000001` / `603323` 3/3 成功、
  280 行；`600519` 2026-10-30 与 10-31 仍可见 Q2（8/15 公告），2026-11-02
  才切到 Q3（10/31 公告）→ PIT 口径无前视。
- 后续若要落地财报策略（净利润断层 / 业绩超预期 / 基本面多因子）：另开方案，
  按 `todo/strategy-candidates.md` 与 `data-analysis.md` 三道闸验证；
  **本分支不预设任何收益结论**。

## 七、策略端「按需求分档」数据预检

`@strategy(..., requires_data=(...))` + `strategies/core/data_requirements.py`
（唯一实现，`run_backtest` 与 `run_recommend` 共用；原 `_require_pool` 收敛为
`pool` 一档的兼容入口）：

| 档位 | 本地落点 | 判据 | PIT |
|---|---|---|---|
| `bars` | `bars/bars_YYYY.db` | `filter_available` + `_prepare` | ✅ |
| `pool` | `pool_members` | 与区间相交 + 覆盖结束日 | ✅ |
| `shareholders` | `factors.db::share_capital` + `lockup_cache` | 目标代码两表同时覆盖率 ≥ 80% | ❌ 当期快照 |
| `financial` | `state/financial_reports.db` | 库可用 + `announce_date < end` 覆盖率 ≥ 80% | ✅ |

- **按声明检查，不是全局门槛**：财报/股东库为空时，无声明的 33 套既有策略照常运行；
  声明了所需档位的新策略在数据不足时直接中止（HTTP 400 统一错误体 + 可执行下一步），
  绝不静默降级成 0 笔信号。
- 逐档状态（覆盖率 / `pit` 声明 / 明细）落进报告 `scope.data_requirements`；
  `GET /api/strategies` 暴露 `requires_data`。
- ⚠️ `shareholders` 的流通股本与前十大众流通股东锁仓均为**当期快照**
  （`as_of` / 最新报告期），且锁仓 `r=0` 兜底行无法与真实零锁仓区分；
  声明该档位的策略必须在描述中声明前视偏差、结论仅观察级，要严格 PIT 需另建逐季快照表。
- **下载页状态卡**（`launcher/DownloadPage.cs`，形态同锁仓系数卡）：读
  `GET /api/system/financial/status` 显示落盘行数 / 只数 / 同步成功与失败数 /
  上次更新时间；「刷新财报数据」按钮按 `kind=financial` 建后台下载任务，**进度、
  暂停/继续/重试失败项全部走主进度条**（与 `kind=lockup` 同构），任务完成后自动
  重刷卡片覆盖状态。已成功的自动跳过，失败的可重试；4 线程全市场约 6~7 小时。
  ⚠️ 新版后端需重启生效；本次仅落源码并通过 `csc.exe` 编译校验与
  `test-launcher-conventions.ps1`，运行中的 `stockpool.exe` 暂未替换，需关闭启动器后
  按 `launcher/build_exe.bat` 重编才能看到新形态。
- 单测：`test_download_financial.py` 5 项（队列过滤、主进度字段、落盘与失败根因、
  并发写保护、路由校验）全通过。
- 单测：`test_data_requirements.py` 7 项与财报/约定/完整性/价格库回归共 50 项全通过。
