# -*- coding: utf-8 -*-
"""PIT 财报落盘库（纯本地持久化，**不联网**）。

库位于 `<DATA_DIR>/state/financial_reports.db`，与日 K / 主库分离：
  * 财报是**按报告期追加**的历史事实，一列一期，体量小（全市场约 40 万行）；
  * 独立库便于单独备份、重拉与完整性校验（走 `core/db.py` 的 `_meta` 签名钩子）；
  * `financial_sync_state` 记录每只票的抓取结果与根因，供长耗时全市场刷新断点续跑、
    失败可见 —— 绝不允许「取不到」被静默当成「没有财报」。

联网抓取与编排在 `features/system/financial.py`；PIT 对齐口径在
`core/financial_pit.py`。本模块只做 SQLite 读写，不 import 任何上层包。
"""
from __future__ import annotations

from pathlib import Path

from . import db
from . import financial_pit as pit

SOURCE = "eastmoney.stock_profit_sheet_by_report_em"
DB_PATH: Path = db.FINANCIAL_DB

_DDL = """
CREATE TABLE IF NOT EXISTS financial_reports (
  code                   TEXT NOT NULL,
  report_period          TEXT NOT NULL,     -- YYYY-MM-DD 报告期末 REPORT_DATE
  announce_date          TEXT NOT NULL,     -- YYYY-MM-DD 首次公告日 NOTICE_DATE
  report_type            TEXT NOT NULL,     -- 一季报 / 中报 / 三季报 / 年报
  total_operate_income   REAL,
  operate_income         REAL,
  parent_netprofit       REAL,
  deduct_parent_netprofit REAL,
  basic_eps              REAL,
  source                 TEXT NOT NULL,
  fetched_at             TEXT NOT NULL,
  PRIMARY KEY (code, report_period)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS financial_sync_state (
  code       TEXT PRIMARY KEY,
  status     TEXT NOT NULL,                 -- ok / failed
  rows       INTEGER NOT NULL DEFAULT 0,
  error      TEXT NOT NULL DEFAULT '',
  fetched_at TEXT NOT NULL
) WITHOUT ROWID;
"""


def init_db(path: Path | None = None) -> None:
    """建齐财报表（幂等，供服务启动与单测调用）。"""
    target = Path(path) if path else DB_PATH
    with db.connect(target) as conn:
        conn.executescript(_DDL)


def _ensure(target: Path | None) -> Path:
    path = Path(target) if target else DB_PATH
    if not path.exists():
        init_db(path)
    return path


def upsert_reports(code: str, rows: list[dict], *, path: Path | None = None,
                   source: str = SOURCE, fetched_at: str | None = None) -> int:
    """写入一只票的报告行并登记 ok；返回实际写入行数。

    只保留报告期与公告日都合法的记录；坏行直接跳过并在 sync_state 里记数，
    不因为个别脏行让整只票标失败。
    """
    code = str(code).strip().zfill(6)
    stamp = fetched_at or db.now_iso()
    written = 0
    with db.connect(_ensure(path)) as conn:
        for row in rows or []:
            period = pit._norm_day(row.get("report_period"))
            announce = pit._norm_day(row.get("announce_date"))
            if not period or not announce or pit._lag_days(announce, period) is None:
                continue
            values = [pit._to_float(row.get(f)) for f in pit.FIELDS]
            conn.execute(
                "INSERT OR REPLACE INTO financial_reports("
                "code, report_period, announce_date, report_type, "
                "total_operate_income, operate_income, parent_netprofit, "
                "deduct_parent_netprofit, basic_eps, source, fetched_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (code, period, announce, str(row.get("report_type") or ""),
                 *values, source, stamp),
            )
            written += 1
        conn.execute(
            "INSERT OR REPLACE INTO financial_sync_state(code, status, rows, error, fetched_at)"
            " VALUES(?,?,?,?,?)",
            (code, "ok", written, "", stamp),
        )
    return written


def mark_failed(code: str, error: str, *, path: Path | None = None) -> None:
    """登记抓取失败根因；**不删除**该票已落盘的历史财报，也不把已成功票踢出续跑集合。"""
    code = str(code).strip().zfill(6)
    with db.connect(_ensure(path)) as conn:
        old = conn.execute(
            "SELECT rows FROM financial_sync_state WHERE code=?", (code,)).fetchone()
        rows = int(old["rows"]) if old else 0
        conn.execute(
            "INSERT OR REPLACE INTO financial_sync_state(code, status, rows, error, fetched_at)"
            " VALUES(?,?,?,?,?)",
            (code, "ok" if rows > 0 else "failed", rows,
             str(error)[:500], db.now_iso()),
        )


def load_reports(codes: list[str] | None = None, *, path: Path | None = None) -> dict[str, list[dict]]:
    """`{code: [报告行, ...]}`（按报告期升序）；codes=None 取全表。只读本地库。"""
    target = Path(path) if path else DB_PATH
    if not target.exists():
        return {}
    cols = ("code", "report_period", "announce_date", "report_type", *pit.FIELDS)
    sql = f"SELECT {', '.join(cols)} FROM financial_reports"
    args: tuple = ()
    if codes is not None:
        want = [str(c).strip().zfill(6) for c in codes if str(c).strip()]
        if not want:
            return {}
        sql += f" WHERE code IN ({','.join('?' for _ in want)})"
        args = tuple(want)
    sql += " ORDER BY code, report_period"
    out: dict[str, list[dict]] = {}
    with db.connect(target, touch_meta=False) as conn:
        for row in conn.execute(sql, args):
            out.setdefault(row["code"], []).append(dict(row))
    return out


def synced_codes(*, path: Path | None = None) -> set[str]:
    """已成功抓取过的代码集合（断点续跑判据）。"""
    target = Path(path) if path else DB_PATH
    if not target.exists():
        return set()
    with db.connect(target, touch_meta=False) as conn:
        return {r["code"] for r in conn.execute(
            "SELECT code FROM financial_sync_state WHERE status='ok'")}


def status(*, path: Path | None = None) -> dict:
    """财报库可用性（只读，不联网、不建库）。取不到时 ok=False 并给根因。"""
    target = Path(path) if path else DB_PATH
    base = {
        "ok": False, "path": str(target), "exists": target.exists(),
        "codes": 0, "rows": 0, "total_codes": 0,
        "synced_codes": 0, "failed_codes": 0,
        "error_codes": 0, "last_fetched_at": "", "error": "",
        "source": SOURCE, "fields": list(pit.FIELDS),
        "pit_rule": f"announce_date < day; 0 <= lag <= {pit.MAX_ANNOUNCE_LAG_DAYS}d",
    }
    if not target.exists():
        base["error"] = "财报库尚未建立，请显式调用刷新接口拉取"
        return base
    try:
        with db.connect(target, touch_meta=False) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS rows, COUNT(DISTINCT code) AS codes FROM financial_reports"
            ).fetchone()
            st = conn.execute(
                "SELECT status, COUNT(*) AS n, MAX(fetched_at) AS last_at"
                " FROM financial_sync_state GROUP BY status"
            ).fetchall()
            n_ok = next((int(r["n"]) for r in st if r["status"] == "ok"), 0)
            n_failed = next((int(r["n"]) for r in st if r["status"] == "failed"), 0)
            n_err = conn.execute(
                "SELECT COUNT(*) AS n FROM financial_sync_state WHERE error != ''"
            ).fetchone()["n"]
            last_at = max((str(r["last_at"] or "") for r in st), default="")
        total_codes = 0
        if db.FACTORS_DB.exists():
            try:
                with db.connect(db.FACTORS_DB, touch_meta=False) as fconn:
                    total_codes = int(fconn.execute(
                        "SELECT COUNT(*) AS n FROM stock_meta").fetchone()["n"])
            except Exception:                       # noqa: BLE001 - 主数据缺失不影响本地状态
                pass
        base.update({
            "rows": int(row["rows"]), "codes": int(row["codes"]),
            "total_codes": total_codes,
            "synced_codes": n_ok, "failed_codes": n_failed,
            "error_codes": int(n_err), "last_fetched_at": last_at,
        })
        if base["rows"] > 0:
            base["ok"] = True
        else:
            base["error"] = "财报库为空，请显式调用刷新接口拉取"
    except Exception as exc:                       # noqa: BLE001 - 坏库留根因
        base["error"] = f"{type(exc).__name__}: {exc}"
    return base


__all__ = ["SOURCE", "DB_PATH", "init_db", "upsert_reports", "mark_failed",
           "load_reports", "synced_codes", "status"]
