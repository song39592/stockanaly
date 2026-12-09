# -*- coding: utf-8 -*-
"""股价数据的存储与复权计算。

职责边界：
  - 只做「数据 ↔ 数据」的存取与换算，**不发起任何网络请求**（采集见 `price_service`）；
  - 因此页面、估值、回测等消费方都可以直接依赖本模块，不必关心数据源与降级链。

库文件布局（均位于 `config.DATA_DIR` 下）：

    bars/bars_YYYY.db   日 K **原始价**，按年分片：单文件可控（5000 只约 250 MB/年），
                        便于备份、归档与老库只读；跨年查询按年份逐库读取后合并排序
    bars/factors.db     复权因子与除权除息明细（全量，行数很少）

复权口径（核心设计）：
  库里只存 **不复权原始价** 与 **后复权因子 hfq_factor**；复权价一律现算：

      hfq(t)        = raw(t) × hfq_factor(t)
      qfq(t, as_of) = raw(t) × hfq_factor(t) ÷ hfq_factor(as_of)

  `as_of` 是**复权基准日**，缺省取最新交易日（等价于数据源的常规前复权）。
  回测时应传入**回测起点**作为基准，这样历史价格里不含未来信息，
  且同一段历史每次回测结果一致。只存一份原始价，比存三套复权价省约 2/3 空间。

数据可信（**核心原则**，完整版见 `docs/database.md` 第八节）：

    丢数据可重拉，**错误数据不可接受**；可用性可以让步，正确性不能让步。

  落地方式：
    · **按股指纹** `_digests`：覆盖**全部行情字段**的 HMAC，写入后刷新、读取前比对；
      不一致即抛 `UntrustedDataError`，**绝不把可疑数据交给上层计算**。
    · **指纹带版本号** `DIGEST_VERSION`：参与字段一变必须 +1，否则新旧摘要无法比对，
      会把正常数据整体误判成「被篡改」（升级由 `ensure_digests()` 自动完成）。
    · **写入前判定、已损坏则不重算**：否则增量写入会把「本次没覆盖到的历史改动」
      一并纳入新基线，等于**洗白篡改**（`upsert_bars` 里踩过这个坑，详见其注释）。
    · **修复走数据源**：`price_service.refetch_bars` 从库中既有最早日期全量重抓并
      **整体替换**；**先抓取、后写入**，失败则抛错并保留原数据。
    · **取舍：数据完整 vs 数据可信** —— 二者冲突时**可信优先**，
      宁可整体重拉，也不保留来源存疑的数据。
"""
from __future__ import annotations

import datetime as dt
import math
import time
import re
from typing import Any

import pandas as pd

from . import crypto
from . import db
from .db import now_iso

# 可用的复权口径：raw 不复权 / hfq 后复权 / qfq 前复权
BAR_ADJUSTS = ("qfq", "hfq", "raw")


class UntrustedDataError(RuntimeError):
    """数据指纹校验不通过。

    按既定原则「错误数据不可接受」，此时**拒绝返回数据**——
    宁可让这一只股票暂时不可用（会由 `price_service.refetch_bars` 全量重抓修复），
    也不把可能已被篡改的内容交给上层计算。
    """

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code} 的数据指纹校验未通过（{detail}）")


# 按股指纹：写入后刷新，读取前比对。
# 对每只股票的全部原始值算一个确定性 HMAC，能精确定位到被改动的个股，
# 且写入时只重算涉及的那几只（毫秒级），不会拖慢批量同步。
_DIGEST_SQL = """
CREATE TABLE IF NOT EXISTS _digests (
  code       TEXT NOT NULL PRIMARY KEY,
  rows       INTEGER NOT NULL,
  first_date TEXT NOT NULL,
  last_date  TEXT NOT NULL,
  checksum   TEXT NOT NULL,
  version    INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
) WITHOUT ROWID;
"""
# 指纹算法版本：**参与指纹的字段集合或序列化方式一变就必须 +1**。
# 否则新旧算法算出的摘要无法比较，升级后会把全部正常数据误判成「被篡改」。
# 启动时 ensure_digests() 会把旧版本指纹整体升级到当前版本。
DIGEST_VERSION = 2

# 参与指纹的列：**覆盖全部行情字段**（含 amount / turnover / amplitude / change_pct /
# change_amount / adjust / source）。只算 6 个价格字段的话，改成交额、换手率、
# 涨跌幅或数据来源标记都不会被发现。
# 不含 code（查询键）与 fetched_at（每次写入都变的采集时间戳，非行情数据）。
_DIGEST_FIELDS = ("trade_date", "adjust", "open", "high", "low", "close", "volume",
                  "amount", "amplitude", "change_pct", "change_amount", "turnover", "source")
_DIGEST_SELECT = ",".join(_DIGEST_FIELDS)

# 主键即聚簇数据，WITHOUT ROWID 省掉一份隐藏 rowid 索引，约省 20~30% 空间且读更快
_BARS_TABLE = """
CREATE TABLE IF NOT EXISTS daily_bars (
  code TEXT NOT NULL,
  trade_date TEXT NOT NULL,
  adjust TEXT NOT NULL DEFAULT 'raw',
  open REAL, high REAL, low REAL, close REAL,
  volume REAL, amount REAL, amplitude REAL,
  change_pct REAL, change_amount REAL, turnover REAL,
  fetched_at TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(code, trade_date, adjust)
) WITHOUT ROWID;
"""
_BARS_INSERT = """INSERT OR REPLACE INTO daily_bars(
  code,trade_date,adjust,open,high,low,close,volume,amount,amplitude,
  change_pct,change_amount,turnover,fetched_at,source)
  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""


def _store_adjust(adjust: str) -> str:
    """外部传入的口径 → 存储名（兼容空串 / None / none 表示不复权）。"""
    key = str(adjust or "").strip().lower()
    return "raw" if key in ("", "raw", "none") else key


def _to_hand_volume(volume, amount, close) -> float | None:
    """把任意数据源的成交量归一成**手**（项目统一口径），入库前统一调用。

    判定依据：成交额 ≈ 收盘价 × 成交量(股)，因此
      成交量(股) ≈ amount / close
      成交量(手) ≈ amount / close / 100
    若原始 volume 更接近「股」则 ÷100，更接近「手」则保持。
    统一保留两位小数，与历史（通达信 股→手）格式一致。

    与 `price_service._to_hand_volume` 同源逻辑，但**复制而非 import**：
    price_service 反向依赖 price_store，在此 import 会形成环。
    """
    if volume is None:
        return None
    if amount and close and close > 0 and amount > 0:
        try:
            vol_shares = float(amount) / float(close)     # 反推的股数
            vol_hands = vol_shares / 100.0                # 反推的手数
        except (TypeError, ValueError, ZeroDivisionError):
            return round(volume, 2)
        # 100 倍差距远大于「成交均价 vs 收盘价」误差，判定稳定
        if abs(volume - vol_shares) <= abs(volume - vol_hands):
            return round(volume / 100.0, 2)               # 原始是股，转手
        return round(volume, 2)                            # 原始已是手
    return round(volume, 2)


def _year_of(trade_date: str) -> int:
    return int(str(trade_date)[:4])


def _shard_years() -> list[int]:
    """已存在的日 K 分片年份（升序）。

    只认**真的有 `daily_bars` 表**的分片：`db.connect()` 对不存在的路径会顺手
    创建空壳库（8KB、只有 `_meta`），只按文件名 glob 会把空壳当分片 → 读路径
    查 `daily_bars` 直接报「no such table」（空壳的成因见 test_support.
    isolate_data_dir 的说明）。判定见 `db.is_bars_shard`。
    """
    # 用 db.BARS_DIR 而非模块级拷贝：便于测试临时切换数据目录
    if not db.BARS_DIR.exists():
        return []
    years = []
    for path in db.BARS_DIR.glob("bars_*.db"):
        m = re.fullmatch(r"bars_(\d{4})\.db", path.name)
        if not m:
            continue
        if not db.is_bars_shard(path):
            continue
        years.append(int(m.group(1)))
    return sorted(years)


# --------------------------------------------------------------------------- #
# 建表
# --------------------------------------------------------------------------- #
def _ensure_column(conn, table: str, column: str, ddl: str) -> bool:
    """幂等加列：SQLite 没有 `ADD COLUMN IF NOT EXISTS`，重复执行会报错，故先查表结构。"""
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column in existing:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    return True


def _ensure_bars_table(conn) -> None:
    conn.execute(_BARS_TABLE)
    conn.execute(_DIGEST_SQL)
    # v2 起指纹带版本号；老库的 _digests 没有该列，补上（默认 0 表示旧算法）
    _ensure_column(conn, "_digests", "version", "INTEGER NOT NULL DEFAULT 0")


# --------------------------------------------------------------------------- #
# 按股指纹
# --------------------------------------------------------------------------- #
def _checksum(rows) -> str:
    """对行序列算确定性指纹（覆盖**全部行情字段**与顺序）。

    空值统一写成空串，避免 `None` / `"None"` / `NULL` 三种写法算出不同摘要；
    字段顺序沿用 `_DIGEST_FIELDS`，因此调整该元组即为改变算法，必须同时 +1 `DIGEST_VERSION`。
    """
    payload = "\n".join(
        "|".join("" if v is None else str(v) for v in row)
        for row in rows)
    return crypto.sign(payload)


def _read_raw_rows(conn, code: str):
    # 按 (trade_date, adjust) 排序：同股可能有多口径行，排序不稳定会导致指纹抖动
    return list(conn.execute(
        f"SELECT {_DIGEST_SELECT} FROM daily_bars WHERE code=?"
        f" ORDER BY trade_date, adjust", (code,)))


def refresh_digest(conn, code: str) -> dict:
    """重算并写入某只股票在当前分片的指纹。"""
    conn.execute(_DIGEST_SQL)
    rows = _read_raw_rows(conn, code)
    if not rows:
        conn.execute("DELETE FROM _digests WHERE code=?", (code,))
        return {"code": code, "rows": 0}
    item = {
        "code": code,
        "rows": len(rows),
        "first_date": rows[0]["trade_date"],
        "last_date": rows[-1]["trade_date"],
        "checksum": _checksum(rows),
        "version": DIGEST_VERSION,
        "updated_at": db.now_iso(),
    }
    conn.execute("""INSERT OR REPLACE INTO _digests
      (code,rows,first_date,last_date,checksum,version,updated_at)
      VALUES(:code,:rows,:first_date,:last_date,:checksum,:version,:updated_at)""", item)
    return {"code": code, "rows": len(rows)}


def verify_digest(conn, code: str) -> dict:
    """重算并按记录比对；返回是否一致及差异说明。"""
    conn.execute(_DIGEST_SQL)
    recorded = conn.execute("SELECT * FROM _digests WHERE code=?", (code,)).fetchone()
    rows = _read_raw_rows(conn, code)
    if recorded is None:
        return {"code": code, "ok": not rows, "recorded": None,
                "actual_rows": len(rows),
                "reason": "缺少指纹记录" if rows else ""}
    problems = []
    # 算法版本不符时无法比对摘要，必须显式报告，否则会误判为「内容被改」
    stored_version = recorded["version"] if "version" in recorded.keys() else 0
    if stored_version != DIGEST_VERSION:
        problems.append(f"指纹算法版本 v{stored_version} → 需升级到 v{DIGEST_VERSION}")
    elif recorded["rows"] != len(rows):
        problems.append(f"行数 {recorded['rows']} → {len(rows)}")
    elif recorded["checksum"] != _checksum(rows):
        problems.append("内容指纹不一致")
    return {
        "code": code,
        "ok": not problems,
        "recorded": {"rows": recorded["rows"], "first_date": recorded["first_date"],
                     "last_date": recorded["last_date"], "version": stored_version},
        "actual_rows": len(rows),
        "reason": "；".join(problems),
    }


# 股本（流通 / 总）：换手率 = 成交量 ÷ 流通股本，筹码分布与衰减计算依赖它。
# 本地通达信日线只有 OHLCV，没有股本，故需单独接一路数据源（见 share_service）。
# 以 as_of（生效日）为键存成序列：当前只采到「最新值」，将来若接入股本变迁
# （解禁 / 增发 / 送转）可按同样结构补历史节点，读取端无需改动。
_SHARE_CAPITAL_TABLE = """
CREATE TABLE IF NOT EXISTS share_capital (
  code TEXT NOT NULL,
  as_of TEXT NOT NULL,
  float_shares REAL,
  total_shares REAL,
  source TEXT NOT NULL DEFAULT '',
  fetched_at TEXT NOT NULL,
  PRIMARY KEY(code, as_of)
) WITHOUT ROWID;
"""


def _ensure_share_table(conn) -> None:
    """幂等建股本表：老库在 `init_db` 之前就已存在，读写前都要能自愈。"""
    conn.execute(_SHARE_CAPITAL_TABLE)


# 锁仓系数缓存：把「十大流通股东」算出的 r / L 落盘。
#
# 为什么落盘：股东数据**按季度披露**（见 `features.stock.profile._report_periods`），
# 但取数走 akshare 东财——慢、限流、偶发被墙。原先只在进程内缓存 6 小时，
# 后端一重启就全冷，全市场逐只联网能到小时级。
#
# 为什么按 period 做主键：季报每季出一期，`period` 变老就该重取。
# 只按 code 存会让「新季报已出」无法自愈，故 PRIMARY KEY(code, period)，
# 读取端比对「今天应已出齐的报告期」决定是否过期（见 profile.lockup_ratio）。
_LOCKUP_TABLE = """
CREATE TABLE IF NOT EXISTS lockup_cache (
  code       TEXT NOT NULL,
  period     TEXT NOT NULL,
  ratio      REAL,
  factor     REAL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(code, period)
) WITHOUT ROWID;
"""


def _ensure_lockup_table(conn) -> None:
    """幂等建锁仓缓存表（老库自愈）。"""
    conn.execute(_LOCKUP_TABLE)


# 股票基础主数据（代码 / 名称 / 拼音 / 拼音首字母 / 市场）：固定不变，落盘一次、
# 有新股才增量更新，避免每次取名称都走网络（quote / profile / 股东表等都依赖它）。
# 与 lockup_cache / share_capital 同库（FACTORS_DB），但不混入按周期变化的表。
_STOCK_META_TABLE = """
CREATE TABLE IF NOT EXISTS stock_meta (
  code TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  pinyin TEXT NOT NULL DEFAULT '',            -- 全拼，如 zhongguoyinhang
  pinyin_initial TEXT NOT NULL DEFAULT '',    -- 首字母，如 zgyh
  market TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
) WITHOUT ROWID;
"""


def _ensure_stock_meta_table(conn) -> None:
    """幂等建股票主数据表（老库自愈）。"""
    conn.execute(_STOCK_META_TABLE)


# **上市日**（交易所公布的首次公开发行日期）—— 固定不变的主数据。
#
# 为什么独立成表、而不是在 `stock_meta` 里加一列：
#   `stock_meta` 由 `refresh_stock_meta()` 每天用「当前在市清单」做差量同步，
#   **退市的票会被 DELETE 掉**。上市日恰恰是「已退市票」也要留着的字段
#   （回测池用 interval_data 口径时，退市票的历史行情仍在库里、仍要参与
#   新股/次新股判定）。跟着在市清单一起被删 → 老票的上市日就丢了。
#
# 为什么不能用「库里最早日K」当上市日（历史教训，见 strategies/core/universe.py）：
#   本地库的下载起点是 2021-08-02，实测 5601 只里 **4283 只**的「最早日K」
#   就等于那天 → 连 000001 / 600519 都被记成那天上市 → 「新股/次新股」判定
#   一次能剔掉 5599 只。老口径是**全量**票用近似，不是少数例外。
_LISTING_DATES_TABLE = """
CREATE TABLE IF NOT EXISTS stock_listing_dates (
  code TEXT PRIMARY KEY,
  listing_date TEXT NOT NULL,          -- ISO 日期（YYYY-MM-DD）
  source TEXT NOT NULL DEFAULT '',     -- 数据来源，如 exchange.sse
  fetched_at TEXT NOT NULL
) WITHOUT ROWID;
"""


def _ensure_listing_table(conn) -> None:
    """幂等建上市日表（老库自愈）。"""
    conn.execute(_LISTING_DATES_TABLE)


def _market_of(code: str) -> str:
    """代码前缀 → 交易所（仅用于展示，不影响取数）。"""
    c = str(code).strip()
    if c.startswith(("83", "87", "88", "43", "42", "92", "4", "8")):
        return "bj"
    if c.startswith(("60", "68", "69", "90", "58", "51", "11", "5", "9")):
        return "sh"
    return "sz"


def _to_pinyin(name: str) -> tuple[str, str]:
    """中文名 → (全拼, 首字母)；pypinyin 未装或异常时返回空串，不阻断主流程。"""
    try:
        from pypinyin import pinyin, Style
    except Exception:  # noqa: BLE001 - 缺依赖则退化为「无拼音」，名称仍可用
        return "", ""
    try:
        full = "".join(x[0] for x in pinyin(name, style=Style.NORMAL, strict=False))
        initial = "".join(x[0] for x in pinyin(name, style=Style.FIRST_LETTER, strict=False))
        return full, initial
    except Exception:  # noqa: BLE001
        return "", ""


def get_stock_name(code: str) -> str:
    """本地查股票名称（固定数据，不联网）；查不到返回空串（调用方回退实时）。"""
    try:
        with db.connect(db.FACTORS_DB) as conn:
            row = conn.execute("SELECT name FROM stock_meta WHERE code=?",
                               (str(code).strip(),)).fetchone()
        return row["name"] if row else ""
    except Exception:  # noqa: BLE001
        return ""


def stock_meta_count() -> int:
    """stock_meta 当前条数（调度器据此判断是否需要首次播种）。"""
    try:
        with db.connect(db.FACTORS_DB) as conn:
            return conn.execute("SELECT COUNT(*) AS n FROM stock_meta").fetchone()["n"]
    except Exception:  # noqa: BLE001
        return 0


def all_stock_codes() -> list[str]:
    """本地主数据表里的全部 A 股代码（`stock_meta`）。

    `stock_meta` 由 `refresh_stock_meta()` 每天刷新，数据源是 `stock_zh_a_spot_em`
    （当前在市的 A 股清单）——**刷新成功后它就等于那份清单本身**（退市的会被
    DELETE 掉），所以它同时是「全市场代码表」的本地副本：读它零网络。
    """
    try:
        with db.connect(db.FACTORS_DB) as conn:
            rows = conn.execute("SELECT code FROM stock_meta").fetchall()
        return [str(row["code"]).strip() for row in rows if str(row["code"]).strip()]
    except Exception:  # noqa: BLE001
        return []


def stock_names() -> tuple[dict[str, str], str]:
    """{code: 名称} + 本地表最近更新时刻 —— **本地主数据副本，零网络**。

    `stock_meta` 由 `refresh_stock_meta()` 用「当前在市 A 股清单」差量同步
    （新增 INSERT / 退市 DELETE / 名称变更 UPDATE），所以它就是那份清单的
    本地副本：实测 5931 只、**名称 100% 有**、对库里 5637 只**全覆盖**
    （在线那张 `akshare.stock_info_a_code_name` 实测 5572~5581 行 → 对库里
    缺 57 只，覆盖率 99.0%；缺的 57 只在 ST 判定里会被当成「非 ST」放进来）。

    ⚠️ 这是**快照**：ST 状态最多滞后一天（优先取「最近一次**成功同步**时刻」
    `stock_meta_synced_at`；没有该记录才退回 MAX(updated_at) = 最近一次**改动**时刻）
    → 用它做口径判定时，报告必须写明来源与同步时间（见 `strategies/core/universe.py`）。

    返回 `({}, "")` 表示本地表不可用（调用方据此走在线兜底 / 中止）。
    """
    try:
        with db.connect(db.FACTORS_DB, touch_meta=False) as conn:
            _ensure_stock_meta_table(conn)
            rows = conn.execute("SELECT code,name,updated_at FROM stock_meta").fetchall()
            # 本地表最近一次**成功同步**的时刻（权威口径；没有记录才退回 MAX(updated_at)）
            synced = db.meta_get(conn, "stock_meta_synced_at", "") or ""
        names: dict[str, str] = {}
        changed = ""
        for r in rows:
            code = str(r["code"] or "").strip()
            if not code:
                continue
            names[code] = str(r["name"] or "")
            at = str(r["updated_at"] or "")
            if at > changed:
                changed = at
        return names, (synced or changed)
    except Exception:  # noqa: BLE001
        return {}, ""


def upsert_stock_names(names: dict[str, str]) -> dict:
    """把**在线取到的名称**并入本地主数据表（**取到就存**，别每次重取一遍）。

    为什么需要它：`strategies/core/data.py` 的 ST 名单兜底会联网取
    `akshare.stock_info_a_code_name`（实测冷启动 27~50s）。只放进进程内缓存的话，
    **下次启动又要重取一遍**（用户看到的就是「每次都重新来一遍」）→ 取到就落盘，
    下次本地命中、零网络。

    与 `refresh_stock_meta()` 的分工（**别混**）：
      · `refresh_stock_meta()` = **全量差量同步**（新增 / 退市 DELETE / 改名 /
        拼音回填），数据源 `stock_zh_a_spot_em`（当前在市清单）→ 每日刷新走它；
      · 本函数 = **只并入名称、不删行**，任何「代码→名称」表都能喂（本地表比
        某个来源多出的行保留，删除交给上面的全量同步）。

    返回统计（`upserted` / `inserted` / `updated` / `error`）。
    """
    result = {"upserted": 0, "inserted": 0, "updated": 0, "error": None}
    if not names:
        return result
    now = dt.datetime.now().isoformat(timespec="seconds")
    try:
        with db.connect(db.FACTORS_DB) as conn:
            _ensure_stock_meta_table(conn)
            existing = {str(r["code"]): str(r["name"] or "")
                        for r in conn.execute("SELECT code,name FROM stock_meta").fetchall()}
            for code, name in names.items():
                code = str(code).strip().zfill(6)
                nm = str(name or "").strip().replace(" ", "")
                if len(code) != 6 or not code.isdigit() or not nm:
                    continue
                old = existing.get(code)
                if old is None:
                    full, initial = _to_pinyin(nm)
                    conn.execute(
                        "INSERT INTO stock_meta(code,name,pinyin,pinyin_initial,market,updated_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (code, nm, full, initial, _market_of(code), now))
                    result["inserted"] += 1
                elif old != nm:
                    full, initial = _to_pinyin(nm)
                    if full:
                        # 拼音算得出来才一起改（pypinyin 缺失时别把已有拼音抹成空）
                        conn.execute(
                            "UPDATE stock_meta SET name=?,pinyin=?,pinyin_initial=?,updated_at=? "
                            "WHERE code=?", (nm, full, initial, now, code))
                    else:
                        conn.execute("UPDATE stock_meta SET name=?,updated_at=? WHERE code=?",
                                     (nm, now, code))
                    result["updated"] += 1
            # 名称快照刷新到此刻（本地表现在就是「刚取到的」这份名单）。
            # ⚠️ 单独兜住异常：它在**同一个事务**里，抛异常会让整批写入一起回滚。
            try:
                db.meta_set(conn, "stock_meta_synced_at", now)
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001 - 落盘失败不该拖垮调用方（调用方仍可用内存里的名单）
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    result["upserted"] = result["inserted"] + result["updated"]
    return result


def listing_dates() -> dict[str, str]:
    """{code: 上市日（ISO 日期）} —— **交易所公布的真实上市日**。

    这是「新股/次新股」判定的唯一权威来源（见 `strategies/core/universe.py`）。
    读本地库、零网络；库里没有的票**不在结果里**（调用方按「取不到不判定」处理，
    并显式声明覆盖率，绝不静默当成「老票」）。

    ⚠️ 不要再用 `code_earliest_dates()` 当上市日 —— 那是「库里最早日K」，
    等于本地下载起点（实测 5601 只里 4283 只 = 2021-08-02），不是上市日。
    """
    try:
        with db.connect(db.FACTORS_DB) as conn:
            _ensure_listing_table(conn)
            rows = conn.execute(
                "SELECT code, listing_date FROM stock_listing_dates").fetchall()
        return {str(r["code"]).strip(): str(r["listing_date"])[:10]
                for r in rows
                if str(r["code"]).strip() and r["listing_date"]}
    except Exception:  # noqa: BLE001
        return {}


def listing_dates_info() -> dict:
    """上市日表的规模与最近一次抓取时间（给「数据是否新鲜」用）。"""
    try:
        with db.connect(db.FACTORS_DB) as conn:
            _ensure_listing_table(conn)
            row = conn.execute(
                "SELECT COUNT(*) AS n, MAX(fetched_at) AS at FROM stock_listing_dates"
            ).fetchone()
        return {"count": int(row["n"] or 0), "last_fetched_at": row["at"]}
    except Exception:  # noqa: BLE001
        return {"count": 0, "last_fetched_at": None}


def upsert_listing_dates(mapping: dict[str, str], source: str = "") -> int:
    """写入上市日（`code` 主键 → INSERT OR REPLACE）。返回写入条数。

    上市日是**固定数据**（不会变），所以重复写入无害；`source` 记录来源，
    便于事后核对「这份上市日是哪张表来的」。
    """
    payload = [(str(c).strip(), str(d)[:10], source, db.now_iso())
               for c, d in (mapping or {}).items()
               if str(c).strip() and str(d).strip()]
    if not payload:
        return 0
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_listing_table(conn)
        conn.executemany(
            "INSERT OR REPLACE INTO stock_listing_dates"
            "(code,listing_date,source,fetched_at) VALUES(?,?,?,?)", payload)
    return len(payload)


def search_stocks(query: str, limit: int = 50) -> list[dict]:
    """按代码 / 中文名 / 拼音全拼 / 拼音首字母检索（前端拼音首字母匹配预留接口）。"""
    q = (query or "").strip().lower()
    if not q:
        return []
    like, prefix = f"%{q}%", f"{q}%"
    try:
        with db.connect(db.FACTORS_DB) as conn:
            rows = conn.execute(
                "SELECT code,name,pinyin,pinyin_initial,market FROM stock_meta "
                "WHERE code LIKE ? OR name LIKE ? OR pinyin LIKE ? OR pinyin_initial LIKE ? "
                "ORDER BY (CASE WHEN code LIKE ? THEN 0 "
                "WHEN pinyin_initial LIKE ? THEN 1 WHEN name LIKE ? THEN 2 ELSE 3 END), code "
                "LIMIT ?",
                (like, like, like, prefix, prefix, prefix, like, limit)).fetchall()
        return [{"code": r["code"], "name": r["name"], "pinyin": r["pinyin"],
                 "pinyin_initial": r["pinyin_initial"], "market": r["market"]} for r in rows]
    except Exception:  # noqa: BLE001
        return []


def refresh_stock_meta() -> dict:
    """全量拉一次 A 股列表（akshare），与本地 stock_meta 做差量：

    - 新增的 INSERT、退市的 DELETE、名称变更（极少见）的 UPDATE；
    - **拼音回填**（pinyin 为空但这次算出来了 → UPDATE，见下方 `pinyin_fixed`）；
    - 固定数据只拉一次，之后只有「有新股」才动到库，不每次重拉。

    返回统计 / 错误信息（任一来源失败只降级，不影响其它模块）。
    `pinyin_fixed` 是自愈条数：**装上 pypinyin 后跑一次就能把历史空拼音补齐**，
    不必手工改库（否则拼音搜索会一直空 —— 2026-11-11 就是这个坑）。
    """
    result = {"fetched": 0, "inserted": 0, "deleted": 0, "updated": 0, "error": None}
    try:
        import akshare as ak
    except Exception:  # noqa: BLE001
        result["error"] = "akshare 未安装"
        return result
    try:
        # ⚠️ 必须走 `_ak`（带硬超时）：akshare 内部多数接口**不设 timeout**，
        # 数据源无响应时会长时间阻塞 —— 这个函数在**调度线程**与用户的下载点击
        # 路径上都会跑，卡住就是整个后端卡住。
        # `raise_on_error=True`：保留失败原因（502 / 超时 / 连接失败），
        # 否则错误只会显示成一句「A股列表为空」，查不出根因。
        # 函数内导入：避免与 features.market.service 形成模块级循环依赖。
        from market_service import _ak
        df = _ak(ak.stock_zh_a_spot_em, timeout=120, raise_on_error=True)
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"拉取A股列表失败：{exc}"
        return result
    if df is None or getattr(df, "empty", True):
        result["error"] = "A股列表为空"
        return result
    now = dt.datetime.now().isoformat(timespec="seconds")
    seen: dict[str, tuple] = {}
    for _, row in df.iterrows():
        code = str(row.get("代码") or "").strip()
        name = str(row.get("名称") or "").strip().replace(" ", "")
        if not code or not name:
            continue
        full, initial = _to_pinyin(name)
        seen[code] = (name, full, initial, _market_of(code))
    inserted = deleted = updated = pinyin_fixed = 0
    with db.connect(db.FACTORS_DB) as conn:
        # existing[code] = (name, pinyin, pinyin_initial)
        existing = {r["code"]: (r["name"], r["pinyin"] or "", r["pinyin_initial"] or "")
                    for r in conn.execute(
                        "SELECT code, name, pinyin, pinyin_initial FROM stock_meta").fetchall()}
        for code, (name, full, initial, mkt) in seen.items():
            old = existing.get(code)
            if old is None:
                conn.execute(
                    "INSERT INTO stock_meta(code,name,pinyin,pinyin_initial,market,updated_at) "
                    "VALUES(?,?,?,?,?,?)", (code, name, full, initial, mkt, now))
                inserted += 1
            elif old[0] != name:
                conn.execute(
                    "UPDATE stock_meta SET name=?,pinyin=?,pinyin_initial=?,market=?,updated_at=? "
                    "WHERE code=?", (name, full, initial, mkt, now, code))
                updated += 1
            elif full and old[1] != full:
                # ⚠️ **拼音自愈**（不能省）：pypinyin 曾经缺失时，播种写进去的是空串，
                # 而这里原本只有「名称变更」才 UPDATE —— 于是**装上 pypinyin 后重跑刷新
                # 也补不回来**，拼音搜索会一直返回空（表现：输入拼音没有联想、也跳不过去）。
                # 2026-11-11 实测：5928 行拼音 100% 为空，就是这么来的。
                # `full and ...`：只有真算出拼音时才比对 —— pypinyin 仍缺失时不做无意义写入。
                conn.execute(
                    "UPDATE stock_meta SET name=?,pinyin=?,pinyin_initial=?,market=?,updated_at=? "
                    "WHERE code=?", (name, full, initial, mkt, now, code))
                pinyin_fixed += 1
        gone = [c for c in existing if c not in seen]
        if gone:
            conn.executemany("DELETE FROM stock_meta WHERE code=?", [(c,) for c in gone])
            deleted = len(gone)
        # 本地表最近一次**成功同步**的时刻 —— 名称快照的权威时间戳。
        # 为什么不用 `MAX(updated_at)`：那只是「最近一次新增/改名」的时刻，
        # 没改名没新股的日子它会一直停在旧值 → 报告里会把「今天同步过」说成
        # 「N 天前同步过」（宁可说旧，不可说新）。
        # ⚠️ 这里必须单独兜住异常：它在**同一个事务**里，抛异常会让整次刷新的
        #   写入一起回滚（表都更了、时刻没记上 → 快照时间说旧，无害；
        #   反过来表没更成功却崩了 → 每天都白刷一次）。
        try:
            db.meta_set(conn, "stock_meta_synced_at", now)
        except Exception:  # noqa: BLE001
            pass
    result.update(fetched=len(seen), inserted=inserted, deleted=deleted,
                  updated=updated, pinyin_fixed=pinyin_fixed)
    return result


def init_db() -> None:
    """建齐股价相关表：当前年份的日 K 分片 + 因子库 + 指数库。"""
    with db.connect(db.bars_db(dt.date.today().year)) as conn:
        _ensure_bars_table(conn)
    with db.connect(db.INDEX_DB) as conn:
        _ensure_index_table(conn)
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_lockup_table(conn)
        _ensure_stock_meta_table(conn)
        _ensure_listing_table(conn)
        conn.executescript("""
        -- 复权因子：只存 hfq_factor（基准为「上市首日」，历史值不随新的除权变化）。
        -- qfq_factor 以「最新日」为基准、每天都在变，存下来等于又把会变的数据请回来，故不存。
        CREATE TABLE IF NOT EXISTS adjust_factors (
          code TEXT NOT NULL,
          ex_date TEXT NOT NULL,
          hfq_factor REAL NOT NULL,
          source TEXT NOT NULL DEFAULT '',
          fetched_at TEXT NOT NULL,
          PRIMARY KEY(code, ex_date)
        ) WITHOUT ROWID;
        -- 除权除息明细：审计因子、对拍口径、计算税后真实持仓成本。
        -- 送股 / 转增 / 派息均为「每 10 股」口径（与数据源一致）。
        """ + _SHARE_CAPITAL_TABLE + """
        CREATE TABLE IF NOT EXISTS dividends (
          code TEXT NOT NULL,
          ex_date TEXT NOT NULL,
          announce_date TEXT,
          record_date TEXT,
          bonus_per_10 REAL,
          transfer_per_10 REAL,
          cash_per_10 REAL,
          progress TEXT NOT NULL DEFAULT '',
          source TEXT NOT NULL DEFAULT '',
          fetched_at TEXT NOT NULL,
          PRIMARY KEY(code, ex_date)
        ) WITHOUT ROWID;
        """)


# --------------------------------------------------------------------------- #
# 行情读写（按年分片）
# --------------------------------------------------------------------------- #
def latest_bar_date(code: str, adjust: str = "raw") -> str | None:
    """最近一条日 K 的日期：从最新的分片往前找，找到即返回。"""
    store_adjust = _store_adjust(adjust)
    for year in reversed(_shard_years()):
        with db.connect(db.bars_db(year)) as conn:
            row = conn.execute(
                "SELECT MAX(trade_date) AS d FROM daily_bars WHERE code=? AND adjust=?",
                (code, store_adjust),
            ).fetchone()
        if row and row["d"]:
            return row["d"]
    return None


def earliest_bar_date(code: str, adjust: str = "raw") -> str | None:
    """最早一条日 K 的日期：从最老的分片往后找，找到即返回；没有数据返回 None。

    用来判断「这只股票还有没有更老的历史可抓」：若最早一条已经晚于某个分界日，
    说明它是在那之后才上市的，再往回抓只会拿到空结果。
    """
    store_adjust = _store_adjust(adjust)
    for year in _shard_years():
        with db.connect(db.bars_db(year)) as conn:
            row = conn.execute(
                "SELECT MIN(trade_date) AS d FROM daily_bars WHERE code=? AND adjust=?",
                (code, store_adjust),
            ).fetchone()
        if row and row["d"]:
            return row["d"]
    return None


def code_date_spans(adjust: str = "raw") -> tuple[dict[str, str], dict[str, str]]:
    """**一次性**取回每只已下载股票的 (最新日 K 日期, 最早日 K 日期)。

    两个口径读的是同一批行，分开跑等于把全表扫两遍（实测各 ~1.1 秒，
    而「单日策略日期上下文」两个都要 → 白等一倍）。故合并成一个
    `GROUP BY code` 聚合，一次扫描同时给出两端，跨分片再取全局最大 / 最小。

    不能逐只调 `latest_bar_date` / `earliest_bar_date`——那是「按 code 查、
    逐分片回溯」，几千只股票会退化成几十万次开库。
    """
    store_adjust = _store_adjust(adjust)
    latest: dict[str, str] = {}
    earliest: dict[str, str] = {}
    for year in _shard_years():
        with db.connect(db.bars_db(year)) as conn:
            for row in conn.execute(
                "SELECT code, MAX(trade_date) AS d, MIN(trade_date) AS e FROM daily_bars "
                "WHERE adjust=? GROUP BY code", (store_adjust,)):
                code = row["code"]
                day = row["d"]
                if day and (code not in latest or day > latest[code]):
                    latest[code] = day
                first = row["e"]
                if first and (code not in earliest or first < earliest[code]):
                    earliest[code] = first
    return latest, earliest


def code_latest_dates(adjust: str = "raw") -> dict[str, str]:
    """**一次性**取回每只已下载股票的最新日 K 日期 {code: YYYY-MM-DD}。

    实现见 `code_date_spans`（一次扫描同时算两端，这里只取 latest 一半）。
    成本是一次全表扫描，因此调用方请勿高频调用（见 download_service 的缓存）。
    """
    return code_date_spans(adjust)[0]


def code_earliest_dates(adjust: str = "raw") -> dict[str, str]:
    """**一次性**取回每只已下载股票的最早日 K 日期 {code: YYYY-MM-DD}。

    `code_latest_dates` 的对偶版本，实现同样见 `code_date_spans`。
    成本是一次全表扫描，调用方需自行缓存。
    """
    return code_date_spans(adjust)[1]


# ---- 批量特征辅助（回测范围「排除特征」筛选用；进程内缓存，避免每次提交全库扫描）----
_LATEST_CLOSE_CACHE: dict = {"at": 0.0, "map": {}}


def bulk_latest_close(ttl: int = 3600) -> dict[str, float]:
    """每只已下载股票**最新交易日**的收盘价 {code: close}（raw 口径）。

    用「(code, trade_date) IN (SELECT code, MAX(trade_date) ...)」一次性取各股最新收盘，
    全库只扫一遍；结果进程内缓存 `ttl` 秒。

    ⚠️ 「最新」= **今天**。拿它去筛历史样本就是前视偏差 —— 回测范围「微盘股」已改用
    `bulk_close_at(day)`（区间起点口径）。这里只适合「当下行情」类查询。
    """
    now = time.time()
    if _LATEST_CLOSE_CACHE["map"] and now - _LATEST_CLOSE_CACHE["at"] < ttl:
        return _LATEST_CLOSE_CACHE["map"]
    out: dict[str, float] = {}
    adj = _store_adjust("raw")
    for year in _shard_years():
        with db.connect(db.bars_db(year)) as conn:
            for code, close in conn.execute(
                "SELECT code, close FROM daily_bars WHERE (code, trade_date) IN "
                "(SELECT code, MAX(trade_date) FROM daily_bars WHERE adjust=? "
                "GROUP BY code)", (adj,)):
                if close is not None:
                    out[code] = float(close)
    _LATEST_CLOSE_CACHE["at"] = now
    _LATEST_CLOSE_CACHE["map"] = out
    return out


# 「某日收盘价」缓存：{day: {"at": ts, "map": {code: close}}}
_CLOSE_AT_CACHE: dict = {}


# 「区间内根数」缓存：{(start, end, adjust): {"at": ts, "map": {code: n}}}
_BAR_COUNT_CACHE: dict = {}


def count_bars(start: str, end: str, adjust: str = "raw", ttl: int = 600) -> dict[str, int]:
    """每只票在 [start, end] 区间内的 K 线根数 {code: n}。

    给「这只票在区间内够不够数据」提供**事实**；口径判断（够不够、算不算可注入）
    属股票池层（`strategies/core/universe.py`），这里不做任何取舍。

    ⚠️ 行数口径与 `load_bars` 一致：复权只缩放价格、不改行数（见 `load_bars`）。
    但**不做指纹校验**（`list_bars` 会逐票校验）→ 被判定为「被篡改」的票这里仍会计数，
    而上层取数时会拒绝它 —— 两边最终都不参与，不影响结果。
    """
    start = str(start or "")[:10]
    end = str(end or "")[:10]
    if not start or not end:
        return {}
    store_adj = _store_adjust(adjust)
    key = (start, end, store_adj)
    now = time.time()
    ent = _BAR_COUNT_CACHE.get(key)
    if ent and now - ent["at"] < ttl:
        return ent["map"]
    out: dict[str, int] = {}
    y0, y1 = int(start[:4]), int(end[:4])
    for year in _shard_years():
        if year < y0 or year > y1:
            continue
        with db.connect(db.bars_db(year)) as conn:
            for row in conn.execute(
                "SELECT code, COUNT(*) AS n FROM daily_bars "
                "WHERE adjust=? AND trade_date>=? AND trade_date<=? GROUP BY code",
                (store_adj, start, end),
            ):
                code = row["code"]
                out[code] = out.get(code, 0) + int(row["n"])
    _BAR_COUNT_CACHE[key] = {"at": now, "map": out}
    return out


def bulk_close_at(day: str, lookback_days: int = 90, ttl: int = 3600) -> dict[str, float]:
    """每只票在 day（含）之前**最近一个交易日**的收盘价 {code: close}（raw 口径）。

    给回测范围「微盘股」按**区间起点**市值判定用（point-in-time）。

    为什么不能用 `bulk_latest_close()`：
      · 最新收盘价 = **今天**的价格 → 用「今天的市值」去筛整段历史是**前视偏差**
        （后来跌成微盘的票被整段剔除，连它过去那段大涨一起消失）；
      · 而且市值 = 今日收盘价 × 最新股本 → **天天变** → 同一区间今天跑和明天跑
        得到不同的池子、不同的净值（实测同参数两次跑差 10 倍）。

    只扫 [day-lookback_days, day] 覆盖到的分片：交易日连续，正常停牌也能取到；
    长期停牌 / 尚未上市的票在窗口内没有 K 线 → **不在结果里**（调用方按
    「数据缺失不判定」处理，不会被误当成微盘股剔掉）。
    """
    day = str(day or "")[:10]
    if not day:
        return {}
    now = time.time()
    ent = _CLOSE_AT_CACHE.get(day)
    if ent and now - ent["at"] < ttl:
        return ent["map"]
    try:
        lo = (dt.date.fromisoformat(day) - dt.timedelta(days=int(lookback_days))).isoformat()
    except (TypeError, ValueError):
        lo = day
    out: dict[str, float] = {}
    adj = _store_adjust("raw")
    y0, y1 = int(lo[:4]), int(day[:4])
    for year in _shard_years():
        if year < y0 or year > y1:
            continue
        with db.connect(db.bars_db(year)) as conn:
            # ORDER BY code, trade_date → 同 code 后面的行覆盖前面的，
            # 最终留下窗口内**最后一个交易日**的收盘价。
            for row in conn.execute(
                "SELECT code, close FROM daily_bars WHERE adjust=? "
                "AND trade_date>=? AND trade_date<=? ORDER BY code, trade_date",
                (adj, lo, day),
            ):
                if row["close"] is not None:
                    out[row["code"]] = float(row["close"])
    _CLOSE_AT_CACHE[day] = {"at": now, "map": out}
    return out


def _digest_is_broken(conn, code: str) -> bool:
    """该股**既有**指纹是否已不匹配（供写入前判定）。无指纹记录时视为正常。

    没有指纹记录说明是首次写入或已由 `ensure_digests()` 补齐，不应阻拦；
    有记录且校验不通过，说明数据已被外部改过。
    """
    conn.execute(_DIGEST_SQL)
    if conn.execute("SELECT 1 FROM _digests WHERE code=?", (code,)).fetchone() is None:
        return False
    return not verify_digest(conn, code)["ok"]


def repair_digests(dry_run: bool = True) -> dict:
    """把「指纹与数据不一致」的记录按当前数据重算为新基线。

    背景：某次批量增量同步（`source='腾讯证券'`）写完数据后没刷指纹，导致大量
    (代码, 年份分片) 的指纹停在旧行数 / 旧内容，`load_bars` 一路抛 `UntrustedDataError`。
    这些数据出自项目自己的可信管道（腾讯行情），**非外部篡改**，故可用
    「当前数据 = 新基线」的方式修复，而不必逐票重抓（5500+ 只不现实）。

    覆盖三类失配：缺指纹、行数不一致、内容指纹不一致；算法版本落后也一并重算升级。
    `dry_run=True` 只统计、不落库（默认），`False` 才逐个 `refresh_digest`。

    返回 `{dry_run, count, by_year, items:[{code,year,reason}], updated:[...]}`。
    """
    affected: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    by_year: dict[int, int] = {}
    for year in _shard_years():
        with db.connect(db.bars_db(year)) as conn:
            codes = [r["code"] for r in conn.execute(
                "SELECT DISTINCT code FROM daily_bars ORDER BY code")]
            for code in codes:
                chk = verify_digest(conn, code)
                if chk["ok"]:
                    continue
                affected.append({"code": code, "year": year,
                                 "reason": chk.get("reason") or "指纹不一致"})
                by_year[year] = by_year.get(year, 0) + 1
                if not dry_run:
                    res = refresh_digest(conn, code)
                    updated.append({"code": code, "year": year,
                                    "rows": res.get("rows", 0)})
    return {"dry_run": dry_run, "count": len(affected), "by_year": by_year,
            "items": affected, "updated": updated}


def _bad_bar(bar: dict[str, Any]) -> str:
    """返回该柱不可入库的原因；空串 = 合法。

    bug-04（测试夹具污染生产库）的教训：一根「只有 close、O/H/L/V 全空」的柱
    足以同时打坏两张脸 —— 前端图表价格刻度被撑到负值（红烛从图例顶贯到绘图区底）、
    筹码分布全分箱 NaN（turnover 缺失沿衰减累积传染）-> JSON 序列化直接 500。
    所以在写入的门口拒收：缺任一 O/H/L/C、或有非正价格，一律不入库。
    """
    for key in ("open", "high", "low", "close"):
        v = bar.get(key)
        if v is None:
            return "缺少 " + key
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return key + " 不是数值"
        if math.isnan(fv) or math.isinf(fv) or fv <= 0:
            return key + " 非正数"
    if float(bar["high"]) < float(bar["low"]):
        return "high < low"
    # 一致性：开收盘必须落在当日高低区间内。bug-04 续集实测过上游字段错位 ——
    # 腾讯接口曾对 000001 的 177 个交易日返回 close=8888.0 而 O/H/L 正常，
    # 「非正数/缺字段」那两条校验全都放行，污染直接进了库（后复权与策略回测全被带偏）。
    lo, hi = float(bar["low"]), float(bar["high"])
    for key in ("open", "close"):
        v = float(bar[key])
        if v < lo * 0.99 or v > hi * 1.01:
            return "%s=%.4f 越出当日区间 [%.4f, %.4f]" % (key, v, lo, hi)
    return ""


def upsert_bars(code: str, bars: list[dict[str, Any]], adjust: str = "raw",
                source: str = "", validate: bool = True) -> int:
    """写入日 K：按年份分组，路由到对应的分片库（主键保证同口径同日覆盖）。

    `validate=True`（默认）时跳过缺 O/H/L/C 或价格非正的柱（见 `_bad_bar`）；
    单元测试里故意写「只有 close」的夹具柱时请显式传 `validate=False`。

    ⚠️ **写入前先判定旧指纹：已损坏则不重算**。
    增量写入只覆盖「有数据的那几天」，若此时直接重算指纹，会把**本次没覆盖到的
    历史改动**一并纳入新基线，等于**洗白篡改**——「改历史 + 等一次日常同步」
    之后便再也检不出来。保留旧指纹后，读取仍会报「行数 / 内容不一致」，
    从而继续触发全量重拉修复。
    """
    store_adjust = _store_adjust(adjust)
    fetched_at = db.now_iso()
    grouped: dict[int, list[tuple]] = {}
    for bar in bars:
        day = str(bar.get("date") or "")[:10]
        if not day:
            continue
        if validate and _bad_bar(bar):
            continue
        grouped.setdefault(_year_of(day), []).append((
            code, day, store_adjust, bar.get("open"), bar.get("high"), bar.get("low"),
            bar.get("close"), _to_hand_volume(bar.get("volume"), bar.get("amount"), bar.get("close")), bar.get("amount"), bar.get("amplitude"),
            bar.get("change_pct"), bar.get("change_amount"), bar.get("turnover"),
            fetched_at, source,
        ))
    total = 0
    for year, rows in grouped.items():
        with db.connect(db.bars_db(year)) as conn:
            _ensure_bars_table(conn)
            affected = {row[0] for row in rows}
            # 判定必须在写入**之前**：此刻行数仍是写入前的，才能与旧指纹正确比对
            broken = {item for item in affected if _digest_is_broken(conn, item)}
            conn.executemany(_BARS_INSERT, rows)    # 单事务批量写入
            for item in affected:
                if item in broken:
                    continue                        # 保留旧指纹，让问题继续暴露
                refresh_digest(conn, item)          # 正常：只重算本次涉及的股票
        total += len(rows)
    return total


def overwrite_bars(code: str, bars: list[dict[str, Any]], adjust: str = "raw",
                   source: str = "", validate: bool = True) -> dict[str, int]:
    """用给定数据**整体替换**某股某口径的日 K。

    与 `upsert_bars` 的区别：upsert 只写「有数据的那些天」，库里多出来的旧行**不会被动**；
    本函数在写入后删除各分片中**不在新数据日期集合内**的旧行（含该股完全没覆盖到的年份），
    因此能修复「历史区间被改动」——增量同步碰不到老日期，只有整体替换才还原得了。

    先写后删：即使中途失败也不会出现「删了却没能补上」的空窗。
    返回写入 / 删除行数，便于调用方判断修复效果。
    """
    store_adjust = _store_adjust(adjust)
    fetched_at = db.now_iso()
    grouped: dict[int, list[tuple]] = {}
    for bar in bars:
        day = str(bar.get("date") or bar.get("trade_date") or "")[:10]
        if not day:
            continue
        if validate and _bad_bar(bar):
            continue
        grouped.setdefault(_year_of(day), []).append((
            code, day, store_adjust, bar.get("open"), bar.get("high"), bar.get("low"),
            bar.get("close"), _to_hand_volume(bar.get("volume"), bar.get("amount"), bar.get("close")), bar.get("amount"), bar.get("amplitude"),
            bar.get("change_pct"), bar.get("change_amount"), bar.get("turnover"),
            fetched_at, source,
        ))

    written = removed = 0
    for year, rows in grouped.items():
        days = sorted({row[1] for row in rows})
        with db.connect(db.bars_db(year)) as conn:
            _ensure_bars_table(conn)
            conn.executemany(_BARS_INSERT, rows)
            written += len(rows)
            placeholders = ",".join("?" * len(days))
            removed += conn.execute(
                f"DELETE FROM daily_bars WHERE code=? AND adjust=?"
                f" AND trade_date NOT IN ({placeholders})",
                (code, store_adjust, *days)).rowcount
            refresh_digest(conn, code)

    # 新数据完全没有覆盖到的年份：该股在这些分片里的旧行同样属于「应被替换掉」的部分
    for year in _shard_years():
        if year in grouped:
            continue
        with db.connect(db.bars_db(year)) as conn:
            _ensure_bars_table(conn)
            removed += conn.execute(
                "DELETE FROM daily_bars WHERE code=? AND adjust=?",
                (code, store_adjust)).rowcount
            refresh_digest(conn, code)
    return {"written": written, "removed": removed}


def ensure_digests() -> dict:
    """为尚无指纹、或指纹版本落后的股票重算一次。

    版本升级（`DIGEST_VERSION` 递增，例如本次把参与字段从 6 个价格列扩到全部行情列）后，
    老指纹无法与新算法比对，会**整体误判成「被篡改」**，因此启动时必须按当前算法重建一次。
    """
    created = upgraded = 0
    for year in _shard_years():
        with db.connect(db.bars_db(year)) as conn:
            _ensure_bars_table(conn)
            known = {row["code"]: row["version"] for row in
                     conn.execute("SELECT code, version FROM _digests")}
            for row in conn.execute("SELECT DISTINCT code FROM daily_bars"):
                code = row["code"]
                if code not in known:
                    refresh_digest(conn, code)
                    created += 1
                elif known[code] != DIGEST_VERSION:
                    refresh_digest(conn, code)
                    upgraded += 1
    return {"created": created, "upgraded": upgraded, "version": DIGEST_VERSION}


def list_bars(code: str, start: str | None = None, end: str | None = None,
              adjust: str = "raw", verify: bool = True,
              fields: list[str] | None = None) -> list[dict[str, Any]]:
    """按**存储口径**读取原始价；跨年自动逐库查询后合并排序。复权价请用 load_bars()。

    `verify=True`（默认）时先比对按股指纹：不一致说明数据被改动过，
    此时**抛出 `UntrustedDataError` 拒绝返回**，不把可疑数据交给上层计算。

    `fields`（第 22 项）：只读这些**行情列**，显著减少从磁盘取的列数与
    pandas 要构造的数组宽度。原实现恒为 `SELECT *`（15 列），而调用方
    （策略 / recommend）几乎都只要 `close` 1 列 —— 多读的 14 列既费IO 又让
    `pd.DataFrame` 多分配十几次。`trade_date` / `adjust` 是**元信息**，始终读取，
    否则上层无法建索引、也无法标注口径。给 `None`（默认）时行为与从前完全一致。

    ⚠️ 指纹校验仍需**全 13 列**（checksum 按 `_DIGEST_SELECT` 定义），因此
    下推 `fields` 省不掉那一遍 —— 那一遍要靠 `verified_cache` 之类的机制处理。
    """
    store_adjust = _store_adjust(adjust)
    if fields:
        want = [c.strip() for c in fields if c and c.strip()]
        cols = [c for c in ("trade_date", "adjust") if c not in want]
        cols += [c for c in want if c not in cols]
        select = ",".join(cols)
    else:
        select = "*"
    sql = f"SELECT {select} FROM daily_bars WHERE code=? AND adjust=?"
    params: list[Any] = [code, store_adjust]
    if start:
        sql += " AND trade_date>=?"
        params.append(str(start)[:10])
    if end:
        sql += " AND trade_date<=?"
        params.append(str(end)[:10])

    # 只在「区间可能涉及、且确实存在的分片」上查询，避免无谓开库
    available = _shard_years()
    if start and end:
        years = [y for y in available if _year_of(start) <= y <= _year_of(end)]
    elif start:
        years = [y for y in available if y >= _year_of(start)]
    elif end:
        years = [y for y in available if y <= _year_of(end)]
    else:
        years = available

    rows: list[dict[str, Any]] = []
    for year in years:
        with db.connect(db.bars_db(year)) as conn:
            if verify:
                check = verify_digest(conn, code)
                if not check["ok"]:
                    raise UntrustedDataError(code, check["reason"] or "指纹不一致")
            rows.extend(dict(row) for row in conn.execute(sql + " ORDER BY trade_date", params))
    rows.sort(key=lambda item: item["trade_date"])
    return rows


# --------------------------------------------------------------------------- #
# 指数行情（独立表、独立库）—— 指数**不是股票**
# --------------------------------------------------------------------------- #
# 为什么单独一张表，而不是塞进 daily_bars：
#   ① daily_bars 的主键是 (code, trade_date, adjust)，**没有品种字段** → 上证指数
#      000001 与平安银行 000001 主键完全相同，混存会 `INSERT OR REPLACE` 互相覆盖；
#   ② `strategies/core/data.py::list_universe_codes` 直接返回 daily_bars 的**全部**
#      code —— 指数若在里面，会被当成一只**股票**进回测池（`_board_key("000001")`
#      判成主板，ST / 微盘过滤都过得了，甚至可能被选股选中去下单）；
#   ③ 指数没有复权概念（`adjust` 列无意义）、也没有换手率 / 振幅 → 列集与个股不同。
# 代价：多一个库文件。收益：品种边界是**物理**的，不靠「代码长什么样」的隐式约定。
#
# code 命名空间：统一带市场前缀（`sh000001` / `sz399001` / `sh000300`），
# 与个股的 6 位裸数字**永不冲突**。
_INDEX_TABLE = """
CREATE TABLE IF NOT EXISTS index_bars (
  code       TEXT NOT NULL,          -- 带市场前缀，如 sh000001
  trade_date TEXT NOT NULL,
  open REAL, high REAL, low REAL, close REAL,
  volume REAL, amount REAL,
  change_pct REAL,
  fetched_at TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(code, trade_date)
) WITHOUT ROWID;
"""
_INDEX_INSERT = """INSERT OR REPLACE INTO index_bars(
  code,trade_date,open,high,low,close,volume,amount,change_pct,fetched_at,source)
  VALUES(?,?,?,?,?,?,?,?,?,?,?)"""

# 指数的按股指纹：与个股**同一套算法**（`_checksum` + `crypto.sign`），
# 只是参与字段与存储表不同 —— 不另写一份校验逻辑（那才会「两个数、两边都不报错」）。
_INDEX_DIGEST_SQL = """
CREATE TABLE IF NOT EXISTS _index_digests (
  code       TEXT NOT NULL PRIMARY KEY,
  rows       INTEGER NOT NULL,
  first_date TEXT NOT NULL,
  last_date  TEXT NOT NULL,
  checksum   TEXT NOT NULL,
  version    INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
) WITHOUT ROWID;
"""
_INDEX_DIGEST_FIELDS = ("trade_date", "open", "high", "low", "close",
                        "volume", "amount", "change_pct", "source")
# 指纹算法版本：参与字段或序列化方式一变就必须 +1（否则新旧摘要无法比对）
_INDEX_DIGEST_VERSION = 1


def _ensure_index_table(conn) -> None:
    conn.execute(_INDEX_TABLE)
    conn.execute(_INDEX_DIGEST_SQL)


def _index_digest_rows(conn, code: str):
    return list(conn.execute(
        "SELECT " + ",".join(_INDEX_DIGEST_FIELDS) +
        " FROM index_bars WHERE code=? ORDER BY trade_date", (code,)))


def refresh_index_digest(conn, code: str) -> dict[str, Any]:
    """重算并写入某条指数的指纹。"""
    conn.execute(_INDEX_DIGEST_SQL)
    rows = _index_digest_rows(conn, code)
    if not rows:
        conn.execute("DELETE FROM _index_digests WHERE code=?", (code,))
        return {"code": code, "rows": 0}
    item = {
        "code": code,
        "rows": len(rows),
        "first_date": rows[0]["trade_date"],
        "last_date": rows[-1]["trade_date"],
        "checksum": _checksum(rows),
        "version": _INDEX_DIGEST_VERSION,
        "updated_at": db.now_iso(),
    }
    conn.execute("""INSERT OR REPLACE INTO _index_digests
      (code,rows,first_date,last_date,checksum,version,updated_at)
      VALUES(:code,:rows,:first_date,:last_date,:checksum,:version,:updated_at)""", item)
    return {"code": code, "rows": len(rows)}


def verify_index_digest(conn, code: str) -> dict[str, Any]:
    """比对指数指纹；不一致说明数据被改动过（调用方据此拒绝返回）。"""
    conn.execute(_INDEX_DIGEST_SQL)
    recorded = conn.execute("SELECT * FROM _index_digests WHERE code=?", (code,)).fetchone()
    rows = _index_digest_rows(conn, code)
    if recorded is None:
        return {"code": code, "ok": not rows, "recorded": None,
                "actual_rows": len(rows),
                "reason": "缺少指纹记录" if rows else ""}
    problems: list[str] = []
    stored_version = recorded["version"] if "version" in recorded.keys() else 0
    if stored_version != _INDEX_DIGEST_VERSION:
        problems.append("指纹算法版本 v%d → 需升级到 v%d"
                        % (stored_version, _INDEX_DIGEST_VERSION))
    elif recorded["rows"] != len(rows):
        problems.append("行数 %s → %s" % (recorded["rows"], len(rows)))
    elif recorded["checksum"] != _checksum(rows):
        problems.append("内容指纹不一致")
    return {"code": code, "ok": not problems, "recorded": dict(recorded),
            "actual_rows": len(rows), "reason": "；".join(problems)}


def upsert_index_bars(code: str, bars: list[dict[str, Any]],
                       source: str = "") -> int:
    """写入某条指数的日 K（同日覆盖）。

    与个股的 `upsert_bars` 的差别：
      * **不按年分片**（指数序列短：一条 30 年也就 7500 行，单表足够）；
      * **没有 adjust 口径**（指数没有复权概念）；
      * **不做 OHLC 一致性校验**（`_bad_bar` 那套是给个股用的：它挡的是
        「字段错位 / 脏夹具」；指数数据源字段少、偶有缺失是常态，
        校验过严会把整条指数挡在门外 —— 但**价格必须为正**这一条保留）。
    """
    key = str(code).strip()
    if not key:
        return 0
    fetched_at = db.now_iso()
    rows = []
    for bar in bars:
        day = str(bar.get("date") or bar.get("trade_date") or "")[:10]
        if not day:
            continue
        close = bar.get("close")
        try:
            close = float(close)
        except (TypeError, ValueError):
            continue
        if not (close > 0) or math.isnan(close) or math.isinf(close):
            continue                     # 指数收盘价必须为正，否则整条序列不可用
        rows.append((key, day, bar.get("open"), bar.get("high"), bar.get("low"),
                     close, bar.get("volume"), bar.get("amount"),
                     bar.get("change_pct"), fetched_at, source))
    if not rows:
        return 0
    with db.connect(db.INDEX_DB) as conn:
        _ensure_index_table(conn)
        conn.executemany(_INDEX_INSERT, rows)
        refresh_index_digest(conn, key)
    return len(rows)


def list_index_bars(code: str, start: str | None = None, end: str | None = None,
                     fields: list[str] | None = None,
                     verify: bool = True) -> list[dict[str, Any]]:
    """读取某条指数的日 K（按日期升序）。

    `verify=True`（默认）时先比对按股指纹：不一致就抛 `UntrustedDataError`，
    与个股行情同一口径（错误数据不可接受）。
    """
    key = str(code).strip()
    if not key:
        return []
    if fields:
        want = [c.strip() for c in fields if c and c.strip()]
        cols = [c for c in ("trade_date",) if c not in want]
        cols += [c for c in want if c not in cols]
        select = ",".join(cols)
    else:
        select = "*"
    sql = f"SELECT {select} FROM index_bars WHERE code=?"
    params: list[Any] = [key]
    if start:
        sql += " AND trade_date>=?"
        params.append(str(start)[:10])
    if end:
        sql += " AND trade_date<=?"
        params.append(str(end)[:10])
    with db.connect(db.INDEX_DB) as conn:
        _ensure_index_table(conn)
        if verify:
            check = verify_index_digest(conn, key)
            if not check["ok"]:
                raise UntrustedDataError(key, check["reason"] or "指纹不一致")
        rows = [dict(row) for row in conn.execute(sql + " ORDER BY trade_date", params)]
    return rows


def overwrite_index_bars(code: str, bars: list[dict[str, Any]],
                         source: str = "") -> dict[str, int]:
    """用给定数据**整体替换**某条指数的日 K（修复「历史区间被改动」用）。

    与个股 `overwrite_bars` 同一思路：写入后删除「不在新数据日期集合内」的旧行，
    只有整体替换才能还原被改动过的历史区间（增量同步碰不到老日期）。
    先写后删：中途失败也不会出现「删了却没补上」的空窗。
    """
    key = str(code).strip()
    if not key:
        return {"written": 0, "removed": 0}
    written = 0
    with db.connect(db.INDEX_DB) as conn:
        _ensure_index_table(conn)
        payload = []
        for bar in bars:
            day = str(bar.get("date") or bar.get("trade_date") or "")[:10]
            if not day:
                continue
            close = bar.get("close")
            try:
                close = float(close)
            except (TypeError, ValueError):
                continue
            if not (close > 0) or math.isnan(close) or math.isinf(close):
                continue
            payload.append((key, day, bar.get("open"), bar.get("high"), bar.get("low"),
                            close, bar.get("volume"), bar.get("amount"),
                            bar.get("change_pct"), db.now_iso(), source))
        if payload:
            conn.executemany(_INDEX_INSERT, payload)
            written = len(payload)
            days = sorted({row[1] for row in payload})
            placeholders = ",".join("?" * len(days))
            removed = conn.execute(
                f"DELETE FROM index_bars WHERE code=? AND trade_date NOT IN ({placeholders})",
                (key, *days)).rowcount
        else:
            removed = conn.execute("DELETE FROM index_bars WHERE code=?", (key,)).rowcount
        refresh_index_digest(conn, key)
    return {"written": written, "removed": removed}


def index_codes() -> list[str]:
    """本地已落盘的指数代码（升序）。"""
    if not db.INDEX_DB.exists():
        return []
    with db.connect(db.INDEX_DB) as conn:
        _ensure_index_table(conn)
        return [row["code"] for row in conn.execute(
            "SELECT DISTINCT code FROM index_bars ORDER BY code")]


def index_date_spans() -> dict[str, tuple[str, str]]:
    """每条指数的 (最早日, 最近日)。"""
    out: dict[str, tuple[str, str]] = {}
    if not db.INDEX_DB.exists():
        return out
    with db.connect(db.INDEX_DB) as conn:
        _ensure_index_table(conn)
        for row in conn.execute(
                "SELECT code, MIN(trade_date) AS f, MAX(trade_date) AS l "
                "FROM index_bars GROUP BY code ORDER BY code"):
            out[row["code"]] = (row["f"], row["l"])
    return out


def index_bar_count(code: str) -> int:
    """某条指数的日 K 根数。"""
    if not db.INDEX_DB.exists():
        return 0
    with db.connect(db.INDEX_DB) as conn:
        _ensure_index_table(conn)
        row = conn.execute("SELECT COUNT(*) AS n FROM index_bars WHERE code=?",
                           (str(code).strip(),)).fetchone()
    return int(row["n"]) if row else 0


# --------------------------------------------------------------------------- #
# 复权因子与除权除息明细（独立库）
# --------------------------------------------------------------------------- #
def upsert_factors(code: str, rows: list[dict[str, Any]], source: str = "") -> int:
    fetched_at = db.now_iso()
    payload = [
        (code, item["ex_date"], item["hfq_factor"], source, fetched_at)
        for item in rows if item.get("ex_date") and item.get("hfq_factor") is not None
    ]
    if not payload:
        return 0
    with db.connect(db.FACTORS_DB) as conn:
        conn.executemany("""INSERT OR REPLACE INTO adjust_factors(
          code,ex_date,hfq_factor,source,fetched_at) VALUES(?,?,?,?,?)""", payload)
    return len(payload)


def list_factors(code: str) -> list[dict[str, Any]]:
    """按除权日**升序**返回复权因子（便于对交易日做前向填充）。"""
    with db.connect(db.FACTORS_DB) as conn:
        rows = conn.execute(
            "SELECT * FROM adjust_factors WHERE code=? ORDER BY ex_date", (code,)
        ).fetchall()
    return [dict(row) for row in rows]


def upsert_dividends(code: str, rows: list[dict[str, Any]], source: str = "") -> int:
    fetched_at = db.now_iso()
    payload = [
        (code, item["ex_date"], item.get("announce_date") or None,
         item.get("record_date") or None, item.get("bonus_per_10"),
         item.get("transfer_per_10"), item.get("cash_per_10"),
         str(item.get("progress") or ""), source, fetched_at)
        for item in rows if item.get("ex_date")
    ]
    if not payload:
        return 0
    with db.connect(db.FACTORS_DB) as conn:
        conn.executemany("""INSERT OR REPLACE INTO dividends(
          code,ex_date,announce_date,record_date,bonus_per_10,transfer_per_10,
          cash_per_10,progress,source,fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?)""", payload)
    return len(payload)


def list_dividends(code: str) -> list[dict[str, Any]]:
    """按除权日**降序**返回除权除息明细（最新在前）。"""
    with db.connect(db.FACTORS_DB) as conn:
        rows = conn.execute(
            "SELECT * FROM dividends WHERE code=? ORDER BY ex_date DESC", (code,)
        ).fetchall()
    return [dict(row) for row in rows]


def list_dividends_for(codes: list[str], start: str | None = None,
                       end: str | None = None) -> dict[str, list[dict[str, Any]]]:
    """**批量**取除权除息明细 → {code: [明细]}（只含区间内除权的票）。

    显式股数口径需要它：除权日「10 送 3」→ 股数 ×1.3、股价除权下跌，
    不调整股数就会让市值在除权日**凭空跳变**（看起来像亏损，实际是股票变多了）。

    ⚠️ 用 `IN (...)` 分批查询（SQLite 变量上限 999）→ 不能一次塞几千个 code。
    """
    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not codes:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    with db.connect(db.FACTORS_DB) as conn:
        for i in range(0, len(codes), 500):
            batch = codes[i:i + 500]
            q = ",".join("?" * len(batch))
            sql = (f"SELECT * FROM dividends WHERE code IN ({q})")
            params: list[Any] = list(batch)
            if start:
                sql += " AND ex_date>=?"
                params.append(start)
            if end:
                sql += " AND ex_date<=?"
                params.append(end)
            sql += " ORDER BY code, ex_date"
            for row in conn.execute(sql, params):
                d = dict(row)
                out.setdefault(d["code"], []).append(d)
    return out


# --------------------------------------------------------------------------- #
# 股本（流通 / 总）—— 换手率与筹码分布的基础数据
# --------------------------------------------------------------------------- #
def upsert_share_capital(code: str, rows: list[dict[str, Any]], source: str = "") -> int:
    """写入股本记录；`as_of` 为生效日（该日及之后有效）。单位：**股**。"""
    fetched_at = db.now_iso()
    payload = [
        (code, item["as_of"], item.get("float_shares"), item.get("total_shares"),
         source, fetched_at)
        for item in rows
        if item.get("as_of") and (item.get("float_shares") or item.get("total_shares"))
    ]
    if not payload:
        return 0
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_share_table(conn)
        conn.executemany("""INSERT OR REPLACE INTO share_capital(
          code,as_of,float_shares,total_shares,source,fetched_at) VALUES(?,?,?,?,?,?)""",
            payload)
    return len(payload)


def list_share_capital(code: str) -> list[dict[str, Any]]:
    """按生效日**升序**返回股本序列（便于对交易日做前向填充）。"""
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_share_table(conn)
        rows = conn.execute(
            "SELECT * FROM share_capital WHERE code=? ORDER BY as_of", (code,)
        ).fetchall()
    return [dict(row) for row in rows]


def float_shares_at(code: str, date: str | None = None) -> float | None:
    """取 `date` 当日生效的流通股本（股）。

    优先「生效日 ≤ date」的最后一条；若查不到（历史日期早于最早一条记录），
    回退到「生效日 > date」的最早一条——当前只采到「最新」这一个节点，
    历史股本（解禁 / 增发前）未知，只能用最近的已知值近似；将来接入股本变迁
    补上历史节点后，第一条查询即可命中，回退自动失效。
    date 缺省则取最新一条；完全无记录返回 None（调用方据此决定是否去采集）。
    """
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_share_table(conn)
        if date:
            day = str(date)[:10]
            row = conn.execute(
                "SELECT float_shares FROM share_capital WHERE code=? AND as_of<=? "
                "ORDER BY as_of DESC LIMIT 1", (code, day),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT float_shares FROM share_capital WHERE code=? AND as_of>? "
                    "ORDER BY as_of ASC LIMIT 1", (code, day),
                ).fetchone()
        else:
            row = conn.execute(
                "SELECT float_shares FROM share_capital WHERE code=? "
                "ORDER BY as_of DESC LIMIT 1", (code,),
            ).fetchone()
    return None if row is None else row["float_shares"]


def float_shares_all(codes, date: str | None = None) -> dict[str, float]:
    """批量取 `date` 当日生效的流通股本（股），与 `float_shares_at` 同一口径，
    但一次 SQL 拿全市场 —— 扫全市场时逐只调用会多出数千次开库。"""
    want = [str(c).strip() for c in codes if str(c).strip()]
    if not want:
        return {}
    out: dict[str, float] = {}
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_share_table(conn)
        for code in want:
            row = None
            if date:
                day = str(date)[:10]
                row = conn.execute(
                    "SELECT float_shares FROM share_capital WHERE code=? AND as_of<=? "
                    "ORDER BY as_of DESC LIMIT 1", (code, day),
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT float_shares FROM share_capital WHERE code=? AND as_of>? "
                        "ORDER BY as_of ASC LIMIT 1", (code, day),
                    ).fetchone()
            else:
                row = conn.execute(
                    "SELECT float_shares FROM share_capital WHERE code=? "
                    "ORDER BY as_of DESC LIMIT 1", (code,),
                ).fetchone()
            if row is not None and row["float_shares"]:
                out[code] = float(row["float_shares"])
    return out


# --------------------------------------------------------------------------- #
# 锁仓系数缓存（r / L）
# --------------------------------------------------------------------------- #
def get_lockup(code: str) -> dict[str, Any] | None:
    """取某只股票**最新报告期**的锁仓缓存；没有返回 None。

    同一条 code 可能有多期记录（旧季报 + 新季报），按 period 降序取最新。
    是否算「过期」由读取方按 `period` 与「今天应已出齐的报告期」比对决定
    （见 `features.stock.profile.expected_lockup_period`），本层只负责存取。
    """
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_lockup_table(conn)
        row = conn.execute(
            "SELECT code,period,ratio,factor,updated_at FROM lockup_cache "
            "WHERE code=? ORDER BY period DESC LIMIT 1", (code,),
        ).fetchone()
    return dict(row) if row else None


def put_lockup(code: str, period: str, ratio: float, factor: float) -> None:
    """写入某一报告期的锁仓系数（按 code+period 覆盖，保留历史各期）。

    `ratio` / `factor` 允许为 None（取到报告期但该期无有效比例时留空占位），
    失败不入库由调用方保证 —— 存了错误值比不存更糟。
    """
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_lockup_table(conn)
        conn.execute(
            "INSERT OR REPLACE INTO lockup_cache(code,period,ratio,factor,updated_at) "
            "VALUES(?,?,?,?,?)", (code, str(period), ratio, factor, now_iso()),
        )


def lockup_period_map() -> dict[str, str]:
    """已缓存股票 → 各自**最新报告期**（一次 GROUP BY，表就几千行）。

    供下载服务批量判断「哪些股票该补采」：逐只 `get_lockup` 在全市场 5585 只
    上就是 5585 次点查，一次聚合查询 + 内存比对快一个量级。
    """
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_lockup_table(conn)
        rows = conn.execute(
            "SELECT code, MAX(period) AS period FROM lockup_cache GROUP BY code",
        ).fetchall()
    return {row["code"]: str(row["period"] or "") for row in rows}


def lockup_overview() -> dict[str, Any]:
    """锁仓缓存的整体覆盖情况（**只读 lockup_cache**，不扫行情库，便宜）。

    返回已缓存只数、最新一次写入时间、按报告期的分布（[{period, n}]，降序）。
    「还缺多少只 / 有多少只过期」需要和行情库的股票清单比对，由下载服务层算
    （见 `features.download.service.lockup_state`）。
    """
    with db.connect(db.FACTORS_DB) as conn:
        _ensure_lockup_table(conn)
        cached = conn.execute(
            "SELECT COUNT(DISTINCT code) AS n, MAX(updated_at) AS last FROM lockup_cache",
        ).fetchone()
        periods = conn.execute(
            "SELECT period, COUNT(*) AS n FROM lockup_cache GROUP BY period "
            "ORDER BY period DESC LIMIT 8",
        ).fetchall()
    return {
        "cached": int(cached["n"] or 0),
        "updated_at": cached["last"] or "",
        "periods": [{"period": row["period"], "count": int(row["n"])} for row in periods],
    }


# --------------------------------------------------------------------------- #
# 一次性迁移：旧主库（三口径单表）→ 分片结构
# --------------------------------------------------------------------------- #
def migrate_legacy_shards() -> dict:
    """把旧主库里的行情表拆到分片结构，**只读源表、不删除**。

    - 日 K：只迁 `adjust='raw'`。老数据只有 qfq（以当时的「最新日」为基准烘焙而来），
      无法从中还原真实成交价，一律丢弃，靠访问时自动重新同步补齐；
      迁移前已存在的 qfq/hfq 冗余也因此不再占用空间。
    - 复权因子与除权明细：全量搬到 `bars/factors.db`。
    幂等：主库里没有这些表（已迁移过）时直接返回。
    """
    legacy = db.DB_PATH
    if not legacy.exists():
        return {"ok": True, "migrated": {}, "note": "主库不存在，无需迁移"}

    with db.connect(legacy) as conn:
        tables = {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables & {"daily_bars", "adjust_factors", "dividends"}:
            return {"ok": True, "migrated": {}, "note": "已是分片结构"}

        result: dict[str, Any] = {}
        if "daily_bars" in tables:
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM daily_bars WHERE adjust='raw' ORDER BY trade_date")]
            result["bars_raw"] = upsert_bars_many(rows) if rows else 0
            result["bars_dropped"] = conn.execute(
                "SELECT COUNT(*) AS c FROM daily_bars WHERE adjust<>'raw'").fetchone()["c"]
        if "adjust_factors" in tables:
            result["factors"] = _copy_factors(conn)
        if "dividends" in tables:
            result["dividends"] = _copy_dividends(conn)
    return {"ok": True, "migrated": result,
            "note": "旧主库中的行情表已保留未删，确认无误后可自行清理"}


def drop_redundant_adjusts(keep: str = "raw") -> dict:
    """删除日K分片中非 `keep` 口径的冗余记录。

    复权价由 `hfq_factor` 现算即可，无需落盘；若库里残留 qfq / hfq，
    会白白占用约 2/3 的空间（5000 只 × 10 年约多占 4.9 GB）。
    """
    removed = 0
    detail: dict[str, dict] = {}
    for year in _shard_years():
        path = db.bars_db(year)
        with db.connect(path) as conn:
            found = conn.execute(
                "SELECT adjust, COUNT(*) AS c FROM daily_bars WHERE adjust<>? GROUP BY adjust",
                (keep,)).fetchall()
            if not found:
                continue
            detail[path.stem] = {row["adjust"]: row["c"] for row in found}
            removed += conn.execute(
                "DELETE FROM daily_bars WHERE adjust<>?", (keep,)).rowcount
    # 删除后需 VACUUM 才能真正回收文件空间（须在写入提交后另开连接执行）。
    # VACUUM 会刷新文件时间但不产生 DML，故用 force_touch 同步记录时间，避免校验误报。
    if removed:
        for year in _shard_years():
            with db.connect(db.bars_db(year), force_touch=True) as conn:
                conn.execute("VACUUM")
    return {"ok": True, "removed": removed, "detail": detail}


def drop_legacy_tables(vacuum: bool = True) -> dict:
    """删除旧主库里的行情表（数据已迁到分片结构，不再被读取）。

    **安全校验**：只在分片库确实已有数据时才执行，避免迁移未完成时误删唯一副本。
    仅处理主库中的 `daily_bars` / `adjust_factors` / `dividends`，
    不触碰 `bars/` 下的分片库与因子库。删除后 VACUUM 回收文件空间。
    """
    if not _shard_years():
        return {"ok": False, "error": "分片库为空，请先完成迁移再清理"}
    total_shard_rows = 0
    for year in _shard_years():
        with db.connect(db.bars_db(year)) as conn:
            total_shard_rows += conn.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0]
    if not total_shard_rows:
        return {"ok": False, "error": "分片库没有日K数据，拒绝清理旧表"}

    legacy = db.DB_PATH
    if not legacy.exists():
        return {"ok": True, "dropped": [], "note": "主库不存在"}
    with db.connect(legacy) as conn:
        tables = {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        target = [name for name in ("daily_bars", "adjust_factors", "dividends") if name in tables]
        if not target:
            return {"ok": True, "dropped": [], "note": "旧表已不存在"}
        rows = {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in target}
        for name in target:
            conn.execute(f"DROP TABLE IF EXISTS {name}")
    if vacuum:
        # DROP 只把页退回空闲列表，文件不会立即变小；VACUUM 重建文件以真正回收空间。
        # 同样需要 force_touch 同步记录时间（VACUUM 不算 DML）。
        with db.connect(legacy, force_touch=True) as handle:
            handle.execute("VACUUM")
    return {"ok": True, "dropped": target, "rows": rows, "shard_rows": total_shard_rows}


def upsert_bars_many(rows: list[dict[str, Any]]) -> int:
    """批量写入（迁移用，入参已是目标行的字段名）。"""
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        day = str(row.get("trade_date") or "")[:10]
        if day:
            grouped.setdefault(_year_of(day), []).append(row)
    total = 0
    for year, items in grouped.items():
        payload = [(
            item["code"], str(item["trade_date"])[:10], "raw",
            item.get("open"), item.get("high"), item.get("low"), item.get("close"),
            item.get("volume"), item.get("amount"), item.get("amplitude"),
            item.get("change_pct"), item.get("change_amount"), item.get("turnover"),
            item.get("fetched_at") or db.now_iso(), item.get("source") or "",
        ) for item in items]
        with db.connect(db.bars_db(year)) as conn:
            _ensure_bars_table(conn)
            conn.executemany(_BARS_INSERT, payload)
        total += len(payload)
    return total


def _copy_factors(conn) -> int:
    rows = [dict(row) for row in conn.execute("SELECT * FROM adjust_factors")]
    if not rows:
        return 0
    payload = [(r["code"], r["ex_date"], r["hfq_factor"],
                r.get("source") or "", r.get("fetched_at") or db.now_iso()) for r in rows]
    with db.connect(db.FACTORS_DB) as target:
        target.executemany("""INSERT OR REPLACE INTO adjust_factors(
          code,ex_date,hfq_factor,source,fetched_at) VALUES(?,?,?,?,?)""", payload)
    return len(payload)


def _copy_dividends(conn) -> int:
    rows = [dict(row) for row in conn.execute("SELECT * FROM dividends")]
    if not rows:
        return 0
    payload = [(r["code"], r["ex_date"], r.get("announce_date"), r.get("record_date"),
                r.get("bonus_per_10"), r.get("transfer_per_10"), r.get("cash_per_10"),
                r.get("progress") or "", r.get("source") or "",
                r.get("fetched_at") or db.now_iso()) for r in rows]
    with db.connect(db.FACTORS_DB) as target:
        target.executemany("""INSERT OR REPLACE INTO dividends(
          code,ex_date,announce_date,record_date,bonus_per_10,transfer_per_10,
          cash_per_10,progress,source,fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?)""", payload)
    return len(payload)


# --------------------------------------------------------------------------- #
# 复权计算
# --------------------------------------------------------------------------- #
def _factor_at(factors: list[dict[str, Any]], day: str) -> float | None:
    """取 day 当日生效的复权因子，即「除权日 ≤ day」的最后一条（factors 已按升序）。"""
    result = None
    for item in factors:
        if item["ex_date"] <= day:
            result = item["hfq_factor"]
        else:
            break
    return result


# --------------------------------------------------------------------------- #
# 后复权：生效区间判定（第 17 项）—— 全项目**唯一**的一份「哪天起该乘哪个因子」
# --------------------------------------------------------------------------- #
def hfq_steps(factors: list[dict[str, Any]], dates: list[str]) -> list[tuple[int, Any]]:
    """产出 `(起始下标, hfq_factor)`：因子在 `dates[i]` 这天起生效。

    规则（与本模块 `load_bars` 的 hfq 口径一致，第 17 项前曾被复刻过一份在
    `indicators/data.py::_apply_hfq` 里）：
    某交易日的因子 = **`ex_date <= 该日` 的最近一条**的 `hfq_factor`；
    早于首条因子时没有因子（调用方各自决定怎么处理，见下）。

    只在因子**发生变化**时产出，因此产出条数 = 事件数（实测中位数 10 只/票），
    调用方既能顺着上一步一路沿用（逐日取值），也能直接对 `[i:]` 整段缩放
    （切片赋值）—— 两种用法都不必逐日循环，这是它能被共用的前提。

    ⚠️ `hfq_factor` 为 `None` 的事件**照样产出**（值就是 None），由调用方决定
    「保持原始价」还是「沿用上一个」。两侧目前行为不同且都保留：
    `load_bars` 遇 None 视为「无可用因子」→ 该 bar 保持原始价并置
    `adjusted=False`；`apply_hfq_factors` 则是跳过该事件、沿用上一个有效因子。
    现有因子表实测 **0 行 NULL**（68668 行全为数值），故两者当前等价。

    因子**不是**累乘：`hfq_factor` 本身已是相对上市首日的累计因子，
    同一 ex_date 有多条时以最后一条为准（实测无重复 (code, ex_date)）。
    """
    steps: list[tuple[int, Any]] = []
    cursor = 0
    total = len(factors)
    for i, day in enumerate(dates):
        while cursor < total and str(factors[cursor]["ex_date"])[:10] <= day:
            steps.append((i, factors[cursor]["hfq_factor"]))
            cursor += 1
    return steps


def apply_hfq_factors(panel: "pd.DataFrame") -> "pd.DataFrame":
    """把原始收盘价**宽表**（索引 trade_date、列 code）按后复权因子缩放。

    给「同一交易日全市场」的面板用（RPS 等横截面指标）：`load_market_close`
    读回的是未复权收盘价，复权这一步以前在 `indicators/data.py::_apply_hfq`
    里**另写了一份**——它自己复制了 `load_bars` 的 hfq 算法，一旦
    `price_store` 改复权规则，RPS 排名就会**静默算错**且无人察觉
    （两条链没有任何交叉验证）。第 17 项把这份实现收回来，
    因子生效区间的判定统一走 `hfq_steps`。

    只影响价格，不动成交量 / 换手率（与 `load_bars` 的口径一致）。
    早于该票首条因子的日期保持原始价（等价 `load_bars` 的 `adjusted=False`）。
    """
    if panel is None or panel.empty:
        return panel if panel is not None else pd.DataFrame()

    by_code: dict[str, list[dict[str, Any]]] = {}
    for row in load_all_factors():
        by_code.setdefault(row["code"], []).append(row)

    dates = [str(d)[:10] for d in panel.index]
    base = panel.to_numpy(dtype="float64", copy=True)
    adj = base.copy()
    for j, code in enumerate(panel.columns):
        factors = by_code.get(str(code))
        if not factors:
            continue                      # 无因子 -> 保持原始价
        for i, fac in hfq_steps(factors, dates):
            if fac is None:
                continue                  # 见 hfq_steps 的说明：此处沿用上一个有效因子
            adj[i:, j] = base[i:, j] * float(fac)
    return pd.DataFrame(adj, index=panel.index, columns=panel.columns)


def load_bars(code: str, adjust: str = "qfq", start: str | None = None,
              end: str | None = None, as_of: str | None = None,
              fields: list[str] | None = None) -> list[dict[str, Any]]:
    """按口径读取日 K，复权价**现算**。

    参数：
      adjust  qfq（默认，展示用）/ hfq（回测用）/ raw（不复权）
      as_of   **复权基准日**，仅对 qfq 生效；缺省为区间内最后一个交易日。
              回测请传回测起点，使历史价格不含未来信息（滚动复权）。
      fields  第22 项：只要这些行情列，连`SELECT *` 一起下推到 SQL。
              给 None（默认）时行为与从前一致。
    返回项附 `adjusted` 标记；缺少因子时退化为原始价并置 `adjusted=False`，
    避免在因子缺失时静默给出看似正确的复权价。

    ⚠️ 复权只缩放**价格列**（见下方注释），所以下推 fields 不会影响换算结果：
    未请求的价格列在原始 dict 里不存在，换算时会得到None，与「该列本来就是
    NULL」在下游无法区分 —— 但也只有在调用方明确不要该列时才会发生。
    """
    store_adjust = _store_adjust(adjust)
    # 复权要缩放价格列，若调用方要的是价格列就必须读它；否则照读即可。
    raw = list_bars(code, start, end, "raw", fields=fields)
    if store_adjust == "raw" or not raw:
        return raw

    factors = list_factors(code)
    if not factors:
        return [{**bar, "adjust": store_adjust, "adjusted": False} for bar in raw]

    if store_adjust == "hfq":
        base_factor = 1.0                                   # 后复权基准 = 上市首日（因子 1.0）
    else:
        anchor = str(as_of or raw[-1]["trade_date"])[:10]
        base_factor = _factor_at(factors, anchor) or factors[-1]["hfq_factor"]
    if not base_factor:
        return [{**bar, "adjust": store_adjust, "adjusted": False} for bar in raw]

    out: list[dict[str, Any]] = []
    # 第 17 项：生效区间的判定统一走 hfq_steps（与 apply_hfq_factors 同一份），
    # 免得「哪天起该乘哪个因子」在两处各算一遍、改一处就静默分叉。
    steps = hfq_steps(factors, [bar["trade_date"] for bar in raw])
    cursor, current = 0, None
    for day_index, bar in enumerate(raw):
        # steps 只在因子变化处产出，顺着往下走即可；未走到任何 step 说明早于首条因子
        while cursor < len(steps) and steps[cursor][0] <= day_index:
            current = steps[cursor][1]
            cursor += 1
        if current is None:                                  # 早于首条因子（未上市/异常）
            out.append({**bar, "adjust": store_adjust, "adjusted": False})
            continue
        scale = current / base_factor
        # 只缩放**实际读到的**价格列（第 22 项）。原来无条件写 open/high/low/
        # close 四个键，调用方只要 close 时也会凭空多出 3 个None 键 ——
        # 值没错，但 250 行 × 3 个键的白开销与「列裁剪没生效」是同一回事。
        _adj = {key: (None if bar.get(key) is None else round(bar[key] * scale, 4))
                for key in ("open", "high", "low", "close") if key in bar}
        out.append({
            **bar,
            "adjust": store_adjust,
            "adjusted": True,
            "factor": round(scale, 10),
            **_adj,
        })
    return out


# --------------------------------------------------------------------------- #
# 横截面（全市场）批量读取 —— 供 RPS 等「同一交易日全市场排名」的指标使用
# --------------------------------------------------------------------------- #
def load_market_columns(columns: tuple[str, ...], adjust: str = "raw",
                        start: str | None = None, end: str | None = None,
                        codes: list[str] | None = None) -> dict[str, pd.DataFrame]:
    """全市场横截面**多列**一次读取，返回 {列名: 宽表(trade_date × code)}。

    `load_market_close` 的推广：同一段 SQL 一次取回需要的列，避免「close 一遍、
    volume 又一遍」重复扫分片；横截面类需求（RPS、全市场异动扫描）共用这一个
    入口。逐只 load_bars 会把按股指纹校验放大到数千次（实测全市场 ~10 分钟），
    这里按年份分片整片查询、不做按股指纹校验（只读、低风险，严格校验走 load_bars）。

    列必须在 `STANDARD_BAR_COLUMNS` 之外可调用方自行校验；返回**存储口径原值**，
    复权请用 `apply_hfq_factors`（close 等价格列）。
    """
    cols = tuple(dict.fromkeys(c for c in columns if c))
    if not cols:
        return {}
    store_adjust = _store_adjust(adjust)
    years = _shard_years()
    if start:
        years = [y for y in years if y >= _year_of(start)]
    if end:
        years = [y for y in years if y <= _year_of(end)]
    select = "code, trade_date, " + ",".join(cols)
    frames: dict[str, list[pd.DataFrame]] = {c: [] for c in cols}
    for year in years:
        sql = f"SELECT {select} FROM daily_bars WHERE adjust=?"
        params: list[Any] = [store_adjust]
        if start:
            sql += " AND trade_date>=?"
            params.append(str(start)[:10])
        if end:
            sql += " AND trade_date<=?"
            params.append(str(end)[:10])
        with db.connect(db.bars_db(year)) as conn:
            rows = conn.execute(sql, params).fetchall()
        if not rows:
            continue
        df = pd.DataFrame(rows, columns=["code", "trade_date", *cols])
        # 逐分片 pivot 后按行拼接：避免把 600 万行长表一次性 concat 进内存
        for c in cols:
            frames[c].append(df.pivot(index="trade_date", columns="code", values=c))

    out: dict[str, pd.DataFrame] = {}
    for c in cols:
        if not frames[c]:
            out[c] = pd.DataFrame()
            continue
        panel = pd.concat(frames[c], axis=0)
        panel.index = [str(d)[:10] for d in panel.index]
        panel = panel.sort_index()
        if codes is not None:
            keep = [x for x in codes if x in panel.columns]
            panel = panel[keep]
        out[c] = panel
    return out


def load_market_close(adjust: str = "raw", start: str | None = None,
                      codes: list[str] | None = None) -> pd.DataFrame:
    """一次性读取**全市场**收盘价，返回宽表（索引 trade_date，列=code）。

    为什么单独开这个入口：横截面类需求（如 RPS 相对强度 = 同一交易日在全市场的
    涨幅排名）需要「全部标的 × 全部交易日」的价格。逐只走 load_bars 会把「按股
    指纹校验」的开销放大到数千次（实测全市场 ~10 分钟），这里改为**按年份分片
    整片查询一次**、且只取 close 单列（实测 ~15 秒）。

    ⚠️ 与 load_bars 的关键差异（务必知晓）：
      * **不做按股指纹校验**：整片查询拿不到按股摘要；这里只取一列 close 做横截面
        排序，属只读、低风险用途。需要严格校验的消费方仍必须走 load_bars。
      * 返回**原始价**（store 口径），不在此处复权；需要复权请在调用方按
        `load_all_factors()` 的因子自行缩放（见 indicators.data 的 RPS 面板）。
    """
    return load_market_columns(("close",), adjust=adjust, start=start, codes=codes)["close"]


def load_all_factors() -> list[dict[str, Any]]:
    """读取全部**后复权因子**（code / ex_date / hfq_factor，按 code、ex_date 升序）。

    因子库行数很少（全市场约 6~7 万行），供横截面批量复权一次性取用。
    """
    with db.connect(db.FACTORS_DB) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT code, ex_date, hfq_factor FROM adjust_factors ORDER BY code, ex_date")]
