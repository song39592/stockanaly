# P0-2 布林带 / RSI / KDJ / CCI 超卖反弹（均值回归）方案

> 状态：**方案已定，V1 待实现**。按 `todo/` 纪律先写方案再落代码。
> 建立于 2026-12-22。来源：`todo/strategy-candidates.md` P0-2。

## 一、要验证什么

超卖反弹是「跌过头之后的修复」，与 P0-1 的趋势跟踪完全相反：
趋势策略怕震荡，均值回归怕单边下跌。四种信号（BOLL 下轨 / RSI / KDJ / CCI）
常被并列提及，但口径与阈值完全不同，**混着说等于没说**。本方案把它们做成
`signal` choice，固定其他参数后可逐个单变量对照：

1. 同一池、同一区间，四种超卖信号谁在严格成交口径下还有剩余 alpha；
2. 「趋势过滤必备」是否成立——单边下跌里抄底是否会持续亏损；
3. 状态机 + 组合权重能否避免「每天换一批超卖票」的高换手陷阱。

不做财报/分钟/做空；不预设任何收益结论。

## 二、单一来源：先下沉，再实现策略

| 序列 | 现有实现 | 下沉后 |
|---|---|---|
| BOLL | `indicators/boll.py` 内联 rolling mean + std(ddof=0) | `formulas/oscillators.py::boll_series` |
| RSI | `indicators/rsi.py` 内联 Wilder `ewm(alpha=1/period, adjust=False)` | `formulas/oscillators.py::rsi_series` |
| KDJ | `indicators/kdj.py` 内联 RSV + 固定 1/3 平滑 | `formulas/oscillators.py::kdj_series` |
| CCI | **无指标实现** | `formulas/oscillators.py::cci_series`（仅策略使用） |

依赖方向 `indicators → formulas ← strategies`。三个指标文件改为只做展示包装
（与 `indicators/macd.py` 同样的改法），数值必须逐位一致——`_golden.json`
覆盖 BOLL/RSI/KDJ，无需更新基准；跑 `python -m indicators.golden` 验证。
CCI 不新增副图指标（无展示需求），但内核仍只有一份，不是策略内联。

CCI 口径（经典定义，别用等价的近似）：
`TP=(high+low+close)/3`，`MA=rolling(period).mean(TP)`，
`MD=rolling(period).mean(|TP−MA|)`（窗口内逐点对**各自窗口均值**的绝对偏离），
`CCI=(TP−MA)/(0.015×MD)`。MD=0 时置 NaN（不猜）。

## 三、信号口径（逐条写死）

`signal` 选中一种，判定用 ≤ t 的数据；引擎 t+1 执行。

| signal | 序列 | 超卖 | 入场（超卖后回升） | 退出 |
|---|---|---|---|---|
| `boll` | 中轨/上下轨 | `close[t] ≤ lower[t]` | `close[t] > lower[t]` 且 `close[t-1] ≤ lower[t-1]` | `close[t] ≥ upper[t]` |
| `rsi` | RSI | `RSI[t] < oversold` | `RSI[t] ≥ oversold` 且 `RSI[t-1] < oversold` | `RSI[t] ≥ overbought` |
| `kdj` | K / D / J | `K[t] < oversold` | `K[t] ≥ oversold` 且 `K[t-1] < oversold` | `K[t] ≥ overbought` 或 K 下穿 D（死叉） |
| `cci` | CCI | `CCI[t] < cci_level` | `CCI[t] ≥ cci_level` 且 `CCI[t-1] < cci_level` | `CCI[t] ≥ cci_exit` |

* **状态**：入场事件进入多头、退出事件离开，中间**持有**（不是每日重选）。
  事件驱动推进状态数组，不做逐票逐日 Python 循环。
* **趋势过滤（默认开）**：入场要求 `close[t] > MA(trend_period)[t]`；
  已持有票跌破该均线也退出——TODO 明确「单边下跌中持续抄底亏损，趋势过滤必备」。
* **排序强度** = 距中轴的距离（持有期持续可算）：
  BOLL `|mid−close|/mid`、RSI/KDJ `|50−值|/50`、CCI `|CCI|/100`。
  同强度按代码列序 stable 排序，结果可复现。
* **组合**：当日处于状态的票按强度降序取前 `top_n`，等权 `position/len(picks)`；
  掉出显式 `weight=0`（空候选也不能提前 continue，否则同日全退卖单丢失）。

## 四、参数（前端自动渲染）

| 参数 | 默认 | 范围 | 生效信号 |
|---|---|---|---|
| `signal` | `rsi` | boll/rsi/kdj/cci（choice） | 全部 |
| `period` | 14 | 2..120 | 当前信号的窗口（经典值：BOLL 20 / RSI 14 / KDJ 9 / CCI 14） |
| `boll_mult` | 2.0 | 1..4 | boll 上下轨倍数 |
| `oversold` / `overbought` | 20 / 80 | 1..50 / 50..99 | rsi、kdj |
| `cci_level` / `cci_exit` | −100 / 100 | −300..0 / 0..300 | cci |
| `top_n` / `position` | 20 / 1.0 | 1..200 / 0.1..1.0 | 全部 |
| `use_trend_filter` | `yes` | yes/no（choice） | 全部 |
| `trend_period` | 200 | 20..500 | 全部 |

## 五、实施文件

| 文件 | 职责 |
|---|---|
| `formulas/oscillators.py` | 四个序列内核 + `reversion_states` 状态机（纯计算） |
| `indicators/boll.py` / `rsi.py` / `kdj.py` | 改为调用内核，只做展示包装 |
| `strategies/mean_revert.py` | id=文件名、`version="1"`；组合构建 + 整组重发 + ST 前置过滤 |
| `test_mean_revert.py` | 单一来源逐位一致 + 四种信号 + 状态机 + 权重契约 + ST 过滤 |

ST 前置过滤复用 `strategies/core/st_filter.py`：勾了 ST/*ST 且 `block` 档时，
在排名/截断前剔除新买入候选，已持有票不受影响。

## 六、验证路径（按 `data-analysis.md`）

1. 单测：`test_mean_revert` 全绿；`python -m indicators.golden` 逐位一致；
   `python -m unittest test_conventions` 通过。
2. **四种信号横向对照只算「同池同参」的描述性比较**，不算单变量 A/B
   （信号本身不同）；趋势过滤开关是干净单变量 A/B。
3. 三道闸：同参两次逐位一致、口径与版本一致、只看夏普/回撤/换手/资金效率。
4. 排序取子集必须做同池打乱排序 + 换池重复；换区间看行情依赖。
5. 未过验证前：观察级、不设默认。

## 七、已知限制

* 单边下跌中超卖钝化（RSI/KDJ 在低位反复钝化）→ 趋势过滤缓解但不消除。
* 四种信号高度相关，不能当成四个独立策略叠加算分散化。
* 日线 OHLCV 口径；无财报、无分钟数据，不做财报型反转。
* 参数比 P0-1 多（信号专属阈值），切换 `signal` 后须单独调参，不能直接横比默认值。
