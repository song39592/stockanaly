---
description: 目录结构权威地图：四个部件、backend 分层与路由前缀、单一来源清单、launcher 与插件包约定
alwaysApply: true
enabled: true
---

# 文件结构与构建清单

> 本文是**目录与权威位置的唯一来源**：读完本文件即可定位代码，不必扫仓库。
> 展开细节（表结构 / 接口清单 / 口径推导）**不在这里**，只给指针。
> 纪律类内容各自成篇（规则清单见 README「规则」一节）。

## 一、全景：四个部件

| 部件 | 位置 | 端口 | 入口文件 |
|---|---|---|---|
| 原生启动器 | `launcher/*.cs` → 仓库根 `stockpool.exe`（C# WinForms，`csc.exe` 离线编译） | — | `launcher/StockPoolLauncher.cs`（`partial class MainForm`） |
| 后端 | `backend_fastapi/`（FastAPI + akshare + SQLite） | 8000 | `backend_fastapi/main.py` |
| 前端 | `frontend/`（原生 HTML/JS + CDN） | file:// | `frontend/home/index.html` |
| AI Agent | `agent_dsh/`（Node 22 + `@deepseek-ai/dsh`） | 3080 | `agent_dsh/plugins/bull-http.mjs` |

启动器负责拉起后端与 Agent、状态灯、托盘常驻、退出时收尾子进程。
**前端不直接调大模型**：LLM 调用一律由后端（:8000）或 dsh（:3080）托管。

## 二、目录地图

```
launcher/              36 个 .cs → 一个 exe（stockpool.exe）
  StockPoolLauncher.cs   主窗体 partial class MainForm + Program / ServiceItem / WebWindow / Win32
  StockPage*.cs          个股页及 8 个分部（Kline/Index/Profile/Records/Valuation/Saolei/AI/Overlays）
  MarketPage / ValuationPage / DownloadPage / MentorLabPage / RedBullPage / RpsPoolPage
  ChipPanel / IndicatorIndexPage / StrategyPage(+Bench)
  公共件：Http.cs / J.cs / Palette.cs / UiKit.cs / AsyncKit.cs / Cards.cs / GridKit.cs
          / ChartKit.cs / KLineChart.cs / BootOverlay.cs / SubTabStrip.cs / QuickSearch.cs
          / UserSettings.cs + 数值控件 3 件（WheelKit / WheelRoller / WheelSlider）
  build_exe.bat（**编译源文件清单的权威**，显式列 .cs、无通配符）/ install_env.ps1（带 # INTEGRITY 标记）
  test-launcher-conventions.ps1（静态约定自检，退出码 0 = 通过）

app/delist_events/      应用端静态数据（整目录分发）
  delist_events.json    退市表（只读）

数据目录 state/（不随分发）
  st_intervals.json     ST/*ST 区间表：首次拉取、季度刷新（唯一口径）

backend_fastapi/
  main.py              入口：单实例锁 → 迁移/建表/指纹/签名 → 容错挂载 11 组路由 → /health
  apiutil.py           统一错误体 {ok, detail, error:{code,message}}（全仓生效）
  indicators_routes.py / strategies_routes.py（顶层，未搬）
  core/                24 个基础设施模块 —— 依赖图底部，不依赖任何业务包
  features/            7 个业务子包：chip/download/history/market/mentor/stock/system
                       子包内按 routes.py（HTTP）/ service.py（业务）/ store.py（持久化）分层
  indicators/          插件包 @indicator —— 扫目录自动注册，**id 与文件名无关**
  strategies/          插件包 @strategy  —— **id 必须 == 文件名**
  chipformulas/        插件包 @chip_formula —— **id 必须 == 文件名**
  formulas/            中立纯计算内核（无注册）—— 依赖方向恒为「指标 → formulas ← 策略」
  <39 个顶层转发壳>      旧 import 路径的别名（sys.modules[__name__] = _impl），**不是实现**

frontend/              home/（股票池主页面）、chip-scr/（SCR 选股）、mentor-lab/（实验室）
                       shared/analysis-engine.js（评分与回测引擎）、shared/theme.js（主题引擎）
                       shared/stock-handoff.js（网页 → 原生的个股详情移交）
                       ⚠ 网页与原生窗口**无命令通道**：个股详情只有原生页，网页点代码只能
                         「复制代码 + 提示去启动器个股分析」，别再写死网页链接
agent_dsh/             plugins/（bull-http 网关 + bull-store 共享状态 + 2 个 Tool + role-skills）
                       skills_library/<skillId>.skill、cordis.patch.yml（模板）/ .runtime.yml（产物）
scripts/               check-docs.ps1 —— 文档一致性自检（链接 / 路径 / API 前缀 / 规则区预算）
```

**转发壳**：顶层 39 个别名文件是 `core/` / `features/` 的 `sys.modules` 别名，
不是实现；必须用别名的原因见 `backend-conventions.md` §一。

## 三、路由前缀速查（后端对外 HTTP）

| 前缀 | 业务 |
|---|---|
| `/api/indicators` | 技术指标（清单 / compute / batch / diagnose） |
| `/api/strategies` | 策略回测（清单 / 校验 / 推荐 / 回测 / 报告 / 成交） |
| `/api/history` | 股票池历史与 K 线（个股 `/stock/{code}`；指数 `/index/{code}` + 清单 `/indices`） |
| `/api/history/download` | 历史数据下载（任务 / 队列 / 通达信） |
| `/api/chip/scr` | SCR 选股 |
| `/api/chip/rank` | SCR90 周榜 |
| `/api/chip/dist` | 筹码分布（筹码峰） |
| `/api/market` | 盘面及板块（global / capital / sectors / limit-up / big-loss） |
| `/api/mentor` | 大佬策略实验室 |
| `/api/stock` | 个股调研 / 估值 / 档案 / 板块 |
| `/api/system` | 数据目录 / 完整性 / 诊断包 |

路由文件：前两个在顶层，其余在 `features/<子包>/routes.py`；`/api/bull` 由
`agent_dsh/plugins/bull-http.mjs` 提供。

> ⚠️ `/api/system/storage` 的前缀**一字都不能改** —— Windows 启动器直接探这个地址
> （`launcher/StockPoolLauncher.cs` 的 `RefreshDataDir` / `SaveDataDir`）。

## 四、单一来源清单（改这里，别处自动生效）

| 事实 | 唯一权威 | 其它引用点 |
|---|---|---|
| 日线标准列 + 复权缩放 | `core/bars_schema.py` | `indicators/data.py`、`strategies/core/data.py` |
| 三套注册的机械骨架 | `core/registry_scan.py` | 三个插件包各自的 `registry.py` |
| `ParamSpec` 定义 | `core/paramspec.py` | 三个插件包的 `base.py` |
| 行情取数 + 周期合样 | `core/kline_service.py` | `indicators/data.py`、`strategies/core/data.py` |
| 日→周/月 合样 | `core/periods.py` | `core/kline_service.py`、`indicators/rps_data.py` |
| 行情存储与复权现算 | `core/price_store.py` | `core/price_service.py`、`core/kline_service.py` |
| 名称名单 / 全市场代码表（`stock_meta`） | `core/price_store.py` | 本地优先、取到就落盘（纪律见 `backend-conventions.md` §三）；⚠️ 名单是**当前**快照 → 历史 ST 查不出 |
| 指数清单 + 「是不是指数」判定 | `core/indices.py` | `core/kline_service.py`（取数分流）、`features/history/routes.py`（校验）、前端搜索联想（清单走 `/api/history/indices`，不硬编码） |
| 通达信本地日线读取 | `core/tdx_reader.py` | `core/price_service.py`、`features/download/service.py` |
| 数据目录解析 / 迁移 | `core/config.py` / `core/storage.py` | `main.py`、`features/system/routes.py` |
| 完整性签名 + 密钥密封 | `core/crypto.py` + `core/dpapi.py` | `core/db.py`、`features/system/integrity.py` |
| 日志 | `core/logutil.py` | 全仓 |
| 指标 / 策略共用的纯计算 | `formulas/` | `indicators/*`、`strategies/*` |
| 涨跌停幅度 / 涨停价 / 一字板 / **炸板**判定（统计层 + 策略层共用） | `core/limit_price.py` | `strategies/core/stats.py`（可行性判定 + 严格成交模型）、`strategies/jwzz_cross_safe.py`（跳过炸板买入）。⚠️ **别在策略里再抄一份涨停判定**；⚠️ 既存第二份：`features/stock/profile.py` 的涨停连板统计自带一份（**含北交所 30%**）→ 默认范围剔除北交所，回测不受影响；⚠️ **北交所 30% 未覆盖** |
| 指标数值基准 | `indicators/_golden.json` | `test_indicators_golden.py` |
| 回测范围口径（剔除规则 / 判定基准日 / 市值） | `strategies/core/universe.py` | `strategies_routes.py`（只调 `spec_from_request`） |
| 退市事件 | `app/delist_events/` | `data.py`→`universe.py` |
| ST/\*ST 生效区间（**point-in-time**） | `core/st_intervals.py`（判定）+ `state/st_intervals.json`（表） | `universe.st_type_at`→core；**唯一口径**，名单不参与判定；基准日整票剔 + 成交层**当日视角逐日拦建仓**（戴帽日起不买、已持有照卖）；幅度逐日取见 backend-conventions.md |
| 数据库表结构 | `docs/database.md` | 建表代码在 `core/db.py` / `core/price_store.py` |
| 用户本地设置 | `launcher/UserSettings.cs` | `launcher/StockPoolLauncher.cs` |
| 语义色调色板 | `launcher/Palette.cs` | `launcher/KLineChart.cs` 等 |
| 前端评分 / 回测引擎 | `frontend/shared/analysis-engine.js` | `frontend/home/`、`frontend/mentor-lab/` |

## 五、launcher：一个主类一个文件 + 同步 build_exe.bat

- 主窗体分部（`StockPoolLauncher.cs` + `StockPage.*.cs`）；新控件/面板放独立顶层文件
  （如 `ChipPanel.cs`、`KLineChart.cs`），别塞回 `MainForm` 当嵌套类。
- 嵌套类只「外部完全用不到」时保留；被顶层用到就提升为顶层 `internal`（连基类
  `ChartControl`、依赖类型 `KBar/KMark` 一起提升），否则 CS0246；放 `namespace StockPool`。
- **增删顶层 .cs 必须同步 `build_exe.bat`**（显式清单、非通配符），否则新类不入 exe；
  改完重编 `stockpool.exe`，发布版入库（见 `git-workflow.md`）。

## 六、单一来源模块的坑（对应第四节的行）

- `core/bars_schema.py` —— ⚠️ 新增量纲为「价」的列（如成交额）时，必须同时加进 `PRICE_SCALED_COLUMNS`
  （见 `backend-conventions.md` §三）。
- `core/indices.py` —— 指数不是股票：code 带前缀（`sh000001`），独立表 `index_bars`。判定只此一份；
  前端清单走 `/api/history/indices`，别在 C# 再抄一份（两份迟早漂移）。
- `core/tdx_reader.py` —— ⚠️ `detect()` 必须**轻量**（秒级，被「目录是否可用」的热路径反复调用）；
  全量覆盖度走 `coverage_stats()`，**不要**把全扫塞进 `detect()`。
  覆盖度「最新日」取众数 `last_mode` 而非 max（刚下载完常见仅 1 只更新到今天，max 误导）。

## 七、后端插件包（指标 / 策略 / 筹码）

契约细节见各包文档（**权威**）：`backend_fastapi/indicators/ARCHITECTURE.md`、
`backend_fastapi/strategies/ARCHITECTURE.md`、`backend_fastapi/chipformulas/ARCHITECTURE.md`。
两条跨包通用约定：

- 指标函数只允许从**签名**拿到「按代码 / 周期再取数」这类上下文：
  `def xxx(df, *, ctx=None, ...)`，框架经 `context.CalcContext` 注入。
  **禁止**再用 `df.attrs["code"]` 这类藏在数据里的通道 —— 签名里看不见 = 契约是假的，
  单元测试还得伪造 attrs 才能跑。
- ⚠️ `indicators/` 下的 .py 会被 `__init__.py` **自动 import**：非指标模块（如 `golden.py`）
  必须列进 `_EXCLUDE`，否则会在包加载时顺手执行一遍。