# -*- coding: utf-8 -*-
"""回测编排层：范围 → 策略信号 → 统计。

只负责「串起来」，本身不含策略算法，也不含净值/指标算法：
    1. 读回测范围（universe，不设标的上限，「全部本地」全量跑）；
    2. 定**实际取数区间**（universe.resolve_window：短窗口向前扩展预热根）并向股票池层
       要「可注入名单」（universe.filter_available）—— **注入判定只有这一份口径**，
       本模块不再自己判「根数够不够」；
    3. 经 data.load_bars 做一次预检取数（逐标的缓存、并行读库，
       策略/统计后续复用，零额外 I/O），取数失败的标的记入 data_errors；
    4. 构造 StrategyContext 交给 base.run —— 策略内部自行拉取所需字段；
    5. 经 base.signals_to_positions 把扁平信号（含 code）转成「目标仓位序列」；
    6. 把收盘价与 raw OHLCV 交给 stats.compute 做净值与指标统计
       （显式资金+股数口径：信号日隔日执行，买入=卖出=执行日开盘价，
        目标股数按开盘价换算，每个执行日再平衡到当日目标权重）。

返回结构（前后端契约，metrics.schema_version = 5 / equity_model =
shares_cash_next_open_open_strict_fill）：
  {
    "ok": True,
    "strategy": {"id","name","params","version"},
    "scope": {"codes_count","requested","start","end",
              "initial_capital","commission","stamp_duty","slippage",
              "min_commission","lot_size","benchmark","universe_mode",
              "equity_model","buy_mode","sell_mode","per_stock_truncated","feasibility",
              "position_cap","limit_open_policy","exclusion","warnings"},
              # scope.buy_mode = 买入价口径（open 隔日开盘买 = **默认档** /
              #   limit_trigger 隔日涨停触发买 = 诊断档位，见 stats.EXECUTION_PROFILES）。
              # scope.exclusion = 范围口径明细：剔除特征只数（dropped）+ **注入判定**
              #   结论（available_count 可注入只数 / skipped_insufficient 区间内行情
              #   不足剔除只数 / window 实际取数区间）—— 口径在股票池层。
              # scope.exclusion.spec_version / spec_signature = **统计口径版本与指纹**：
              #   口径改一次（阈值 / 剔除特征 / 判定基准日），同一区间同一策略的结果
              #   能差 10~30 倍 —— 没有这两个字段，两份报告无法自证能不能比。
              # strategy.version = 策略算法版本（改了逻辑/默认值就 bump）。
              # feasibility.build_failures = 建仓失败明细（隔日一字涨停 → 买不进）：
              #   {count, shown, dropped, items[{code,name,date,signal_date,reason}]}
              #   这些建仓**没有成交**，所以不在 trades 明细里（那里一行 = 一次买卖）。
    "dates": [YYYY-MM-DD, ...],
    "equity": [float|null, ...],               # 组合净值（初始资金起）
    "equity_benchmark": [float|null,...]|None, # 基准净值（默认等权全池买入持有）
    "metrics": {total_return, annual_return, max_drawdown, sharpe,
                win_rate_daily, win_rate_trade, profit_factor, expectancy_pct,
                num_trades_eff, weight_change_count, avg_positions, max_positions,
                turnover_annual, avg_holding_days, capital_utilization,
                return_per_utilized_capital, benchmark_return,
                alpha, beta, ir, tracking_error,
                schema_version, equity_model, buy_mode, sell_mode,
                cash_capped_buys, cash_capped_shares, cash_blocked_buys,
                no_raw_price_codes},
    "per_stock": [{"code","name","pnl","total_return","trades","closed",
                   "buy_date","sell_date","ret","grayp"}, ...],
                   # 降序**双向**截断（头部+尾部），元信息见 scope.per_stock_truncated
    "trades": [{"code","name","buy_date","buy_price","sell_date","sell_price",
                "ret","pnl","cost","holding_days","open","shares", ...}, ...],
               # 逐笔「一买一卖」明细，**内联下发**（前端表格一行一笔成交）。
               # buy_date / sell_date 都是**执行日**；buy_price = 卖出价 =
               # 执行日未复权**开盘价**（默认档）。
               # ⚠️ buy_notional = 股数 × 成交价（真实成交额；旧权重口径下它是
               #   目标金额，与 shares×price 对不上 —— 实测中位差 629 元/笔）。
               # 上限 stats.MAX_TRADES_RESPONSE 笔，按买入日期倒序取最近的；
               # trades_total = 真实总笔数，trades_truncated = 被丢掉的笔数
               #（截断必须标注，否则等于静默改数据）。
    "limit_open": {"policy","canceled_builds","canceled_weight"},
              # 「涨停开盘应对」三档的**命中统计**（全局生效）：
              #   canceled_builds = 因撤单而**没发生**的建仓次数
              #   canceled_weight = 这些建仓涉及的目标权重合计
              #   ⚠️ 与 feasibility.fill_blocked.buy_blocked（**一字板物理买不进**）
              #     分开归因：一个是策略主动放弃，一个是市场物理约束。
    "data_errors": [str, ...]                  # 跳过/失败的标的说明
  }

⚠️ `scope.warnings` **必须非空且含幸存者偏差声明**（见 data.survivorship_note）：
   偏差消不掉，但必须让读报告的人看见结果是跑在什么样本上的。
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import threading
import time

from . import base, data, stats, universe
from .progress import (BT_STAGES, RECO_STAGES, StageProgress, as_stage_progress,
                       install_sink, remove_sink)
from core.limit_price import POLICY_KEEP, POLICIES, POLICY_LABELS

# 「该不该注入给策略、在什么区间能注入」是**股票池层**（universe）的口径：
# 阈值 `MIN_BARS`、取数区间（短窗口预热 / 推荐回看）、区间内根数统计全在那边。
# 本模块**只消费结论**，不再自己判一遍 —— 两处各判一次必然算出两个数
# （实测同一区间「界面显示 4317 只、实跑 4314 只」）。
# data_errors 下发上限：**逐票**列出被跳过/失败的标的（前端按条数显示「跳过只数」，
# 截断到 20 会把真实只数显示成 20）。上限之上的部分在 scope.warnings 里标明总数。
_MAX_DATA_ERRORS = 2000

def _load_names(codes: list[str]) -> dict[str, str]:
    """兼容别名：名称加载已下沉到 `data.load_names`（进程内 24h 缓存）。

    保留此函数，是因为 `chip_rank_service` / `features.*` 仍按旧路径
    `from strategies.core.backtest import _load_names` 引用；实现只此一份。
    """
    return data.load_names(codes)


def _legacy_done(task: dict, state: dict) -> None:
    """旧字段 `done` 按总体百分比折算（`total` 不变）—— 只为旧消费方保底。

    ⚠️ 权威口径是 `percent`（单调不减）；`done/total` 不再是「已测只数」，
    任何按它算比例的新代码都应该改读 `percent`。**调用方必须已持锁。**
    """
    total = int(task.get("total") or 0)
    task["done"] = int(round(total * float(state.get("percent") or 0.0) / 100.0))


def _collect_skips(errors: list[str]) -> list[str]:
    """把策略层登记的「跳过标的」并进 errors（汇总条排在首位）。

    策略逐票计算时若因数据不可得跳过某只票（如筹码矩阵取不到），
    报告必须写明「少了谁」——否则「参与统计 N 只」会让人以为样本就是 N 只，
    而「同一区间不同时间跑出完全不同的结果」也无从解释。
    """
    skips = data.drain_skips()
    if skips:
        errors.insert(0, f"⚠️ {len(skips)} 只标的因数据不可得被跳过"
                        f"（筹码矩阵等），逐票原因见 data_errors")
        errors.extend(skips)
    return skips


def _prepare(codes: list[str], start: str | None, end: str | None,
             adjust: str = "hfq", progress=None, full: bool = False) -> tuple[dict, list[str]]:
    """预检取数：返回 (可用标的 {code: DataFrame}, 跳过说明列表)。

    回测与推荐共用——同一份底层缓存（data.load_bars 逐标的缓存），不重复 I/O。
    `progress(done, total)` 用于回测进度条（可选，不给就不报）。

    ⚠️ 这里**只负责取数**，不再判「根数够不够」：那道关在股票池层
    （`universe.filter_available`），编排层只消费它的结论。
    以前两道关分属两个文件 → 界面显示的只数与实跑能差几只。

    `full=True` = 按**标准列全集**取（回测用）：策略随后自己取数时直接命中缓存
    → 少一整轮读盘（实测省 293 秒）。调用方仍只用 close。
    ⚠️ 不给 `load_bars` 加新关键字：多处测试用固定签名的假实现替换它。
    """
    cols = list(data.STANDARD_BAR_COLUMNS) if full else ["close", "open"]
    bars = data.load_bars(codes, start, end, fields=cols, adjust=adjust,
                          progress=progress)
    usable: dict[str, object] = {}
    errors: list[str] = []
    for code in codes:
        df = bars.get(code)
        if df is None:
            errors.append(f"{code}: 取数失败或无行情")
        else:
            usable[code] = df
    return usable, errors


def _require_pool(strategy_id: str, start: str | None, end: str | None) -> None:
    """依赖股票池历史的策略：预检「历史是否覆盖回测区间」，否则给出友好提示。

    注册冒烟测试只直接调 meta.func、不经过本函数，故这里抛错不会让策略注册失败
    （策略本体在无历史时返回空信号，保证注册通过）。
    """
    meta = base.REGISTRY.get(strategy_id)
    if not meta or not getattr(meta, "requires_pool", False):
        return
    mn, mx = data.pool_snapshot_range()
    if mn is None or mx is None:
        raise RuntimeError("暂无股票池历史数据，请先导入/同步股票池历史数据后再运行本策略")
    if start and end:
        # ① 池历史必须与回测区间**相交**：完全在区间之前或之后都取不到任何池成员。
        if mx < start or mn > end:
            raise RuntimeError(
                f"股票池历史数据与回测区间没有交集（历史 {mn}~{mx}，回测 {start}~{end}），"
                f"请先在「股票池」页把覆盖该区间的池数据同步到后端")
        # ② 池历史没覆盖到回测结束日：区间后段没有任何池成员，净值会退化成
        #    「只持有、不换手」的假结果，必须挡住，并直接说清该改哪一头。
        if mx < end:
            raise RuntimeError(
                f"股票池历史数据只到 {mx}，覆盖不到回测结束日 {end}"
                f"（{mx} 之后没有任何池成员），请把回测结束日改到 {mx} 之前，"
                f"或先同步 {mx}~{end} 的股票池数据")
        # ③ pool_warmup 只是「起点前尽量多取几天养连续性」的**尽力而为**项：
        #    历史够不到 lo 时，连续在池天数从历史首日开始算（策略内部按现有数据兜底），
        #    不能因为预热不足就把整个回测拦下 —— 否则池历史短于 warmup 时
        #    该策略在任何区间都会失败（例如池历史 11 天、warmup 30 天，连
        #    「池历史覆盖的最后一天」当结束日都跑不了）。


def _resolve_pool(codes_resolver):
    """调用股票池解析函数，返回 (codes, extra)。

    解析函数可以只返回代码列表，也可以返回 (codes, detail)：
    detail 是**范围明细**（每项剔除只数、判定基准日、口径说明），
    必须原样带进报告 scope —— 否则报告无法自证「这次到底剔了什么」。
    """
    resolved = codes_resolver() or []
    if isinstance(resolved, tuple):
        return list(resolved[0] or []), dict(resolved[1] or {})
    return list(resolved), {}


def run_backtest(strategy_id: str, params: dict | None, codes: list[str],
                 start: str | None, end: str | None,
                 initial_capital: float = 100000.0, commission: float = 0.0003,
                 stamp_duty: float = 0.001, slippage: float = 0.0005,
                 min_commission: float = 5.0, lot_size: int = 100,
                 benchmark: str | None = None, window: int | None = None,
                 universe_mode: str = "interval_data",
                 ruin_threshold=None,
                 position_cap: float | None = None,
                 limit_open_policy: str = POLICY_KEEP,
                 abnormal_filter: tuple | list | None = None,
                 max_buy_price: float | None = None,
                 buy_mode: str = stats.BUY_MODE_OPEN,
                 sell_mode: str = stats.SELL_MODE_OPEN,
                 sell_exit_mode: str = stats.SELL_EXIT_OFF,
                 take_profit_enabled: bool = True,
                 stop_loss_enabled: bool = True,
                 take_profit_pct: float = 0.10,
                 stop_loss_pct: float = 0.10,
                 stopped_out_cooldown: bool = False,
                 scope_extra: dict | None = None,
                 st_build_mode: str = "block",
                 progress=None) -> dict:
    """执行回测，返回标准化结果字典。异常由路由层转成错误响应。

    不设标的上限：「全部本地」（5000+ 只）全量跑——数据层 load_bars
    已并行读库，冷缓存全量也在可等待的量级。

    成本参数全部**进净值**（佣金/印花税/滑点/最低佣金），`lot_size` 只影响
    逐笔明细的可行性判定、不影响净值——见 stats 模块 docstring 的成本分层。

    `window=N` 时只统计**最近 N 个交易日**：取数窗口会额外向前多取 warmup 根
    （策略指标如 MACD 需要历史预热，只给 5 根根本算不出信号），但净值与指标
    只按最后 N 日统计（见 stats.compute 的 tail）。
    """
    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not codes:
        raise ValueError("股票池为空，请先选择回测范围")

    # 暂停/停止的检查点之一：数据加载阶段每批都会回调进度，
    # 这是唯一既「调用频繁」又「已在调用栈上」的插入点 —— 在这里响应能让
    # load_bars / _prepare 正常 unwind，而不是留一堆半开的读取任务。
    # 第二个检查点在策略内部（base.checkpoint），由策略逐标的调用。
    #
    # ⚠️ `progress` 现在是**阶段化**的（见 core/progress.py）：它既是数据层的
    #    计数回调 progress(done, total)，又能切阶段 begin(stage)。
    #    阶段化的意义：一次回测要读盘 4 轮（预检 / 策略取数 / 成交价 / 异动过滤），
    #    以前只有第 1 轮接了回调 → 进度条在第 371 秒冲到 100%，
    #    之后 700 多秒完全静默（用户看到的「进度条 100% 但还在跑」）。
    _prog = as_stage_progress(progress, BT_STAGES)

    def _tick(done, total):
        base.checkpoint()
        _prog(done, total)

    requested = len(codes)
    # ST 动态剔除的口径取自回测范围，必须在生成信号前交给策略层。
    # half 是戴帽票半仓实验档，不做前置剔除；block 才在排序/截断前过滤。
    st_exclude = bool(set((scope_extra or {}).get("exclude") or [])
                      & {"st", "star_st"})
    st_build_mode = str(st_build_mode or "block")
    # 取数区间（短窗口要向前多取预热根）—— **唯一实现**在股票池层：
    # 注入判定与取数必须用同一个区间，否则两边算出两个「区间内根数」。
    start, end = universe.resolve_window(start, end, window)
    # 注入判定（能不能注入给策略）也在股票池层：编排层只消费结论，不再自己判。
    codes, avail = universe.filter_available(codes, start, end)

    _require_pool(strategy_id, start, end)

    # 阶段 1：读取行情（预检）。
    # ⚠️ `full=True`：一次把**标准列全集**取齐，策略随后自己取数时直接命中缓存
    #    → 少一整轮读盘（实测全市场 3936 只省 293 秒，占全流程 26%）。
    _prog.begin("prepare")
    usable, errors = _prepare(codes, start, end, progress=_tick, full=True)
    if not usable:
        raise RuntimeError("所选范围内没有可用数据，无法回测")
    _prog.finish()

    # ST 区间表比原来提前到策略阶段前加载：策略层前置过滤必须用同一份表，
    # 不能另取一次（取不到继续按板块幅度算涨跌停，但前置过滤无表可用 → 不拦）。
    st_intervals: dict = {}
    try:
        st_intervals = data.load_st_intervals(list(usable.keys()))
    except Exception as exc:                       # noqa: BLE001
        errors.append(f"ST 区间表取数失败（本次不做前置剔除，按板块幅度判涨跌停）："
                      f"{type(exc).__name__}: {exc}")

    # 阶段 2：计算策略信号。
    # 策略函数是自己遍历 ctx.codes 的（见 base.run），外部插不进逐票回调 ——
    # 但策略内部的取数走 data.load_bars，会退回本线程的取数接收器报到本阶段。
    _prog.begin("strategy")
    ctx = base.StrategyContext(codes=list(usable.keys()), start=start, end=end,
                               adjust="hfq", st_intervals=st_intervals,
                               st_exclude=st_exclude, st_build_mode=st_build_mode)
    # 策略层跳过的标的（如筹码矩阵不可得）必须显式回传：
    # 否则「少算了多少只」不可见 → 同一区间不同时间跑出不同结果也无从解释。
    # run 前先 drain 一次：清掉上一次运行残留的记录（同进程连续跑多个策略时）。
    data.drain_skips()
    _prev_sink = install_sink(_tick)
    try:
        signals = base.run(strategy_id, ctx, params)
    finally:
        remove_sink(_prev_sink)
        _collect_skips(errors)
    _prog.finish()

    # 策略层 ST 前置过滤统计：set 要转成可 JSON 序列化的列表；这只影响报告留痕，
    # 不回写信号（被过滤的候选从未进入目标权重，自然也不会进成交表）。
    st_prefilter = dict(ctx.st_prefilter or {})
    st_pre_codes = st_prefilter.pop("codes", set()) or set()
    st_prefilter["codes"] = sorted(str(c) for c in st_pre_codes)

    close_by_code = {c: usable[c]["close"] for c in usable}
    positions = base.signals_to_positions(signals, close_by_code)
    sig_index = base.signal_meta_index(signals)

    bench_close = None
    if benchmark:
        try:
            # 基准既可以是**指数代码**（sh000001，在独立表 index_bars 里），
            # 也可以是**个股代码** —— 路由收敛在数据层一处（data.load_benchmark），
            # 编排层不再自己判断「这个 code 是什么品种」。
            series = data.load_benchmark(benchmark, start, end)
            if series is not None and len(series) >= 2:
                bench_close = series
            else:
                errors.append(f"基准 {benchmark}: 取不到行情"
                              f"（指数未落盘？用 scripts/download_indices.py 拉取）")
        except Exception as exc:
            errors.append(f"基准 {benchmark}: {exc}")

    # raw OHLCV **只取权重变动过的票**：整手/涨跌停/停牌的可行性判定要未复权价，
    # 但全市场 5559 只全取会把内存重新推向 2GB 的老问题（见 data.load_bars_raw_for）。
    # 先用 diff_trades 定位变动集合（一次向量化扫描），再按需取价。
    try:
        changed = list(base.diff_trades(positions, sig_index).keys())
    except Exception:                          # noqa: BLE001 - 定位失败不该拖垮回测
        changed = list(positions.keys())
    raw_by_code: dict = {}
    # 阶段 3：取成交价（可行性判定用未复权价 —— 涨跌停作用于真实价格）。
    _prog.begin("price")
    if changed:
        try:
            raw_by_code = data.load_bars_raw_for(changed, start, end, progress=_tick)
            data.release_cache(changed, adjust="raw")   # 取完即还，别挂在内存里
        except Exception as exc:               # noqa: BLE001 - 明细不该拖垮回测
            errors.append(f"可行性判定取原始价失败：{type(exc).__name__}: {exc}")
    _prog.finish()

    # 买入时异动过滤：独立取数（含 31 根预热、lag=1），只对权重变动过的票取，
    # 不挪动策略输入区间 —— 否则回测变化来自「信号 + 过滤」两处，无法归因。
    abnormal_by_code: dict = {}
    # 阶段 4：异动过滤取数。
    _prog.begin("abnormal")
    if abnormal_filter:
        try:
            abnormal_by_code = data.load_abnormal_for(changed, start, end, abnormal_filter,
                                                      progress=_tick)
        except Exception as exc:               # noqa: BLE001 - 过滤失败不该拖垮回测
            errors.append(f"异动过滤取数失败（本次按不过滤跑）：{type(exc).__name__}: {exc}")
            abnormal_by_code = {}
    _prog.finish()

    # 阶段 4b：除权除息明细（显式股数口径需要）。
    # 持仓市值 = 股数 × 未复权价 → 除权日「10 送 3」必须同步加股、派现，
    # 否则市值在除权日凭空跳变（看起来像亏损，实际是股票变多了）。
    ex_dividend_by_code: dict = {}
    try:
        ex_dividend_by_code = data.load_dividends_for(list(changed), start, end)
    except Exception as exc:               # noqa: BLE001 - 取不到不该拖垮回测
        errors.append(f"除权明细取数失败：{type(exc).__name__}: {exc}")

    # ST 区间表已在策略阶段前加载（策略前置过滤与成交层涨跌停共用同一份）。
    # 阶段 5：统计与写报告（这一段不可细分 → 进度停在本阶段起点）。
    _prog.begin("stats")
    core = stats.compute(positions, close_by_code, initial_capital=initial_capital,
                         commission=commission, stamp_duty=stamp_duty,
                         slippage=slippage, min_commission=min_commission,
                         lot_size=lot_size, benchmark_close=bench_close,
                         raw_by_code=raw_by_code, signal_meta=sig_index, tail=window,
                         ruin_threshold=ruin_threshold,
                         position_cap=position_cap,
                         limit_open_policy=limit_open_policy,
                         abnormal_by_code=abnormal_by_code,
                         abnormal_filter=abnormal_filter,
                         max_buy_price=max_buy_price,
                         buy_mode=buy_mode,
                         sell_mode=sell_mode,
                         sell_exit_mode=sell_exit_mode,
                         take_profit_enabled=take_profit_enabled,
                         stop_loss_enabled=stop_loss_enabled,
                         take_profit_pct=take_profit_pct,
                         stop_loss_pct=stop_loss_pct,
                        stopped_out_cooldown=stopped_out_cooldown,
                        st_intervals=st_intervals,
                        st_exclude=st_exclude,
                        st_build_mode=st_build_mode,
                        ex_dividend_by_code=ex_dividend_by_code)

    trades: list[dict] = core.pop("trades", []) or []
    flags: list[str] = core.pop("flags", []) or []
    # ST 前置过滤属于策略层口径，不来自 stats.compute；在此合并进报告。
    core["st_dynamic"] = {
        "mode": "prefilter",
        "enabled": bool(st_prefilter.get("enabled")),
        "prefiltered_candidates": int(st_prefilter.get("candidates_filtered") or 0),
        "codes": st_prefilter.get("codes") or [],
    }

    # 名称补齐（只做展示口径，不影响统计）。
    per_stock, trunc_info = stats.truncate_per_stock(core["per_stock"], 500)
    # 名称要把**逐笔涉及到的代码**也一起查：per_stock 已双向截断（500+500），
    # 只按它的代码查名 → 不在汇总里的那只票，成交明细里就显示「—」。
    name_codes = {x["code"] for x in per_stock}
    name_codes.update(t["code"] for t in trades)
    # 建仓失败的票也要查名：它们不在 per_stock / trades 里（没成交），
    # 不查名的话明细里只能显示一串代码。
    name_codes.update(str(b.get("code") or "") for b in (core.get("build_failures") or []))
    name_codes.update(str(d.get("code") or "") for d in (core.get("sell_deferrals") or []))
    names = _load_names(list(name_codes))
    for item in per_stock:
        item["name"] = names.get(item["code"]) or None
    for t in trades:
        t["name"] = names.get(t["code"]) or None

    # 逐笔明细**内联进结果体**（前端表格一行一笔成交，不再靠「点行展开」按需拉）。
    # 但不能全量下发：全市场一次回测 15 万+ 笔 = 24 MB JSON、解析要 10 秒，
    # 而页面端实测填 2 万行要 4.3 秒（UI 线程卡住）→ 按买入日期倒序只带最近
    # MAX_TRADES_RESPONSE 笔，并**如实标注**总笔数与被丢掉的笔数。
    trades_inline, trades_meta = stats.trades_for_response(trades)

    # 可行性汇总（整手/涨跌停/停牌 —— 只影响明细、不影响净值，单列成一组指标）
    feas = _feasibility_summary(trades, len(changed),
                                fill_blocked=core.get("fill_blocked"),
                                build_failures=_build_failure_items(
                                    core.get("build_failures") or [], names),
                                sell_deferrals=_sell_deferral_items(
                                    core.get("sell_deferrals") or [], names),
                                limit_trigger=core.get("limit_trigger"))

    global _BT_TRADES
    # 全量逐笔明细**只**给报告落盘用（`last_trades()`）；响应里带的是上面裁过的内联版。
    _BT_TRADES = trades

    warnings = list(flags)
    # 成交模型：一字板买不进即空仓、跌停卖不出即延后清仓（覆盖所有策略）；
    # 其余成本/整手/停牌约束见 feasibility 字段，不在此重复。
    warnings.append("成交模型：一字涨停买不进即空仓（该份额度当日为现金、不重分配），"
                    "一字跌停卖不出即延后清仓；整手/停牌仍只影响明细可行性")
    if abnormal_filter:
        ab = core.get("abnormal") or {}
        act = ab.get("active_dates") or []
        warnings.append(
            f"买入时异动过滤（{','.join(abnormal_filter)}）：规则生效日 {act[0] if act else '区间内无命中'}；"
            f"拦下 {ab.get('skipped_builds', 0)} 次建仓；"
            f"判不出来默认放行 {ab.get('undecidable_passed', 0)} 次（valid=False≠没有异动）")
    # 幸存者偏差：任何模式都必须显式声明，**不允许静默**（偏差消不掉，但必须让人看见）
    warnings.append(data.survivorship_note(universe_mode, len(usable)))
    # 范围口径：每项剔除了多少只 + 哪些判定用的是「当前状态」（含前视偏差）。
    # 以前只声明幸存者偏差，读者会误以为「已声明偏差 = 样本无问题」——
    # 而剔除特征其实是用今天的状态去筛整段历史。
    scope_extra = dict(scope_extra or {})
    # 口径说明在这里**重建**一次：注入结论（可注入 N 只 / 因行情不足剔了多少只）
    # 只有编排层知道 —— 实际取数区间是在这里定的。预览与报告共用
    # `universe.scope_note` 这一句，别各处手写。
    scope_extra.update({
        "available_count": len(codes),
        "skipped_insufficient": avail["insufficient"],
        "window": avail["window"],
    })
    note = universe.scope_note(scope_extra)
    if note:
        warnings.append(note)
    if window:
        warnings.append(f"short_window: 只统计最近 {window} 个交易日（区间被裁剪）")
    warnings.extend(errors[:20])
    if len(errors) > _MAX_DATA_ERRORS:
        # 截断必须标注：前端按 data_errors 的条数显示「跳过只数」，
        # 不标注就会把截断后的条数当成真实只数。
        warnings.append(f"data_errors 截断：共 {len(errors)} 条，仅下发前 {_MAX_DATA_ERRORS} 条")

    return {
        "ok": True,
        "strategy": {
            "id": strategy_id,
            "name": base.REGISTRY[strategy_id].name,
            "params": params or {},
            # 策略算法版本：改了逻辑/默认值就 bump，报告里能看出两次不是同一版
            "version": base.REGISTRY[strategy_id].version,
        },
        "scope": {
            "codes_count": len(usable),
            "requested": requested,
            "start": start,
            "end": end,
            "initial_capital": initial_capital,
            "commission": commission,
            "stamp_duty": stamp_duty,
            "slippage": slippage,
            "min_commission": min_commission,
            "lot_size": lot_size,
            "benchmark": benchmark,
            "universe_mode": universe_mode,
            # 范围口径（剔除明细 + 判定基准日 + 哪些判定含前视偏差）
            "exclude": list(scope_extra.get("exclude") or []),
            "exclusion": {
                "base_count": scope_extra.get("base_count"),
                "filtered_count": scope_extra.get("filtered_count"),
                "excluded_count": scope_extra.get("excluded_count"),
                "dropped": scope_extra.get("dropped") or {},
                "as_of": scope_extra.get("as_of"),
                "forward_looking": scope_extra.get("forward_looking") or [],
                # 注入判定（股票池层给的结论）：可注入只数 / 因区间内行情不足剔掉的
                # 只数 / 实际取数区间。预览与实跑用同一口径，数字必然一致。
                "available_count": scope_extra.get("available_count"),
                "skipped_insufficient": scope_extra.get("skipped_insufficient"),
                "window": scope_extra.get("window"),
                # 统计口径版本 + 指纹：口径改了（阈值/剔除特征/基准日），
                # 同一区间的结果能差 10~30 倍 —— 没有这两个字段，两份报告无法自证可比。
                "spec_version": universe.SPEC_VERSION,
                "spec_signature": universe.spec_signature(),
                # **池子结果指纹**：spec_signature 只压常量，覆盖不到运行时差异
                # （ST 区间表这次取到没有 / 区间端点 / 实际剔了多少只）→ 曾出现两份报告
                # 指纹完全相同、实际池子差 126 只、收益差 5% 却「看起来同口径」。
                # 这个指纹把这些都压进去：两份报告一比，不同就知道池子真的不同。
                "pool_signature": scope_extra.get("pool_signature"),
                # ST 判定**唯一口径** = 应用端生效区间表：来源 / 区间数 / 生成日 /
                # 指纹 / 本次是否使用（`used`）必须落盘；当前 `stock_meta` 名称快照
                # 不参与判定、也不做交叉校验（两份口径并存迟早漂移）。
                "st_intervals": scope_extra.get("st_intervals"),
                # 上市日来源与覆盖率：真实上市日（交易所公布）是新股/次新股判定的
                # 唯一依据；不在交易所当前上市表的少数票（已退市等）走保守兜底，
                # 兜底只数必须落盘 —— 读者要能分开看「用真实数据」和「用兜底」。
                "listing_date_source": scope_extra.get("listing_date_source"),
                "listing_date_coverage": scope_extra.get("listing_date_coverage"),
                "listing_date_covered": scope_extra.get("listing_date_covered"),
                "listing_date_fallback": scope_extra.get("listing_date_fallback"),
                "listing_date_unknown": scope_extra.get("listing_date_unknown"),
            },
            # ⚠️ 成交模型标识的**唯一实现**在 stats.execution_profile：
            #    报告与统计层必须用同一份映射（各写一份 → 报告自证的口径
            #    与实际算出来的数字对不上，两份报告静默错配）。
            "equity_model": stats.execution_profile(
                buy_mode, sell_mode, sell_exit_mode,
                take_profit_enabled, stop_loss_enabled)[1],
            # 买入价口径（open = 隔日开盘买；limit_trigger = 隔日涨停触发买，诊断档位）
            "buy_mode": buy_mode,
            # 卖出价口径（open = 执行日开盘价 = 默认；close = 执行日收盘价 = 备选档）
            "sell_mode": sell_mode,
            # 涨跌停幅度口径：**point-in-time ST**（主板风险警示股 2026-07-06 新规前
            # 是 ±5%，之后 10%）→ 一字板判定按**当日**幅度算。落盘自证，
            # 旧报告（无此字段）= 旧口径（一律按板块幅度）→ 不可与新报告直接对比。
            "limit_st_aware": True,
            "limit_st_rule_date": "2026-07-06",
            "st_intervals_codes": len(st_intervals or {}),
            # 戴帽票建仓处理档（block=拦/默认；half=半仓，实验档）
            "st_build_mode": st_build_mode,
            # 卖出止盈止损：off = 旧口径（旧报告缺字段时按 off 处理）；
            # 阈值为归一化小数（0.10 = 10%），cooldown 仅占位、引擎未实现抑制。
            # 启用侧单独落盘：报告要能自证「这一侧真的参与判定」。
            "sell_exit_mode": sell_exit_mode,
            "sell_exit_sides": stats.resolve_sell_exit_sides(
                take_profit_enabled, stop_loss_enabled),
            # 强平成交价来源：trigger = 按触发价（阈值价）；sell_mode = 按 sell_mode
            "sell_exit_fill_price_source": stats.sell_exit_fill_source(
                sell_exit_mode),
            "take_profit_enabled": bool(take_profit_enabled),
            "stop_loss_enabled": bool(stop_loss_enabled),
            "take_profit_pct": float(take_profit_pct),
            "stop_loss_pct": float(stop_loss_pct),
            "stopped_out_cooldown": bool(stopped_out_cooldown),
            "per_stock_truncated": trunc_info,
            "feasibility": feas,
            "position_cap": position_cap,   # 生效的单股仓位上限（None=不限）
            # 「涨停开盘应对」三档（全局生效）：口径与命中统计见 core/limit_price.py
            "limit_open_policy": limit_open_policy,
            # 买入时异动过滤（默认空 = 关闭）：与静态池剔除分开，属执行层口径
            "abnormal_filter": list(abnormal_filter or ()),
            # 买入价上限（信号日未复权收盘价）：None = 不限，属执行层口径
            "max_buy_price": max_buy_price,
            "warnings": warnings,
        },
        "dates": core["dates"],
        "equity": core["equity"],
        "equity_benchmark": core["equity_benchmark"],
        "metrics": core["metrics"],
        "per_stock": per_stock,
        # 逐笔明细：**内联进响应**（前端表格一行一笔成交）。
        # 上限 stats.MAX_TRADES_RESPONSE 笔（按买入日期倒序取最近的），
        # trades_total / trades_truncated 如实给出总笔数与被丢掉的笔数 ——
        # 截断不标注就等于静默改数据。报告落盘走 last_trades()（全量，2 万笔上限）。
        "trades": trades_inline,
        "trades_total": trades_meta["total"],
        "trades_truncated": trades_meta["dropped"],
        # 「涨停开盘应对」的**命中统计**（单独一组，好让报告回答
        # 「这个条件拦掉了多少笔、值多少钱」）：
        #   · 口径在 core/limit_price.py（与统计层同一份）
        #   · 撤单是**策略主动放弃**，与「一字板买不进」（物理约束）分开归因
        #   · 「值多少钱」用**两个独立回测范围**对照得出（引擎不做影子账本）
        "limit_open": core.get("limit_open") or {},
        # 买入时异动过滤命中统计（与一字板 / 撤单分开归因）：
        # skipped_builds=拦下的建仓数；undecidable_passed=判不出来而默认放行次数；
        # active_dates=规则真正生效的交易日（报告显式声明「从哪天开始」）。
        "abnormal": core.get("abnormal") or {},
        # 买入价上限命中统计（与异动/一字板分开归因）；未启用时 limit=None、计数全 0
        "max_buy_price": core.get("max_buy_price") or {},
        # 当日视角 ST 动态剔除命中统计（范围层 exclude 含 st/star_st 时启用）。
        "st_dynamic": core.get("st_dynamic") or {},
        # 卖出止盈止损命中统计（off 档计数全 0）；与 metrics / flags 同源。
        "sell_exit": core.get("sell_exit") or {},
        "data_errors": errors[:_MAX_DATA_ERRORS],
    }


MAX_BUILD_FAILURES = 2000     # 建仓失败明细的下发上限（截断必须标注，否则等于静默改数据）
MAX_SELL_DEFERRALS = 300      # 清仓延后明细的下发上限（同上）


def _sell_deferral_items(items: list[dict], names: dict) -> dict:
    """清仓延后明细 → 响应体（补名称 + 标注截断）。

    清仓延后 = **隔日一字跌停**：计划清仓那天卖不掉 → 顺延到第一个能卖的日子
    （开板那天）按**当天收盘价**成交。这些清仓没有在计划日成交，
    trades 明细里只看得见「最终那一笔」，看不出「本来是哪天要卖的」。
    """
    total = len(items)
    ordered = sorted(items,
                     key=lambda x: (str(x.get("date") or x.get("planned_date") or ""),
                                    str(x.get("code") or "")),
                     reverse=True)
    out = []
    for it in ordered[:MAX_SELL_DEFERRALS]:
        code = str(it.get("code") or "")
        out.append({
            "code": code,
            "name": names.get(code) or None,
            "planned_date": str(it.get("planned_date") or ""),   # 原本要清仓那天
            "date": str(it.get("date") or ""),                    # 实际卖出日（开板那天）
            "price": it.get("price"),                            # 卖出价 = 实际卖出日收盘价
            "deferred_days": int(it.get("deferred_days") or 0),   # 被挡了几天
            "status": str(it.get("status") or ""),                # sold / cancelled
            "reason": str(it.get("reason") or ""),
        })
    return {"count": total, "shown": len(out),
            "dropped": total - len(out), "items": out}


def _build_failure_items(items: list[dict], names: dict) -> dict:
    """建仓失败明细 → 响应体（补名称 + 标注截断）。

    建仓失败 = **隔日一字涨停**：信号日发出买入，执行日（隔日）一字板买不进
    → 该份额度当日就是现金（不重分配给其他票）、不计收益。
    这些建仓**根本没有成交**，所以不会出现在 trades 明细里（那里一行 = 一次买卖），
    只有总数的话说不清"哪只票、哪天、为什么没买成" → 这里给逐条明细。
    """
    total = len(items)
    # 按执行日倒序（新的在前），与成交明细的排序口径一致
    ordered = sorted(items,
                     key=lambda x: (str(x.get("date") or ""), str(x.get("code") or "")),
                     reverse=True)
    out = []
    for it in ordered[:MAX_BUILD_FAILURES]:
        code = str(it.get("code") or "")
        out.append({
            "code": code,
            "name": names.get(code) or None,
            "date": str(it.get("date") or ""),
            "signal_date": str(it.get("signal_date") or ""),
            "reason": str(it.get("reason") or ""),
        })
    return {"count": total, "shown": len(out),
            "dropped": total - len(out), "items": out}


def _feasibility_summary(trades: list[dict], n_checked: int,
                         fill_blocked: dict | None = None,
                         build_failures: dict | None = None,
                         sell_deferrals: dict | None = None,
                         limit_trigger: dict | None = None) -> dict:
    """整手 / 涨跌停 / 停牌的可行性汇总（**独立于净值的一组指标**）。

    口径提醒：`equity` 已含「一字板买不进即空仓、跌停卖不出即延后清仓」；
    这里给出的是**逐笔明细**里「这笔在真实市场里能不能成交」，
    两者必须分区展示，不能混读成「实际赚到的钱」。

    `fill_blocked` 是**根本没发生成交**的计数（买不进的建仓 / 卖不掉的清零）——
    它们不会出现在 trades 明细里（trades 只记真的发生了的成交），单独带出来，
    好让报告能回答"有多少次想买没买成"。
    """
    n = len(trades)
    blocked = {"suspended": 0, "limit_up": 0, "limit_down": 0,
               "lot_size": 0, "no_price": 0}
    ok_n = 0
    for t in trades:
        if t.get("feasible", True):
            ok_n += 1
            continue
        b = t.get("blocked_by")
        if b in blocked:
            blocked[b] += 1
    fb = fill_blocked or {}
    return {
        "checked_codes": n_checked,
        "trades": n,
        "tradable_ratio": round(ok_n / n, 4) if n else None,
        "blocked_counts": blocked,
        "fill_blocked": {"buy_blocked": int(fb.get("buy_blocked") or 0),
                         "sell_deferred": int(fb.get("sell_deferred") or 0)},
        # 建仓失败（隔日一字涨停 → 买不进）：逐条明细 + 总数。
        # 净值里已经含这个约束，这里只负责把"没买成的那些"说清楚。
        "build_failures": build_failures or {"count": 0, "shown": 0,
                                             "dropped": 0, "items": []},
        # 清仓延后明细（隔日一字跌停 → 卖不出，顺延到开板日按收盘价卖出）：
        # 与 build_failures 对称的一组。
        "sell_deferrals": sell_deferrals or {"count": 0, "shown": 0,
                                             "dropped": 0, "items": []},
        # 「涨停触发买入」口径的统计（诊断档位；默认 open 时整段为 0）。
        # ⚠️ 必须落在报告里：否则读者只看到「成交笔数骤降」却看不到原因
        # （条件单没等到涨停价 → 大量建仓没发生）。
        "limit_trigger": limit_trigger or {"mode": "open", "missed_builds": 0,
                                           "missed_weight": 0.0,
                                           "price_fallback_points": 0},
        "note": "净值已含一字板约束：一字涨停买不进即空仓（该份额度当日为现金、"
                "不重分配），一字跌停卖不出即延后清仓；整手/停牌仍只影响明细可行性",
    }


# ---- 第 21 项：全市场推荐的内存与耗时 ----
# 分批大小。取 500 是权衡：一批 500 只 × 250 天的 OHLCV 约 180MB，
# 远小于全市场一次性驻留的 2GB；又不至于太小以致线程池反复起停。
_RECO_BATCH = 500


class _IdxOnly:
    """只有日期索引的「伪行情」。

    `signals_to_positions` 只读 `close.index`（把信号对齐到该标的的交易日），
    **从不碰价格**。所以算仓位时用这个代替整份 DataFrame，内存从
    O(全市场 × 天数 × 一行 OHLCV) 降到 O(全市场 × 天数 × 一个字符串)。
    """

    __slots__ = ("index",)

    def __init__(self, idx):
        self.index = idx


def _last_pos_at(index, day: str) -> int:
    """`index`（升序）中 **≤ `day`** 的最后一个下标；没有则 -1。

    取「≤ day 的最后一行」而不是「恰好等于 day 的那一行」：停牌 / 缺行情的票
    要按「仍持有」处理，否则它在三档里会因为最后一行落在哪一天而错档。
    """
    if not day:
        return -1
    try:
        return max(-1, int(index.searchsorted(day, side="right")) - 1)
    except Exception:                           # noqa: BLE001 - 索引类型不同则退到字符串比较
        try:
            return max(-1, bisect.bisect_right([str(d)[:10] for d in index], day) - 1)
        except Exception:                       # noqa: BLE001 - 实在取不到就按「无数据」
            return -1


def _field_at(df, day: str, field: str) -> tuple[str | None, float | None]:
    """取 `df` 在 `day` 当日（或之前最后一个有效交易日）的指定价格列与该日期。

    日期一律转成 `YYYY-MM-DD` 字符串再比较 —— 行情的 index 可能是
    DatetimeIndex（字符串比较会抛异常），也可能是字符串索引。
    """
    if df is None or len(df) == 0 or field not in df.columns:
        return None, None
    try:
        dates = [str(d)[:10] for d in df.index]
        i = bisect.bisect_right(dates, str(day)[:10]) - 1
        if i < 0:
            return None, None
        return dates[i], float(df[field].iloc[i])
    except Exception:                           # noqa: BLE001 - 取不到价按「无价」处理
        return None, None


def _close_at(df, day: str) -> tuple[str | None, float | None]:
    """收盘价（供卖出结算等既有调用使用）。"""
    return _field_at(df, day, "close")


def _open_at(df, day: str) -> tuple[str | None, float | None]:
    """开盘价：买入成本统一取执行日开盘。"""
    return _field_at(df, day, "open")


def _streak_entry(w, sig_day: str, raw, hfq, axis: list[str]) -> tuple[str, float | None]:
    """无基线时的建仓日与成本价：按信号序列回溯本次持仓的起点。

    返回 `(建仓日, 成本价)`；成本价取**执行日**的开盘（还没开盘就取该日之前
    最后一个开盘），取不到再退回信号日。

    口径与旧实现一致（回溯到最后一个空仓日之后的首个持仓日），只是取价改成
    **按日期**找（原来按位置 `iloc[open_i]` 取，行情缺一天就错位）。
    """
    if w is None or len(w) == 0:
        return sig_day, None
    open_i = len(w) - 1
    for i in range(len(w) - 1, -1, -1):
        if float(w.iloc[i]) <= 0.0:
            break
        open_i = i
    entry_sig = str(w.index[open_i])[:10]
    buy_date = _exec_day_of(entry_sig, axis)
    _, cost = _open_at(raw, buy_date)
    if cost is None:
        _, cost = _open_at(raw, entry_sig)
    if cost is None:
        _, cost = _open_at(hfq, buy_date)
    return buy_date, cost


def _exec_day_of(sig_day: str, axis: list[str]) -> str:
    """信号日的**下一个交易日** = 该信号对应的执行日（用户实际下单那天）。

    为什么建仓日要用执行日而不是信号日：信号是「前一交易日收盘算出来的」，
    用户是**执行日**下单的。显示信号日会让「今天持股的成本价」与「昨天买入
    表里的价」差一天（实测：昨天按建议买的票，今天持股表里建仓日写的是前天
    的信号日 —— 用户看到的正是「持仓的数据和前一天买入的对不上」）。

    优先用**统一轴**（各标的交易日并集）里的下一根 —— 离线、且与行情口径
    一致；轴里没有下一根（信号日就是区间最后一天）才退回交易日历。
    """
    if not sig_day:
        return sig_day
    for d in axis:
        if d > sig_day:
            return d
    return next_trading_day(sig_day)


def next_trading_day(date_str: str) -> str:
    """`date_str` 之后的第一个交易日（含未来日），作为推荐的**执行日**。

    推荐信号基于「最新已下载交易日」，但收盘后已无法在当天交易，
    真正能下单的是下一个交易日。日历优先用 A 股交易日历，取不到退化为工作日。
    """
    try:
        base = dt.date.fromisoformat(str(date_str)[:10])
    except (ValueError, TypeError):
        base = dt.date.today()
    try:
        from features.market.service import _a_share_trade_days
        days = _a_share_trade_days()
    except Exception:                       # noqa: BLE001 - 日历不可用退化为星期
        days = set()
    if days:
        cand = [d for d in days if d > base.isoformat()]
        if cand:
            return min(cand)
    cur = base
    for _ in range(14):                     # 退化：逐日找下一个周一~周五
        cur += dt.timedelta(days=1)
        if cur.weekday() < 5:
            return cur.isoformat()
    return base.isoformat()


def run_recommend(strategy_id: str, params: dict | None, codes: list[str],
                  start: str | None = None, end: str | None = None,
                  initial_capital: float = 100000.0, commission: float = 0.0003,
                  lookback: int = 250, progress=None,
                  execution_date: str | None = None,
                  signal_date: str | None = None,
                  position_cap: float | None = None,
                  baseline: dict | None = None) -> dict:
    """当前策略推荐：按**最新一日**的目标仓位给出买入 / 卖出 / 持股三档，
    并额外下发「执行前 / 执行后」两张完整持仓表。

    与回测共用同一套信号与 T+1 口径，只是不统计历史净值，只回答「今天怎么做」：
      buy   上次建议没持有、本次建仓；
      sell  上次建议持有、本次不在目标组合里了；
      hold  上次建议持有、本次仍在持仓（含加仓 / 减仓），附建仓成本价与浮盈亏金额。
      today_holdings    执行前持仓全量（= hold + sell，含被清掉那几只的当前权重）；
      tomorrow_holdings 执行后目标组合全量（= hold + buy，含建仓/加仓/减仓/持股）。
    两张表与三档共用同一轮取价和基线计算，不额外取数。

    未指定区间时自动回看最近 `lookback` 个交易日——MACD 这类长周期策略
    只看最近几天是算不出有效信号的。

    金额口径：组合权重 × 目标资金（`amount = initial_capital × weight`），
    与回测的净值口径一致；盈亏用**后复权**序列算（消除除权的假盈亏），
    价格展示用原始收盘（不复权，用户看得懂）。

    `baseline`：上一次推荐结果（整份 dict）。三档以它为**持仓基线** ——
    否则三档描述的是「策略的仓位」而不是「用户按建议建立的仓位」，会出现
    「昨天买入的票今天既不在持股也不在卖出（凭空消失）」。没有基线时
    退回「信号相邻两日差分」口径（首次运行 / 换了策略 / 往回改日期重跑）。

    `progress(done, total)` 与 `run_backtest` 同义（哨兵 done=-1 表示进入
    不可细分的策略计算阶段）——原先这里没往下传，导致异步化之后进度条
    永远停在 0%。
    """
    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not codes:
        raise ValueError("股票池为空，请先选择回测范围")

    _raw_reco = progress

    # 阶段化进度（口径见 core/progress.py）：推荐与回测同一套。
    _prog = as_stage_progress(progress, RECO_STAGES)

    def _rtick(done, total):
        base.checkpoint()
        _prog(done, total)

    progress = _rtick

    # 取数区间：缺任一端 → 最近 lookback 个交易日（MACD 这类长周期策略只看几天
    # 算不出信号）。**唯一实现**在股票池层 —— 取数与注入判定必须用同一个区间。
    start, end = universe.resolve_lookback_window(start, end, lookback)
    # 单日策略：强制把 end 锁在信号日。上面的自动回看会把 end 推到「本地最新
    # 交易日」，收盘后当日数据部分入库时就会读到不完整的 K 线（未来函数）。
    # 必须在回看之后再覆盖，否则被它抹掉。
    if signal_date:
        end = signal_date

    _require_pool(strategy_id, start, end)

    errors: list[str] = []
    # 注入判定（股票池层）：区间内行情不足的票不参与 —— 与回测同一口径。
    codes, avail = universe.filter_available(codes, start, end)
    if avail["insufficient"]:
        # 推荐页没有 scope 字段可挂 → 写进 data_errors，让「少了谁」照样看得见。
        errors.append(f"区间内行情不足（<{universe.MIN_BARS} 根）已剔除 "
                      f"{avail['insufficient']} 只")

    # ---- 第 1 遍：分批预检，**只留日期索引**，不留行情本体----
    # 为什么分批（第 21 项实测）：`_prepare` 一次性把全市场 5585 只 × 250 天
    # 的 OHLCV 塞进 `_PER_CACHE`（进程级、无上限），实测后端常驻内存涨到 2GB、
    # 系统只剩 3.1GB 可用，于是 GC 与换页把小样本实测的444s 放大到实测 **946s**。
    # 取完一批就`release_cache` 还回去，缓存的「批内不重复读」收益全保留，
    # 跨批占用被压住。
    #
    # 为什么只留索引：`signals_to_positions` 只用 `close.index`（对齐信号日期），
    # **从不读价格**。所以这一步没必要留着整份 DataFrame。
    idx_by_code: dict[str, list[str]] = {}
    _prog.begin("prepare")
    for i in range(0, len(codes), _RECO_BATCH):
        batch = codes[i:i + _RECO_BATCH]
        part, errs = _prepare(batch, start, end, progress=progress)
        errors.extend(errs)
        for c, df in part.items():
            idx_by_code[c] = [str(d)[:10] for d in df.index]
        del part
        data.release_cache(batch, adjust="hfq")
    usable = idx_by_code
    _prog.finish()

    if not usable:
        raise RuntimeError("所选范围内没有可用数据，无法生成推荐")

    # 阶段 2：计算策略信号（策略内部取数走本线程的取数接收器 → 报到本阶段）。
    _prog.begin("strategy")
    ctx = base.StrategyContext(codes=list(usable.keys()), start=start, end=end, adjust="hfq")
    # 同回测：策略层跳过的标的必须显式回传（否则「少了谁」不可见）
    data.drain_skips()
    _prev_sink = install_sink(_rtick)
    try:
        signals = base.run(strategy_id, ctx, params)
    finally:
        remove_sink(_prev_sink)
        _collect_skips(errors)
    _prog.finish()
    close_by_code = {c: _IdxOnly(ix) for c, ix in idx_by_code.items()}
    positions = base.signals_to_positions(signals, close_by_code)
    # 统一日期轴（各标的交易日的并集）：三档必须在**同一天**上比较 —— 见下方
    # 「统一轴」注释。集合只有几百个交易日，但要遍历全部标的的日期，
    # 所以在释放 idx_bycode 之前算一次（遍历成本约 0.2s）。
    axis: set[str] = set()
    for _ix in idx_by_code.values():
        axis.update(_ix)
    days_axis: list[str] = sorted(axis)
    del axis
    # 第 1 遍的索引已不再需要（后面只用需要的标的的行情），尽早释放
    del idx_by_code, close_by_code

    # ---- 统一日期轴：信号日 / 前一交易日 ----
    # ⚠ 为什么必须「统一轴」：原来三档直接取**每只票自己序列的最后两根**。
    #    停牌票的最后两根落在不同日期（有的停在 11-11、有的停在 11-13），
    #    于是同一只票在两次运行里会被归到不同的档、甚至凭空消失
    #    （实测：002623 在 11-13 的推荐里是持仓，改日重跑后三张表里都没有）。
    #    统一轴后：信号日 = 轴上最后一天、前一交易日 = 倒数第二天，
    #    每只票都按「该日（或之前最后一个有效交易日）」取值 → 停牌按「仍持有」处理。
    sig_day = days_axis[-1] if days_axis else ""
    prev_day = days_axis[-2] if len(days_axis) >= 2 else ""

    # 信号日 / 前一交易日的目标权重（>0 才留）
    target: dict[str, float] = {}
    prev_w: dict[str, float] = {}
    for code, w in positions.items():
        i_cur = _last_pos_at(w.index, sig_day)
        if i_cur >= 0:
            cur = float(w.iloc[i_cur])
            if cur > 0.0:
                target[code] = cur
        i_prev = _last_pos_at(w.index, prev_day)
        if i_prev >= 0:
            pv = float(w.iloc[i_prev])
            if pv > 0.0:
                prev_w[code] = pv

    # ---- 持仓基线：**上一次推荐结果**优先；没有才退回「信号相邻两日差分」----
    # 为什么要有基线：三档若只看「策略信号的两日差分」，它描述的是**策略**的仓位，
    # 不是**用户按建议建立的仓位**。于是「昨天买入的票」今天既不在持股、也不在卖出
    # （凭空消失），建仓日/成本价还会随策略信号回溯而变（实测 002086 在 11-13 与
    # 11-16 两次运行里建仓日分别是 10-30 / 11-12）。
    # 以「上一次推荐」为基线后：昨天买入 → 今天要么持股、要么卖出，**不会消失**，
    # 且建仓日/成本价跨运行稳定（= 用户实际那一笔）。
    base_hold: dict[str, dict] = {}
    base_exec = ""
    if isinstance(baseline, dict) and baseline:
        b_sid = str((baseline.get("strategy") or {}).get("id") or "")
        b_exec = str(baseline.get("execution_date") or "")[:10]
        cur_exec = str(execution_date or "")[:10]
        # 只接受「**更早**」的基线：往回改日期重跑时不能拿未来那次当过去；
        # 同一天重跑也不用基线（那会把「今天该买」显示成「已持有」），
        # 退回信号差分 → 同一天跑两次结果一致。
        if b_sid == strategy_id and b_exec and (not cur_exec or b_exec < cur_exec):
            for it in (baseline.get("hold") or []):
                c = str(it.get("code") or "")
                if c:
                    base_hold[c] = {"buy_date": str(it.get("buy_date") or "")[:10],
                                    "cost_price": it.get("cost_price"),
                                    "weight": it.get("weight")}
            for it in (baseline.get("buy") or []):
                c = str(it.get("code") or "")
                if c:
                    base_hold[c] = {"buy_date": b_exec,
                                    "cost_price": it.get("cost_price") or it.get("price"),
                                    "weight": it.get("weight")}
    use_ledger = bool(base_hold)
    # 三档的判定集合：有基线用基线（用户实际持仓），否则用信号差分（策略仓位）
    held = set(base_hold) if use_ledger else set(prev_w)

    # ---- 第 2 遍：**只给有仓位的标的取价**（第 A 项）----
    # 原实现在这里对**全市场**再读一遍raw（`adjust="raw"` 与上面 hfq 是两套独立
    # 缓存，实测 108.8s / 5585 只），可它只为「买 / 卖 / 持」三档取两个**展示价**。
    # 而三档只覆盖有仓位的标的 —— 实测全市场 5585 只里只有
    # 107 只（买 9 + 卖 5 + 持 93）进得去，其余 5478 只的 raw 纯属白读。
    # 空仓的票三个分支都进不去，一个价格都用不到，直接跳过。
    need = sorted(set(target) | held)
    # 取价区间要够到**执行日**：展示价/成本价按执行日收盘口径给（执行日没收盘
    # 则自动退到该票最后一个有效交易日，见 _close_at）。
    price_end = str(end or "")
    if execution_date and str(execution_date)[:10] > price_end:
        price_end = str(execution_date)[:10]

    # 阶段 3：取成交价（只取有仓位的票，通常百量级 → 很快）。
    _prog.begin("price")
    hfq_bars = data.load_bars(need, start, price_end, fields=["close", "open"], adjust="hfq")
    try:
        raw_bars = data.load_bars(need, start, price_end, fields=["close", "open"], adjust="raw")
    except Exception:                            # noqa: BLE001 - 原始价拿不到就用复权价展示
        raw_bars = {}
    data.release_cache(need)      # 两种口径都取完即还回去，别把内存挂在 107 只上
    _prog.finish()

    names = _load_names(need)
    # 组合权重口径：金额 = 目标资金 × 权重。**没有「资金带」**——
    # 旧口径的 initial_capital/N 会让同一策略在 500 只池与 5559 只池给出差 11 倍的
    # 建议金额（池子越大每票分到越少），推荐结果因此不可横向对比、也不可跨池复用。
    target_capital = float(initial_capital)

    buy: list[dict] = []
    sell: list[dict] = []
    hold: list[dict] = []
    # 完整持仓列表（用户要的「当天 / 明天」两张表）——与三档共用同一轮取价与计算，
    # 不额外取数。today = 执行前持仓（基线 / 信号差分），tomorrow = 执行后目标组合。
    today_holdings: list[dict] = []
    tomorrow_holdings: list[dict] = []
    for code in need:
        w = positions.get(code)
        hfq = hfq_bars.get(code)
        raw = raw_bars.get(code)
        # ⚠️ 单股仓位上限：推荐页与回测**必须同一口径** ——
        #    「回测范围」页设了上限，推荐页给出的买入金额就得按上限算，
        #    否则界面上的金额与回测里跑出来的仓位对不上（静默失真）。
        #    口径实现唯一在 `stats.cap_weight`（与 compute 的向量化版同容差）。
        cur = stats.cap_weight(target.get(code, 0.0), position_cap)
        prev = stats.cap_weight(prev_w.get(code, 0.0), position_cap)
        b = base_hold.get(code) if use_ledger else None
        # 加仓 / 减仓跟**基线**比（有基线 = 用户实际那笔；无基线 = 策略上一日）；
        # 三档与两张完整持仓表共用这一份，避免「同一只票两个权重」。
        w_base = float((b or {}).get("weight") or prev or 0.0)
        nm = names.get(code) or None

        # 现价：执行日收盘（该日还没收盘/停牌 → 退到最后一个有效交易日）
        px_day = str(execution_date or "")[:10] or sig_day
        px_date, px = _close_at(raw, px_day)
        if px is None:
            px_date, px = _close_at(hfq, px_day)
        if px is None:
            px_date, px = _close_at(raw, sig_day)
        if px is None:
            px_date, px = _close_at(hfq, sig_day)
        if px is None:
            errors.append(f"{code}: 取价失败（区间内无收盘价）")
            # 卖出档不能因为取不到价就凭空消失：退回基线里那一笔的成本价
            if not (b and b.get("cost_price")):
                continue
            px = float(b["cost_price"])
            px_date = ""

        # 买入成本统一取执行日开盘价；卖出结算仍用上面的收盘价 px。
        _, buy_px = _open_at(raw, px_day)
        if buy_px is None:
            _, buy_px = _open_at(hfq, px_day)
        if buy_px is None:
            _, buy_px = _open_at(raw, sig_day)
        if buy_px is None:
            _, buy_px = _open_at(hfq, sig_day)
        if buy_px is None:
            buy_px = px

        # 执行前持仓的建仓日 / 成本价 / 浮盈亏：有基线沿用账本，无基线按信号回溯。
        # 即使本次要清仓也要算 —— 「当天持仓表」里这只票仍应带着原始成本出现。
        if code in held and w_base > 0.0:
            if b and b.get("buy_date"):
                base_buy_date = str(b["buy_date"])[:10]
                base_cost = float(b.get("cost_price") or px)
            else:
                base_buy_date, base_cost = _streak_entry(w, sig_day, raw, hfq, days_axis)
                base_cost = float(base_cost if base_cost is not None else px)
            _, hfq_buy = _open_at(hfq, base_buy_date)
            _, hfq_now = _close_at(hfq, px_date or sig_day)
            base_pnl_pct = (hfq_now / hfq_buy - 1.0) if (hfq_buy and hfq_now) else 0.0
            today_holdings.append({
                "code": code, "name": nm,
                "price": round(px, 2), "weight": round(w_base, 4),
                "amount": round(target_capital * w_base, 2),
                "cost_price": round(base_cost, 2), "buy_date": base_buy_date,
                "pnl": round(target_capital * w_base * base_pnl_pct, 2),
                "pnl_pct": round(base_pnl_pct, 4),
            })
        else:
            base_buy_date = str((b or {}).get("buy_date") or "")[:10]
            base_cost = float((b or {}).get("cost_price") or px)
            base_pnl_pct = 0.0

        if cur > 0.0 and code in held:                          # 继续持仓（可能加/减仓）
            amount = target_capital * cur
            hold.append({
                "code": code, "name": nm, "weight": round(cur, 4), "price": round(px, 2),
                "cost_price": round(base_cost, 2), "buy_date": base_buy_date,
                "amount": round(amount, 2), "pnl": round(amount * base_pnl_pct, 2),
                "pnl_pct": round(base_pnl_pct, 4),
                "action": ("加仓" if cur > w_base + 1e-9
                           else ("减仓" if cur < w_base - 1e-9 else "持股")),
            })
        elif cur > 0.0:                                          # 建仓（本次新增）
            buy.append({"code": code, "name": nm, "weight": round(cur, 4),
                        "price": round(buy_px, 2), "amount": round(target_capital * cur, 2),
                        # 建仓日 = **执行日**（用户实际下单那天），不是信号日；
                        # 成本价 = 执行日开盘价 → 下一次运行原样继承 →
                        # 「昨天买入的开盘价」与「今天持股的成本价」永远一致。
                        "buy_date": str(execution_date or "")[:10] or sig_day,
                        "cost_price": round(buy_px, 2)})
        elif code in held:                                       # 清仓（在持仓里、已不在目标组合）
            if w_base <= 0.0:
                continue
            amount = target_capital * w_base
            sell.append({"code": code, "name": nm, "weight": round(w_base, 4),
                         "price": round(px, 2), "amount": round(amount, 2),
                         "buy_date": base_buy_date,
                         "cost_price": round(base_cost, 2),
                         # 卖出档也要给浮盈亏：成本 = 上次买入价/基线成本，
                         # 结算价 = 本次执行日收盘价；口径与持股档完全一致。
                         "pnl": round(amount * base_pnl_pct, 2),
                         "pnl_pct": round(base_pnl_pct, 4)})

        # 执行后目标组合：hold + buy 的合并视图，前端「明天持仓」表直接用它。
        if cur > 0.0:
            if code in held:
                t_action = ("加仓" if cur > w_base + 1e-9
                            else ("减仓" if cur < w_base - 1e-9 else "持股"))
                t_buy_date = base_buy_date
                t_cost = base_cost
            else:
                t_action = "建仓"
                t_buy_date = str(execution_date or "")[:10] or sig_day
                t_cost = buy_px
            tomorrow_holdings.append({
                "code": code, "name": nm, "price": round(px, 2),
                "weight": round(cur, 4), "amount": round(target_capital * cur, 2),
                "cost_price": round(float(t_cost), 2), "buy_date": t_buy_date,
                "action": t_action,
            })

    buy.sort(key=lambda x: -x["weight"])
    sell.sort(key=lambda x: -x["weight"])
    hold.sort(key=lambda x: -x["pnl"])
    today_holdings.sort(key=lambda x: -x["weight"])
    tomorrow_holdings.sort(key=lambda x: -x["weight"])

    # 信号日 = 统一轴上的最后一天（原来按「各标的最后一根 K 线」取最大值，
    # 两者等价，但统一轴的口径已经在这里算好了，直接用）。
    date = sig_day

    return {
        "ok": True,
        "strategy": {
            "id": strategy_id,
            "name": base.REGISTRY[strategy_id].name,
            "params": params or {},
            # 策略算法版本（与回测同一份口径）
            "version": base.REGISTRY[strategy_id].version,
        },
        "date": date or end,
        # 路由层按「目标执行日」反推后传入 → 结果如实回显用户选的那一天；
        # 直接调用（自检 / 旧调用方）时退化为「信号日的下一交易日」。
        "execution_date": execution_date or next_trading_day(date or end),
        "signal_date": signal_date or date or end,
        # 三档的基线：previous_recommend = 以上一次推荐为持仓基线（账本口径）；
        # signal_diff = 没有基线，退回「策略信号相邻两日差分」。
        # 前端要把它显示出来 —— 否则用户看不懂「为什么这只票今天在卖出里」。
        "baseline": {
            "source": "previous_recommend" if use_ledger else "signal_diff",
            "execution_date": base_exec if use_ledger else "",
            "held_count": len(held),
        },
        "target_capital": round(target_capital, 2),
        "buy": buy,
        "sell": sell,
        "hold": hold,
        # 完整持仓视图（三档的合并口径，不重新取数）：
        #   today_holdings    = 执行前持仓（有基线 = 上次建议的 hold+buy；无基线 = 信号差分）
        #   tomorrow_holdings = 执行后目标组合（= hold+buy 的合并，含建仓/加仓/减仓/持股）
        "today_holdings": today_holdings,
        "tomorrow_holdings": tomorrow_holdings,
        "summary": {
            "buy_count": len(buy),
            "sell_count": len(sell),
            "hold_count": len(hold),
            "buy_amount": round(sum(x["amount"] for x in buy), 2),
            "sell_amount": round(sum(x["amount"] for x in sell), 2),
            "hold_amount": round(sum(x["amount"] for x in hold), 2),
            "hold_pnl": round(sum(x["pnl"] for x in hold), 2),
        },
        "data_errors": errors[:_MAX_DATA_ERRORS],
    }


# ---- 异步推荐任务：与下面的异步回测同一套模式 ----
# 同样是「全市场必然超时」：实测 5585 只要 **418.7s**（冷缓存更久，实测
# n=3000 已经276.0s，约 88ms/只），而原前端是**一次同步请求 + 600s 固定超时**，
# 途中零反馈。更糟的是它连 busy 守卫都没有 —— 用户等不及再点一次，就叠了两个
# 全市场计算互相拖慢。改成 start -> progress 轮询 -> result。
#
# 与回测任务**各自独立**的状态槽：两者的阶段语义与结果类型都不同，
# 挤进一份状态会让前端得同时理解两套字段。
_RECO_TASK: dict = {
    "state": "idle",       # idle / running / ready / error
    "phase": "",           # loading（可细分）/ running（策略计算，不可细分）/ done
    "done": 0, "total": 0,
    "strategy_id": "", "strategy_name": "", "codes_count": 0,
    "started_at": None, "finished_at": None, "elapsed": 0.0, "error": None,
}
_RECO_LOCK = threading.Lock()
_RECO_RESULT: dict | None = None
_RECO_CANCEL = threading.Event()      # 与 _BT_CANCEL 同理，见 cancel_task


def _reco_state_locked() -> dict:
    """`_RECO_TASK` 的深拷贝快照。**调用方必须已持有 `_RECO_LOCK`。**

    单独拆出来是因为 `threading.Lock` **不可重入**：若在持锁期间调用
    又会去加同一把锁的 `reco_task_state()`，线程会永久死锁 —— 而这把锁同时
    守着 `reco_task_state` / `reco_result`，一旦锁死，**进度轮询与取结果会一起
    超时**，整个接口看上去就是「启动后什么都不返回」。
    """
    snap = json.loads(json.dumps(_RECO_TASK))
    if snap.get("started_at") and snap.get("state") == "running":
        try:
            t0 = dt.datetime.strptime(snap["started_at"], "%Y-%m-%d %H:%M:%S")
            snap["elapsed"] = int((dt.datetime.now() - t0).total_seconds())
        except Exception:
            pass
    return snap


def reco_task_state() -> dict:
    """当前推荐任务状态（供轮询）：语义与 `task_state` 一致，深拷贝。"""
    with _RECO_LOCK:
        snap = _reco_state_locked()
    ctrl = _RECO_CTRL
    snap["paused"] = bool(ctrl.paused) if ctrl is not None else False
    return snap


def reco_result() -> dict | None:
    """最近一次**已完成**的推荐结果；还在跑 / 从未跑过则None。"""
    with _RECO_LOCK:
        return json.loads(json.dumps(_RECO_RESULT)) if _RECO_RESULT else None


def start_reco_task(strategy_id: str, params: dict | None, codes: list[str],
                    start: str | None = None, end: str | None = None,
                    initial_capital: float = 100000.0,
                    commission: float = 0.0003,
                    execution_date: str | None = None,
                    signal_date: str | None = None,
                    position_cap: float | None = None,
                    codes_resolver=None) -> dict:
    """启动一次后台推荐并**立即返回**；已有任务在跑时返回 ok=false（不排队）。

    `codes_resolver`：可选的「股票池解析函数」，给了它就在**后台线程**里调用
    并解析出最终 codes —— 与 `start_task` 同一套机制。

    为什么必须有它：`/recommend` 的股票池解析会**联网**（排除 ST 特征时要拉
    全市场股票名称，akshare 分批抓取实测 30~50 秒）。放在启动请求里同步做，
    前端 30 秒超时先到 → 用户看到「无法启动：请求被中止: 操作超时」，
    而后端其实还在跑。`/backtest/start` 早就为此改造过，本次是给
    `/recommend` 补上同一处 —— 两边共用同一个 `_resolve_codes()`，漏一处
    就会换个入口再踩一次同样的坑。

    并发上限为 1，与回测任务同理由：两个全市场并行会把 CPU 与 SQLite 读盘打满，
    而且前端一次也只看不了两个结果。
    """
    global _RECO_RESULT
    with _RECO_LOCK:
        if _RECO_TASK["state"] == "running":
            # ⚠️ 必须用 `_reco_state_locked()`，不能用 reco_task_state()——
            # 后者会再去加同一把不可重入的锁，当前线程会永久死锁。
            return {"ok": False, "error": "已有推荐在运行。可点「停止」中断它，或等它结束",
                    "state": _reco_state_locked()}
        # ⚠ 上一轮结果 = 本轮的**持仓基线**：三档要相对「上次建议」来判，
        #   否则昨天买入的票今天会凭空消失（既不在持股也不在卖出）。
        #   必须在清空 _RECO_RESULT **之前**取出来。
        prev_result = _RECO_RESULT
        _RECO_RESULT = None
        try:
            name = base.REGISTRY[strategy_id].name
        except Exception:
            name = strategy_id
        _RECO_TASK.update({
            "state": "running", "phase": "loading", "done": 0,
            "total": len(codes or []), "strategy_id": strategy_id,
            "strategy_name": name, "codes_count": len(codes or []),
            "started_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None, "elapsed": 0.0, "error": None,
            # 阶段化进度复位（口径见 core/progress.py）
            "stage": "pool", "stage_label": "准备股票池",
            "stage_index": 1, "stage_count": len(RECO_STAGES),
            "stage_done": 0, "stage_total": 0, "percent": 0.0,
        })

    def _write_stage(state: dict):
        with _RECO_LOCK:
            _RECO_TASK.update(state)
            _RECO_TASK["phase"] = ("loading" if state.get("stage") in ("pool", "prepare", "price")
                                     else "running")
            _legacy_done(_RECO_TASK, state)

    _prog = StageProgress(RECO_STAGES, emit=_write_stage)

    def _work():
        global _RECO_CTRL
        nonlocal codes
        t0 = time.time()
        _RECO_CTRL = base.RunControl()
        base.install_control(_RECO_CTRL)
        try:
            if codes_resolver is not None:
                # 解析股票池（含联网拉股票名称，实测 30~50 秒）放到后台，
                # 别卡启动响应 —— 与 `start_task` 同一套做法。
                try:
                    codes, _reco_extra = _resolve_pool(codes_resolver)
                except Exception as exc:
                    with _RECO_LOCK:
                        _RECO_TASK.update(state="error", phase="done",
                                          finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                          elapsed=round(time.time() - t0, 1),
                                          error=f"{type(exc).__name__}: {exc}")
                    return
                if not codes:
                    with _RECO_LOCK:
                        _RECO_TASK.update(state="error", phase="done",
                                          finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                          elapsed=round(time.time() - t0, 1),
                                          error="股票池为空，请先选择回测范围")
                    return
                with _RECO_LOCK:
                    _RECO_TASK["total"] = len(codes)
                    _RECO_TASK["codes_count"] = len(codes)
            try:
                out = run_recommend(strategy_id, params, codes, start, end,
                                   initial_capital, commission,
                                   progress=_prog,
                                   execution_date=execution_date,
                                   signal_date=signal_date,
                                   position_cap=position_cap,
                                   baseline=prev_result)
            except base.Cancelled:
                with _RECO_LOCK:
                    _RECO_TASK.update(
                        state="cancelled", phase="done",
                        finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        elapsed=round(time.time() - t0, 1),
                        error="已被用户停止")
                return
            global _RECO_RESULT
            _RECO_RESULT = out
            with _RECO_LOCK:
                _RECO_TASK.update(
                    state="ready", phase="done", done=_RECO_TASK["total"],
                    percent=100.0, stage="stats", stage_label="完成",
                    finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    elapsed=round(time.time() - t0, 1), error=None)
        except Exception as exc:                # noqa: BLE001 - 后台线程要把错误带出去
            with _RECO_LOCK:
                _RECO_TASK.update(
                    state="error", phase="done",
                    finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    elapsed=round(time.time() - t0, 1),
                    error=f"{type(exc).__name__}: {exc}")
        finally:
            base.install_control(None)
            _RECO_CTRL = None

    threading.Thread(target=_work, name="recommend-task", daemon=True).start()
    return {"ok": True, "state": reco_task_state()}


# ---- 异步回测任务（第 18 项）：解决「全市场回测必定超时」----
# 全市场 5000+ 只冷缓存读库要几分钟，而前端是**一次同步请求 + 固定超时**
# （实测 5585 只直接「请求被中止：操作超时」）。这不是网络问题，是结构上必然超时
# —— 把超时从 90 秒调到 10 分钟只会让用户对着白屏干等，且中途看不到任何进展。
# 改成与 SCR90 周榜同一套模式：start 立即返回 -> progress 轮询 -> result 取结果。
_BT_TASK: dict = {
    "state": "idle",       # idle / running / ready / error
    "phase": "",           # loading（可细分）/ running（策略计算，不可细分）/ done
    "done": 0, "total": 0,
    # 阶段化进度（口径见 core/progress.py）：
    #   stage_label 给界面显示「现在在做什么」，percent 是**单调不减**的总体百分比
    #   （只有任务真正结束才到 100%），stage_done/stage_total 是当前阶段的计数。
    "stage": "", "stage_label": "",
    "stage_index": 0, "stage_count": 0,
    "stage_done": 0, "stage_total": 0,
    "percent": 0.0,
    "strategy_id": "", "strategy_name": "", "codes_count": 0,
    "started_at": None, "finished_at": None, "elapsed": 0.0, "error": None,
}
_BT_LOCK = threading.Lock()
_BT_RESULT: dict | None = None
# 最近一次回测的逐笔明细：**只**给报告落盘用（`last_trades()`），不进 HTTP 响应
# （响应里带的是按页面上限裁过的内联版，见 run_backtest 的 trades 字段）。
_BT_TRADES: list = []


def last_trades() -> list:
    """最近一次回测的逐笔明细（供报告落盘；不下发给前端）。"""
    return _BT_TRADES


# ---- 暂停 / 继续 / 停止 ----
# 控制句柄本身在 base.RunControl（协作式，语义与生效边界见那里的 docstring）。
# 这里只持有「本次任务用的那一个」，供 HTTP 层跨请求地置标志。
_BT_CTRL: "base.RunControl | None" = None
_RECO_CTRL: "base.RunControl | None" = None


def _control_state(ctrl, running: bool, extra: dict | None = None) -> dict:
    out = {"ok": True, "running": running, "paused": bool(ctrl.paused) if ctrl else False}
    if extra:
        out.update(extra)
    return out


def pause_task() -> dict:
    """暂停当前回测 / 推荐。可重复调用（已暂停时返回 ok）。"""
    if _BT_CTRL is not None:
        _BT_CTRL.request_pause()
    if _RECO_CTRL is not None:
        _RECO_CTRL.request_pause()
    return _control_state(_BT_CTRL or _RECO_CTRL,
                          (_BT_CTRL is not None) or (_RECO_CTRL is not None),
                          {"message": "已请求暂停：任务会在下一个检查点停下"})


def resume_task() -> dict:
    """继续被暂停的任务。"""
    if _BT_CTRL is not None:
        _BT_CTRL.resume()
    if _RECO_CTRL is not None:
        _RECO_CTRL.resume()
    return _control_state(_BT_CTRL or _RECO_CTRL,
                          (_BT_CTRL is not None) or (_RECO_CTRL is not None),
                          {"message": "已继续"})


def cancel_task() -> dict:
    """停止当前回测 / 推荐。**幂等**，没在跑也返回 ok。

    为什么不做成「后端直接杀线程」：Python 没法安全杀线程，硬杀会让 SQLite
    连接与 `_PER_CACHE` 停在半途。这里只置标志，由回测自己在检查点抛
    `Cancelled` 正常 unwind —— 数据层与缓存都能干净收尾。

    ⚠️ **生效边界**：检查点只有两处 —— 数据加载阶段的每批进度回调，
    以及策略自己循环里的 `base.checkpoint()`。没写 checkpoint 的策略，
    在它自己的计算循环里停不住（详见 base.RunControl 的 docstring）。
    """
    if _BT_CTRL is not None:
        _BT_CTRL.request_cancel()
    if _RECO_CTRL is not None:
        _RECO_CTRL.request_cancel()
    running = (_BT_CTRL is not None) or (_RECO_CTRL is not None)
    return {"ok": True, "requested": running,
            "message": "已请求停止：任务会在下一个检查点退出" if running
                       else "当前没有正在运行的任务"}


def _bt_state_locked() -> dict:
    """`_BT_TASK` 的深拷贝快照。**调用方必须已持有 `_BT_LOCK`。**

    拆出来的原因同 `_reco_state_locked`：`threading.Lock` 不可重入，
    持锁期间调用会再加锁的 `task_state()` 会永久死锁；而这把锁同时守着
    `task_state` / `task_result`，锁死之后**进度轮询与取结果会一起超时**。
    """
    snap = json.loads(json.dumps(_BT_TASK))
    if snap.get("started_at") and snap.get("state") == "running":
        try:
            t0 = dt.datetime.strptime(snap["started_at"], "%Y-%m-%d %H:%M:%S")
            snap["elapsed"] = int((dt.datetime.now() - t0).total_seconds())
        except Exception:
            pass
    return snap


def task_state() -> dict:
    """当前任务状态（供轮询）：深拷贝，不暴露内部可变对象。

    `elapsed` 在**运行中也要有值** —— 只在结束时写的话，进度条旁边的时间会一直
    显示 0s，用户以为卡住了。这里按 `started_at` 实时算。

    `paused` 从控制器读（而不是存进 _BT_TASK）：暂停是**控制句柄的状态**，
    存在两处就会出现「任务说没暂停但实际卡住」的不一致。
    """
    with _BT_LOCK:
        snap = _bt_state_locked()
    ctrl = _BT_CTRL
    snap["paused"] = bool(ctrl.paused) if ctrl is not None else False
    return snap


def task_result() -> dict | None:
    """最近一次**已完成**回测的完整结果（没有则 None）。"""
    return _BT_RESULT


def start_task(strategy_id: str, params: dict | None, codes: list[str],
               start: str | None, end: str | None,
               initial_capital: float = 100000.0, commission: float = 0.0003,
               stamp_duty: float = 0.001, slippage: float = 0.0005,
               min_commission: float = 5.0, lot_size: int = 100,
               benchmark: str | None = None, window: int | None = None,
               universe_mode: str = "interval_data",
               ruin_threshold=None,
               position_cap: float | None = None,
               limit_open_policy: str = POLICY_KEEP,
               abnormal_filter: tuple | list | None = None,
               max_buy_price: float | None = None,
               buy_mode: str = stats.BUY_MODE_OPEN,
               sell_mode: str = stats.SELL_MODE_OPEN,
               sell_exit_mode: str = stats.SELL_EXIT_OFF,
               take_profit_enabled: bool = True,
               stop_loss_enabled: bool = True,
               take_profit_pct: float = 0.10,
               stop_loss_pct: float = 0.10,
               stopped_out_cooldown: bool = False,
               codes_resolver=None) -> dict:
    """启动一次后台回测并**立即返回**；已有任务在跑时返回 ok=false（不排队）。

    `codes_resolver`：可选的「股票池解析函数」。给了它就在**后台线程**里调用
    并解析出最终 codes —— 全市场冷缓存解析可能要扫几千只，放在启动请求里同步做
    会让前端 `/backtest/start` 先超时（用户看到的「无法启动：操作超时」就是它）。

    并发上限为 1：两个全市场回测并行会把 CPU 与 SQLite 读盘打满，反而比串行更慢，
    且用户界面一次也只看不了两个结果。
    """
    global _BT_RESULT
    with _BT_LOCK:
        if _BT_TASK["state"] == "running":
            # ⚠️ 必须用 `_bt_state_locked()`，不能用 task_state()——后者会再去加
            # 同一把不可重入的锁，导致本线程（连带所有轮询）永久死锁。
            # 并发上限是 1（两个全市场并行会把 CPU 与读盘打满，反而更慢）。
            # 这里**必须**给出出路：全市场一次实测约 13 分钟，只让用户干等没有意义。
            # 「停止」是真存在的（POST /backtest/cancel），不再指向一个不存在的按钮。
            return {"ok": False, "error": "已有回测在运行。可点「停止」中断它后重跑，"
                                          "或等它跑完（回测期间只能同时跑一个）",
                    "state": _bt_state_locked()}
        _BT_RESULT = None
        try:
            name = base.REGISTRY[strategy_id].name
        except Exception:
            name = strategy_id
        _BT_TASK.update({
            "state": "running", "phase": "loading", "done": 0,
            "total": len(codes or []), "strategy_id": strategy_id,
            "strategy_name": name, "codes_count": len(codes or []),
            "started_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None, "elapsed": 0.0, "error": None,
            # 阶段化进度复位（口径见 core/progress.py）
            "stage": "pool", "stage_label": "准备股票池",
            "stage_index": 1, "stage_count": len(BT_STAGES),
            "stage_done": 0, "stage_total": 0, "percent": 0.0,
        })

    # 阶段化进度：把「现在在做什么」+「总体百分比」写进任务状态。
    # ⚠️ 口径见 core/progress.py：percent **单调不减**，且只有任务真正结束
    #    才到 100%（以前 done/total 的分母换过三次基准 → 比例尺被重设、
    #    值被钳回，就是用户看到的「进度条跳动」）。
    def _write_stage(state: dict):
        with _BT_LOCK:
            _BT_TASK.update(state)
            _BT_TASK["phase"] = ("loading" if state.get("stage") in ("pool", "prepare", "price", "abnormal")
                                 else "running")
            _legacy_done(_BT_TASK, state)

    _prog = StageProgress(BT_STAGES, emit=_write_stage)

    def _work():
        global _BT_CTRL
        nonlocal codes
        scope_extra: dict = {}
        t0 = time.time()
        # 装控制器：装上之后 base.checkpoint() 才不是 no-op，
        # 暂停/停止标志也需要一个跨请求可见的落脚点。
        _BT_CTRL = base.RunControl()
        base.install_control(_BT_CTRL)
        try:
            if codes_resolver is not None:
                # 解析股票池（全市场冷缓存可能要扫几千只）放到后台，别卡启动响应
                try:
                    # resolver 可返回 (codes, detail)：detail 是范围明细
                    #（每项剔除只数、判定基准日），要写进报告 scope
                    codes, scope_extra = _resolve_pool(codes_resolver)
                except Exception as exc:
                    with _BT_LOCK:
                        _BT_TASK.update(state="error", phase="done",
                                        finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                        elapsed=round(time.time() - t0, 1),
                                        error=f"{type(exc).__name__}: {exc}")
                    return
                if not codes:
                    with _BT_LOCK:
                        _BT_TASK.update(state="error", phase="done",
                                        finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                        elapsed=round(time.time() - t0, 1),
                                        error="股票池为空，请先选择回测范围")
                    return
                with _BT_LOCK:
                    _BT_TASK["total"] = len(codes)
                    _BT_TASK["codes_count"] = len(codes)
            try:
                # ⚠️ 全关键字传参：run_backtest 的位置参数已超过 10 个，
                #   插一个参数就可能整体错位（类型对得上、值不对，最难查）。
                out = run_backtest(strategy_id, params, codes, start, end,
                                   initial_capital=initial_capital,
                                   commission=commission, stamp_duty=stamp_duty,
                                   slippage=slippage, min_commission=min_commission,
                                   lot_size=lot_size, benchmark=benchmark,
                                   window=window, universe_mode=universe_mode,
                                   ruin_threshold=ruin_threshold,
                                   position_cap=position_cap,
                                   limit_open_policy=limit_open_policy,
                                   abnormal_filter=abnormal_filter,
                                   max_buy_price=max_buy_price,
                                   buy_mode=buy_mode,
                                   sell_mode=sell_mode,
                                   sell_exit_mode=sell_exit_mode,
                                   take_profit_enabled=take_profit_enabled,
                                   stop_loss_enabled=stop_loss_enabled,
                                   take_profit_pct=take_profit_pct,
                                   stop_loss_pct=stop_loss_pct,
                                   stopped_out_cooldown=stopped_out_cooldown,
                                   scope_extra=scope_extra,
                                   progress=_prog)
            except base.Cancelled:
                # 用户主动停止：**不是错误**。用 paused/cancelled 状态，
                # 界面上按中性提示显示，绝不弹红色报错或堆栈。
                with _BT_LOCK:
                    _BT_TASK.update(state="cancelled", phase="done",
                                    finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    elapsed=round(time.time() - t0, 1),
                                    error="已被用户停止（已完成部分不保留结果）")
                return
            global _BT_RESULT
            _BT_RESULT = out
            try:
                from strategies import report as _report
                saved = _report.save_report(out)
                out["report"] = {"saved": bool(saved.get("ok")),
                                 "path": saved.get("path"),
                                 "error": saved.get("error")}
            except Exception as exc:
                out["report"] = {"saved": False, "path": None, "error": str(exc)}
            with _BT_LOCK:
                _BT_TASK.update(state="ready", phase="done", done=_BT_TASK["total"],
                                percent=100.0, stage="stats", stage_label="完成",
                                finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                elapsed=round(time.time() - t0, 1), error=None)
        except Exception as exc:                # noqa: BLE001 - 后台线程要把错误带出去
            with _BT_LOCK:
                _BT_TASK.update(state="error", phase="done",
                                finished_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                elapsed=round(time.time() - t0, 1),
                                error=f"{type(exc).__name__}: {exc}")
        finally:
            # 必须卸掉：否则这次任务的控制器会留给下一次无关的调用去用，
            # 而 base.RUN_CONTROL 是**模块级**的（见 base 的说明）。
            base.install_control(None)
            _BT_CTRL = None

    threading.Thread(target=_work, name="backtest-task", daemon=True).start()
    return {"ok": True, "state": task_state()}
