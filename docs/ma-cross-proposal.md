# P0-1 双均线 + 量能过滤（趋势跟踪样板）方案与实现取证

> 状态：**V1 已实现、单测通过，未回测**。观察级，不设默认。
> 建立于 2026-12-22。来源：`todo/strategy-candidates.md` P0-1（QMT 案例强调「核心不是信号而是过滤和止损」）。

## 一、要验证什么

双金叉/死叉本身是趋势策略最基础的信号，单看它几乎没有信息量；
真正决定结果的是**过滤与退出**。本样板把工程骨架先立住，便于后续做单变量 A/B：

1. 「金叉买入、死叉卖出」在组合权重口径下的正确实现（状态机 + 整组重发）；
2. 金叉日的**放量确认**是否减少假突破；
3. 长期趋势过滤（价格是否在 MA200 之上）是否减少震荡市打脸。

不做财报、分钟、转债、做空；不深优化参数（5/20、20 日均量 ×1.5、MA200 均为经典值）。

## 二、口径（逐条写死）

| 项 | 口径 |
|---|---|
| 原始多头 | `MA(fast)[t] > MA(slow)[t]`；窗口未满 = 判不出来（不猜） |
| 金叉 / 死叉 | `bull[t] & ~bull[t-1]` / `~bull[t] & bull[t-1]`；首日 `bull[-1]=False` |
| 状态 | 金叉进入、死叉退出，中间**持有**（不是每日重选） |
| 量能过滤 | 金叉当日 `volume[t] > vol_mult × MA(volume, vol_ma_period)[t]`；默认开 |
| 趋势过滤 | 金叉当日 `close[t] > MA(trend_period)[t]`；默认关 |
| 过滤作用域 | **只作用于入场**：过滤不通过的金叉不建仓，等下一次金叉；已建仓票不再逐日验量，一直拿到死叉 |
| 目标组合 | 当日多头票按 `strength=|MA快−MA慢|/MA慢` 降序取前 `top_n`，等权 `position/len(picks)` |
| 排序稳定性 | 同 strength 按代码列序 stable 排序，结果不依赖 dict 顺序 |
| 卖出 | 死叉或跌出前 N → 显式 `weight=0`（引擎 diff 派生卖单） |
| 复权 | 策略取数用 `ctx.adjust`（回测默认 hfq）；成交量不随价格复权缩放，`vol_ratio` 与价格同日对齐 |
| 前视 | 所有判定只用 ≤ t 的数据；引擎在 t+1 执行（隔日成交口径） |

`slow <= fast` 时内核夹到 `fast+1`——双均线交叉要求快慢有序，静默夹取比反向金叉安全。

## 三、文件与单一来源

| 文件 | 职责 |
|---|---|
| `backend_fastapi/formulas/ma_cross.py` | 纯计算内核：金叉/死叉/状态/强度/量比；均线复用 `formulas.market.moving_average`，不在本内核另写 rolling |
| `backend_fastapi/strategies/ma_cross.py` | 文件名即 id，`version="1"`；由内核取状态，做组合构建、整组重发、ST 前置过滤 |
| `backend_fastapi/test_ma_cross.py` | 11 项单测 |
| `backend_fastapi/strategies/core/st_filter.py` | 复用既有 ST 前置过滤：勾了 ST/*ST 且 `block` 档时，在排名/截断前剔除新买入候选（`half` 档不剔）；已持有票不受影响 |

依赖方向：`strategies/ma_cross.py → formulas/ma_cross.py → formulas/market.py`。
指标侧没有双均线副图指标，本次不动指标、不动 `indicators/_golden.json`。

### 实现时避开的一个坑

`strategies/macd.py` 在候选为空时提前 `continue`；若全部持仓同日死叉，
那天的 `weight=0` 一条都发不出去 → 该日不进 `rebalance_dates` → 引擎继续持有（该卖没卖）。
本策略把「掉出显式发 0」放在空候选判断**之前**，`test_weights_and_hold` 锁死该行为。
⚠️ `macd.py` 的同类问题不在本次改动范围，未修。

## 四、参数（前端自动渲染）

| 参数 | 默认 | 范围 | 说明 |
|---|---|---|---|
| `fast` / `slow` | 5 / 20 | 2..120 / 5..250 | 短 / 长均线 |
| `top_n` | 20 | 1..200 | 持仓槽位上限 |
| `position` | 1.0 | 0.1..1.0 | 总仓位系数，同日 Σweight ≤ 1 |
| `use_volume_filter` | `yes` | yes/no（choice） | 金叉放量确认 |
| `vol_ma_period` / `vol_mult` | 20 / 1.5 | 5..120 / 1.0..5.0 | 均量窗口 / 放量倍数 |
| `use_trend_filter` | `no` | yes/no（choice） | 长期趋势过滤 |
| `trend_period` | 200 | 20..500 | 长期均线窗口 |

## 五、验证结果（实现取证，不是回测结论）

- `test_ma_cross` **11/11 通过**：金叉/死叉与持有连续性、过滤只作用于入场、
  趋势过滤正反例、choice 参数与注册、权重契约、top_n 上限、ST 前置过滤、空输入。
- `python -m unittest test_conventions`：5/5 通过（分层/阈值/入口单一性）。
- `python -m indicators.golden`：`=== 指标数值与基准完全一致 ===`，无需更新基准。
- 全量 `python -m unittest discover`：448 项，唯一失败是既存 `test_market_symbol`
  （`810011`/`810014` 三份前缀判定不一致），与本次改动无关，未授权修复。
- **未跑回测**：尚无绩效数字，不作任何「有效/无效」判断。

## 六、后续验证路径（按 `data-analysis.md`）

1. **单变量 A/B**：同池同区间，仅切 `use_volume_filter=yes/no`；再看趋势过滤开关（只动一个变量）。
2. **三道闸**：同参数两次逐位一致；口径/版本指纹一致；只看夏普、回撤、资金效率、换手，不看总收益。
3. **排序取子集**：同池打乱排序（把候选顺序打乱、观察是否只是选到同一批票）；换池 N 组报分布。
4. 若震荡市打脸明显，再考虑 ADX 确认 / 放大判定周期 / 降仓位；止损与 ATR 波动阈值留作 V2，
   本版刻意不做——先确认基础信号与过滤有没有 alpha，再叠加退出条件，否则无法归因。
