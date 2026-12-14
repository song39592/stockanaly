# 股票池智能分析平台

个人本地原型项目：Excel 导入每日股票池 → 变动/连续在榜分析 → 个股 AI 调研 → 「红色小牛」多角色问答 Agent。
仅本地运行，不公网部署；所有 LLM 调用走 DeepSeek，密钥只放本机 `.env`。

## 功能特性

- **股票池追踪**（前端单页，页面标题「股票池追踪系统」）：Excel（.xlsx / .xls / GBK 文本）导入、按日期保存；
  概览卡片（总数 / 新增入池 / 出池 / 覆盖天数）、日期选择器联动、新增/出池/持续在池变动分析、
  连续在榜天数（≥7 红、3–6 橙、1–2 灰）、TOP 20 排行榜、ECharts 图表（行业分布 / 规模趋势 / 入池出池）、
  数据管理（导出备份 / 恢复 / 按天删除 / 清空）、个股详情时间轴。
- **个股 AI 调研**：输入股票代码/名称，后端采集巨潮公告 + 机构调研纪要 + 东财财经新闻，
  喂给大模型生成结构化 markdown 调研报告（含 12 小时缓存与固定风险声明）。
- **红色小牛问答 Agent**：右下角悬浮 🐂 聊天窗，基于 dsh（deepseek-harness）运行，
  读取页面股票池快照、按当前 Skill 角色规则回答，可链式调用个股调研工具；
  支持多套 Skill 角色（通用分析 / 短线猎手 / 巴菲特价值投资），完整 Agent 轨迹可在 dsh webui 回看调试。
- **盘面及板块分析**（原生启动器「盘面及板块」标签页，源码 `launcher/MarketPage.cs`；原网页版已删除）：
  ① 外围环境（美股 / 亚太韩日 / 港股 / 大宗商品 / 费城半导体）、② 大盘资金（主力净流向 / 特大单方向 / 两市成交 / 涨跌家数）、
  ③ 板块β（行业与概念资金流 Top10 + 申万一级行业涨跌）、④ 连板梯队（连板结构 + 晋级率）、⑤ 大面股（炸板 / 跌停）；
  顶部可选择交易日：①③ 支持历史交易日（部分口径有历史源）、④⑤ 按所选交易日回溯、② 暂无历史源恒为实时快照；
  对应后端 `GET /api/market/*`，多源公开接口 + 单源失败自动降级 + 进程内缓存。
- **股票估值计算**（原生启动器「估值计算」标签页，源码 `launcher/ValuationPage.cs`；原网页版已删除）：
  输入 6 位代码即自动抓取股价 / 总股本 / 期初净利润（TTM 归母优先，缺失时退回年报扣非 / 年报归母），
  输入后即时显示股票名称与股价用于确认（`GET /api/stock/quote`）；
  用两段法（前 5 年净利润贴现 + 永续增长，贴现率 10%）给出乐观 / 中性 / 悲观三档每股价值、
  股价/价值（低估程度）、预测 N 年价与收益率，并逐步展示计算过程；对应 `POST /api/stock/valuation`。
  机构预测第 N 年净利润为可选：提供时三档为乐观 ×1.5 / 中性 ×1 / 悲观固定 5%，未提供则兜底 25% / 10% / 5%。
- **SCR 选股（筹码体系）**（`frontend/chip-scr/index.html`，独立页面，浏览器直接打开）：
  导入行情软件导出的多期「临时条件股YYYYMMDD.xls」（文件名日期自动解析、可在页面手改），
  跨期合并做周级三档分类：磨主峰（连续 N 期全勤 ∩ 流通市值 100–800 亿 ∩ PE>0）/ 向下破位离榜 / 启动型离榜；
  阈值可调，点「🔄 刷新计算」手动触发；计算需**最近 5 周**数据（按周归组，周中执行时最新一期为上一周，
  缺失任一期的数据会直接报错并列出缺口，不做静默跳过）；对应 `POST /api/chip/scr/analyze` 等接口，
  原始文件与计算结果分别存放于 `backend_fastapi/chip_data/raw` 与 `chip_data/processed`。
- **历史数据下载**（原生启动器「历史数据下载」标签页，源码 `launcher/DownloadPage.cs`）：
  按代码逐只遍历下载历史日 K（默认最近 5 年，起始日期可改；可带复权因子 / 除权明细），后端 worker 池并发 + 令牌桶限速，
  支持暂停 / 继续 / 取消 / 重试失败项；任务落库，**暂停后重启后端仍可从断点续跑**。
  下载顺序「由近到远」：全市场先补齐最近 3 年，再回头补更早历史，中途被打断也已经拿到近几年的数据。
  另有两项后台能力：**每天自动更新**（固定时刻补最新数据，且要求已下载数据只缺最近 10 天才可开启）与
  **后台闲时下载**（并发 1–2，接着上次没下完的继续补）。
  数据来源可切换为**本机通达信**：在设置页配置目录后直接读本地 `.day` 文件，**秒级完成、完全不联网**
  （本机约 5 年数据，对现有分析足够）。详见 [backend_fastapi/README.md](backend_fastapi/README.md) 第八节。

## 系统架构

四个部件：原生启动器（主界面 + 进程管家）、FastAPI 后端、浏览器前端、dsh Agent。

```
┌──────────────────┐   拉起 / 监控 / 托盘常驻 / 退出收尾
│ launcher (exe)   │───────────────────────────────┐
│  WinForms        │   启动后端 :8000              │  启动 Agent :3080
└────────┬─────────┘                                │
         │ 业务页面 + 设置                            ▼
         │                            ┌──────────────────────────┐
         │                            │ agent_dsh (Node / dsh)   │
         │                            │  Tool: getStockPoolSnapshot
         │                            │  Tool: fetchStockResearch │
         │                            │  REST: /api/bull/*        │
         │                            └──────────────────────────┘
         ▼
frontend/ (原生 HTML/JS 单页)
   │  Excel 导入 / ECharts 图表 / 个股调研弹窗 / 红色小牛聊天窗
   │  ←→ 后端 :8000（行情/指标/策略/筹码/估值/调研）
   └─→ dsh :3080（快照上传 + 对话 + Skill CRUD）
```

前端不直接调大模型：所有 LLM / 工具调用 / 会话轨迹均由 dsh 托管；个股调研由 FastAPI 后端托管。

## 模块组成

| 目录 | 说明 | 技术栈 |
|---|---|---|
| `launcher/` | 原生 Windows 启动器兼主界面（内嵌拉起后端与 Agent） | C# / WinForms / `csc.exe` 离线编译 |
| `backend_fastapi/` | FastAPI 后端（行情存储、指标、策略回测、筹码、估值、调研） | Python 3.10+ / FastAPI / akshare / SQLite |
| `frontend/` | 前端单页（股票池追踪、SCR 选股、策略实验室） | 原生 HTML/JS（CDN 引入 SheetJS / ECharts / marked） |
| `agent_dsh/` | 红色小牛 Agent（自定义 Tool 插件、Skill 角色规则库） | Node 22+ / @deepseek-ai/dsh |
| `docs/` | 需求、数据库结构、变更日志、开发规范 | — |

## 目录结构

> 完整的目录地图、单一来源清单与「改 X 必同步 Y」矩阵见
> [`.codebuddy/rules/project-structure.md`](.codebuddy/rules/project-structure.md)（**权威位置**）。
> 下面只是速览。

```
stockanaly/                        # 项目根目录
├── stockpool.exe                  # 原生 Windows 窗口程序（由 launcher\build_exe.bat 编译）
├── launcher/                      # 上述 EXE 的源码（37 个 .cs）
│   ├── StockPoolLauncher.cs       #   主窗体 partial class MainForm + 进程/托盘/设置
│   ├── StockPage*.cs              #   个股页及 6 个分部
│   ├── MarketPage / ValuationPage / DownloadPage / MentorLabPage / RedBullPage / ...
│   ├── Http.cs / J.cs / Palette.cs / AsyncKit.cs / UiKit.cs / GridKit.cs / ...
│   ├── build_exe.bat              #   编译脚本（显式源文件清单，无通配符）
│   └── install_env.ps1            #   环境安装脚本（带 # INTEGRITY 标记）
├── app/delist_events/             # 应用端静态数据：退市事件表（后端只读；整目录分发）
│   └── delist_events.json
├── app/st_intervals/              # 应用端静态数据：ST/*ST 生效区间表（point-in-time）
│   └── st_intervals.json
├── frontend/                      # 按页面分目录，每个目录下都是 index.html
│   ├── home/                      #   股票池追踪（主页面）
│   ├── chip-scr/                  #   SCR 选股
│   ├── mentor-lab/                #   大佬策略实验室
│   └── shared/                    #   共享 js（analysis-engine.js / theme.js）
├── backend_fastapi/               # FastAPI 后端
│   ├── main.py                    #   应用入口：单实例锁 → 迁移/建表 → 容错挂载路由 → /health
│   ├── core/                      #   23 个基础设施模块（依赖图底部）
│   ├── features/                  #   7 个业务子包：chip/download/history/market/mentor/stock/system
│   ├── indicators/                #   技术指标插件包（@indicator 自动注册）
│   ├── strategies/                #   策略回测插件包（@strategy）
│   ├── chipformulas/              #   筹码峰公式插件包（@chip_formula）
│   ├── formulas/                  #   指标与策略共用的中立计算内核
│   └── .env.example               #   密钥模板（复制为 .env）
├── agent_dsh/                     # dsh Agent
│   ├── plugins/                   #   bull-http（REST 网关）+ 2 个 Tool + role-skills
│   ├── skills_library/            #   <skillId>.skill 角色规则库
│   └── cordis.patch.yml           #   插件挂载 + 角色 persona 配置
├── docs/                          # requirement / database / changelog / CONTRIBUTING
├── .codebuddy/rules/              # 工程纪律（常驻加载，改代码前必读）
└── LICENSE                        # MIT
```

## 快速启动

1. **首次准备**：
   - 后端：`backend_fastapi/.env` 填 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`（模板见 `.env.example`）；
   - dsh：`agent_dsh/.env` 填 `DEEPSEEK_API_KEY`（模板见 `.env.example`），并已执行
     `cd D:\ai\agent_dsh && npm install`（依赖 `@deepseek-ai/dsh`）。
2. **一键启动**：双击根目录 `stockpool.exe`（launcher 原生窗口程序）即可，它内嵌拉起后端（:8000）/ dsh（:3080）并自带服务控制台、状态灯、托盘；点「打开完整网页版」按钮打开前端页面。
   - 也可以用原生窗口程序：双击 `launcher\build_exe.bat` 生成根目录 `stockpool.exe`
     （调用系统自带 `csc.exe` 编译，离线、零第三方依赖），之后双击该 EXE：
     **自带 WinForms 窗口**（服务控制台 / 个股查询 / 运行日志 / 设置），内嵌拉起两个服务、
     状态灯实时显示、托盘常驻、退出自动收尾子进程；业务页面仍由「打开完整网页版」按钮唤起浏览器。
   - **启动即检查环境**：检查 Python 与后端依赖（`requirements.txt`）是否齐全，缺了会询问并拉起
     `launcher\install_env.ps1` 装一次（复用已有虚拟环境，没有才新建 `.venv` 并装依赖，pip 默认源失败才换镜像）；
     装不上就弹出错误日志（开头 + 关键错误行 + 末尾三段）并退出，不会反复重试。设置页也有「检查 / 修复环境」可手动触发。
     Node 缺失只提示（AI 服务 :3080 起不来，后端与网页不受影响）。
3. **单独启动 / 调试**：
   - 后端：手动 `backend_fastapi\venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000`；
   - dsh：`cd agent_dsh`，先 `node generate-patch.mjs`（产出按当前目录算好插件路径的
     `cordis.runtime.yml`），再 `npx dsh web --patch cordis.runtime.yml`，
     看到 `dsh web: http://127.0.0.1:3080` 即成功。
4. 打开 `frontend/home/index.html`，右下角 🐂 开始对话；调试 Agent 轨迹看 `http://127.0.0.1:3080` webui。

> dsh 的插件路径不再硬编码：`cordis.patch.yml` 是模板（`__PLUGIN_BASE__` 占位），
> `cordis.runtime.yml` 由 `generate-patch.mjs` 按当前目录生成 —— 启动器拉起 dsh 前会自动跑一次，
> 项目换目录 / 拷到别的电脑都不用手改路径。

## 🔑 API Key 配置位置

项目有**两套互相独立**的 LLM 配置，改一处不影响另一处（这是最常踩的坑）：

| 用途 | 配置文件（相对项目根目录） | 键名 | 模板 |
|---|---|---|---|
| 个股 AI 调研 · 盘面及板块分析 · 大佬策略实验室（FastAPI 后端 :8000） | `backend_fastapi/.env` | `LLM_API_KEY`（另需 `LLM_BASE_URL`、`LLM_MODEL`） | `backend_fastapi/.env.example` |
| 红色小牛问答 Agent（dsh 服务 :3080） | `agent_dsh/.env` | `DEEPSEEK_API_KEY` | `agent_dsh/.env.example` |

本机绝对路径：

```
C:\Users\Admin\Desktop\stockanaly-main\backend_fastapi\.env   →  LLM_API_KEY
C:\Users\Admin\Desktop\stockanaly-main\agent_dsh\.env         →  DEEPSEEK_API_KEY
```

要点：

- 后端只要**兼容 OpenAI 协议**的平台都能接入：改 `LLM_BASE_URL` + `LLM_API_KEY` + `LLM_MODEL` 三项即可。
  **三项必须来自同一平台**，混用会返回 401（典型坑：Key 取自腾讯云 TokenHub，地址却填成混元老平台）。
- 两边填的 Key 可以不同；**只填一边时只有对应功能可用**（「个股调研报错、红色小牛正常」通常就是后端这处没填）。
- `.env` 已被 `.gitignore` 忽略；**`.env.example` 会被提交，只能放占位符，切勿写入真实密钥**。
- 修改 `.env` 后必须**重启对应服务**才生效（后端：在 launcher 点「重启后端」，或关闭后端窗口后重新双击 `stockpool.exe`）。
- 自查：`http://127.0.0.1:8000/health` 的 `llm_ready` 为 `true` 且 `llm_problem` 为空；
  调用报错时错误信息会附带上游原始说明，便于判断是哪家平台的 Key 有问题。
- 常用平台配置对照：

  | 平台 | `LLM_BASE_URL` | `LLM_MODEL` 示例 |
  |---|---|---|
  | DeepSeek 官方 | `https://api.deepseek.com/v1` | `deepseek-chat` |
  | 腾讯云 TokenHub（广州） | `https://tokenhub.tencentmaas.com/v1` | `deepseek-v4-flash` / `deepseek-v4-pro` / `hy3` / `glm-5.3` / `kimi-k3` |
  | 腾讯云 TokenHub（新加坡） | `https://tokenhub-intl.tencentmaas.com/v1` | 同上（需为对应地域开通） |
  | 腾讯混元（老平台） | `https://api.hunyuan.cloud.tencent.com/v1` | `hunyuan-turbos-latest` |

  > TokenHub 与混元是两个平台，**Key 不可通用**；TokenHub 还分地域，广州 Key 调新加坡域名会 401。
  > 红色小牛（dsh）走 provider 机制，默认固定 DeepSeek 官方，不支持任意 OpenAI 兼容地址。
- Key 申请：DeepSeek https://platform.deepseek.com/api_keys ｜ 腾讯云 TokenHub https://console.cloud.tencent.com/tokenhub/apikey

## 端口与接口速览

| 服务 | 端口 | 主要接口 |
|---|---|---|
| backend_fastapi | 8000 | `GET /health`；`POST /api/stock/research`（`{"code","name"}` → markdown）；`POST /api/stock/valuation`（估值计算）；`GET /api/market/*`（盘面及板块五类数据）；`GET/POST /api/history/download/*`（历史数据遍历下载与后台自动化）；`GET /api/history/stock/{code}`（个股 K线与消息）；`GET/POST /api/system/storage`（数据目录） |
| agent_dsh（dsh webui + REST） | 3080 | `GET /`（webui）；`/api/bull/session/*`、`/api/bull/skill/*`（会话/快照/对话/Skill CRUD） |

## 内置 Skill 角色

| skillId | 名称 | 说明 |
|---|---|---|
| `general` | 通用分析 | 默认；客观归纳股票池数据，禁编造、禁荐股 |
| `short-trader-01` | 短线猎手 | 强势板块跟踪，只筛选连续入池 ≥3 天标的 |
| `bft`（`warren_buffett_01`） | 巴菲特价值投资 | 能力圈 / 护城河 / 安全边际，拒绝题材炒作 |

## 文档

**工程纪律**（改代码前必读，常驻加载）：

- [.codebuddy/rules/engineering-standards.md](.codebuddy/rules/engineering-standards.md) — **全局技术规范**：选实现方式的优先级、抽象的判据、防守性改动的评估
- [.codebuddy/rules/project-structure.md](.codebuddy/rules/project-structure.md) — **目录结构权威地图**：四个部件、backend 分层与路由前缀、单一来源清单
- [.codebuddy/rules/backend-conventions.md](.codebuddy/rules/backend-conventions.md) — 后端约定：分层硬约束、插件包注册契约、口径的唯一实现处
- [.codebuddy/rules/frontend-conventions.md](.codebuddy/rules/frontend-conventions.md) — 前端约定：控件文本不得当传参通道、隐藏≠清空
- [.codebuddy/rules/git-workflow.md](.codebuddy/rules/git-workflow.md) — Git 工作流：提交/推送授权、分支规范、推送前影响面自检
- [.codebuddy/rules/docs-sync.md](.codebuddy/rules/docs-sync.md) — 规则与说明文件的同步纪律
- [.codebuddy/rules/cross-device-portability.md](.codebuddy/rules/cross-device-portability.md) — 跨设备可移植性（脚本选型 / 编码 / 退出码 / 部署纪律）
- [.codebuddy/rules/data-analysis.md](.codebuddy/rules/data-analysis.md) — 回测实验纪律：走生产编排层、三道闸、两个必做对照、口径与版本
- [.codebuddy/rules/report-analysis.md](.codebuddy/rules/report-analysis.md) — 报告分析纪律：只读已落盘报告、可比性检查、多维指标与阶段拆分、样本下限

**说明文档**：

- [docs/requirement.md](docs/requirement.md) — 功能范围现状
- [docs/database.md](docs/database.md) — **数据库表结构权威**
- [docs/engineering-standards.md](docs/engineering-standards.md) — 全局技术规范展开版与本项目佐例
- [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) — 版本号 / 备份策略
- [docs/changelog.md](docs/changelog.md) — 版本变更日志（历史流水）
- [backend_fastapi/README.md](backend_fastapi/README.md) — 后端接口与运维手册
- [agent_dsh/README.md](agent_dsh/README.md) — 红色小牛 Agent 架构与接口

## 版本管理

分支策略与提交规范见 [.codebuddy/rules/git-workflow.md](.codebuddy/rules/git-workflow.md)（**权威**）；
版本号与备份策略见 [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md)。

## 注意事项

- **仅限本地原型**：deepseek-harness（dsh）为预览版，接口可能变动，禁止公网暴露服务。
- 快照与会话→Skill 绑定存 dsh 进程内存，重启丢失（Skill 文件本身落盘持久化）。
- 未开启 shell / 文件执行能力；自定义工具只做 HTTP（回连 FastAPI）与内存读取。
- 数据源均为公开接口，反爬/改版可能导致个别来源失败，后端已做优雅降级，不影响整体功能。

## 策略评分与复盘（v2）

- `frontend/shared/analysis-engine.js` 计算市场温度、候选评分、正反证据与数据质量；生成信号时只读取目标日及之前的数据。
- 历史复盘按后续第 1/3/5/10 个已导入数据日的同股价格计算，缺价、出池和样本不足均不填补；不包含交易成本、复权和停牌处理。
- 每日分析快照保存在 `stockPool.analysis.v1`，导出备份时会与股票池数据一并导出。
- Skill v2 支持 `strategyType`、`parameters`、`riskRules` 和 `ruleContent`，仍兼容旧版 Skill。
- 个股调研同时返回证据 ID、来源链接、发布时间、采集时间、事件标签和数据源覆盖状态。

测试：`cd agent_dsh && npm test`；后端：`cd backend_fastapi && venv\Scripts\python.exe -m unittest -v`。

## License

[MIT](LICENSE)
