# 指标模块架构说明（新增指标前必读）

本目录实现技术分析指标。**任何人在此新增/修改指标前，必须通读本文件。**

---

## 1. 目标与范围（本期试点）

- **范围**：技术面指标（基于行情序列 OHLCV 派生）。基本面指标（PE/PB/ROE/分红/估值）本期**不做**，后续再扩。
- **计算方式**：实时计算、不落库。每次请求现算现返，无状态，不写 `indicators_store`。
- **呈现方式**：指标接口返回与 K 线同 `date` 序列的**标准化输出**，并声明自己放在哪个**面板**（主图叠加 / 下方副图；分布类 `dist` 复用主图价格轴，见 §6）。前端按面板分配渲染层。

---

## 2. 目录结构

```
backend_fastapi/indicators/
    __init__.py      包入口：暴露 compute() / list_indicators()，并自动扫描本目录完成注册
    ARCHITECTURE.md  本文件（新增指标前必读）
    data.py          【唯一数据入口】封装取数，指标只能从这里取行情
    base.py          指标注册机制（@indicator 装饰器）+ 统一计算入口 compute() + 标准化输出
    registry.py      把 REGISTRY 转成前端清单 list_indicators()
    scan.py          LOAD 校验（元数据 + 签名 + 合成数据自检）
    golden.py        【数值基准】自检：把每个指标的输出拍成快照，防数值回归
    _golden.json     数值基准快照（自动生成，纳入版本控制）
    <语义名>.py      指标实现文件 —— **一个指标一个文件**
```

> ⚠️ 本文件**不枚举具体指标**。有哪些指标、分别在哪个面板，以**运行时注册表**为准：
> ```python
> import indicators
> print([(i["id"], i["name"], i["panel"]) for i in indicators.list_indicators()])
> ```
> 文档里写死指标清单只会**过期**（加了指标忘了改文档，或改了文档忘了加指标），
> 而读代码的人未必分得出「文档没写」和「指标不存在」。规则写死、清单运行时查。

> 🆕 **指标与策略共用的计算内核**放在**中立包** `backend_fastapi/formulas/`：
> 它既不是指标、也不是策略、更不是筹码 —— 只是「一段被两处复用的纯计算」。
> 指标 import 它做**展示包装**，策略 import 它做**横截面选股**，
> 两边数值天然一致（`strategies/ARCHITECTURE.md` 的硬要求 —— 不得各写一遍）。
> 依赖方向恒为「指标 → formulas ← 策略」，**不存在反向依赖**。
> 详见 `formulas/__init__.py` 的「为什么要有这个包」。

> 🆕 **日线的标准列集合与复权缩放规则**由 `backend_fastapi/core/bars_schema.py` 统一定义
> （`STANDARD_BAR_COLUMNS` / `adjust_price_scaled_columns()`），指标与策略两侧共用同一份 ——
> 历史上各写一份，加一列要改两处、漏一处就静默失真（两边算出两个数，两边都不报错）。

> 本期**每个指标独立成文件**。文件名用**语义名**（snake_case，如 `macd.py` / `chip_cost.py`），
> `@indicator(id=...)` 用**大写缩写**（`MACD` / `COST` / `ECOST`）——
> **两者不必同名**（`macd.py` → `MACD` 早就是既有事实，`scan.py` 也明确写了这一点）。
> 新增指标时**只需新建一个文件**，`__init__.py` 会在包加载时**自动扫描目录**并 import 触发注册，
> 无需手动在 `__init__.py` 里 `from . import <id>`；`category` 仅作为注册元数据（前端分组用），不再是文件边界。
>
> 允许有**不含 `@indicator` 的辅助模块**（如 `rps_data.py`）：
> 放多个指标共用的计算内核，指标索引页会把它显示成灰字「辅助模块」。
> （若这份内核**同时**要被策略复用，放到中立包 `formulas/` 下 —— 见上。）

---

## 3. 核心约束（⚠️ 最重要）

1. **唯一数据入口**：`data.py` 是指标包内**唯一**允许 `import price_store`（以及将来任何外部源/akshare/网络）的文件。
   K 线本身不经它直连存储，而是调用 **`kline_service.get_bars()`**——
   全项目唯一的「取数 + 周期合样」出口，保证指标的输入与用户看到的 K 线是**同一个序列**。
2. **指标文件禁止直连外部**：`ma.py / macd.py / rsi.py` 等「**每个指标一个文件**」的实现文件**只能**
   `from .data import get_ohlcv`，不得 `import price_store`、`import akshare`、读取文件或发起请求。
   所有取数、复权、缺失处理、口径对齐都在 `data.py` 一次性解决。
3. **为什么这样设计**：取数与算数解耦 → 口径统一（复权/对齐/缺失）、便于测试（mock `get_ohlcv`）、
   且新增指标时不必关心数据从哪来。Python 不强制封装，此约束靠代码审查与本文件保证。
4. **指标不落库**：计算无状态，不新增 `indicators_store.py`；若未来需要回测缓存，再单独评估。
5. **面板声明 + 标准化输出**：每个指标必须声明 `panel`（见 §5），且函数返回必须符合 §6 的标准化结构，
   前端只消费该结构，不写死任何算法。

---

## 4. 数据入口 `data.py`

- `get_ohlcv(code, start=None, end=None, adjust="qfq") -> pd.DataFrame`
  - 返回 DataFrame：**索引为日期字符串 `YYYY-MM-DD`**，列固定 `open/high/low/close/volume/amount`，按日期升序。
  - `amount` = **成交额（元）**；个别数据源缺该列时该列不出现，需要它的指标用 `df.get("amount")` 兜底为 NaN。
  - `adjust` 默认 `"qfq"`（前复权，用于展示型技术指标）；回测用途调用方应显式传 `"hfq"`。
  - 数据不足（< 2 行）或无数据时抛 `RuntimeError`。
- 内部 `_load(...)` 带 `lru_cache`，同一 `(code, 区间, 口径)` 只解析一次，指标常反复取同一段数据时可显著提速。
- **取数与周期合样都不在本文件实现**：统一走 `kline_service.get_bars(code, ..., period=)`，
  本文件只做列裁剪与缓存。指标不再自己 resample，避免出现「蜡烛是周线、指标按日线算」的错位。
- 若指标需要换手率等额外列，只在 `data.py` 扩展，实现文件无需改动。
  （**成交额 `amount` 已并入标准列**，见上。）

**已扩展的三项（筹码分布用，非指标序列）**：

| 函数 | 返回 | 说明 |
|---|---|---|
| `get_float_shares(code, date=None)` | float | 流通股本（股）。库里没有就经 `price_service.sync_share_capital` 现采一次（腾讯行情市值 ÷ 现价）。 |
| `get_turnover(code, start, end, adjust)` | Series | 换手率（小数 0~1）= 成交量(手)×100 ÷ 流通股本，按 [0,1] 截断。 |
| `get_vwap(code, start, end, adjust)` | Series | 当日成交均价 = 成交额 ÷ 成交量；缺失回落 (H+L+C)/3。 |

> 背景：本地通达信日线没有流通股本（`tdx_reader` 的 `turnover` 一律留空），
> 换手率算不出来；筹码分布的衰减完全由换手率驱动，故单独接了 `share_service`
> 这一路数据源，落库在 `price_store.share_capital`（按生效日存序列）。

**周期 `period`（day / week / month）**：`get_ohlcv` / `get_turnover` / `get_vwap` 均可传。
日线是唯一落库口径，周线 / 月线由 `periods.resample_bars` **读取时现算**（复权之后再合样）。
⚠️ 周期必须与 K 线展示的周期一致：周线蜡烛要配周线 MA（MA5 = 5 周），
拿日线序列去对齐周线日期是错的。

---

## 5. 指标注册机制 `base.py`

每个指标是一个**普通函数**，用 `@indicator(...)` 装饰即完成登记。装饰时声明
**面板位置 `panel`**，取值只能是 `"main"` / `"lower"` / `"none"`（非法值在模块导入时即报错）：

- `"none"`（**不显示类型**）：指标照常注册、可经 `compute` 计算（例如导出 / 内部辅助 / 暂不开放给界面），
  但 `panel="none"` 时前端不把它放入任何渲染面板，即「能枚举到、能算、但不显示」。

- `"main"`   主图叠加（共用主图价格坐标轴），如 MA / EMA / BOLL；
  分发布局（`kind="dist"`，如筹码双分布）也用 `"main"` 表示「共用价格轴」，由专用热力图渲染器绘制
- `"lower"`  主图下方副图（与主图共享时间轴、独立 y 轴，可多个堆叠），如 MACD / RSI / KDJ

> 历史上曾有 `"right"`（主图右侧独立纵轴副图），但分布的 x 轴是价格、与指标的 x 轴（时间）维度不同，
> 强行统一会扭曲其中一方，故已从 `VALID_PANELS` 删除（见 `base.py` 模块 docstring）。分布类改用
> `panel="main"` + `kind="dist"`，复用 K 线价格轴，不再有独立纵轴面板。

```python
import pandas as pd
from .base import indicator, ParamSpec, series_line, series_bar
from .data import get_ohlcv   # 仅此一处取数（实现文件内若需取数也走这里）

@indicator(
    id="ma",
    name="均线 MA",
    category="trend",
    panel="main",                        # 主图叠加
    params=[
        ParamSpec("periods", "choice", [5, 10, 20, 60], label="周期"),
    ],
)
def ma(df: pd.DataFrame, periods=None) -> dict:
    periods = periods or [5, 10, 20, 60]
    # 每条序列用 series_line / series_bar 构造；kind 缺省 "line"
    return {"series": [series_line(f"MA{p}", df["close"].rolling(p).mean())
                       for p in periods]}
```

- `REGISTRY`：id → `IndicatorMeta`（含函数与参数规格）。id **必须唯一**，重复会抛 `ValueError`。
- `IndicatorMeta`：id / name / category / panel / params / func / styles。
- `styles`（可选，声明在 `@indicator(styles=...)`）：`{序列名: {"color": "#RRGGBB", "width": 1.4}}`。
  由 `compute()` 随序列一起下发（§6.1(e)），前端据此渲染 —— **新增指标不必改前端**。
- `series_line(name, data)` / `series_bar(name, data)`：构造标准化序列单元，`kind` 分别为 `"line"` / `"bar"`。
- `ParamSpec`：参数规格（见 §9），供前端渲染与后端校验。

### 指标函数约定
- 入参 `df` 由 `compute()` 经 `data.get_ohlcv` 提供（绝不自行取数）。
- 需要「按代码 / 周期再取一份数据」的指标（如筹码类、RPS）**在签名里显式声明**
  注入参数 `ctx`（关键字参数、默认值 `None`），用 `data.code_of(ctx)` /
  `data.period_of(ctx)` 取值：

  ```python
  def chip_cost(df: pd.DataFrame, *, ctx=None, formula: str = "tri_decay") -> dict:
      rows, frames = chip_rows_of(df, formula_id=formula, code=code_of(ctx))
  ```

  `ctx` 由 `compute()` 构造并注入（见 `context.CalcContext`）：**不是**用户可调参数，
  故不进 `ParamSpec`（用户在前端调不到它），但**必须写进签名** —— 契约要一眼可见。
  ⚠️ 不要再用 `df.attrs["code"] / ["period"]` 传这类信息：签名里看不见，
  单元测试还要伪造 attrs 才能跑（改造经过见 `context.py` 顶部说明）。
  `ctx=None` 表示「没有上下文」（合成数据自检 / 直接调函数），需要 code 的指标据此
  抛「取不到股票代码」，被 `scan` 判为「需外部数据，跳过」，不算失败。
- 返回 `dict`：`{"series": [series_line(...), series_bar(...), ...]}`。
- 每条 Series **必须沿用 `df` 的 date 索引**（直接基于 `df` 计算即可），
  **不得裁掉前段索引**；不足周期的位点用 `NaN` 表示（pandas 滚动/移位自然产生）。
- 数值为 float；`NaN` 由 `compute()` 序列化为 `null`，前端按 date 对齐叠加。

### 两道自检：能不能跑通 ≠ 算得对不对

| | `scan.py` | `golden.py` |
|---|---|---|
| 验什么 | 元数据完整、签名对得上、**能不能跑通** | **算出来的数对不对** |
| 失败后果 | 指标被移出 `REGISTRY`（不可用） | 单测失败（数值回归） |
| 改不改状态 | 是（剔除指标） | 否（只读） |

两道都跑、都用同一份**确定性**合成行情（`scan.stub_df()`，300 根、正弦扰动、无随机），
但**互不替代**：前者抓「写错了」，后者抓「算错了」。

为什么必须有第二道：`scan` 只看「跑得通、结构没变」，
于是**改一处共享内核 → 若干指标数值全变 → scan 照样全绿** ——
「改一个、坏一片且无声」是最难查的一类回归。

`golden.py` 的做法：把每个指标在合成行情上的输出拍成快照 `_golden.json`
（每条序列存**全量数值的 sha1** + 一份**抽样**用于人眼定位差异），
新增指标或改动计算逻辑后必须重新生成：

```powershell
.\venv\Scripts\python.exe -m indicators.golden --update
```

单测 `test_indicators_golden` 每次跑测试都会比对 —— 数值一变就红。

### 三套注册的公共骨架

指标 / 策略 / 筹码公式三处都是「扫目录 → 导入即注册 → 校验 → 出报告」，
但**形态**不同（指标的 id 与文件名无关、策略与公式必须相同；策略有 mtime 缓存、另两处没有）。
**判据各包自理**，机械动作（遍历 / 强制重导入 / 单注册校验 / 报告组装 / 缓存）统一在
`core/registry_scan.py`，三处共用一份 —— 免得「加一种可注册的东西」要照抄一遍再改一遍，
抄错的地方不会报错，只会给出前后矛盾的报告。

---

## 6. 标准化输出接口（前后端契约）⚠️ 核心

无论哪个指标、哪个面板，后端 `compute()` 都输出**同一套结构**；前端按 `panel` 字段路由到
三个渲染区。下分**后端输出**与**前端输出**两部分。

### 6.1 后端 API 输出

**(a) 指标清单** `GET /api/indicators`
```json
[
  {"id":"ma","name":"均线 MA","category":"trend","panel":"main",
   "params":[{"name":"periods","type":"choice","default":[5,10,20,60],"label":"周期"}]}
]
```
每项含 `panel`，前端据此把指标放入对应面板的「可选列表」。

**(b) 单指标计算** `GET /api/indicators/compute?code=600000&id=ma&params={...}`
```json
{
  "id": "ma",
  "name": "均线 MA",
  "panel": "main",
  "dates": ["2024-01-02","2024-01-03","..."],
  "series": [
    {"name":"MA5","kind":"line","data":[null,10.1,10.2,"..."]},
    {"name":"MA20","kind":"line","data":[null,null,"...",10.5]}
  ]
}
```

**(c) 批量计算（建议，避免前端多次请求）** `POST /api/indicators/batch`
请求：`{"code":"600000","items":[{"id":"ma","params":{}},{"id":"macd","params":{}}]}`
返回：`{"items":[ <标准化计算响应>, <标准化计算响应> ]}`

**(d) 错误响应**（任一接口失败均返回统一错误体）
```json
{"error":{"code":"NO_DATA","message":"行情数据不足: 600000 (adjust=qfq)"}}
```
常见 code：`UNKNOWN_INDICATOR`（指标 id 不存在）、`NO_DATA`（无行情）、`BAD_PARAM`（参数非法）。

**(e) 标准化计算响应字段表**

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | string | 指标 id |
| `name` | string | 指标中文名 |
| `panel` | "main"\|"lower"\|"none" | 渲染面板（无 "right"；分布类用 `main` 共用价格轴） |
| `dates` | string[] | 交易日，与 K 线完全同序 |
| `series` | array | 该指标的 1..N 条序列 |
| `series[].name` | string | 序列名（如图例 MA5） |
| `series[].kind` | "line"\|"bar"\|"hline"\|"dist"\|"marker" | 线 / 柱 / 水平阶梯线 / 分发布局 / 图标信号（前端据此选渲染方式） |
| `series[].data` | number[]\|null | `line`/`bar`/`hline`/`marker`：与 `dates` 等长，NaN→null |
| `series[].style` | object | **可选**：该序列的颜色 / 线宽（`{"color":"#RRGGBB","width":1.4}`）；<br>**没有这个字段**表示该指标未声明样式，前端回退到自己的既有规则 |
| `series[].axis` | number[] | **仅 `dist`**：价格分箱中心（长度=bins），与日期无关 |
| `series[].side` | "left"\|"right" | **仅 `dist`**：镜像方向（固定筹码负侧 / 强换手正侧） |
| `series[].data`(dist) | number[][] | **仅 `dist`**：(days, bins)，每行=当日价格直方图，不按行归一 |

### 6.2 panel 与序列形态的对应规则

| panel | 放什么（**按量纲选，不按指标名选**） | series 构成 |
|---|---|---|
| **main** 主图叠加 | 与价格**同量纲**的序列（均线 / 通道 / 成本线…）—— 只有同量纲才能与 K 线共用价格轴 | 多条 `line`（折线）；**价位参考线**用 `hline`（每日期一段水平线） |
| **lower** 下方副图 | 与价格**不同量纲**的序列（比率 / 摆动 / 偏离度…）—— 相对量纲绝不能上主图 | 可混合 `line` 与 `bar`（柱状信号用 `bar`） |
| **none** | 能算、能枚举、**不显示**（供导出 / 内部复用 / 暂不开放） | 任意 |
| **main** 分发布局 | 「按**价格**分箱的直方图」类 | `kind="dist"`，由**专用热力图渲染器**绘制（时间×价格色温），永不进通用 line/bar 面板 |

> 量纲是判 panel 的**唯一**依据：把相对量纲（如 ‰ 偏离度）画到主图，
> 数值与价格差几个数量级，曲线会贴着 0 或顶到天际 —— 这类错只有肉眼能发现，
> 而 `panel` 声明错了**不会报错**，所以要按上表的量纲规则选，别照抄别的指标。

> 设计要点：一条指标可输出多条 series，且可分属不同 kind（如「两条线 + 一根柱」），
> 全部由 §6.1(e) 统一承载，前端按 `kind` 选渲染图元，**无需特判指标算法**。
>
> 具体某个指标落在哪个 panel、有几条序列，以**运行时注册表**为准（见 §2）。

### 6.3 前端输出方式（前端向图表层暴露的标准结构）

前端**不写死任何指标算法**，只把后端标准化响应映射为三个面板数据集容器，供图表组件消费：

```
mainPanel:   Series[]            // 叠加在主图，共用价格轴（含 line/bar 与 dist 分发布局）
lowerPanels: Series[][]          // 每个 lower 指标一组，纵向堆叠成多个副图
```
其中每个 `Series`（= 一个指标实例）结构为：
```
{ id, name, dates, series: [{name, kind, data}] }
```

**路由与渲染规则**：
1. 按响应的 `panel` 字段分发：`main`→`mainPanel`；`lower`→`lowerPanels` 追加一组。
2. 按 `series[].kind` 选渲染图元：`line` 画折线，`bar` 画柱（如 MACD 柱），
   `hline` 画**水平阶梯线**（每个日期一段水平线，换值处竖直跳变）——
   用于「价位参考线」这类必须保持水平的叠加（如筹码峰右沿价位）；
   `dist` 走**专用价格轴共享热力图渲染器**（y=价格复用 K 线 `priceToY`、x=时间、色温表强度），不进 line/bar 分支。
3. `data` 按 `dates` 与主图 K 线对齐（同序等长，null 留空）。
4. 新增指标**无需改前端渲染代码**，只要后端注册并标好 `panel`、输出符合 §6.1(e) 的结构
   （dist 类另需按 §6.1(e) 带 `axis`/`side`，并由前端新增的 dist 渲染器消费）。

---

## 7. 复权与口径

- 技术指标默认 **前复权（qfq）**，由 `get_ohlcv` 默认口径保证，全包统一。
- 成交量不受复权影响（已在 `price_store.load_bars` 处理）；指标如需成交量直接用 `df["volume"]`。
- 🔴 **成交额（`amount`）已按复权因子同步缩放**（`get_ohlcv` 内做，与 `close` 同口径）：
  复权只缩放价格列（`price_store.load_bars` 不动 volume / amount），若直接用未复权成交额
  算「成交额 ÷ 成交量」得到的均价，会与复权后的 `close` **不同口径** —— 除权除息日两者
  错位，`(close - cost) / cost` 会凭空跳出**假信号**。
  缩放规则与标准列集合由 `core/bars_schema.py` **统一定义**，指标侧与策略侧共用同一份 ——
  改一处两处生效，不会出现「一边缩了另一边没缩」的静默失真。
- 北交所（920/8/4 段）行情经新浪源入库，`get_ohlcv` 透明取用，指标无需特殊处理。

---

## 8. 新增指标步骤（清单）

1. **新建一个文件**（文件名用语义名，如 `ma.py`、`rsi.py`、`jwzz.py`），顶部
   `from .base import indicator, ParamSpec, series_line, series_bar`。
   一个文件只放一个指标；`category` 仅作为注册元数据（前端分组用），不再是文件边界。
   （需要多个指标共用同一份计算时，把内核放进一个**不含 `@indicator` 的辅助模块**，
   两个指标各自 import 它 —— 不要让指标文件互相 import。若该内核**同时**要被策略
   复用，放到中立包 `formulas/` 下，见 §2。）
2. **写指标函数**：入参 `df`，返回 `{"series": [series_line(...), ...]}`，见 §5 示例。
3. **加 `@indicator` 注册**：填唯一 `id`、中文 `name`、`category`、**`panel`**（按 §6.2 的**量纲**规则选）、以及 `params` 规格。
4. **（可选）声明样式**：在 `@indicator(styles=...)` 里写各条序列的颜色与线宽，
   如 `styles={"JW_M": {"color": "#F0C83C", "width": 1.4}}`。
   这样**前端不必再改**（前端保留硬编码规则作兼容回退；后端下发的值优先，
   但用户在 `settings.json` 里覆盖过的调色板语义色仍然优先）。
   颜色只接受 `#RRGGBB`（写成通达信色名会在前端静默变黑，扫描期即报错拦住）。
5. **（若是新文件）无需手动登记**：`__init__.py` 会在包加载时自动扫描本目录并 import 新文件，
   触发 `@indicator` 装饰器完成注册——直接跳过本步即可（请勿再手动在 `__init__.py` 里 `from . import <id>`，
   否则重复导入无害但多余）。
6. **本地验证**：
   ```python
   import indicators
   print(indicators.list_indicators())                 # 应出现新指标，含 panel 字段
   r = indicators.compute("600000", "MA", {"periods": [5, 20]})
   print(r["panel"], r["series"])                      # series 含 name/kind/data
   ```
   确认 `panel` 正确、`dates` 与行情一致、前段为 `null`、结构符合 §6.1(e) 后再联调前端。
7. **更新数值基准**（新增指标、或改了任何指标的计算逻辑后**必做**）：
   ```powershell
   .\venv\Scripts\python.exe -m indicators.golden --update
   ```
   基准文件 `_golden.json` 纳入版本控制；`test_indicators_golden` 会比对现算值与基准，
   **任何指标数值变化都会让测试失败**（这是防止「改一个、坏一片且无声」的唯一手段）。
   测试报「新增指标 xxx：未登记数值基准」就说明这一步漏了。

---

## 9. 参数规范 `ParamSpec`

| 字段 | 含义 |
|---|---|
| `name` | 参数名（函数关键字参数名） |
| `type` | `"int"` / `"float"` / `"choice"` |
| `default` | 默认值；`choice` 可为列表（多线）或单值 |
| `min` / `max` | 数值范围（含），前端做输入限制 |
| `choices` | `choice` 类型的可选项 |
| `label` | 前端展示的中文标签 |
| `step` | 数值参数滚轮步进（可选）；None = 前端按范围自动选（int=1，float 大范围=1 / 小范围=0.01） |

---

## 10. 禁止事项

- ❌ 指标实现文件 `import price_store` / `import akshare` / 读文件 / 发网络请求。
- ❌ 指标函数内自行连接数据库或缓存数据库写入。
- ❌ 在 `series` 里裁掉前段索引（导致与 K 线错位）。
- ❌ 重复 `id`、或把多个指标塞进一个文件；每个指标必须**独立成文件**（文件名语义名 + `id` 大写缩写）。
- ❌ 用错 `panel`（主图指标误标 lower/right，或反之）导致前端渲染错位。
- ❌ 破坏 §6.1(e) 的标准化输出结构（前端只认该结构）。

---

## 11. 与筹码公式包（`chipformulas/`）的分工

筹码分布本身**不是指标**：它输出「按**价格**分箱的直方图」，横轴不是时间，
与 §6 的日期序列契约不通用，故单独成包（见 `chipformulas/ARCHITECTURE.md`）。
但它派生出的**按日期的延伸量**是指标，放在本目录（具体清单以运行时注册表为准）：

**判据（按量纲选 panel，与 §6.2 同一条规则）**：

| 延伸量的性质 | panel | 说明 |
|---|---|---|
| **价格量纲**（平均成本、峰位价、密集区上沿…） | `main` | 能与 K 线共用价格轴 |
| **比率 / 占比**（获利比例、集中度…） | `lower` | 相对量纲，独立 y 轴 |
| **纯中间量**（换手率等） | `none` | 能算、能枚举、**不显示**（供导出 / 内部复用） |

⚠️ 派生延伸量时**不得含未来信息**：分界必须用**当日**收盘价，
不能用区间最高 / 最低价去切「获利盘」—— 那会把未来信息泄进历史。

矩阵 / 价格轴 / 流通股本是**非序列**的中间量，留在该包，**不进指标体系**。

延伸指标经 `data.chip_rows_of(df, formula)` 取矩阵，不重复计算
（同一 `(code, formula, days, bins, adjust)` 只算一次，见 `data.get_chip_frames` 的缓存）。
`formula` 参数的选项由 `registry.list_indicators()` 运行时从公式注册表填充。

> ⚠️ 依赖方向是单向的：`chipformulas.core.data` 依赖本包的 `data`（取行情 / 换手率 / 均价）；
> 本包要让指标拿到矩阵，只能在 `data.py` / `registry.py` 的**函数内延迟 import** 那个包
> （模块级互导会形成环）。指标实现文件不得 import 它。

> ⚠️ **指标与策略必须复用同一份计算，不得各写一遍**：若一个延伸量同时被「副图指标」
> 与「策略选股」使用（如 PEAKB：副图 `chip_peak_band` 与 `strategies/peak_top.py`、
> `peak_thresh.py` 都消费它），其**纯计算**必须抽到**中立内核包** `backend_fastapi/formulas/`
> 下的内核模块（`formulas/peak.py` 的 `peak_band` / `peak_band_series` /
> `top_price_peak_price_series`、`formulas/scr.py` 的 `scr_series`）：
> 指标 import 它只做**展示包装**，策略 import 它做**横截面选股**。这样「副图显示」与
> 「策略选股」同源、可逐日直接对照，不会因两处各实现一遍而悄悄漂移。受禁的仍是指标
> 文件 import 筹码包的**取数 / 矩阵构造**模块（防循环依赖）；纯 numpy 的计算内核无副作用，
> 可安全双向引用。

## 12. 与现有架构的关系

- `price_store.py` 是底层存储层（SQLite 分片，提供 `load_bars` 等）。本包**不碰存储**，
  只通过 `data.py` 这一个窄接口取数。
- 后端 HTTP 层（`indicators_routes.py`，放 `backend_fastapi` 顶层并挂到 `main.py`）
  只调用 `indicators.compute / list_indicators`，不直接引用 `data.py` 底层——与 §3 约束一致。
- 本包与 `valuation_service.py` 等既有服务互不依赖，可独立演进。
