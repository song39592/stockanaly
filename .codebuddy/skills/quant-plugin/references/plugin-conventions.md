# 三包插件判据速查

> **速查，不是权威**。权威是各包 `ARCHITECTURE.md`：
> - 指标 → `backend_fastapi/indicators/ARCHITECTURE.md`（§8 新增指标步骤）
> - 策略 → `backend_fastapi/strategies/ARCHITECTURE.md`（「新增一个策略」）
> - 筹码 → `backend_fastapi/chipformulas/ARCHITECTURE.md`（§7 新增公式步骤）
>
> 口径 / 版本纪律 → `.codebuddy/rules/data-analysis.md` 第一部分 §四。

## 注册判据（三包不同）

| 包 | 装饰器 | id 规则 | 手动改 `__init__.py` |
|---|---|---|---|
| 指标 | `@indicator` | **与文件名无关**，显式指定 | 否，包加载自动扫描 |
| 策略 | `@strategy` | **文件名即 id** | 否 |
| 筹码公式 | `@chip_formula` | **id 必须等于文件名** | 否 |

三包共用 `core/registry_scan.py` 的机械骨架（遍历 / 强制重导入 / 单注册校验 / 报告组装 / 缓存），但判据各包自理——不要套另一包的 id 规则。

## 分层与依赖方向（硬约束）

```
core/（基础设施，底部）
  → features/（业务子包）
    → 插件包（indicators/ strategies/ chipformulas/）
      → 顶层路由壳
```

- 依赖**单向**，底层不 import 上层
- 共用的纯计算放中立包 `formulas/`：依赖方向恒为「指标 → formulas ← 策略」
- ⚠️ 不要把共用内核塞进语义专属包（如 `chipformulas/core/` 放非筹码的东西）
- 顶层 `config.py` / `db.py` / `price_store.py` 是**旧路径别名**，用 `sys.modules`，不是 `import *`（补丁静默失效）

## 抽象判据（什么时候下沉共用内核）

- 同一口径被复制 N 遍 → **该抽**，抽成单一来源（`formulas/` / `core/`）
- 底层 API 长得像但语义各异 → **默认不抽**
- 问一句：这批调用点共享同一条「必须同时满足」的约束吗？共享才抽
- 13 行工厂 + 21 个调用点 → 值得；200 行新层 + 80 个调用点 → 慎重

## 必做清单（漏了会静默出错）

| 场景 | 必做 | 漏了的后果 |
|---|---|---|
| 新建指标 / 改指标计算逻辑 | `python -m indicators.golden --update` | `test_indicators_golden` 失败；「改一个坏一片且无声」 |
| 策略逐票跳过 | `data.record_skip(code, 原因)` | 报告口径失真，静默跳过查不出来 |
| 策略每个调仓日 | 输出完整目标组合，`weight ≥ 0`、`Σweight ≤ 1` | registry 校验拦截 |
| 改统计口径（阈值 / 剔除特征 / 基准日） | bump `universe.SPEC_VERSION` | 两份报告不可比却无法识别 |
| 改策略算法 / 参数默认值 | bump `@strategy(version=...)` | 同上 |
| 新增量纲为「价」的日线列 | 同时进 `core/bars_schema.py::PRICE_SCALED_COLUMNS` | 复权缩放漏列，算出两个数 |

## 黄金基准机制

- `indicators/_golden.json` 入库，记录每个指标的数值基准
- `test_indicators_golden` 比对现算值与基准
- 报错「新增指标 xxx：未登记数值基准」= 漏跑 `--update`
- ⚠️ 只有指标包有 golden；策略 / 筹码靠注册校验 + 报告口径版本
