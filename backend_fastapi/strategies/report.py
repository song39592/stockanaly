# -*- coding: utf-8 -*-
"""策略回测报告：回测跑完自动落盘，供后续分析。

原先回测结果只活在一次 HTTP 响应里，关掉页面就没了；想比较「上周的 scr90 和
这周的 macd 谁强」只能重跑一遍再拿眼睛比。本模块把每次回测写成一份 JSON 落在
数据盘，并在 index.json 里维护索引，于是后续分析有三种用法：

    1) 横向对比：所有报告的摘要都在 index.json 里，一眼筛出关心的
    2) 单次深挖：某份报告的 metrics / per_stock / 净值序列都在
    3) 批量统计：目录下所有 json 都能直接喂给 pandas / Excel

## 落盘位置与保留策略

    <data>/backtests/backtest-<策略>-<YYYYmmdd-HHMMSS>.json   完整报告
    <data>/backtests/index.json                              索引（每份一行摘要）

刻意**不放 logs/ 也不放 cache/**：
  - logs/   语义是日志，定时任务会清 *.log.* 与 dump-*.zip（cleanup._clean_dumps）；
  - cache/  清理策略是「全部可清」（定义上可重建）—— 报告丢了就没了。
所以单开 backtests/，**不参与任何自动清理**（报告是要长期留存的资产）。

## 报告里有什么（策略 + 覆盖范围这两块是必须的）

- strategy：策略 id / 名称 / **完整参数**（参数变了就不是同一次实验，事后无法
  从指标反推，所以必须原样记下）
- scope：**覆盖范围** —— 请求标的数 / 实际参与标的数 / 区间 / 交易日数 /
  初始资金 / 佣金 / 基准，外加「谁被跳过、为什么」
- metrics：收益、夏普、最大回撤等（stats.compute 的原始输出）
- limit_open：「涨停开盘应对」三档的命中统计（撤单拦掉几笔、涉及多少目标权重）
  —— **必须落盘**：事后只看到收益数字，看不出这一档拦掉了什么，
  就没法回答「这个条件值多少钱」（口径见 core/limit_price.py）
- per_stock：逐票汇总（全市场 5000+ 只会让文件大到不可读，故**只留前 500**，
  并在 per_stock_truncated 里如实标注截掉多少）
- data_errors：取数 / 基准异常
- env：Python 版本 + 数据目录，便于日后复现

**逐笔交易明细**（trades）：每笔含 code / name / 买卖日期 / 买卖价 / 收益率 /
股数 / 盈亏 / 归因（reason + meta）/ 可行性（feasible + blocked_by）。
字段口径见 `stats` 模块 docstring。超过 MAX_TRADES（2 万笔）会截断并用
`trades_truncated` 如实标注 —— 全市场高频策略能到十几万笔，全量落盘会让报告膨胀到不可读。

**warnings**（schema 2 新增）：幸存者偏差声明、成本/基准降级原因。
**必须落盘** —— 报告常被单独翻出来看，脱离页面后没人记得当时跑在什么样本上。

## 写盘失败绝不影响回测结果

报告是「附加产物」，写盘失败（磁盘满、权限、无空间）**只记日志**，绝不能把一次
跑成功的回测变成 500 —— 那是净损失。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import sys
from typing import Any

import config
import logutil

logger = logutil.logger

SCHEMA = "backtest-report/12"       # 2：组合权重口径 + 成本分层 + 新指标组；3：买入时异动过滤留痕；4：买入价上限留痕；5：破产标记修正（bankrupt 无条件）+ 逐笔归因改按信号日；6：显式资金+股数口径（per_stock/trades 字段语义与数值口径全变）；7：卖出止盈止损四档/双阈值/cooldown 占位/命中统计；8：止盈/止损独立启用开关与启用侧标记；9：强平成交价来源（触发价 vs sell_mode）；10：涨跌停幅度口径（point-in-time ST）；11：成交层 ST 动态拦截留痕；12：ST 动态剔除改为策略层前置过滤，st_dynamic 字段语义改为 prefiltered_candidates/codes
# ⚠️ 报告 schema 与 `metrics.schema_version` 是**两条独立的轴**，别混：
#   · `metrics.schema_version` = **绩效数字的计算口径**（equity_model / 成交价模型）。
#     改了它 → 净值/夏普/回撤的数值变 → 旧报告的绩效数字不可与新报告对比，必须 bump。
#   · `SCHEMA`（本常量）= **报告文件的字段集合与字段语义**。
#     改了它 → 报告里多了字段、或某字段的含义变了 → 落盘结构变了，bump 它。
# ⚠️ **本次（/5→/6）两条轴都动了**：
#   · `metrics.schema_version`：默认档 3/4 → **5**（显式资金+股数口径 → 净值逐位改变）。
#   · `SCHEMA`：`per_stock` 的 `buy_notional` / `total_return` 与 `trades` 的
#     `shares` / `buy_price` / `sell_price` **语义与数值口径全变**（股数口径、
#     成交价为开盘价）→ 跨版本读这些字段不能沿用旧解释。
#   → 旧报告（v3/v4 权重口径）与新报告**不可直接对比**。
#
# ⚠️ /6 → /7 → /8 → /9 → /10 **只动字段集合与标记，不动 off 档净值之外的口径**：
#   · /7 新增 scope.sell_exit_mode / take_profit_pct / stop_loss_pct /
#     stopped_out_cooldown 与 sell_exit 命中统计块；
#   · /8 新增 scope.sell_exit_sides / take_profit_enabled / stop_loss_enabled
#     与 sell_exit 的同名标记 + active；关闭侧阈值即使非法也不参与校验；
#   · /9 新增 scope.sell_exit_fill_price_source 与 sell_exit.fill_price_source
#     （trigger = 强平按**触发价**成交；sell_mode = 按 sell_mode 成交）；
#     ⚠️ on 档的**成交价口径变了**（不再按 sell_mode 的开盘/收盘价）→ 它的
#     `metrics.schema_version` 已换新编号，旧 on 档报告不可直接对比；
#   · /10 新增 scope.limit_st_aware / limit_st_rule_date 与
#     metrics.limit_st_aware：涨跌停幅度按 **point-in-time ST**（主板风险警示股
#     2026-07-06 新规前 ±5%）→ 一字板判定变了 → **全部执行模型换新编号**
#     （旧号 + 100），旧报告与新报告**不可直接对比**；
#   · `metrics.schema_version` 的 off 档现为 105-108；**旧报告（SCHEMA /6 且没有
#     sell_exit_mode 字段）等价于 off（5-8）**，只能与同为旧口径的报告对比；
#   · 非 off 档按「档位 × 启用侧」登记独立版本，两侧都关也不强平但仍独立标版本。
INDEX_NAME = "index.json"
MAX_PER_STOCK = 500          # 逐票汇总：降序头部 N + 尾部 N 各取 N 条（**双向**）
MAX_TRADES = 20000           # 逐笔明细最多记多少笔（超出截断并标注 trades_truncated）
INDEX_MAX_ENTRIES = 500      # 索引最多留多少条（超出丢弃最旧的摘要行）


def _unique_path(directory, stem: str, suffix: str = ".json"):
    """在 `directory` 下找一个**还没被占用**的 `<stem><suffix>`。

    ⚠️ 为什么要这一步：文件名原本只带**秒级**时间戳，而同一策略连跑两次回测
    完全可能落在同一秒里（短区间回测只要几秒）—— 实测就是这么丢了
    一份报告：index.json 里有 3 条记录，目录里只剩 2 个文件，先写的那份
    被后写的**静默覆盖**了。所以这里显式去重，宁可多一个后缀也不丢数据。
    """
    candidate = directory / (stem + suffix)
    if not candidate.exists():
        return candidate
    for n in range(2, 1000):
        candidate = directory / ("%s-%d%s" % (stem, n, suffix))
        if not candidate.exists():
            return candidate
    # 理论上到不了这里（999 个同名文件）；仍兜底，避免 raise 把回测带崩
    return directory / ("%s-%d%s" % (stem, dt.datetime.now().strftime("%H%M%S%f"), suffix))


def _safe_name(text: Any) -> str:
    """把策略 id 里的路径分隔符换掉，别让文件名被带歪。"""
    out = "".join(c if (c.isalnum() or c in "-_") else "_" for c in str(text))
    return out[:40] or "na"


def _num(value: Any):
    """指标可能是 None / 非数，统一成可 JSON 化的数字或 None。

    ⚠️ NaN / ±Inf 必须收敛成 None：`round(float('nan'), 6)` 仍是 NaN，会被
    `json.dumps` 写成字面量 `NaN`（Python 允许），但 FastAPI 的 JSONResponse
    用 `allow_nan=False`，读回来序列化时直接抛 ValueError → 整个接口 500。
    历史 MACD 报告的 annual_return 就是这么把「历史结果」页弄坏的。
    """
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return round(out, 6)


def _json_safe(obj: Any):
    """递归把 NaN / ±Inf 换成 None（出口消毒，兼容已落盘的坏数据）。"""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


def _summarize(report: dict) -> dict:
    """从完整报告挑出**索引行**：只留横向对比时用得上的字段。"""
    strat = report.get("strategy") or {}
    scope = report.get("scope") or {}
    metrics = report.get("metrics") or {}
    # 旧报告（SCHEMA /7 及更早）没有独立开关字段：非 off 档按「两侧都启用」
    # 解释，off 档按「两侧都未启用」解释 —— 与当时引擎的实际行为一致。
    _sell_mode = str(scope.get("sell_exit_mode") or "off")
    _legacy_side = _sell_mode != "off"
    _tp_on = scope.get("take_profit_enabled")
    _sl_on = scope.get("stop_loss_enabled")
    _tp_on = _legacy_side if _tp_on is None else bool(_tp_on)
    _sl_on = _legacy_side if _sl_on is None else bool(_sl_on)
    return {
        "file": report.get("file"),
        "generated_at": report.get("generated_at"),
        "strategy_id": strat.get("id"),
        "strategy_name": strat.get("name"),
        "params": strat.get("params") or {},
        # 策略算法版本：同一策略改了逻辑/默认值，靠这个字段区分两份报告
        # （口径版本与指纹在下面的 exclusion 里，随范围口径一起落盘）
        "strategy_version": strat.get("version"),
        "start": scope.get("start"),
        "end": scope.get("end"),
        "trading_days": scope.get("trading_days"),
        "codes_count": scope.get("codes_count"),
        "requested": scope.get("requested"),
        "initial_capital": scope.get("initial_capital"),
        "commission": scope.get("commission"),
        "stamp_duty": scope.get("stamp_duty"),
        "slippage": scope.get("slippage"),
        "min_commission": scope.get("min_commission"),
        "benchmark": scope.get("benchmark"),
        "universe_mode": scope.get("universe_mode"),
        "equity_model": scope.get("equity_model"),
        # ---- 「涨停开盘应对」（三档，全局生效）----
        # 档位必须进索引：横向比两份报告的收益差时，得先确认**是不是同一档**
        # （否则差异里混着这个条件的功劳）。撤单笔数一并带上，好定位差异来源。
        "limit_open_policy": scope.get("limit_open_policy"),
        "limit_open_canceled_builds": _num(
            (report.get("limit_open") or {}).get("canceled_builds")),
        # ---- 买入时异动过滤（schema/3）----
        # 开关与命中笔数必须进索引：两份报告收益不同，先看是不是同一套过滤口径。
        "abnormal_filter": scope.get("abnormal_filter") or [],
        "abnormal_skipped_builds": _num(
            (report.get("abnormal") or {}).get("skipped_builds")),
        "abnormal_undecidable_passed": _num(
            (report.get("abnormal") or {}).get("undecidable_passed")),
        # ---- 买入价上限（schema/4）----
        # 与异动过滤同理：两份报告收益不同，先看是不是同一个价格上限。
        "max_buy_price": scope.get("max_buy_price"),
        "price_skipped_builds": _num(
            (report.get("max_buy_price") or {}).get("skipped_builds")),
        "price_undecidable_passed": _num(
            (report.get("max_buy_price") or {}).get("undecidable_passed")),
        # ---- 当日视角 ST 动态剔除（schema/11）----
        # 启用与否必须进索引：两份报告收益不同，先看是不是同一套 ST 口径。
        "st_dynamic": bool((report.get("st_dynamic") or {}).get("enabled")),
        "st_skipped_builds": _num(
            (report.get("st_dynamic") or {}).get("skipped_builds")),
        # ---- 卖出止盈止损（schema/7 新增，/8 补独立开关）----
        # 旧报告没有 sell_exit_mode → 等价于 off；没有侧开关则按当时行为补齐。
        "sell_exit_mode": _sell_mode,
        "sell_exit_sides": scope.get("sell_exit_sides")
                           or ("none" if _sell_mode == "off" else "both"),
        # 强平成交价来源：旧报告没有该字段 → 按当时口径解释
        # （off=无强平；非 off 的 on 档旧版是 sell_mode，其余也是 sell_mode）。
        "sell_exit_fill_price_source": scope.get("sell_exit_fill_price_source")
                                       or ("none" if _sell_mode == "off" else "sell_mode"),
        # 涨跌停幅度口径：旧报告无此字段 = 旧口径（一律按板块幅度，不认历史 ST 5%）
        "limit_st_aware": bool(scope.get("limit_st_aware", False)),
        "limit_st_rule_date": scope.get("limit_st_rule_date"),
        "take_profit_enabled": _tp_on,
        "stop_loss_enabled": _sl_on,
        "take_profit_pct": _num(scope.get("take_profit_pct")),
        "stop_loss_pct": _num(scope.get("stop_loss_pct")),
        "stopped_out_cooldown": bool(scope.get("stopped_out_cooldown")),
        "sell_exit_sold": _num(
            ((report.get("sell_exit") or {}).get("hits") or {}).get("sold")),
        # ---- 范围口径（剔除明细 + 判定基准日）----
        # 不落这一组，报告就无法自证「这次到底剔了什么」——两份报告看起来
        # 同策略同区间，池子却不同，只能靠猜。
        "exclude": scope.get("exclude") or [],
        "exclusion": scope.get("exclusion") or {},
        # ---- 横向对比指标（schema_version=3；旧 v2 报告不可直接对比）----
        "total_return": _num(metrics.get("total_return")),
        "annual_return": _num(metrics.get("annual_return")),
        "max_drawdown": _num(metrics.get("max_drawdown")),
        "sharpe": _num(metrics.get("sharpe")),
        # ⚠️ 旧版这个字段叫 win_rate，值其实是**日胜率**，被当成交易胜率读了很久。
        #    现在拆成两个，索引里只放「该看的那几个」。
        "win_rate_daily": _num(metrics.get("win_rate_daily")),
        "win_rate_trade": _num(metrics.get("win_rate_trade")),
        "profit_factor": _num(metrics.get("profit_factor")),
        "expectancy_pct": _num(metrics.get("expectancy_pct")),
        # 资金利用率与「每单位动用资金收益」：**横向比策略用后者**
        # （不同策略的总仓位不同，只比 total_return 等于在比谁更满仓）
        "capital_utilization": _num(metrics.get("capital_utilization")),
        "return_per_utilized_capital": _num(metrics.get("return_per_utilized_capital")),
        "turnover_annual": _num(metrics.get("turnover_annual")),
        "avg_positions": _num(metrics.get("avg_positions")),
        "num_trades": _num(metrics.get("num_trades_eff")),
        # ---- 爆仓标记（schema/5 新增）----
        # ⚠️ 必须进索引：横向对比时，爆仓报告的 total_return 是**负数以上**的怪值
        #   （实测 -797523%），光看收益数字根本看不出「这数字不能用」。
        #   索引是筛选入口 —— 这里标出来，读者一眼就知道哪几份要剔出绩效表。
        #   bankrupt_truncated 区分「因阈值冻结（后续不可实现）」与「未启用截断、
        #   净值继续算下去」——两者的绩效数字**都不可引用**，但成因不同。
        "bankrupt": metrics.get("bankrupt"),
        "bankrupt_truncated": metrics.get("bankrupt_truncated"),
        "bankrupt_day": metrics.get("bankrupt_day"),
        "schema_version": metrics.get("schema_version"),
        # ---- 现金约束（schema/6 新增）----
        # ⚠️ 要进索引：现金约束会**削减建仓** → 仓位低于策略设定，
        #   而光看收益数字看不出「是策略选股差」还是「钱不够只能买一半」。
        "cash_capped_buys": metrics.get("cash_capped_buys"),
        "cash_capped_shares": metrics.get("cash_capped_shares"),
        "cash_blocked_buys": metrics.get("cash_blocked_buys"),
    }


def _write_index(entry: dict) -> None:
    """把一行摘要并进 index.json（不存在则新建）。读-改-写，故整体 try。"""
    path = config.REPORTS_DIR / INDEX_NAME
    data = {"schema": "backtest-index/1", "reports": []}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("reports"), list):
                data = loaded
        except Exception:                # 索引坏了就重建，不让它挡住写报告
            logger.warning("backtest index 读取失败，将重建：%s", path)
    data["reports"].append(entry)
    data["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if len(data["reports"]) > INDEX_MAX_ENTRIES:
        data["reports"] = data["reports"][-INDEX_MAX_ENTRIES:]   # 0 即最旧
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))      # 原子替换：中途被杀不会留下半个索引


def build_report(payload: dict) -> dict:
    """从 `run_backtest` 的返回组装报告内容（纯函数，不碰磁盘，便于测试）。"""
    strat = payload.get("strategy") or {}
    scope = dict(payload.get("scope") or {})
    dates = payload.get("dates") or []
    metrics = payload.get("metrics") or {}
    errors = payload.get("data_errors") or []

    # 覆盖范围补三样原文没有的：实际交易日数、真正起止日、跳过的标的
    scope["trading_days"] = len(dates)
    scope["date_from"] = dates[0] if dates else None
    scope["date_to"] = dates[-1] if dates else None
    # ⚠️ `run_backtest` 的 scope.start/end 是**请求值**：不指定区间时它们是空，
    # 而实际跑的是「全部可用数据」。若照抄进报告，分析者会看到「区间为空」而
    # 不知道实际跑了 5 年。故保留请求值、另给实际值，并把 start/end 对齐到实际
    # 区间（否则报告里两个字段自相矛盾）。
    scope["requested_start"] = scope.get("start")
    scope["requested_end"] = scope.get("end")
    if not scope.get("start"):
        scope["start"] = scope["date_from"]
    if not scope.get("end"):
        scope["end"] = scope["date_to"]
    scope["range_is_effective"] = bool(scope.get("requested_start")) is False
    scope["skipped_count"] = len(errors)
    scope["skipped"] = list(errors[:50])
    scope["coverage_ratio"] = (
        round(scope.get("codes_count", 0) / scope["requested"], 4)
        if scope.get("requested") else None
    )

    per_stock = list(payload.get("per_stock") or [])
    # ⚠️ **不要再按 MAX_PER_STOCK 单向切一刀**：`run_backtest` 已经做过**双向**截断
    # （收益降序头部 N + 尾部 N），这里若再截前 500 条，正好把「尾部亏损端」切掉，
    # 白改。截断元信息由 backtest 写在 scope.per_stock_truncated 里，直接沿用。
    trunc_meta = dict(scope.get("per_stock_truncated") or {})
    per_stock_total = int(trunc_meta.get("total") or len(per_stock))

    # 逐笔交易明细：全市场一次回测动辄数千~上万笔，全量写进去报告可达数十 MB。
    # 与 per_stock 同策略：**超量就截断并如实标注**，让分析者知道「还有 N 笔没落盘」
    # （而不是误以为这就是全部）。要看全量得重跑并提高上限。
    #
    # ⚠️ 取值顺序：**优先单槽里的全量**（last_trades），payload 里的 trades 是
    # **响应内联版**（已按页面上限截断、且按买入日期倒序）—— 拿它落盘会让报告
    # 平白少一大截明细。last_trades 取不到（回测在别的进程跑）才退回 payload。
    all_trades = []
    try:
        from strategies.core import backtest as _bt
        all_trades = list(_bt.last_trades() or [])
    except Exception:                # noqa: BLE001 - 取不到就当没有明细
        all_trades = []
    if not all_trades:
        all_trades = list(payload.get("trades") or [])
    trades_kept = all_trades[:MAX_TRADES]
    # 总笔数优先用回测给出的**真实值**：payload 里的 trades 可能已按页面上限截断，
    # 按 len(all_trades) 重算会把「截了 14 万笔」误报成「没截」。
    # 被截掉的笔数 = 总笔数 - 实际落盘笔数（两种取数路径下都成立）。
    payload_total = payload.get("trades_total")
    trades_total = int(payload_total) if payload_total is not None else len(all_trades)
    trades_dropped = max(0, trades_total - len(trades_kept))

    return {
        "schema": SCHEMA,
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "strategy": {
            "id": strat.get("id"),
            "name": strat.get("name"),
            # 参数必须原样全记：参数变了就不是同一次实验，事后无法从指标反推
            "params": strat.get("params") or {},
            # 策略算法版本：同一策略改了逻辑，两份报告靠这个字段区分
            "version": strat.get("version"),
        },
        "scope": scope,
        "metrics": metrics,
        # 「涨停开盘应对」的命中统计（口径见 core/limit_price.py）：
        # 撤单拦掉了几笔、涉及多少目标权重。**必须落盘** —— 事后翻报告时
        # 只看到收益数字，看不出这一档到底拦掉了什么，就没法回答「这个条件值多少钱」。
        "limit_open": payload.get("limit_open") or {},
        # 买入时异动过滤（schema/3 新增）：拦下几笔、判不出来放行几次、
        # 规则生效日是哪天。与「一字板买不进 / 涨停开盘撤单」分开归因。
        "abnormal": payload.get("abnormal") or {},
        # 买入价上限（schema/4 新增）：与异动过滤分开归因，答案同样是
        # 「这个上限拦掉了几笔、值多少目标权重」。
        "max_buy_price": payload.get("max_buy_price") or {},
        # 当日视角 ST 动态剔除（schema/11 新增）：是否启用、拦下几笔建仓、
        # 涉及多少目标权重。与范围层「基准日 ST 整票剔除」叠加成完整动态语义。
        "st_dynamic": payload.get("st_dynamic") or {},
        # 卖出止盈止损（schema/7 新增，/8 补启用侧标记）：档位/阈值/开关/
        # cooldown 占位 + 命中统计。旧报告无此块 = off；非 off 档的绩效数字
        # 与 off 档不可直接对比。
        "sell_exit": payload.get("sell_exit") or {},
        # 净值序列：留着才能画图 / 算自定义指标，5000 只票的 equity 也就几万个点
        "dates": dates,
        "equity": payload.get("equity"),
        "equity_benchmark": payload.get("equity_benchmark"),
        "per_stock": per_stock,
        "per_stock_total": per_stock_total,
        "per_stock_truncated": trunc_meta or {"truncated": False,
                                              "total": len(per_stock)},
        # 幸存者偏差声明与降级原因（来自 scope.warnings）——**必须落盘**：
        # 报告会被单独翻出来看，脱离页面后没人会记得当时跑在什么样本上。
        "warnings": list(scope.get("warnings") or []),
        # 逐笔「一买一卖」明细。字段口径（stats 模块 docstring 有完整版）：
        #   buy_price/sell_price 原始收盘（未复权，便于核对）
        #   ret / pnl             权重口径（Δw × 组合净值），**与 equity 同一套成本公式**
        #   shares                按整手约束折算的股数，仅供可行性参考，**不影响净值**
        #   feasible/blocked_by   整手/涨跌停/停牌的可行性判定（**不改净值**）
        "trades": trades_kept,
        "trades_total": trades_total,
        "trades_truncated": trades_dropped,
        "data_errors": list(errors[:50]),
        "env": {"python": "%d.%d.%d" % sys.version_info[:3],
                "data_dir": str(config.DATA_DIR)},
    }


def save_report(payload: dict) -> dict:
    """把 `run_backtest` 的返回写成一份报告。**任何失败都不抛**。

    返回 `{"ok": bool, "path": str|None, "entry": {...}}`：成功时 path 是报告
    绝对路径（前端可展示，方便用户直接去打开），失败时 ok=False / path=None，
    **回测结果本身照常返回** —— 报告是附加产物，写不进去不该让整次回测变成 500。
    """
    try:
        report = build_report(payload)
        config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        stem = "backtest-%s-%s" % (
            _safe_name(report["strategy"]["id"]),
            dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
        path = _unique_path(config.REPORTS_DIR, stem)
        report["file"] = path.name
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        entry = _summarize(report)
        try:
            _write_index(entry)
        except Exception as exc:           # 索引失败不影响报告本身已落盘
            logger.warning("回测报告索引写入失败（报告已保存）：%s", exc)
        logger.info("回测报告已保存：%s", path)
        return {"ok": True, "path": str(path), "entry": entry}
    except Exception as exc:               # noqa: BLE001 - 附加产物，失败只记日志
        logger.warning("回测报告保存失败（不影响回测结果）：%s", exc)
        return {"ok": False, "path": None, "entry": None, "error": str(exc)}


def list_reports(limit: int = 50) -> dict:
    """列出已保存的报告（读 index.json）；供前端「历史回测」用。"""
    try:
        path = config.REPORTS_DIR / INDEX_NAME
        if not path.exists():
            return {"ok": True, "reports": [], "dir": str(config.REPORTS_DIR)}
        data = json.loads(path.read_text(encoding="utf-8"))
        # 过滤掉「索引里有、磁盘上文件已不在」的幽灵行（历史 _unique_path 丢过文件，
        # 或用户手动删了 json 没走删除接口）——否则点开必然「报告不存在」。
        reports = [r for r in (data.get("reports") or [])
                   if isinstance(r, dict)
                   and (config.REPORTS_DIR / str(r.get("file") or "")).is_file()]
        return _json_safe({"ok": True, "reports": reports[-int(limit or 50):][::-1],
                           "dir": str(config.REPORTS_DIR), "total": len(reports)})
    except Exception as exc:               # noqa: BLE001
        return {"ok": False, "reports": [], "error": str(exc)}


def load_report(name: str) -> dict:
    """按文件名读一份已保存报告全文；供前端「历史结果」重放渲染。

    返回的报告结构与 `run_backtest` 的返回一致（dates / equity / metrics /
    per_stock / scope 都在），前端可直接复用回测结果的渲染逻辑。
    """
    try:
        raw = str(name or "").strip()
        # 只允许纯文件名：挡掉 ../ 之类的目录穿越
        if not raw or raw != os.path.basename(raw) or not raw.lower().endswith(".json"):
            return {"ok": False, "error": "非法报告文件名"}
        path = config.REPORTS_DIR / raw
        if not path.is_file():
            return {"ok": False, "error": "报告不存在"}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"ok": False, "error": "报告格式错误"}
        data["ok"] = True
        return _json_safe(data)          # 旧报告 metrics 里可能存着 NaN
    except Exception as exc:               # noqa: BLE001 - 读失败不拖垮接口
        return {"ok": False, "error": str(exc)}


def delete_report(name: str) -> dict:
    """删除一份已保存报告，并同步把它的摘要行从 index.json 移除。

    文件与索引必须一起处理：只删文件会在索引里留下指向不存在文件的幽灵行；
    只删索引文件还在，磁盘不会释放。索引清理失败不回滚（文件已删是既定事实）。
    """
    try:
        raw = str(name or "").strip()
        if not raw or raw != os.path.basename(raw) or not raw.lower().endswith(".json"):
            return {"ok": False, "error": "非法报告文件名"}
        path = config.REPORTS_DIR / raw
        if not path.is_file():
            return {"ok": False, "error": "报告不存在"}
        path.unlink()
        index_path = config.REPORTS_DIR / INDEX_NAME
        if index_path.exists():
            try:
                data = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("reports"), list):
                    data["reports"] = [
                        r for r in data["reports"]
                        if not (isinstance(r, dict) and r.get("file") == raw)
                    ]
                    data["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    tmp = index_path.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
                    os.replace(str(tmp), str(index_path))
            except Exception:            # noqa: BLE001 - 索引清理失败不影响文件已删
                logger.warning("删除报告后清理索引失败：%s", raw)
        return {"ok": True, "file": raw}
    except Exception as exc:               # noqa: BLE001
        return {"ok": False, "error": str(exc)}