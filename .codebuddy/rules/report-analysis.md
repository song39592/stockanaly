---
description: 报告分析纪律：只读已落盘报告、可比性与完整性检查、多维指标与阶段拆分、样本下限、归因与结论落盘
alwaysApply: true
enabled: true
---

# 报告分析纪律

> 只管「读已落盘报告」。要跑实验见 `data-analysis.md`。
> 展开细节与佐例 → `docs/backtest-credibility.md` §七。
> ⚠️ **JWZZ 族旧口径结论已作废归档**（`docs/archive/jwzz-*`）→ **勿引用其数字**；
> 新结论落 `docs/jwzz-*.md`（现无）。

## 一、任务边界

- 只读 `REPORTS_DIR` 下 `backtest-*.json` + `index.json`；**不自行启动回测 / 探针**。
- 单测可直接跑；可写只读临时脚本，标「待清理」用完即删，不写报告文件。
- 请用户补跑必须给全参数：策略 id、区间、池子 / 剔除、开关、seed、是否同口径。

## 二、可比性与完整性

- 逐项核对：`schema` / `spec_version` / `spec_signature` / `strategy.version` / `pool_signature` /
  区间 / 成本 / `initial_capital` / `limit_open_policy` / `abnormal_filter` / `max_buy_price`。
- **列全差异清单再分析**；唯一变量才能归因，多变量同时变只能分别描述或请用户单变量补跑。
- 完整性：任务完成、`errors` / `data_errors` 为空、`build_failures.shown` vs `count`
  是否截断、`equity` 覆盖声明区间。

## 三、指标口径

- 总收益只作参考；主看夏普 / 回撤 / 资金效率 / 换手 / 笔数 / 阶段拆分。
- `equity_benchmark` 是**等权全池**基准；逐笔 `ret` **不是**单票真实盈亏。
- **阶段拆分必做**；整体与分段冲突以分段为准。收益与夏普背离时两者都写。
- 低笔数段：策略主动空仓是择时 alpha，不是样本缺陷；数据缺失才算不足。

## 四、样本下限

- 单份 <1000 笔：只描述，不下「有效 / 无效」判断。
- 跨报告 <3 份同口径：只说「这一组的观察」。
- 池 <500 只或候选不足 `top_n × 3`：不做打乱排序结论。
- 爆仓 / 净值变负：不纳入绩效对比，但仍可做失败案例诊断（只看破产前行为，不引用收益率）。

## 五、归因与结论

- 多开关按 `feasibility.build_failures.reason` 分组各算各的；前置条件不成立写「本组该条件未生效」，
  不要求补跑。
- 下结论前主动找反面证据；找不到也写「已查过 X 方向，未见反证」。
- 结论落文档：JWZZ → `docs/jwzz-<策略>.md`（**现无**，待重跑新建）；方法论 →
  `docs/backtest-credibility.md`；字段变更 → `docs/changelog.md`。同一数字只在一处维护。
- 三档措辞：已验证 / 观察 / 推测；标注报告名、口径版本、样本量、分析日期。
- 结尾给下一步：调参数 / 换策略 / 接受现状 / 补证据（补跑给全参数）。
