# P2-1 Alpha191 价量因子 TopN 选股方案

> 状态：**V1 已实现，首轮已回测**（报告见 `docs/alpha191-report.md`）。按 `todo/` 纪律先写方案再落代码。
> 建立于 2026-12-22。来源：`todo/strategy-candidates.md` P2-1。

## 一、要验证什么

Alpha191 是国泰君安 2017 年《基于短周期价量特征的多因子选股体系》里的 191 个
日频价量表达式。本项目只取 TODO 指定的四个入门因子，验证：

1. 四个因子在严格成交口径（T+1、涨跌停/ST、整手、真实成本）下是否还有排序能力；
2. “进入 Top12 买、跌出 Top36 卖”的滞回能否降低纯 TopN 每日重排的高换手；
3. 四因子合成是否只是同一批价量信号的换皮——需做单因子对照与相关性诊断。

**不预设收益结论**，不做因子挖掘/中性化/ML（那是另一量级工程）。

## 二、因子公式（原文逐条锁定）

来源：JoinQuant `alpha191` 因子字典与 BigQuant《Alpha191因子构建公式》交叉核对，
两处文本一致。函数名按原文保留：

| 因子 | 原始公式 |
|---|---|
| `alpha_043` | `SUM((CLOSE>DELAY(CLOSE,1)?VOLUME:(CLOSE<DELAY(CLOSE,1)?-VOLUME:0)),6)` |
| `alpha_045` | `(RANK(DELTA(((CLOSE*0.6)+(OPEN*0.4)),1))*RANK(CORR(VWAP,MEAN(VOLUME,150),15)))` |
| `alpha_016` | `(-1*TSMAX(RANK(CORR(RANK(VOLUME),RANK(VWAP),5)),5))` |
| `alpha_052` | `SUM(MAX(0,HIGH-DELAY((HIGH+LOW+CLOSE)/3,1)),26)/SUM(MAX(0,DELAY((HIGH+LOW+CLOSE)/3,1)-LOW),26)*100` |

算子口径（必须写死，否则不同实现会算出四个数）：
- `DELAY(x,n)=x.shift(n)`；`DELTA(x,n)=x−x.shift(n)`；
- `MEAN/SUM/TSMAX` 为逐票时间序列滚动，窗口不足 → NaN（不凑满）；
- `CORR(a,b,n)` 为逐票时间序列滚动 Pearson 相关，分母为 0 → NaN；
- `RANK(x)` 为**当日横截面百分位排名**（0~1），不是时间序列排名；
- `alpha_016` 的内层两个 `RANK` 与外层 `RANK` 都是横截面；`CORR/TSMAX` 仍是时间序列；
- `alpha_052` 分母为 0 → NaN，不猜、不填 0。

### VWAP 单一来源

`VWAP = amount / (volume × 100)`（`volume` 单位是手），`amount<=0` 或缺失时回落
`(H+L+C)/3`。现有 `indicators/data.py::get_vwap` 已是这个口径；本方案把它抽成
`formulas/market.py::vwap_series`（同时支持 Series 与 DataFrame），
`indicators/data.py` 改为调用同一函数。依赖方向 `indicators → formulas ← strategies`，
避免策略里再抄一份 VWAP。`amount` 由 `core/bars_schema.py` 保证随复权因子缩放，
与 `close` 同口径。`python -m indicators.golden` 必须逐位一致。

## 三、因子合成与组合规则

### 横截面打分

1. 四个因子逐日算原始值；
2. 每个因子当日做横截面百分位排名 `RANK`（含 NaN 的票当日不参与）；
3. 四个排名**等权平均**成 `score ∈ [0,1]`，越大越靠前；
4. 同分按代码序 stable 排序，结果可复现。

不做行业/市值中性化、不去极值（TODO 明确先不做）；这是已知限制，不是"已验证因子"。

### 滞回 TopN

记 `top_n` 默认 12、`exit_mult` 默认 3（退出线 `Top36`）：

- 新买入候选：当日 `rank <= top_n`；
- 保留持仓：已在 `held` 且 `rank <= top_n*exit_mult`；
- 若"保留 + 新候选"超过 `top_n`，按 rank 升序（好排名优先）截断到 `top_n`；
- 掉出票显式发 `weight=0`，并在 `sell_meta.exit_type` 区分：
  - `factor_drop`：排名超过退出线（因子信号消失）；
  - `cap_drop`：仍在退出线内，但被更好的候选挤出 `top_n` 槽位。
- ST 前置过滤只作用于**新买入候选**；已持有票戴帽不被强制卖出。

组合权重：等权 `position/len(target)`，同日 `Σweight ≤ 1`；候选为空也发 0
登记调仓日（沿用 `rps_score.py` 的全量重发契约）。

## 四、参数（前端自动渲染）

| 参数 | 默认 | 范围 | 含义 |
|---|---|---|---|
| `top_n` | 12 | 1..200 | 目标持仓数（TODO 6~12） |
| `exit_mult` | 3 | 1..10 | 退出线 = `top_n × exit_mult` |
| `position` | 1.0 | 0.1..1.0 | 总仓位系数 |
| `factor` | `all` | all / alpha_045 / alpha_043 / alpha_016 / alpha_052 | 单因子诊断开关 |
| `rebalance` | 1 | 1..60 | 调仓间隔（数据日） |

`factor` choice 只用于单因子对照，不改变合成口径；默认 `all`。

## 五、实施文件

| 文件 | 职责 |
|---|---|
| `formulas/market.py` | 新增 `vwap_series`（与指标共用的唯一 VWAP 口径） |
| `indicators/data.py` | `get_vwap` 改调 `vwap_series`，数值逐位一致 |
| `formulas/alpha191.py` | 四因子 + 横截面 rank + 合成 score（纯 pandas 面板） |
| `strategies/alpha191_topn.py` | TopN 滞回选股 + 全量重发 + ST 前置过滤 + 退出类型落痕 |
| `test_alpha191_topn.py` | 因子公式、面板 rank、滞回、权重契约、ST、注册 |

⚠️ 性能纪律：全市场约 4000 只 × 725 日，面板矩阵一次算完；
逐日循环只做排序与组合组装，且复用 `checkpoint()`（样板 `strategies/rps_score.py`）。

## 六、验证路径（按 `data-analysis.md`）

1. 单测：四因子公式手算对拍、`vwap_series` 与旧 `get_vwap` 逐位一致、
   `indicators.golden` 逐位一致、`test_conventions`、`scripts/check-docs.ps1`。
2. **回测前先做因子诊断**：逐日 IC（`corr(score_t, ret_{t+1})`）与 5 分组单调性；
   只做只读探针，不把诊断收益当回测结论。
3. 回测后按排序取子集策略做三道闸：同参复现、换池重复、同池打乱排序；
   单因子 `factor` choice 做同池描述性对照。
4. 未过验证前：观察级、不设默认；不把四因子当四个独立 alpha 叠加。

## 七、已知限制

* 无行业/市值中性化，量价因子可能只是风格代理。
* `RANK` 用横截面百分位，与部分研报的"排序序号归一化"比例一致但并列值处理可能不同；
  本方案全程只用这一份口径，保证可复现。
* `alpha_045` 需要 150 日量均值 + 15 日相关，预热期比其它因子长；
  预热期内该因子 NaN，合成时按当日可用因子平均（若全部 NaN 则不产生候选）。
* 日线 OHLCV + amount 口径；无分钟数据，不做日内 Alpha191 变体。
