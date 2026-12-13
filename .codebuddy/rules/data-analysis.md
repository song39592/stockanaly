---
description: 回测实验纪律：实验走生产编排层、三道闸、按形态适用对照、口径与版本、判据速查与工具
alwaysApply: true
enabled: true
---

# 回测实验纪律

> 只管「要跑实验时」怎么跑。读已落盘报告见 `report-analysis.md`。
> 展开佐例与数字 → `docs/backtest-credibility.md`；报告字段 → `backend_fastapi/README.md`。
> ⚠️ JWZZ 旧口径结论已作废（`docs/archive/jwzz-*`），勿引用；现行结论看 `docs/README.md`。

## 一、执行路径

- 对照实验 / 探针脚本**一律走 `backtest.run_backtest`**；
  禁止直调 `strategies.xxx` + `stats.compute`（漏 `universe.filter_available` 与严格成交模型）。
- 自查信号：逐笔出现 `buy_price=None` / `shares=0` → 放宽口径，结果作废。

## 二、结论前三道闸

1. **引擎确定性**：同参数同区间跑两次，净值与笔数逐位一致；爆仓路径剔除。
2. **口径同版**：`spec_version` / `spec_signature` / `strategy.version` / `pool_signature` 全一致；
   同指纹不等于同池子。
3. **指标可比**：只看夏普 / 每单位动用资金收益 / 最大回撤 / 换手，**不看总收益**。

## 三、必做对照（按策略形态）

- **排序取子集策略**（有 `top_n` / 候选排序）：做同池打乱排序，分开集中度与选股质量；候选池要够宽。
- **全量信号策略**（信号等权、无排序取舍）：打乱排序**不适用**（顺序只进元数据、不改目标权重）；用同参复现+换池重复+集中度检查替代，报告写「不适用+原因」。
- **换池重复**：固定策略/参数/区间换池 N 组，报分布不报单值。

## 四、口径纪律

- 改统计口径 bump `universe.SPEC_VERSION`；改策略算法 / 默认值 bump 该策略 `version`。
- 剔除规则影响单独量化；集中度看逐笔 / 逐票贡献。
- 「一个条件值多少钱」走两个独立回测对照，不做引擎影子账本。
- 版本机制 → `backend-conventions.md` §三。

## 五、判据速查

| 现象 | 结论 |
|---|---|
| 实验收益远高于生产口径 | 漏 `raw_by_code`，结果作废 |
| 同参数两次不同 | 引擎不确定，先修引擎 |
| 排序取子集时打乱收益几乎不变 / 掉数量级 | 排序无价值（先排 bug）/ 排序是真 alpha；全量信号策略不适用 |
| 换池差两个数量级 | 单次结果是抽样产物 |
| 换区间夏普大幅下滑 | 行情依赖，做状态过滤 |
| 勾了剔除却不在 `dropped` | 外部数据没取到 → 停止，别当「本来就没有」 |

## 六、工具

- `scripts/jwzz_prod_probe.py`：生产口径对照脚本（`ab` / `shuffle` / `pool` / `period`）。
- `scripts/jwzz_shuffle_probe.py`：旧版放宽口径，数字不可引用。
