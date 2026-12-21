# -*- coding: utf-8 -*-
"""【策略包唯一数据入口】—— 策略/回测所需的行情只能从这里取。

约束：
  * 本文件是策略包内**唯一**允许 `import price_store` / 调网络 的地方。
  * 策略实现文件只能 `from .data import load_bars / list_universe_codes`，
    不得自行读库、读文件或调 akshare / 网络。
  * 每个策略自己决定拉哪些字段（fields），满足「各策略数据不同」。

K 线本身**不经本文件直连存储**，而是走 `kline_service.get_bars()`——全项目唯一的
「取数 + 周期合样」出口（与个股页 K 线、指标、筹码共用同一份实现）。
回测**固定日线**：`stats.py` 的年化与夏普按 **252 交易日/年**折算（见其中 `252.0`），
若换成周 / 月序列，这两个指标会静默算错；真要做周期回测，必须先改 stats 的年化口径，
并重新定义「T+1 成交」「持仓天数」等语义，故此处不开放 period。

load_bars 支持批量取数并按 fields 切片，且按 (code, start, end, adjust) **逐标的缓存**
底层全量 OHLCV；「回测预检」「策略拉数」「统计拉数」多次调用（即使字段不同、code 集合不同）
都只触发一次真实取数，不会重复读库/读文件。

默认后复权（hfq）口径（回测用，反映真实持仓盈亏）。技术指标展示用前复权，请勿混用。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time

import numpy as np
import pandas as pd
import requests

import kline_service
import price_store
from core import config as _config
from core import db as _core_db
from core.bars_schema import STANDARD_BAR_COLUMNS, adjust_price_scaled_columns

# 取数进度接收器（模块级「当前线程的接收器」，与 runcontrol.install_control 同一模式）。
from .progress import current_sink

# 只取异常类型（运行控制住在独立模块，避免数据层反向依赖契约层 base）
from .runcontrol import Cancelled, checkpoint

# 对外只暴露 OHLCV + 成交额：保持与原先（经 indicators.data.get_ohlcv）一致的列集合，
# 避免 turnover 等列混进策略的 DataFrame 改变既有行为。
# amount（成交额，元）是「价量类」策略的必需输入（如 JWZZ 成本线），故在列集合内；
# 它在复权口径下会被同步缩放（见 _fetch），与 close 同口径。
#
# ⚠️ 列集合与缩放规则的**单一来源**是 `core/bars_schema.py`（指标包也用它）——
# 历史上这里是手抄的一份，加列要改两处、漏一处就静默失真（策略与指标算出两个数，
# 两边都不报错）。现在改一处两处生效。
_BAR_COLUMNS = STANDARD_BAR_COLUMNS
_MIN_ROWS = 2          # 少于 2 根无法算信号 / 回测，视为数据不足


# (code, start, end, adjust) -> DataFrame | None
#   值 = 该口径下**已取到的列的并集**（None = 这只票在这个区间确实没有数据）。
#
# ⚠️ 键里**不含 fields**：同一只票在同一区间 + 同一复权口径下，
#    不该因为「要的列不同」而重复读盘。
#    实测（全市场 3936 只 × 725 交易日，2026-12-07）：
#    回测要读盘 4 轮，其中「预检取 close,open」与「策略自己取
#    close,volume,amount」读的是**同一批行**（同 code/区间/hfq），
#    却各读一次盘 → 白花 293 秒（占全流程 26%）。
#    现在按「列的并集」取一次即可命中，省掉一整轮读盘。
#
# ⚠️ 命中条件是「**所需列 ⊆ 已缓存列**」，不是「键相同」：
#    少一列就必须补读，否则会把缺列的表交给调用方 —— 那是静默的错数据。
_PER_CACHE: dict = {}


_IO_WORKERS = 6   # 并行读库线程数：SQLite WAL + 每线程独立连接，纯读安全


def load_bars(codes, start: str | None = None, end: str | None = None,
              fields: list[str] | None = None, adjust: str = "hfq",
              progress=None, full: bool = False) -> dict[str, pd.DataFrame]:
    """批量取数：返回 {code: DataFrame[fields]}（只含成功加载的标的）。

    参数：
      codes  单只字符串或列表，自动归一化、去空白。
      fields 需要的列，如 ["close"] / ["close","volume"]；None 取全部标准列。
             不存在的列会被忽略（标准列之外的列，如 turnover，取不到）。
      full   True = 取数时按**标准列全集**取（open/high/low/close/volume/amount），
             但返回给调用方的仍然只有 `fields` 指定的列。
             用途：回测「预检」阶段把策略随后要用的列一次取齐，
             策略自己取数时直接命中缓存 → 少一整轮读盘（实测省 293 秒）。
      start/end/adjust 与 indicators.data.get_ohlcv 一致。

    缓存：按 (code, start, end, adjust) 逐标的缓存**已取到的列的并集** ——
    「回测预检」「策略拉数」「统计拉数」多次调用（即使字段不同、code 集合不同）
    都只触发一次真实取数，不会重复读库/读文件。
    """
    if isinstance(codes, str):
        codes = [codes]
    codes = [str(c).strip() for c in codes if str(c).strip()]
    if not codes:
        return {}

    cols = [c for c in (fields or []) if c]
    # 交付列 = 请求列 ∩ 标准列（标准列之外的列取不到，历史行为一致）。
    want = [c for c in cols if c in _BAR_COLUMNS] if cols else list(_BAR_COLUMNS)
    # 取数列 = 交付列 ∪（full 时的标准列全集）。
    fetch_extra = list(_BAR_COLUMNS) if full else []
    out: dict[str, pd.DataFrame] = {}

    # ⚠️ 缓存值有**三种**含义，不能混：
    #   · DataFrame —— 取到的数据（列 = 该口径下已取到的列的并集）；
    #   · None      —— 这只票在这个区间**确实没有数据**（读到空）→ 不再重读；
    #   · _FAILED   —— **取数失败**（异常）→ **不缓存**，下次重试。
    # 把「失败」当成「没有数据」缓存住 = 这只票在本进程里**永久消失**
    # （一次偶发的 SQLite 锁 / 瞬时 IO 错误就能让一只票从回测池里静默消失，
    #  且没有任何报错）—— 宁可多读一次盘，也不能把「不知道」记成「没有」。
    _FAILED = object()

    def _fetch(code: str, fetch_cols: list[str]):
        try:
            # 统一的 K 线出口（回测固定日线，原因见模块 docstring）。
            # `fetch_cols` 一路下推进去 —— 以前这里恒读全部列再切两次，
            # 而调用方几乎都只要 close 1 列（实测多读 14 列、pandas 多建十几次
            # 分配，是 load_bars 比底层 list_bars 慢 4 倍的主因）。
            d = kline_service.get_bars(code, start=start, end=end, adjust=adjust,
                                       period="day", fields=fetch_cols or None)
            if d is None or d.empty:
                return None
            # 🔴 成交额按复权因子同步缩放，与 close 同口径。
            # `price_store.load_bars` 的复权只缩放 open/high/low/close（volume / amount 不动），
            # 于是「成交额 ÷ 成交量」得到的均价是未复权价，而 close 是复权价 ——
            # 除权除息日两者错位，(close-cost)/cost 会跳出**假信号**（策略据此买卖 → 真亏）。
            # 均价_adj = 均价_raw × factor（factor 由 price_store 随每根 bar 给出）。
            # raw 口径没有 factor 列 → 原样不动，本来就自洽。
            # 规则本体见 core/bars_schema.py（指标包共用同一份）。
            d = adjust_price_scaled_columns(d)
            keep = [c for c in _BAR_COLUMNS if c in d.columns]
            if keep and list(d.columns) != keep:
                d = d[keep]
            # ⚠️ **必须 intern**：全市场 5578 只 × 730 天，每个 Series 的索引里
            #    都是各自独立的 str 对象 —— 不共享就是 400 万个重复字符串（约 240MB），
            #    在可用内存只有 1.2GB 的机器上这是决定性的。intern 后全进程只保留
            #    ~2000 个交易日对象，全市场回测省下约 240MB。
            #    字符串不可变，intern 不改变任何行为（`str(d)[:10]` 的结果一样）。
            d.index = pd.Index([sys.intern(str(x)[:10]) for x in d.index])
            return d if len(d) >= _MIN_ROWS else None
        except Exception:                    # noqa: BLE001 - 单只失败不拖垮整批
            # ⚠️ 返回 _FAILED（**不是 None**）：None 的含义是「确实没有数据」。
            #    把失败混进 None → 这只票被永久缓存成「没数据」→ 静默丢票。
            return _FAILED

    # ---- 分流：命中缓存的直接用；未命中的按「已缓存列 ∪ 所需列」取一次 ----
    # ⚠️ 进度口径：**分母固定为本次请求的只数**（不是「未命中缓存的只数」）。
    #    旧实现用 missing 当分母 → 同一阶段里分母会变（缓存命中越多分母越小），
    #    前端又按分母重设 Maximum → 比例尺被重设、值被钳回 = 用户看到的「跳动」。
    #    现在分母恒为本次请求的只数，且**缓存命中也算已处理**（它们确实不用再读盘）。
    #
    # 进度回调来源：显式传入的 progress 优先；没有就用**本线程的取数接收器**
    # （见 core/progress.py）—— 策略在自己的函数体里调 load_bars 时不传 progress，
    # 那一轮取数此前完全隐形（实测 293 秒，占全流程 26%）。
    cb = progress if progress is not None else current_sink()
    total = len(codes)
    done = 0
    pending: list[tuple[str, list[str]]] = []
    empty: set[str] = set()

    for code in codes:
        key = (code, start, end, adjust)
        if key not in _PER_CACHE:
            pending.append((code, list(dict.fromkeys(want + fetch_extra))))
            continue
        cached = _PER_CACHE[key]
        if cached is None:
            empty.add(code)          # 这只票在这个区间确实没有数据（不再重读）
            continue
        have = list(cached.columns)
        if set(want).issubset(have):
            continue                 # 命中：零 I/O
        pending.append((code, list(dict.fromkeys(have + want + fetch_extra))))
    def _tick():
        nonlocal done
        done += 1
        if cb is not None:
            try:
                cb(done, total)
            except Cancelled:
                # ⚠️ **必须放行**：下面那个 `except Exception: pass` 本身是对的
                #   （进度回调不该让取数失败），但它会连「用户点了停止」一起吃掉 ——
                #   实测就踩过：勾了停止，进度照样跑到底，状态永远停在 running。
                #   Cancelled 不是「进度回调出错」，是「整个运行要结束了」。
                raise
            except Exception:            # 进度回调不该影响取数
                pass

    def _store(code: str, df):
        """把取数结果写进缓存。

        ⚠️ **失败不入缓存**（`_FAILED`）：失败 = 「这次没取到」，不是「没有数据」。
        入缓存会让这只票在本进程里永久消失（跨任务也救不回来），
        而取数失败通常是偶发的（SQLite 锁 / 瞬时 IO 错误）→ 下次重试就能拿到。
        「确实没有数据」（读到空）才缓存 None。
        """
        if df is _FAILED:
            return
        _PER_CACHE[(code, start, end, adjust)] = df

    # 命中缓存 / 确认无数据的票：也算「已处理」（不用再读盘）。
    for _ in range(total - len(pending)):
        _tick()

    if len(pending) > 1:
        with ThreadPoolExecutor(max_workers=_IO_WORKERS) as ex:
            for (code, fetch_cols), df in zip(
                    pending, ex.map(lambda item: _fetch(item[0], item[1]), pending)):
                _store(code, df)
                _tick()
    elif pending:
        code, fetch_cols = pending[0]
        _store(code, _fetch(code, fetch_cols))
        _tick()

    for code in codes:
        if code in empty:
            continue
        df = _PER_CACHE.get((code, start, end, adjust))
        if df is None:
            continue
        # 交付给调用方的表**只含它要的列**（缓存里存的列更多，调用方看不见）。
        out[code] = df[[c for c in cols if c in df.columns]] if cols else df
    return out


def resample_bars_df(df: pd.DataFrame, period: str) -> pd.DataFrame:
    """把策略拉到的**日线 DataFrame** 合成周 / 月（供策略内部判定用，不改变回测频率）。

    ⚠️ 与模块顶部"回测固定日线"不矛盾：本函数只给**策略内部形态判定**用
    （如 VCP 周线收缩判定），回测引擎仍吃日线、年化仍按 252、T+1 不变。
    合样逻辑走 `kline_service.resample`（全项目唯一实现，内部 = core/periods），
    本函数只做 DataFrame ↔ list[dict] 适配，不另写分桶规则。

    `df` index = 交易日字符串（YYYY-MM-DD），列含 high/low/close/volume 等标准列；
    返回同列集合、index = 每桶最后交易日的周 / 月线 DataFrame。period="day" 原样返回。
    """
    period = str(period or "day").strip().lower()
    if period == "day" or df is None or df.empty:
        return df
    bars = []
    for d, row in df.iterrows():
        item = {"trade_date": str(d)[:10]}
        for c in df.columns:
            v = row[c]
            item[c] = None if pd.isna(v) else (v.item() if hasattr(v, "item") else v)
        bars.append(item)
    out = kline_service.resample(bars, period)
    if not out:
        return df.iloc[0:0]
    index = pd.Index([str(b.get("trade_date"))[:10] for b in out])
    cols = [c for c in df.columns if c in (out[0] or {})]
    return pd.DataFrame([{c: b.get(c) for c in cols} for b in out], index=index)


# ---- 指数（独立表）---------------------------------------------------
# 指数**不是股票**：落在独立表 `index_bars`（`bars/indices.db`），code 带市场前缀
# （sh000001 / sh000852），与个股的 6 位裸数字**永不冲突**
# （`000001` 既是上证指数也是平安银行 → 混存会撞主键、还会被当成股票进回测池）。
#
# 策略取指数只能走本模块 —— 策略文件不得直接读库、不得自己写 SQL。
_INDEX_CACHE: dict = {}


def load_index(code: str, start: str | None = None, end: str | None = None,
               fields: list[str] | None = None) -> pd.DataFrame | None:
    """读取某条指数的日 K（index = 交易日期）。

    返回 None = 「库里没有这条指数 / 这段区间没有数据」。
    ⚠️ 调用方**必须**据此显式报错，不允许静默当成「今天没有信号」——
    静默降级会让「择时没生效」看起来像「择时没用」。
    """
    key = str(code).strip()
    if not key:
        return None
    cols = [c for c in (fields or ["close"]) if c]
    ckey = (key, start, end, tuple(cols))
    if ckey in _INDEX_CACHE:
        return _INDEX_CACHE[ckey]
    rows = price_store.list_index_bars(key, start=start, end=end, fields=cols)
    if not rows:
        _INDEX_CACHE[ckey] = None
        return None
    frame = pd.DataFrame(rows)
    frame["trade_date"] = frame["trade_date"].astype(str).str[:10]
    frame = frame.set_index("trade_date", drop=True).sort_index()
    keep = [c for c in cols if c in frame.columns]
    df = frame[keep] if keep else frame
    _INDEX_CACHE[ckey] = df
    return df


def index_codes() -> list[str]:
    """本地已落盘的指数代码（升序）。"""
    try:
        return price_store.index_codes()
    except Exception:                    # noqa: BLE001 - 库还没建时返回空
        return []


def load_benchmark(code: str, start: str | None = None,
                   end: str | None = None) -> pd.Series | None:
    """基准收盘序列：**先查指数库，再查个股库**。

    为什么合一：回测的 `benchmark` 参数既可能填**指数代码**（sh000001），
    也可能填**个股代码**（拿某只票当基准）。两条取数路径不同（指数在独立表、
    个股在按年分片的日 K 表），但对上层是同一件事 → 路由收敛在数据层一处，
    路由层与编排层不再各自判断「这个 code 是什么品种」。
    """
    key = str(code).strip()
    if not key:
        return None
    if key in index_codes():
        frame = load_index(key, start=start, end=end, fields=["close"])
        if frame is None or frame.empty:
            return None
        return frame["close"].astype(float)
    bars = load_bars([key], start, end, fields=["close"], adjust="hfq")
    frame = bars.get(key)
    if frame is None or frame.empty:
        return None
    return frame["close"].astype(float)


def release_cache(codes: list[str], adjust: str | None = None,
                  start: str | None = None, end: str | None = None) -> int:
    """释放指定标的在**逐标的缓存**里的条目，返回释放条数。

    为什么需要（第 21 项的内存实测）：`_PER_CACHE` 是**进程级**、**无上限**的，
    全市场一次 recommend/backtest 就会把 5000+ 只 × 250 天的 OHLCV 全留在内存里
    —— 实测后端常驻内存涨到 2GB、系统只剩 3.1GB 可用，于是 GC 与换页把
    「小样本实测 444s」的耗时放大到实测 946s。缓存本身是对的（复用、免重复读盘），
    问题只在于**没人控制它的体量**。

    因此分批处理某个大任务时，取完一批就调它把这一批还回去：
    缓存的收益（同一批内不重复读）完全保留，跨批的占用则被压住。

    `adjust` / `start` / `end` 传None 表示该维度不限（只按 code 匹配）。
    不需要按 `fields` 过滤：同一只票的不同列组合都放掉更安全（宁可重读，
    也不能留下一个占着内存的条目）。
    ⚠️ 释放后若别处仍需要这些标的，`load_bars` 会**重新读盘**（结果一致，
    只是多花时间）——所以只在"确定后面不再用"的批次边界调用。
    """
    want = set(str(c).strip() for c in codes)
    if not want:
        return 0
    drop = [k for k in _PER_CACHE
            if k[0] in want
            and (adjust is None or k[3] == adjust)
            and (start is None or k[1] == start)
            and (end is None or k[2] == end)]
    for k in drop:
        _PER_CACHE.pop(k, None)
    return len(drop)


# ---- 策略层「跳过标的」的可见通道 ------------------------------------------
# 策略逐票计算时若因数据不可得跳过某只票，**必须**记下来：
# 否则「跳过」是静默的 —— 报告只说「参与统计 N 只」，读者看不到「另有 M 只没参与」，
# 口径就自证不了。历史上筹码矩阵取不到就把整只票静默丢掉（报告里看不出少了谁），
# 于是「同样区间、不同时间跑出完全不同的结果」也看不出原因。
_SKIPS: list[str] = []


def record_skip(code: str, reason: str) -> None:
    """登记一只被跳过的标的及原因（编排层收进报告的 data_errors / scope.warnings）。"""
    _SKIPS.append(f"{code}: {reason}")


def drain_skips() -> list[str]:
    """取走并清空已登记的跳过记录（编排层在跑完策略后调用一次）。"""
    out = list(_SKIPS)
    _SKIPS.clear()
    return out


UNIVERSE_MODES = ("interval_data", "pool_snapshot", "index_constituent")


def list_universe_codes(universe_mode: str = "interval_data",
                        start: str | None = None, end: str | None = None) -> list[str]:
    """列出回测候选股票代码，按 universe_mode 决定口径。

    三档（见 ARCHITECTURE.md「幸存者偏差」）：
      interval_data（默认）
          本地已下载、且**在 [start,end] 内有足够行情**的全部代码。
          实现上先取「本地全部代码」，再由编排层的 _prepare 按区间内根数过滤，
          所以**已退市但历史行情仍在库的票会被纳入**（旧口径把它们按当前代码表
          排除在「当前还活着」之外，正是幸存者偏差的主要来源）。
          ⚠️ 仍**不包含**「从未下载过行情」的票——本地无数据就是无法回测，
          偏差存在是事实，只能显式声明（见 survivorship_note），藏起来才是问题。
      pool_snapshot
          `pool_members` 的**时点**成分，最严格；requires_pool=True 的策略用这档。
      index_constituent
          历史指数成分股（中证全指等）—— **尚未接入**，回退到 interval_data 并
          在 flags 里标注，绝不假装自己用了历史成分股。
    """
    mode = str(universe_mode or "interval_data")
    if mode == "pool_snapshot":
        try:
            members = load_pool_members(start=start, end=end)
            codes = {c for row in members.values() for c in row}
            return sorted(codes)
        except Exception:                    # noqa: BLE001 - 无池历史则退回默认口径
            return sorted(price_store.code_latest_dates("raw").keys())
    # interval_data / index_constituent（后者待接入，暂同前者）
    return sorted(price_store.code_latest_dates("raw").keys())


def bar_counts(start: str | None = None, end: str | None = None,
               adjust: str = "raw") -> dict[str, int]:
    """区间内每只票的 K 线根数 {code: n} —— **取数事实，不做口径判断**。

    给「这只票在区间内够不够数据」用：能否注入由**股票池层**（universe）据此判定，
    编排层（backtest）不再自己判一遍 —— 同一口径只有一处，两边不会算出两个数。

    缺 start 或 end → 返回空（区间未定的场景不做可用性判断）。
    """
    if not start or not end:
        return {}
    return price_store.count_bars(start, end, adjust)


# ---------------------------------------------------------------- 名称 / 上市日 / 市值（原始数据）
# 供 universe（股票池层）与 backtest（编排层）复用；这里只取数，不做「范围规则」判断。

# **名称取数：本地优先**（2026-11-23 起）
#
# 旧口径：每次都联网拉 `akshare.stock_info_a_code_name`（实测冷启动 **50.8s**、
# 5572~5581 行），进程内缓存 24h。两个硬伤：
#   ① 断网 → 回测**直接跑不了**（ST 名单取不到 → 中止，见 `universe.ScopeDataUnavailable`）；
#   ② 在线表比本地主数据表 `stock_meta`（实测 **5931 只、名称 100% 有**）少
#      **350 行左右** → 缺名称的那几十只票在 ST 判定里会被当成「非 ST」放进来。
#
# 新口径：**本地 `stock_meta` 优先**（零网络、离线可跑、覆盖更全），
# 本地对目标池覆盖不足时才联网**补缺口**（只补缺的，不覆盖本地已有项）。
# ⚠️ 本地是**快照**：ST 状态最多滞后一天 → 快照时刻必须落进报告（见 `universe.py`）。

_NAME_TTL = 24 * 3600             # 本地名称快照有效期（超过就重读一次本地表）
_NAME_RETRY = 300                 # 联网取数失败后的退避（秒）：别让每次调用都白等 90s
_NAME_LOCAL_COVERAGE_MIN = 0.95   # 本地对目标池的覆盖率下限；不足才联网补
_name_cache: dict = {"at": 0.0, "local": {}, "online": {}, "error": "",
                     "tried_at": 0.0, "updated_at": ""}


def _names_map() -> dict[str, str]:
    """当前名称表（**本地优先**：同名以本地为准）。"""
    m = dict(_name_cache["online"])
    m.update(_name_cache["local"])
    return m


def reset_names_cache() -> None:
    """清空名称缓存（测试 / 手动刷新后用）。"""
    _name_cache.update({"at": 0.0, "local": {}, "online": {}, "error": "",
                        "tried_at": 0.0, "updated_at": ""})


def _load_local_names() -> bool:
    """从本地主数据表 `stock_meta` 载入名称快照（**零网络**）。成功返回 True。"""
    local, synced = price_store.stock_names()
    if not local:
        _name_cache["error"] = "本地名称表为空或不可读"
        return False
    _name_cache["local"] = local
    _name_cache["at"] = time.time()
    _name_cache["updated_at"] = synced
    # 本地补上了 → 在线那份里已被本地覆盖的条目丢掉（来源标签要如实反映）
    _name_cache["online"] = {c: n for c, n in _name_cache["online"].items()
                             if c not in local}
    _name_cache["error"] = ""
    return True


def _fetch_names_online() -> None:
    """联网取 akshare 全市场名称表 → **落盘**并入本地主数据表（取到就存）。

    只在「本地表对目标池覆盖不足」时触发（新装环境 / 本地表还没播种）。
    timeout=90：实测这张全市场表**冷启动要 27~50s**（5581 行），给 30s 会超时 →
    名称整列空白。所以宁可多等。失败只记原因，不抛。

    ⚠️ **取到就存**（`price_store.upsert_stock_names`）：只放进程内缓存的话，
    下次启动又要重取一遍 → 用户看到的就是「每次都重新来一遍又不存」。
    落盘后本地表就是最新的一份（来源标签也变成纯本地），下次零网络。
    """
    try:
        import akshare as ak
        from market_service import _ak          # 统一的超时/降级封装
        df = _ak(ak.stock_info_a_code_name, timeout=90)
        if df is None or getattr(df, "empty", True):
            _name_cache["error"] = "akshare 返回空表"
            return
        online = {str(r["code"]).strip().zfill(6): str(r["name"])
                  for _, r in df.iterrows()}
        saved = price_store.upsert_stock_names(online)
        local, synced = price_store.stock_names()
        if local:
            # 落盘成功 → 本地表已是最新的一份（来源标签变成纯本地）
            _name_cache["local"] = local
            _name_cache["online"] = {}
            _name_cache["updated_at"] = synced
        else:
            # 落盘失败 → 本次仍用内存里的在线名单（**只补缺口**，不覆盖本地已有项）
            local = _name_cache["local"]
            _name_cache["online"] = {c: n for c, n in online.items() if not local.get(c)}
        _name_cache["at"] = time.time()
        _name_cache["error"] = "" if _names_map() else "akshare 返回空表"
        if saved.get("error"):
            _name_cache["error"] = f"落盘失败（本次用内存名单）: {saved['error']}"
    except Exception as exc:                   # noqa: BLE001 - 记下原因，别崩
        _name_cache["error"] = f"{type(exc).__name__}: {exc}"


def _snapshot_age_hours() -> float | None:
    """本地名称快照的「年龄」（小时）；没有快照时刻 → None（**不是 0**）。"""
    stamp = str(_name_cache["updated_at"] or "")
    if not stamp:
        return None
    try:
        t = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    now = dt.datetime.now(tz=t.tzinfo) if t.tzinfo else dt.datetime.now()
    return round((now - t).total_seconds() / 3600, 1)


def names_source_status() -> dict:
    """当前名称名单的**可用性**（给「ST 剔除能不能做」提供判据）。

    ⚠️ 这份名单是 ST / *ST 剔除的**唯一**数据源（数据源不提供历史名单，只能用当前名单）。
    取不到时若还继续跑，等于「勾了剔除 ST 却一只没剔」——
    报告的「剔除明细」里只是**没有 st 这一项**（看起来像「本来就没有 ST」），
    口径指纹也算不出差别 → **静默失真**，两份报告摆在一起没法比。

    所以：**用到这张表的判定必须先看 `ok`**；为 False 就该中止并让用户知道
    「可以取消该剔除项再跑」。详见 `universe.ScopeDataUnavailable`。

    字段：
      · `source`     —— 名单来源（`local.stock_meta` / `akshare.stock_info_a_code_name` /
                        两者组合）。**口径变了报告要能看出来**（旧报告一律是纯在线表）。
      · `updated_at` —— 本地快照时刻（ISO）；为空 = 用的是在线表（当场取，无快照时刻）。
      · `age_hours`  —— 快照年龄（小时）；快照过期要在报告里显式声明（ST 状态会滞后）。
    """
    m = _names_map()
    src = []
    if _name_cache["local"]:
        src.append("local.stock_meta")
    if _name_cache["online"]:
        src.append("akshare.stock_info_a_code_name")
    return {
        "ok": bool(m),
        "size": len(m),
        "at": _name_cache["at"],
        "tried_at": _name_cache["tried_at"],
        "error": _name_cache["error"],
        "source": "+".join(src),
        "updated_at": _name_cache["updated_at"],
        "age_hours": _snapshot_age_hours(),
    }


def load_names(codes: list[str]) -> dict[str, str]:
    """批量取股票名称：**本地主数据表优先**，缺时才联网补。

    取数顺序：
      1. 本地 `stock_meta`（`price_store.stock_names()`，**零网络**）—— **主口径**；
      2. 本地对目标池覆盖不足 → 联网取 akshare 全市场表**只补缺口**
         （新装环境本地表还没播种时也走这条）。

    取不到时返回空映射（**不抛异常**）—— 名称本身是「锦上添花」，别让周榜之类的
    展示功能整体崩掉。但**取不到这件事必须留痕**：`names_source_status()['ok']`
    为 False、`['error']` 给出原因 → 依赖这份名单做**口径判定**的调用方
    （见 `universe._apply_exclusions`）据此**中止**，而不是默默当成「没有 ST」。
    """
    codes = list(codes or [])
    want = {str(c).strip().zfill(6) for c in codes if str(c).strip()}
    if not want:
        return {}
    now = time.time()
    # 1) 本地快照：没有、或超过 TTL（24h）→ 重读一次（本地表由每日主数据刷新维护）
    if not _name_cache["local"] or (now - _name_cache["at"]) > _NAME_TTL:
        _load_local_names()
    m = _names_map()
    # 2) 本地覆盖不足 → 联网补缺口（退避 5 分钟：别让每次调用都白等 90s）
    if len(want & set(m)) / len(want) < _NAME_LOCAL_COVERAGE_MIN:
        retry_due = (now - _name_cache["tried_at"]) > _NAME_RETRY
        expired = bool(m) and (now - _name_cache["at"]) > _NAME_TTL
        if retry_due or expired:
            _name_cache["tried_at"] = now
            _fetch_names_online()
    m = _names_map()
    return {c: (m.get(c) or m.get(str(c).strip().zfill(6), "")) for c in codes}


# ---- 退市事件表（客户端静态表；后端只读这一份，不另建数据库副本）-----------------
# 表在 `app/delist_events/delist_events.json`，随整目录分发到别的电脑。
# 它是「某代码何时终止/暂停上市」的**唯一事实源**：ST 生效区间表另有其源
# （数据目录 `state/st_intervals.json`，见 `core/st_intervals.py`），
# 但至少能让「当前名称已改成 XX退」的票在 ST 判定里有一个稳定名称，
# 并让报告能声明哪些票已退市（delist_date 之后本就无行情）。
_DELIST_INTEGRITY = "STOCKPOOL_DELIST_EVENTS_V1"
_DELIST_PATH = _config.PROJECT_DIR / "app" / "delist_events" / "delist_events.json"
_delist_cache: dict = {"events": {}, "status": {}}


def _load_delist_json() -> None:
    """读取并校验客户端退市事件表；坏文件要**明确报错**，不能静默当空表。"""
    if _delist_cache["status"]:
        return
    st = {
        "ok": False, "size": 0, "source": "client.app/delist_events",
        "path": str(_DELIST_PATH), "generated_at": "", "fingerprint": "", "error": "",
    }
    events: dict[str, dict] = {}
    try:
        raw = json.loads(_DELIST_PATH.read_text(encoding="utf-8-sig"))
        if raw.get("integrity") != _DELIST_INTEGRITY:
            raise ValueError(f"完整性标记不符：{raw.get('integrity')!r}")
        if int(raw.get("schema_version") or 0) < 1:
            raise ValueError("schema_version 缺失或过小")
        for row in raw.get("events") or []:
            code = str(row.get("code") or "").strip().zfill(6)
            date = str(row.get("delist_date") or "").strip()
            if not code or not date:
                continue
            events[code] = {
                "name": str(row.get("name") or ""),
                "list_date": str(row.get("list_date") or ""),
                "delist_date": date,
                "status": str(row.get("status") or ""),
                "source": str(row.get("source") or ""),
            }
        if not events:
            raise ValueError("表内没有可用事件")
        st.update({
            "ok": True,
            "size": len(events),
            "generated_at": str(raw.get("generated_at") or ""),
            "fingerprint": hashlib.sha256("|".join(
                f"{c}:{e['delist_date']}:{e['status']}"
                for c, e in sorted(events.items())
            ).encode("utf-8")).hexdigest()[:8],
        })
    except Exception as exc:                       # noqa: BLE001 - 坏表必须留根因
        st["error"] = f"{type(exc).__name__}: {exc}"
    _delist_cache["events"] = events
    _delist_cache["status"] = st


def delist_source_status() -> dict:
    """退市事件表的可用性（给报告落盘 + 取不到时中止用）。"""
    _load_delist_json()
    return dict(_delist_cache["status"])


def load_delist_events(codes: list[str] | None = None) -> dict[str, dict]:
    """{code: {name, list_date, delist_date, status, source}}；codes=None 取全表。

    只读客户端静态表，零网络、不写库。文件缺失/损坏时返回空映射，
    但 `delist_source_status()['ok']` 会为 False 并带根因 → 依赖它的口径判定必须中止。
    """
    _load_delist_json()
    ev = _delist_cache["events"]
    if codes is None:
        return dict(ev)
    want = {str(c).strip().zfill(6) for c in codes if str(c).strip()}
    return {c: ev[c] for c in want if c in ev}


# ---- ST/*ST 生效区间表（运行期数据，落在 DATA_DIR；联网拉取 + 取到就落盘）----------
# 表在 `<DATA_DIR>/state/st_intervals.json`：ST/*ST 判定的**唯一口径**。
# 生成逻辑从旧的应用端 PowerShell 脚本收敛到这里（Python 单一实现）；
#   数据源 = 东方财富 RPT_IPO_ABSTOCK 历史简称序列，end_date 为 exclusive。
# 刷新三条路径：① 启动时后台预热；② 超过 _ST_REFRESH_TTL_DAYS（季度）自动重拉；
#   ③ 显式手动接口。拉取成功才原子替换旧表，失败保留旧表并留根因。
_ST_INTERVAL_INTEGRITY = "STOCKPOOL_ST_INTERVALS_V1"
_ST_INTERVAL_PATH = _config.STATE_DIR / "st_intervals.json"
_ST_INTERVAL_SOURCE = "local.state/st_intervals"
_ST_REFRESH_TTL_DAYS = 90                    # 季度：数据本身按季更新，天天拉无意义
_ST_MIN_ROWS = 1000                          # 拉不全 → 拒绝覆盖旧表（与旧脚本一致）
_ST_MIN_INTERVALS = 1000                     # 展开太少 → 疑似解析失败，拒绝覆盖
_ST_FETCH_URL = ("https://datacenter-web.eastmoney.com/api/data/v1/get")
_ST_FETCH_PARAMS = {
    "reportName": "RPT_IPO_ABSTOCK", "columns": "ALL",
    "sortColumns": "CHANGE_DATE", "sortTypes": "1",
    "filter": '(SECURITY_TYPE="A股")', "source": "WEB", "client": "WEB",
    "pageNumber": 1, "pageSize": 500,
}
_st_interval_cache: dict = {"by_code": {}, "status": {}}
_st_refresh_lock = threading.Lock()          # 序列化拉取，避免多线程重复写同一张表


def _st_fingerprint(by_code: dict) -> str:
    """区间内容的稳定指纹（与落盘 status.fingerprint 同一算法，单一来源）。"""
    return hashlib.sha256("|".join(
        f"{c}:{e['st_type']}:{e['start_date']}:{e['end_date']}"
        for c in sorted(by_code) for e in sorted(
            by_code[c], key=lambda x: x["start_date"])
    ).encode("utf-8")).hexdigest()[:8]


def _st_rows_to_intervals(rows: list[dict]) -> list[dict]:
    """把东方财富历史简称序列（CHANGE_DATE / CHANGE_AFTER_FN）展开成 ST 状态区间。

    与旧 PowerShell 脚本同一口径：相邻状态切换时前一段 end_date = 切换日（exclusive），
    仍在戴帽的段 end_date 为空串。纯字符串判定，不用大模型/人工核对。
    """
    by_code: dict[str, list[tuple[str, str]]] = {}
    for r in rows:
        code = str(r.get("SECURITY_CODE") or "").strip().zfill(6)
        raw = str(r.get("CHANGE_DATE") or "")
        if not re.fullmatch(r"\d{6}", code) or len(raw) < 10:
            continue
        day = raw[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            continue
        by_code.setdefault(code, []).append((day, str(r.get("CHANGE_AFTER_FN") or "")))

    out: list[dict] = []
    for code, seq in by_code.items():
        cur_type, cur, prev_name = "", None, ""
        for day, nm in sorted(seq):
            new_type = "star_st" if "*ST" in nm else ("st" if "ST" in nm else "")
            if new_type != cur_type:
                if cur:
                    cur["end_date"] = day
                    out.append(cur)
                    cur = None
                if new_type:
                    cur = {"code": code, "st_type": new_type, "name": nm,
                           "name_before": prev_name, "start_date": day,
                           "end_date": "", "source": "eastmoney.RPT_IPO_ABSTOCK"}
                cur_type = new_type
            prev_name = nm
        if cur:
            out.append(cur)
    return sorted(out, key=lambda x: (x["code"], x["start_date"]))


def refresh_st_intervals(force: bool = False, timeout: float = 20.0) -> dict:
    """联网重拉东方财富、展开区间、校验通过后**原子替换**本地表；返回落盘状态。

    - 失败不覆盖旧表：拉不全 / 展开数不足 / 写盘异常都只记 error，旧表继续可用；
    - 成功清缓存，下次读取立即拿到新表；
    - 供启动预热、季度调度、手动接口三处共用（单一实现）。
    """
    import tempfile
    with _st_refresh_lock:
        status = {"ok": False, "size": 0, "source": _ST_INTERVAL_SOURCE,
                  "path": str(_ST_INTERVAL_PATH), "generated_at": "",
                  "fingerprint": "", "error": ""}
        try:
            rows: list[dict] = []
            for page in range(1, 61):                 # 最多 60 页，与旧脚本一致
                params = dict(_ST_FETCH_PARAMS, pageNumber=page)
                resp = requests.get(_ST_FETCH_URL, params=params, timeout=timeout)
                resp.raise_for_status()
                payload = resp.json()
                result = payload.get("result") or {}
                data = result.get("data") or []
                if not data:
                    break
                rows.extend(data)
                if page >= int(result.get("pages") or 1):
                    break
            if len(rows) < _ST_MIN_ROWS:
                raise ValueError(f"历史简称记录只有 {len(rows)} 条，疑似接口失败")
            intervals = _st_rows_to_intervals(rows)
            if len(intervals) < _ST_MIN_INTERVALS:
                raise ValueError(f"展开后只有 {len(intervals)} 个 ST 区间，疑似解析失败")
            raw = {
                "integrity": _ST_INTERVAL_INTEGRITY,
                "schema_version": 1,
                "generated_at": dt.date.today().isoformat(),
                "note": ("运行期 ST/*ST 生效区间表；落在 DATA_DIR，由后端联网拉取并落盘。"
                         "end_date 为 exclusive（区间 = [start_date, end_date)），"
                         "空字符串表示仍在生效。"),
                "sources": [{
                    "id": "eastmoney.RPT_IPO_ABSTOCK",
                    "url": _ST_FETCH_URL,
                    "note": ("A 股历史简称生效日序列；按简称中是否含 ST / *ST 展开为状态区间。"
                             "非交易所公告原文，ann_date / reason 不可得。"),
                }],
                "semantics": {
                    "end_date": "exclusive: start_date <= d < end_date；空 = 至今仍生效",
                    "st_type": "st / star_st（*ST 优先）",
                },
                "stats": {
                    "name_rows": len(rows),
                    "codes_with_st": len({r["code"] for r in intervals}),
                    "intervals": len(intervals),
                    "st_intervals": sum(1 for r in intervals if r["st_type"] == "st"),
                    "star_st_intervals": sum(
                        1 for r in intervals if r["st_type"] == "star_st"),
                },
                "intervals": intervals,
            }
            _ST_INTERVAL_PATH.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(_ST_INTERVAL_PATH.parent),
                                       prefix=".st_intervals-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(raw, fh, ensure_ascii=False, indent=1)
                os.replace(tmp, _ST_INTERVAL_PATH)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            _st_interval_cache["by_code"] = {}
            _st_interval_cache["status"] = {}
            status.update({
                "ok": True, "size": len(intervals),
                "generated_at": raw["generated_at"],
                "fingerprint": _st_fingerprint(_group_st_intervals(intervals)),
            })
        except Exception as exc:                      # noqa: BLE001 - 失败留根因
            status["error"] = f"{type(exc).__name__}: {exc}"
        return status


def _group_st_intervals(intervals: list[dict]) -> dict[str, list[dict]]:
    """落盘后的区间列表 → {code: [...]}（指纹与读取共用同一分组口径）。"""
    by_code: dict[str, list[dict]] = {}
    for e in intervals:
        by_code.setdefault(str(e["code"]), []).append(e)
    return by_code


def _last_generated_day() -> dt.date | None:
    """从本地表头读 generated_at —— 只用来判是否该自动刷新，不参与 ST 判定。"""
    try:
        raw = json.loads(_ST_INTERVAL_PATH.read_text(encoding="utf-8-sig"))
        return dt.date.fromisoformat(str(raw.get("generated_at") or "")[:10])
    except Exception:                                 # noqa: BLE001 - 坏表当作需要重拉
        return None


def warm_st_intervals(force: bool = False) -> dict:
    """启动预热 / 季度检查：本地表缺失或超过 TTL 才联网拉，否则直接用本地。

    前向兼容：首次启动（换设备）本地无表 → 拉一次落盘；之后按季度检查。
    """
    day = _last_generated_day()
    fresh = (day is not None
             and (dt.date.today() - day).days < _ST_REFRESH_TTL_DAYS)
    if fresh and not force:
        return {"ok": True, "skipped": True, "reason": "本地表在季度有效期内",
                "size": 0, "source": _ST_INTERVAL_SOURCE}
    return refresh_st_intervals(force=force)


def start_st_interval_scheduler(interval_hours: float = 6.0) -> None:
    """启动后台守护线程：启动时预热一次，之后按间隔检查季度 TTL 决定是否重拉。

    首次预热（换设备无表）与季度刷新都在线程内做，不阻塞 /health 与页面打开；
    真正联网与否由 `warm_st_intervals()` 按 `generated_at` + TTL 判断（新鲜则跳过）。
    """
    def _loop():
        while True:
            try:
                warm_st_intervals()
            except Exception:                          # noqa: BLE001 - 调度线程不能死
                pass
            time.sleep(max(0.5, interval_hours) * 3600)

    threading.Thread(target=_loop, name="st-interval-refresh", daemon=True).start()


def _migrate_legacy_st_interval() -> bool:
    """一次性迁移：旧版在 `app/st_intervals/` 分发的表 → 数据目录。

    只为老用户升级平滑：这次改动后新分发单元不再带 app/ 表，新设备无此文件。
    迁移是**复制**（旧文件留着无害、新目录才是唯一被读的那份）；失败不阻断联网拉取。
    """
    legacy = _config.PROJECT_DIR / "app" / "st_intervals" / "st_intervals.json"
    if _ST_INTERVAL_PATH.is_file() or not legacy.is_file():
        return False
    try:
        _ST_INTERVAL_PATH.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(legacy, _ST_INTERVAL_PATH)
        return True
    except Exception:                              # noqa: BLE001 - 迁移失败走联网拉取
        return False


def _load_st_interval_json() -> None:
    """读取并校验本地 ST 区间表；坏表明确报错，不静默当空表。

    本地表缺失时先尝试从旧 app/ 路径迁移，再主动触发一次拉取（换设备首次启动）；
    仍失败则保留 error 让上层中止 —— 绝不静默降级成「没有 ST」。
    """
    if _st_interval_cache["status"]:
        return
    if not _ST_INTERVAL_PATH.is_file():
        if not _migrate_legacy_st_interval():
            refresh_st_intervals()
    st = {
        "ok": False, "size": 0, "source": _ST_INTERVAL_SOURCE,
        "path": str(_ST_INTERVAL_PATH), "generated_at": "", "fingerprint": "",
        "error": "",
    }
    by_code: dict[str, list[dict]] = {}
    try:
        raw = json.loads(_ST_INTERVAL_PATH.read_text(encoding="utf-8-sig"))
        if raw.get("integrity") != _ST_INTERVAL_INTEGRITY:
            raise ValueError(f"完整性标记不符：{raw.get('integrity')!r}")
        if int(raw.get("schema_version") or 0) < 1:
            raise ValueError("schema_version 缺失或过小")
        for row in raw.get("intervals") or []:
            code = str(row.get("code") or "").strip().zfill(6)
            st_type = str(row.get("st_type") or "")
            start = str(row.get("start_date") or "").strip()
            if not code or st_type not in ("st", "star_st") or not start:
                continue
            by_code.setdefault(code, []).append({
                "st_type": st_type,
                "name": str(row.get("name") or ""),
                "start_date": start,
                "end_date": str(row.get("end_date") or "").strip(),
            })
        if not by_code:
            raise ValueError("表内没有可用 ST 区间")
        size = sum(len(v) for v in by_code.values())
        st.update({
            "ok": True, "size": size,
            "generated_at": str(raw.get("generated_at") or ""),
            "fingerprint": _st_fingerprint(by_code),
        })
    except Exception as exc:                       # noqa: BLE001 - 坏表留根因
        st["error"] = f"{type(exc).__name__}: {exc}"
    _st_interval_cache["by_code"] = by_code
    _st_interval_cache["status"] = st


def st_intervals_source_status() -> dict:
    """ST 区间表的可用性（报告落盘 + 取不到时中止用）。"""
    _load_st_interval_json()
    return dict(_st_interval_cache["status"])


def load_st_intervals(codes: list[str] | None = None) -> dict[str, list[dict]]:
    """{code: [interval, ...]}；codes=None 取全表。只读本地 DATA_DIR 表。"""
    _load_st_interval_json()
    by_code = _st_interval_cache["by_code"]
    if codes is None:
        return {c: list(v) for c, v in by_code.items()}
    want = {str(c).strip().zfill(6) for c in codes if str(c).strip()}
    return {c: list(by_code[c]) for c in want if c in by_code}


def earliest_bar_dates() -> dict[str, str]:
    """{code: 最早日 K 日期}（raw 口径）。

    ⚠️ **这不是上市日**，只是「本地库最早有行情的那天」（= 下载起点附近）。
    上市日是**交易所公布的固定数据**，取 `load_listing_dates()`。

    本函数只剩一个用途：给「上市日取不到」的极少数票（已退市等）做**保守兜底**
    （宁可多剔、不可漏剔），见 `universe._apply_exclusions`。
    历史教训见下面「上市日」段的 docstring。
    """
    return price_store.code_earliest_dates()


# ---------------------------------------------------------------- 上市日（真实主数据）
#
# **口径**：「新股 / 次新股」判定必须用**交易所公布的真实上市日**。
#
# 旧口径用「库里最早日K」近似，而本地库的下载起点是 2021-08-02 →
# 实测 5601 只里 **4283 只**的「最早日K」就等于那天（连 000001 / 600519 都被
# 记成那天上市）→ 判定基准日改成区间起点后，「天龄 = 0 ≤ 90」→
# `ipo` 一次剔掉 **5599 只**，实跑只剩 2 只；而页面预览按「今天」算只剔 430 只，
# 预览与实跑口径分叉。**根因是「用了一个不是上市日的量」。**
#
# **数据源**：交易所官方批量表（akshare 封装），一次拉齐全市场：
#   沪主板 `stock_info_sh_name_code(symbol="主板A股")` + 沪科创 `symbol="科创板"`
#   深市   `stock_info_sz_name_code(symbol="A股列表")`
#   北交所 `stock_info_bj_name_code()`
# 实测合计 **5580** 只，与本地主数据 `stock_meta` 的 5580 只一致；
# 单接口 2~19s，四个并行 → 冷启动约 20s，之后走本地库零网络。
#
# **为什么落盘**（`price_store.stock_listing_dates`）：上市日是固定数据，
# 不该每次回测都联网；也**不能**挂在 `stock_meta` 上 —— 那张表按「当前在市清单」
# 差量同步，退市的票会被 DELETE，而退市票的上市日恰恰要留着（回测池用
# interval_data 口径时它仍在池里）。

_LISTING_TTL = 24 * 3600          # 上市日是固定数据，一天刷一次足够
_LISTING_RETRY = 600              # 取不到时的退避（秒）：别让每次调用都白等 20s
_LISTING_COVERAGE_MIN = 0.95      # 本地覆盖低于此 → 联网补全
_listing_cache: dict = {"at": 0.0, "map": {}, "error": "", "tried_at": 0.0}


def _parse_listing_date(value) -> str:
    """上市日取值 → ISO 日期串；取不到返回空串（**不猜**）。"""
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    s = str(value).strip()
    if not s or s.lower() in ("nan", "nat", "none", "-", "--"):
        return ""
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) == 8:                       # 19910403
        try:
            return dt.date(int(digits[:4]), int(digits[4:6]), int(digits[6:8])).isoformat()
        except ValueError:
            return ""
    parts = [p for p in s.replace("/", "-").replace(".", "-").split("-") if p]
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        try:
            return dt.date(int(parts[0]), int(parts[1]), int(parts[2])).isoformat()
        except ValueError:
            return ""
    return ""


def _fetch_listing_tables() -> tuple[dict[str, str], list[str]]:
    """四个交易所接口并行拉全市场上市日 → ({code: date}, 数据来源标签列表)。

    任何一个接口失败都**只丢那一个市场**，不影响其它 —— 合并后仍能覆盖绝大多数票，
    剩下的缺口由调用方按「取不到不判定」处理并声明覆盖率。
    """
    try:
        import akshare as ak
        from market_service import _ak
    except Exception as exc:                   # noqa: BLE001
        return {}, [f"akshare 不可用: {type(exc).__name__}: {exc}"]

    jobs = [
        ("exchange.sse.main", lambda: _ak(ak.stock_info_sh_name_code, timeout=120,
                                         symbol="主板A股"), "证券代码", "上市日期"),
        ("exchange.sse.star", lambda: _ak(ak.stock_info_sh_name_code, timeout=120,
                                         symbol="科创板"), "证券代码", "上市日期"),
        ("exchange.szse.a", lambda: _ak(ak.stock_info_sz_name_code, timeout=120,
                                       symbol="A股列表"), "A股代码", "A股上市日期"),
        ("exchange.bse", lambda: _ak(ak.stock_info_bj_name_code, timeout=120),
         "证券代码", "上市日期"),
    ]

    def _one(job):
        label, fn, code_col, date_col = job
        try:
            df = fn()
        except Exception as exc:               # noqa: BLE001
            return label, {}, f"{label}: {type(exc).__name__}: {exc}"
        if df is None or getattr(df, "empty", True):
            return label, {}, f"{label}: 返回空表或超时"
        cols = set(df.columns)
        if code_col not in cols or date_col not in cols:
            return label, {}, f"{label}: 列名不对（{sorted(cols)}）"
        out: dict[str, str] = {}
        for _, row in df.iterrows():
            code = str(row.get(code_col) or "").strip().zfill(6)
            day = _parse_listing_date(row.get(date_col))
            if len(code) == 6 and code.isdigit() and day:
                out[code] = day
        return label, out, ("" if out else f"{label}: 解析出 0 条")

    merged: dict[str, str] = {}
    errors: list[str] = []
    sources: list[str] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for label, rows, err in pool.map(_one, jobs):
            if rows:
                merged.update(rows)
                sources.append(label)
            if err:
                errors.append(err)
    return merged, sources + errors


def _refresh_listing_dates() -> bool:
    """联网刷新上市日 → 落盘 → 更新进程内缓存。成功返回 True。"""
    rows, notes = _fetch_listing_tables()
    if not rows:
        _listing_cache["error"] = "；".join(notes) or "上市日表全部取不到"
        return False
    try:
        price_store.upsert_listing_dates(rows, source="exchange")
    except Exception as exc:                   # noqa: BLE001
        _listing_cache["error"] = f"落盘失败: {type(exc).__name__}: {exc}"
        return False
    merged = dict(price_store.listing_dates())
    _listing_cache["map"] = merged
    _listing_cache["at"] = time.time()
    _listing_cache["error"] = "；".join(notes) if notes else ""
    return True


def listing_source_status() -> dict:
    """上市日表的**可用性**（给「新股/次新股判定能不能做」提供判据）。

    ⚠️ `ok=True` 只说明「**有一份**上市日表」，**不代表覆盖了目标池子** ——
    覆盖率必须由调用方按**自己的代码集合**算（见 `universe._apply_exclusions`）。
    """
    return {
        "ok": bool(_listing_cache["map"]),
        "size": len(_listing_cache["map"]),
        "at": _listing_cache["at"],
        "tried_at": _listing_cache["tried_at"],
        "error": _listing_cache["error"],
        "source": "exchange.sse+exchange.szse+exchange.bse",
    }


def load_listing_dates(codes: list[str]) -> dict[str, str]:
    """{code: 真实上市日（ISO）} —— 「新股/次新股」判定的**唯一**数据源。

    取数顺序：**本地库 → （覆盖不足时）联网补全 → 本地库**。
    上市日是固定数据，落盘后每次回测零网络（冷启动约 20s 只发生一次）。

    取不到时**不抛异常、不返回假值**：
      · 整体取不到 → 返回空映射，调用方据此**中止**（`universe.ScopeDataUnavailable`）；
      · 个别票缺失 → 返回值里就没有该票，调用方按「不判定 + 显式声明」处理。

    ⚠️ 调用方**必须**自己算覆盖率并落到报告里（缺多少、怎么处理的），
    否则「勾了剔除新股却一只没剔」会和旧口径的静默降级一样骗人。
    """
    want = {str(c).strip().zfill(6) for c in (codes or []) if str(c).strip()}
    if not want:
        return {}
    now = time.time()
    m = _listing_cache["map"]
    if not m:
        m = price_store.listing_dates()
        _listing_cache["map"] = m
        _listing_cache["at"] = now if m else 0.0
    covered = len(want & set(m))
    ratio = covered / len(want)
    if ratio < _LISTING_COVERAGE_MIN:
        retry_due = (now - _listing_cache["tried_at"]) > _LISTING_RETRY
        expired = bool(m) and (now - _listing_cache["at"]) > _LISTING_TTL
        if retry_due or expired:
            _listing_cache["tried_at"] = now
            _refresh_listing_dates()
            m = _listing_cache["map"]
    return {c: m.get(c, "") for c in want}


def share_capital_at(as_of: str) -> tuple[dict[str, float], int]:
    """每只票在 as_of（含）之前**最近一条生效记录**的总股本。

    返回 (股本表 {code: total_shares}, 回退到最新值的只数)。

    `share_capital` 以「生效日 as_of」为键存序列（见 price_store.upsert_share_capital）。
    ⚠️ 实测该表的 as_of 只有**采集当天**的几个日期（2026-10~11），**没有历史股本** →
    绝大多数票在区间起点（2023 年）都取不到「当时的股本」。
    故取不到时**回退到最新一条**（记进 meta，报告里必须声明）：
    「股本用当前值，只有价格回到区间起点」—— 这是数据源限制，不是口径选择。

    回退数为 0 → 该票在 as_of 之前没有记录 → 不进入结果（调用方按「不判定」处理）。
    """
    day = str(as_of or "")[:10]
    if not day:
        return {}, 0
    with _core_db.connect(_core_db.FACTORS_DB) as conn:
        rows = conn.execute(
            "SELECT code, as_of, total_shares FROM share_capital "
            "WHERE as_of<=? AND total_shares IS NOT NULL", (day,)).fetchall()
    best: dict[str, tuple[str, float]] = {}
    for r in rows:
        code = r["code"]
        cur = best.get(code)
        if cur is None or str(r["as_of"]) > cur[0]:
            best[code] = (str(r["as_of"]), float(r["total_shares"]))
    if best:
        return {c: v[1] for c, v in best.items()}, 0
    # 该时点没有任何股本记录 → 回退到最新一条（数据源不提供历史股本）
    with _core_db.connect(_core_db.FACTORS_DB) as conn:
        rows = conn.execute(
            "SELECT code, as_of, total_shares FROM share_capital "
            "WHERE total_shares IS NOT NULL").fetchall()
    latest: dict[str, tuple[str, float]] = {}
    for r in rows:
        code = r["code"]
        cur = latest.get(code)
        if cur is None or str(r["as_of"]) > cur[0]:
            latest[code] = (str(r["as_of"]), float(r["total_shares"]))
    return ({c: v[1] for c, v in latest.items()}, len(latest))


def market_caps_at(codes, as_of: str) -> tuple[dict, dict]:
    """{code: 总市值(元)}，**as_of 时点**口径：as_of 前最近交易日的收盘价 × 当时的总股本。

    ⚠️ 这里**只有这一份市值口径**。别再另写一份「最新市值」函数：
      · 用「今天的市值」去筛整段历史 = **前视偏差**（后来跌成微盘的票被整段剔除，
        连它过去那段大涨一起消失；反过来今天是大票的当年微盘股照样进池）；
      · 市值天天变 → 同一区间两次跑得到不同池子 → 净值不可复现。

    这里按回测**区间起点**取数：价格回到区间起点，股本取该时点股本
    （取不到则回退当前股本，见 `share_capital_at` 的说明）。

    返回 (市值表, meta)；meta 记录股本取值口径，必须写进报告声明。
    缺任一项（停牌无价 / 无股本记录）→ 该票不判定，不进入结果。
    """
    day = str(as_of or "")[:10]
    if not day:
        return {}, {"shares_source": "none", "fallback_codes": 0}
    closes = price_store.bulk_close_at(day)
    shares, fallback = share_capital_at(day)
    caps: dict = {}
    for code in codes:
        s = shares.get(code)
        c = closes.get(code)
        if s and c:
            caps[code] = float(s) * float(c)
    meta = {
        "shares_source": "latest" if fallback else "as_of",
        "fallback_codes": fallback,
        "price_date": day,
    }
    return caps, meta


def survivorship_note(universe_mode: str, n_codes: int) -> str:
    """幸存者偏差声明 —— **非 pool_snapshot 模式下必须写进报告 scope.warnings**。

    不允许静默：偏差无法消除（本地没有「从未下载过」的票的历史），
    但读者必须知道结果是建立在什么样的样本上，否则指标会被误当成无偏估计。
    """
    mode = str(universe_mode or "interval_data")
    if mode == "pool_snapshot":
        return (f"股票池口径：成员取自 pool_members 的时点成分（{n_codes} 只），"
                f"幸存者偏差最小。")
    if mode == "index_constituent":
        return (f"⚠️ 幸存者偏差：index_constituent 尚未接入，实际按 interval_data "
                f"执行（{n_codes} 只）——本地未下载过行情的历史成分股不在样本内。")
    return (f"⚠️ 幸存者偏差：样本为「本地已下载且区间内有行情」的 {n_codes} 只，"
            f"含已退市但行情仍在库的票，但**不含从未下载过行情的历史成分股**。"
            f"绝对收益不可当作无偏估计，跨策略横向比较仍然有效。")


def load_dividends_for(codes, start: str | None = None,
                       end: str | None = None) -> dict:
    """批量取除权除息明细 → {code: [明细]}（显式股数口径需要）。

    为什么需要：股数口径下持仓市值 = `股数 × 未复权收盘价`，而除权日
    「10 送 3」会让股价除权下跌、股数增加 —— **不调整股数则市值凭空跳变**
    （看起来像亏损，实际是股票变多了）。

    数据源：`bars/factors.db` 的 `dividends` 表（行数很少，全量在库里）。
    """
    if isinstance(codes, str):
        codes = [codes]
    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not codes:
        return {}
    try:
        return price_store.list_dividends_for(codes, start, end)
    except Exception:                       # noqa: BLE001 - 取不到不该拖垮回测
        return {}


def load_bars_raw_for(codes, start: str | None = None,
                      end: str | None = None, progress=None) -> dict[str, pd.DataFrame]:
    """取**未复权** OHLCV，供统计层做「整手 / 涨跌停 / 停牌」可行性判定。

    ⚠️ 必须用 raw：涨跌停是真实市场规则，作用于原始价；hfq 会平滑除权跳空，
    把真实的涨跌停抹平。净值侧仍用 hfq（消除除权假盈亏），两者分工不同、不可混用。

    **只对权重变动过的 code 调**（见 backtest.run_backtest）：全市场日频换手下
    变动过的票通常只有百量级，全取会把内存重新推向 2GB 的老问题。
    """
    # high/low/close/volume 供严格成交模型与整手/停牌可行性判定（见 stats.compute
    # 的「严格成交模型」段与 _feasibility）：一字板的判定用**最低价/最高价**与
    # 涨跌停价比对。
    # ⚠️ open 有两个用途：① 信号日隔日执行的**买入价**（v3 口径）；②「涨停开盘应对」
    #    （keep / cancel / reseal 三档，见 core/limit_price.py）要判开盘是否封在涨停价。
    #    多一列的代价：raw 取数本来就只取权重变动过的票（百量级），可忽略。
    return load_bars(codes, start, end,
                     fields=["open", "high", "low", "close", "volume"], adjust="raw",
                     progress=progress)


def load_abnormal_for(codes, start: str, end: str,
                      filters, progress=None) -> dict[str, pd.DataFrame]:
    """回测「买入时滤除异动」的逐日状态（**独立预热，不改策略输入区间**）。

    为什么独立取数：异动判定要往前看 3 日 / 严重异动 30 日，若直接把
    `run_backtest` 的 `start` 往前挪来预热，策略信号也会跟着变 —— 回测结果的
    变化就来自两处（信号 + 异动过滤），无法归因。这里单独多取 31 根预热数据，
    策略仍只看 `[start, end]`，两处互不干扰。

    返回的 DataFrame 索引严格等于 `[start, end]` 的交易日（预热日已裁掉），
    `lag=1`：state[t] = 截至 t-1 收盘的异动状态 → t 日买入可安全判定，无前视。
    `filters` 为空时返回空 dict（默认关，不做任何取数）。
    """
    from formulas import abnormal as _ab
    from core import indices as _idx

    filters = tuple(filters or ())
    if not filters:
        return {}
    unknown = set(filters) - set(_ab.FILTER_TYPES)
    if unknown:
        raise ValueError(f"未知异动过滤类型：{sorted(unknown)}；合法值：{list(_ab.FILTER_TYPES)}")

    # 交易日历：用上证指数（本地已落盘）取 [start, end] 及往前 31 根预热。
    # 31 = 严重异动 dev30 shift(30) + lag=1 的 1 根余量。
    cal = load_index("sh000001", start=None, end=end, fields=["close"])
    if cal is None or cal.empty:
        return {}
    dates = [str(d)[:10] for d in cal.index]
    in_range = [d for d in dates if d >= start]
    if not in_range:
        return {}
    pos = dates.index(in_range[0])
    warm_start = dates[max(0, pos - 31)]

    # 基准指数（5 条）：只取用到的那几条
    benchmarks = {_idx.benchmark_index_for(c) for c in codes}
    idx_series = {}
    for b in benchmarks:
        f = load_index(b, start=warm_start, end=end, fields=["close"])
        if f is not None and not f.empty and "close" in f.columns:
            idx_series[b] = f["close"].astype(float)

    # 个股 hfq close + raw 换手率（库里 turnover 列优先，缺的用 volume/股本补）
    # ⚠️ 这两轮取数的**区间与口径都不同**（预热 31 根 / raw），
    #    与前面几轮的缓存**不共享**（缓存键含 start/end/adjust）→ 各自一轮。
    hfq = load_bars(codes, warm_start, end, fields=["close"], adjust="hfq",
                    progress=progress)
    raw = load_bars(codes, warm_start, end, fields=["volume", "turnover"], adjust="raw",
                    progress=progress)
    shares = price_store.float_shares_all(list(codes), in_range[-1])
    names, _ = price_store.stock_names()

    out: dict[str, pd.DataFrame] = {}
    for code in codes:
        df = hfq.get(code)
        if df is None or df.empty or "close" not in df.columns:
            continue
        close = df["close"].astype(float).sort_index()
        idx = idx_series.get(_idx.benchmark_index_for(code))
        if idx is None:
            continue
        r = raw.get(code)
        turns = pd.Series(index=close.index, dtype=float)
        if r is not None and not r.empty:
            n_shares = float(shares.get(code) or 0)
            for d in close.index:
                row = r.loc[d] if d in r.index else None
                v = row.get("turnover") if row is not None else None
                if v is not None and pd.notna(v):
                    turns.loc[d] = float(v)
                elif row is not None and row.get("volume") and n_shares > 0:
                    turns.loc[d] = min(1.0, float(row["volume"]) * 100.0 / n_shares)
        thr = _ab.threshold_for_board(
            _board_key(code), is_st=("ST" in str(names.get(code, "")).upper()))
        try:
            detail = _ab.abnormal_detail(close, idx, turns, threshold=thr, lag=1)
        except Exception:                          # noqa: BLE001 - 单只失败不影响整体
            continue
        # 裁掉预热日，只留回测区间；执行层按 state.loc[trade_date] 取
        kept = detail.loc[[d for d in in_range if d in detail.index]]
        if not kept.empty:
            out[code] = kept
    return out


def _board_key(code: object) -> str:
    """板块键（代码前缀静态判定）—— 与 universe._board_key 同源，不在此另写映射。"""
    from .universe import _board_key as _u_board_key
    return _u_board_key(code)


def load_pool_members(start: str | None = None,
                      end: str | None = None) -> dict[str, dict[str, dict]]:
    """股票池成员（按日期），策略包唯一取数入口内转发到 history 存储。

    仅 RPS 等依赖股票池历史的策略使用；空库优雅返回 {}。
    """
    from features.history import store as _hist
    return _hist.load_pool_members(start=start, end=end)


def pool_snapshot_range() -> tuple[str | None, str | None]:
    """股票池快照的 (最早日, 最晚日)，无数据返回 (None, None)。"""
    from features.history import store as _hist
    return _hist.pool_snapshot_range()


def _rps_num(x):
    """RPS 值清洗：None / NaN → None，否则 float。"""
    if x is None:
        return None
    try:
        if pd.isna(x):
            return None
    except (TypeError, ValueError):
        return None
    return float(x)


def load_strong_pool(start: str, end: str, threshold: int = 90,
                     periods=(50, 120, 250), warmup_days: int = 30):
    """从全市场日线**自行计算** RPS 强势池 —— 与「RPS 页面」同源（indicators.rps_data.market_rps）。

    返回 (pool_by_date, change_by_date, error)：
      pool_by_date   {date: {code: {"rps50","rps120","rps250"}}}  当日强势股
      change_by_date {date: {code: 当日涨幅(百分比)}}             后复权收盘价环比 ×100
      error          str | None  取数/计算失败原因（无则 None）

    强势股口径与 RPS 页面**完全一致**：取 max(RPS50, RPS120, RPS250) >= 阈值 的票；
    这样「页面一套、策略一套」的 RPS 口径分歧不再存在。RPS 策略不再依赖手动导入的
    股票池快照（pool_members），而是从日线现算，回测区间由历史数据覆盖即可。

    设计点（呼应策略包冒烟测试）：本函数不抛异常，失败统一以 error 返回空结果，
    由调用方决定是否降级 —— 因此 LOAD 期冒烟（无横截面数据）也能安全返回 []。
    """
    try:
        import indicators.rps_data as rps_data
    except Exception as exc:                       # noqa: BLE001 - 引擎不可用降级
        return {}, {}, f"RPS 引擎不可用：{exc}"
    try:
        lo = (dt.date.fromisoformat(str(start)[:10])
              - dt.timedelta(days=warmup_days)).isoformat()
        panel = rps_data._market_panel("day")
        if panel is None or panel.empty:
            return {}, {}, "全市场横截面数据不可用（请先下载日线历史）"
        panel_dates = sorted(str(x)[:10] for x in panel.index)
        sel = [d for d in panel_dates if lo <= d <= str(end)[:10]]
        if not sel:
            return {}, {}, "回测区间无交易日"

        rps = rps_data.market_rps(sel, list(periods))
        r50, r120, r250 = rps[50], rps[120], rps[250]

        # 与 RPS 页面完全一致：取三期 RPS 的最大值，>= 阈值即强势股
        m12 = r50.where(r50 >= r120, r120)
        combo = m12.where(m12 >= r250, r250)

        pool: dict[str, dict[str, dict]] = {}
        for d in sel:
            hi = combo.loc[d]
            hi = hi[hi >= threshold]
            row: dict[str, dict] = {}
            for code in hi.index:
                c = str(code)
                row[c] = {
                    "rps50": _rps_num(r50.at[d, code]),
                    "rps120": _rps_num(r120.at[d, code]),
                    "rps250": _rps_num(r250.at[d, code]),
                }
            pool[d] = row

        # 当日涨幅：后复权收盘价环比（×100 转百分比，与旧 import_change 口径一致）
        strong_set = {c for row in pool.values() for c in row}
        col_str = {str(c): c for c in panel.columns}
        strong_codes = [col_str[s] for s in strong_set if s in col_str]
        change: dict[str, dict[str, float | None]] = {}
        if strong_codes:
            chg_panel = panel.loc[:, strong_codes].pct_change()
            str_of = {c: str(c) for c in strong_codes}
            for d in sel:
                try:
                    s = chg_panel.loc[d]
                except KeyError:
                    change[d] = {}
                    continue
                change[d] = {
                    str_of[c]: (None if pd.isna(v) else float(v) * 100.0)
                    for c, v in s.items()
                }
        return pool, change, None
    except Exception as exc:                       # noqa: BLE001 - 计算失败降级
        return {}, {}, f"RPS 强势池计算失败：{exc}"


def load_yhdns_panel(codes, start: str, end: str, *, formula_id: str = "tri_decay",
                     bins: int = 80, hsl_ma_period: int = 5, ema_period: int = 5,
                     ma_coef: float = 200.0,
                     warmup_days: int = 250) -> tuple[dict[str, pd.Series], str | None]:
    """YHDNS 面板（策略侧统一取数入口，返回 `{code: Series}` 与 error）。

    ⚠️ 本函数只做**取数与对齐**，YHDNS 的 REF/MA/EMA/MA系数口径在
    `formulas.yhdns.yhdns_series`（与副图指标 `YHDNS` 同一份代码）——
    策略文件不得再写一遍。

    口径与指标 `YHDNS` 一致（除回测区间外）：
      * 筹码矩阵与 close 都用 **qfq**，避免价格 / 分箱错位；
      * `HSL` = 原始成交量(手)×100 ÷ 流通股本(股)，按 [0,1] 截断后 ×100 成百分数，
        与指标 `VOL` / `get_turnover` 同源；
      * `warmup_days` 只用于预热筹码矩阵和均线，策略侧按 `start` 过滤信号日。
    """
    try:
        import chipformulas as chip_formulas
        from formulas.winner import winner_series
        from formulas.yhdns import yhdns_series
    except Exception as exc:                       # noqa: BLE001 - 插件/内核不可用降级
        return {}, f"YHDNS 计算内核不可用：{exc}"

    codes = [str(c).strip() for c in codes if str(c).strip()]
    if not codes or not start or not end:
        return {}, "YHDNS 缺少代码或区间"
    try:
        warm_start = (dt.date.fromisoformat(str(start)[:10])
                      - dt.timedelta(days=max(0, int(warmup_days)))).isoformat()
    except ValueError:
        warm_start = str(start)[:10]

    try:
        qfq = load_bars(codes, warm_start, end, fields=["close"], adjust="qfq")
        raw = load_bars(codes, warm_start, end, fields=["volume"], adjust="raw")
        shares = price_store.float_shares_all(codes, str(end)[:10])
    except Exception as exc:                       # noqa: BLE001 - 取数失败降级
        return {}, f"YHDNS 取数失败：{exc}"

    out: dict[str, pd.Series] = {}
    for code in codes:
        checkpoint()
        df = qfq.get(code)
        r = raw.get(code)
        if df is None or df.empty or "close" not in df.columns:
            record_skip(code, "YHDNS 行情不可得")
            continue
        try:
            res = chip_formulas.compute_matrix(
                code, formula_id=formula_id, start=warm_start, end=end,
                adjust="qfq", bins=int(bins), period="day", offline=True)
        except Exception as exc:                   # noqa: BLE001 - 单票失败不拖垮整批
            record_skip(code, f"YHDNS 筹码矩阵不可得（{type(exc).__name__}: {exc}）")
            continue
        if res is None or not len(res.dates):
            record_skip(code, "YHDNS 筹码矩阵为空")
            continue

        lookup = {str(d)[:10]: i for i, d in enumerate(res.dates)}
        rows = np.full((len(df), res.pct.shape[1]), np.nan)
        for i, day in enumerate(df.index):
            j = lookup.get(str(day)[:10])
            if j is not None:
                rows[i] = res.pct[j]
        close = df["close"].astype(float).to_numpy()
        winner_pct = pd.Series(winner_series(rows, res.centers, close), index=df.index)

        n_shares = float(shares.get(code) or 0.0)
        vol = (pd.to_numeric(r["volume"], errors="coerce").reindex(df.index)
               if r is not None and "volume" in r.columns
               else pd.Series(float("nan"), index=df.index))
        hsl_pct = ((vol * 100.0 / n_shares).clip(0.0, 1.0) * 100.0
                   if n_shares > 0
                   else pd.Series(float("nan"), index=df.index))

        out[code] = yhdns_series(
            winner_pct, hsl_pct,
            hsl_ma_period=hsl_ma_period, ema_period=ema_period, ma_coef=ma_coef)
    return out, None


def recent_trading_days(n: int = 5) -> list[str]:
    """本地最新的 N 个交易日日期（升序），用于「近期策略成果」这类短窗口回测。

    交易日是**全市场统一**的，任取一只票的日历即可；优先用大盘代表票，
    本地没有时退回股票池里任意一只。
    """
    refs = ["000001", "600000", "600519", "000300"] + list_universe_codes()[:10]
    for code in refs:
        try:
            df = kline_service.get_bars(code, period="day", adjust="raw")
        except Exception:                        # noqa: BLE001 - 换下一只做日历
            continue
        if df is not None and len(df) >= n:
            return [str(x)[:10] for x in df.index[-n:]]
    return []
