# -*- coding: utf-8 -*-
"""回测 / 推荐的**阶段化进度**（中性小模块，供 backtest 与 data 共用）。

## 为什么需要这个模块（2026-12-07 全市场实测）

一次回测要读盘 **4 轮**：

| 轮 | 取数 | 口径 | 实测耗时 |
|---|---|---|---|
| 1 | 预检取数 | hfq | 371s |
| 2 | 策略自己取数 | hfq | 293s |
| 3 | 原始成交价（可行性判定） | raw | 327s |
| 4 | 异动过滤取数 | hfq + raw | >140s |

以前**只有第 1 轮**接了进度回调 → 进度条在第 371 秒冲到 100%，
之后 700 多秒完全静默（用户看到的「进度条 100% 但还在跑」）。
更糟的是 `total` 的分母换过三次基准（0 → 核减后只数 → 未命中缓存只数），
前端每轮又按 `total` 重设 `Maximum` → **比例尺被重设、值被钳回**，看起来就是「跳动」。

## 口径（单一来源，编排层与前端都按它走）

* **阶段**：任务拆成若干**有名字的阶段**，顺序固定 →
  总体百分比**单调不减**，且**只有任务真正结束才到 100%**。
* **阶段内计数**：可细分的阶段给「已处理 N / 共 M 只」；
  不可细分的阶段（解析股票池、统计写报告）只报阶段名，不报百分比。
* **百分比**：`percent = (当前阶段序号 + 阶段内比例) / 阶段总数` ——
  阶段等权（不猜各阶段耗时占比），阶段内比例来自真实计数。

## 依赖方向

本模块**不 import** 策略包内任何东西（只用标准库），
所以 `data`（数据层）与 `backtest`（编排层）都能依赖它，不会形成环。
"""
from __future__ import annotations

import threading


# --------------------------------------------------------------------------- #
# 阶段序列：(key, 中文标签)
#
# 顺序固定 → 百分比单调不减；阶段等权 → 不猜各阶段耗时占比。
# --------------------------------------------------------------------------- #

#: 回测的阶段序列（与 run_backtest 的各段一一对应）。
BT_STAGES: tuple[tuple[str, str], ...] = (
    ("pool",     "准备股票池"),
    ("prepare",  "读取行情"),
    ("strategy", "计算信号"),
    ("price",    "取成交价"),
    ("abnormal", "异动过滤"),
    ("stats",    "统计与写报告"),
)

#: 推荐的阶段序列（没有「异动过滤」这一轮）。
RECO_STAGES: tuple[tuple[str, str], ...] = (
    ("pool",     "准备股票池"),
    ("prepare",  "读取行情"),
    ("strategy", "计算信号"),
    ("price",    "取成交价"),
    ("stats",    "汇总三档"),
)


class StageProgress:
    """阶段化进度报告器：把「阶段 + 阶段内计数」折算成单调递增的百分比。

    它同时是**数据层的进度回调**（可调用 `progress(done, total)`），
    这样编排层不必再转发一层 —— 策略在自己函数体里调 `data.load_bars(...)`
    时不传 progress，数据层会退回**本线程的取数接收器**（见文件末尾），
    于是那一轮取数（实测 293 秒，占全流程 26%）也能报到当前阶段。

    用法：

        prog = StageProgress(BT_STAGES, emit=_write_task_state)
        prog.begin("prepare")          # 进入阶段（阶段内计数清零）
        prog.count(1200, 3936)         # 一轮取数的计数（done 已处理 / total 本轮总数）
        prog.finish()                   # 本阶段完成
        prog.state                     # → 写进任务状态的字段

    ## 阶段内计数为什么按「轮」累加

    一个阶段里可能先后有多轮取数（如「异动过滤」阶段内部要取 hfq close 与
    raw volume 两轮；推荐页的「读取行情」按 500 只一批分批取）。
    每轮的分母不同，**直接比较比例会失真**（第一批做完就显示 100%）。
    所以这里**按轮累加**：一轮结束（下一轮开始）时把该轮的完成数并入总数。

    ## 阶段内比例为什么单调

    同一阶段内后一轮的进度可能比前一轮低（分母变了），
    但进度条**不许往回退** —— 回退就是用户看到的「进度条倒退」。

    `emit(state)` 在每次变化时回调一次，收到的是**可直接写进任务状态**的
    字段字典。回调抛异常会被吞掉 —— 进度上报不该让任务失败。
    """

    __slots__ = ("_stages", "_emit", "_forward", "_index",
                 "_acc_done", "_acc_total", "_round_done", "_round_total")

    def __init__(self, stages: tuple[tuple[str, str], ...] = BT_STAGES,
                 emit=None, forward=None):
        self._stages = tuple(stages)
        self._emit = emit
        # `forward`：可选的**外部**计数回调 progress(done, total)。
        # 存在的理由：本模块是新的阶段化口径，但 `run_backtest(progress=...)`
        # 这个参数是对外契约（脚本 / 测试都可能传普通可调用对象）。
        # 不转发 = 外部回调被**静默丢弃**（调用方以为在收进度，其实一次都没收到）。
        self._forward = forward
        self._index = -1
        self._acc_done = 0      # 已并入的轮次累计
        self._acc_total = 0     # 各轮分母累计
        self._round_done = 0     # 当前轮已完成
        self._round_total = 0    # 当前轮分母

    # ---- 阶段切换 -------------------------------------------------------
    def begin(self, key: str) -> None:
        """进入阶段 `key`；阶段内计数清零。未知阶段名忽略（不抛异常）。"""
        for i, (sid, _label) in enumerate(self._stages):
            if sid == key:
                self._index = i
                self._acc_done = 0
                self._acc_total = 0
                self._round_done = 0
                self._round_total = 0
                self._publish()
                return

    # ---- 阶段内计数 -----------------------------------------------------
    def count(self, done: int, total: int) -> None:
        """一轮取数的计数（`done` 已处理 / `total` 本轮总数；`total<=0` = 不可细分）。

        轮次边界靠「done 重新从头数」识别（数据层每轮都从 1 开始报）。
        """
        done = max(0, int(done))
        total = max(0, int(total))
        if total <= 0:
            self._publish()
            return
        if self._round_total and done <= self._round_done:
            # 新的一轮开始：上一轮的成绩并入累计。
            self._acc_done += self._round_done
            self._acc_total += self._round_total
        self._round_done = done
        self._round_total = total
        self._publish()
        if self._forward is not None:
            try:
                self._forward(done, total)
            except Exception:       # noqa: BLE001 - 进度上报不该让任务失败
                pass

    def finish(self) -> None:
        """本阶段结束：比例补到 100%。"""
        self._acc_done += self._round_done
        self._acc_total += self._round_total
        self._round_done = 0
        self._round_total = 0
        self._publish()

    # ---- 兼容旧的「回调式」进度通道 -------------------------------------
    def __call__(self, done: int, total: int) -> None:
        """当作普通回调用（`progress(done, total)`），等价于 `count`。"""
        self.count(done, total)

    # ---- 状态 -----------------------------------------------------------
    @property
    def percent(self) -> float:
        """总体百分比 0~100（单调不减）。"""
        if self._index < 0 or not self._stages:
            return 0.0
        return 100.0 * (self._index + self._fraction) / len(self._stages)

    @property
    def _fraction(self) -> float:
        """当前阶段内的完成比例 0~1（无计数时 = 0，即该阶段不可细分）。"""
        done = self._acc_done + self._round_done
        total = self._acc_total + self._round_total
        if total > 0:
            return min(1.0, done / total)
        return 0.0

    @property
    def state(self) -> dict:
        """当前进度字段（可直接写进任务状态）。"""
        key, label = self._current()
        return {
            "stage": key,
            "stage_label": label,
            "stage_index": self._index + 1,
            "stage_count": len(self._stages),
            "stage_done": self._acc_done + self._round_done,
            "stage_total": self._acc_total + self._round_total,
            "percent": round(self.percent, 1),
        }

    # ---- 内部 -----------------------------------------------------------
    def _current(self) -> tuple[str, str]:
        if 0 <= self._index < len(self._stages):
            return self._stages[self._index]
        if self._stages:
            return self._stages[0]
        return ("", "")

    def _publish(self) -> None:
        if self._emit is None:
            return
        try:
            self._emit(self.state)
        except Exception:       # noqa: BLE001 - 进度上报不该让任务失败
            pass


def as_stage_progress(progress, stages: tuple[tuple[str, str], ...]) -> StageProgress:
    """把编排层拿到的 `progress` 参数统一成 `StageProgress`。

    `progress` 是**对外契约**（`run_backtest(progress=...)`），三种情况：

    * `StageProgress` → 原样返回（编排层自己造的就用它自己的）。
    * 普通可调用对象 `progress(done, total)` → 包装成 StageProgress，
      并**转发**计数给它 —— 不转发 = 外部回调被静默丢弃
      （调用方以为在收进度，其实一次都没收到）。
    * `None` → 一个不向外发的空实现（同步跑回测时用它，不打扰调用方）。
    """
    if isinstance(progress, StageProgress):
        return progress
    if progress is None:
        return StageProgress(stages)
    return StageProgress(stages, forward=progress)


# --------------------------------------------------------------------------- #
# 数据层的「进度接收器」
#
# 策略在自己的函数体里调 `data.load_bars(...)` 时**不会**传 progress ——
# 那一轮取数此前是完全隐形的（实测 293 秒，占全流程 26%）。
# 这里给数据层一个**线程局部**的接收器：编排层在自己的线程里装上它，
# 策略内部的取数就会自动报到当前阶段。
#
# 用线程局部而不是模块全局：回测任务与推荐任务各跑各的线程，
# 装在全局上会互相串台。
#
# 与 `runcontrol.install_control` 同一套模式（模块级「当前运行的控制句柄」），
# 差别只在：控制句柄是**全局**的（同一时刻只有一个回测在跑），
# 而进度接收器是**线程局部**的（回测与推荐可以同时跑）。
# --------------------------------------------------------------------------- #

_SINK = threading.local()


def install_sink(sink) -> object:
    """装上本线程的取数进度接收器，返回上一个（便于调用方恢复）。"""
    prev = getattr(_SINK, "cb", None)
    _SINK.cb = sink
    return prev


def remove_sink(prev) -> None:
    """恢复成 `install_sink` 返回的那个接收器。"""
    _SINK.cb = prev


def current_sink():
    """本线程当前装着的取数进度接收器（没有则 None）。"""
    return getattr(_SINK, "cb", None)
