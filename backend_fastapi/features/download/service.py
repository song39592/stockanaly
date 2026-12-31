# -*- coding: utf-8 -*-
"""历史数据的遍历下载编排。

职责：把「一堆股票代码」变成「受控的后台下载任务」——
  - 代码逐条从游标队列领取（`download_store` 持久化，可断点续传）；
  - worker 池并发 + 令牌桶限速，既不慢成单线程，也不把数据源打挂；
  - 暂停 / 继续 / 取消 / 失败重试（指数退避）只改库里的一行，重启后依然有效。

真正的采集复用 `price_service`（日K / 复权因子 / 除权）与
`features.stock.profile`（锁仓系数），本模块只决定「下载谁、什么时候下载、
失败怎么办」，不碰数据源细节、不碰存储结构。

任务分三类（`kind`）：
  * `bars`（默认）—— 日 K，带「先近后远」两轮与参考数据；
  * `lockup` —— 只补锁仓系数（十大流通股东 → r / L），按报告期过滤队列，
    已是最新报告期的股票根本不排进来；
  * `indices` —— 基准指数日 K（独立表 `index_bars`），清单取 `core/indices.py`，
    取数走 `price_service.sync_index`，与个股共用队列 / 限速 / 断点续传；
  * `financial` —— PIT 财报（利润表 + 首次公告日），清单取 `stock_meta`，
    已成功的跳过、失败的可重试，与个股共用队列 / 限速 / 主进度条。
"""
from __future__ import annotations

import datetime as dt
import shutil
import threading
import time
import uuid
from functools import wraps
from typing import Any

from core import db
from core import financial_store
from core import indices as index_catalog
from features.download import store as download_store
from features.history import store as history_store
from core import price_service
from core import price_store
from core import stock_status
from core import tdx_reader
from features.stock import profile as stock_profile

# 默认下载窗口：**最近 5 年**（界面「起始日期」可改）。
# 系统里最长的需求是 MA60 / RPS ≈ 250 个交易日，5 年绰绰有余；
# 想拿上市至今，把起始日填成 `FULL_HISTORY_START_DATE` 即可（数据源会自动截断到上市首日）。
DEFAULT_HISTORY_YEARS = 5
FULL_HISTORY_START_DATE = dt.date(1990, 1, 1)

# 并发 / 限速档位（2026-11-09 实测校准）。
#
# 实测（东财，2026-11-09）：单票增量抓取 0.42~1.71s（均值 0.91s），
# 并发 1 / 4 / 8 的吞吐分别是 0.48 / 2.51 / 5.36 只/秒 —— **线性放大**，
# 说明瓶颈不在本地（SQLite 单次写事务仅 10ms，队列有索引），
# 而是「5596 只 × 每只 1 次外网往返」的总往返次数。
# 复权因子已有缓存（list_factors 非空即零请求），不是额外开销。
MAX_CONCURRENCY = 16
DEFAULT_CONCURRENCY = 8
# 每秒最多发起多少次数据源请求。原 4.0：单票 0.91s 时 4 并发只能跑出 1 只/秒
# （限速没到顶、并发也没到顶，纯粹是并发被压在 2），5596 只要 91 分钟。
# 8.0 与并发 8 匹配 —— 5596 只约 12~15 分钟。
DEFAULT_RATE_LIMIT = 8.0
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = (2, 6, 15)
IDLE_SLEEP = 0.4                # 暂停时空转的轮询间隔

MODE_FULL = "full"                  # 完整历史：先近后远两轮
MODE_INCREMENTAL = "incremental"    # 增量：只补最新数据（日常更新用）

KIND_BARS = "bars"                  # 任务类型：日 K（默认）
KIND_LOCKUP = "lockup"              # 任务类型：只补锁仓系数（十大流通股东 → r / L）
KIND_FINANCIAL = "financial"        # 任务类型：只刷 PIT 财报（利润表 + NOTICE_DATE）
KIND_INDICES = "indices"            # 任务类型：基准指数日 K（独立表 index_bars）

SOURCE_ONLINE = "online"            # 数据来源：在线 akshare（限速、能拿全历史）
SOURCE_TDX = "tdx"                  # 数据来源：本机通达信日线（秒级，但只有最近几年）
RECENT_YEARS = 3                    # 「近期」窗口：全市场先跑完这一轮，再回头补更早历史

# 容量提示：按现有注释「5000 只 × 完整 raw 日K ≈ 2.5 GB」折算，约 0.5 MB/只；
# 增量一次只补几天，量级小得多。
ESTIMATED_BYTES_PER_STOCK = 500 * 1024
ESTIMATED_BYTES_PER_STOCK_INCREMENTAL = 20 * 1024
# 本地通达信只有最近几年（实测约 1250 个交易日 ≈ 5 年），量级比全历史小一个数量级
ESTIMATED_BYTES_PER_STOCK_TDX = 200 * 1024
DISK_RESERVE_BYTES = 1024 * 1024 * 1024      # 数据目录所在磁盘至少再留 1 GB

# ---- 后台自动化 ----
AUTO_UPDATE_HOUR = 18          # 每日自动更新「收盘后」这一轮的基准时刻
AUTO_RETRY_MINUTES = 30        # 自动更新相邻两次尝试的最小间隔：数据源当天未发布时
                               # 不要每 60 秒重建任务，避免刷屏 / 反复联网
FRESHNESS_DAYS = 10            # 「只缺最近 10 天」的判定窗口：超过即视为历史未补齐
SCHEDULER_INTERVAL = 60        # 调度线程轮询间隔（秒）
AUTO_STATE_TTL = 300           # 覆盖度检测结果的缓存时间（秒）：全库扫描不便宜
IDLE_CONCURRENCY = 8           # 每日自动/闲时任务并发默认值（上限见 MAX_IDLE_CONCURRENCY）
MAX_IDLE_CONCURRENCY = 12      # 后台任务并发上限：原为 2，是每日更新提不上去的硬闸门
IDLE_RATE_LIMIT = 8.0          # 后台任务限速（与手动同档；4.0 时 5596 只需 91 分钟）
LOCKUP_RATE_LIMIT = 3.0        # 锁仓系数走东财「十大流通股东」接口，限流更严，保持低档
FINANCIAL_CONCURRENCY = 4      # 财报走东财利润表接口：单票 9.7~30.5s，4 线程是实测档位
FINANCIAL_RATE_LIMIT = 4.0     # 与 4 线程匹配，避免把慢接口再压到限流
WEEKLY_OVERLAP_DAYS = 10       # 周度修订回收重拉的窗口（≈上周 5 个交易日 + 缓冲）；每日纯增量不再回拉重叠

ORIGIN_MANUAL = "manual"       # 任务来源：手动 / 每日自动更新 / 后台闲时
ORIGIN_AUTO = "auto"
ORIGIN_IDLE = "idle"


class _RateLimiter:
    """令牌桶：限制「每秒最多发起多少次数据源请求」。

    全市场遍历会打出上万次请求，不限速很容易触发数据源限流，
    表现为大面积超时、进而被误判成「数据缺失」。
    桶容量取一秒的量：允许小突发，之后自然回落，不会把并发线程一起饿死。
    """

    def __init__(self, rate: float) -> None:
        self._rate = max(0.1, float(rate))
        self._tokens = self._rate
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self._rate, self._tokens + (now - self._last) * self._rate)
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait = (1.0 - self._tokens) / self._rate
            time.sleep(min(wait, 1.0))


class _Runtime:
    """一个任务在内存里的运行态。

    DB 里的 status 是权威（重启后靠它恢复），这里只是让线程能快速停 / 等 / 限速。
    """

    def __init__(self, options: dict[str, Any]) -> None:
        self.options = options
        self.stop = threading.Event()
        self.limiter = _RateLimiter(options.get("rate_limit") or DEFAULT_RATE_LIMIT)
        self.workers: list[threading.Thread] = []
        self.manager: threading.Thread | None = None
        # 成功 / 失败落定计数：用于区分「个股停牌」与「数据源整体故障」
        self.ok_count = 0
        self.fail_count = 0
        self._stat_lock = threading.Lock()

    def note_ok(self) -> None:
        with self._stat_lock:
            self.ok_count += 1

    def note_fail(self) -> None:
        with self._stat_lock:
            self.fail_count += 1

    def error_rate(self) -> float:
        """已落定项里的失败占比；整体偏高说明是数据源/网络全局故障，不能标个股停牌。"""
        with self._stat_lock:
            total = self.ok_count + self.fail_count
            return (self.fail_count / total) if total else 0.0


# 运行中的任务：task_id → 运行态
_runtimes: dict[str, _Runtime] = {}
_runtimes_lock = threading.Lock()
_operations_lock = threading.RLock()


def _serialized(action):
    @wraps(action)
    def call(*args, **kwargs):
        with _operations_lock:
            return action(*args, **kwargs)
    return call

_claim_lock = threading.Lock()        # 领取代码：保证同一条不会被两个 worker 领走


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _normalize_code(value: Any) -> str | None:
    """任意写法（600000 / sh600000 / 600000.SH）→ 6 位代码；不是就返回 None。"""
    text = str(value or "").strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) < 6:
        return None
    return digits[-6:]


def _normalize_codes(raw: Any) -> list[str]:
    codes: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        code = _normalize_code(item)
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


# --------------------------------------------------------------------------- #
# 下载范围
# --------------------------------------------------------------------------- #
# 全市场 A 股代码清单 = **本地主数据表**（`price_store.stock_meta`）。
#
# ⚠️ **实测（2026-11-18）**：`stock_info_a_code_name` 要翻 **18 页**，耗时随数据源
# 状态剧烈波动：冷启动 27~36 秒，被限流时实测 **167 秒** → 它**不能**在用户点
# 「开始下载」的同步路径上取（旧实现第一次点必然超时，表现为「第一次点开始失败，
# 再点一次就好」）。
#
# ⚠️ 旧实现（2026-11-23 前）：清单缓存在 `download_settings`（12 小时有效），
#   过期就在后台联网重取一次 `akshare.stock_info_a_code_name` → **每 12 小时重取一遍**，
#   而且取到的清单**只写缓存、不进主数据表** → 主数据（名称）还是旧的，两份清单还会分叉。
#
# ✅ 新口径：**统一用本地**。
#   · 清单读取 = `price_store.all_stock_codes()`（零网络、毫秒级）；
#   · 刷新 = **显式动作**：每日调度（`stock_meta_refreshed_at` 记当天）或
#     `POST /api/stock/meta/refresh` → 刷新结果**落盘**，之后一直用本地；
#   · 本地表为空（首次安装）→ 刷新一次并落盘；仍为空 → 明确报错，不给空清单。
#   用户点「开始下载」因此**永远不等网络**。


def _universe_codes() -> list[str]:
    """全市场 A 股代码清单：**本地主数据表优先**（零网络），空表才联网刷新并落盘。

    ⚠️ 为什么不让用户等网络：本函数在下载接口的**同步路径**上
    （`_resolve_codes(scope="all")` → `/start`），启动器一侧超时有限
    （`/start` 120s、`/universe` 90s），而旧口径的联网取数实测 27~36 秒、
    被限流时能到 **167 秒**、数据源整体不可达时会直接 SSL 失败 → 慢一点就报
    「任务启动失败：A 股代码列表获取失败（数据源无响应）」，而数据源其实是好的、只是慢。

    ✅ 现在**统一用本地**（`stock_meta`）：
    1. 本地主数据表有数据 → 直接用（零网络、毫秒级，用户永远不等网络）；
    2. 本地表为空（首次安装 / 从未成功刷新）→ **联网刷新一次并落盘**
       （`price_store.refresh_stock_meta()`：取全市场在市清单 + 名称，一起存）；
    3. 刷新也失败 → 明确报错，不静默给个空清单。

    刷新是**显式动作**（每日调度 / `POST /api/stock/meta/refresh`），不再由
    「缓存过期」隐式触发 —— 旧口径每 12 小时重取一遍且**取到不存主数据**，
    两份清单还会分叉（清单是新的、名称是旧的）。
    """
    local = price_store.all_stock_codes()
    if local:
        return local
    # 本地表还没有（首次安装 / 从未成功刷新）→ 联网刷新一次并**落盘**
    result = price_store.refresh_stock_meta()
    local = price_store.all_stock_codes()
    if local:
        print(f"[download] 本地股票主数据为空，已联网刷新并落盘（{len(local)} 只）")
        return local
    raise RuntimeError("股票清单为空：本地主数据表没有数据，且联网刷新失败"
                       f"（{result.get('error') or '未知原因'}）")


def _resolve_codes(scope: str, source: str = SOURCE_ONLINE) -> list[str]:
    """按范围解析出待下载代码（只支持「全市场」与「当前股票池」两种）。

    `source=tdx` 时以**本地通达信实际覆盖的股票**为准——本地没有文件的代码
    排进去也只是白白失败一次。
    """
    if source == SOURCE_TDX:
        root = download_store.get_setting("tdx_path", "") or tdx_reader.auto_detect() or ""
        if not root or not tdx_reader.detect(root)["valid"]:
            raise RuntimeError("通达信目录未配置或不可用，请先到设置页配置路径")
        local = set(tdx_reader.list_codes(root))
        if scope == "pool":
            return sorted(local & set(_normalize_codes(history_store.latest_snapshot_codes())))
        return sorted(local)
    if scope == "pool":
        resolved = _normalize_codes(history_store.latest_snapshot_codes())
        if not resolved:
            raise RuntimeError("本地还没有股票池快照，请先导入一次股票池")
        return resolved
    if scope == "all":
        return _universe_codes()
    raise ValueError(f"未知的下载范围：{scope}")


def _index_codes() -> list[str]:
    """基准指数清单：**唯一来源** `core/indices.py::COMMON_INDICES`。

    指数代码带市场前缀（`sh000001`），**绝不能**经过 `_normalize_codes`
    —— 它会把非数字剥掉，`sh000001` 就变成 `000001`（平安银行）了。
    """
    return [code for code, _ in index_catalog.COMMON_INDICES]


# --------------------------------------------------------------------------- #
# 锁仓系数（十大流通股东 → r / L）的补采范围与状态
# --------------------------------------------------------------------------- #
def _lockup_universe(scope: str) -> list[str]:
    """锁仓补采的股票清单。

    `scope=all` 取**库里已下载日线的股票**（`code_latest_dates`）而不是 akshare
    全市场清单：锁仓系数只对「算得出筹码」的票有意义（没日线就算不出换手率），
    顺带省掉一次最坏 180 秒的 A 股代码列表请求。
    """
    if scope == "pool":
        return _normalize_codes(history_store.latest_snapshot_codes())
    if scope == "all":
        return sorted(price_store.code_latest_dates().keys())
    raise ValueError(f"未知的下载范围：{scope}")


def _lockup_pending(codes: list[str] | None = None) -> list[str]:
    """报告期过期或从未采集的股票（**需要补采**的那些）。

    只读一次 `lockup_cache` 的 GROUP BY（表就几千行），再和清单比对，
    不逐只点查 —— 全市场 5585 只逐只查要点 5585 次库。
    """
    wanted = codes if codes is not None else _lockup_universe("all")
    expected = stock_profile.expected_lockup_period()
    periods = price_store.lockup_period_map()
    return [code for code in wanted
            if str(periods.get(code) or "") < expected]


def _financial_pending(force: bool = False) -> list[str]:
    """需要刷 PIT 财报的代码：**本地 stock_meta 清单**减去已成功落盘的票。

    失败票（`financial_sync_state.status='failed'`）不在 `synced_codes()` 里，
    因此建任务时自动排进队列重试；已成功的自动跳过（断点续跑口径与
    `features.system.financial.refresh_financial_reports` 一致）。
    """
    all_codes = price_store.all_stock_codes()
    done = set() if force else financial_store.synced_codes()
    return [code for code in all_codes if code not in done]


_lockup_state_cache: dict[str, Any] = {}
_lockup_state_at = 0.0


def lockup_state(force: bool = False) -> dict[str, Any]:
    """锁仓系数的落盘状态（下载页展示 + 前端决定要不要提示补采）。

    `total` 是**已下载日线的股票数**（锁仓系数的有效口径），`fresh` / `stale` /
    `missing` 在它内部互斥且相加等于 total。`cached_codes` 是缓存表的全部条数
    （可能含已下线的票），单独给出用于对账。

    扫全库 + 读一次缓存表不算便宜，结果按 `AUTO_STATE_TTL` 缓存；
    前端轮询时传 `force=true` 只在用户手动点「刷新」时用。
    """
    global _lockup_state_cache, _lockup_state_at
    now = time.time()
    if not force and _lockup_state_cache and now - _lockup_state_at < AUTO_STATE_TTL:
        snapshot = dict(_lockup_state_cache)
        snapshot["cached"] = True
        return snapshot

    universe = price_store.code_latest_dates()
    expected = stock_profile.expected_lockup_period()
    periods = price_store.lockup_period_map()
    fresh = stale = 0
    missing: list[str] = []
    for code in universe:
        period = str(periods.get(code) or "")
        if not period:
            missing.append(code)
        elif period >= expected:
            fresh += 1
        else:
            stale += 1
    overview = price_store.lockup_overview()
    state = {
        "expected": expected,
        "total": len(universe),
        "fresh": fresh,
        "stale": stale,
        "missing": len(missing),
        "missing_examples": missing[:10],
        "pending": len(missing) + stale,
        "cached_codes": overview["cached"],
        "updated_at": overview["updated_at"],
        "periods": overview["periods"],
        "checked_at": db.now_iso(),
        "cached": False,
    }
    _lockup_state_cache = dict(state)
    _lockup_state_at = now
    return dict(state)


# --------------------------------------------------------------------------- #
# 时间窗与磁盘：「先近后远」的分段，以及启动前的容量检查
# --------------------------------------------------------------------------- #
def _option_date(options: dict[str, Any], key: str) -> dt.date | None:
    """从任务选项里取日期；为空或格式不对都返回 None。"""
    try:
        return dt.date.fromisoformat(str(options.get(key) or ""))
    except (TypeError, ValueError):
        return None


def _default_start_date() -> dt.date:
    """默认起始日：DEFAULT_HISTORY_YEARS 年前的今天（用户可在界面改）。

    按「今天」算而不是写死常量：服务常年不重启时也不会把窗口越拖越短。
    """
    today = dt.date.today()
    try:
        return today.replace(year=today.year - DEFAULT_HISTORY_YEARS)
    except ValueError:                            # 2 月 29 日这类闰日
        return today.replace(year=today.year - DEFAULT_HISTORY_YEARS, day=28)


def _split_date() -> dt.date:
    """「近期」与「更早历史」的分界点（RECENT_YEARS 年前的今天）。"""
    today = dt.date.today()
    try:
        return today.replace(year=today.year - RECENT_YEARS)
    except ValueError:                            # 2 月 29 日这类闰日
        return today.replace(year=today.year - RECENT_YEARS, day=28)


def _fmt_bytes(size: float) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _disk_free_bytes() -> int:
    """数据目录所在磁盘的可用空间；取不到返回 -1（不因此拦住下载）。"""
    try:
        return shutil.disk_usage(str(db.DATA_DIR)).free
    except Exception:                             # noqa: BLE001
        return -1


def _years_of(start_date: dt.date | None) -> float:
    """从起始日算起大约要下载多少年（容量预估用）。"""
    begin = start_date or _default_start_date()
    return max(1.0, (dt.date.today() - begin).days / 365.0)


def _per_stock_bytes(source: str, mode: str, start_date: dt.date | None) -> float:
    """每只股票大约占多少字节——容量提示与磁盘检查共用同一套口径。

    基准 `ESTIMATED_BYTES_PER_STOCK`（500 KB）对应约 **10 年**，按实际请求的年数缩放：
    默认改成「最近 5 年」后若还按 10 年估，提示与磁盘检查都会虚高一倍。
    """
    if source == SOURCE_TDX:
        return float(ESTIMATED_BYTES_PER_STOCK_TDX)
    if mode == MODE_INCREMENTAL:
        return float(ESTIMATED_BYTES_PER_STOCK_INCREMENTAL)
    return ESTIMATED_BYTES_PER_STOCK * _years_of(start_date) / 10.0


def _ensure_disk_space(count: int, mode: str, source: str = SOURCE_ONLINE,
                       start_date: dt.date | None = None) -> None:
    """启动前检查：数据目录放不下就直接拒绝，别跑到一半才发现磁盘满。"""
    estimated = count * _per_stock_bytes(source, mode, start_date)
    free = _disk_free_bytes()
    if free < 0:
        return
    if free < estimated + DISK_RESERVE_BYTES:
        raise RuntimeError(
            f"磁盘空间不足：预计需要约 {_fmt_bytes(estimated)}，"
            f"数据目录（{db.DATA_DIR}）当前可用 {_fmt_bytes(free)}，"
            f"另需保留 {_fmt_bytes(DISK_RESERVE_BYTES)}。"
            f"请清理磁盘，或改用「当前股票池」等更小的范围（也可把起始日期改晚一点）。")


def _is_suspended(code: str, expected: dt.date | str | None, *,
                  latest: str | None = None, earliest: str | None = None) -> bool:
    """长期无新交易日（停牌 / 退市）：库里有过正常历史、但最新日远落后于应有日。

    用来把这类票和「今天还没出 / 数据源延迟 / 新股上市晚」区分开：前者补也补不到，
    调用方应直接算完成、不记失败、不占限速额度。判定结合了「最新日落后幅度」
    （`SUSPENDED_GAP_DAYS`）与「是否曾有正常交易历史」（`SUSPENDED_HISTORY_MIN_DAYS`），
    后者用 earliest 排除上市不久的新股。

    `expected` 兼容 str / date：调用方多传 `_expected_data_day()` 的返回值（字符串），
    此处统一解析成 `dt.date` 再比较，避免 `date >= str` 的 TypeError。
    """
    if expected is None:
        return False
    try:
        exp = dt.date.fromisoformat(str(expected)[:10])
    except (TypeError, ValueError):
        return False
    if latest is None:
        latest = price_store.latest_bar_date(code, "raw")
    if not latest:
        return False
    try:
        last = dt.date.fromisoformat(str(latest)[:10])
    except (TypeError, ValueError):
        return False
    if last >= exp:
        return False
    if (exp - last).days < SUSPENDED_GAP_DAYS:
        return False
    if earliest is None:
        earliest = price_store.earliest_bar_date(code, "raw")
    if not earliest:
        return False
    try:
        first = dt.date.fromisoformat(str(earliest)[:10])
    except (TypeError, ValueError):
        return False
    return (exp - first).days >= SUSPENDED_HISTORY_MIN_DAYS


def _failed_like_suspended(runtime: "_Runtime", code: str, message: str) -> bool:
    """取数彻底失败（已耗尽重试）时，用「失败模式」而非「时间落后」判定停牌 / 退市。

    满足：①这只票**有正常历史**（排除新股：库里一条都没有的票本就没有历史）；
    ②**同期全局错误率正常**——若已落定项里失败占比偏高，说明是数据源 / 网络整体故障
    （全体都取不到），此时不能把任何个股标成停牌（会掩盖真正的故障、还误放过了该重试的票）。
    命中则视为该票自身停牌 / 退市，标记后不计入失败、不刷屏、后续也不再被当作需补。
    """
    earliest = price_store.earliest_bar_date(code, "raw")
    if not earliest:
        return False  # 新股：本就没有历史，不判停牌
    if runtime.error_rate() >= GLOBAL_FAIL_RATE:
        return False  # 全局故障：这次失败是数据源 / 网络问题，不能归咎个股
    return True


# --------------------------------------------------------------------------- #
# worker
# --------------------------------------------------------------------------- #
def _tdx_root(options: dict[str, Any]) -> str:
    """任务用的通达信目录：优先设置里配置的，没配就用自动检测到的。"""
    return download_store.get_setting("tdx_path", "") or tdx_reader.auto_detect() or ""


_tdx_valid_cache: dict[str, bool] = {}


def _tdx_is_valid(root: str) -> bool:
    """通达信目录是否可用（按 root 缓存，避免自动更新遍历全市场时每只都重扫目录）。"""
    if not root:
        return False
    cached = _tdx_valid_cache.get(root)
    if cached is None:
        cached = bool(tdx_reader.detect(root).get("valid"))
        _tdx_valid_cache[root] = cached
    return cached


def _import_tdx_bars(root: str, code: str,
                     begin: dt.date | str | None = None) -> None:
    """阶段 ①：读本机通达信日线并落盘。**不联网、不占限速额度**。

    `begin` 给定时只导入该日（含）之后的本地数据——增量补最新时用来避免把
    整只 .day（几年）全读一遍；`begin` 为 None（如「同步通达信历史」全量
    同步）则导入本地全部日线。
    """
    bars = tdx_reader.read_day_bars(root, code)
    if not bars:
        raise RuntimeError("本地通达信没有这只股票的日线文件")
    if begin is not None:
        if isinstance(begin, dt.date):
            begin = begin.isoformat()
        bars = [b for b in bars if str(b.get("date", ""))[:10] >= begin]
        if not bars:
            return                              # 本地这段没有比库内更新的，无需动作
    price_service.fill_missing_turnover(code, bars)      # 本地算不出换手率，先补回已有的
    price_service.import_bars(code, bars, source="通达信本地")


def _sync_reference(runtime: _Runtime, options: dict[str, Any], code: str,
                    source: str) -> list[str]:
    """复权参考数据：**优先本地 gbbq**，解不出就回落到在线源。

    实测 gbbq 是加密的（`tdx_reader.read_xdxr` 返回 None），
    所以目前实际走的都是在线那条路；本地一旦可解会自动优先用本地。
    """
    if source == SOURCE_TDX and tdx_reader.read_xdxr(_tdx_root(options), code):
        return []                       # 本地除权可用，无需联网
    force = bool(options.get("force_reference", False))
    # 已有因子的票 sync_reference 会直接走缓存返回、一个网络请求都不发；
    # 这类票不该占用限速令牌（原先每票无条件 acquire 一次，把额度白耗掉一半）。
    if not force and price_store.list_factors(code):
        return []
    runtime.limiter.acquire()
    reference = price_service.sync_reference(code, force=force)
    return list(reference.get("errors") or [])


def _window_covered(code: str, begin: str | None, end: str | None) -> bool:
    """库里是否已经有 [begin, end] 这段数据（只比首尾，不逐日核对）。

    逐日核对要读全表、成本太高；首尾够用：日线是连续序列，
    起点早于 begin 且终点不早于 end，中间就不会有整段空洞
    （零星缺失由增量同步的 14 天重叠窗口负责补齐）。
    """
    if begin:
        earliest = price_store.earliest_bar_date(code, "raw")
        if not earliest or str(earliest)[:10] > begin:
            return False
    if end:
        latest = price_store.latest_bar_date(code, "raw")
        if not latest or str(latest)[:10] < end:
            return False
    return True


def _skip_if_covered(task_id: str, code: str, options: dict[str, Any],
                     source: str) -> bool:
    """库里历史已足量 → **整只跳过，不动作**。

    「设定值」就是这次任务要的窗口，用户可改：
      在线完整历史 = [起始日, 今天]（且尾部要在 FRESHNESS_DAYS 内，否则最近一段还缺）
      本地通达信   = 本地文件自己的首末日期
    已覆盖还去下载，等于白白消耗数据源额度并抬高被限流的概率。
    返回 True 表示已跳过（调用方直接返回即可）。
    """
    if source == SOURCE_TDX:
        span = tdx_reader.day_range(_tdx_root(options), code)
        if not span:
            return False
        begin, end = span
    else:
        begin = (_option_date(options, "start_date") or _default_start_date()).isoformat()
        end = (dt.date.today() - dt.timedelta(days=FRESHNESS_DAYS)).isoformat()
    if not _window_covered(code, begin, end):
        return False
    download_store.skip_stock(task_id, code)
    return True


def _download_lockup(task_id: str, runtime: _Runtime, item: dict[str, Any]) -> None:
    """锁仓系数补采：**不打日 K**，只把「十大流通股东 → r / L」取来落盘。

    与日 K 任务共用同一套队列 / 限速 / 暂停续传 / 失败退避，所以下载页上的
    暂停、继续、重试失败项对它同样有效。

    已是最新报告期的股票在 `start_task` 建队列时就被过滤掉，不会排进来；
    单只内部再由 `stock_profile.sync_lockup` 按报告期兜一次底（零请求返回）。
    """
    code = item["code"]
    seq = item["seq"]
    options = runtime.options
    try:
        if runtime.stop.is_set():
            return
        runtime.limiter.acquire()
        result = stock_profile.sync_lockup(
            code, force=bool(options.get("force_reference", False)))
        if not result.get("ok"):
            raise RuntimeError("；".join(result.get("errors") or ["锁仓系数取数失败"]))
    except Exception as exc:                      # noqa: BLE001 - 单只失败不影响整个任务
        if runtime.stop.is_set():
            return
        message = f"{type(exc).__name__}: {exc}"
        retries = int(item.get("retries") or 0)
        if retries < MAX_RETRIES:
            backoff = RETRY_BACKOFF_SECONDS[min(retries, len(RETRY_BACKOFF_SECONDS) - 1)]
            download_store.requeue_code(task_id, seq, f"{message}（{backoff}s 后重试）")
            time.sleep(backoff)
            return
        download_store.finish_code(task_id, seq, ok=False, error=message)
        download_store.record_error(task_id, code, message)
        return

    download_store.finish_code(task_id, seq, ok=True)


def _download_financial(task_id: str, runtime: _Runtime, item: dict[str, Any]) -> None:
    """PIT 财报刷新：不打日 K，只把利润表 + 首次公告日写进 `financial_reports.db`。

    与日 K / 锁仓共用同一套队列、限速、暂停续传、失败退避和主进度条，
    取数与落盘仍复用 `features.system.financial` / `core.financial_store`
    （唯一口径，不在这里另写一份日期或字段规范化）。
    """
    from features.system import financial as financial_service

    code = item["code"]
    seq = item["seq"]
    try:
        if runtime.stop.is_set():
            return
        runtime.limiter.acquire()
        begin = str((runtime.options or {}).get("start_date")
                    or financial_service.default_start_date())[:10]
        rows = financial_service.fetch_code(code, timeout=financial_service.FETCH_TIMEOUT,
                                            min_announce_date=begin)
        financial_store.upsert_reports(code, rows)
    except Exception as exc:                      # noqa: BLE001 - 单只失败不影响整个任务
        if runtime.stop.is_set():
            return
        message = f"{type(exc).__name__}: {exc}"
        financial_store.mark_failed(code, message)
        retries = int(item.get("retries") or 0)
        if retries < MAX_RETRIES:
            backoff = RETRY_BACKOFF_SECONDS[min(retries, len(RETRY_BACKOFF_SECONDS) - 1)]
            download_store.requeue_code(task_id, seq, f"{message}（{backoff}s 后重试）")
            time.sleep(backoff)
            return
        runtime.note_fail()
        download_store.finish_code(task_id, seq, ok=False, error=message)
        download_store.record_error(task_id, code, message)
        return

    runtime.note_ok()
    download_store.finish_code(task_id, seq, ok=True)


def _download_index(task_id: str, runtime: _Runtime, item: dict[str, Any]) -> None:
    """基准指数日 K：复用队列 / 限速 / 暂停续传 / 失败退避，取数走 `sync_index`。

    指数不在个股日 K 表里（独立库 `index_bars`），也没有复权 / 锁仓这些概念，
    整条链路只做一件事：把这条指数同步到最新。首次同步拉全历史、之后按库内
    最新日增量补齐，都由 `sync_index` 自己判定，这里不重复实现。
    """
    code = item["code"]
    seq = item["seq"]
    try:
        if runtime.stop.is_set():
            return
        runtime.limiter.acquire()
        result = price_service.sync_index(code)
        errors = list(result.get("errors") or [])
        if errors:
            raise RuntimeError("；".join(errors))
    except Exception as exc:                      # noqa: BLE001 - 单条失败不影响整个任务
        if runtime.stop.is_set():
            return
        # 库里已有历史 + 这段增量窗口没有新交易日（周末 / 当天数据未发布）→ 已最新，
        # 算完成而不是失败。实测 2026-11-21 周六：3 条已落盘指数全被记成 NoDataError。
        # 首次同步就取不到才是真失败，落到下面走重试。
        if (isinstance(exc, price_service.NoDataError)
                and price_store.index_date_spans().get(code, ("", ""))[1]):
            runtime.note_ok()
            download_store.finish_code(task_id, seq, ok=True)
            return
        message = f"{type(exc).__name__}: {exc}"
        retries = int(item.get("retries") or 0)
        if retries < MAX_RETRIES:
            backoff = RETRY_BACKOFF_SECONDS[min(retries, len(RETRY_BACKOFF_SECONDS) - 1)]
            download_store.requeue_code(task_id, seq, f"{message}（{backoff}s 后重试）")
            time.sleep(backoff)
            return
        download_store.finish_code(task_id, seq, ok=False, error=message)
        download_store.record_error(task_id, code, message)
        return

    runtime.note_ok()
    download_store.finish_code(task_id, seq, ok=True)


def _download_one(task_id: str, runtime: _Runtime, item: dict[str, Any]) -> None:
    """下载一只股票的**某一个阶段**：日K（+ 可选复权因子 / 除权），失败退避重试。

    时间窗由 mode / phase 决定：
      完整历史 · 近期阶段：分界点 → 今天
      完整历史 · 更早阶段：起始日 → 分界点
      增量模式：交给 `sync_bars` 按库里最新日期 -14 天重叠，只补最新数据

    `kind=lockup` 只补锁仓系数、`kind=financial` 只刷 PIT 财报、
    `kind=indices` 同步基准指数，都不走下面的个股时间窗。
    """
    code = item["code"]
    seq = item["seq"]
    phase = int(item.get("phase") or 1)
    options = runtime.options
    kind = options.get("kind") or KIND_BARS
    if kind == KIND_LOCKUP:
        _download_lockup(task_id, runtime, item)
        return
    if kind == KIND_FINANCIAL:
        _download_financial(task_id, runtime, item)
        return
    if kind == KIND_INDICES:
        _download_index(task_id, runtime, item)
        return
    mode = options.get("mode") or MODE_FULL
    source = options.get("source") or SOURCE_ONLINE

    begin, stop = None, None
    no_early_gap = False
    overlap = int(options.get("overlap_days") or 0)
    if mode == MODE_FULL:
        split = _option_date(options, "split_date") or _split_date()
        oldest = _option_date(options, "start_date") or _default_start_date()
        if phase == 1:
            begin, stop = max(oldest, split), None
            # 近期阶段同样按库内已有数据裁剪。库内最新已到 2026-10 时，
            # 若仍固定「分界点(2021-10) → 今天」拉一遍，等于把 2021~今天 整段重下；
            # 用户把起始年份往前挪（如 2021→2020）就会触发，表现为「明明已有 21~26，
            # 却又从 20 下到 26」。这里把起点抬到「库内最新 − 重叠天数」，只补尾部增量；
            # 库内数据比用户起点还旧时由 max(oldest, …) 兜底为用户起点，避免漏掉
            # [库内最新, 用户起点] 之间的缺口段。
            have = price_store.latest_bar_date(code, "raw")
            if have:
                tail = dt.date.fromisoformat(have) - dt.timedelta(days=price_service.OVERLAP_DAYS)
                begin = max(oldest, tail)
        else:
            begin, stop = oldest, split        # 更早段：起始日 → 分界点
            # 增量补更早历史：库里已有更晚起步的数据时，**只补「更早缺口段」**。
            # 原实现固定拉 [起始日 → 分界点]，导致每次把起始日往前挪一格，
            # 库里已有的近段（如 2021+）就被整段重复下载一遍，浪费流量和时间。
            # 这里把 end 裁到「库内最早日期 − 1 天」，只下载库里还缺的那段；
            # 库内最早已不晚于起始日 → 没有更早缺口，本阶段直接算完成。
            have = price_store.earliest_bar_date(code, "raw")
            if have:
                gap_end = dt.date.fromisoformat(have) - dt.timedelta(days=1)
                if gap_end < begin:
                    no_early_gap = True
                else:
                    stop = gap_end
    elif mode == MODE_INCREMENTAL:
        # 增量起点：overlap=0（每日纯增量）只拉「库内最新日之后新增」(最新日+1→今天)；
        # overlap>0（周度修订回收）把 [最新日-overlap, 今天] 重拉一遍，兜回数据源对
        # 近段日线的事后修订——这是周检任务存在的目的。
        have = price_store.latest_bar_date(code, "raw")
        if have:
            base = dt.date.fromisoformat(have)
            begin = (base - dt.timedelta(days=overlap)) if overlap > 0 else (base + dt.timedelta(days=1))

    try:
        errors: list[str] = []
        if runtime.stop.is_set():
            return
        if no_early_gap:
            stock_status.clear_status(code)   # 自愈：能算完成说明不是停牌
            runtime.note_ok()
            download_store.finish_code(task_id, seq, ok=True)   # 无更早缺口：算完成（不算失败）
            return
        # 库里已有足量历史 → 这只不动作（增量任务本身只拉最近几天，不需要这道判断）
        if mode != MODE_INCREMENTAL and _skip_if_covered(task_id, code, options, source):
            return
        # 纯增量(overlap=0)且库里已到最近应有交易日 → 零请求跳过；
        # 周度修订回收(overlap>0)要重拉最近窗口，即便已最新也要跑，故不跳过。
        used_tdx = False
        if mode == MODE_INCREMENTAL and overlap == 0 and source == SOURCE_ONLINE:
            expected = _expected_data_day()
            have_latest = price_store.latest_bar_date(code, "raw")
            if expected and have_latest and have_latest >= expected:
                stock_status.clear_status(code)   # 自愈：已是最新，不是停牌
                runtime.note_ok()
                download_store.finish_code(task_id, seq, ok=True)
                return
            # ⚠️ 这里**不能**按「最新日落后 expected 很多天」就当成停牌跳过。
            # 隔了一个长假或两周没跑下载时，正常活跃股的最新日同样会落后 10+ 天；
            # 之前正是在这里用 _is_suspended 预判，把 3000+ 只正常股票误判成停牌，
            # 任务 3 分钟就「全部完成、0 失败」，数据却停在旧日期（2026-10-13）。
            # 停牌/退市只在**真正取数失败**后由下面 except 分支兜底，不在这里预判。
            # 优先本地通达信：本地比库内更新 → 直接读本地、不联网、不占限速额度。
            # 这样「有本地数据就不必联网」——自动更新 / 手动增量都受益，且本地缺的
            # 票（如新上市）会自然回落到下面的在线分支，不会漏数据。
            root = _tdx_root(options)
            if _tdx_is_valid(root):
                span = tdx_reader.day_range(root, code)
                if span and have_latest and span[1] >= str(have_latest)[:10]:
                    try:
                        _import_tdx_bars(
                            root, code,
                            dt.date.fromisoformat(str(have_latest)[:10]) + dt.timedelta(days=1))
                        # `span[1] >= have_latest` 只保证「本地不旧于库里」，并不保证
                        # 「已经补到应有交易日」。本地通达信常常只到前一交易日
                        # （当天盘后没下数据），此条件仍成立 → 若就此置 used_tdx=True，
                        # 这批票会**完全不联网**，永远停在上一交易日。
                        # 实测：tdx 全库 day_range 都是到 10-26，任务 5558 只全绿完成，
                        # 一半股票却没拿到 10-27（600000 就是被短路的那只）。
                        # 因此只有真补到 expected 才免联网，否则继续在线补尾。
                        newest = price_store.latest_bar_date(code, "raw")
                        used_tdx = bool(expected and newest and newest >= expected)
                        if not used_tdx and newest:
                            begin = (dt.date.fromisoformat(str(newest)[:10])
                                     + dt.timedelta(days=1))
                    except Exception:
                        used_tdx = False                  # 本地异常：回落在线
        if used_tdx:
            pass                                          # 日线已由本地导入，跳过在线拉取
        elif source == SOURCE_TDX:
            # 本机通达信是唯一来源：有几年的日线就同步几年，不联网补更早的历史
            _import_tdx_bars(_tdx_root(options), code)
        else:
            # 「更早段」= 补库里还缺的那段更早历史（阶段 2）。
            # ⚠️ 这里**不能**再用「库内最早日 > 缺口起点」来判断「这只票本来就没有
            # 更早历史」—— 缺口起点本身就是「库内最早日 − 1 天」算出来的，那个判断
            # **恒为真** → 更早段被整体跳过，任务报「完成」但历史一条没补
            # （实测：起始年份 2020、库里最早 2021-08-02，任务 5580 只全绿完成，
            #   而库内最早仍是 2021-08-02）。
            # 正确做法是**实际抓一次**：抓不到 → 这只票在缺口段确实没有交易
            # （上市更晚 / 数据源没有更早的数据）→ 算完成，不算失败、不算停牌。
            runtime.limiter.acquire()
            bars = price_service.sync_all_adjusts(code, start=begin, end=stop)
            errors.extend(bars.get("errors") or [])

        if options.get("with_reference", True):
            # 本地优先导入的票：复权参考同样优先本地 gbbq（解不出才回落在线）
            errors.extend(_sync_reference(runtime, options, code,
                                         SOURCE_TDX if used_tdx else source))

        if errors:
            raise RuntimeError("；".join(errors))
    except price_service.NoDataError as exc:
        # 所有数据源都没有这只票的日 K —— 退市 / 长期停牌。
        # **不重试**：重试变不出数据来，而每只退市票 3 源串行 6~11 秒 ×3 次重试
        # + 2/6/15 秒退避 = 单只 20~40 秒；几百只就是几十分钟的长尾
        # （实测 2026-11-09：前 1876 只正常票 5.3 只/秒跑完，剩下 300 只退市股
        #   只有 0.12 只/秒，尾部自己就吃掉半小时）。
        # 新股例外：它本来就还没数据 → 落到下面的通用重试路径（下次可能就有了）。
        if runtime.stop.is_set():
            return
        message = f"{type(exc).__name__}: {exc}"
        if phase == 2 and mode == MODE_FULL:
            # **更早段**（补「库里还缺的更早历史」）取不到数据 = 这只票在缺口段
            # 本来就没有交易（上市更晚 / 数据源没有更早的历史）→ 这一阶段算完成。
            # ⚠️ 不算失败、也**不标停牌**：这只票的近段数据是好的（阶段 1 已落定），
            # 标成停牌会让它被后续自动更新 / 闲时任务排除掉，等于凭空丢票。
            # ⚠️ 但**全局故障**（数据源整体不可用）时不能这么判：那时「都取不到」
            # 是故障不是事实 → 按普通失败走重试路径，别把故障当成「本来就没有」。
            if runtime.error_rate() < GLOBAL_FAIL_RATE:
                runtime.note_ok()
                download_store.finish_code(task_id, seq, ok=True)
                return
            runtime.note_fail()
            download_store.finish_code(task_id, seq, ok=False, error=message)
            download_store.record_error(task_id, code, message)
            return
        if _failed_like_suspended(runtime, code, message):
            stock_status.set_status(code, stock_status.STATUS_SUSPENDED, reason=message)
            download_store.finish_code(task_id, seq, ok=True, suspended=True)
            return
        runtime.note_fail()
        download_store.finish_code(task_id, seq, ok=False, error=message)
        download_store.record_error(task_id, code, message)
        return
    except Exception as exc:                      # noqa: BLE001 - 单只失败不影响整个任务
        if runtime.stop.is_set():
            return
        message = f"{type(exc).__name__}: {exc}"
        retries = int(item.get("retries") or 0)
        if retries < MAX_RETRIES:
            backoff = RETRY_BACKOFF_SECONDS[min(retries, len(RETRY_BACKOFF_SECONDS) - 1)]
            download_store.requeue_code(task_id, seq, f"{message}（{backoff}s 后重试）")
            time.sleep(backoff)
            return
        # 取数彻底失败（已耗尽重试）：用「失败模式」判定停牌 / 退市——
        # 该票有正常历史，且同期全局错误率正常（非数据源整体故障），才标为停牌 / 退市：
        # 不计入失败、不刷屏、后续任务也不再把它计入需补。
        if _failed_like_suspended(runtime, code, message):
            stock_status.set_status(code, stock_status.STATUS_SUSPENDED, reason=message)
            download_store.finish_code(task_id, seq, ok=True, suspended=True)
            return
        runtime.note_fail()
        download_store.finish_code(task_id, seq, ok=False, error=message)
        download_store.record_error(task_id, code, message)
        return

    # 成功落定：清掉停牌 / 退市标记（复牌 / 补数据后自愈），并计入成功计数
    stock_status.clear_status(code)
    runtime.note_ok()
    download_store.finish_code(task_id, seq, ok=True)


def _worker(task_id: str) -> None:
    runtime = _runtimes.get(task_id)
    if runtime is None:
        return
    while not runtime.stop.is_set():
        task = download_store.get_task(task_id)
        if task is None or task["status"] == "cancelled":
            return
        if task["status"] == "paused":
            # 暂停时线程留着空转：点「继续」立刻恢复，不需要重建线程池
            time.sleep(IDLE_SLEEP)
            continue
        with _claim_lock:
            item = download_store.claim_code(task_id)
        if item is None:                          # 队列空了，这个 worker 收工
            return
        _download_one(task_id, runtime, item)


def _run(task_id: str, concurrency: int) -> None:
    """管理线程：拉起 worker 池 → 等它们收工 → 给任务一个最终状态。"""
    runtime = _runtimes.get(task_id)
    if runtime is None:
        return
    # 竞态：spawn 之后、本线程真正开跑之前，任务可能已被取消（或本来就跑完了）。
    # `mark_running` 是条件更新——若此刻已是 cancelled / completed 就不置位，
    # 否则会把用户的「取消」覆盖回 running，表现为取消不了。
    if not download_store.mark_running(task_id):
        return
    for _ in range(max(1, concurrency)):
        thread = threading.Thread(target=_worker, args=(task_id,), daemon=True)
        thread.start()
        runtime.workers.append(thread)
    for thread in runtime.workers:
        thread.join()

    task = download_store.get_task(task_id)
    if task and task["status"] == "running":
        left = download_store.remaining(task_id)
        finished = left == 0
        download_store.update_task(task_id, status="completed" if finished else "paused",
                                   finished=finished)
        # 「今天跑过 / 本周跑过」只在**真的跑完（队列清空）时**登记（第 24 项）。
        # 原先只要收尾就登记，于是任务中途退出（暂停 / 进程重启 / 异常）也被记成
        # 「已跑过」，当天 / 本周调度器就不再重试，断点永远卡住（实测 dl- 任务
        # 0/26 即退出却把 auto_last_run 登记成今天，当天再也不起新任务）。
        # 现在未跑完（left > 0）一律不登记，让 60 秒一轮的调度在后续轮次接着续跑。
        if finished and task.get("origin") == ORIGIN_AUTO:
            # 「跑过」按任务类型分别登记：日线、锁仓、周度修订回收各用一个键，
            # 共用一个键会让后跑完的把另一个的「已跑过」状态一起吃掉。
            # 周度按 ISO 周登记，故用 `_iso_week()` 而非自然日。
            opts = task.get("options") or {}
            if opts.get("weekly_refresh"):
                download_store.set_setting("weekly_refresh_last_iso", _iso_week())
            elif opts.get("kind") == KIND_LOCKUP:
                download_store.set_setting("lockup_last_run", dt.date.today().isoformat())
            elif opts.get("kind") == KIND_FINANCIAL:
                download_store.set_setting("financial_last_run", dt.date.today().isoformat())
            else:
                download_store.set_setting("auto_last_run", dt.date.today().isoformat())
                # 同时记下这一轮补到的**目标末日**（span_end）。盘中（<15:00）跑的那一轮
                # span_end 只到上一交易日，收盘后仍必须再补当天；只凭 `auto_last_run`
                # 的日期判定会把「今天已经更新过」认成真，整天跳过收盘后那一轮。
                # 实测 10-27：09:37 开启开关立即起跑（span_end=10-26），18:00 后调度器
                # 直接跳过，10-27 的日线整天没补，次日全库 5549 只被判陈旧。
                download_store.set_setting(
                    "auto_last_span_end", str(opts.get("span_end") or ""))
    with _runtimes_lock:
        _runtimes.pop(task_id, None)


def _spawn(task_id: str, options: dict[str, Any], force: bool = False) -> None:
    """起 / 续一个任务的管理线程。

    `force=True` 用于「重试失败项」：即使旧的线程还没退出也重建运行态，
    因为取消后的旧 worker 已收到停止信号，不会再来领代码。
    """
    with _runtimes_lock:
        runtime = _runtimes.get(task_id)
        if not force and runtime is not None and runtime.manager is not None \
                and runtime.manager.is_alive():
            return                                # 已在跑，不需要再来一套
        if runtime is not None:
            runtime.stop.set()                    # 让旧线程尽快退出，避免两套并存
        runtime = _Runtime(options)
        _runtimes[task_id] = runtime
        concurrency = _clamp_int(options.get("concurrency"), DEFAULT_CONCURRENCY, 1, MAX_CONCURRENCY)
        manager = threading.Thread(target=_run, args=(task_id, concurrency), daemon=True)
        runtime.manager = manager
    manager.start()


# --------------------------------------------------------------------------- #
# 后台自动化：每日自动更新 + 闲时补历史
# --------------------------------------------------------------------------- #
_auto_state: dict[str, Any] = {}
_auto_state_at = 0.0


def _idle_concurrency() -> int:
    """后台任务并发档位（1 ~ MAX_IDLE_CONCURRENCY），避免与前台抢资源。

    ⚠️ **遗留值自愈（A 档）**：2026-09 前后本函数把「2」写进了 settings 表
    （`download_settings.idle_concurrency`），那是**当时的默认值**，不是用户的选择。
    上限提到 12 之后若还沿用它，「每日自动更新」仍被压在 2 并发 —— 实测 1.02 只/秒，
    5596 只要 91 分钟，正是用户看到的「一天的数据下载要一个多小时」。
    因此读到 **< 4** 的遗留值时按新默认处理，并**写回**（否则每次读都要判断）；
    用户显式设过的 4~12 会被如实尊重。

    ⚠️ 这里读到的值会直接进 `_options_for(concurrency=...)`，而那里按
    `MAX_CONCURRENCY` 钳制 —— 后台上限必须 ≤ 总上限，否则后台任务会被悄悄削回 8。
    """
    raw = download_store.get_setting("idle_concurrency", "")
    if not raw:
        return IDLE_CONCURRENCY
    value = _clamp_int(raw, IDLE_CONCURRENCY, 1, MAX_IDLE_CONCURRENCY)
    if value < 4:
        value = IDLE_CONCURRENCY
        try:
            download_store.set_setting("idle_concurrency", str(value))
        except Exception:       # noqa: BLE001 - 写回失败只影响"每次都判断"，不影响功能
            pass
    return value


def _has_alive_task() -> bool:
    """此刻是否有任务真的在跑（有就不起新任务，避免两套 worker 互相抢带宽）。"""
    with _runtimes_lock:
        return any(runtime.manager is not None and runtime.manager.is_alive()
                   for runtime in _runtimes.values())


def _has_alive_work() -> bool:
    """是否有**还有剩余工作**的任务在跑（区别于已完成、线程尚未退出的收尾任务）。

    `_has_alive_task` 只看 manager 是否 alive：周度修订回收刚跑到 100%、或暂停任务
    正在收尾时，线程还活着但已无待下载项，却被当成「在跑」，于是用户点「继续」被
    「请先结束当前运行的任务」误拒（实测现象）。这里再按 remaining 判一次，
    只有真正还有活的任务才拦。
    """
    with _runtimes_lock:
        alive_ids = [tid for tid, rt in _runtimes.items()
                     if rt.manager is not None and rt.manager.is_alive()]
    for tid in alive_ids:
        try:
            if download_store.remaining(tid) > 0:
                return True
        except Exception:                     # noqa: BLE001 - 查不到就保守当有活
            return True
    return False


def _pause_others(except_id: str | None = None) -> None:
    """手动操作优先：把其他正在跑的后台任务停下来，让用户点的「继续 / 开始下载」立即执行。

    后台任务（每日自动更新 / 周度修订回收 / 闲时补历史）的断点都在库里，
    下一轮调度会接着跑，所以这里中断它们是安全的；否则手动任务会被
    「请先结束当前运行的任务」永远挡在门外（用户看不到后台在跑、也无从结束）。
    """
    with _runtimes_lock:
        others = [(tid, rt) for tid, rt in _runtimes.items()
                  if tid != except_id and rt.manager is not None and rt.manager.is_alive()]
    for tid, rt in others:
        rt.stop.set()
        try:
            task = download_store.get_task(tid)
            if task and task["status"] == "running":
                download_store.update_task(tid, status="paused")
        except Exception:                     # noqa: BLE001 - 单个失败不影响其它
            pass


def _expected_data_day(grace_days: int = 0) -> str | None:
    """**本地行情数据应有的最新日期**（交易日，不是今天）。

    这是「数据新不新鲜」的**唯一基准**，不能只看自然日：

    1. **收盘后才期望今天的数据**。盘中（<15:00）或非交易日都往回退一个交易日 ——
       否则每天上午都会被判成「全市场 5585 只数据陈旧」，把「今天本来就没数据」
       误报成缺口。`_market_has_closed_today()` 负责这个判断。
    2. 再用交易日历（拿不到就退化为「工作日」）往前找最近一个已收盘交易日。
    3. 兜底：库里已有的最大日期 —— 本地数据本身就是最准的日历。
    4. 全都拿不到才返回 None，由调用方退回自然日口径。
    """
    back = dt.date.today()
    if not _market_has_closed_today():
        back -= dt.timedelta(days=1)
    for _ in range(grace_days + 8):
        iso = back.isoformat()
        if _is_trade_day(back):
            return iso
        back -= dt.timedelta(days=1)
    latest = price_store.code_latest_dates()
    if latest:
        return max(str(day) for day in latest.values())
    return None


def _market_has_closed_today(days: set[str] | None = None) -> bool:
    """今天是否已经收盘（非交易日直接算「已收盘」——今天本就没有新数据）。"""
    now = dt.datetime.now()
    try:
        from features.market.service import _a_share_is_trade_day
        if not _a_share_is_trade_day(now, days):
            return True
    except Exception:                           # noqa: BLE001 - 日历不可用则按时间判断
        pass
    return (now.hour, now.minute) >= (15, 0)


def _is_trade_day(day: dt.date, days: set[str] | None = None) -> bool:
    """是否交易日：优先交易日历，取不到退化为「工作日」。

    `days` = 已取好的日历快照（一次请求内复用，避免重复联网）。
    """
    try:
        from features.market.service import _a_share_is_trade_day
        return _a_share_is_trade_day(dt.datetime.combine(day, dt.time()), days)
    except Exception:                           # noqa: BLE001 - 日历不可用按工作日退化
        return day.weekday() < 5


def _median_day(days: list[str]) -> str | None:
    """一组 YYYY-MM-DD 的中位数（ISO 字符串排序即日期序，可直接排）。"""
    if not days:
        return None
    ordered = sorted(str(day) for day in days if day)
    if not ordered:
        return None
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return min(ordered[mid - 1], ordered[mid])


# 覆盖区间与「陈旧度」都要用全库聚合，同一轮刷新里复用同一份结果：
SPAN_CACHE_TTL = 60.0
_span_cache: tuple[float, dict[str, str], dict[str, str]] | None = None


def _spans() -> tuple[dict[str, str], dict[str, str]]:
    """(每只票最新日 K 日期, 每只票最早日 K 日期) —— **一次全表扫描**取全。

    两端本来是两次独立的全表聚合（实测各 ~1.1 秒），而「单日策略日期上下文」
    两个都要 → 白等一倍时间。合并成一次 `GROUP BY code` 后只剩一次扫描，
    单独只要一端的调用点成本不变（同一趟扫描顺带算出另一端而已）。

    缓存 TTL 很短：只为消掉同一次刷新里的重复扫描，代价是下载过程中
    覆盖区间最多滞后 SPAN_CACHE_TTL 秒。
    """
    global _span_cache
    now = time.time()
    if _span_cache and now - _span_cache[0] < SPAN_CACHE_TTL:
        return _span_cache[1], _span_cache[2]
    try:
        latest, earliest = price_store.code_date_spans()
    except Exception:                             # noqa: BLE001 - 聚合失败按无数据处理
        return {}, {}
    _span_cache = (now, latest, earliest)
    return latest, earliest


def warm_spans() -> None:
    """后台预热覆盖区间聚合（不阻塞调用方）。

    单日策略页首次取「日期上下文」就要用这份聚合（一次全表扫描 ~1 秒），
    而它在页面主路径上：预热掉这一秒，用户首次打开策略页就不用干等。
    """
    def _run():
        try:
            _spans()
        except Exception:                         # noqa: BLE001 - 预热失败不影响正常请求
            pass
    threading.Thread(target=_run, name="span-warm", daemon=True).start()


def _coverage_span() -> tuple[str | None, str | None]:
    """**多数股票都覆盖到的区间**（下载页展示用）。

    不用「库里最早 / 最晚」，那会被一只极端股票带偏：某只 2005 年上市的
    老票会把起点拉到 2005，看起来像「全库覆盖 20 年」，其实多数票没有。
    也不用交集（交集会被那一只最短的票压到很窄）。因此两端各取**中位数**：
    一半股票比它早、一半比它晚，代表「典型水平」的覆盖边界。
    """
    latest, earliest = _spans()
    shared = set(earliest) & set(latest)
    if not shared:
        return None, None
    return (_median_day([earliest[code] for code in shared]),
            _median_day([latest[code] for code in shared]))


def _downloaded_staleness() -> tuple[int, int, list[str], str | None]:
    """(已下载只数, 数据陈旧的只数, 陈旧示例, 库里最新的日K日期)。

    判定口径：**只看库里已经下过的股票** —— 没下过的股票不算缺口。

    ⭐ 「陈旧」的基准是**交易日**，不是自然日（第 24 项）。原先用
    `今天 - FRESHNESS_DAYS 个自然日` 当阈值，把周末与节假日全算了进去，
    最多让阈值偏松 4 天（长假后连续几个交易日都被判成「不陈旧」）。
    现改为按 `_expected_data_day()`给出的应有日期逐票判定。
    """
    latest, earliest = _spans()
    if not latest:
        return 0, 0, [], None
    expected = _expected_data_day()
    if expected is None:
        # 交易日历与本地数据都给不出基准时，退回原先的自然日口径
        expected = (dt.date.today() - dt.timedelta(days=FRESHNESS_DAYS)).isoformat()
    expected_date = dt.date.fromisoformat(expected) if expected else None
    # 停牌 / 退市票长期落后是「补也补不到」，不计入陈旧，避免拖垮自动更新资格。
    #
    # ⚠️ 两套判定都要看（2026-11-09 实测）：
    #   ① `stock_status` 的运行期标记：取数彻底失败且被判定为停牌/退市时打上的
    #      —— 这是**权威口径**，几百只退市股全在这里；
    #   ② `_is_suspended` 的时间落后口径（落后 > 30 天且曾有 ≥ 60 天历史）——
    #      覆盖还没被标记过的长期停牌股。
    # 之前**只有 ②**：退市股库内最新日停在退市前（实测落后 7~28 天，够不到 30 天门槛），
    # 于是它们天天算「陈旧」→ 每天晚上重排重试（每只 20~40 秒）→ 陈旧数永远降不下来
    # →「自动更新」开关被永久判为不可开启（截图里那句「先补齐过期历史」）。
    suspended = stock_status.suspended_like_codes()
    stale = sorted(
        code for code, day in latest.items()
        if str(day) < expected
        and code not in suspended
        and not _is_suspended(code, expected_date, latest=str(day), earliest=earliest.get(code))
    )
    return len(latest), len(stale), stale[:10], max(str(day) for day in latest.values())


# 长期停牌 / 已无新数据的股票天然落后，不该因此锁死自动更新：
# 允许「落后超过 FRESHNESS_DAYS 天的只数」在 10 只或已下载总数的 1% 以内（取大者）。
STALE_TOLERANCE_MIN = 10
STALE_TOLERANCE_RATIO = 0.01

# 停牌 / 退市判定：库里曾有正常交易历史，但最新日长期落后于应有交易日。
# 用来避免把「补也补不到」的票记成失败（反复重试、刷屏、拖累自动更新资格）。
SUSPENDED_GAP_DAYS = 30             # 真正停牌/退市通常已落后一个月以上；10 天太短，会把「两周没跑下载」误判成停牌
SUSPENDED_HISTORY_MIN_DAYS = 60     # 且曾有至少这么长的交易历史（区别于上市不久的新股）
# 取数失败兜底改用「失败模式」判定停牌/退市时的全局故障阈值：
# 已落定项里失败占比 ≥ 此值，视为数据源/网络整体故障，不标任何个股停牌。
GLOBAL_FAIL_RATE = 0.5
# _stamp_span 并集起点粗筛：最新日落后 ≥ 此自然日（远超过「没跑下载」空窗）的票排除出起点，
# 与运行时的「失败模式」标记互补——还没被标记的长期停牌股也不拖低显示区间。
SUSPENDED_GAP_QUICK = 7


def _auto_eligible(downloaded: int, stale: int) -> bool:
    """能否开启「每天自动更新」：历史基本到位即算过（容忍少量停牌股）。"""
    if downloaded <= 0:
        return False
    return stale <= max(STALE_TOLERANCE_MIN, int(downloaded * STALE_TOLERANCE_RATIO))


def _auto_due_today(stored: dict[str, str]) -> bool:
    """今天是否还需要再跑一轮自动更新（18:00 之后调用）。

    只看 `auto_last_run == today` 不够：`update_settings(auto_update=True)` 是
    「保存即生效」，会立刻起跑一轮。如果那时是**盘中**（<15:00），
    `_expected_data_day()` 只能给出上一交易日，这一轮注定拿不到当天数据，
    却被登记成「今天已更新」→ 收盘后那一轮被跳过 → 当天日线整天缺失。
    因此再比一次「上一轮补到的 span_end」与「现在应到位的交易日」：
    只有补到 `need` 才算今天真的跑过。
    """
    if stored.get("auto_last_run") != dt.date.today().isoformat():
        return True
    need = _expected_data_day() or ""
    done = str(stored.get("auto_last_span_end") or "")
    if not need or done < need:
        return True
    # 目标日盖到了，还要看**实际覆盖**：`auto_last_span_end` 只是那轮的目标日，
    # 不代表每只票都真补到了（本地 tdx 只到前一日时，任务会「全绿完成」却整批
    # 停在上一交易日）。这里复用 `auto_state` 的 `eligible`（自带 300 秒缓存，
    # 不会每分钟扫一遍全库）。未达标就按 `_auto_retry_allowed` 的节奏继续补。
    try:
        return not bool(auto_state().get("eligible"))
    except Exception:                         # noqa: BLE001 - 判定失败时保守重试
        return True


def _auto_retry_allowed(stored: dict[str, str]) -> bool:
    """距离上一次 auto 尝试是否已超过 `AUTO_RETRY_MINUTES`。

    `_auto_due_today` 为真时全天都会尝试补，但数据源当天若还没发布（比如刚收盘
    东财还没出当日数据），任务跑完仍是落后 → 下一轮又会建任务。用「尝试时间戳」
    限频：最近 N 分钟内已经发起过就不重建，避免每 60 秒刷一次。
    """
    raw = stored.get("auto_last_try_at")
    if not raw:
        return True
    try:
        last = float(raw)
    except (TypeError, ValueError):
        return True
    return (time.time() - last) >= AUTO_RETRY_MINUTES * 60


def _options_for(mode: str, *, source: str = SOURCE_ONLINE, start_date: str | None = None,
                 concurrency: int = DEFAULT_CONCURRENCY,
                 rate_limit: float = DEFAULT_RATE_LIMIT,
                 with_reference: bool = True,
                 force_reference: bool = False,
                 kind: str = KIND_BARS,
                 overlap_days: int = 0,
                 weekly_refresh: bool = False) -> dict[str, Any]:
    """组装任务选项：手动 / 自动 / 闲时共用一套，分界点与分段数不重复实现。"""
    begin: dt.date | None = None
    if mode == MODE_FULL:
        begin = _option_date({"start_date": start_date}, "start_date") or _default_start_date()
    split = _split_date()
    # 锁仓补采没有时间窗概念（股东数据按季披露）；财报按报告期取整张利润表；
    # 指数由 sync_index 自己判增量 —— 三者都固定跑一轮。
    if kind in (KIND_LOCKUP, KIND_FINANCIAL, KIND_INDICES):
        phases = 1
    elif source == SOURCE_TDX:
        # 本地通达信只跑一轮：本机有几年的日线就同步几年，不再联网补更早的历史
        #（系统里最长的需求是 MA60 / RPS≈250 日，5 年绰绰有余）
        phases = 1
    else:
        phases = 2 if (mode == MODE_FULL and begin is not None and begin < split) else 1
    return {
        "mode": mode,
        "kind": kind,
        "source": source,
        "start_date": begin.isoformat() if begin else None,
        "split_date": split.isoformat(),
        "phases": phases,
        "concurrency": _clamp_int(concurrency, DEFAULT_CONCURRENCY, 1, MAX_CONCURRENCY),
        "rate_limit": max(0.1, min(20.0, float(rate_limit or DEFAULT_RATE_LIMIT))),
        "with_reference": bool(with_reference),
        "force_reference": bool(force_reference),
        "overlap_days": max(0, int(overlap_days or 0)),
        "weekly_refresh": bool(weekly_refresh),
    }


def _trade_days_snapshot() -> set[str]:
    """交易日历**快照**：整个请求只取一次，供所有交易日判定复用。

    没有它时，一次 `trading_day_context` 会调十几次 `_is_trade_day`，
    而每次都要问一遍日历 —— 网络不通时就是十几次 × 超时。

    ⚠️ **不等网络**（`blocking=False`）：日历接口要抢 V8 全局锁，后端正跑着
    别的新浪接口时它会排队等锁（实测 8 秒取不到）。这个接口在页面主路径上，
    等不得 —— 缓存空就退化为「按工作日」判定，并让后台线程补拉；
    返回值里的 `calendar_ready` 会告诉前端「这轮是降级结果」，前端随后补取。
    """
    try:
        from features.market.service import _a_share_trade_days
        return _a_share_trade_days(blocking=False)
    except Exception:                               # noqa: BLE001 - 日历不可用按工作日退化
        return set()


def _prev_trade_day(day: dt.date, days: set[str] | None = None) -> dt.date:
    """`day` 之前（不含）最近一个交易日；日历不可用时 `_is_trade_day` 退化为工作日。"""
    cur = day - dt.timedelta(days=1)
    for _ in range(14):
        if _is_trade_day(cur, days):
            return cur
        cur -= dt.timedelta(days=1)
    return day - dt.timedelta(days=1)


def _next_trade_day(day: dt.date, days: set[str] | None = None) -> dt.date:
    """`day` 之后（不含）最近一个交易日；日历不可用时 `_is_trade_day` 退化为工作日。"""
    cur = day + dt.timedelta(days=1)
    for _ in range(14):
        if _is_trade_day(cur, days):
            return cur
        cur += dt.timedelta(days=1)
    return day + dt.timedelta(days=1)


def _earliest_covered_day(earliest: dict[str, str]) -> str:
    """库里「多数票已覆盖」的最早日期（可选执行日的下界）。

    取**中位数**而不是最小值：一只 2005 年上市的极端老票会把最小值拉到
    2005，看起来像可选十几年前，实际多数票那几年根本没数据。也不用交集
    （会被那一只覆盖最短的票压得很窄）。中位数代表典型水平。

    入参是 `code_earliest_dates()` 的结果（每只票的最早日 K 日期）——
    不是 `code_latest_dates()`（那是最新日期，中位数会落在最近几天）。
    """
    if not earliest:
        return ""
    days = sorted(str(v)[:10] for v in earliest.values() if v)
    if not days:
        return ""
    mid = len(days) // 2
    return days[mid] if len(days) % 2 else min(days[mid - 1], days[mid])


# 「行情数据是否齐」的判据（**单一来源**，2026-11-23 重写）
#
# 🔴 **不再用比例阈值**：旧做法是「落后于基准日的只数 > max(5, 总数×1%)」，
#   天生脆弱 —— 2026-11-20 实测 65 只停牌/退市票就把 1% 顶穿（阈值 56 < 65），
#   明明 5572/5637 已更新到信号日却被拦；少几只真漏下载又放过；
#   而且拦了只给一个比例，看不出「到底缺哪几只」。
#
# 新做法（逐票，三层）：
#   ① **豁免集** = 「本来就没有」的票 —— 补也补不到，不算缺口：
#      · 停牌 / 退市：`core.stock_status` 的逐票标记（下载失败推导 + 取数成功自愈）；
#      · 未上市：交易所**真实上市日** > 信号日（1793a50 落盘在 `core/price_store`）。
#   ② **缺口集** = 落后于信号日 且 不在豁免集 → **非空即「没齐」**，
#      并把清单（代码）给出去 —— 用户能看见缺哪几只、该补哪几只。
#   ③ **下载任务结论**作为**佐证**：最近一次全市场任务的状态 / 失败清单，
#      回答「这轮试过没有、试过还是失败」—— 让人知道该等还是该重跑。
#
# ⚠️ 为什么任务状态**不能当唯一判据**：现有任务都是「按缺口排队」的增量任务
#   （scope='downloaded'，只排当时落后的票），**不是**「全市场覆盖」任务 →
#   「任务成功」并不等于「全市场都齐」。它只能当佐证。
#
# ⚠️ 停牌标记有**滞后**（标记来自下载失败推导）：今天刚停牌的票要等下一轮
#   下载连续失败后才写标记；那一轮任务把它记成 failed → 由 ① 的豁免 + ③ 的
#   失败清单共同兜住。
#
# ⚠️ 与下载侧「自动更新资格」那套阈值（`STALE_TOLERANCE_MIN/RATIO`）**不是
#   一回事**：那套是「能不能开自动更新」，已经先排除了停牌/退市票；
#   这套是「运行前拦不拦人」。
def _gap_exemptions(signal_day: str, stale: list[str]) -> dict[str, Any]:
    """豁免集：**本来就没有**信号日行情的票（停牌/退市 + 未上市）。

    返回 {"suspended": [...], "not_listed": [...], "listing_ready": bool}。

    ⚠️ 上市日表取不到时**不豁免未上市**（宁可误拦也不误放），并把
      `listing_ready=False` 透出去 → 调用方要显式声明「上市日表不可用」。
    """
    out: dict[str, Any] = {"suspended": [], "not_listed": [], "listing_ready": False}
    if not stale:
        return out
    suspended = stock_status.suspended_like_codes()
    out["suspended"] = sorted(c for c in stale if c in suspended)
    try:
        listing = price_store.listing_dates()
    except Exception:                                 # noqa: BLE001 - 取不到按「不豁免」处理
        listing = {}
    out["listing_ready"] = bool(listing)
    if listing:
        not_listed = []
        for c in stale:
            day = str(listing.get(c) or "")[:10]
            # 上市日 **晚于** 信号日 → 那天它还没上市（当天上市的不豁免：
            # 上市首日就该有行情）。
            if day and day > signal_day:
                not_listed.append(c)
        out["not_listed"] = sorted(not_listed)
    return out


def _latest_market_task() -> dict[str, Any] | None:
    """最近一次**已完成**的全市场相关下载任务（scope='all' / 'downloaded'）。

    只认「全市场相关」的两类 scope：'all'（全市场）与 'downloaded'（库里已下载
    的票 = 日常自动更新用的那个）。指定代码 / 指数 / 锁仓的任务不代表全市场，
    不能拿来当「全市场数据齐」的证据。
    """
    best: tuple[str, dict[str, Any]] | None = None
    for task in download_store.list_tasks(50):
        if str(task.get("status") or "") != "completed":
            continue
        if str(task.get("scope") or "") not in ("all", "downloaded"):
            continue
        stamp = str(task.get("created_at") or "")
        if best is None or stamp > best[0]:
            best = (stamp, task)
    return best[1] if best else None


def download_task_state(signal_day: str) -> dict[str, Any]:
    """最近一次全市场下载任务的结论（给前端当「依据」展示）。

    `covers_signal_day` = 这一轮的目标日盖到了信号日 —— 没盖到就不能拿它当
    「这一轮把全市场补齐了」的证据（增量任务只排当时落后的票）。
    """
    task = _latest_market_task()
    if task is None:
        return {"available": False,
                "reason": "没有找到已完成的全市场下载任务（数据齐否改用逐票核对）"}
    options = task.get("options") or {}
    span_end = str(options.get("span_end") or "")[:10]
    return {
        "available": True,
        "id": str(task.get("id") or ""),
        "origin": str(task.get("origin") or ""),
        "status": str(task.get("status") or ""),
        "created_at": str(task.get("created_at") or ""),
        "finished_at": str(task.get("finished_at") or ""),
        "span_end": span_end,
        "covers_signal_day": bool(span_end) and span_end >= signal_day,
        "total": int(task.get("total") or 0),
        "completed": int(task.get("completed") or 0),
        "failed": int(task.get("failed") or 0),
        "skipped": int(task.get("skipped") or 0),
        "suspended": int(task.get("suspended") or 0),
    }


def market_gap(signal_day: str, latest: dict[str, str] | None = None) -> dict[str, Any]:
    """全市场「数据齐否」：逐票事实 + 豁免集 → **缺口清单**。

    返回：
      · `gap_codes` / `gap_count`：真缺口（落后于信号日且不在豁免集里）；
      · `exempt_suspended` / `exempt_not_listed`：豁免了多少只停牌 / 未上市；
      · `stale_total`：落后总数（含被豁免的）；
      · `task_state`：最近一次全市场下载任务的结论（佐证）；
      · `tried_failed`：缺口里「这一轮下载器试过、但失败」的票（区分「没排进
        队列」与「试了没成」）。
    """
    if latest is None:
        latest, _earliest = _spans()
    stale = sorted(c for c, d in latest.items() if str(d)[:10] < signal_day)
    exempt = _gap_exemptions(signal_day, stale)
    gap = sorted(set(stale) - set(exempt["suspended"]) - set(exempt["not_listed"]))
    state = download_task_state(signal_day)
    tried_failed: list[str] = []
    if state.get("available") and state.get("id"):
        try:
            failed = {str(f.get("code") or "") for f in download_store.failures(str(state["id"]))}
            tried_failed = sorted(failed & set(gap))
        except Exception:                             # noqa: BLE001 - 佐证取不到不影响判据
            tried_failed = []
    return {
        "signal_day": signal_day,
        "gap_codes": gap,
        "gap_count": len(gap),
        "stale_total": len(stale),
        "exempt_suspended": len(exempt["suspended"]),
        "exempt_not_listed": len(exempt["not_listed"]),
        "listing_ready": bool(exempt["listing_ready"]),
        "task_state": state,
        "tried_failed": tried_failed,
    }



def trading_day_context(target: str | None = None) -> dict[str, Any]:
    """「单日策略」日期上下文：今天 / 是否交易日 / 是否收盘 / 目标执行日。

    口径恒为「**前一交易日收盘信号 → 本交易日执行**」（A 股 T+1）：
      · 交易日收盘前：默认执行日 = 今天（用上一交易日收盘信号，今天还能下单）；
      · 收盘后 / 非交易日：默认执行日 = 下一交易日（用刚收盘这天的信号）。

    `target`（YYYY-MM-DD，可选）：用户选定的执行日。给定后反查它对应的
    **信号日**（该日之前的最近交易日）并按信号日判定数据齐否 —— 日期控件
    可任选一天，所以这里必须支持任意日期，而不是只有「今天/明天」两个候选。

    `data_ready` 按信号日判定全市场覆盖率（与 `freshness` 同样的 1% 容忍，
    停牌/退市股不会误伤）。

    ⚠️ 这个接口在**页面主路径**上（进策略页就要拿默认执行日），必须快：
    交易日历**只取一次快照**、全库聚合**只扫一遍**，否则网络抖动时
    前端 20 秒超时拿不到日期（实测：日历失败不冷却时这个接口要 165 秒）。
    """
    days = _trade_days_snapshot()             # 一次快照，下面所有判定共用
    today = dt.date.today()
    is_trade = _is_trade_day(today, days)
    closed = _market_has_closed_today(days)
    next_day = _next_trade_day(today, days)

    # 默认执行日：收盘前=今天，收盘后/非交易日=下一交易日
    default_exec = today if (is_trade and not closed) else next_day
    picked: dt.date | None = None
    if target:
        try:
            picked = dt.date.fromisoformat(str(target)[:10])
        except (TypeError, ValueError):
            picked = None
    exec_day = picked or default_exec
    # 选到非交易日（如周六）时**顺延到下一个交易日**再执行 —— 周末不开市，
    # 「周六执行」没有意义。（不是往前顺：往前会用更早的信号，跟「目标执行日
    # 之后的市场」对不上。）
    if not _is_trade_day(exec_day, days):
        exec_day = _next_trade_day(exec_day, days)
    # 信号日 = 执行日**之前**的最近交易日（执行日当天的收盘数据要到收盘后才有，
    # 用它当信号会取到尚不存在的数据）。
    signal_day = _prev_trade_day(exec_day, days)
    sig_iso = signal_day.isoformat()

    latest, earliest = _spans()                # 一次扫描同时给出两端
    total = len(latest)
    # 逐票事实 + 豁免集：停牌/退市、未上市**不算缺口**（本来就没有，补也补不到）
    gap = market_gap(sig_iso, latest)
    covered = total - gap["stale_total"]
    return {
        "today": today.isoformat(),
        "is_trade_day": is_trade,
        "market_closed": closed,
        "prev_trade_day": _prev_trade_day(today, days).isoformat(),
        "next_trade_day": next_day.isoformat(),
        # 可选下界 = 库里最早有数据的交易日（多数票覆盖到的起点）。日期控件
        # 可以往回选历史日期，算那天的单日策略；早于它就没有行情可用。
        "min_exec_date": _earliest_covered_day(earliest),
        "default_exec_date": default_exec.isoformat(),
        "exec_date": exec_day.isoformat(),
        "picked_date": (picked or default_exec).isoformat(),
        "signal_date": sig_iso,
        "exec_is_trade_day": _is_trade_day(exec_day, days),
        "picked_is_trade_day": _is_trade_day(picked or default_exec, days),
        # 交易日历是否真的拿到了（False = 本轮按「工作日」降级，节假日可能判错，
        # 前端据此稍后补取一次）
        "calendar_ready": bool(days),
        "covered": covered,
        "total": total,
        "data_ready": total > 0 and gap["gap_count"] == 0,
        # 缺口明细：给前端显示「到底缺哪几只」+「豁免了多少只停牌/未上市」
        "gap": gap["gap_count"],
        "gap_codes": gap["gap_codes"][:20],
        "exempt_suspended": gap["exempt_suspended"],
        "exempt_not_listed": gap["exempt_not_listed"],
        "listing_ready": gap["listing_ready"],
        "task_state": gap["task_state"],
        "tried_failed": gap["tried_failed"][:20],
    }


def freshness(codes: list[str] | None = None,
              expected_day: str | None = None) -> dict[str, Any]:
    """行情数据新鲜度（第 24 项）：K 线页 / 策略页运行前的前置检查。

    `codes` 为空 = 统计全市场（策略页的用法）。**判定基准是交易日**
    （`_expected_data_day`），不是自然日 —— 否则盘中与长假后都会误报缺口。
    `expected_day` 可覆盖基准日：单日策略选定「执行日」后，要按其对应的
    **信号日**判定数据齐否，而不是笼统按「应有最新交易日」。

    返回 `need_refresh` 给前端决定「是否要先补数据」。刻意**不在这里自动启动
    下载**：全市场一轮 60~80 分钟（实测吞吐 1.2~1.4 只/秒），同步等待不现实；
    该由自动更新提前把数据补齐，这里只负责如实报告 + 提供单只补齐入口。
    """
    wanted = [str(c).strip() for c in (codes or []) if str(c).strip()]
    latest, _earliest = _spans()          # 全表聚合（带缓存；原先每次直接扫表）
    if not latest:
        return {"expected": expected_day, "total": 0, "covered": 0, "stale": 0,
                "latest": None, "need_refresh": bool(wanted), "checked": [],
                "market_closed": _market_has_closed_today(),
                "next_trade_day": _next_trade_day(dt.date.today()).isoformat()}
    expected = expected_day or _expected_data_day()
    if wanted:
        # 指定 codes（K 线页单只校验）：逐只精确判定，**不豁免**
        # （停牌票显示「陈旧」是对的 —— 它确实没有数据）。
        checked = [c for c in wanted if c in latest]
        # 库里完全没有的票也算缺口（第一次打开的新股）
        missing = [c for c in wanted if c not in latest]
        covered = sum(1 for c in checked if str(latest[c]) >= expected)
        stale_codes = sorted(c for c in checked if str(latest[c]) < expected)
        stale_count = len(stale_codes)
        _need = bool(stale_codes or missing)
        gap_info: dict[str, Any] = {}
    else:
        # 全市场（策略页用法）：**逐票事实 + 豁免集**，不再用比例阈值。
        # 豁免：停牌/退市、未上市（本来就没有信号日行情，补也补不到）。
        gap = market_gap(expected, latest)
        checked = list(latest.keys())
        missing = []
        covered = len(checked) - gap["stale_total"]
        stale_codes = list(gap["gap_codes"])
        # stale 保持旧语义「落后于基准日的只数」（含被豁免的停牌 / 未上市），
        # 这样 covered + stale = total 仍然成立；真缺口看 gap / gap_codes。
        stale_count = gap["stale_total"]
        _need = gap["gap_count"] > 0
        gap_info = {
            "gap": gap["gap_count"],
            "gap_codes": gap["gap_codes"][:20],
            "exempt_suspended": gap["exempt_suspended"],
            "exempt_not_listed": gap["exempt_not_listed"],
            "listing_ready": gap["listing_ready"],
            "task_state": gap["task_state"],
            "tried_failed": gap["tried_failed"][:20],
        }
    return {
        "expected": expected,
        "total": len(wanted) if wanted else len(latest),
        "checked": len(checked),
        "covered": covered,
        "stale": stale_count,
        "missing": len(missing),
        "latest": max(str(d) for d in latest.values()),
        "need_refresh": _need,
        "stale_examples": (stale_codes + missing)[:10],
        "market_closed": _market_has_closed_today(),
        "next_trade_day": _next_trade_day(dt.date.today()).isoformat(),
        **gap_info,
    }


def sync_one(code: str) -> dict[str, Any]:
    """**同步**补齐单只股票的日 K（第 24 项，K 线页用）。

    与遍历下载共用 `price_service`（同一套数据源与降级逻辑），但走单只同步：
    实测 1~3 秒，页面等得起。顺带把复权因子、流通股本一起同步 ——
    后者是筹码分布的前置，只补 K 线会让筹码页算出「因子缺失」的空值。
    """
    from core import price_service
    bars = price_service.sync_bars(code)
    detail: dict[str, Any] = {"bars": bars}
    for name, fn in (("factors", price_service.sync_factors),
                     ("share_capital", price_service.sync_share_capital),
                     # 锁仓系数一并补：K 线页进入就顺手把筹码峰的前置数据备齐，
                     # 用户切到筹码 / 策略页时不必再等一次东财取数。
                     ("lockup", stock_profile.sync_lockup)):
        try:
            detail[name] = fn(code)
        except Exception as exc:                   # noqa: BLE001 - 附加项失败不否决补齐
            detail[name] = {"ok": False, "error": str(exc)}
    expected = _expected_data_day()
    actual = None
    try:
        actual = price_store.latest_bar_date(code)
    except Exception:                             # noqa: BLE001
        actual = None
    return {"code": code, "expected": expected, "latest": actual,
            "fresh": bool(actual and expected and str(actual) >= expected),
            "detail": detail}


def _find_pending_auto_task() -> str | None:
    """还没跑完的「自动更新」任务 id（取最近的一个），没有则 None。

    只认 `origin=auto`：手动任务是用户自己安排的，闲时任务走
    `_ensure_idle_task`。候选里排除已完成 / 已取消的 —— 取消就该生效；
    remaining<=0 视为已跑完（只是没落 finished），交给调度重开。

    不限「今天创建」—— 原先只认今天的 paused 任务，于是昨天 / 更早遗留的
    断点永远卡在 paused、无人续跑（除非重启后端）。现在调度每轮都会接管它们。
    """
    best: tuple[str, str] | None = None
    for task in download_store.list_tasks(200):
        if task.get("origin") != ORIGIN_AUTO:
            continue
        if task["status"] in ("completed", "cancelled"):
            continue
        if download_store.remaining(task["id"]) <= 0:
            continue
        stamp = str(task.get("created_at") or "")
        if best is None or stamp > best[1]:
            best = (task["id"], stamp)
    return best[0] if best else None


def _iso_week() -> str:
    """当前 ISO 周标签，如 '2026-W43'。用于「每周一次」去重——按 ISO 周而非死磕周五，
    节假日顺延到新周首次调度也不会漏跑或重复跑。"""
    return dt.date.today().strftime("%G-W%V")


def _kick_weekly_refresh() -> str | None:
    """**周度修订回收**：每个 ISO 周一次，把已下载股票的「最近 N 天」重拉一遍，
    兜回数据源（akshare/东财）对近段日线的事后修订——每日纯增量已不再回拉重叠，
    这类修订只能靠周期性重拉来回收。

    按 `weekly_refresh_last_iso`（ISO 周）去重：本周没跑过才起，跑完登记；
    周五碰上休市则顺延到新周首次调度。只排确有数据的股票；无待回收时登记一次，
    免得每天空扫。任务带 `overlap_days>0`，`_download_one` 据此把起点抬到最新日-N 天。
    """
    if _has_alive_task():
        return None
    latest = price_store.code_latest_dates()
    # 同样排除已判定停牌 / 退市的票：周度回收是「重拉最近 N 天」，而退市票
    # 重拉必然失败（3 源全空 + 3 次重试），几百只就能吃掉半小时。
    suspended = stock_status.suspended_like_codes()
    codes = sorted(c for c, d in latest.items() if d and c not in suspended)
    if not codes:
        download_store.set_setting("weekly_refresh_last_iso", _iso_week())
        return None
    options = _options_for(MODE_INCREMENTAL, concurrency=_idle_concurrency(),
                           rate_limit=IDLE_RATE_LIMIT,
                           overlap_days=WEEKLY_OVERLAP_DAYS, weekly_refresh=True)
    # 展示窗口反映 overlap：起点=最早那只的 [最新日-N]；终点=今天
    _stamp_span(options, codes, latest)
    task_id = "wk-" + uuid.uuid4().hex
    download_store.create_task(task_id, "downloaded", options, codes, 1, origin=ORIGIN_AUTO)
    _spawn(task_id, options)
    return task_id


def _kick_auto_update() -> str | None:
    """给「库里已下载的股票」补最新数据（每日自动更新）。

    只排「库内最新 < 应有交易日」的股票：都已最新时**根本不建任务**。
    原先固定把全部已下载股票排进队列，于是每天都要把 5585 只全程巡检一遍
    （每只都发一次 14 天重叠请求），用户看到的就像「增量刚补完又开始重新下了」；
    而且只要上一个任务没跑完（重启/暂停），`auto_last_run` 就不会登记，重启后再排一遍。
    """
    latest = price_store.code_latest_dates()
    if not latest or _has_alive_task():
        return None
    expected = _expected_data_day()
    # ⚠️ 排除**已被判定为停牌 / 退市**的票（2026-11-09 实测）。
    # 这些票库内最新日停在退市前（落后 7~28 天），够不到 `_is_suspended` 的 30 天门槛，
    # 于是天天被排进队列；而它们取数必然失败（3 源各超时一轮），每只 20~40 秒
    # → 每晚自动更新的尾部要磨掉半小时，且陈旧数永远降不下来。
    # 它们的标记来自运行期的取数失败判定（`stock_status`），成功取到数据时会自愈清除；
    # 万一误判，手动「全市场」任务不走这个过滤，仍能把它们救回来。
    suspended = stock_status.suspended_like_codes()
    codes = sorted(code for code, day in latest.items()
                   if (not expected or str(day) < expected) and code not in suspended)
    if not codes:
        return None
    _ensure_disk_space(len(codes), MODE_INCREMENTAL)
    options = _options_for(MODE_INCREMENTAL, concurrency=_idle_concurrency(),
                           rate_limit=IDLE_RATE_LIMIT)
    # 增量窗口：每只从库内最新日 -14 天补到今天，这里记下并集供下载页展示
    _stamp_span(options, codes, latest)
    task_id = "dl-" + uuid.uuid4().hex
    download_store.create_task(task_id, "downloaded", options, codes, 1, origin=ORIGIN_AUTO)
    # 记一次「尝试时间」，用于 `_auto_retry_allowed` 限频。注意 `auto_last_run` 仍只在
    # 任务真正跑完时登记，这里只是「我发起过一次尝试」的时间戳。
    download_store.set_setting("auto_last_try_at", str(time.time()))
    _spawn(task_id, options)
    return task_id


def _kick_lockup_update() -> str | None:
    """锁仓系数的**定期刷新**：新一季十大流通股东出齐后自动补采。

    与日线的每日自动更新分开排队（`_scheduler_tick` 里串行调用），
    两者都慢，并行会互相抢带宽与东财配额。

    当天已跑过（`lockup_last_run`，由 `_run` 在任务真正跑完时登记）就不再起；
    没有待补采的股票时也登记一次，免得每天白扫一遍全表。
    """
    if _has_alive_task():
        return None
    pending = _lockup_pending()
    if not pending:
        download_store.set_setting("lockup_last_run", dt.date.today().isoformat())
        return None
    options = _options_for(MODE_INCREMENTAL, concurrency=_idle_concurrency(),
                           rate_limit=LOCKUP_RATE_LIMIT,
                           with_reference=False, kind=KIND_LOCKUP)
    task_id = "lk-" + uuid.uuid4().hex
    download_store.create_task(task_id, "downloaded", options, pending, 1, origin=ORIGIN_AUTO)
    _spawn(task_id, options)
    return task_id


def _resume_idle(task_id: str, task: dict[str, Any]) -> None:
    """把闲时任务拉起来，并把并发降到闲时档位。"""
    options = dict(task.get("options") or {})
    options["concurrency"] = _idle_concurrency()
    # 限速按**任务类型**给，不能一刀切：锁仓任务走东财「十大流通股东」接口，
    # 限流比日 K 严得多（要低档），被覆盖成 8.0 的话很容易整片取不到。
    options["rate_limit"] = (LOCKUP_RATE_LIMIT
                             if options.get("kind") == KIND_LOCKUP
                             else IDLE_RATE_LIMIT)
    download_store.update_options(task_id, options)
    with _runtimes_lock:
        runtime = _runtimes.get(task_id)
        alive = runtime is not None and runtime.manager is not None and runtime.manager.is_alive()
    if not alive:
        download_store.requeue_running(task_id)
    download_store.update_task(task_id, status="running")
    _spawn(task_id, options)


def _revive_idle_task() -> None:
    """重新勾选「闲时下载」时，把上一次被取消的闲时任务恢复成可续跑。

    取消本身依然有效（后台不会自动拉起它），只有用户重新勾选开关才算解除。
    """
    task_id = download_store.get_setting("idle_task_id", "")
    if not task_id:
        return
    task = download_store.get_task(task_id)
    if task is not None and task["status"] == "cancelled":
        download_store.update_task(task_id, status="paused")


def _ensure_idle_task() -> str | None:
    """保证有一个「后台闲时任务」在低并发跑着。

    - 已有任务且还有没跑完的股票 → 接着跑（这就是「接着上次没下完的继续」）；
    - 没有任务 / 已跑完 → 只对**还没排过的股票**建新任务（例如新上市股），
      已经跑过的不再重排，否则每次开启都等于把全市场重下一遍。
    """
    current = download_store.get_setting("idle_task_id", "")
    if current:
        task = download_store.get_task(current)
        # 用户主动取消过的任务**不自动拉起**：取消就该生效，
        # 否则后台会把用户刚停掉的任务复活，表现为「取消不了」。
        if (task is not None and task["status"] != "cancelled"
                and download_store.remaining(current) > 0):
            _resume_idle(current, task)
            return current
    today = dt.date.today().isoformat()
    if download_store.get_setting("idle_refreshed_at", "") == today:
        return None                               # 今天已排过一轮，不再重复拉清单
    covered = download_store.task_code_set(current) if current else set()
    missing = [code for code in _normalize_codes(_universe_codes()) if code not in covered]
    if not missing:
        download_store.set_setting("idle_refreshed_at", today)
        return None
    _ensure_disk_space(len(missing), MODE_FULL)
    options = _options_for(MODE_FULL, concurrency=_idle_concurrency(),
                           rate_limit=IDLE_RATE_LIMIT)
    task_id = "dl-" + uuid.uuid4().hex
    download_store.create_task(task_id, "all", options, missing,
                               options["phases"], origin=ORIGIN_IDLE)
    download_store.set_setting("idle_task_id", task_id)
    _spawn(task_id, options)
    download_store.set_setting("idle_refreshed_at", today)
    return task_id


@_serialized
def _scheduler_tick() -> None:
    """一次调度：到点就补最新数据，空闲就接着补完整历史（两者不同时跑）。"""
    # 每日清理（过期日志 / 诊断包 / 可重建缓存 / 跨周周榜）：
    # **刻意放在最前面** —— 后面的 `if _has_alive_task(): return` 会让清理被长时间
    # 运行的下载任务「饿死」，而有任务在跑时恰恰最需要清日志。
    # `schedule_tick()` 内部按**日期**去重，60 秒一轮进来也只会真的清一次。
    try:
        import cleanup
        cleanup.schedule_tick()
    except Exception:                         # noqa: BLE001 - 清理失败绝不能影响下载调度
        pass

    # 老增量任务补算时间窗（只补一次；同样放在 alive 判断之前，运行中的任务也要补）
    try:
        _backfill_spans()
    except Exception:                         # noqa: BLE001 - 补展示不能影响调度
        pass

    if _has_alive_task():
        return
    stored = download_store.settings_map()
    today = dt.date.today().isoformat()
    # 股票基础主数据（**全市场代码表 + 名称的唯一来源**）：表空则播种；
    # 否则每日增量刷新（有新股才动库，不每次重拉）。
    # ⚠️ 这是**显式刷新**的两个入口之一（另一个是 `POST /api/stock/meta/refresh`）：
    #   旧的「代码表缓存过期 → 后台联网重取」已删除 —— 清单现在直接读本地表，
    #   没必要再维护第二份副本（副本只存代码、不存名称 → 与主数据迟早分叉）。
    try:
        from core import price_store as _ps
        if _ps.stock_meta_count() == 0 or download_store.get_setting(
                "stock_meta_refreshed_at", "") != today:
            result = _ps.refresh_stock_meta()
            # ⚠️ 刷新**失败**时不登记「今天已刷新」——登记了就会整天不再重试，
            # 主数据（也就包括全市场代码表）会一直停在旧值（实测：库里 5931 条
            # 含已退市的票，而当下在市只有 5580 只）。
            if not result.get("error"):
                download_store.set_setting("stock_meta_refreshed_at", today)
                # 旧的「代码表缓存」副本已废弃（清单统一读本地主数据表）→ 清掉，
                # 别在库里留一份没人读的陈旧数据误导后来人。
                download_store.set_setting("universe_codes", "")
    except Exception:                         # noqa: BLE001 - 主数据刷新失败不影响调度
        pass
    if stored.get("auto_update") == "1":
        # 日线自动更新**全天都会尝试**：库里还落后于「应有交易日」就补，不限于
        # 收盘后。否则白天开机看到的永远是前一天；且盘中起的轮次会被 `_auto_due_today`
        # 误判成「今天已更新」而整天跳过（10-27 的事故）。
        # 限频由 `_auto_retry_allowed` 控制：数据源当天尚未发布时不会每 60 秒重建。
        # `_kick_auto_update` 自身只排「库内最新 < expected」的票、且 `_has_alive_task`
        # 拦截并发，所以全天触发也不会重复巡检全市场。
        if _auto_due_today(stored):
            pending = _find_pending_auto_task()
            if pending:
                _resume_idle(pending, download_store.get_task(pending))
            elif _auto_retry_allowed(stored):
                _kick_auto_update()
        # 锁仓系数 / 周度修订回收都在收盘后才做（依赖当日收盘数据、且都慢），
        # 故仍限定 `hour >= AUTO_UPDATE_HOUR`，且与日线串行避免抢带宽。
        if dt.datetime.now().hour >= AUTO_UPDATE_HOUR:
            if stored.get("lockup_last_run") != today:
                _kick_lockup_update()
            if stored.get("weekly_refresh_last_iso") != _iso_week():
                _kick_weekly_refresh()
    if stored.get("idle_download") == "1":
        _ensure_idle_task()


def _scheduler_loop() -> None:
    """后台调度线程。任何一次异常都吞掉，否则线程死了就再也不会自动更新。"""
    while True:
        try:
            _scheduler_tick()
        except Exception:                         # noqa: BLE001
            pass
        time.sleep(SCHEDULER_INTERVAL)


# --------------------------------------------------------------------------- #
# 对外接口
# --------------------------------------------------------------------------- #
def universe_view(scope: str = "all", mode: str = MODE_FULL,
                  source: str = SOURCE_ONLINE, start_date: str | None = None) -> dict[str, Any]:
    """预览某个范围会下载多少只、大约占多大（用于容量提示，真正开始时会再取一次）。"""
    resolved = _resolve_codes(scope, source)
    wanted = _option_date({"start_date": start_date}, "start_date")
    estimated = len(resolved) * _per_stock_bytes(source, mode, wanted)
    free = _disk_free_bytes()
    return {
        "scope": scope,
        "mode": mode,
        "count": len(resolved),
        "codes": resolved[:20],
        "estimated_bytes": estimated,
        "free_bytes": free,
        "disk_ok": free < 0 or free >= estimated + DISK_RESERVE_BYTES,
    }


@_serialized
def start_task(*, scope: str = "all", source: str = SOURCE_ONLINE,
               mode: str = MODE_FULL, start_date: str | None = None,
               concurrency: int = DEFAULT_CONCURRENCY,
               rate_limit: float = DEFAULT_RATE_LIMIT,                with_reference: bool = True,
               force_reference: bool = False,
               kind: str = KIND_BARS,
               force: bool = False) -> str:
    """启动一个遍历下载任务，返回 task_id。

    mode=full（默认）走「先近后远」两轮：全市场先补齐最近 `RECENT_YEARS` 年，
    再回头补更老的历史——中途被打断，也已经拿到了能用的近期数据。
    mode=incremental 只补最新数据（每只按库里最新日期 -14 天重叠），用于日常更新。

    source=tdx 时**只同步本机通达信已有的日线**（实测约 5 年），走一轮、不联网：
    系统里最长的需求是 MA60 / RPS≈250 个交易日，5 年绰绰有余，不再联网补更早的历史。

    kind=lockup 时**只补锁仓系数**（不打日 K）：范围取「已下载日线的股票」，
    且只排「报告期过期或从未采集」的那些，已是最新的直接不进队列。

    kind=indices 时**只同步基准指数**（独立表 `index_bars`，不进个股池）：
    清单取 `core/indices.py`，首次拉全历史、之后按库内最新日增量补。

    kind=financial 时**只刷 PIT 财报**（利润表 + NOTICE_DATE，落独立库
    `financial_reports.db`）：清单取本地 `stock_meta`，已成功的跳过、失败的
    自动重试；与日 K / 锁仓共用下载队列和主进度条。
    """
    if _has_alive_task():
        raise RuntimeError("已有任务正在运行或暂停中，请继续该任务，或取消并等待收尾后再新建")
    if mode not in (MODE_FULL, MODE_INCREMENTAL):
        raise ValueError(f"未知的下载模式：{mode}")
    if source not in (SOURCE_ONLINE, SOURCE_TDX):
        raise ValueError(f"未知的数据来源：{source}")
    if kind not in (KIND_BARS, KIND_LOCKUP, KIND_FINANCIAL, KIND_INDICES):
        raise ValueError(f"未知的任务类型：{kind}")

    if kind == KIND_LOCKUP:
        # 锁仓走东财「十大流通股东」接口，限流比日 K 严得多 → 强制低档，
        # 不管调用方传了多高（前端手动锁仓本来就固定传 3.0）。
        return _start_lockup_task(
            scope=scope, concurrency=concurrency,
            rate_limit=min(float(rate_limit or DEFAULT_RATE_LIMIT), LOCKUP_RATE_LIMIT),
            force_reference=force_reference)

    if kind == KIND_FINANCIAL:
        return _start_financial_task(
            concurrency=min(_clamp_int(concurrency, FINANCIAL_CONCURRENCY, 1, MAX_CONCURRENCY),
                            FINANCIAL_CONCURRENCY),
            rate_limit=min(float(rate_limit or DEFAULT_RATE_LIMIT), FINANCIAL_RATE_LIMIT),
            force=force, start_date=start_date)

    if kind == KIND_INDICES:
        return _start_index_task(concurrency=concurrency, rate_limit=rate_limit)

    if source == SOURCE_TDX:
        mode = MODE_FULL                # 本地同步的语义就是「把完整历史攒齐」
    resolved = _resolve_codes(scope, source)
    if not resolved:
        raise RuntimeError("没有可下载的股票代码")
    # 放不下就别开始，跑到一半才发现更糟
    _ensure_disk_space(len(resolved), mode, source,
                       _option_date({"start_date": start_date}, "start_date"))

    # 分界点与分段数统一由 `_options_for` 决定（手动 / 自动 / 闲时任务走同一套）
    options = _options_for(mode, source=source, start_date=start_date,
                           concurrency=concurrency, rate_limit=rate_limit,
                           with_reference=with_reference,
                           force_reference=force_reference)
    # 增量任务没有统一时间窗，算一次并集写进 options，前端才能显示真实日期
    _stamp_span(options, resolved)
    task_id = "dl-" + uuid.uuid4().hex
    download_store.create_task(task_id, scope, options, resolved,
                               options["phases"], origin=ORIGIN_MANUAL)
    _spawn(task_id, options)
    return task_id


def _start_lockup_task(*, scope: str, concurrency: int,
                       rate_limit: float, force_reference: bool) -> str:
    """建一个「只补锁仓系数」的任务（手动入口，`lk-` 前缀便于在任务列表里认出来）。"""
    resolved = _lockup_universe(scope)
    if not resolved:
        raise RuntimeError("还没有已下载日线的股票，请先下载历史行情")
    pending = resolved if force_reference else _lockup_pending(resolved)
    if not pending:
        raise RuntimeError("所有股票的锁仓系数都已是最新报告期，无需补采")
    options = _options_for(MODE_INCREMENTAL, concurrency=concurrency,
                           rate_limit=rate_limit, with_reference=False,
                           force_reference=force_reference, kind=KIND_LOCKUP)
    task_id = "lk-" + uuid.uuid4().hex
    download_store.create_task(task_id, scope, options, pending, 1, origin=ORIGIN_MANUAL)
    _spawn(task_id, options)
    return task_id


def _start_financial_task(*, concurrency: int, rate_limit: float, force: bool,
                          start_date: str | None = None) -> str:
    """建一个「只刷 PIT 财报」的任务（`fn-` 前缀，便于在任务列表里认出来）。

    时间窗与日 K 下载一致：`start_date` 由界面「起始年份」传入（缺省取
    `DEFAULT_HISTORY_YEARS` 年前的 1 月 1 日），只落公告日 ≥ 起始日的报告。
    旧版同步刷新接口 `/api/system/financial/refresh` 若仍在跑，先拒绝建任务，
    避免两套线程并发写同一张财报库。
    """
    from features.system import financial as financial_service

    if financial_service.refreshing():
        raise RuntimeError("已有财报刷新正在运行，请等它结束后再启动财报下载任务")
    pending = _financial_pending(force=force)
    if not pending:
        raise RuntimeError("财报库已覆盖全部在市股票，无需刷新（如需强制重拉请勾选 force）")
    options = _options_for(MODE_INCREMENTAL, concurrency=concurrency,
                           rate_limit=rate_limit, with_reference=False,
                           kind=KIND_FINANCIAL)
    begin = _option_date({"start_date": start_date}, "start_date")
    options["start_date"] = (begin or dt.date(
        dt.date.today().year - DEFAULT_HISTORY_YEARS, 1, 1)).isoformat()
    options["span_note"] = "PIT 财报按公告日窗口（与日 K 起始年份一致）"
    options["force_financial"] = bool(force)
    task_id = "fn-" + uuid.uuid4().hex
    download_store.create_task(task_id, "financial", options, pending, 1, origin=ORIGIN_MANUAL)
    _spawn(task_id, options)
    return task_id


def _start_index_task(*, concurrency: int, rate_limit: float) -> str:
    """建一个「只同步基准指数」的任务（`ix-` 前缀，便于在任务列表里认出来）。

    指数只有十来条，不占磁盘预估、也不走全市场股票清单（那是裸 6 位代码），
    所以这里不调 `_ensure_disk_space` / `_resolve_codes`；代码直接取
    `core/indices.py`（唯一来源），不做 6 位数字归一（会吃掉市场前缀）。
    """
    codes = _index_codes()
    if not codes:
        raise RuntimeError("基准指数清单为空，无法下载")
    options = _options_for(MODE_INCREMENTAL, concurrency=concurrency,
                           rate_limit=rate_limit, with_reference=False,
                           kind=KIND_INDICES)
    task_id = "ix-" + uuid.uuid4().hex
    download_store.create_task(task_id, "indices", options, codes, 1, origin=ORIGIN_MANUAL)
    _spawn(task_id, options)
    return task_id


def _stamp_span(options: dict[str, Any], codes: list[str],
                latest: dict[str, str] | None = None) -> None:
    """给**增量**任务记下这次真正请求的时间窗（下载页展示用）。

    增量是「逐票只拉库内最新日之后真正新增的交易日」（最新日 + 1 → 今天），
    没有统一区间，所以展示取这些窗口的**并集**：起点取最早那只的起点，终点取今天。
    创建任务时算一次写进 options，轮询时零成本；老任务没有这两个键就回退成
    「仅补最近」（前端已兼容）。

    终点用「应有交易日」而不是自然日：任务创建于昨日或创建时尚未收盘，
    写死的 today 会比实际下载目标少一天，造成「请求区间停在 10-19 而非 10-20」
    的展示错误。

    **没有新增可补时**（库里最新日已追到应有交易日）不编区间，改写 `span_note`：
    如实说「已最新」，不要显示成起止颠倒的假区间。

    完整历史任务不做任何事（它的窗口就是 options.start_date ~ 应有交易日）。
    """
    if str(options.get("mode") or MODE_FULL) != MODE_INCREMENTAL:
        return
    overlap = int(options.get("overlap_days") or 0)
    expected = _expected_data_day()
    exp: dt.date | None = None
    try:
        exp = dt.date.fromisoformat(str(expected)[:10])
    except (TypeError, ValueError):
        exp = None
    days = latest if latest is not None else price_store.code_latest_dates()
    begin: dt.date | None = None
    for code in codes:
        # 已标记为停牌 / 退市的票：排除出并集起点，避免被个别长期停牌股拖低显示区间
        if stock_status.is_suspended_like(code):
            continue
        day = str(days.get(code) or "")
        if not day:
            continue
        try:
            moment = dt.date.fromisoformat(day)
        except ValueError:
            continue
        # 粗筛：最新日落后 ≥ SUSPENDED_GAP_QUICK 自然日（远超过「没跑下载」的空窗），
        # 视为长期停牌 / 退市，同样排除出起点——与运行时「失败模式」标记互补，
        # 还没被标记过的长期停牌股也不再拖低显示。
        if exp is not None and (exp - moment).days >= SUSPENDED_GAP_QUICK:
            continue
        # overlap>0（周度修订回收）：窗口是 [最新日-overlap, 今天]；
        # 否则（每日纯增量）：只拉新增 [最新日次日, 今天]。与 _download_one 口径一致。
        start = (moment - dt.timedelta(days=overlap)) if overlap > 0 else (moment + dt.timedelta(days=1))
        begin = start if begin is None or start < begin else begin
    if begin is None:                       # 全都没下过：就是从头拉，不编区间
        return
    end = expected or dt.date.today().isoformat()
    # ⚠️ **起止颠倒的假区间**：库里最新日已经追到「应有交易日」时，本轮其实
    # **没有新增交易日可补** —— 增量窗口是「最新日 + 1 → 应有交易日」，而今天
    # 还没收盘时「应有交易日」= 昨天，于是 begin(明天) > end(昨天)。
    # 照原样显示就是「2026-11-18 ~ 2026-11-17」这种倒过来的区间，看着像
    # 「要下今天（还没收盘）的数据」→ 这里如实说「无新增」，不给假区间。
    if begin.isoformat() > end:
        options["span_begin"] = ""
        options["span_end"] = end
        options["span_note"] = "已最新：无新增交易日可补"
        return
    options["span_begin"] = begin.isoformat()
    options["span_end"] = end
    options.pop("span_note", None)


def _backfill_spans() -> None:
    """给**早于 `_stamp_span` 之前建的**增量任务补算时间窗（只补一次）。

    老任务的 options 里没有 `span_begin`，下载页只能显示「仅补最近」。这里在
    调度器里补一次并写回 options，之后轮询就有真实日期了。
    """
    for task in download_store.list_tasks(20):
        options = task.get("options") or {}
        if str(options.get("mode") or MODE_FULL) != MODE_INCREMENTAL:
            continue
        if options.get("span_begin") or options.get("span_note"):
            continue
        if task["status"] not in ("running", "queued", "paused"):
            continue
        try:
            codes = sorted(download_store.task_code_set(task["id"]))
        except Exception:                       # noqa: BLE001 - 补展示不能影响调度
            continue
        before = dict(options)
        _stamp_span(options, codes)
        if options != before:
            download_store.update_options(task["id"], options)


def _requested_span(task: dict[str, Any]) -> tuple[str | None, str | None]:
    """这个任务**请求下载的时间段**（下载页展示用），空值表示不限。

    完整历史：从 options 里的起始日到「应有交易日」；
    增量：创建时由 `_stamp_span` 算好的并集窗口（逐票其实是从各自库内最新
    日期前推的重叠段，展示的是这些窗口的并集）。

    终点用「应有交易日」而不是自然日：今天还没收盘时并不存在今天的日线，
    显示到今天会被读成「要下今天的数据」（而今天不可能有）。
    """
    options = task.get("options") or {}
    kind = str(options.get("kind") or KIND_BARS)
    if kind == KIND_LOCKUP:
        return None, None                   # 锁仓补采没有时间窗，看报告期
    if kind == KIND_FINANCIAL:
        return None, None                   # 财报按报告期取整张利润表，没有请求时间窗
    if kind == KIND_INDICES:
        return None, None                   # 指数由 sync_index 判增量，没有统一时间窗
    if str(options.get("mode") or MODE_FULL) != MODE_FULL:
        begin = str(options.get("span_begin") or "")
        if not begin:
            return None, None
        # 终点随「应有交易日」动态刷新，不用创建任务时写死的 span_end：
        # 任务创建于昨日 / 创建时尚未收盘都会让写死的 end 比实际下载目标少一天。
        end = _expected_data_day() or str(options.get("span_end") or "")
        # 起止颠倒（起点 > 终点）不在这里吞掉：交给 `_requested_note` 判成
        # 「已最新、无新增可补」，并由 `_decorate` 清掉这个假区间。
        return begin, end
    begin = _option_date(options, "start_date")
    if begin is None:
        return None, None
    return begin.isoformat(), _expected_data_day() or dt.date.today().isoformat()


def _requested_note(task: dict[str, Any], begin: str | None, end: str | None) -> str:
    """请求区间的补充说明（下载页展示用）。

    增量任务的区间是「库内最新日 + 1 → 应有交易日」：库里最新日已经追到应有
    交易日时，起点会**大于**终点（今天还没收盘时：起点=明天、终点=昨天），
    这不是「区间」，而是「本轮没有新增交易日可补」——如实说出来，别显示成
    「2026-11-18 ~ 2026-11-17」这种起止颠倒的假区间。
    """
    options = task.get("options") or {}
    note = str(options.get("span_note") or "")
    if note:
        return note
    if str(options.get("mode") or MODE_FULL) != MODE_INCREMENTAL:
        return ""
    if begin and end and begin > end:
        return "已最新：无新增交易日可补"
    return ""


def _decorate(task: dict[str, Any]) -> dict[str, Any]:
    done = task["completed"] + task["failed"]
    task["percent"] = round(done * 100.0 / max(1, task["total"]), 1)
    task["remaining"] = download_store.remaining(task["id"])
    task["failures"] = download_store.failures(task["id"])
    task["kind"] = str((task.get("options") or {}).get("kind") or KIND_BARS)
    # ---- 阶段感知的进度（两轮任务：先近后远）----
    # 股票级 completed 只在**两个阶段都落定**后才 +1，而队列顺序是「先把所有股票
    # 的近期段跑完，再跑历史段」→ 第一轮跑完时股票级计数仍是 0，进度条长时间停在
    # 0.0%，看着像卡死（实测 954 只已就位，界面仍显示「已处理 0 / 共 5580、0.0%」）。
    # 这里把**真实完成度**（按阶段行计）单独给出，前端用它画进度条与百分比。
    phases = int((task.get("options") or {}).get("phases") or 1)
    progress = download_store.phase_progress(task["id"])
    task["phases"] = phases
    task["phase_settled"] = progress["settled"]
    task["phase_total"] = task["total"] * phases
    task["phase1_settled"] = progress["phase1"]
    task["phase2_settled"] = progress["phase2"]
    task["phase_percent"] = round(
        progress["settled"] * 100.0 / max(1, task["total"] * phases), 1)
    # 当前跑到第几轮（两轮任务：第一轮未跑完就是 1，否则 2）
    task["current_phase"] = 1 if (phases > 1 and progress["phase1"] < task["total"]) else phases
    requested_begin, requested_end = _requested_span(task)
    task["requested_note"] = _requested_note(task, requested_begin, requested_end)
    if requested_begin and requested_end and requested_begin > requested_end:
        # 起止颠倒 = 不是区间，是「无新增可补」→ 清掉区间，只留说明
        requested_begin = requested_end = None
    task["requested_begin"] = requested_begin
    task["requested_end"] = requested_end
    # 增量任务的区间是「各票窗口的并集」，前端要据此换一种说法
    task["requested_incremental"] = (
        str((task.get("options") or {}).get("mode") or MODE_FULL) == MODE_INCREMENTAL
        and bool(requested_begin))
    # overlap_days>0 表示这是「周度修订回收」任务（重拉近段而非只补新增），前端据此区分文案
    task["overlap_days"] = int((task.get("options") or {}).get("overlap_days") or 0)
    # weekly=True 明确标识「周度修订回收」任务，前端把它单独显示进度（后台自动、易忽略）
    task["weekly"] = bool((task.get("options") or {}).get("weekly_refresh"))
    with _runtimes_lock:
        runtime = _runtimes.get(task["id"])
    task["alive"] = bool(runtime is not None and runtime.manager is not None
                         and runtime.manager.is_alive())
    return task


def task_view(task_id: str) -> dict[str, Any] | None:
    task = download_store.get_task(task_id)
    return _decorate(task) if task else None


def list_tasks(limit: int = 20) -> list[dict[str, Any]]:
    return [_decorate(task) for task in download_store.list_tasks(limit)]


def settings_view() -> dict[str, Any]:
    """后台开关的当前值。"""
    stored = download_store.settings_map()
    return {
        "auto_update": stored.get("auto_update") == "1",
        "idle_download": stored.get("idle_download") == "1",
        "idle_concurrency": _idle_concurrency(),
        "auto_update_hour": AUTO_UPDATE_HOUR,
        "idle_task_id": stored.get("idle_task_id") or "",
        "auto_last_run": stored.get("auto_last_run") or "",
        # 上一轮自动更新补到的目标末日：与 auto_last_run 一起看，才能判断
        # 「今天跑过」到底是收盘后那一轮，还是盘中起的、拿不到当天数据的那一轮。
        "auto_last_span_end": stored.get("auto_last_span_end") or "",
        "lockup_last_run": stored.get("lockup_last_run") or "",
        "tdx_path": stored.get("tdx_path") or "",
    }


def tdx_status(path: str | None = None, coverage: bool = False) -> dict[str, Any]:
    """通达信目录检测结果（设置页 / 下载页用）：是否有效、有多少只、覆盖到哪天。

    没配置时**回退到自动检测**，与 `_resolve_codes` / `_tdx_root` 保持一致：
    配置存在数据库里，换数据目录后会是一个空库，若这里不回退，
    下载页的「同步通达信历史数据」会凭空空掉，看起来像「配置丢了」。

    `coverage=True` 时额外做一次**全扫覆盖度统计**（最新日 / 起点 / 例外只数），
    结果放在 `coverage` 字段里。这一步要读全部 .day 的头尾，冷盘 1~10 秒，
    所以**不默认做**：设置页只想要「能不能用」，不必付这个代价。
    """
    configured = download_store.get_setting("tdx_path", "")
    target = path or configured or tdx_reader.auto_detect() or ""
    if target:
        info = tdx_reader.detect(target)
    else:
        info = {"path": "", "exists": False, "valid": False,
                "markets": {}, "total_files": 0, "sample": "", "has_gbbq": False}
    info["configured"] = configured
    info["auto_detected"] = tdx_reader.auto_detect()
    stats: dict[str, Any] = {}
    if coverage and info.get("valid"):
        try:
            stats = tdx_reader.coverage_stats(target)
        except Exception:                           # noqa: BLE001 - 统计失败不该拖垮检测
            stats = {}
        # 本机通达信比**库里**最新落后几个交易日 —— 这是「缺口到底多大」的可执行口径
        # （通达信同步只能覆盖本地已有的日期，缺口必须用在线源补）。
        try:
            latest_map, _ = _spans()
            # ⚠️ 用**众数**（last_mode）而不是最大日期：常有「只有 1 只更新到今天、
            #    绝大多数停在昨天」的情况，按 max 比会得出「没有缺口」的错误结论。
            tdx_last = str(stats.get("last_mode") or stats.get("latest") or "")
            if tdx_last and latest_map:
                db_days = sorted({str(v)[:10] for v in latest_map.values()
                                  if str(v)[:10] > tdx_last})
                stats["gap_trade_days"] = len(db_days)
                stats["db_latest"] = db_days[-1] if db_days else tdx_last
        except Exception:                           # noqa: BLE001
            pass
    info["coverage"] = stats
    # 全扫已经数过一遍 A 股文件，不必再 glob 一遍
    info["codes"] = int(stats.get("files") or 0) if stats else (
        len(tdx_reader.list_codes(target)) if info.get("valid") else 0)
    return info


@_serialized
def update_settings(*, auto_update: bool | None = None, idle_download: bool | None = None,
                    idle_concurrency: int | None = None,
                    tdx_path: str | None = None) -> dict[str, Any]:
    """保存后台开关。打开即时生效——不等下一个轮询周期。

    开启「自动更新」要求：已下载的股票里没有一只落后超过 FRESHNESS_DAYS 天。
    否则用户会以为它在保持最新，实际大片历史还空着。
    """
    global _auto_state_at
    values = {}
    if tdx_path is not None:
        text = str(tdx_path).strip()
        if text and not tdx_reader.detect(text)["valid"]:
            raise ValueError(f"该目录下没有通达信日线数据（vipdoc/*/lday）：{text}")
        values["tdx_path"] = text
    if idle_concurrency is not None:
        values["idle_concurrency"] = str(_clamp_int(idle_concurrency, IDLE_CONCURRENCY,
                                                    1, MAX_IDLE_CONCURRENCY))
    if idle_download is not None:
        values["idle_download"] = "1" if idle_download else "0"
    if auto_update is not None:
        values["auto_update"] = "1" if auto_update else "0"
    if auto_update:
        downloaded, stale, _, _ = _downloaded_staleness()
        if not _auto_eligible(downloaded, stale):
            raise ValueError(
                f"暂时不能开启自动更新：已下载 {downloaded} 只，"
                f"其中 {stale} 只落后超过 {FRESHNESS_DAYS} 天（超出容忍范围）。"
                f"请先把历史补齐（可用「后台闲时下载」），再开启。")
    download_store.set_settings(values)
    _auto_state_at = 0.0
    # 关闭开关也要暂停对应的在途任务；已发出的单次请求允许完成。
    for task in download_store.list_tasks(1000):
        if ((auto_update is False and task.get("origin") == ORIGIN_AUTO)
                or (idle_download is False and task.get("origin") == ORIGIN_IDLE)):
            if task["status"] in ("queued", "running"):
                cancel(task["id"])
    warning = None
    try:
        if auto_update:
            _kick_auto_update()
        if idle_download:
            _revive_idle_task()
            if not _has_alive_task():
                _ensure_idle_task()
    except Exception as exc:
        warning = f"设置已保存，但本次启动下载失败：{exc}；后台将按调度重试"
    return {**settings_view(), "scheduling_warning": warning}


def auto_state(force: bool = False) -> dict[str, Any]:
    """后台开关的**可开启状态** + 当前设置。

    要靠 `code_latest_dates()` 扫一遍全库，成本不低，因此结果缓存 AUTO_STATE_TTL 秒。
    """
    global _auto_state, _auto_state_at
    now = time.time()
    if not force and _auto_state and now - _auto_state_at < AUTO_STATE_TTL:
        cached = dict(_auto_state)
        cached.update(settings_view())
        cached["cached"] = True
        return cached
    downloaded, stale, examples, latest_date = _downloaded_staleness()
    cover_begin, cover_end = _coverage_span()
    state = dict(settings_view())
    state.update({
        "downloaded": downloaded,
        "stale": stale,
        "stale_examples": examples,
        "latest_date": latest_date,
        "cover_begin": cover_begin,
        "cover_end": cover_end,
        "eligible": _auto_eligible(downloaded, stale),
        "freshness_days": FRESHNESS_DAYS,
        "checked_at": db.now_iso(),
        "cached": False,
    })
    _auto_state = dict(state)
    _auto_state_at = now
    return dict(state)


@_serialized
def pause(task_id: str) -> dict[str, Any]:
    task = download_store.get_task(task_id)
    if task is None:
        raise KeyError(task_id)
    if task["status"] not in ("completed", "cancelled"):
        download_store.update_task(task_id, status="paused")
    return task_view(task_id)


@_serialized
def resume(task_id: str) -> dict[str, Any]:
    task = download_store.get_task(task_id)
    if task is None:
        raise KeyError(task_id)
    if task["status"] == "cancelled":
        raise RuntimeError("任务已取消，不能继续（请重新「开始下载」）")
    if task["status"] != "paused":
        raise RuntimeError("只有已暂停的任务可以继续")
    with _runtimes_lock:
        runtime = _runtimes.get(task_id)
        alive = runtime is not None and runtime.manager is not None and runtime.manager.is_alive()
    if not alive:
        if _has_alive_work():
            # 手动优先：后台任务让路（断点在库里，下一轮调度会接着跑），
            # 不再用「请先结束当前运行的任务」把用户挡在门外。
            _pause_others(task_id)
        download_store.requeue_running(task_id)
    # 重新检查日期：把已完成（done）的项退回待下载，由 _download_one 实时重判
    # （已最新走 `have_latest >= expected` 秒跳过，滞后的补最新）。否则「暂停→跨天→继续」
    # 会漏掉已完成票在暂停期间新增的交易日（如 10-19 完成、10-20 数据出来后不再补）。
    download_store.requeue_done(task_id)
    download_store.update_task(task_id, status="running")
    _spawn(task_id, task["options"])
    return task_view(task_id)


@_serialized
def cancel(task_id: str) -> dict[str, Any]:
    task = download_store.get_task(task_id)
    if task is None:
        raise KeyError(task_id)
    with _runtimes_lock:
        runtime = _runtimes.get(task_id)
    if runtime is not None:
        runtime.stop.set()
    download_store.update_task(task_id, status="cancelled", finished=True)
    return task_view(task_id)


@_serialized
def retry_failed(task_id: str) -> dict[str, Any]:
    """只重跑失败的那几只（成功的不动），用于收尾补漏。"""
    task = download_store.get_task(task_id)
    if task is None:
        raise KeyError(task_id)
    if _has_alive_task():
        raise RuntimeError("请先取消当前任务并等待在途请求结束，再重试失败项")
    count = download_store.reset_failed(task_id)
    if not count:
        return task_view(task_id)
    download_store.update_task(task_id, status="running")
    _spawn(task_id, task["options"], force=True)
    return task_view(task_id)


def _resume_auto_tasks() -> None:
    """启动时把「自动更新」留下的断点自动接上（断电/关机续传）。

    「随时会停」是这个模块的**正常工况**，不是异常：进程被关、机器断电、
    用户重启，内存里的 worker 全没了，但队列与断点都写在库里
    （`download_codes.status` / `retries`，`recover_stale` 已把 running 的
    代码退回 pending）。此前唯一的续跑入口是用户点「继续」，而自动更新
    没人会点 —— 于是每天 18:00 的任务跑到一半就`paused`，进度永远卡住
    （实测库里17 个 auto 任务全是paused，进度 2~3966 只不等）。

    这里在启动时自动恢复，且**只恢复 auto 来源**：手动任务是用户自己
    安排的，不该在他重启后被后台悄悄拉起；`idle` 任务由 `_ensure_idle_task`
    在调度里自行处理（见其注释「接着上次没下完的继续」），不重复处理。
    """
    for task in download_store.list_tasks(200):
        if task.get("origin") != ORIGIN_AUTO or task["status"] != "paused":
            continue
        if download_store.remaining(task["id"]) <= 0:
            continue                      # 已跑完，只是没落finished，交给调度重开
        # 一次只接一个断点：有任务在跑就停下，等下一轮调度（`_scheduler_tick` →
        # `_find_pending_auto_task`）再接，不并发拉起多套 worker 抢带宽；
        # 也避免 `resume()` 因「请先结束当前运行的任务」抛异常被吞、导致后续
        # 断点永远卡住。放宽 `_find_pending_auto_task` 后，这些断点后续都能被调度接管。
        if _has_alive_task():
            break
        try:
            resume(task["id"])
        except Exception:                 # noqa: BLE001 - 一个续不上不影响其它
            continue


def _start_background() -> None:
    """启动后台：先恢复上次没跑完的任务（断电续传），再起调度线程。"""
    try:
        download_store.recover_stale()
    except Exception:                             # noqa: BLE001 - 表还没建好时静默跳过
        pass
    try:
        _resume_auto_tasks()
    except Exception:                             # noqa: BLE001 - 同上，绝不让后台起不来
        pass
    threading.Thread(target=_scheduler_loop, daemon=True).start()


_start_background()
