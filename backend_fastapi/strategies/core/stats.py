# -*- coding: utf-8 -*-
"""统计引擎（与策略完全解耦，可独立复用/单测）。

输入：每只标的的「目标权重序列」+ 收盘价序列（+ 可选的 raw OHLCV 做成交定价），
输出：组合净值曲线、统计指标、逐笔明细。本文件不引用任何策略实现，也不直接取数。

【显式资金 + 股数模型】（2026-12-09 起的**唯一默认口径**）
    持仓 = **实际股数**（买入整手、卖出可零股）；现金 = **真实余额**；
    净值 = 现金 + Σ 股数 × 未复权收盘价。
    旧口径把持仓记成「目标权重 × 净值」，每日成交额 = Δ权重 × 净值 →
    卖出价必须靠代数推导翻译成收益因子（写错过一次：`OC×(1+R)` 应为 `(1+R)/OC`），
    且整手约束的余款**凭空消失**、没有现金账户（卖出所得能否当日再用无法表达）。
    详见 `strategies/core/shares_model.py` 的模块 docstring。

【每日时序】（执行日 t；目标来自信号日 t−1 的目标权重 W[t]）
    1. 除权：送转股加股 + 现金分红到账（**必须先于成交**）
    2. 开盘价口径定目标：
       nav_open = 现金 + Σ 股数×开盘价（不可交易持仓按最后有效收盘价估值）
       目标股数 = floor(目标权重 × nav_open ÷ 成交价 ÷ 整手) × 整手
       → **目标市值与目标股数同一基准**（不用事后修正）
    3. **先卖后买**（默认档买卖同一开盘价点 → 卖出所得当日可用 → 严格无前视）
    4. 收盘估值：nav = 现金 + Σ 股数 × 未复权收盘价

【每日再平衡到目标】
    每个执行日都把组合对齐到当日目标权重 → 非调仓日也会因价格漂移产生微调，
    换手与成本随之上升。这是**口径选择**（不是 bug），与旧口径不可直接对比。

【价格口径的分工】
    未复权价（raw）：成交价、股数、现金、市值 —— 真实金额与真实股数；
    后复权价（hfq）：只用于**策略信号**与**基准曲线**。
    持仓市值用 raw 价；除权通过 `dividends`（送转股 + 现金分红）显式处理。
    ⚠️ 不处理除权 → 10 送 3 的除权日市值凭空跳变（看起来像亏损，实际是股票变多了）。

【成本分层】全部成本**进净值**（真实成交额 × 费率），不再按「比例项/明细项」分层：
    佣金 commission / 印花税 stamp_duty（卖出单边）/ 滑点 slippage /
    最低佣金 min_commission = max(notional × rate, 5.0)。
    整手 lot_size 是**成交时**的真实约束（不是事后折算）→ 余款留在现金里。

【trades 与 equity 同源】逐笔明细**直接来自净值递推时产生的成交事件**
（`buy_events` / `sell_events`）→ 与净值不可能漂移（旧版是从 W/Δw 反推，
金额与 shares 对不上）。逐笔 pnl 用**现金流归因**：
    pnl = 期末持仓市值 + Σ卖出金额 + Σ分红 − Σ买入金额 − 该票分摊的成本
逐笔 pnl 是**归因值**，跨票加总与净值变动不逐分相等（复利交叉项），但口径一致、可核对。

返回结构：
    {
      "dates": [YYYY-MM-DD, ...],
      "equity": [float|null, ...],                  # 组合净值（以 initial_capital 起）
      "equity_benchmark": [float|null,...]|None,   # 等权全池买入持有（默认基准）
      "metrics": {...},                             # schema_version = 5（显式股数口径）
      "per_stock": [{"code","pnl","total_return","trades","closed",...}, ...],
      "trades": [ {...逐笔明细...} ],                # 全量逐笔（编排层裁剪后进响应 / 落报告）
      "flags": [str, ...],                          # 空值/降级原因，永不静默
    }

【爆仓标记：两个字段，别混】
    `metrics.bankrupt` = **这次回测爆仓了**（阈值截断 **或** 净值真的跌到 ≤ 0，取较早的）。
        无条件判定 —— 与 `ruin_threshold` 是否设置**无关**。
        旧写法把检测藏在 `ruin_threshold is not None` 里 → 默认 None（不截断）时
        净值能一路跌到 -141 万，`bankrupt` 却仍写 false，与同报告的 equity 直接矛盾。
    `metrics.bankrupt_truncated` = 是否**因阈值触发**了清仓冻结（**行为**）。
        未勾选「破产截断」时为 false：此时引擎**不冻结**净值，曲线继续算下去，
        但它已经是「爆仓路径」→ 该报告的绩效数字**不可用于横向对比**。
    两者分工：`bankrupt` 说「爆了没」（事实），`bankrupt_truncated` 说「截了没」（行为）。
"""
from __future__ import annotations

import bisect
import math
import warnings

import numpy as np
import pandas as pd

# 涨跌停口径的**唯一实现**在 core/limit_price.py（统计层的可行性判定与
# 策略层的「炸板不买」共用同一份）。这里按旧名转出，调用点与单测
# （stats._limit_prices / stats._is_limit_up …）都保持不变。
from core.limit_price import (
    ACT_CANCEL as _ACT_CANCEL,
    POLICY_KEEP as _POLICY_KEEP,
    POLICY_LABELS as _POLICY_LABELS,
    is_limit_down as _is_limit_down,
    is_limit_up as _is_limit_up,
    limit_open_action as _limit_open_action,
    limit_pct as _limit_pct,
    limit_pct_series as _limit_pct_series,
    limit_prices as _limit_prices,
    limit_trigger_buy as _limit_trigger_buy,
)
# ST 状态的 point-in-time 判定（唯一实现在 core/st_intervals.py）→
# 主板风险警示股 2026-07-06 前的涨跌幅是 ±5% → 涨跌停价必须**逐日**取当日幅度。
from core.st_intervals import st_day_types as _st_day_types, is_risk_warning as _is_risk_warning
# 「等权全池」这条基准口径的**唯一实现**在中立内核包 formulas/market.py
# （择时类策略算「大盘状态」时用的是同一份 —— 两处各写一份 = 同一口径两个数）。
from formulas.market import equal_weight_returns
from strategies.core.shares_model import (            # noqa: E402
    Ledger as SharesLedger,
    allocate_buys,
)

# ── 执行口径登记表（**唯一实现**，2026-12-09）─────────────────────────────
#
# 判据（backend-conventions §三）：**净值曲线或绩效数字的口径一变，版本号就必须变**。
# 旧报告已占用的号：2 / 3 / 4
#   · 2 = 旧权重口径（早期）
#   · 3 = 旧权重口径 + 隔日开盘买 / 隔日收盘卖（v3）
#   · 4 = 旧权重口径 + 隔日开盘买 / 隔日**开盘**卖（2026-12-08 那批诊断报告）
# → **新口径一律从 5 起，绝不复用旧号**（复用 = 两份不同口径的报告被误当同口径对比）。
#
# 本表登记「买入价口径 × 卖出价口径 → (schema_version, equity_model)」：
# 报告靠这两个字段自证用的是哪一档 → 散落一份 = 将来两份报告静默错配。
#
# 【新引擎的默认档】显式资金 + 股数，买入与卖出**都按开盘价**：
#   · 卖出在开盘成交 → 卖出所得**当日即可用** → 同日买卖不再有「钱未到账」的问题；
#   · 目标股数按**开盘价**换算 → 与成交价同一基准，不错配；
#   · 每个执行日都把组合**再平衡到当日目标权重**（非调仓日也随价格漂移微调）。
# ⚠️ 与 v3（权重口径 + 隔日收盘卖）**不可直接对比**。
SCHEMA_VERSION = 105
EXECUTION_MODEL = "shares_cash_next_open_open_strict_fill_st_aware"

# 🆕 卖出价口径（2026-12-08 加；2026-12-09 起**默认 open**）
#
# 语义：信号在 **day1 收盘**发出 → 执行日 = **day2**。卖出价取 day2 的：
#   open  = day2 **开盘价**（默认；卖出所得当日可用）
#   close = day2 **收盘价**（备选档；卖出所得当日收盘才到账 → 当日买入用不到）
#
# ⚠️ 两档各有偏误方向，**不预设结论**：
#   · `open` 档：日线口径下「开盘卖」= 开盘集合竞价瞬间成交，实际可能成交不到
#     （开盘即跌停 / 涨停价被抢）→ **偏乐观**；
#   · `close` 档：把隔日兑现的溢价吐回去（涨停票的溢价通常在次日开盘就兑现）
#     → 通常**偏悲观**。哪一档更好**必须实测**（对照实验）。
#
# 与 `buy_mode` **正交**：四种组合都是**独立的绩效口径**，
# 报告必须自证用的哪一档（`metrics.equity_model` / `buy_mode` / `sell_mode`）。
SELL_MODE_CLOSE = "close"
SELL_MODE_OPEN = "open"
SELL_MODES = (SELL_MODE_CLOSE, SELL_MODE_OPEN)
#: 隔日开盘买入 / 隔日涨停触发买入 —— 前端选项与接口取值。
BUY_MODE_OPEN = "open"
BUY_MODE_LIMIT_TRIGGER = "limit_trigger"
BUY_MODES = (BUY_MODE_OPEN, BUY_MODE_LIMIT_TRIGGER)

# 🆕 卖出止盈止损四档（2026-12-10 加；**四档单选**，默认 off）
#
# 触发判定统一用**执行日**未复权 high/low 对比当前持仓的成本均价
# （用户 2026-12-10 选「执行日盘中最高/最低价」）。日线分不出盘中触及时刻
# → 「触及即卖」是已知近似，报告必须显式声明。
SELL_EXIT_OFF = "off"
SELL_EXIT_ON = "on"                # 执行日触发 → 当日按 sell_mode 强平
SELL_EXIT_NEXT = "t0_next"         # 执行日触发 → 下一执行日强平
SELL_EXIT_IGNORE = "t0_ignore"     # 执行日触发 → 只留痕，不改仓位
SELL_EXIT_MODES = (SELL_EXIT_OFF, SELL_EXIT_ON,
                   SELL_EXIT_NEXT, SELL_EXIT_IGNORE)
SELL_EXIT_LABELS = {
    SELL_EXIT_OFF: "关闭（不启用止盈止损）",
    SELL_EXIT_ON: "开启（执行日触发，当日卖出）",
    SELL_EXIT_NEXT: "T0触发隔日动作（执行日触发，下一执行日卖出）",
    SELL_EXIT_IGNORE: "T0触发忽视（执行日触发，只统计不卖出）",
}

# 🆕 诊断口径：**隔日涨停触发买入**（2026-12-08 加；**默认不启用**）
#
# 语义：信号在 day1 收盘算出 → day1 收盘后挂「涨停价」条件单 → day2 盘中触及涨停价
#      即成交（成交价 = 涨停价）；day2 没触及 / 一字板买不进 → 当日不建仓。
# 与默认档的差别**只在买入价与可达性**：默认档买执行日**开盘价**（除非一字板买不进）。
#
# ⚠️ **这是诊断口径，不是生产口径**：
#   * 日线只有 OHLC → **分不出盘中触板时刻**，把「当天触及过涨停价」当成「在涨停价成交」
#     → **高估可达性**（真实可能整封死买不进）；
#   * 卖出侧按各自的 `sell_mode`（与本档正交）；
#   * 与默认档不可直接对比 → 报告必须带 `execution_model` 字段标明用的是哪一档。
#
# 一字板 / 策略撤单 / 异动过滤 / max_buy_price 等既有约束**全部照旧生效**，
# 本档位只改「买入价从开盘价换成涨停价」+「没触发就不建仓」。

#: 基础成交价模型名（off 档沿用；非 off 档加档位与启用侧后缀）。
_MODEL_OPEN_OPEN = "shares_cash_next_open_open_strict_fill"
_MODEL_OPEN_CLOSE = "shares_cash_next_open_close_strict_fill"
_MODEL_TRIGGER_OPEN = "shares_cash_next_limit_trigger_open_strict_fill"
_MODEL_TRIGGER_CLOSE = "shares_cash_next_limit_trigger_close_strict_fill"

#: 止盈/止损**独立开关**组合（登记表的第 4 维）。both = 两侧都启用（原行为）。
_EXIT_SIDE_FLAGS = (
    ("both", True, True),
    ("take_profit", True, False),
    ("stop_loss", False, True),
    ("none", False, False),
)
SELL_EXIT_SIDES = tuple(x[0] for x in _EXIT_SIDE_FLAGS)
_SIDE_MODEL_SUFFIX = {
    "both": "",                       # 保持 9/10/11 的原模型名，旧断言不失效
    "take_profit": "_take_profit_only",
    "stop_loss": "_stop_loss_only",
    "none": "_no_side",
}


def _exit_model(base: str, mode: str, side: str = "both") -> str:
    """非 off 档的执行模型名：基础价模型 + 档位 + 启用侧后缀。

    ⚠️ on 档额外带 `_trigger_px`：强平成交价 = **触发价**（阈值价），
    不再是 sell_mode 的开盘/收盘价 → 模型名必须能区分这两种口径。
    """
    if mode == SELL_EXIT_OFF:
        return base
    name = f"{base}_sell_exit_{mode}{_SIDE_MODEL_SUFFIX[side]}"
    if mode == SELL_EXIT_ON:
        name += "_trigger_px"
    return name


def sell_exit_fill_source(sell_exit_mode: str) -> str:
    """止盈止损强平的**成交价来源**（唯一实现，供报告 / 编排层共用）。

    · `none`     = off 档，没有强制卖出；
    · `trigger`  = on 档：按**触发价**（阈值价）成交 —— 触发当日即以阈值价卖出；
    · `sell_mode` = t0_next / t0_ignore：成交发生在**下一个执行日**，
      那一刻的价格只能按当日 sell_mode 取（拿前一天的触发价去成交不成立）。
    """
    if sell_exit_mode == SELL_EXIT_OFF:
        return "none"
    if sell_exit_mode == SELL_EXIT_ON:
        return "trigger"
    return "sell_mode"


def resolve_sell_exit_sides(take_profit_enabled: bool,
                            stop_loss_enabled: bool) -> str:
    """两个布尔开关 → 登记表/报告使用的启用侧 key（跨模块共用同一份口径）。"""
    for side, tp, sl in _EXIT_SIDE_FLAGS:
        if bool(take_profit_enabled) == tp and bool(stop_loss_enabled) == sl:
            return side
    raise AssertionError("unreachable side combination")  # pragma: no cover


def _side_version(base_version: int, buy_mode: str, sell_mode: str, side: str) -> int:
    """启用侧不同 → 触发条件与净值不同 → 分配独立版本号（不复用 5-20）。

    默认买/卖组合的原档位版本是 9/10/11：侧开关版本 21-29；
    其余成交价组合原档位 12-20：侧开关版本 30-56。
    """
    if side == "both":
        return base_version
    default_pair = (buy_mode == BUY_MODE_OPEN and sell_mode == SELL_MODE_OPEN)
    offsets = ({"take_profit": 12, "stop_loss": 15, "none": 18} if default_pair
               else {"take_profit": 18, "stop_loss": 27, "none": 36})
    return base_version + offsets[side]


#: 基础成交价档 → (schema_version, equity_model)（off 档，逐位不变）。
#: ⚠️ 2026-12-16：ST 涨跌幅改为 **point-in-time**（主板风险警示股 2026-07-06 新规前
#:    是 ±5%）→ 一字板判定变了 → **全部执行模型换新编号 = 旧号 + 100**，
#:    旧编号（5-96）**作废且不复用**（旧报告仍是旧口径，不能与新报告直接对比）。
_BASE_EXECUTION = {
    (BUY_MODE_OPEN, SELL_MODE_OPEN): (105, _MODEL_OPEN_OPEN),
    (BUY_MODE_OPEN, SELL_MODE_CLOSE): (106, _MODEL_OPEN_CLOSE),
    (BUY_MODE_LIMIT_TRIGGER, SELL_MODE_OPEN): (107, _MODEL_TRIGGER_OPEN),
    (BUY_MODE_LIMIT_TRIGGER, SELL_MODE_CLOSE): (108, _MODEL_TRIGGER_CLOSE),
}
#: 两侧都启用时的非 off 档 → (schema_version, equity_model)。
#: 用户确认的 9/10/11 是**默认买/卖组合 + 两侧都启用**；其余组合顺延。
#: ⚠️ 2026-12-15：**on 档（触发当日卖）换过一轮编号** —— 强平成交价从
#:    「sell_mode 的开盘/收盘价」改成「**触发价**（阈值价）」→ 净值口径变了。
#: ⚠️ 2026-12-16：ST 涨跌幅口径再变一轮 → 全部再 +100（见 `_BASE_EXECUTION`）。
#:    t0_next / t0_ignore 的成交价口径**没变**（t0_next 在下一执行日按当日
#:    sell_mode 成交）→ 但幅度口径变了 → 同样换新编号，旧报告不可直接对比。
_BOTH_EXECUTION = {
    (BUY_MODE_OPEN, SELL_MODE_OPEN, SELL_EXIT_ON): (157, _MODEL_OPEN_OPEN),
    (BUY_MODE_OPEN, SELL_MODE_OPEN, SELL_EXIT_NEXT): (110, _MODEL_OPEN_OPEN),
    (BUY_MODE_OPEN, SELL_MODE_OPEN, SELL_EXIT_IGNORE): (111, _MODEL_OPEN_OPEN),
    (BUY_MODE_OPEN, SELL_MODE_CLOSE, SELL_EXIT_ON): (158, _MODEL_OPEN_CLOSE),
    (BUY_MODE_OPEN, SELL_MODE_CLOSE, SELL_EXIT_NEXT): (113, _MODEL_OPEN_CLOSE),
    (BUY_MODE_OPEN, SELL_MODE_CLOSE, SELL_EXIT_IGNORE): (114, _MODEL_OPEN_CLOSE),
    (BUY_MODE_LIMIT_TRIGGER, SELL_MODE_OPEN, SELL_EXIT_ON): (159, _MODEL_TRIGGER_OPEN),
    (BUY_MODE_LIMIT_TRIGGER, SELL_MODE_OPEN, SELL_EXIT_NEXT): (116, _MODEL_TRIGGER_OPEN),
    (BUY_MODE_LIMIT_TRIGGER, SELL_MODE_OPEN, SELL_EXIT_IGNORE): (117, _MODEL_TRIGGER_OPEN),
    (BUY_MODE_LIMIT_TRIGGER, SELL_MODE_CLOSE, SELL_EXIT_ON): (160, _MODEL_TRIGGER_CLOSE),
    (BUY_MODE_LIMIT_TRIGGER, SELL_MODE_CLOSE, SELL_EXIT_NEXT): (119, _MODEL_TRIGGER_CLOSE),
    (BUY_MODE_LIMIT_TRIGGER, SELL_MODE_CLOSE, SELL_EXIT_IGNORE): (120, _MODEL_TRIGGER_CLOSE),
}

#: 执行模型名的口径后缀（涨跌停幅度 = point-in-time ST 口径）。
_ST_AWARE_SUFFIX = "_st_aware"

#: (buy_mode, sell_mode, sell_exit_mode, enabled_sides) → (schema_version, equity_model)
#: —— **唯一登记表**。off 档忽略侧开关，只登记 "both" 一个规范键。
EXECUTION_PROFILES = {}
for (_buy, _sell), (_base_ver, _base_model) in _BASE_EXECUTION.items():
    EXECUTION_PROFILES[(_buy, _sell, SELL_EXIT_OFF, "both")] = (
        _base_ver, _base_model + _ST_AWARE_SUFFIX)
for (_buy, _sell, _mode), (_both_ver, _base_model) in _BOTH_EXECUTION.items():
    for _side, _tp, _sl in _EXIT_SIDE_FLAGS:
        EXECUTION_PROFILES[(_buy, _sell, _mode, _side)] = (
            _side_version(_both_ver, _buy, _sell, _side),
            _exit_model(_base_model, _mode, _side) + _ST_AWARE_SUFFIX)
#: 所有已登记的执行模型名（供报告 / 前端校验取值合法）。
EXECUTION_MODELS = tuple(v[1] for v in EXECUTION_PROFILES.values())


def execution_profile(buy_mode: str, sell_mode: str,
                      sell_exit_mode: str = SELL_EXIT_OFF,
                      take_profit_enabled: bool = True,
                      stop_loss_enabled: bool = True) -> tuple[int, str]:
    """(买价口径, 卖价口径, 止盈止损档位, 止盈开关, 止损开关) → 版本与模型名。

    **唯一实现**：报告与统计层都从这里取，不允许各写一份映射
    （两份映射漂移 = 报告自证的口径与实际算出来的数字对不上）。
    `sell_exit_mode` 省略 = off → 既有两参调用逐位不变；off 档忽略两个侧开关。
    """
    mode = str(sell_exit_mode)
    tp, sl = bool(take_profit_enabled), bool(stop_loss_enabled)
    if mode == SELL_EXIT_OFF:
        tp = sl = True
    key = (str(buy_mode), str(sell_mode), mode,
           resolve_sell_exit_sides(tp, sl))
    if key not in EXECUTION_PROFILES:
        raise ValueError(
            f"未登记的成交口径组合 {key}；合法组合：{sorted(EXECUTION_PROFILES)}。"
            "新增成交口径必须在 EXECUTION_PROFILES 里登记并分配新的 schema_version。")
    return EXECUTION_PROFILES[key]


_TRADING_DAYS = 252.0      # 年化折算：固定日线，见模块 docstring
_EPS = 1e-12
# 单日涨跌幅超过这个值即判定为**数据错误**（而非行情）。A 股单日涨跌停上限是
# ±10%（创业板/科创板 ±20%、北交所 ±30%），留到 50% 的余量足以覆盖新股上市首日
# 与 ST 板的特殊情形，同时足够宽松、不会误杀真实行情。
# 实测本地库因复权因子缺失出现过 -88% ~ -96% 的假跌幅（详见 compute 里的说明）。
_IMPOSSIBLE_RET = 0.5
# 涨跌停幅度常量（BOARD_LIMIT / MAIN_LIMIT）在 core/limit_price.py —— 那里是唯一实现。

# 单股仓位上限的判定容差（相对）：必须**大于** float32 的表示误差（约 1.2e-7），
# 否则「上限正好等于某个权重」时会因浮点表示差异被误判成超限。
_CAP_TOL = 1e-6


def cap_weight(value: float, cap: float | None) -> float:
    """把一个**目标权重**压到单股仓位上限以内 —— 单股仓位上限的**唯一口径**。

    语义：**只压低、绝不抬高**（上限比原权重大时原样返回）。
    `cap` 为 None 或 ≤ 0 → 不限。

    ⚠️ `compute` 里对权重矩阵用的是**向量化**版本（同容差 `_CAP_TOL`）；
    单测 `test_position_cap` 断言两者结果一致 —— 两边口径漂移，
    就会导致「回测净值」与「当日推荐金额」对不上同一套仓位。
    """
    if cap is None or cap <= 0.0:
        return float(value)
    if value > cap * (1.0 + _CAP_TOL):
        return float(cap)
    return float(value)

# 逐笔明细**进 HTTP 响应**的上限（页面表格一行一笔成交）。
# 全市场一次回测能到十几万笔（实测 15 万+ = 24 MB JSON、解析要 10 秒）——
# 所以不能全量下发；而页面端实测 DataGridView 填 2 万行要 **4.3 秒**
# （UI 线程直接卡住），故只带最近 5000 笔：够看清「最近发生了什么」，
# 全量逐笔仍以报告文件为准（report.MAX_TRADES = 2 万笔）。
MAX_TRADES_RESPONSE = 5000

# (code, date) → (reason, meta)，由 set_trade_reasons() 注入，供逐笔明细挂归因。
# 单独设一个模块级槽而不是层层透传：逐笔明细在 `_build_trades` 里逐段构造，
# 而这份索引只有一份，透传会让签名多出 5 个参数。
_TRADE_REASONS: dict = {}

_SELL_BY_ABSENCE = "跌出目标组合（本次调仓未输出）"


def _fin(v, default=None):
    """把 NaN / ±inf / complex 统一收敛成 `default`（默认 None）。

    ## 为什么必须做
    FastAPI 用**标准库** `json.dumps` 序列化响应，而它对非有限值是**硬失败**的：
        ValueError: Out of range float values are not JSON compliant      (inf / nan)
    一个 `inf` 就会让**整个响应变成 500**，前端拿到的正文是纯文本
    "Internal Server Error"，于是报成「无效的 JSON 基元: Internal.」——
    错误信息离真实原因隔了三层，极难定位（2026-10-14 实测踩过）。

    净值**可以合法地**变成非有限：
      · `max_drawdown = nav / running_max`，而 running_max 在净值跌破 0 时会是 0
        → 除零 → ±inf；
      · `annual_return = (nav/初始) ** (252/T)`，底数为负而指数是小数
        → Python 返回 **complex**，json 同样序列化不了；
      · `pct_change()` 在「昨收为 0」时给 inf，而 `fillna(0)` 只管 NaN 不管 inf。

    所以**每个**对外的浮点都要过一道 `_fin`，而不是指望写的人记得判。
    """
    if v is None:
        return default
    if isinstance(v, (complex, np.complexfloating)):
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def json_safe(obj):
    """递归清洗任意结构里的非有限浮点，使其一定能被 `json.dumps` 接受。

    作为**最后一道防线**加在响应出口：前面每个指标都判过有限性，
    但 `per_stock` / `trades` / 用户塞进 meta 的字段很难穷尽 ——
    与其赌「一定没有」，不如在出口统一兜住。
    代价是对大响应多走一次遍历（回测响应量级为万级字段，可忽略）。
    """
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, (float, np.floating, complex, np.complexfloating)):
        return _fin(obj)
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return [json_safe(v) for v in obj.tolist()]
    return obj


def _native(series: pd.Series):
    """Series → JSON 友好的 list。

    ⚠️ 判的是 **isfinite 而不是 isnan**：净值序列里出现 inf 时
    `math.isnan(inf)` 是 False，原来那版会把 inf 原样放进去 → 整个响应 500。
    """
    return [_fin(v) for v in series.values]


# ---------------------------------------------------------------- 涨跌停口径
# ⚠️ **唯一实现已下沉到 `core/limit_price.py`**：
#    涨跌停幅度 / 涨停价 / 一字板判定 既被本模块（可行性判定 + 严格成交模型）用，
#    也被策略层的「涨停开盘但炸板 → 放弃买入」过滤用 —— 两处各写一份就是
#    「同一口径两个数、两边都不报错」。
#    上面按旧名（`_limit_pct` / `_limit_prices` / `_is_limit_up` / `_is_limit_down`）
#    转出，调用点与单测都保持不变；改口径请改 `core/limit_price.py`。
#
#    口径要点（详见该文件）：幅度按 **(板块, 交易日, 是否风险警示)** —— 主板非 ST 10%、
#    主板风险警示股 2026-07-06 新规生效前 ±5%（之后 10%）、双创 20%（含 ST）；
#    ST 状态按 point-in-time 区间表逐日取（`core/st_intervals.py`）；
#    涨停价 = round(昨收 × (1 ± 幅度), 2)；一字涨停 = 全天最低价 ≥ 涨停价（买不进）；
#    一字跌停 = 全天最高价 ≤ 跌停价（卖不出）；买卖方向各判各的。
#    ⚠️ 已知缺口：北交所 30% 未覆盖（默认回测范围已剔除）。
#    ⚠️ 涨跌停作用于**原始价**，hfq 会平滑除权跳空、掩盖真实涨跌停，
#    故本模块的可行性判定一律用 raw。


def _close_at_or_before(rclose: pd.Series, raw_dates: list[str], day: str):
    """day 当天（或之前最后一个有效交易日）的未复权收盘价。

    卖出日停牌 → 当天没有 K 线，取该日之前最后一个有效收盘价
    （与成交明细「退到最后一个有效交易日」的取价口径一致）。
    """
    if not day:
        return None
    i = bisect.bisect_right(raw_dates, day) - 1
    if i < 0:
        return None
    try:
        return float(rclose.iloc[i])
    except (IndexError, TypeError, ValueError):
        return None


def _window(sl: pd.Series | np.ndarray, tail: int | None):
    """短窗口（最近 N 个交易日）：截尾。"""
    if tail and len(sl) > tail:
        return sl[-tail:]
    return sl


# ══════════════════════════════════════════════════════════════════════
# 显式股数口径的辅助函数（价格取价 / 成本 / 除权）
# ══════════════════════════════════════════════════════════════════════

def _trade_cost(amount: float, commission: float, stamp_duty: float,
                slippage: float, min_commission: float, is_sell: bool) -> float:
    """一笔成交的成本（真实元）。

    与净值口径**逐项对齐**（旧口径的同一套公式）：
      滑点 = 双边金额 × slippage
      佣金 = max(金额 × 费率, 最低佣金)
      印花税 = 仅卖出
    """
    if amount <= 0:
        return 0.0
    cost = amount * slippage
    cost += max(amount * commission, min_commission) if min_commission > 0 else amount * commission
    if is_sell:
        cost += amount * stamp_duty
    return cost


def _load_ex_dividends(ex_dividend_by_code: dict | None, codes: list[str],
                        common: list[str]) -> dict[int, dict[int, tuple[float, float]]]:
    """装载除权事件 → {列下标: {执行日下标: (股数乘数, 每股分红)}}。

    数据源：`bars/factors.db` 的 `dividends` 表（送转股 + 现金分红）。
    ⚠️ **没有它，10 送 3 的除权日股数不增、市值凭空跳变**（看起来像亏损）。
    数据缺失 → 该票不调整（调用方可从报告计数看出）。

    ⚠️ **只认「已实施」的记录**：dividends 表里还有预案 / 股东大会通过的记录，
    它们的除权日在**未来** → 提前调整股数 = **前视偏差**（用未来才知道的
    送转比例改今天的持仓）。`progress` 列的取值见 price_store 的建表语句。
    """
    out: dict[int, dict[int, tuple[float, float]]] = {}
    if not ex_dividend_by_code:
        return out
    day_of = {d: i for i, d in enumerate(common)}
    for j, code in enumerate(codes):
        rows = ex_dividend_by_code.get(code)
        if not rows:
            continue
        per_day: dict[int, tuple[float, float]] = {}
        for row in rows:
            # ⚠️ 只处理「已实施」；其余（预案等）一律跳过 → 不构成前视。
            progress = str(row.get("progress") or "").strip()
            if progress and progress != "实施":
                continue
            ex_date = str(row.get("ex_date") or "")[:10]
            ti = day_of.get(ex_date)
            if ti is None:
                continue
            bonus = float(row.get("bonus_per_10") or 0.0)
            transfer = float(row.get("transfer_per_10") or 0.0)
            cash10 = float(row.get("cash_per_10") or 0.0)
            factor = 1.0 + bonus / 10.0 + transfer / 10.0
            dps = cash10 / 10.0
            if abs(factor - 1.0) < 1e-12 and dps <= 0:
                continue
            old = per_day.get(ti, (1.0, 0.0))
            per_day[ti] = (old[0] * factor, old[1] + dps)
        if per_day:
            out[j] = per_day
    return out


# ---------------------------------------------------------------- 可行性判定

def _feasibility(code: str, raw: pd.DataFrame | None, dates: list[str],
                 buy_days: list[int], sell_days: list[int],
                 st_intervals: list[dict] | None = None) -> dict:
    """整手 / 涨跌停 / 停牌的可行性判定（**只影响明细，不影响净值**）。

    返回 {"feasible","blocked_by","blocked_counts","lot_fail"}：
      feasible      该笔是否可在真实市场里成交；
      blocked_by    首个阻断原因（None 表示无阻断）；
      blocked_counts{"suspended","limit_up","limit_down"} 各阻断笔数。

    `raw` 是**未复权** OHLCV，缺该票数据时一律按「可成交」处理并由调用方计数为
    「无法判定」——不能因为缺数据就静默当成可成交。

    `st_intervals` = 该票的 ST 区间记录 → 逐日取涨跌幅幅度
    （主板风险警示股 2026-07-06 前 ±5%），与成交模型层同一口径。
    """
    out = {"feasible": True, "blocked_by": None,
           "blocked_counts": {"suspended": 0, "limit_up": 0, "limit_down": 0}}
    if raw is None or not len(raw):
        return out

    vol = raw["volume"] if "volume" in raw.columns else None
    high = raw["high"] if "high" in raw.columns else None
    low = raw["low"] if "low" in raw.columns else None
    close = raw["close"] if "close" in raw.columns else None
    prev = close.shift(1) if close is not None else None
    base_thr = _limit_pct(code)
    raw_days = [str(x)[:10] for x in raw.index]
    thr_map = {d: float(v) for d, v in zip(
        raw_days, _limit_pct_series(code, raw_days,
                                    _st_day_types(st_intervals, raw_days)))}

    pos_of = {d: i for i, d in enumerate(raw_days)}
    for is_buy, days in ((True, buy_days), (False, sell_days)):
        for t in days:
            d = dates[t]
            i = pos_of.get(d)
            if i is None:                     # raw 缺这一天 → 无法判定
                out["blocked_by"] = out["blocked_by"] or "no_raw_data"
                continue
            if vol is not None and len(vol) and float(vol.iloc[i]) == 0.0:
                out["blocked_counts"]["suspended"] += 1
                out["feasible"] = False
                out["blocked_by"] = out["blocked_by"] or "suspended"
                continue
            if (high is None or low is None or close is None or prev is None
                    or not len(high) or not len(low) or not len(prev)):
                continue
            pc = prev.iloc[i]
            if pd.isna(pc) or float(pc) <= 0:
                continue
            hi, lo = float(high.iloc[i]), float(low.iloc[i])
            # 买卖方向各判各的：买入侧只认「买不进」（一字涨停），
            # 卖出侧只认「卖不出」（一字跌停）。一字跌停时**买入是能成交的**
            # （板上是卖单），一字涨停时**卖出是能成交的**（板上是买单）。
            thr = thr_map.get(d, base_thr)
            blocked = (_is_limit_up(hi, lo, float(pc), thr) if is_buy
                       else _is_limit_down(hi, lo, float(pc), thr))
            if blocked:
                key = "limit_up" if is_buy else "limit_down"
                out["blocked_counts"][key] += 1
                out["feasible"] = False
                out["blocked_by"] = out["blocked_by"] or key
    return out


# ---------------------------------------------------------------- 主计算

def compute(positions_by_code: dict, close_by_code: dict, *,
            initial_capital: float = 100000.0,
            commission: float = 0.0003,
            stamp_duty: float = 0.001,
            slippage: float = 0.0005,
            min_commission: float = 5.0,
            benchmark_close: pd.Series | None = None,
            raw_by_code: dict | None = None,
            signal_meta: dict | None = None,
            lot_size: int = 100,
            tail: int | None = None,
            ruin_threshold: float | None = None,
            position_cap: float | None = None,
            limit_open_policy: str = _POLICY_KEEP,
            abnormal_by_code: dict | None = None,
            abnormal_filter: tuple | list | None = None,
            max_buy_price: float | None = None,
            buy_mode: str = BUY_MODE_OPEN,
            sell_mode: str = SELL_MODE_OPEN,
            sell_exit_mode: str = SELL_EXIT_OFF,
            take_profit_enabled: bool = True,
            stop_loss_enabled: bool = True,
            take_profit_pct: float = 0.10,
            stop_loss_pct: float = 0.10,
            stopped_out_cooldown: bool = False,
            st_intervals: dict | None = None,
            st_exclude: bool = False,
            st_build_mode: str = "block",
            ex_dividend_by_code: dict | None = None,
            drop_warn_ratio: float = 0.5) -> dict:
    """按目标权重序列 + 收盘价序列，统计组合净值、指标与逐笔明细。

    参数：
      positions_by_code  {code: Series(目标权重, 索引 YYYY-MM-DD)}
      close_by_code      {code: Series(hfq 收盘价, 索引 YYYY-MM-DD)}
      initial_capital    初始资金
      commission/stamp_duty/slippage/min_commission
                         成本模型（**全部进 equity**，口径见模块 docstring）
      benchmark_close    指数收盘价（可选）。**不给也会输出默认基准**：
                         等权全池买入持有（零数据依赖、与策略同池）
      raw_by_code        {code: DataFrame[open,high,low,close,volume]}（**未复权**），
                         用于整手/涨跌停/停牌/**涨停开盘应对**的可行性判定，也提供
                         **执行日开盘价**给新建仓定价与 open→close 收益；缺 open 时
                         显式计数并退回收盘价口径；调用方应只传**权重变动过**的 code
      lot_size           每手股数，0 = 不做整手约束
      limit_open_policy 「涨停开盘应对」三档（见 core/limit_price.py）：
                         keep=不撤单（现状）/ cancel=撤单（涨停开盘当日不建仓）/
                         reseal=涨停条件单（炸板后收盘仍封板才进，否则撤单）。
                         **全局生效**（所有策略同一套口径），撤单=该份额度当日为现金、
                         不重分配给其他票（与「一字涨停买不进」同一口径）。
      abnormal_by_code  {code: abnormal_detail(..., lag=1) 的逐日 DataFrame}，
                         已裁到回测区间；由 data.load_abnormal_for 独立取数（含预热）。
      st_intervals      {code: [ST 区间记录]}（point-in-time 风险警示状态，数据源 =
                         数据目录 `state/st_intervals.json`）→ 涨跌停幅度**逐日**取：
                         主板风险警示股 2026-07-06 新规生效前 ±5%、之后 10%；
                         双创 20%（含 ST）。不给 = 按板块幅度（旧口径）。
      abnormal_filter   过滤类型集合（price/turnover/severe/near），空=不过滤。
                         **买入时**判定：与一字板/撤单并列，拦下的建仓额度当日为现金、
                         不重分配；`valid=False`（判不出来）一律放行并显式计数。
      max_buy_price     买入价上限（元，未复权）。**信号日收盘价** > 此值即放弃建仓，
                         与一字板/撤单/异动并列，份额度当日为现金、不重分配。
                         None / <=0 = 不限制（与旧回测一致）。读数缺失 → 放行并显式计数。
                         ⚠️ 只管**建仓**；已持有的不受影响（按原策略卖出）。
      tail               只统计**最后 N 个交易日**（短窗口）
      drop_warn_ratio    持仓数骤降超过此比例记 WARNING
      buy_mode           买入价口径（**默认 open**）：
                         open         执行日**开盘价**买入（默认档：一律买得到，除非一字板）
                         limit_trigger 执行日**涨停价**买入（条件单触发口径，诊断档位；
                                      未触发 / 一字板 → 当日不建仓）
                         ⚠️ 只改**买入价与买入可达性**，卖出价（按 `sell_mode`）与
                         一字板 / 撤单 / 异动 / max_buy_price 等约束**全部照旧**。
      sell_mode          卖出价口径（**默认 open**）：
                         open  = 执行日**开盘价**（默认；卖出所得**当日即可用** →
                                 同日买卖在同一价格点完成 → 严格无前视）
                         close = 执行日**收盘价**（备选档；卖出所得当日收盘才到账 →
                                 当日买入只能用昨收结转的现金）
                         ⚠️ 这是**独立于 buy_mode 的另一个变量**，四种组合都是
                         独立的绩效口径 → 报告靠 `metrics.sell_mode` /
                         `metrics.equity_model` 自证（版本号见 EXECUTION_PROFILES）。
      sell_exit_mode    卖出止盈止损档位（**默认 off，逐位不改变旧口径**）：
                         off        不启用；
                         on         执行日 high/low 触及阈值 → 当日按 sell_mode 强平；
                         t0_next    执行日触发 → 下一执行日强平；
                         t0_ignore  执行日触发 → 只统计、不改仓位。
                         ⚠️ 触禁用执行日未复权 high/low 对比**当前持仓成本均价**
                         （分红扣减、送转不改总额）；日线分不出盘中触及时刻
                         → 「触及即卖」是已知近似，报告会显式声明。
                         ⚠️ 命中只把该票 target 置 0 → 走既有卖出通道（整手、
                         一字跌停顺延、sell_mode 定价、成本与逐笔全部照旧），
                         卖出所得**当日仍按原再平衡投给其他票**（不冻结）。
      take_profit_enabled / stop_loss_enabled
                        止盈 / 止损**独立启用开关**（默认都 True，与上一版行为一致）。
                        关闭的一侧不判触发、不进命中统计；两侧都关时非 off 档
                        也不产生任何强制卖出（净值与 off 一致），但仍独立标版本。
                        off 档忽略这两个开关（按未启用处理）。
      take_profit_pct   止盈阈值（归一化小数，0.10 = 涨 10% 触及即算命中）。
      stop_loss_pct     止损阈值（归一化小数，0.10 = 跌 10% 触及即算命中）。
                         两档阈值都是 5% 步进由前端保证；引擎只校验**启用那一侧**
                         的阈值 >0 且有限（关闭侧残留旧值不阻断回测）。
      stopped_out_cooldown
                        买回抑制开关（**仅参数占位**：落盘报告自证，引擎不实现
                         任何抑制逻辑，true/false 净值行为相同）。

    ⚠️ `Σweight > 1` 由 base._as_signals 在信号层就抛错了，这里不再兜底归一化——
    静默归一化会把策略 bug 改写成「半仓运行」，既不可解释也极难排查。
    """
    # 归因索引在这里**每次重置**：若由调用方单独调 set_trade_reasons()，上一次回测的
    # (code,date)→reason 会残留到这一次，导致明细里的理由来自别的策略/别的回测区间。
    # 显式入参 + 入口即重置，是唯一能杜绝「跨次回测串味」的做法。
    set_trade_reasons(signal_meta or {})

    # 止盈止损参数校验：off 档完全忽略阈值（旧调用、旧报告逐位不变）
    if sell_exit_mode not in SELL_EXIT_MODES:
        raise ValueError(
            f"未登记的止盈止损档位 {sell_exit_mode!r}；合法档位：{SELL_EXIT_MODES}。")
    if sell_exit_mode == SELL_EXIT_OFF:
        # off 档开关/阈值全部不生效 → 统一置 False，报告自证「没启用」
        take_profit_enabled = stop_loss_enabled = False
    else:
        take_profit_enabled = bool(take_profit_enabled)
        stop_loss_enabled = bool(stop_loss_enabled)
        # 只校验启用的一侧；关闭侧残留的旧阈值不该阻断回测
        for _name, _val, _on in (("take_profit_pct", take_profit_pct, take_profit_enabled),
                                 ("stop_loss_pct", stop_loss_pct, stop_loss_enabled)):
            if not _on:
                continue
            try:
                _v = float(_val)
            except (TypeError, ValueError):
                raise ValueError(f"{_name} 必须是有限正数（0.10 = 10%）") from None
            if not math.isfinite(_v) or _v <= 0:
                raise ValueError(f"{_name} 必须是有限正数（0.10 = 10%）")
        take_profit_pct = float(take_profit_pct)
        stop_loss_pct = float(stop_loss_pct)
    stopped_out_cooldown = bool(stopped_out_cooldown)

    codes: list[str] = []
    for code, pos in (positions_by_code or {}).items():
        close = close_by_code.get(code)
        if close is None or len(close) < 2 or pos is None or len(pos) < 2:
            continue
        codes.append(code)
    if not codes:
        raise RuntimeError("没有可统计的标的")

    # 对齐到「主日历」：全量回测（5000+ 只）时交集会被次新股压到只剩几天
    # （一只 9 月底上市的票只含几个交易日，一交集全组合就没了），故取并集，
    # 各标的缺失交易日 reindex 后按 0 收益补 —— 与「未持有即现金」口径一致。
    common = sorted({str(d)[:10] for c in codes for d in close_by_code[c].index})
    if tail and len(common) > tail:
        common = common[-tail:]
    if len(common) < 2:
        raise RuntimeError("对齐后的共同交易日不足，无法统计")
    T, C = len(common), len(codes)

    # ══════════════════════════════════════════════════════════════════
    # 显式资金 + 股数口径（**唯一默认口径**）的净值递推
    # ══════════════════════════════════════════════════════════════════
    #
    # 口径（详见 strategies/core/shares_model.py 的模块 docstring）：
    #   持仓 = **实际股数**；现金 = **真实余额**；
    #   净值 = 现金 + Σ 股数 × 未复权收盘价。
    #
    # 每日时序（执行日 t；目标来自信号日 t-1 的 W[t]）：
    #   1. 除权：送转股加股 + 现金分红到账（**必须先于成交**）
    #   2. 开盘价口径定目标：nav_open = 现金 + Σ 股数×开盘价
    #      目标股数 = floor(目标权重 × nav_open ÷ 买入成交价 ÷ 整手) × 整手
    #   3. **先卖后买**（默认档同一开盘价点 → 卖出所得当日可用 → 严格无前视）
    #   4. 收盘估值：nav = 现金 + Σ 股数 × 未复权收盘价
    #
    # ⚠️ **目标股数按买入成交价换算**（用户 2026-12-09 定）：默认档买入成交价
    #    = 开盘价 → 目标市值与目标股数同一基准 → 不需要事后修正，也不会出现
    #    「按收盘价定目标、却按开盘价成交」的错配。
    #
    # ⚠️ **每日再平衡到目标**（用户 2026-12-09 定）：每个执行日都把组合
    #    对齐到当日目标权重 → 非调仓日也会因价格漂移产生微调，
    #    换手与成本随之上升 → **与旧口径不可比**（schema_version 已 bump）。
    #
    # ⚠️ 为什么不再需要「收益因子矩阵」（OC / OC_TRIGGER）：
    #    旧权重口径靠因子表达「新建仓那部分吃哪段收益」，卖出价因子必须靠
    #    代数推导 → 写错过一次（`OC×(1+R)` 应为 `(1+R)/OC`）。新口径下持仓是
    #    **真实股数**、成交是**真实现金流** → 收益直接来自「股数 × 价格变化」，
    #    那类错误从根上消失。

    # ---- 目标权重矩阵 W（含单股仓位上限截断）+ hfq 日收益矩阵 R ----
    # ⚠️ 用 float32：全市场 5559 只 × 730 天，float64 每张矩阵 16MB。
    W = np.zeros((T, C), dtype=np.float32)
    R = np.zeros((T, C), dtype=np.float32)
    # ⚠️ **数据错误防护**（针对 hfq 序列）：实测本地库因复权因子缺失出现过
    #    -88% ~ -96% 的假跌幅（2024-06 之后的送转事件没补上，除权跳空原样
    #    留在 hfq 里）。A 股单日涨跌停是 ±10%（双创 ±20%），-90% 只能是数据错误。
    # ⚠️ **新口径下净值不再由 hfq 决定**（净值走 raw 价 + 显式除权），
    #    这层防护现在的作用是**保护等权基准曲线**（基准用 hfq 收益）。
    n_bad = 0
    bad_codes: set[str] = set()
    # ---- 单股仓位上限（默认不限 = 按策略给的仓位执行）----
    # 口径：策略给的**目标权重**逐票取 min(权重, 上限)；上限是「占组合净值比例」。
    # ⚠️ 为什么截在这一步（权重矩阵是权重进入成交/成本/明细的**唯一入口**）：
    #    在这里截断 → 成交、严格成交模型、成本、胜率、逐笔明细全部自动一致。
    # ⚠️ 截断只变小不变大 → `Σweight ≤ 1` 的硬约束不可能被破坏。
    # ⚠️ 截断**必须留痕**：静默改权重 = 静默改数据（以为按策略仓位在跑、实际被压低，
    #    却没人知道）→ 统计进 metrics，并在 flags 里给一条人读说明。
    cap = None
    if position_cap is not None and float(position_cap) > 0:
        cap = min(1.0, float(position_cap))
    capped_codes: set[str] = set()
    capped_points = 0
    for j, code in enumerate(codes):
        w = positions_by_code[code].reindex(common).fillna(0.0).to_numpy(dtype=np.float32)
        if cap is not None:
            over = w > np.float32(cap) * (1.0 + _CAP_TOL)   # 容差与 cap_weight 一致
            n_over = int(over.sum())
            if n_over:
                capped_codes.add(code)
                capped_points += n_over
                w = np.where(over, np.float32(cap), w)
        W[:, j] = w
        px = close_by_code[code].reindex(common).astype(float)
        r = px.pct_change()
        # inf 来自「昨收为 0」的分母，NaN 来自停牌/未交易日 —— 一律按 0 收益处理
        r = r.replace([np.inf, -np.inf], np.nan).fillna(0.0)
        bad = r.abs() > _IMPOSSIBLE_RET
        nb = int(bad.sum())
        if nb:
            n_bad += nb
            bad_codes.add(code)
            r = r.mask(bad, 0.0)      # 判为数据错误，当日按 0 收益，并计入 flags
        R[:, j] = r.to_numpy(dtype=np.float32)

    # ---- 信号整体右移一格：W[t] = 信号日 t-1 的目标 → 执行日 t 生效 ----
    # ⚠️ 首日强制空仓：区间外的信息不能带进来（第一行没有上一交易日信号）。
    # ⚠️ 这也是「信号=当日持仓信息」与「执行=次日」的连接点：
    #    执行日 t 的目标 = 信号日 t-1 收盘时的目标仓位。
    for j in range(C):
        w_sig = W[:, j].copy()
        W[0, j] = 0.0
        if T > 1:
            W[1:, j] = w_sig[:-1]

    # ---- 逐日价格矩阵（未复权 raw）----
    # ⚠️ **raw 数据只覆盖「权重变动过的票」**（见 backtest.run_backtest）：
    #    凡是目标权重曾经非零的票必然出现过一次 0→w 的变动 → 都在 changed 集合里
    #    → **持仓过的票一定拿得到 raw 价**（设计稿 §3.2 的结论，已复核）。
    #    少数票取价失败 → 目标权重无法执行 → **显式计数 + flag**，
    #    绝不静默当成「不建仓」。
    #
    # 矩阵语义（T×C，float32）：
    #   px_open  开盘价（默认档的买入/卖出成交价）；0 = 当日无 bar
    #   px_ref   **目标换算价**（默认档 = 开盘价；涨停触发档 = 涨停价）
    #   px_buy   买入成交价；0 = 当日买不到（无 bar / 条件单未触发）
    #   px_sell  卖出成交价（默认档 = 开盘价；收盘卖档 = 收盘价）；0 = 当日无 bar
    #   px_val   估值价（收盘价；停牌沿用最后有效收盘价）；0 = 从未有过行情
    #   px_bar   当日有有效 bar（bool）→ 当日可成交
    px_open = np.zeros((T, C), dtype=np.float32)
    px_ref = np.zeros((T, C), dtype=np.float32)
    px_buy = np.zeros((T, C), dtype=np.float32)
    px_sell = np.zeros((T, C), dtype=np.float32)
    px_val = np.zeros((T, C), dtype=np.float32)
    #: 执行日未复权最高/最低价（止盈止损触发判定；0 = 当日无有效 bar/缺字段）
    px_high = np.zeros((T, C), dtype=np.float32)
    px_low = np.zeros((T, C), dtype=np.float32)
    px_bar = np.zeros((T, C), dtype=bool)
    #: 信号日未复权收盘价（执行日的上一个交易日）→ 供「买入价上限」明细留痕
    px_sig_close = np.zeros((T, C), dtype=np.float32)
    # 成交约束掩码（T×C，bool）。**物理约束与策略主动放弃分开归因**：
    #   m_buy_phys   一字涨停 → 买不进（物理约束；板上全是买单）
    #   m_sell_phys  一字跌停 → 卖不出（物理约束；板上全是卖单）
    #   m_cancel     涨停开盘应对 → 放弃**建仓**（策略主动）
    #   m_abnormal   异动过滤 → 放弃**建仓**（策略主动）
    #   m_price_cap  买入价上限 → 放弃**建仓**（策略主动）
    #   m_trigger    涨停触发未命中 → 当日不买（诊断档）
    #   m_st         当日视角 ST/*ST → 放弃**建仓**（范围剔除的动态部分）
    m_buy_phys = np.zeros((T, C), dtype=bool)
    m_sell_phys = np.zeros((T, C), dtype=bool)
    m_cancel = np.zeros((T, C), dtype=bool)
    m_st = np.zeros((T, C), dtype=bool)
    m_abnormal = np.zeros((T, C), dtype=bool)
    m_abnormal_undet = np.zeros((T, C), dtype=bool)
    m_price_cap = np.zeros((T, C), dtype=bool)
    m_price_undet = np.zeros((T, C), dtype=bool)
    m_trigger = np.zeros((T, C), dtype=bool)
    # 价格降级与缺数留痕（**绝不静默造价**）
    open_fallback_points = 0     # 有 bar 但缺开盘价 → 当日不可交易的次数
    trigger_fallback_points = 0  # 涨停触发档：触发了但拿不到涨停价 → 当日不买
    no_raw_codes: set[str] = set()   # 有目标权重却拿不到 raw 价 → 目标无法执行

    for j, code in enumerate(codes):
        # 当日视角 ST/*ST 掩码：与涨跌停幅度同源（core/st_intervals.st_day_types），
        # 按组合交易日轴 common 逐日判。只用于拦「建仓」，已持有票不受影响
        # （戴帽期间仍按当日 ST 幅度算涨跌停，见下方 thr_row）。
        if st_exclude:
            st_type_row = _st_day_types((st_intervals or {}).get(code), common)
            m_st[:, j] = np.asarray(
                [_is_risk_warning(t) for t in st_type_row], dtype=bool)
        raw = (raw_by_code or {}).get(code)
        has_raw = raw is not None and "close" in getattr(raw, "columns", [])
        if not has_raw:
            if np.any(W[:, j] > _EPS):
                no_raw_codes.add(code)
            continue
        rcols = {str(d)[:10]: i for i, d in enumerate(raw.index)}
        take = np.array([rcols.get(d, -1) for d in common], dtype=np.int64)
        has = take >= 0

        def _pick(series, _take=take, _has=has, _T=T):
            """把该票自己 K 线上的序列对齐到 common（无 bar 的日子为 NaN）。"""
            out = np.full(_T, np.nan)
            if series is None:
                return out
            v = series.to_numpy(dtype=float)
            out[_has] = v[_take[_has]]
            return out

        rclose = raw["close"].astype(float)
        ropen = raw["open"].astype(float) if "open" in getattr(raw, "columns", []) else None
        rhigh = raw["high"].astype(float) if "high" in getattr(raw, "columns", []) else None
        rlow = raw["low"].astype(float) if "low" in getattr(raw, "columns", []) else None

        close_a = _pick(rclose)
        open_a = _pick(ropen)
        high_a = _pick(rhigh)
        low_a = _pick(rlow)
        # 有效 bar：收盘价存在且为正
        bar = np.isfinite(close_a) & (close_a > 0)
        if not bar.any():
            if np.any(W[:, j] > _EPS):
                no_raw_codes.add(code)
            continue
        # 开盘价缺失（有 bar 但没开盘价）→ 当日**不可交易**（不造价）
        open_missing = bar & ~(np.isfinite(open_a) & (open_a > 0))
        if open_missing.any():
            open_fallback_points += int(open_missing.sum())
            bar = bar & ~open_missing
        px_bar[:, j] = bar
        px_open[:, j] = np.where(bar, np.nan_to_num(open_a, nan=0.0), 0.0)
        # 止盈止损用执行日 high/low；缺字段/无 bar → 0（按「判不出来」计数，不当没触发）
        px_high[:, j] = np.where(bar, np.nan_to_num(high_a, nan=0.0), 0.0)
        px_low[:, j] = np.where(bar, np.nan_to_num(low_a, nan=0.0), 0.0)
        # 估值价：收盘价；停牌（无 bar）沿用**最后有效收盘价**
        px_val[:, j] = np.where(bar, np.nan_to_num(close_a, nan=0.0), 0.0)
        if (~bar).any():
            last = pd.Series(np.where(bar, close_a, np.nan)).ffill().to_numpy(dtype=float)
            px_val[:, j] = np.where(np.isfinite(last), last, 0.0)

        # ---- 物理约束：一字板（唯一实现在 core/limit_price.py）----
        # ⚠️ 昨收取**该票自己上一根 K 线**的收盘（停牌跨天时交易所也用最后一个收盘价）
        prev_close = np.full(T, np.nan)
        prev_in_series = np.concatenate(([np.nan], rclose.to_numpy(dtype=float)[:-1]))
        prev_close[has] = prev_in_series[take[has]]
        # ⚠️ 幅度**逐日**取（不是每票一个常量）：主板风险警示股在 2026-07-06
        # 新规生效前是 ±5%（point-in-time 判定 → 同一只票戴帽前 10%、戴帽期间 5%、
        # 摘帽后 10%）。老口径一律按 10% → 历史 ST 的「一字跌停卖不出」判不出来
        # → 按开盘价成交 → 收益偏乐观（口径要点见 core/limit_price.py）。
        base_thr = _limit_pct(code)
        raw_days = [str(d)[:10] for d in raw.index]
        thr_row = _limit_pct_series(code, raw_days,
                                    _st_day_types((st_intervals or {}).get(code),
                                                  raw_days))
        thr_map = {d: float(v) for d, v in zip(raw_days, thr_row)}
        thr_j = np.fromiter((thr_map.get(d, base_thr) for d in common),
                            dtype=float, count=T)
        up_px, dn_px = _limit_prices(prev_close, thr_j)
        one_up = bar & np.isfinite(up_px) & (up_px > 0) & (low_a >= up_px)
        one_dn = bar & np.isfinite(dn_px) & (dn_px > 0) & (high_a <= dn_px)
        m_buy_phys[:, j] = one_up
        m_sell_phys[:, j] = one_dn

        # ---- 买入成交价 / 目标换算价 ----
        if buy_mode == BUY_MODE_LIMIT_TRIGGER:
            # 诊断档：条件单在**涨停价**成交 → 成交价 = 涨停价（不是开盘价）
            trig, up_trig = _limit_trigger_buy(
                np.nan_to_num(close_a, nan=0.0), np.nan_to_num(high_a, nan=0.0),
                np.nan_to_num(low_a, nan=0.0), np.nan_to_num(prev_close, nan=0.0), thr_j)
            trig = np.asarray(trig, dtype=bool) & bar
            up_trig = np.asarray(up_trig, dtype=float)
            ok_px = trig & np.isfinite(up_trig) & (up_trig > 0)
            trigger_fallback_points += int((trig & ~ok_px).sum())
            px_ref[:, j] = np.where(ok_px, up_trig, px_open[:, j])
            px_buy[:, j] = np.where(ok_px, up_trig, 0.0)
            # ⚠️ 一字板当天归**物理拦截**（买不进），不再重复记成「条件单未触发」
            m_trigger[:, j] = (~trig) & (~one_up)
        else:
            px_ref[:, j] = px_open[:, j]
            px_buy[:, j] = px_open[:, j]
        # ---- 卖出成交价 ----
        if sell_mode == SELL_MODE_OPEN:
            px_sell[:, j] = px_open[:, j]
        else:
            px_sell[:, j] = np.where(bar, np.nan_to_num(close_a, nan=0.0), 0.0)

        # ---- 「涨停开盘应对」三档（策略主动撤单，只拦建仓）----
        if limit_open_policy != _POLICY_KEEP and ropen is not None and rhigh is not None \
                and rlow is not None:
            acts = np.array([
                _limit_open_action(float(ropen.iloc[i]), float(rhigh.iloc[i]),
                                   float(rlow.iloc[i]), float(rclose.iloc[i]),
                                   float(prev_in_series[i]) if np.isfinite(prev_in_series[i]) else 0.0,
                                   float(thr_row[i]), limit_open_policy)
                for i in range(len(raw.index))])
            m_cancel[:, j] = pd.Series(acts == _ACT_CANCEL, index=raw.index) \
                .reindex(common).fillna(False).to_numpy()

        # ---- 买入价上限（信号日收盘价，未复权）----
        # ⚠️ 信号日 = 执行日的**上一个 common 交易日**（W 已右移一格）。
        if max_buy_price is not None and float(max_buy_price) > 0:
            sig_close = np.full(T, np.nan)
            if T > 1:
                sig_close[1:] = close_a[:-1]
            px_sig_close[:, j] = sig_close      # 留痕：明细里报「判超限的那个价」
            m_price_cap[:, j] = np.isfinite(sig_close) & (sig_close > float(max_buy_price))
            m_price_undet[:, j] = ~np.isfinite(sig_close)

    # ---- 买入时异动过滤（独立取数、lag=1，判不出来一律放行并计数）----
    if abnormal_filter:
        from formulas.abnormal import abnormal_block as _abnormal_block
        for j, code in enumerate(codes):
            ab_detail = (abnormal_by_code or {}).get(code)
            if ab_detail is None:
                continue
            aligned = ab_detail.reindex(common)
            blocked, undet = _abnormal_block(aligned, abnormal_filter)
            m_abnormal[:, j] = np.asarray(blocked, dtype=bool)
            m_abnormal_undet[:, j] = np.asarray(undet, dtype=bool)

    # ---- 除权除息事件（送转股 + 现金分红）→ 按执行日归组 ----
    # ⚠️ **只认「已实施」的记录**（_load_ex_dividends 内已过滤）：
    #    预案类记录的除权日在未来 → 提前调整股数 = 前视偏差。
    ex_by_day: dict[int, list[tuple[int, float, float]]] = {}
    for j, per_day in _load_ex_dividends(ex_dividend_by_code, codes, common).items():
        for t, (factor, dps) in per_day.items():
            ex_by_day.setdefault(t, []).append((j, factor, dps))

    # ══════════════════════════════════════════════════════════════════
    # 账本与逐日递推
    # ══════════════════════════════════════════════════════════════════
    ledger = SharesLedger(codes=codes, initial_capital=initial_capital, lot_size=lot_size)
    nav = np.zeros(T, dtype=float)
    ret = np.zeros(T, dtype=float)
    util = np.zeros(T, dtype=float)      # 收盘时的持仓占净值比例
    n_pos = np.zeros(T, dtype=float)     # 当日持仓只数（股数 > 0）
    turnover = np.zeros(T, dtype=float)  # (买入额 + 卖出额) / 昨日净值
    n_events = 0                         # 目标权重变动次数（信号层口径，跨成交模型可比）
    cost_sum = {"commission": 0.0, "stamp_duty": 0.0, "slippage": 0.0, "min_commission": 0.0}
    cost_total = 0.0
    # 逐日成交事件（真实现金流）→ 供逐笔明细与成本分桶复用
    # 结构：{列下标: [(t, code, shares, price, cost, amount), ...]}
    buy_events: dict[int, list[tuple]] = {}
    sell_events: dict[int, list[tuple]] = {}
    ex_events_log: dict[int, list[tuple]] = {}
    # ---- 成交受限的计数与明细 ----
    n_buy_blocked = 0        # 一字涨停 → 买不进（物理约束）
    n_sell_deferred = 0      # 一字跌停 → 卖不出（延后到能卖那天）
    n_buy_canceled = 0       # 「涨停开盘应对」撤单 → 放弃建仓（策略主动）
    canceled_weight = 0.0    # 被撤单的建仓涉及的目标权重合计
    n_st_skipped = 0         # 当日视角 ST/*ST → 放弃建仓（范围剔除的动态部分）
    st_skipped_weight = 0.0
    n_abnormal_skipped = 0   # 异动过滤命中 → 放弃建仓（策略主动）
    abnormal_weight = 0.0
    n_abnormal_undecidable = 0   # 异动判不出来（valid=False）而默认放行的次数
    abnormal_active_dates: set[str] = set()
    n_price_skipped = 0      # 买入价上限 → 放弃建仓（策略主动）
    price_skipped_weight = 0.0
    n_price_undecidable = 0  # 信号日收盘价缺失而默认放行的次数
    n_limit_trigger_missed = 0   # 涨停触发未命中 → 当日不买（诊断档）
    limit_trigger_missed_weight = 0.0
    blocked_builds: list[dict] = []   # 买入被拦的逐条明细
    deferred_sells: list[dict] = []   # 清仓延后的逐条明细
    pending_sell: dict[int, int] = {}  # 列下标 → 首次被跌停挡住的执行日下标
    # ---- 卖出止盈止损（off 档这些计数恒为 0）----
    n_exit_tp_hits = 0        # 止盈命中（「交易日×票」，可同日与止损同现）
    n_exit_sl_hits = 0        # 止损命中（同上）
    n_exit_ignored = 0        # t0_ignore：命中但只统计、不卖
    n_exit_deferred = 0       # t0_next：触发后于下一执行日实际进入强平
    n_exit_acted = 0          # 真正卖出成交的强平次数
    n_exit_blocked = 0        # 强平当日一字跌停卖不出（复用既有顺延）
    n_exit_undecidable = 0    # 持仓但 high/low 缺失 → 判不出来，不当没触发
    pending_exit: dict[int, int] = {}        # 列下标 → t0_next 触发日下标
    pending_exit_reason: dict[int, str] = {}  # 列下标 → 触发原因
    #: 列下标 → 触发价（阈值价）。t0_next 触发时记下，动作日再取出来做**留痕**
    #: （成交价按动作日的 sell_mode，不用前一天的价去成交）。
    pending_exit_px: dict[int, float] = {}
    exit_reasons: dict[tuple[str, str], tuple[str, dict]] = {}  # 逐笔卖出理由覆盖
    # 两侧开关都关（或 off 档）→ 不判触发、不产生 pending；仍保留档位标记供报告自证
    exit_active = (sell_exit_mode != SELL_EXIT_OFF
                   and (take_profit_enabled or stop_loss_enabled))
    # ---- 破产（阈值截断 / 净值归零）----
    bankrupt_idx = -1
    nav_zero_idx = -1

    for t in range(T):
        if bankrupt_idx >= 0:
            # 已破产：清仓冻结（阈值触发的**行为**）。
            # 持仓按当日收盘价变现 → 此后净值就是现金（冻结），不再随行情变动。
            for j in np.flatnonzero(ledger.shares > 0):
                px = float(px_val[t, j])
                if px > 0:
                    ledger.sell(int(j), int(ledger.shares[j]), px, 0.0)
            nav[t] = ledger.cash
            ret[t] = 0.0
            util[t] = 0.0
            n_pos[t] = 0
            turnover[t] = 0.0
            continue

        # ---- 1) 除权：送转股加股 + 现金分红到账（必须在成交之前）----
        for (j, factor, dps) in ex_by_day.get(t, ()):
            added, dividend = ledger.apply_ex_dividend(j, factor, dps)
            if added or dividend:
                # 记进逐笔 → 明细的股数/金额与账本一致（送股不是成交，
                # 但它改变了持仓股数 → 不记的话明细的股数会与净值对不上）
                ex_events_log.setdefault(j, []).append((t, codes[j], added, dividend))

        # ---- 1b) 卖出止盈止损：执行日 high/low 判定 → 强制清仓掩码 ----
        # ⚠️ 只看**昨日结转的持仓**（今天买入的股不参与今天的判定，否则前视）；
        #    除权已在 1) 处理 → 成本基准与当日 raw 价同量纲。
        force_exit_today = np.zeros(C, dtype=bool)
        exit_reason_today: dict[int, str] = {}
        # 列下标 → **触发价**（阈值价）：今天动作的强平成交价（on 档直接当成交价用）
        exit_trigger_px: dict[int, float] = {}
        if exit_active:
            # t0_next：上一执行日触发的，今天动作；停牌日不动作但保留到能交易为止
            for _j in list(pending_exit):
                _j = int(_j)
                # 停牌（无 bar）→ 今天动作不了，但触发没有失效 → 保留到能卖那天；
                # 已经不在持仓（策略自己卖了）→ 挂起状态作废，避免隔几天突然冒出来。
                if int(ledger.shares[_j]) <= 0:
                    pending_exit.pop(_j, None)
                    pending_exit_reason.pop(_j, None)
                    pending_exit_px.pop(_j, None)
                    continue
                if not bool(px_bar[t, _j]):
                    continue
                pending_exit.pop(_j, None)
                _reason = pending_exit_reason.pop(_j, "止盈止损触发")
                # 触发价只作**留痕**：t0_next 的成交发生在今天（下一执行日），
                # 成交价按今天的 sell_mode —— 不能拿前一天的触发价去成交。
                _tp = pending_exit_px.pop(_j, 0.0)
                if _tp > 0:
                    exit_trigger_px[_j] = _tp
                force_exit_today[_j] = True
                exit_reason_today[_j] = _reason
                n_exit_deferred += 1

            # 今日新触发：high ≥ 成本×(1+止盈) 或 low ≤ 成本×(1−止损)
            for _j in np.flatnonzero(ledger.shares > 0):
                _j = int(_j)
                _cost = ledger.cost_price(_j)
                if _cost <= 0:
                    continue
                _hi = float(px_high[t, _j])
                _lo = float(px_low[t, _j])
                if not (bool(px_bar[t, _j]) and _hi > 0 and _lo > 0):
                    # 判不出来 = 不知道 ≠ 没有 → 显式计数，绝不静默当没触发
                    n_exit_undecidable += 1
                    continue
                # 独立开关：关闭的一侧完全不参与判定，也不计命中
                _hit_tp = (take_profit_enabled
                           and _hi >= _cost * (1.0 + take_profit_pct))
                _hit_sl = (stop_loss_enabled
                           and _lo <= _cost * (1.0 - stop_loss_pct))
                if not (_hit_tp or _hit_sl):
                    continue
                n_exit_tp_hits += int(_hit_tp)
                n_exit_sl_hits += int(_hit_sl)
                # 日线分不出同日先后 → 双触保守按止损优先（文档显式声明）
                _reason = "止损触发" if _hit_sl else "止盈触发"
                # **触发价 = 阈值价**：止盈 = 成本×(1+止盈)、止损 = 成本×(1−止损)。
                # 触发的瞬间能成交的就是这个价（限价止盈单 / 止损市价单的成交价），
                # 且它必然落在当日 [low, high] 区间内 → 不是臆造的价格。
                # on 档当天就按这个价卖；t0_next 只留痕（成交在下一执行日）。
                _trigger_px = (_cost * (1.0 - stop_loss_pct) if _hit_sl
                               else _cost * (1.0 + take_profit_pct))
                if sell_exit_mode == SELL_EXIT_ON:
                    force_exit_today[_j] = True
                    exit_reason_today[_j] = _reason
                    exit_trigger_px[_j] = _trigger_px
                elif sell_exit_mode == SELL_EXIT_NEXT:
                    pending_exit[_j] = t
                    pending_exit_reason[_j] = _reason
                    pending_exit_px[_j] = _trigger_px
                else:  # t0_ignore：只留痕，不改仓位
                    n_exit_ignored += 1

        nav_prev = nav[t - 1] if t > 0 else float(initial_capital)
        if nav_prev <= 0:
            nav_prev = float(initial_capital)
        w_t = W[t].astype(np.float64)

        # ---- 2) 开盘价口径的组合总资产 → 目标股数 ----
        # 持仓按**开盘价**估值（当日的执行价）→ 目标市值与目标股数同一基准。
        # 不可交易的持仓（停牌）按最后有效收盘价估值。
        val_open = np.where(px_bar[t], px_open[t], px_val[t]).astype(np.float64)
        nav_open = ledger.cash + float(np.dot(ledger.shares.astype(np.float64), val_open))

        tradable = px_bar[t]
        held = ledger.shares.astype(np.float64)
        # 实验档 st_build_mode='half'：戴帽票建仓目标权重减半（仍可买、仓位砍半），
        # 已持有票不动。默认 'block' 完全不缩放 → 生产行为零改变。
        if st_exclude and st_build_mode == "half":
            w_t = np.where(m_st[t] & (held <= 0), w_t * 0.5, w_t)
        # 目标股数：可成交且目标权重>0 → floor 到整手；可成交且目标权重=0 → 清仓；
        # 不可成交（停牌）→ 保持原股数（当日无法调仓）
        target = np.where(tradable, 0.0, held)
        # 止盈止损命中只把该票目标清 0 → 复用既有卖出通道；停牌日不动，
        # 其他票的 target 不变 → 卖出所得仍按原再平衡当日投出去（不冻结）。
        force_apply = force_exit_today & tradable
        if force_apply.any():
            target = np.where(force_apply, 0.0, target)
        # ⚠️ 必须排除止盈止损强平票：否则下面按 w_t 算目标时又把 target 覆盖回持仓，
        #    命中只留统计、不真卖（实测过：hits=1 但 trades 里没有卖出）。
        ok = tradable & (w_t > 0) & (px_ref[t] > 0) & ~force_apply
        if ok.any():
            raw_target = w_t[ok] * nav_open / px_ref[t][ok].astype(np.float64)
            if lot_size > 0:
                target[ok] = np.floor(raw_target / lot_size) * lot_size
            else:
                target[ok] = np.floor(raw_target)

        diff = target - held
        buy_sh = np.maximum(diff, 0.0)
        sell_sh = np.maximum(-diff, 0.0)
        # 买入必须整手（A 股规则：买入 100 股的整数倍）
        if lot_size > 0:
            buy_sh = np.floor(buy_sh / lot_size) * lot_size
        # ⚠️ 卖出的**剩余持仓**必须仍是整手（A 股：不足 100 股要一次性卖出）
        #    → 卖出量向下取整到「剩余 = 整手」，否则会留下零股。
        if lot_size > 0:
            keep = np.floor((held - sell_sh) / lot_size) * lot_size
            sell_sh = held - keep

        # ---- 3) 成交约束（物理约束与策略主动放弃**分开归因**）----
        is_build = held <= 0     # 建仓（从零建仓）才受策略主动约束
        want_buy = buy_sh > 0
        want_sell = sell_sh > 0
        # 物理约束：涨停板上全是买单 → **买不进**（任何买入都拦）；
        #           跌停板上全是卖单 → **卖不出**（任何卖出都拦）。
        blocked_buy_phys = m_buy_phys[t] & want_buy
        blocked_sell_phys = m_sell_phys[t] & want_sell
        if sell_exit_mode != SELL_EXIT_OFF:
            n_exit_blocked += int((force_apply & blocked_sell_phys).sum())
        # 策略主动放弃：只拦**建仓**（已持有的按目标继续持有，不受这些条件影响）
        blocked_cancel = m_cancel[t] & want_buy & is_build
        blocked_abnormal = m_abnormal[t] & want_buy & is_build
        blocked_price = m_price_cap[t] & want_buy & is_build
        blocked_trigger = m_trigger[t] & want_buy
        # 当日视角 ST/*ST：只拦建仓；已持有的票按策略卖信号 + 当日 ST 幅度正常处理。
        # 'half' 实验档不拦（仓位已在 w_t 处减半）。
        blocked_st = m_st[t] & want_buy & is_build if st_build_mode == "block" else np.zeros(C, dtype=bool)

        # ---- 4) 成交：默认档先卖后买（同一开盘价点 → 卖出所得当日可用）----
        # ⚠️ 收盘卖档：卖出在**收盘**、买入在**开盘** → 卖出所得当日收盘才到账，
        #    **当日买入用不到** → 买入预算只能是昨收结转的现金（与 v3 同期语义）。
        sell_first = (sell_mode == SELL_MODE_OPEN)
        buy_px = px_buy[t].astype(np.float64)
        sell_px = px_sell[t].astype(np.float64)
        buy_gross = 0.0
        sell_gross = 0.0

        def _do_sells(_t=t):
            """执行卖出 → 现金进账。返回卖出毛额。"""
            nonlocal sell_gross, cost_total, n_exit_acted
            gross = 0.0
            for j in np.flatnonzero(want_sell & ~blocked_sell_phys):
                j = int(j)
                sh = int(sell_sh[j])
                px = float(sell_px[j])
                _px_source = "sell_mode"
                if sell_exit_mode == SELL_EXIT_ON and force_apply[j]:
                    # on 档强平：**按触发价成交**（阈值价）→ 不再跟 sell_mode 的
                    # 开盘/收盘价。触发的瞬间能成交的就是这个价，且必然落在当日
                    # [low, high] 内（触发条件本身保证了这一点）。
                    _tp = exit_trigger_px.get(j, 0.0)
                    if _tp > 0:
                        px = _tp
                        _px_source = "trigger"
                if sh <= 0 or px <= 0:
                    continue
                amt = sh * px
                cost = _trade_cost(amt, commission, stamp_duty, slippage, min_commission,
                                   is_sell=True)
                ledger.sell(j, sh, px, cost)
                sell_events.setdefault(j, []).append((_t, codes[j], sh, px, cost, amt))
                if sell_exit_mode != SELL_EXIT_OFF and force_apply[j]:
                    n_exit_acted += 1
                    _sig_day = common[_t - 1] if _t > 0 else common[_t]
                    _tpx = exit_trigger_px.get(j, 0.0)
                    exit_reasons[(codes[j], _sig_day)] = (
                        exit_reason_today.get(j, "止盈止损触发"),
                        {"sell_exit_mode": sell_exit_mode,
                         "sell_price_source": _px_source,
                         "trigger_price": round(_tpx, 4) if _tpx > 0 else None})
                gross += amt
                cost_total += cost
                pro = amt * commission
                com = max(pro, min_commission) if min_commission > 0 else pro
                cost_sum["commission"] += pro
                cost_sum["min_commission"] += max(0.0, com - pro)
                cost_sum["stamp_duty"] += amt * stamp_duty
                cost_sum["slippage"] += amt * slippage
                if j in pending_sell:
                    pt = pending_sell.pop(j)
                    deferred_sells.append({
                        "code": codes[j], "planned_date": common[pt],
                        "date": common[_t], "deferred_days": _t - pt,
                        "status": "sold", "reason": "limit_down", "price": px})
            sell_gross += gross
            return gross

        def _do_buys(budget, _t=t):
            """执行买入 → 现金出账（受现金余额约束）。返回买入毛额。"""
            nonlocal buy_gross, cost_total
            gross = 0.0
            idx = np.flatnonzero(want_buy & ~blocked_buy_phys & ~blocked_cancel
                                 & ~blocked_abnormal & ~blocked_price & ~blocked_trigger
                                 & ~blocked_st)
            if not idx.size:
                return gross
            want = buy_sh[idx]
            prices = buy_px[idx]
            got, _spent, capped = allocate_buys(want, prices, budget, lot_size)
            if capped:
                ledger.cash_capped_buys += 1
                ledger.cash_capped_shares += int((want - got.astype(np.float64)).sum())
            for k, j in enumerate(idx):
                j = int(j)
                sh = int(got[k])
                if sh <= 0:
                    ledger.cash_blocked_buys += 1
                    continue
                px = float(prices[k])
                amt = sh * px
                cost = _trade_cost(amt, commission, stamp_duty, slippage, min_commission,
                                   is_sell=False)
                ledger.buy(j, sh, px, cost)
                buy_events.setdefault(j, []).append((_t, codes[j], sh, px, cost, amt))
                gross += amt
                cost_total += cost
                pro = amt * commission
                com = max(pro, min_commission) if min_commission > 0 else pro
                cost_sum["commission"] += pro
                cost_sum["min_commission"] += max(0.0, com - pro)
                cost_sum["slippage"] += amt * slippage
            buy_gross += gross
            return gross

        if sell_first:
            # 同一开盘价点：先卖后买 → 卖出所得当日可用
            _do_sells()
            _do_buys(ledger.cash)
        else:
            # 收盘卖档：买入在开盘、卖出在收盘 → 当日买入只能用昨收结转的现金
            _do_buys(ledger.cash)
            _do_sells()

        # ---- 5) 约束未通过的那些：计数 + 逐条明细 ----
        for j in np.flatnonzero(blocked_buy_phys):
            j = int(j)
            n_buy_blocked += 1
            blocked_builds.append({
                "code": codes[j], "date": common[t],
                "signal_date": common[t - 1] if t > 0 else "",
                "reason": "limit_up", "weight": float(w_t[j])})
        for j in np.flatnonzero(blocked_cancel):
            j = int(j)
            n_buy_canceled += 1
            canceled_weight += float(w_t[j])
            blocked_builds.append({
                "code": codes[j], "date": common[t],
                "signal_date": common[t - 1] if t > 0 else "",
                "reason": "limit_open_cancel", "weight": float(w_t[j])})
        for j in np.flatnonzero(blocked_st):
            j = int(j)
            n_st_skipped += 1
            st_skipped_weight += float(w_t[j])
            blocked_builds.append({
                "code": codes[j], "date": common[t],
                "signal_date": common[t - 1] if t > 0 else "",
                "reason": "st_risk_warning", "weight": float(w_t[j])})
        for j in np.flatnonzero(blocked_abnormal):
            j = int(j)
            n_abnormal_skipped += 1
            abnormal_weight += float(w_t[j])
            blocked_builds.append({
                "code": codes[j], "date": common[t],
                "signal_date": common[t - 1] if t > 0 else "",
                "reason": "abnormal", "filter_types": list(abnormal_filter),
                "weight": float(w_t[j])})
            abnormal_active_dates.add(common[t])
        for j in np.flatnonzero(blocked_price):
            j = int(j)
            n_price_skipped += 1
            price_skipped_weight += float(w_t[j])
            # ⚠️ `signal_close` = 信号日未复权收盘价（判超限的那个价）→
            #    报告读者要靠它核对「为什么被拦」，不能只给「超过上限」这个结论。
            _sig_px = float(px_sig_close[t, j])
            blocked_builds.append({
                "code": codes[j], "date": common[t],
                "signal_date": common[t - 1] if t > 0 else "",
                "reason": "price_above_max", "max_price": float(max_buy_price),
                "signal_close": (round(_sig_px, 2) if _sig_px > 0 else None),
                "weight": float(w_t[j])})
        for j in np.flatnonzero(blocked_trigger):
            j = int(j)
            n_limit_trigger_missed += 1
            limit_trigger_missed_weight += float(w_t[j])
            blocked_builds.append({
                "code": codes[j], "date": common[t],
                "signal_date": common[t - 1] if t > 0 else "",
                "reason": "limit_trigger_missed", "weight": float(w_t[j])})
        for j in np.flatnonzero(blocked_sell_phys):
            j = int(j)
            n_sell_deferred += 1
            if j not in pending_sell:
                pending_sell[j] = t
        # 判不出来 = 不知道 ≠ 没有 → 默认放行，但显式计数
        n_abnormal_undecidable += int((m_abnormal_undet[t] & want_buy & is_build).sum())
        n_price_undecidable += int((m_price_undet[t] & want_buy & is_build).sum())
        # 延后清仓作废（策略改主意 → 不再需要卖）
        for j in list(pending_sell):
            if sell_sh[j] <= 0:
                pt = pending_sell.pop(j)
                deferred_sells.append({
                    "code": codes[j], "planned_date": common[pt], "date": "",
                    "deferred_days": t - pt, "status": "cancelled",
                    "reason": "limit_down"})

        # ---- 6) 收盘估值：净值 = 现金 + Σ 股数 × 未复权收盘价 ----
        mv_close = float(np.dot(ledger.shares.astype(np.float64),
                                px_val[t].astype(np.float64)))
        nav_now = ledger.cash + mv_close
        nav[t] = nav_now
        ret[t] = (nav_now / nav_prev - 1.0) if nav_prev > 0 else 0.0
        turnover[t] = ((buy_gross + sell_gross) / nav_prev) if nav_prev > 0 else 0.0
        util[t] = (mv_close / nav_now) if nav_now > 0 else 0.0
        n_pos[t] = int((ledger.shares > 0).sum())
        # 目标权重变动次数（信号层口径，与成交模型无关 → 跨口径可比）
        if t > 0:
            n_events += int((np.abs(W[t] - W[t - 1]) > _EPS).sum())
        # ---- 破产检测：**标记（事实）与截断（行为）分开** ----
        # 截断 = 阈值触发 → 清仓冻结（bankrupt_idx）
        if ruin_threshold is not None and nav_now <= float(initial_capital) * ruin_threshold:
            bankrupt_idx = t
        # 标记 = 净值真的跌到 ≤ 0 → **无条件判定**，与 ruin_threshold 无关
        if nav_zero_idx < 0 and nav_now <= 0:
            nav_zero_idx = t

    ret_s = pd.Series(ret, index=common)
    ret_s = pd.Series(ret, index=common)
    ret_s = pd.Series(ret, index=common)
    nav_s = pd.Series(nav, index=common)

    # ---- 指标 ----
    flags: list[str] = []
    # 涨跌停幅度口径（**物理约束**，不是用户选项）：主板风险警示股在 2026-07-06
    # 新规生效前是 ±5% → 一字板判定必须按**当日**幅度算。
    flags.append(
        "limit_st_aware: 涨跌停幅度按 **point-in-time ST 口径**判定 —— "
        "主板风险警示股（ST/*ST）在 2026-07-06 新规生效前是 ±5%（之后 10%），"
        "创业板/科创板 20%、北交所 30%（未覆盖）不变。"
        "旧口径一律按 10% → 历史 ST 的「一字跌停卖不出」判不出来 → 按开盘价成交"
        "→ 收益偏乐观；**旧报告（无 limit_st_aware 字段）与本报告不可直接对比**。")
    if n_bad:
        # 命中就必须喊出来：这些点被当成 0 收益处理了，不说的话就是**静默改数据**。
        sample = "、".join(sorted(bad_codes)[:8])
        flags.append(
            f"bad_price_data: 屏蔽了 {n_bad} 个「单日涨跌幅 >50%」的异常点"
            f"（A 股不可能出现，判定为复权因子缺失/脏数据），涉及 {len(bad_codes)} 只票"
            f"（如 {sample}）。这些日按 0 收益计入，**净值与真实行情存在偏差**，"
            f"建议刷新对应股票的复权因子后重跑。")
    if open_fallback_points:
        # ⚠️ 新引擎口径：缺开盘价 → 该「交易日×票」**整日不可交易**（不买也不卖），
        #    **不是**「退回收盘价成交」。文案必须按实际行为写，否则读者会误判成交价。
        flags.append(
            f"open_price_missing: {open_fallback_points} 个「交易日×票」拿不到有效未复权开盘价"
            " → 这些日子该票**整日不可交易**（不买也不卖；持仓按最后有效收盘价估值）。"
            "这不是「用收盘价成交」的降级 → 报告与实盘会有偏差，"
            "建议补齐对应标的的 raw 行情后重跑。")
    if no_raw_codes:
        # ⚠️ **有目标权重却拿不到未复权行情** → 该票的目标**根本无法执行**
        #    （引擎不造价、不静默当「不建仓」）→ 必须显式告警：
        #    否则读者看到「少了几只票的持仓」却不知道是数据缺失。
        sample = "、".join(sorted(no_raw_codes)[:8])
        flags.append(
            f"no_raw_price: {len(no_raw_codes)} 只票有目标权重但**拿不到未复权行情**"
            f"（如 {sample}）→ 这些票的目标仓位**无法执行**（引擎不造价、不静默跳过）。"
            "请确认这些标的的日线数据已下载完整后重跑。")
    if buy_mode == BUY_MODE_LIMIT_TRIGGER:
        # ⚠️ 诊断口径的**已知近似必须显式声明**（不说 = 静默高估可达性）。
        flags.append(
            f"limit_trigger_buy: 买入价口径 = **隔日涨停触发买入**（信号日收盘挂涨停价条件单，"
            f"执行日触及涨停价即成交）—— {n_limit_trigger_missed} 次建仓因条件单未触发"
            f"（没等到涨停价）而未成交，该份额度当日为现金、不重分配。"
            "⚠️ **日线口径分不出盘中触板时刻**：把「当天触及过涨停价」当成「在涨停价成交」，"
            "而实盘里「触及但整封死」的部分其实买不进 → 本口径**高估可达性**。"
            "本档位仅用于诊断，不可与默认档（隔日开盘买入）数字直接对比。")
    if trigger_fallback_points:
        flags.append(
            f"limit_trigger_price_missing: {trigger_fallback_points} 个「交易日×票」"
            "触发了涨停价条件单但**拿不到有效涨停价** → 这些建仓**没有成交**"
            "（该份额度当日是现金、不重分配）。")
    if sell_mode == SELL_MODE_CLOSE:
        # ⚠️ 非默认档（卖出按收盘价）→ **必须显式声明**（否则与默认档的数字被误当同口径对比）。
        flags.append(
            "sell_price_close: 卖出价口径 = **执行日收盘价**（备选档），"
            "默认档是执行日开盘价 → **本报告的绩效数字不可与默认档直接对比**"
            "（metrics.schema_version 已随之升档）。"
            "⚠️ 本档位下卖出所得**当日收盘才到账** → 当日买入只能用昨收结转的现金。")
    if sell_exit_mode != SELL_EXIT_OFF:
        _sides = []
        if take_profit_enabled:
            _sides.append(f"止盈 +{take_profit_pct:.1%}（开）")
        if stop_loss_enabled:
            _sides.append(f"止损 −{stop_loss_pct:.1%}（开）")
        _sides_text = "、".join(_sides) if _sides else "止盈/止损两侧都未启用"
        flags.append(
            f"sell_exit_mode: 卖出止盈止损 = {SELL_EXIT_LABELS[sell_exit_mode]}；"
            f"启用侧：{_sides_text}。关闭的一侧不判触发、不计命中。"
            f"执行日 high/low 命中 {n_exit_tp_hits + n_exit_sl_hits} 个「交易日×票」"
            f"（止盈 {n_exit_tp_hits} / 止损 {n_exit_sl_hits}；同日双触日线分不出先后，"
            "**保守按止损优先**）。实际强平成交 "
            f"{n_exit_acted} 次，t0_next 下一执行日进入强平 {n_exit_deferred} 次，"
            f"一字跌停卖不出 {n_exit_blocked} 次，t0_ignore 仅统计 {n_exit_ignored} 次。")
        if not exit_active:
            flags.append(
                "sell_exit_no_side: 止盈与止损开关**都未勾选** → 不会产生任何强制卖出，"
                "净值与 off 档一致；仍按独立口径标记 schema_version，"
                "用于区分「勾了档位但两侧都关」与「直接关闭」.")
        else:
            if sell_exit_mode == SELL_EXIT_ON:
                flags.append(
                    "sell_exit_timing: 止盈止损用**执行日未复权 high/low** 判触发，"
                    "**成交价 = 触发价**（止盈=成本×(1+阈值)、止损=成本×(1−阈值)）"
                    "→ 触及即按阈值价成交，**不再按 sell_mode 的开盘/收盘价**"
                    f"（sell_mode={sell_mode} 只作用于策略自己卖出的那部分）。"
                    "⚠️ 仍是近似：日线分不出盘中先后，假设按阈值价足额成交"
                    "（不模拟跳空与滑点不足）；同日双触按止损优先。"
                    "命中只把该票目标清 0，卖出所得当日仍按原再平衡"
                    "投给其他票（不冻结、不抑制买回）。")
            elif sell_exit_mode == SELL_EXIT_NEXT:
                flags.append(
                    "sell_exit_timing: 止盈止损用**执行日未复权 high/low** 判触发，"
                    f"成交价按 sell_mode={sell_mode} —— 强平发生在**下一执行日**，"
                    "那一刻的价格只能按当日口径取（触发价只作留痕，不拿前一天的价成交）。"
                    "⚠️ 日线分不出盘中先后 → 已知近似。"
                    "命中只把该票目标清 0，卖出所得当日仍按原再平衡"
                    "投给其他票（不冻结、不抑制买回）。")
            # t0_ignore：不产生强平成交（下面的 sell_exit_ignored 已声明）
        if sell_exit_mode == SELL_EXIT_IGNORE:
            flags.append(
                "sell_exit_ignored: t0_ignore 档**只统计触发、不改仓位**，"
                "净值与 off 档一致；仍按四档单选独立标记 schema_version，"
                "用于区分「勾了但选择忽视」与「没勾」，不表示绩效必然不同。")
        if stopped_out_cooldown:
            flags.append(
                "sell_exit_cooldown_placeholder: stopped_out_cooldown=true 已记录，"
                "但**仅为参数占位**——引擎尚未实现任何买回抑制，true/false 的成交与"
                "净值完全相同。不要把该档报告当成已抑制买回的结果。")
        if n_exit_undecidable:
            flags.append(
                f"sell_exit_undecidable: {n_exit_undecidable} 个「交易日×票」有持仓但"
                "拿不到有效 high/low（停牌或字段缺失）→ **判不出来**，"
                "不计为触发也不强平；请补齐 raw 行情后重跑。")
    if capped_points:
        flags.append(
            f"position_cap: 单股仓位上限 {cap:.2%} 生效 —— {len(capped_codes)} 只票的"
            f"目标权重被压低（累计 {capped_points} 个「交易日×票」）。"
            f"**实际单股仓位低于策略设定**，空出来的仓位就是现金，"
            f"资金利用率随之下降（看 capital_utilization / avg_positions）。")
    if limit_open_policy != _POLICY_KEEP and n_buy_canceled:
        flags.append(
            "limit_open: 涨停开盘应对 = " + str(_POLICY_LABELS.get(limit_open_policy, limit_open_policy))
            + " —— " + str(n_buy_canceled) + " 次建仓主动撤单（涉及目标权重合计 "
            + format(canceled_weight, ".3f") + "）。这些建仓没有成交，该份额度当日就是现金、"
            "不重分配给其他票（与一字涨停买不进同一口径，但归因不同：一个是物理买不到，一个是策略放弃）。")
    total_return = float(nav[-1] / initial_capital - 1.0)
    # 成本吃光净值：必须**显式告警**，否则用户只看到 total_return=-100%，
    # 会误以为是策略或数据坏了，而真凶是换手率×费率。
    if initial_capital > 0 and cost_total / initial_capital > 0.5:
        worst = max(cost_sum.items(), key=lambda kv: kv[1])
        flags.append(
            f"cost_drag: 累计交易成本 {cost_total:.0f} 元 = 初始资金的 "
            f"{cost_total / initial_capital * 100:.0f}%"
            f"（年化约 {cost_total / initial_capital * _TRADING_DAYS / max(1, T) * 100:.0f}%），"
            f"最大单项是 {worst[0]}（{worst[1]:.0f} 元）。"
            f"年换手 {np.mean(turnover) * _TRADING_DAYS:.0f} 倍 × 费率 ≈ "
            f"{(0.0003 + 0.001 + 0.0005) * 100:.2f}%/单位换手，成本会吃光净值。"
            f"请调大调仓间隔或降低 top_n，或用 min_commission=0 做研究口径对照。")
    # ⚠️ 两条 flag 分工明确，不能互相重复：
    #   bankruptcy  = **行为**：因阈值触发而清仓冻结（净值曲线在那里停住）；
    #   nav_negative = **事实**：净值真的跌到 ≤ 0（阈值 > 0 时冻结在阈值之上，
    #                 这条不会出现；threshold=0.0 时两条指同一天 → 只报一条）。
    #   nav_negative 必须**单独喊出来**，哪怕没有启用截断（ruin_threshold=None）：
    #   报告里 equity 已经变成负数，而 metrics.bankrupt 仍写 false 的话，
    #   读者无从判断这份报告的绩效数字（夏普/回撤/总收益）还能不能引用 ——
    #   净值转负之后的曲线是「爆仓路径」，其绩效数字一律不可用于横向对比。
    if bankrupt_idx >= 0:
        _n_after = T - bankrupt_idx - 1
        flags.append(
            f"bankruptcy: 组合净值于 {common[bankrupt_idx]} 跌破阈值"
            f"（{nav[bankrupt_idx] / initial_capital:.1%} of 初始资金），"
            f"其后 {_n_after} 个交易日强制空仓、净值冻结。"
            f"阈值由请求参数 ruin_threshold 控制（None=不截断；0.0=净值归零即断）。")
    elif nav_zero_idx >= 0:
        flags.append(
            f"nav_negative: 组合净值于 {common[nav_zero_idx]} 跌破 0"
            f"（{nav[nav_zero_idx] / initial_capital:.1%} of 初始资金）。"
            f"本次**未启用破产截断**（ruin_threshold 未设置），故净值继续计算、"
            f"其后走势不代表可实现的交易结果 —— "
            f"**该报告的绩效数字（总收益/夏普/最大回撤等）不可用于横向对比**，"
            f"仅可用于失败案例诊断。")
    # ⚠️ 年化：净值**可以合法地变成非正**（成本吃光净值时 nav 会跌破 0）。
    #   负底数的小数次幂在 Python 里返回 **complex**，json 序列化直接抛异常；
    #   而这类结果的含义本身也不成立（年化增长率对「已爆仓」的曲线无意义），
    #   所以底数 ≤ 0 一律返回 None，而不是硬算一个数出来。
    if T > 1 and nav[-1] > 0:
        ann = float((nav[-1] / initial_capital) ** (_TRADING_DAYS / T) - 1.0)
        if not math.isfinite(ann):
            ann = None
    else:
        ann = None
    # ⚠️ 回撤同理：running_max 在净值跌破 0 时会是 0 → nav/running_max 除零 → ±inf。
    #   统一把非有限值收敛掉，别让一个 inf 毁掉整个响应。
    running_max = np.maximum.accumulate(nav)
    with np.errstate(divide="ignore", invalid="ignore"):
        dd = np.where(running_max > 0, nav / np.where(running_max > 0, running_max, 1.0) - 1.0, -1.0)
    max_dd = _fin(np.min(dd), default=0.0)
    std = float(np.std(ret)) if T > 1 else 0.0
    mean = float(np.mean(ret)) if T else 0.0
    sharpe = float(mean / std * math.sqrt(_TRADING_DAYS)) if std > 0 else 0.0
    win_rate_daily = float(np.mean(ret > 0)) if T else 0.0

    # ⚠️ 利用率/持仓数的均值**从第 2 天起算**：v3 把信号整体右移后，第 1 天没有
    # 上一交易日信号、W[0] 恒为 0，是**结构性**的零，不是「策略没仓位」。算进去会让
    # 短窗口被无谓稀释——5 天窗口会凭空少 20%，看起来像配置有问题，其实只是起始日。
    live = slice(1, None) if T > 1 else slice(0, None)
    utilization = float(np.mean(util[live]))
    avg_positions = float(np.mean(n_pos[live]))
    rpu = (total_return / utilization) if utilization > 1e-9 else None

    # ---- 基准：默认等权全池买入持有 ----
    # 口径在 formulas/market.py（与择时策略共用同一份「等权池」定义）
    bench = equal_weight_returns(R)                # 与策略同池，零额外数据依赖
    equity_bench = float(initial_capital) * np.cumprod(1.0 + bench)
    bench_return = float(equity_bench[-1] / initial_capital - 1.0)

    alpha = beta = ir = te = None
    if benchmark_close is not None and len(benchmark_close) >= 2:
        try:
            b = benchmark_close.reindex(common).astype(float).pct_change()
            # ⚠️ inf 也必须一起换掉：fillna 只管 NaN，而「昨收为 0」会给出 inf，
            #   留着会让后面的 std/cov 变成 nan 或 inf，再顺着 alpha/beta/IR 传出去。
            b = b.replace([np.inf, -np.inf], np.nan).fillna(0.0)
            br = b.to_numpy(dtype=float)
            var = float(np.var(br))
            if var > 0:
                beta = float(np.cov(ret, br)[0, 1] / var)
                diff = ret - br
                alpha = float((mean - beta * float(np.mean(br))) * _TRADING_DAYS)
                sdiff = float(np.std(diff))
                te = float(sdiff * math.sqrt(_TRADING_DAYS))
                ir = float(np.mean(diff) / sdiff * math.sqrt(_TRADING_DAYS)) if sdiff > 0 else None
        except Exception as exc:               # noqa: BLE001 - 基准算不出不该拖垮回测
            flags.append(f"benchmark_unavailable: {exc}")
    else:
        flags.append("benchmark_unavailable: 未提供指数行情，alpha/beta/IR 未计算")

    # ---- 逐笔明细（现金流归因，与 equity 同口径）----
    # ⚠️ 股数口径：逐笔**直接来自净值递推时产生的成交事件** → 与净值同源，
    #    不可能漂移（旧版是从 W/dw_all 反推，金额与 shares 对不上）。
    from strategies.core.trades_shares import _build_trades_shares
    # ⚠️ 成交事件**已经按列下标分组**（引擎里就是 {j: [...]}）→ 直接传，
    #    不在这里再转一道：多一次转换 = 多一处可能与账本漂移的地方。
    # off 档直接复用原索引对象，保证逐笔口径与旧版逐位一致。
    reasons_for_trades = _TRADE_REASONS
    if exit_reasons:
        reasons_for_trades = {**_TRADE_REASONS, **exit_reasons}
    trades, per_stock, closed_all = _build_trades_shares(
        codes, common, raw_by_code or {},
        buy_events, sell_events, ex_events_log,
        ledger.positions(),
        reasons_index=reasons_for_trades,
        st_intervals=st_intervals)

    # `eff` = **已平仓**的持仓段（不含 mark-to-market 的未平仓段）。
    # ⚠️ 这里**不能**再按 `shares > 0` 过滤：净值是权重口径、根本不模拟股数，
    #   没有 raw 行情时 shares 恒为 0，一过滤就会把全部交易剔掉、胜率永远算不出来。
    #   「整手买不进」属于**可行性**视角，只影响 feasible/blocked_by，不影响 pnl 口径。
    eff = [t for t in trades if not t["open"] and t["pnl"] is not None]
    n_closed = len(eff)
    if n_closed == 0:
        win_rate_trade = profit_factor = expectancy = avg_hold = None
        flags.append("no_closed_trades: 区间内没有已平仓的交易，"
                     "交易胜率/盈亏比/单笔期望/持仓天数均不可计算")
    else:
        win_rate_trade = sum(1 for t in eff if t["pnl"] > 0) / n_closed
        win = sum(t["pnl"] for t in eff if t["pnl"] > 0)
        loss = abs(sum(t["pnl"] for t in eff if t["pnl"] < 0))
        avg_hold = float(np.mean([t["holding_days"] for t in eff]))
        invested = [t["buy_notional"] for t in eff if (t.get("buy_notional") or 0) > 0]
        expectancy = (float(np.mean([t["pnl"] for t in eff]) / float(np.mean(invested)))
                      if invested else None)
        # ⚠️ 分母为 0（全胜）时返回 None 而不是 inf —— json.dumps(inf) 产出
        # `Infinity`，**不是合法 JSON**，前端 JSON.parse 会直接抛异常。
        if loss > 0:
            profit_factor = float(win / loss)
        else:
            profit_factor = None
            flags.append("no_losing_trades: 区间内无亏损交易，profit_factor 不可计算（不返回 inf）")

    # 持仓骤降守卫（漏发信号 = 静默清仓）
    if drop_warn_ratio > 0:
        prev_n = None
        for t in range(T):
            cur_n = int((W[t] > _EPS).sum())
            if prev_n and cur_n < prev_n * (1.0 - drop_warn_ratio):
                warnings.warn(
                    f"{common[t]} 持仓数从 {prev_n} 骤降到 {cur_n}"
                    f"（>{drop_warn_ratio:.0%}）：若非刻意清仓，多半是策略漏发信号"
                    f"（调仓日未输出的 code 会被记为 0）。", RuntimeWarning, stacklevel=2)
            prev_n = cur_n

    # ---- 爆仓点：阈值截断 与 净值归零 取**较早**的那个 ----
    # 阈值 > 0 时截断必早于归零（净值被冻结在阈值之上，不会再跌）；
    # 阈值 = 0 时两者同一天；未启用截断时只有归零这个来源。
    broke_idx = bankrupt_idx if bankrupt_idx >= 0 else nav_zero_idx
    if nav_zero_idx >= 0 and bankrupt_idx >= 0 and nav_zero_idx < bankrupt_idx:
        broke_idx = nav_zero_idx

    # 成交口径 → (schema_version, equity_model)：**唯一实现**在 EXECUTION_PROFILES。
    # ⚠️ 不在这里写 if/else：那份映射一旦与登记表漂移，
    #    报告就会自证一个「实际没算」的档位 → 两份报告静默错配。
    schema_version, equity_model = execution_profile(
        buy_mode, sell_mode, sell_exit_mode,
        take_profit_enabled, stop_loss_enabled)

    metrics = {
        # ⚠️ **schema_version 随成交口径走**（登记表 EXECUTION_PROFILES）：
        #    任何改变净值/绩效数字的口径变更 → 必须分配**新的**版本号，
        #    旧报告与新报告**不可直接对比**。
        "schema_version": schema_version,
        # 口径标识：显式资金+股数、每日再平衡到目标、开盘定价（默认档）
        # + 一字板买不进即空仓 / 跌停卖不出即延后清仓 → 净值已含这些约束。
        # ⚠️ 成交价模型随 buy_mode / sell_mode 变 → 报告必须能自证用的哪一档，
        #    否则新旧数字会被误当成同口径对比。
        "equity_model": equity_model,
        "execution_model": equity_model,
        "buy_mode": buy_mode,
        "sell_mode": sell_mode,
        # 涨跌停幅度口径：point-in-time ST（主板风险警示股 2026-07-06 新规前 ±5%）
        # → 一字板判定按**当日**幅度算。旧报告无此字段 = 旧口径（一律按板块幅度）。
        "limit_st_aware": True,
        "limit_st_rule_date": "2026-07-06",
        # ---- 卖出止盈止损（off 档 = 旧报告默认，逐位不变）----
        # ⚠️ 旧报告没有这些字段 → 等价于 off；新 off 档保持 5-8，
        #    非 off 档由 EXECUTION_PROFILES 按「档位×启用侧」分配独立版本号。
        "sell_exit_mode": sell_exit_mode,
        "sell_exit_sides": resolve_sell_exit_sides(take_profit_enabled,
                                                   stop_loss_enabled),
        "sell_exit_fill_price_source": sell_exit_fill_source(sell_exit_mode),
        "take_profit_enabled": bool(take_profit_enabled),
        "stop_loss_enabled": bool(stop_loss_enabled),
        "take_profit_pct": float(take_profit_pct),
        "stop_loss_pct": float(stop_loss_pct),
        "stopped_out_cooldown": bool(stopped_out_cooldown),
        "total_return": total_return,
        "annual_return": ann,          # ⚠️ 不能 float(ann)：净值非正时 ann 是 None
        "max_drawdown": max_dd,
        "sharpe": sharpe,
        "win_rate_daily": win_rate_daily,
        "win_rate_trade": win_rate_trade,
        "profit_factor": profit_factor,
        "expectancy_pct": expectancy,
        "num_trades_eff": n_closed,
        "weight_change_count": n_events,
        "avg_positions": avg_positions,
        "max_positions": int(np.max(n_pos)) if T else 0,
        "trading_days": T,
        # ⚠️ `bankrupt` = **这次回测爆仓了**（两种来源取其一，取较早的）：
        #   ① 阈值截断：nav 跌破 ruin_threshold×初始资金 → 被强制清仓冻结；
        #   ② 净值归零：nav ≤ 0（未启用截断时也会发生，净值会继续算下去）。
        #   两者对「绩效数字还能不能引用」的结论一致：都不能引用 → 统一标 true。
        #   ⚠️ 不能只看 ②：ruin_threshold=0.5 这类「提前截断」会让净值冻结在 50%、
        #      永远不归零，只看 ② 会把明明被强制平仓的 run 标成 false（回归）。
        #      也不能只看 ①：默认 None（不截断）时净值能一路跌到 -141 万，
        #      而旧写法把检测藏在 `ruin_threshold is not None` 里 → 写 false，
        #      与同报告的 equity 直接矛盾（实测 YHDNS 12/7：equity 末值 -797523，
        #      metrics.bankrupt=false）。报告读者靠这个字段判断绩效能不能引用，
        #      标记错了结论就错了。
        #   `bankrupt_truncated` = 是否**因阈值触发**了清仓冻结（行为，可与事实分开）。
        "bankrupt": broke_idx >= 0,
        "bankrupt_day": (common[broke_idx] if broke_idx >= 0 else None),
        "bankrupt_nav": (float(nav[broke_idx]) if broke_idx >= 0 else None),
        "bankrupt_ratio": (float(nav[broke_idx] / initial_capital)
                           if broke_idx >= 0 and initial_capital > 0 else None),
        "bankrupt_truncated": bankrupt_idx >= 0,
        "bankrupt_truncated_day": (common[bankrupt_idx] if bankrupt_idx >= 0 else None),
        "turnover_annual": float(np.mean(turnover) * _TRADING_DAYS),
        # ---- 成本画像：净值被成本吃光时，用户要能一眼看出是哪一项吃的 ----
        # 实测：日频调仓 top_n=20 的 MACD 年换手 139 倍，仅成本一年就吃掉约 32%，
        # 三年下来 total_return = -100%。没有这几个字段就只会看到「策略失效」。
        "cost_total": float(cost_total),
        "cost_ratio": (float(cost_total / initial_capital)
                       if initial_capital > 0 else None),
        "cost_breakdown": {k: round(v, 2) for k, v in cost_sum.items()},
        "cost_drag_annual": (float(cost_total / initial_capital * _TRADING_DAYS / T)
                             if (T > 0 and initial_capital > 0) else None),
        "avg_holding_days": avg_hold,
        "capital_utilization": utilization,
        "return_per_utilized_capital": rpu,
        "benchmark_return": bench_return,
        "alpha": alpha, "beta": beta, "ir": ir, "tracking_error": te,
        # ---- 单股仓位上限（默认不限）----
        # None = 不限（按策略给的仓位执行）；非 None 时是实际生效的占比上限。
        # 被截断的规模一并给出 —— 静默改权重 = 静默改数据。
        "position_cap": cap,
        "position_capped_codes": len(capped_codes),
        "position_capped_points": capped_points,
        # ---- 现金约束（新口径的关键行为差异，必须暴露）----
        # ⚠️ 旧权重口径下买入额与卖出额**各自独立计算**，隐含「资金无限可用」；
        #    新口径有**真实现金余额** → 当日买入额 > 可用现金时按比例削减。
        #    不把这三个计数暴露出来 → 用户看到「仓位比预期低」却不知道原因。
        "cash_capped_buys": int(ledger.cash_capped_buys),
        "cash_capped_shares": int(ledger.cash_capped_shares),
        "cash_blocked_buys": int(ledger.cash_blocked_buys),
        # 有目标权重却拿不到未复权行情 → 目标无法执行的票数（引擎不造价）
        "no_raw_price_codes": len(no_raw_codes),
    }
    if ledger.cash_capped_buys or ledger.cash_blocked_buys:
        flags.append(
            f"cash_constraint: 现金约束生效 —— {ledger.cash_capped_buys} 次建仓因"
            f"**可用现金不足**被按比例削减（共削减 {ledger.cash_capped_shares} 股），"
            f"另有 {ledger.cash_blocked_buys} 次连一手都买不起而放弃。"
            "旧权重口径隐含「资金无限可用」，故这些建仓在旧口径下会全额成交 —— "
            "两档数字不可直接对比。")

    # 单票破产标记：某票累计收益使 (1+total_return) 跌破 ruin_threshold 时标 bankrupt。
    if ruin_threshold is not None:
        for _ps in per_stock:
            _tr = _ps.get("total_return")
            try:
                if _tr is not None and (1.0 + float(_tr)) <= ruin_threshold:
                    _ps["bankrupt"] = True
            except (TypeError, ValueError):
                pass

    # ⚠️ **整个返回值过一遍 json_safe**：这是「一个 inf 毁掉整个响应」的最后防线。
    # 上游每个指标都已各自判过有限性，但净值序列 / per_stock / trades 里
    # 仍有大量浮点，且 `per_stock` 的 total_return 之类字段在净值变号时
    # 极易出现非有限值。与其逐处补判，不如在出口统一兜住 ——
    # 报错信息（"无效的 JSON 基元: Internal."）离真实原因隔了三层，
    # 这种问题必须在源头堵住，不能指望前端去猜。
    return json_safe({
        "dates": common,
        "equity": _native(nav_s),
        "equity_benchmark": _native(pd.Series(equity_bench, index=common)),
        "metrics": metrics,
        "per_stock": per_stock,
        "trades": trades,
        "flags": flags,
        # 严格成交模型下的"没成交"计数：这两次是**根本没有交易**（买不进 / 卖不掉），
        # 所以不会出现在 trades 明细里（trades 只记真的发生了的成交）。
        # 单独带出来是为了让报告能回答"有多少次想买没买成"——
        # 它不是新增的对比维度，只是把已进净值的约束**说清楚**。
        "fill_blocked": {"buy_blocked": n_buy_blocked,
                         "sell_deferred": n_sell_deferred},
        # 「涨停开盘应对」三档（全局生效）：**单独统计**，好让报告回答
        # 「这个条件拦掉了多少笔、值多少钱」（对照用两个独立回测范围，见 backtest）。
        "limit_open": {"policy": limit_open_policy,
                       "canceled_builds": n_buy_canceled,
                       "canceled_weight": round(float(canceled_weight), 6)},
        # 当日视角 ST/*ST 动态剔除（范围层 exclude 含 st/star_st 时生效）：
        # 只拦建仓，已持有票仍按策略卖信号 + 当日 ST 幅度处理。
        # 与范围层「基准日 ST 整票剔除」叠加 = 完整动态语义；未启用时计数恒 0。
        "st_dynamic": {
            "enabled": bool(st_exclude),
            "skipped_builds": n_st_skipped,
            "skipped_weight": round(float(st_skipped_weight), 6),
        },
        # 买入时异动过滤：与一字板（物理约束）/ 撤单（主动放弃）**分开归因**。
        # skipped = 拦下的建仓次数；undecidable = 判不出来（valid=False）而默认放行的次数；
        # active_dates = 过滤真正生效的交易日（报告显式声明「规则从哪天开始」）。
        "abnormal": {
            "filters": list(abnormal_filter or ()),
            "skipped_builds": n_abnormal_skipped,
            "skipped_weight": round(float(abnormal_weight), 6),
            "undecidable_passed": n_abnormal_undecidable,
            "active_dates": sorted(abnormal_active_dates),
        },
        # 买入价上限（信号日未复权收盘价 > 上限）：与异动过滤分开归因。
        # None / <=0 = 未启用（此时三个计数恒为 0，与旧回测完全一致）。
        "max_buy_price": {
            "limit": float(max_buy_price) if max_buy_price is not None and float(max_buy_price) > 0 else None,
            "skipped_builds": n_price_skipped,
            "skipped_weight": round(float(price_skipped_weight), 6),
            "undecidable_passed": n_price_undecidable,
        },
        # 建仓失败明细（隔日一字涨停 → 买不进）：**逐笔**事件，与上面的计数同源。
        # 已在净值里生效（该份额度当日就是现金、不重分配），这里只负责"说清楚"。
        "build_failures": blocked_builds,
        # 「涨停触发买入」口径（诊断档位，默认 open 时整段为 0，与旧回测完全一致）：
        # missed = 条件单没等到涨停价的建仓次数（**不是**一字板，那在 build_failures 里）。
        "limit_trigger": {
            "mode": buy_mode,
            "missed_builds": n_limit_trigger_missed,
            "missed_weight": round(float(limit_trigger_missed_weight), 6),
            "price_fallback_points": trigger_fallback_points,
        },
        # 清仓延后明细（隔日一字跌停 → 卖不出）：与 build_failures 对称的一组事件。
        # status = "sold"（延后后实际卖出，带实际卖出日与卖出价）
        #        / "cancelled"（延后期间策略又改主意继续持有 → 没卖）
        "sell_deferrals": deferred_sells,
        # 卖出止盈止损：off 档四个计数恒为 0；非 off 档与 metrics / flags 同源。
        # hits 按「交易日×票」计，同日双触会在止盈与止损各记 1 次（保守按止损执行）。
        "sell_exit": {
            "mode": sell_exit_mode,
            "sides": resolve_sell_exit_sides(take_profit_enabled,
                                             stop_loss_enabled),
            # 强平成交价来源：trigger = 按触发价（阈值价）；sell_mode = 按当日
            # sell_mode（t0_next 的成交在下一执行日）；none = off 档无强平。
            "fill_price_source": sell_exit_fill_source(sell_exit_mode),
            "trigger_price_rule": "cost*(1+take_profit_pct) / cost*(1-stop_loss_pct)",
            "take_profit_enabled": bool(take_profit_enabled),
            "stop_loss_enabled": bool(stop_loss_enabled),
            "active": bool(exit_active),
            "take_profit_pct": float(take_profit_pct),
            "stop_loss_pct": float(stop_loss_pct),
            "stopped_out_cooldown": bool(stopped_out_cooldown),
            "hits": {
                "take_profit": n_exit_tp_hits,
                "stop_loss": n_exit_sl_hits,
                "ignored": n_exit_ignored,
                "acted_next_day": n_exit_deferred,
                "sold": n_exit_acted,
                "blocked_limit_down": n_exit_blocked,
            },
            "undecidable_points": n_exit_undecidable,
            "cooldown_implemented": False,
        },
    })


def set_trade_reasons(index: dict) -> None:
    """注入 base.signal_meta_index 的产物，让逐笔明细带上 reason / meta。

    在 run_backtest / run_recommend 拿到标准化信号后立刻调一次。
    """
    global _TRADE_REASONS
    _TRADE_REASONS = index or {}


# ---------------------------------------------------------------- per_stock 截断

def truncate_per_stock(per_stock: list[dict], limit: int = 500) -> tuple[list[dict], dict]:
    """per_stock **双向截断**：收益降序头部 N + 尾部 N。

    旧版只取头部 500（共 5559 只），**看不到亏损端**，归因做不了。
    返回 (截断后的列表, 截断元信息)。
    """
    if not per_stock or limit <= 0 or len(per_stock) <= limit * 2:
        return per_stock, {"truncated": False, "total": len(per_stock)}
    # 前置条件：入参已按 total_return **降序**（compute 出口已排序）。
    head = per_stock[:limit]
    tail = per_stock[-limit:]
    return head + tail, {"truncated": True, "total": len(per_stock),
                         "kept": len(head) + len(tail),
                         "dropped_middle": len(per_stock) - len(head) - len(tail)}


def trades_for_response(trades: list[dict] | None,
                        limit: int = MAX_TRADES_RESPONSE) -> tuple[list[dict], dict]:
    """逐笔明细的**响应内联**裁剪：按买入日期倒序取最近 N 笔 + 截断元信息。

    ## 为什么按「买入日期倒序」而不是原顺序
    `_build_trades` 出口的逐笔是按 **(code, buy_date)** 排序的 —— 直接截前 N 笔
    等于只留下「代码靠前的那些票」，而用户翻这张表看的恰恰是**最近的成交**。
    故这里按买入日期倒序给：表头就是最近的交易，更早的在报告文件里。

    ## 为什么必须带元信息
    截断若不标注，就等于**静默改数据**：看表的人会以为「这就是全部成交」。
    故返回里同时给出总数与被丢掉的笔数（`trades_total` / `trades_truncated`），
    前端必须把「共 N 笔、显示 M 笔」写在表头上。
    """
    src = list(trades or [])
    total = len(src)
    if limit <= 0 or total <= limit:
        return src, {"truncated": False, "total": total, "kept": total,
                     "dropped": 0, "order": "buy_date_desc"}
    # 买入日期缺失（理论上不该有）排最后，不让空值顶掉真实交易。
    ordered = sorted(src, key=lambda t: (str(t.get("buy_date") or ""), str(t.get("code") or "")),
                     reverse=True)
    kept = ordered[:limit]
    return kept, {"truncated": True, "total": total, "kept": len(kept),
                  "dropped": total - len(kept), "order": "buy_date_desc"}