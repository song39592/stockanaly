---
name: quant-plugin
description: 新增或编辑量化插件（指标 indicators、策略 strategies、筹码公式 chipformulas）时使用。This skill should be used when users ask to add, create, modify, or debug a quant indicator, trading strategy, or chip distribution formula in backend_fastapi, or when they mention @indicator / @strategy / @chip_formula registration, golden baseline updates, or plugin validation failures. 不用于回测参数调整或报告分析。
---

# 量化插件新增与编辑

## 用途

在 `backend_fastapi/` 的三套插件包中新增或修改插件，并确保：口径正确、注册成功、数值基准同步、单测通过。三套包共用 `core/registry_scan.py` 的机械骨架，但**判据各包自理**——不要套用另一包的规则。

## 触发后第一动作：读权威文档

**必须读对应包的 `ARCHITECTURE.md`**，它是唯一权威；本 skill 只做流程编排，`references/` 里只有指针与判据速查，**不替代原文**。

| 用户意图 | 包 | 权威文档 | 新增步骤章节 |
|---|---|---|---|
| 指标 / 技术信号 | `indicators/` | `backend_fastapi/indicators/ARCHITECTURE.md` | §8 |
| 策略 / 选股逻辑 | `strategies/` | `backend_fastapi/strategies/ARCHITECTURE.md` | 「新增一个策略」 |
| 筹码分布公式 | `chipformulas/` | `backend_fastapi/chipformulas/ARCHITECTURE.md` | §7 |

三包都动时（例如把指标内核下沉到 `formulas/` 供策略复用），三份文档都要读。

## 工作流

### 1. 判定包与判据差异

先确认三套注册的**判据区别**（读 `references/plugin-conventions.md` 速查，原文以 ARCHITECTURE.md 为准）：

- 指标：`id` 与文件名**无关**，`@indicator` 显式指定
- 策略：**文件名即 id**
- 筹码公式：**id 必须等于文件名**

判错判据 = 注册静默失败或单注册校验报错。

### 2. 定位共用内核（防口径漂移）

写计算前先查 `formulas/` 是否已有同一口径的纯计算：

- 指标与策略共用 → 下沉到 `formulas/`，依赖方向恒为「指标 → formulas ← 策略」
- 非筹码的东西**不要**放进 `chipformulas/core/`
- 多个同类插件共用 → 放**不含装饰器**的辅助模块，各插件 import 它，不要让插件文件互相 import

判据见 `references/plugin-conventions.md`「抽象判据」；目录约束以 `backend-conventions.md` 为准。

### 3. 按权威步骤实现

严格按对应 ARCHITECTURE.md 的新增步骤做。每一步的**为什么**在原文里，不要跳步——尤其是：

- 策略逐票跳过必须 `data.record_skip(code, 原因)`，静默跳过会让报告口径失真
- 策略每个调仓日输出**完整目标组合**（`weight ≥ 0`、`Σweight ≤ 1`）
- 指标 `panel` 按**量纲**选，不是按图表类型
- 新文件**无需**手动改 `__init__.py`（包加载自动扫描）

### 4. 注册与数值基准（必做，漏了单测必挂）

新建文件或**改了任何指标计算逻辑**后，必须跑：

```powershell
.\venv\Scripts\python.exe -m indicators.golden --update
```

`_golden.json` 纳入版本控制；`test_indicators_golden` 比对现算值与基准，**任何指标数值变化都会让它失败**。这是防止「改一个、坏一片且无声」的唯一手段。

策略改算法 / 参数默认值 → bump 该策略 `@strategy(version=...)`；改统计口径 → bump `universe.SPEC_VERSION`。两者随报告落盘。

### 5. 验证（用脚本，不要手敲临时命令）

```powershell
.\venv\Scripts\python.exe .codebuddy/skills/quant-plugin/scripts/verify_plugins.py
```

脚本做三件事：① 列出三包已注册插件，确认新插件出现；② 跑 `test_conventions`（分层 / 阈值唯一 / 注册判据）；③ 检查 golden 基准文件存在且非空。

若报「新增指标 xxx：未登记数值基准」→ 回到步骤 4 补跑 golden。

### 6. 前端联调

- 指标：后端下发的 `styles` 颜色优先，前端保留硬编码兼容回退；颜色只接受 `#RRGGBB`
- 策略：前端「策略选择与编辑」页自动出现，无需改前端
- 筹码：给延伸指标传 `formula` 参数即可联动

## 资源

- `references/plugin-conventions.md` —— 三包注册判据 / 抽象判据 / 必做清单的速查表（**速查，不是权威**）
- `scripts/verify_plugins.py` —— 注册 + 约定 + golden 的固化验证脚本

## 纪律

- 改指标计算逻辑后不跑 golden 更新 = 直接让 `test_indicators_golden` 失败，不许跳过
- 不要把共用口径留在语义专属包里（如筹码包里放非筹码内核）
- 任何口径改动都要考虑报告可比性：改了统计口径 bump `SPEC_VERSION`，改了策略算法 bump `strategy.version`
- 实验纪律 → `.codebuddy/rules/data-analysis.md`；读报告纪律 → `.codebuddy/rules/report-analysis.md`；佐例 → `docs/backtest-credibility.md`
