"""历史数据遍历下载的 HTTP 接口。

任务在后端后台跑（worker 池 + 限速），前端只需轮询进度：
    POST /api/history/download/start            启动任务（bars 日K / lockup 锁仓系数 / financial PIT财报 / indices 基准指数）
    GET  /api/history/download/{id}             进度 + 失败清单
    POST /api/history/download/{id}/pause|resume|cancel|retry-failed
    GET  /api/history/download/lockup/state     锁仓系数落盘状态（状态卡片）
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from features.download import service as download_service

router = APIRouter(prefix="/api/history/download", tags=["历史数据下载"])


class SyncCodeRequest(BaseModel):
    """单只股票同步补齐（K 线页进入时用）。"""
    code: str = Field(pattern=r"^\d{6}$")


class StartRequest(BaseModel):
    scope: str = Field(default="all", pattern=r"^(all|pool)$")
    mode: str = Field(default="full", pattern=r"^(full|incremental)$")
    source: str = Field(default="online", pattern=r"^(online|tdx)$")
    kind: str = Field(default="bars", pattern=r"^(bars|lockup|financial|indices)$")
    start_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    # 并发 / 限速：2026-11-09 实测校准（单票 0.91s，8 并发 5.36 只/秒）。
    # 上限从 8 放到 16 —— 后台任务要用 8~12 档，路由层先拒掉的话改了解释器。
    concurrency: int = Field(default=8, ge=1, le=16)
    rate_limit: float = Field(default=8.0, gt=0, le=20)
    with_reference: bool = True
    force_reference: bool = False
    force: bool = False                    # kind=financial：连已成功的票也强制重拉


class SettingsRequest(BaseModel):
    auto_update: bool | None = None
    idle_download: bool | None = None
    idle_concurrency: int | None = Field(default=None, ge=1, le=12)
    tdx_path: str | None = None


# 注意：下面两个固定路径必须注册在 `/{task_id}` 之前，否则会被当成 task_id 吃掉
@router.get("/universe")
def universe(scope: str = "all", mode: str = "full", source: str = "online",
             start_date: str | None = None):
    """预览某个范围会下载多少只、大约多大，供前端做容量提示（含磁盘可用空间）。"""
    try:
        return {"ok": True, **download_service.universe_view(scope, mode, source, start_date)}
    except Exception as exc:                      # noqa: BLE001 - 转成可读接口错误
        raise HTTPException(status_code=500, detail=f"股票清单获取失败：{exc}")


@router.get("/list")
def list_tasks(limit: int = 20):
    return {"ok": True, "tasks": download_service.list_tasks(limit)}


@router.post("/start")
def start(req: StartRequest):
    """启动下载任务。

    `kind=bars`（默认）下载日 K；`kind=lockup` 只补锁仓系数
    （十大流通股东 → r / L，按报告期过滤，已是最新的股票不入队）；
    `kind=financial` 只刷 PIT 财报（利润表 + NOTICE_DATE，已成功的跳过）；
    `kind=indices` 只同步基准指数（清单取 core/indices.py，落 index_bars）。
    """
    try:
        task_id = download_service.start_task(
            scope=req.scope, source=req.source, mode=req.mode, start_date=req.start_date,
            concurrency=req.concurrency, rate_limit=req.rate_limit,
            with_reference=req.with_reference, force_reference=req.force_reference,
            kind=req.kind, force=req.force,
        )
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"任务启动失败：{exc}")
    return {"ok": True, "task_id": task_id, "task": download_service.task_view(task_id)}


@router.get("/lockup/state")
def lockup_state(refresh: bool = False):
    """**锁仓系数**的落盘状态（下载页的状态卡片用）。

    返回今天应已出齐的报告期、已最新 / 已过期 / 从未采集的只数，
    以及最近一次写入时间。`refresh=true` 跳过 TTL 缓存重新扫一遍
    （用户手动点「刷新」时用；轮询不要传，扫全库不便宜）。
    """
    try:
        return {"ok": True, "lockup": download_service.lockup_state(force=refresh)}
    except Exception as exc:                      # noqa: BLE001 - 转成可读接口错误
        raise HTTPException(status_code=500, detail=f"锁仓系数状态获取失败：{exc}")


@router.get("/settings")
def get_settings():
    return {"ok": True, "settings": download_service.settings_view()}


@router.post("/settings")
def save_settings(req: SettingsRequest):
    """保存后台开关（每日自动更新 / 闲时补历史 / 闲时并发）。"""
    try:
        return {"ok": True, "settings": download_service.update_settings(
            auto_update=req.auto_update, idle_download=req.idle_download,
            idle_concurrency=req.idle_concurrency, tdx_path=req.tdx_path)}
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"设置保存失败：{exc}")


@router.get("/tdx/status")
def tdx_status(path: str | None = None, coverage: bool = False):
    """通达信目录检测（设置页用）：是否有效、覆盖多少只、数据到哪天。

    `coverage=true` 附带**全扫覆盖度统计**（最新日 / 起点 / 例外只数），
    冷盘要 1~10 秒，故只在下载页需要展示时才请求。
    """
    try:
        return {"ok": True, **download_service.tdx_status(path, coverage=coverage)}
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"通达信目录检测失败：{exc}")


@router.get("/auto-state")
def auto_state(refresh: bool = False):
    """后台开关的可开启状态：已下载多少只、有多少只落后（决定是否允许勾选）。"""
    try:
        return {"ok": True, **download_service.auto_state(force=refresh)}
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"覆盖度检测失败：{exc}")


@router.get("/freshness")
def freshness(codes: str = "", expected: str = ""):
    """**行情数据新鲜度**（第 24 项）：K 线页 / 策略页运行前的前置检查。

    `codes` 为逗号分隔的股票代码；**留空则统计全市场**（策略页的用法 ——
    它固定跑全市场，筛选发生在策略内部）。

    返回里的 `expected` 是**交易日**而非自然日：收盘前不期望今天的数据，
    非交易日自动退到上一交易日。`stale_codes` 只回前若干只，够前端提示用。

    `expected`（YYYY-MM-DD，可选）：单日策略选定执行日后，按其**信号日**判定
    覆盖率 —— 不用它会误按「应有最新交易日」判定，收盘后数据未齐时把
    「今天执行（用上一交易日信号）」也一并拦掉。
    """
    try:
        wanted = [c.strip() for c in str(codes or "").split(",") if c.strip()]
        day = str(expected or "").strip()[:10] or None
        return {"ok": True, **download_service.freshness(wanted, expected_day=day)}
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"新鲜度检测失败：{exc}")


@router.get("/date-context")
def date_context(target: str = ""):
    """**单日策略日期上下文**：目标执行日 / 对应信号日 / 数据是否齐 / 默认值。

    收盘前默认「今天执行」（信号=上一交易日），收盘后默认「下一交易日执行」
    （信号=今天）。前端据此渲染**日期控件**，不必自己猜交易日或收盘时点。

    `target`（YYYY-MM-DD，可选）：用户当前选中的执行日。给定后按它反查信号日
    并重新判定数据齐否（日期控件可任选一天，提示必须跟着选中的那天走）。
    """
    try:
        day = str(target or "").strip()[:10] or None
        return {"ok": True, **download_service.trading_day_context(day)}
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"日期上下文获取失败：{exc}")


@router.post("/sync-code")
def sync_code(req: SyncCodeRequest):
    """**同步补齐单只股票**的日 K（K 线页进入时调用，阻塞至完成）。

    刻意做成同步而不是走任务队列：单只增量只需 1~3 秒，K 线页等得起，
    而异步任务反而要引入「轮询 + 弹窗 + 重试」一整套。走的是
    `price_service.sync_bars`（按库里已落盘的最新日期增量补齐），
    顺带同步复权因子与流通股本 —— 后者是筹码类计算的前置。
    """
    try:
        return {"ok": True, **download_service.sync_one(req.code)}
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"{req.code} 补齐失败：{exc}")


@router.get("/{task_id}")
def task_status(task_id: str):
    task = download_service.task_view(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="下载任务不存在")
    return {"ok": True, "task": task}


@router.post("/{task_id}/pause")
def pause(task_id: str):
    return _control(task_id, download_service.pause)


@router.post("/{task_id}/resume")
def resume(task_id: str):
    return _control(task_id, download_service.resume)


@router.post("/{task_id}/cancel")
def cancel(task_id: str):
    return _control(task_id, download_service.cancel)


@router.post("/{task_id}/retry-failed")
def retry_failed(task_id: str):
    return _control(task_id, download_service.retry_failed)


def _control(task_id: str, action):
    try:
        task = action(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="下载任务不存在")
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"操作失败：{exc}")
    return {"ok": True, "task": task}
