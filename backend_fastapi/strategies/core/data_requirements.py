# -*- coding: utf-8 -*-
"""策略端**按需求分档**的数据预检（唯一实现，只读本地库、零联网）。

## 为什么要分档

`requires_pool` 只能表达「是否依赖股票池历史」。随着 PIT 财报与股东/股本数据
进入策略领域，再靠策略自己 `load_reports()` / `float_shares_all()` 取数，
一旦本地表为空就会**静默产出 0 笔信号** —— 报告看起来像「没选出票」而不是
「数据没就绪」，与 `universe.ScopeDataUnavailable` 的纪律相悖。

现在由 `@strategy(..., requires_data=(...))` 声明所需档位，编排层在生成信号前
**只检查该策略声明的档位**（其余策略不受影响），缺则中止并给可操作的下一步。

## 档位与口径

| 档位 | 本地落点 | 预检内容 | PIT |
|---|---|---|---|
| `bars` | `bars/bars_YYYY.db` | 由 `universe.filter_available` + `backtest._prepare` 校验 | ✅ |
| `pool` | `stock_history.db::pool_members` | 与回测区间相交且覆盖结束日（兼容 `requires_pool=True`） | ✅ |
| `shareholders` | `factors.db::share_capital` + `lockup_cache` | 目标代码的流通股本与锁仓缓存覆盖率 | ❌ 当期快照 |
| `financial` | `state/financial_reports.db` | 库可用 + `announce_date < end` 的目标代码覆盖率 | ✅ |

⚠️ `shareholders` 两表都是**当期快照**（股本取最新 `as_of`，锁仓取最新报告期），
不是 point-in-time；且 `lockup_cache` 中 `r=0` 的兜底行与「真实无 >5% 股东」
无法区分。声明该档位的策略须在描述中显式声明这一偏差，结论仅观察级。
"""
from __future__ import annotations

from . import base
from . import data

DATA_TIERS = ("bars", "pool", "shareholders", "financial")

#: 目标代码覆盖率下限：低于此值说明数据没备齐，中止而不是静默降级
MIN_COVERAGE = 0.80
_CHUNK = 500


class DataRequirementUnavailable(RuntimeError):
    """策略声明所需的数据档位本地不可用 / 覆盖不足 → 中止并给下一步。"""

    def __init__(self, message: str, statuses: list[dict] | None = None):
        super().__init__(message)
        self.statuses = statuses or []


def _codes(codes) -> list[str]:
    return sorted({str(c).strip().zfill(6) for c in (codes or []) if str(c).strip()})


def _covered(db_path, table: str, want: list[str], where: str = "",
             params: tuple = ()) -> set[str]:
    """按块查某表的 code 覆盖集合（避免 SQLite 变量数上限）。"""
    from core import db

    out: set[str] = set()
    for i in range(0, len(want), _CHUNK):
        chunk = want[i:i + _CHUNK]
        sql = (f"SELECT DISTINCT code FROM {table} WHERE code IN "
               f"({','.join('?' for _ in chunk)})" + (f" AND {where}" if where else ""))
        with db.connect(db_path, touch_meta=False) as conn:
            rows = conn.execute(sql, (*chunk, *params)).fetchall()
        out.update(str(r["code"]) for r in rows)
    return out


def _cov(covered: int, total: int) -> float | None:
    return round(covered / total, 4) if total else None


def _check_pool(start: str | None, end: str | None) -> dict:
    """股票池历史区间预检（唯一口径，从原 `_require_pool` 收敛而来）。"""
    mn, mx = data.pool_snapshot_range()
    st = {
        "tier": "pool", "ok": False, "coverage": None, "pit": True,
        "detail": f"本地池历史 {mn or '无'}~{mx or '无'}",
        "reason": "", "next_step": "",
    }
    if mn is None or mx is None:
        st["reason"] = "暂无股票池历史数据"
        st["next_step"] = "请先在「股票池」页导入/同步历史数据后再运行本策略"
        return st
    if start and end:
        if mx < start or mn > end:
            st["reason"] = f"股票池历史 {mn}~{mx} 与回测区间 {start}~{end} 没有交集"
            st["next_step"] = "请先在「股票池」页把覆盖该区间的池数据同步到后端"
            return st
        if mx < end:
            st["reason"] = (f"股票池历史只到 {mx}，覆盖不到回测结束日 {end}"
                            f"（{mx} 之后没有任何池成员）")
            st["next_step"] = (f"请把回测结束日改到 {mx} 之前，"
                               f"或先同步 {mx}~{end} 的股票池数据")
            return st
    # pool_warmup 只是起点前的尽力而为项，不因预热不足拦下回测（与原 _require_pool 一致）
    st["ok"] = True
    return st


def _check_shareholders(want: list[str]) -> dict:
    """流通股本 + 前十大流通股东锁仓覆盖率（当期快照，非 PIT）。"""
    from core import db

    st = {
        "tier": "shareholders", "ok": False, "coverage": None, "pit": False,
        "detail": "", "reason": "", "next_step": "",
        "note": ("流通股本 / 锁仓均为当期快照（取最新 as_of / 报告期），"
                 "非 point-in-time；lockup_cache 中 r=0 兜底行无法与真实零锁仓区分"),
    }
    if not want:
        st["ok"] = True
        return st
    shares = _covered(db.FACTORS_DB, "share_capital", want, "float_shares IS NOT NULL")
    lockups = _covered(db.FACTORS_DB, "lockup_cache", want,
                       "ratio IS NOT NULL AND factor IS NOT NULL")
    with db.connect(db.FACTORS_DB, touch_meta=False) as conn:
        a_of = conn.execute("SELECT MAX(as_of) AS v FROM share_capital").fetchone()["v"]
        period = conn.execute("SELECT MAX(period) AS v FROM lockup_cache").fetchone()["v"]
    st["detail"] = (f"股本 {len(shares)}/{len(want)}（最新 as_of={a_of or '无'}）、"
                    f"锁仓 {len(lockups)}/{len(want)}（最新报告期={period or '无'}）")
    cov = _cov(min(len(shares), len(lockups)), len(want))
    st["coverage"] = cov
    if cov is None or cov < MIN_COVERAGE:
        st["reason"] = (f"策略声明需要 shareholders 数据，但流通股本 + 锁仓同时覆盖率为 "
                        f"{cov if cov is not None else 0:.1%}，低于下限 {MIN_COVERAGE:.0%}"
                        f"（{st['detail']}）")
        st["next_step"] = ("请先在「历史数据下载」补采流通股本（日 K / 单股补齐）"
                           "与锁仓系数（POST /api/history/download/start，kind=lockup）")
        return st
    st["ok"] = True
    return st


def _check_financial(want: list[str], end: str | None) -> dict:
    """PIT 财报库可用性 + `announce_date < end` 的代码覆盖率。"""
    from core import financial_store

    st = {
        "tier": "financial", "ok": False, "coverage": None, "pit": True,
        "detail": "", "reason": "", "next_step": "",
    }
    status = financial_store.status()
    if not status["ok"]:
        st["reason"] = f"PIT 财报库不可用：{status.get('error') or '空表'}"
        st["next_step"] = "请先显式调用 POST /api/system/financial/refresh 拉取财报并落盘"
        return st
    st["detail"] = f"库内 {status['rows']} 行 / {status['codes']} 只"
    if not want:
        st["ok"] = True
        return st
    cutoff = (str(end)[:10] if end else "9999-12-31")
    covered = _covered(financial_store.DB_PATH, "financial_reports", want,
                       "announce_date < ?", (cutoff,))
    cov = _cov(len(covered), len(want))
    st["coverage"] = cov
    if cov is None or cov < MIN_COVERAGE:
        st["reason"] = (f"策略声明需要 financial 数据，但在 {cutoff} 前已公告"
                        f"（announce_date < {cutoff}）的目标代码覆盖率仅 "
                        f"{cov if cov is not None else 0:.1%}，低于下限 {MIN_COVERAGE:.0%}"
                        f"（{len(covered)}/{len(want)}；{st['detail']}）")
        st["next_step"] = ("请先调用 POST /api/system/financial/refresh 补拉财报"
                           "（可用 codes / limit 分批续跑），或调整回测区间")
        return st
    st["ok"] = True
    return st


def check_tier(tier: str, *, codes=(), start: str | None = None,
               end: str | None = None) -> dict:
    """单档只读预检，返回 `{tier, ok, coverage, pit, detail, reason, next_step}`。"""
    if tier not in DATA_TIERS:
        raise ValueError(f"未知数据档位：{tier}")
    if tier == "bars":
        return {"tier": "bars", "ok": True, "coverage": None, "pit": True,
                "detail": "由 universe.filter_available + backtest._prepare 校验"}
    if tier == "pool":
        return _check_pool(start, end)
    want = _codes(codes)
    if tier == "shareholders":
        return _check_shareholders(want)
    return _check_financial(want, end)


def require_tier(tier: str, *, codes=(), start: str | None = None,
                 end: str | None = None) -> dict:
    """单档强制预检；不足即抛 `DataRequirementUnavailable`（含下一步文案）。"""
    st = check_tier(tier, codes=codes, start=start, end=end)
    if not st["ok"]:
        raise DataRequirementUnavailable(
            f"[{tier}] {st['reason']}。{st['next_step']}", [st])
    return st


def require_data(strategy_id: str, *, codes=(), start: str | None = None,
                 end: str | None = None) -> list[dict]:
    """按策略声明的档位**按需**预检；全部通过返回逐档状态（供报告 scope 落痕）。"""
    meta = base.REGISTRY.get(strategy_id)
    declared = set(getattr(meta, "requires_data", ()) or ()) if meta else set()
    if meta and getattr(meta, "requires_pool", False):
        declared.add("pool")
    if not declared:
        return [check_tier("bars")]
    statuses = [check_tier("bars")]
    failures = []
    for tier in DATA_TIERS[1:]:
        if tier in declared:
            st = check_tier(tier, codes=codes, start=start, end=end)
            statuses.append(st)
            if not st["ok"]:
                failures.append(f"[{tier}] {st['reason']}。{st['next_step']}")
    if failures:
        raise DataRequirementUnavailable("；".join(failures), statuses)
    return statuses


__all__ = ["DATA_TIERS", "MIN_COVERAGE", "DataRequirementUnavailable",
           "check_tier", "require_tier", "require_data"]
