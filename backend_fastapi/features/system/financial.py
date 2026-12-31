# -*- coding: utf-8 -*-
"""PIT 财报**显式刷新**服务：联网抓取 + 断点续跑 + 失败根因可见。

纪律（与 ST 区间表一致）：
  * 业务路径（回测 / 个股页）**只读本地库**，零联网；只有显式刷新才出网；
  * 取到就落盘（`core/financial_store.py`），下次启动直接复用；
  * 失败不静默降级：逐票根因写进 `financial_sync_state` 与响应 `errors`；
  * 数据源调用统一走 `market_service._ak(..., raise_on_error=True)`，不让根因
    在封装层被吞成一句「数据源无响应」。
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import threading

import pandas as pd

from core import financial_store as store
from core import price_store
import features.market.service as ms

#: 实测东财利润表单票耗时 9.7~30.5s，默认 15s 会误杀近半请求 → 显式放宽
FETCH_TIMEOUT = 45.0
DEFAULT_WORKERS = 4
MAX_ERRORS_SHOWN = 30

_EM_COLUMNS = {
    "TOTAL_OPERATE_INCOME": "total_operate_income",
    "OPERATE_INCOME": "operate_income",
    "PARENT_NETPROFIT": "parent_netprofit",
    "DEDUCT_PARENT_NETPROFIT": "deduct_parent_netprofit",
    "BASIC_EPS": "basic_eps",
}
_refresh_lock = threading.Lock()


def default_start_date() -> str:
    """财报窗口起点，与**下载基础数据**（日 K）的起始年份口径一致。

    唯一来源取 `features.download.service.DEFAULT_HISTORY_YEARS` / 界面起始年份，
    落到 `YYYY-01-01`（与 `launcher/DownloadPage.cs::DlStartDate()` 同形），
    不在本模块另写一份「几年」常量。
    """
    from features.download import service as download_service

    years = int(download_service.DEFAULT_HISTORY_YEARS)
    year = dt.date.today().year - years
    return f"{year:04d}-01-01"


def em_symbol(code: str) -> str:
    """6 位代码 → 东财带市场前缀代码（SH / SZ / BJ）。"""
    code = str(code).strip().zfill(6)
    if code.startswith("6"):
        return "SH" + code
    if code.startswith(("0", "3")):
        return "SZ" + code
    return "BJ" + code


def normalize_frame(df: pd.DataFrame, code: str, *,
                    min_announce_date: str | None = None) -> list[dict]:
    """东财利润表 DataFrame → 落盘行列表（字段规范化 + 与日 K 对齐的窗口裁剪）。

    `min_announce_date`：只保留**公告日在该日起**的报告（按公告日而非报告期末裁，
    这样年初能拿到上一年年报 / 当年一季报，不会在日 K 起点出现财报空窗）。
    PIT 可用性判断仍由 `core/financial_pit.py` 在回测时做，这里不提前过滤未来公告。
    """
    if df is None or getattr(df, "empty", True):
        raise ValueError("数据源返回空表")
    cols = set(df.columns)
    missing = [c for c in ("REPORT_DATE", "NOTICE_DATE") if c not in cols]
    if missing:
        raise ValueError(f"数据源缺少关键日期列：{missing}")

    def _day_col(col: str) -> pd.Series:
        # 东财给的是 'YYYY-MM-DD HH:MM:SS'，个别行可能只有 'YYYY-MM-DD'；
        # pandas 2.x 的 pd.to_datetime 会按首行推断严格格式，混合格式会把其余行全变 NaT
        # → 只截前 10 位并做 ISO 正则校验，稳定且不依赖格式推断。
        raw = df[col].astype(str).str.strip().str[:10]
        return raw.where(raw.str.fullmatch(r"\d{4}-\d{2}-\d{2}").fillna(False), "")

    rd = _day_col("REPORT_DATE")
    nd = _day_col("NOTICE_DATE")
    rtype = df["REPORT_TYPE"].astype(str) if "REPORT_TYPE" in cols else pd.Series("", index=df.index)
    out: list[dict] = []
    for i in range(len(df)):
        period = str(rd.iloc[i])
        announce = str(nd.iloc[i])
        if not period or not announce:
            continue
        if min_announce_date and announce < min_announce_date:
            continue
        row = {
            "code": code,
            "report_period": period,
            "announce_date": announce,
            "report_type": "" if pd.isna(rtype.iloc[i]) else str(rtype.iloc[i]),
        }
        for em_col, field in _EM_COLUMNS.items():
            row[field] = df[em_col].iloc[i] if em_col in cols else None
        out.append(row)
    if not out and not min_announce_date:
        raise ValueError("数据源没有可用的报告期/公告日行")
    return out


def fetch_code(code: str, *, timeout: float = FETCH_TIMEOUT,
               min_announce_date: str | None = None) -> list[dict]:
    """单票抓取 + 规范化；异常原样上抛（含根因），绝不在这一层吞掉。"""
    code = str(code).strip().zfill(6)
    df = ms._ak(ms.ak.stock_profit_sheet_by_report_em, symbol=em_symbol(code),
                timeout=timeout, raise_on_error=True)
    return normalize_frame(df, code, min_announce_date=min_announce_date)


def status() -> dict:
    """本地财报库状态（只读、零联网）。"""
    return store.status()


def refreshing() -> bool:
    """旧版同步刷新接口 `/api/system/financial/refresh` 是否正在跑。

    下载任务（kind=financial）建队列前先查这一项，避免与同步刷新并发写同一张库。
    """
    return _refresh_lock.locked()


def refresh_financial_reports(codes: list[str] | None = None, *, force: bool = False,
                              workers: int = DEFAULT_WORKERS, limit: int | None = None,
                              timeout: float = FETCH_TIMEOUT,
                              start_date: str | None = None) -> dict:
    """显式全量 / 指定代码刷新。

    - `codes=None` → 本地 `stock_meta` 的全部 A 股代码（零网络取清单）；
    - `force=False` → 跳过已成功落盘的票，支持长耗时任务**断点续跑**；
    - `start_date` → 只落公告日 ≥ 该日的报告（默认与日 K 起始年份一致）；
    - 每票独立捕获异常并写 `financial_sync_state`，其余票照常入库；
    - `ok=False` 表示有失败票，响应 `errors` 保留具体根因（最多展示 30 条）。
    """
    begin = str(start_date or default_start_date())[:10]
    with _refresh_lock:
        if codes is None:
            all_codes = price_store.all_stock_codes()
        else:
            all_codes = [str(c).strip().zfill(6) for c in codes
                         if str(c).strip() and str(c).strip().isdigit()]
        all_codes = sorted(set(all_codes))
        done_codes = set() if force else store.synced_codes()
        targets = [c for c in all_codes if c not in done_codes]
        if limit is not None:
            targets = targets[:max(0, int(limit))]
        skipped = len(all_codes) - len(targets)
        errors: list[dict] = []
        succeeded = 0

        def _one(code: str) -> tuple[str, int | None, str]:
            try:
                rows = fetch_code(code, timeout=timeout, min_announce_date=begin)
                return code, store.upsert_reports(code, rows), ""
            except Exception as exc:               # noqa: BLE001 - 逐票留根因
                err = f"{type(exc).__name__}: {exc}"
                store.mark_failed(code, err)
                return code, None, err

        n_workers = max(1, min(16, int(workers)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as ex:
            for code, rows, err in ex.map(_one, targets):
                if err:
                    errors.append({"code": code, "error": err[:300]})
                else:
                    succeeded += 1
        return {
            "ok": not errors,
            "requested": len(all_codes),
            "succeeded": succeeded,
            "failed": len(errors),
            "skipped": skipped,
            "errors": errors[:MAX_ERRORS_SHOWN],
            "errors_truncated": max(0, len(errors) - MAX_ERRORS_SHOWN),
            "status": store.status(),
        }


__all__ = ["FETCH_TIMEOUT", "DEFAULT_WORKERS", "default_start_date", "em_symbol",
           "normalize_frame", "fetch_code", "status", "refreshing",
           "refresh_financial_reports"]
