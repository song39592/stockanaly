# -*- coding: utf-8 -*-
"""策略回测 HTTP 接口。

路由前缀 /api/strategies：
    GET  ""              策略清单（含 description / params 规格）
    GET  /codes          本地已下载股票代码列表（供「回测范围」选股票池）
    POST /backtest       运行回测：{"strategy_id","params","codes","use_all",
                                    "start","end","initial_capital","commission","benchmark"}
                                    （响应内含 trades 逐笔成交明细 / trades_total /
                                      trades_truncated，页面表格一行 = 一次买卖）

错误统一返回 {"ok": false, "detail": …, "error": {"code", "message"}}（HTTP 400，
形状由 apiutil 统一；见第 11 项）。
"""
from __future__ import annotations

import math
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import apiutil
import strategies
from core.limit_price import POLICIES, POLICY_KEEP
import strategies.core.backtest as backtest
import strategies.core.data as sdata
import strategies.core.stats as stats
import strategies.core.registry as registry
import strategies.core.universe as suniverse
from strategies import report
import features.download.service as dl_service

router = APIRouter(prefix="/api/strategies", tags=["策略回测"])


@router.get("")
def list_strategies():
    """策略清单：仅返回**通过接口校验**的策略（每项含 id / name / category / description / params）。"""
    return strategies.list_strategies()


@router.get("/validation")
def validation():
    """校验报告：全部策略文件的校验状态（含未通过文件的错误与最后修改时间）。"""
    return registry.validation_report()


@router.post("/refresh")
def refresh():
    """强制重新扫描并校验全部策略文件（文件改动后无需重启即可生效）。"""
    registry.scan(force=True)
    return registry.validation_report()


@router.get("/codes")
def list_codes():
    """本地已下载（有日 K）的股票代码列表。"""
    return {"codes": sdata.list_universe_codes()}


@router.get("/st-intervals/status")
def st_intervals_status():
    """ST 区间表状态：来源 / 落盘时刻 / 指纹 / 是否可用（不联网、只读本地表）。"""
    return {"ok": True, **sdata.st_intervals_source_status()}


@router.post("/st-intervals/refresh")
def st_intervals_refresh():
    """手动重拉 ST 区间表：联网校验通过后原子替换本地表；失败保留旧表并回 error。

    与启动预热 / 季度调度共用 `data.refresh_st_intervals` 一份实现；
    返回 ok=False 时是 HTTP 502（数据源问题，不是请求错误），旧表仍可用。
    """
    result = sdata.refresh_st_intervals(force=True)
    if not result.get("ok"):
        return JSONResponse(status_code=502, content={"ok": False, **result})
    return {"ok": True, **result}


def _resolve_codes(req: BacktestRequest):
    """把请求解析成最终回测代码列表 + 范围明细。

    · use_all=True → 交给股票池层 `universe.build_detail`（带进程内缓存）：
      基池 = 本地全部，按 exclude 剔除对应特征；连续不改范围时直接复用内存结果，
      不重复扫描/联网。
    · use_all=False → 用 codes（自定义，兼容旧前端）。

    返回 (codes, detail)。detail 含**每项剔除只数**与口径字段，必须写进报告 scope
    —— 否则报告无法自证「这次到底剔了什么」。

    ⚠️ 这里**不做**「区间内行情够不够 → 能不能注入」的判定：那个区间在运行时才定
    （短窗口要向前预热、推荐页要回看），由编排层在定下区间后调
    `universe.filter_available`（股票池层的唯一口径）。预览那边走
    `universe.summary`，用同一个函数、同一个区间口径。

    ⚠️ spec 由股票池层构造（`universe.spec_from_request`）—— 路由层**不自己造 spec**，
    否则预览与实跑各造一份 → 改口径漏一处 → 界面显示与实跑不一致。
    """
    if not req.use_all:
        return [str(c).strip() for c in (req.codes or []) if str(c).strip()], {}
    try:
        codes, detail = suniverse.build_detail(suniverse.spec_from_request(req))
    except suniverse.ScopeDataUnavailable as exc:
        # 剔除特征所需的外部数据（ST 名单）取不到 → **口径无法兑现** → 明确 400
        # + 可操作的下一步。绝不能默默降级继续跑（理由见 universe.ScopeDataUnavailable）。
        raise HTTPException(status_code=400, detail=str(exc))
    return codes, dict(detail)


@router.get("/universe/summary")
def universe_summary(exclude: list[str] = Query(default=[]),
                     start: Optional[str] = Query(default=None),
                     end: Optional[str] = Query(default=None)):
    """回测范围预览：基池数量 + 剔除后数量 + **每项剔除只数** + **可注入数量** + 口径说明。

    供前端在勾选「排除特征」时实时显示「本地共 N 只 · 剔除后 M 只 · 可注入 K 只」。

    ⚠️ 必须与实跑用**同一个 spec**（含 start/end/as_of）：以前这里只传 exclude，
    实跑传 exclude+start/end/as_of → 两个不同的缓存键 → 各算各的 →
    界面显示「剔除后 = 基池」而实跑剔掉一千多只（用户以为没剔，其实剔了）。

    ⚠️ 「可注入 K 只」= 剔除特征后、再按**区间内行情根数**核减后的数量
    （<30 根算不出信号）。用的区间与实跑一致（短窗口同样向前扩展预热根），
    所以这个数就是实跑参与统计的只数。

    ⚠️ spec 同样由股票池层构造（`universe.spec_from_request`），与实跑走同一入口。
    """
    spec = suniverse.spec_from_request(
        {"start": start, "end": end, "exclude": list(exclude)},
        universe_mode="interval_data",
    )
    try:
        out = suniverse.summary(spec)
    except suniverse.ScopeDataUnavailable as exc:
        # 同上：名单取不到 → 预览也必须**明确报错**，不能显示一个「少剔了 ST」的假数字
        raise HTTPException(status_code=400, detail=str(exc))
    out.update({"ok": True, "exclude": list(exclude)})
    return out


class BacktestRequest(BaseModel):
    strategy_id: str
    params: dict = {}
    codes: list[str] = []        # 自定义代码；为空且 use_all=True 时取全部本地
    use_all: bool = False        # True → 股票池 = 本地全部已下载股票
    exclude: list[str] = []      # 回测范围「排除特征」：chinext/star/bse/st/star_st/ipo/sub_new/micro/delist
    start: Optional[str] = None
    end: Optional[str] = None
    window: Optional[int] = None   # 最近 N 个交易日（给了则覆盖 start/end，用于「近期成果」）
    initial_capital: float = 100000.0
    # ---- 成本模型（全部进净值；口径见 stats 模块 docstring）----
    commission: float = 0.0003        # 双边佣金比例（万三）
    stamp_duty: float = 0.001         # 印花税，**卖出单边**
    slippage: float = 0.0005          # 滑点，双边
    min_commission: float = 5.0       # 最低佣金，元/笔（max(成交额×费率, 此值)）
    lot_size: int = 100               # 整手股数，0 = 不约束；**只影响明细可行性，不影响净值**
    # ---- 样本口径 ----
    universe_mode: str = "interval_data"   # interval_data / pool_snapshot / index_constituent
    benchmark: Optional[str] = None        # 指数代码；不给则用「等权全池买入持有」作默认基准
    ruin_threshold: Optional[float] = None  # 组合净值跌破「该比例 × 初始资金」即破产截断；None=不截断，0.0=归零截断
    # ---- 单股仓位上限（默认不限 = 按策略自己给的仓位执行）----
    # 两个入口取**更严**的那个；都为空 → 不限 → 行为与改动前完全一致。
    position_cap_pct: Optional[float] = None     # 占组合净值比例（0.05 = 5%）
    position_cap_amount: Optional[float] = None   # 单股金额上限（元），按初始资金折算成占比
    # ---- 「涨停开盘应对」三档（全局生效；口径见 core/limit_price.py）----
    # keep=不撤单（现状）/ cancel=撤单（涨停开盘当日不建仓）/
    # reseal=涨停条件单（炸板后收盘仍封板才进，否则撤单）
    limit_open_policy: Optional[str] = None
    # ---- 买入时滤除异动（默认全关 = 与旧回测结果完全一致）----
    # price=已触发价格异动 / turnover=换手率异动 / severe=严重异动 /
    # near_price=即将触发价格异动(20/30%的80%) / near_severe=即将触发严重异动(10/30日的85%)
    abnormal_filter: list[str] = []
    # ---- 买入价上限（元，未复权）：信号日收盘价高于此值放弃建仓 ----
    # None / <=0 = 不限制（与旧回测完全一致）；只管建仓，已持有不受影响。
    max_buy_price: Optional[float] = None
    # ---- 买入价口径（诊断档位，默认 open = 与 v3 逐位一致）----
    # open         = 隔日开盘买入（v3 现状）
    # limit_trigger = 隔日涨停触发买入（信号日收盘挂涨停价条件单，执行日触板即成交）
    #                ⚠️ 诊断口径：日线分不出盘中触板时刻 → 偏乐观，不可与 open 对比
    buy_mode: Optional[str] = None
    # ---- 卖出价口径（诊断档位，默认 close = 与 v3 逐位一致）----
    # close = 执行日收盘价（信号发出后的隔日收盘价，v3 现状）
    # open  = 执行日开盘价（信号发出后的隔日开盘价）
    # ⚠️ 与 buy_mode 正交；每个组合都是独立的绩效口径 → 报告靠 sell_mode 自证。
    sell_mode: Optional[str] = None
    # ---- 卖出止盈止损（四档单选，默认 off = 与旧回测逐位一致）----
    # off / on / t0_next / t0_ignore；阈值是**百分数**（5/10/15…），路由层 /100 后
    # 再交给引擎。off 档忽略阈值与 cooldown（旧请求不传这些字段 = off）。
    # 两个启用开关默认 True：旧请求只传档位时保持原「双阈值都启用」行为；
    # 关闭的一侧不判触发、不进命中统计，其阈值即使非法也不阻断回测。
    sell_exit_mode: Optional[str] = None
    take_profit_enabled: bool = True
    stop_loss_enabled: bool = True
    take_profit_pct: Optional[float] = None
    stop_loss_pct: Optional[float] = None
    stopped_out_cooldown: bool = False
    # 单日策略的**目标执行日**（YYYY-MM-DD）。不给则按收盘前后自动选：
    # 收盘前=今天、收盘后=下一交易日。仅 /recommend 使用，回测忽略。
    target_date: Optional[str] = None


_CODE_ERR = {
    KeyError: apiutil.CODE_UNKNOWN_STRATEGY,
    ValueError: "BAD_PARAM",
    RuntimeError: "NO_DATA",
}

_guard = apiutil.guard


def _resolve_limit_open_policy(value: str | None) -> str:
    """「涨停开盘应对」三档：取值校验 + 默认（不撤单 = 现状）。

    ⚠️ **只给回测用**，推荐页不适用：实盘的撤单时点是**次日开盘**（那时才知道开没开板），
    而推荐页给的是「明早买什么」的清单 —— 撤单要在明早做，不能在今天就替你决定。
    """
    if value is None or value == "":
        return POLICY_KEEP
    v = str(value).strip().lower()
    if v not in POLICIES:
        raise ValueError("涨停开盘应对只能取 " + "/".join(POLICIES))
    return v


def _resolve_abnormal_filter(values: list[str] | None) -> tuple[str, ...]:
    """买入时异动过滤的类型校验（合法值唯一来源 formulas.abnormal）。默认空 = 不过滤。"""
    from formulas.abnormal import FILTER_TYPES
    if not values:
        return ()
    out = tuple(dict.fromkeys(str(v).strip().lower() for v in values if str(v).strip()))
    bad = set(out) - set(FILTER_TYPES)
    if bad:
        raise ValueError("异动过滤类型只能取 " + "/".join(FILTER_TYPES) + f"，收到 {sorted(bad)}")
    return out


def _resolve_max_buy_price(value: float | None) -> float | None:
    """买入价上限校验：None / <=0 = 不限；其余原值透传（元，未复权）。

    上限用的是**信号日未复权收盘价**，与用户看到的股价同一量纲；
    不做「按金额折算」之类的二次加工，避免口径在路由层分叉。
    """
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("买入价上限必须是数字")
    if not math.isfinite(v):
        raise ValueError("买入价上限必须是有限数字")
    return v if v > 0 else None


def _resolve_buy_mode(value: str | None) -> str:
    """买入价口径校验：None / 空 = 默认（隔日开盘买，v3 现状）。

    ⚠️ `limit_trigger` 是**诊断档位**：日线口径分不出盘中触板时刻 → 偏乐观。
    它的存在只是为了回答「若改成涨停条件单买入，数字会差多少」，**不可用于生产结论**。
    """
    if value is None or str(value).strip() == "":
        return stats.BUY_MODE_OPEN
    v = str(value).strip()
    if v not in stats.BUY_MODES:
        raise ValueError("买入价口径只能取 " + "/".join(stats.BUY_MODES) + f"，收到 {v}")
    return v


def _resolve_sell_mode(value: str | None) -> str:
    """卖出价口径校验：None / 空 = 默认（执行日开盘价）。

    ⚠️ `close`（执行日收盘价）是**备选档位**：卖出所得当日收盘才到账 →
       当日买入只能用昨收结转的现金。
    ⚠️ 默认档 `open` 的已知偏误：日线口径下「开盘卖」= 集合竞价瞬间成交，
       实际可能成交不到（开盘即跌停 / 涨停价被抢）→ **偏乐观**。
    """
    if value is None or str(value).strip() == "":
        return stats.SELL_MODE_OPEN
    v = str(value).strip()
    if v not in stats.SELL_MODES:
        raise ValueError("卖出价口径只能取 " + "/".join(stats.SELL_MODES) + f"，收到 {v}")
    return v


def _resolve_sell_exit(value: str | None, take_profit_on: bool,
                       stop_loss_on: bool, take_profit: float | None,
                       stop_loss: float | None, cooldown: bool):
    """卖出止盈止损四档 + 两侧独立开关 + 双阈值 + cooldown 占位。

    返回 `(mode, take_profit_enabled, stop_loss_enabled, tp, sl, cooldown)`，
    其中 tp/sl 是**归一化小数**（0.10 = 10%）。

    ⚠️ 阈值**只在这里除以 100**：引擎收归一化小数，前端/接口收百分数
    （5/10/15…）。两处各转一次 = 数字差 100 倍。
    ⚠️ off 是缺省档：旧请求不带这些字段 → 逐位走老路径，两个开关都记 False。
    ⚠️ 只校验**启用侧**阈值；关闭侧残留的旧值（含非法值）不能阻断回测。
    """
    if value is None or str(value).strip() == "":
        mode = stats.SELL_EXIT_OFF
    else:
        v = str(value).strip().lower()
        aliases = {
            "关闭": stats.SELL_EXIT_OFF,
            "开启": stats.SELL_EXIT_ON,
            "t0触发隔日动作": stats.SELL_EXIT_NEXT,
            "t0触发忽视": stats.SELL_EXIT_IGNORE,
        }
        v = aliases.get(v, v)
        if v not in stats.SELL_EXIT_MODES:
            raise ValueError("卖出止盈止损档位只能取 "
                             + "/".join(stats.SELL_EXIT_MODES) + f"，收到 {value}")
        mode = v

    if mode == stats.SELL_EXIT_OFF:
        tp_on = sl_on = False
    else:
        # 默认 True：旧请求只传档位时仍是「双阈值都启用」。
        tp_on = True if take_profit_on is None else bool(take_profit_on)
        sl_on = True if stop_loss_on is None else bool(stop_loss_on)

    def _fraction(raw, name: str, default: float, *, strict: bool,
                  max_pct: float) -> float:
        # 上限按侧区分：止盈放开到 500%（看翻倍后收益曲线拐点），止损仍 100%。
        # 引擎层本无上界（stats.py 只校验有限正数），这里只是路由入口守卫。
        if raw is None:
            return float(default)
        try:
            pct = float(raw)
        except (TypeError, ValueError):
            if strict:
                raise ValueError(f"{name} 必须是数字百分数（5 = 5%）") from None
            return float(default)
        if not math.isfinite(pct) or not (0 < pct <= max_pct):
            if strict:
                raise ValueError(f"{name} 必须在 0~{max_pct:g} 之间（5 = 5%）")
            return float(default)
        if strict and abs(pct / 5.0 - round(pct / 5.0)) > 1e-9:
            raise ValueError(f"{name} 按 5% 步进设置，收到 {pct}")
        return pct / 100.0

    tp = _fraction(take_profit, "止盈阈值", 0.10, strict=tp_on, max_pct=500.0)
    sl = _fraction(stop_loss, "止损阈值", 0.10, strict=sl_on, max_pct=100.0)
    return mode, tp_on, sl_on, tp, sl, bool(cooldown)


def _resolve_position_cap(pct: float | None, amount: float | None,
                         initial_capital: float) -> float | None:
    """单股仓位上限：占比 与 金额 两个入口，**取更严的那个**；都没给 = 不限（None）。

    口径：上限是「占**组合净值**比例」（0.05 = 5%），最终在统计层
    （`stats.compute`）对策略给出的目标权重逐票取 min。

    金额怎么折算：引擎的权重就是「占组合净值比例」，所以「每只投多少钱」
    只能按**初始资金**折算（金额 / 初始资金 = 占比）。这与占比选项在初始
    时点完全等价，只是「金额」更符合「我打算每只投多少钱」的直觉。

    ⚠️ 真正的「金额恒定、净值涨了也不加仓」是**另一个语义**（自动减仓）：
    权重会变成 `金额 / NAV`，净值一涨权重就降，统计层会把这种漂移当成
    **卖出**而白付印花税+佣金 —— 与「省成本」的目标正好相反。
    要那一档必须把交易派生与成本层从「权重差分」改成「金额差分」，
    属于独立的引擎改造，本版**不做**。
    """
    limits = []
    if pct is not None and float(pct) > 0:
        limits.append(float(pct))
    if amount is not None and float(amount) > 0 and initial_capital > 0:
        limits.append(float(amount) / float(initial_capital))
    if not limits:
        return None
    return min(1.0, min(limits))


@router.post("/backtest")
@_guard(code=_CODE_ERR)
def do_backtest(req: BacktestRequest):
    codes, scope_extra = _resolve_codes(req)
    (sell_exit_mode, take_profit_enabled, stop_loss_enabled,
     take_profit_pct, stop_loss_pct, stopped_out_cooldown) = _resolve_sell_exit(
        req.sell_exit_mode, req.take_profit_enabled, req.stop_loss_enabled,
        req.take_profit_pct, req.stop_loss_pct, req.stopped_out_cooldown)
    # window 交给编排层处理（取数会额外向前预热，只统计最近 N 日）
    result = backtest.run_backtest(
        req.strategy_id, req.params, codes, req.start, req.end,
        initial_capital=req.initial_capital, commission=req.commission,
        stamp_duty=req.stamp_duty, slippage=req.slippage,
        min_commission=req.min_commission, lot_size=req.lot_size,
        benchmark=req.benchmark, window=req.window,
        universe_mode=req.universe_mode, ruin_threshold=req.ruin_threshold,
        position_cap=_resolve_position_cap(req.position_cap_pct,
                                           req.position_cap_amount,
                                           req.initial_capital),
        limit_open_policy=_resolve_limit_open_policy(req.limit_open_policy),
        abnormal_filter=_resolve_abnormal_filter(req.abnormal_filter),
        max_buy_price=_resolve_max_buy_price(req.max_buy_price),
        buy_mode=_resolve_buy_mode(req.buy_mode),
        sell_mode=_resolve_sell_mode(req.sell_mode),
        sell_exit_mode=sell_exit_mode,
        take_profit_enabled=take_profit_enabled,
        stop_loss_enabled=stop_loss_enabled,
        take_profit_pct=take_profit_pct,
        stop_loss_pct=stop_loss_pct,
        stopped_out_cooldown=stopped_out_cooldown,
        scope_extra=scope_extra,
    )
    # 回测跑完**自动落盘一份报告**（策略 + 覆盖范围 + 指标 + 逐票汇总），
    # 便于事后对比不同策略 / 不同区间 —— 原来结果只在一次响应里，关掉就没了。
    # ⚠️ 写盘失败绝不影响这次回测的结果返回（report.save_report 内部全 try）。
    saved = report.save_report(result)
    result["report"] = {"saved": bool(saved.get("ok")),
                        "path": saved.get("path"),
                        "error": saved.get("error")}
    return result


@router.post("/backtest/start")
@_guard(code=_CODE_ERR)
def do_backtest_start(req: BacktestRequest):
    """**启动后台回测并立即返回**（跑全市场请用这个）。

    为什么要有这个：全市场 5000+ 只冷缓存读库要几分钟，而 `/backtest` 是一次
    同步请求 + 前端固定超时 —— 必然「请求被中止：操作超时」。本接口立即返回，
    由前端轮询 `/backtest/progress` 看**已测只数 / 总数**，完成后用
    `/backtest/result` 取结果。

    同一时间只允许一个任务（两个全市场并行会互相拖慢）。小股票池仍可用同步
    的 `/backtest`，更快。
    """
    # ⚠️ 不在请求线程里解析股票池：全市场冷缓存要扫几千只，可能 >30s，
    # 前端 `/backtest/start` 会先超时报「无法启动：操作超时」（用户实际遇到的就是这个）。
    # 把解析放进后台线程（codes_resolver），启动接口立即返回、前端马上开始轮询。
    def _resolve_codes_lazy():
        codes, extra = _resolve_codes(req)
        if not codes:
            raise ValueError("股票池为空，请先选择回测范围")
        # 返回 (codes, detail)：编排层把 detail 写进 scope，报告才带剔除明细
        return codes, extra

    (sell_exit_mode, take_profit_enabled, stop_loss_enabled,
     take_profit_pct, stop_loss_pct, stopped_out_cooldown) = _resolve_sell_exit(
        req.sell_exit_mode, req.take_profit_enabled, req.stop_loss_enabled,
        req.take_profit_pct, req.stop_loss_pct, req.stopped_out_cooldown)
    out = backtest.start_task(
        req.strategy_id, req.params, [], req.start, req.end,
        initial_capital=req.initial_capital, commission=req.commission,
        stamp_duty=req.stamp_duty, slippage=req.slippage,
        min_commission=req.min_commission, lot_size=req.lot_size,
        benchmark=req.benchmark, window=req.window,
        universe_mode=req.universe_mode, ruin_threshold=req.ruin_threshold,
        position_cap=_resolve_position_cap(req.position_cap_pct,
                                           req.position_cap_amount,
                                           req.initial_capital),
        limit_open_policy=_resolve_limit_open_policy(req.limit_open_policy),
        abnormal_filter=_resolve_abnormal_filter(req.abnormal_filter),
        max_buy_price=_resolve_max_buy_price(req.max_buy_price),
        buy_mode=_resolve_buy_mode(req.buy_mode),
        sell_mode=_resolve_sell_mode(req.sell_mode),
        sell_exit_mode=sell_exit_mode,
        take_profit_enabled=take_profit_enabled,
        stop_loss_enabled=stop_loss_enabled,
        take_profit_pct=take_profit_pct,
        stop_loss_pct=stop_loss_pct,
        stopped_out_cooldown=stopped_out_cooldown,
        codes_resolver=_resolve_codes_lazy,
    )
    if not out.get("ok"):
        return JSONResponse(status_code=409,
                            content={"ok": False,
                                     "error": {"code": "BUSY",
                                               "message": out.get("error") or "已有回测在运行"}})
    return out


@router.get("/backtest/progress")
def do_backtest_progress():
    """轮询回测进度：阶段 + 总体百分比 + 本阶段计数 + 耗时。

    权威口径是 `percent`（0~100，**单调不减**，只有任务结束才到 100）与
    `stage` / `stage_label` / `stage_index` / `stage_count`；
    `stage_done` / `stage_total` 是**当前阶段**的计数（不可细分阶段为 0/0）。
    口径单一来源：`strategies/core/progress.py`。
    旧字段 `done` 按总体百分比折算、`total` = 只数，仅为旧消费方保底。
    """
    return {"ok": True, "state": backtest.task_state()}


@router.get("/backtest/result")
def do_backtest_result():
    """取最近一次**已完成**的回测结果；还在跑 / 从未跑过则 ok=false。"""
    out = backtest.task_result()
    if out is None:
        return {"ok": False, "state": backtest.task_state(),
                "error": {"code": "NOT_READY", "message": "还没有已完成的回测结果"}}
    return out


@router.post("/backtest/cancel")
def do_backtest_cancel():
    """停止当前回测 / 推荐任务。

    存在的理由：并发上限是 1，而全市场一次实测约 13 分钟（5578 只 × 3 年）。
    没有停止能力时，用户改完策略想重跑就只能干等 —— 而原来的报错文案
    让人「先点『停止』」，那个按钮压根不存在。

    ⚠️ 刻意**不挂** `_guard`：暂停/继续/停止都是正常操作，不是业务异常。
    `_guard` 会把异常转成 400，而这里的语义是「尽量完成」，
    没在跑时也应返回 200 + ok（幂等）。
    """
    return backtest.cancel_task()


@router.post("/backtest/pause")
def do_backtest_pause():
    """暂停当前回测 / 推荐（可重复调用）。"""
    return backtest.pause_task()


@router.post("/backtest/resume")
def do_backtest_resume():
    """继续被暂停的回测 / 推荐。"""
    return backtest.resume_task()


@router.get("/backtest/reports")
def list_backtest_reports(limit: int = 50):
    """已保存的回测报告索引（新到旧）：横向对比历史回测用。"""
    return report.list_reports(limit)


@router.get("/backtest/reports/{name}")
def load_backtest_report(name: str):
    """按文件名读取一份已保存报告全文：供「历史结果」重放渲染。

    返回结构与回测结果一致（dates / equity / metrics / per_stock / scope 齐全），
    前端可直接复用回测结果的渲染逻辑。
    """
    out = report.load_report(name)
    if not out.get("ok"):
        return JSONResponse(status_code=404,
                            content={"ok": False,
                                     "error": {"code": "NOT_FOUND",
                                               "message": out.get("error") or "报告不存在"}})
    return out


@router.delete("/backtest/reports/{name}")
def delete_backtest_report(name: str):
    """删除一份已保存报告（文件 + 索引行）：历史结果页的删除按钮用。"""
    out = report.delete_report(name)
    if not out.get("ok"):
        return JSONResponse(status_code=404,
                            content={"ok": False,
                                     "error": {"code": "NOT_FOUND",
                                               "message": out.get("error") or "报告不存在"}})
    return out


@router.post("/recommend")
@_guard(code=_CODE_ERR)
def do_recommend(req: BacktestRequest):
    """当前策略推荐：**启动后台任务并立即返回**（入参与 /backtest 一致，window 除外）。

    为什么不再同步返回：全市场 5585 只需 418.7s（实测），冷缓存更久，
    而前端是一次同步请求 + 600s 固定超时 —— 结构上必然「请求被中止：操作超时」，
    且途中零反馈。与 `/backtest/task` 同一套模式：轮询 `/recommend/progress`，
    完成后用 `/recommend/result` 取结果。

    同一时间只允许一个任务（两个全市场并行互相拖慢）。
    """
    # ⚠️ 股票池解析**不在请求线程里做**：它会**联网**（排除 ST 特征时要拉全市场
    # 股票名称，akshare 分批抓取实测 30~50 秒）。同步做必然先撞上前端 30 秒
    # 超时 → 用户看到「无法启动：请求被中止: 操作超时」，而后端其实还在跑。
    # 与 `/backtest/start` 同一套做法（codes_resolver）：解析放进后台线程，
    # 启动接口立即返回、前端马上开始轮询。股票池为空也由后台任务报错。
    def _resolve_codes_lazy():
        codes, _extra = _resolve_codes(req)
        if not codes:
            raise ValueError("股票池为空，请先选择回测范围")
        return codes, _extra

    # ---- 单日策略：目标执行日 → 信号日 ----
    # 口径恒为「前一交易日收盘信号 → 本交易日执行」。收盘前默认执行日=今天
    # （信号=上一交易日，今天还能下单）；收盘后默认=下一交易日（信号=今天）。
    # 日期控件可任选一天：选到非交易日会**顺延到下一个交易日**执行（周末不开市）；
    # 但**不允许顺延到下一交易日之后** —— 那天连信号都还没产生。
    ctx = dl_service.trading_day_context()
    picked = str(req.target_date or ctx["default_exec_date"])[:10]
    ctx_sel = dl_service.trading_day_context(picked)
    target = ctx_sel["exec_date"]          # 顺延后的真实执行日
    signal_date = ctx_sel["signal_date"]
    if target < ctx["min_exec_date"]:
        return JSONResponse(status_code=400, content={"ok": False,
            "error": {"code": "BAD_TARGET_DATE",
                      "message": "目标执行日 %s 早于本地数据覆盖范围（最早 %s）。"
                                 "请选择不早于该日期的执行日。" % (
                                     target, ctx["min_exec_date"])}})
    if target > ctx["next_trade_day"]:
        return JSONResponse(status_code=400, content={"ok": False,
            "error": {"code": "BAD_TARGET_DATE",
                      "message": "目标执行日 %s 超出可用范围（最晚 %s）。"
                                 "该日对应的信号尚未产生，无法计算。" % (
                                     target, ctx["next_trade_day"])}})
    if signal_date > ctx["today"]:
        return JSONResponse(status_code=400, content={"ok": False,
            "error": {"code": "BAD_TARGET_DATE",
                      "message": "目标执行日 %s 对应的信号日 %s 尚未产生收盘数据，无法计算。"
                                 % (target, signal_date)}})

    # 数据齐否按**信号日**判定（不是笼统的「应有最新交易日」）：收盘后选
    # 「今天执行」时信号是上一交易日、数据其实已齐，不该被今日缺口误伤。
    # ⚠️ 直接用 `trading_day_context` 已经算好的 `data_ready`（全市场 1% 容忍，
    #    与前端守卫同口径），**不要**再调一次 `freshness()`：那是同一份全库
    #    聚合再扫一遍（各 2~6 秒），口径完全一样、纯属重复计算。
    if not ctx_sel.get("data_ready"):
        return JSONResponse(status_code=409, content={"ok": False,
            "error": {"code": "DATA_STALE",
                      "message": "%s 收盘行情尚未下载完成（应有 %s，仅 %d/%d 只已更新），"
                                 "无法生成 %s 执行的单日策略。"
                                 "请开启『每天自动更新数据』或在「数据下载」手动补齐后再运行。" % (
                          signal_date, signal_date, ctx_sel.get("covered", 0),
                          ctx_sel.get("total", 0), target)}})

    # ⚠️ 把 end 截断到信号日：否则收盘后数据已部分入库时，策略会读到
    #    「今天」的不完整 K 线，等于用未来数据算今天的信号。
    out = backtest.start_reco_task(
        req.strategy_id, req.params, [], req.start, signal_date,
        req.initial_capital, req.commission,
        execution_date=target, signal_date=signal_date,
        position_cap=_resolve_position_cap(req.position_cap_pct,
                                            req.position_cap_amount,
                                            req.initial_capital),
        codes_resolver=_resolve_codes_lazy,
    )
    if not out.get("ok"):
        return JSONResponse(status_code=409,
                            content={"ok": False,
                                     "error": {"code": "BUSY",
                                               "message": out.get("error") or "已有推荐在运行"}})
    return out


@router.get("/recommend/progress")
def do_recommend_progress():
    """轮询推荐进度：字段与 `/backtest/progress` 同一套（`percent` 为权威，单调不减）。

    推荐的阶段序列是 `progress.RECO_STAGES`（无「异动过滤」）；
    「读取行情」按批进行，`stage_done / stage_total` 是**跨批累加**的计数。
    """
    return {"ok": True, "state": backtest.reco_task_state()}


@router.get("/recommend/result")
def do_recommend_result():
    """取最近一次**已完成**的推荐结果；还在跑 / 从未跑过则 ok=false。"""
    out = backtest.reco_result()
    if out is None:
        return {"ok": False, "state": backtest.reco_task_state(),
                "error": {"code": "NOT_READY", "message": "还没有已完成的推荐结果"}}
    return out
