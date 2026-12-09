# 设计：显式资金 + 股数口径（替换统计层默认口径）

> 状态：**已实现（2026-12-09）**。本文从「设计稿」改写为「实现定稿 + 推导依据」。
> 目标 = 修掉「卖出改开盘」公式缺陷的**根因**（权重目标金额口径不便表达
> 「部分仓位在开盘卖出」），并让引擎更贴近实盘。
> 口径版本：`stats.EXECUTION_PROFILES`（默认档 `schema_version=5`，
> `equity_model="shares_cash_next_open_open_strict_fill"`）；
> `universe.SPEC_VERSION` 不动（范围口径没变）。
>
> ⚠️ **旧报告（权重口径，schema_version 2/3/4）与新报告不可直接对比**。

## 一、为什么要换口径（不是「换个写法」，是三个具体缺陷）

### 缺陷 1：卖出价因子公式写错，且**难以写对**

现口径（权重目标金额）下，「被卖出的那部分吃哪个收益因子」要靠代数推导：

```python
sell_ret = OC[t] * (1.0 + R[t]) - 1.0    # ← 错，正确是 (1+R)/OC
```

`OC = close/open`、`1+R = close/close_prev` → 正确因子是 `open/close_prev`，
需要**除以** `OC` 而不是乘。写成乘法就把「开盘→收盘」的涨幅重复算了一遍
（实测虚高 +2.9%/笔，真实值 −2.1%/笔）。

**根因**：权重口径下「卖出价」不是一个可直接用于现金流的东西，
只能翻译成收益因子 —— 翻译过程极易出错（已有单测因为只断言「两档不同」而全绿）。

### 缺陷 2：整手约束的余款**凭空消失**

现口径买入金额 = `Δ权重 × 净值`，**不按股数**。整手约束在逐笔明细里事后才算：

```python
sh = int(amt / (px * lot_size)) * lot_size    # stats.py:1477
```

实测 **100% 的买入都留有不足一手的余款**（`buy_notional − shares×buy_price`
中位 629 元，100% 小于一手金额）。这部分钱在引擎里：
- 净值层面按**全额**参与收益（当成了已投出去）
- 但实际一股没买 → **凭空消失**

### 缺陷 3：没有现金约束，卖出所得能否当日再用是隐含的

现口径下买入额与卖出额各自独立计算，**不存在现金账户** → 「卖出所得当天能不能
再买入」这个问题在引擎里**无法表达**。

## 二、新口径的定义

### 2.1 记账单位

| 项 | 现口径（权重目标金额） | 新口径（显式资金+股数） |
|---|---|---|
| 持仓 | `W[t][j]`（目标权重） | `shares[j]`（**实际股数**，整手） |
| 现金 | 无（隐含在净值里） | `cash`（**显式现金余额**） |
| 买入额 | `Δw × nav_prev` | `目标股数 × 成交价`，余款留现金 |
| 卖出额 | `sell_w × nav_pre_cost` | `卖出股数 × 成交价` → 进现金 |
| 净值 | `nav[t] = nav[t-1]×(1+gross) − cost` | `nav[t] = cash[t] + Σ shares[j]×close[j]` |

### 2.2 每日递推（执行日 t）—— 实现定稿

```
0. 除权先行：送转股加股 + 现金分红到账（必须先于成交）
1. 开盘口径总资产：nav_open = cash + Σ shares[j] × 开盘价
     （不可交易持仓按最后有效收盘价估值）
2. 目标股数（信号日 t-1 的目标权重 W[t]，已右移）：
     target_shares[j] = floor(W[t][j] × nav_open / 成交价[j] / lot) × lot
     → 目标市值与目标股数**同一基准**（不用事后修正）
3. 与实际持仓比较 → buy_shares / sell_shares（买入整手；卖出可零股）
4. 成交（默认档）：**先卖后买**，都在执行日开盘价
     卖出：cash += sell_shares × 开盘价；shares −= sell_shares
     买入：cash −= buy_shares × 开盘价；shares += buy_shares
5. 收盘估值：nav[t] = cash + Σ shares[j] × 未复权收盘价
```

**买入价 = 卖出价 = 执行日开盘价**（默认档）→ 同一价格点 → 卖出所得当日即可用
→ 同日买卖**严格无前视**。不改变「信号日收盘算、次日执行」的时序。

**每日再平衡到目标**：每个执行日都按当日目标权重重算目标股数 →
非调仓日也会因价格漂移产生微调（换手与成本随之上升）。
这是**口径选择**（用户 2026-12-09 定），不是 bug → 与旧口径不可比（版本号体现）。

### 2.3 价格口径：**必须用未复权价（raw）**

- 股数按**未复权价**算（整手约束只在真实价格下有意义）。
- 现金是**真实金额**（未复权价 × 股数）。
- 市值 = `shares × 未复权收盘价` = 真实现金 + 真实现货市值 → **与实盘账户一致**。
- hfq 价只用于**策略信号**与**基准曲线**（消除除权跳空）。

⚠️ **除权（送转/分红）必须处理**：除权日股数会变（10 送 3 → 股数 ×1.3），
现金会变（分红到账）。否则市值会在除权日凭空跳变。
- 送转股：`shares ×= (1 + bonus_per_10/10 + transfer_per_10/10)`
- 现金分红：`cash += shares × cash_per_10/10`（**按除权前股数派** → 先派现再加股）
- 数据源：`bars/factors.db` 的 `dividends` 表（`bonus_per_10` / `transfer_per_10` /
  `cash_per_10`）—— 已在库里，**无需新增取数**。
- ⚠️ **只认「已实施」的记录**（`progress == "实施"`）：预案 / 股东大会通过的记录
  除权日在**未来** → 提前调整股数 = **前视偏差**。

### 2.4 「卖出所得当天能不能用」—— 显式表达

新口径下 `cash` 是真实余额，因此这条**自动成立且可验证**：
- 卖出在**开盘**（默认档 `sell_mode=open`）→ 所得当日开盘即到账 → **当天可买**；
  引擎的日内顺序是**先卖后买**（同一价格点）→ 同日买卖不产生「钱未到账」的问题。
- 卖出在**收盘**（备选档 `sell_mode=close`）→ 所得当日收盘到账 → 当日买入只能用
  昨收结转的现金 → 引擎的日内顺序变成**先买后卖**。

⚠️ 这会改变策略行为：旧口径下买入额与卖出额独立、隐含「资金无限可用」，
新口径下买入受**现金余额**约束 → 若当日买入额 > 现金，按**比例**缩减买入
（旧口径下这不可能发生）。
→ **这是本口径变更最大的行为差异，必须在报告里显式声明**：
  metrics 新增 `cash_capped_buys` / `cash_capped_shares` / `cash_blocked_buys`，
  flags 新增 `cash_constraint`。

## 三、数据依赖：raw 价要覆盖到「所有持仓过的票」

### 3.1 现状约束

`backtest.py:299-315`：`raw_by_code` **只取权重变动过的票**
（`base.diff_trades(positions, sig_index).keys()`），全市场取 raw 会把内存推向 2GB。

### 3.2 关键结论：**显式股数不需要额外取数**

「持仓过的票」⊆「权重变动过的票」——
**建仓本身就是一次权重变动**（0 → w），所以凡是持仓过的票必然在 `changed` 集合里。

→ 显式股数口径下，逐日估值需要的「持仓票的收盘价」全部可得。**开销确实不大**
（用户判断正确）：不新增取数、不新增矩阵，只把 `W` 矩阵换成 `shares` 矩阵
（同为 T×C，`float32` → `int32` 反而更省）。

⚠️ 但有一处要改：`raw_by_code` 现在是「变动过的票 × 全区间」，
显式股数需要「持仓期间每日都有收盘价」→ 现有取数已是全区间 ✓，但要确认
`data.load_bars_raw_for` 返回的 `close` 列覆盖 `common` 全部日期。

## 四、要改的代码位置

| 文件 | 改什么 |
|---|---|
| `strategies/core/stats.py` | 核心：新增显式股数净值递推；`W` → `shares`；成本按实际成交额算；除权处理；现金约束；逐笔明细改为按股数与真实成交额 |
| `strategies/core/backtest.py` | `raw_by_code` 取数范围确认/扩展；传 `dividends` 数据 |
| `core/price_store.py` 或新模块 | 读 `factors.db` 的 `dividends`（送转/分红） |
| `strategies/core/stats.py`（`sell_ret`） | 删掉错误公式（新口径不再需要「卖出部分吃哪个因子」） |
| `backend_fastapi/test_sell_mode.py` | 补数值断言（当前只有「两档不同」的弱断言） |
| 新增 `backend_fastapi/test_shares_model.py` | 显式股数口径的单测（现金+股数闭环、余款留现金、除权、送转股） |

## 五、版本号方案（已落地）

**唯一登记表**：`stats.EXECUTION_PROFILES` —— 「买入价口径 × 卖出价口径 →
(schema_version, equity_model)」。

| 买入档 | 卖出档 | schema_version | equity_model |
|---|---|---|---|
| `open`（默认） | `open`（默认） | **5** | `shares_cash_next_open_open_strict_fill` |
| `open` | `close` | **6** | `shares_cash_next_open_close_strict_fill` |
| `limit_trigger` | `open` | **7** | `shares_cash_next_limit_trigger_open_strict_fill` |
| `limit_trigger` | `close` | **8** | `shares_cash_next_limit_trigger_close_strict_fill` |

| 位置 | 改前 | 改后 | 说明 |
|---|---|---|---|
| `stats.EXECUTION_PROFILES` | 无（散落在 `compute` 的 if/else） | **登记表** | 唯一实现；报告与统计层都从这里取 |
| `stats.SCHEMA_VERSION` | 3 | **5** | 默认档；⚠️ **旧号 4 已被历史报告占用**（旧权重口径 + 开盘卖那批）→ 新口径从 5 起，**绝不复用** |
| `stats.EXECUTION_MODEL` | `weight_next_open_close_strict_fill` | **`shares_cash_next_open_open_strict_fill`** | 新口径名（报告靠它自证） |
| `universe.SPEC_VERSION` | 2026-11-23.a | 不变 | 范围口径（池子/剔除）没变 |

⚠️ `metrics.schema_version` 是**报告可比性**的依据 → 递增后
**所有历史报告不可与新报告直接对比**（这正是我们要的：口径变了就该显式）。

## 六、验证清单（状态）

1. ✅ **现金+股数闭环**：任意一天 `nav[t] == cash[t] + Σ shares[j]×close[j]`
   → `test_engine_shares_caliber.py::TestCashSharesClosure`
2. ✅ **逐笔自洽**：`buy_notional == shares × 成交价`（不再有余款缺口）
   → 同上 + `test_stats_fill`
3. ✅ **整手**：`shares % lot_size == 0`；不足一手的余款留在 `cash`
   → `test_shares_model.py`
4. ✅ **除权**：送转股日股数按比例变化、现金分红到账、净值**不跳变**
   → `test_engine_shares_caliber.py::TestExDividendNoJump`
5. ✅ **先卖后买**：同日卖出所得当日可用（默认档买卖同一开盘价点）
   → `test_engine_shares_caliber.py::TestSellBeforeBuy`
6. ✅ **现金约束**：钱不够 → 按比例削减 + 显式计数（不静默）
   → 同上 `test_cash_constraint_scales_down_buy`
7. ✅ **引擎确定性**：同参数两次跑，净值逐位一致
   → `test_engine_shares_caliber.py::TestEngineDeterminism`
8. ✅ **全量单测**：333 项；基线唯一失败仍是既有的
   `test_market_symbol.test_whole_universe_agrees`（市场前缀判定，与引擎无关）
9. ⏳ **新口径下重跑 JWZZ 族**（hold / cross / limit_pre）→ 落新结论文档
   （**属用户操作**，本次不跑）

## 七、风险与已知影响

| 风险 | 影响 | 缓解 |
|---|---|---|
| **现金约束改变策略行为** | 「开盘卖的钱当天能用」从隐含变成显式 → 日重排策略（`jwzz_cross`）的行为会明显变化 | 报告显式声明（`cash_constraint` flag）；用「买入股数被现金约束削减」的计数暴露（metrics） |
| **每日再平衡提高换手** | 非调仓日也因价格漂移产生微调 → 成本上升 | 口径选择（用户定），已写入 `schema_version` 与文档；跨口径数字不可直接对比 |
| 除权数据缺失 | 若某票的 `dividends` 记录缺失 → 除权日市值跳变 | 实测 300 只抽样 181 次除权跳变 **漏记 0 次**；`dividends` 表覆盖 1991-04 ~ 2026-10；缺失时该票进 `no_raw_price` 告警口径（显式可见，不静默） |
| 全量历史报告作废 | 旧报告不可与新报告对比 | 这是口径变更的应有之义；旧报告归档 |
| 内存 | `shares` 用 **numpy 数组**（T×C int64 ≈ 8 bytes/格） | 全市场 5559 只 × 700 天仍秒级（dict 记账会掉到分钟级） |

## 八、实施状态

1. ✅ 显式股数记账层（`shares_model.py`，数组化）
2. ✅ 统计层改写为显式股数 + 现金口径（`stats.py`）
3. ✅ 逐笔明细改为成交事件同源（`trades_shares.py`）
4. ✅ 除权数据接入（`price_store.list_dividends_for` → `data.load_dividends_for`
   → `stats._load_ex_dividends`，只认「已实施」防前视）
5. ✅ 下游默认口径同步（API / 启动器 / 版本号登记表）
6. ✅ 单测按新口径独立重算 + 新增专项测试
7. ✅ 文档同步（README / ARCHITECTURE / changelog / 本文）
8. ⏳ **重跑 JWZZ 族** → 落新结论文档（**属用户操作**）
