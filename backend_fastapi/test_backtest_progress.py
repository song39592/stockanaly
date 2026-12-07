# -*- coding: utf-8 -*-
"""回测进度条与取数缓存的回归测试（第 18 项「进度条跳动」的修复）。

覆盖三件事：

1. **取数缓存按列合并**：同一 (code, 区间, 复权) 下，预检取的列与策略随后
   要的列**并成一次读盘** —— 以前键里带 fields，两次要不同的列就读两遍盘
   （实测全市场 3936 只白花 293 秒，占全流程 26%）。
2. **缺列必须补读**：请求的列没在缓存里时，要补读 ——
   否则会把**缺列的表**交给调用方（那是静默的错数据）。
3. **进度单调**：阶段化进度的百分比只增不减，且只有任务结束才到 100%
   （以前第 1 轮读完盘进度条就冲到 100%，之后 700 多秒完全静默）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import data                      # noqa: E402
from strategies.core.progress import (BT_STAGES,      # noqa: E402
                                     StageProgress, as_stage_progress)


class TestLoadBarsCacheMerge(unittest.TestCase):
    """取数缓存：不同 fields 的请求共用一次读盘。"""

    def setUp(self):
        data._PER_CACHE.clear()
        self.reads: list[str] = []
        self._orig_get_bars = data.kline_service.get_bars

        def _fake_get_bars(code, start=None, end=None, adjust="hfq",
                           period="day", fields=None):
            self.reads.append(code)
            import pandas as pd
            n = 5
            idx = pd.Index([f"2024-01-{i + 1:02d}" for i in range(n)])
            cols = list(fields) if fields else ["close", "volume", "amount"]
            return pd.DataFrame({c: [1.0] * n for c in cols}, index=idx)

        data.kline_service.get_bars = _fake_get_bars

    def tearDown(self):
        data.kline_service.get_bars = self._orig_get_bars
        data._PER_CACHE.clear()

    def test_wider_request_rereads_then_unites_columns(self):
        """先要 close、后要 close+volume → 缺列必须补读；补读后缓存是**列的并集**，
        再要 volume 就不再读盘。"""
        data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close"])
        data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close", "volume"])
        data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["volume"])
        self.assertEqual(len(self.reads), 2, "补读一次后应命中并集缓存，不再读盘")

    def test_fetch_failure_is_not_cached(self):
        """取数失败 ≠ 没有数据：失败不能入缓存，否则这只票在本进程里永久消失。"""
        calls = {"n": 0}

        def _flaky(code, start=None, end=None, adjust="hfq", period="day", fields=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("模拟瞬时 IO 错误")
            return self._orig_get_bars(code, start=start, end=end, adjust=adjust,
                                       period=period, fields=fields)

        data.kline_service.get_bars = _flaky
        out1 = data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close"])
        self.assertNotIn("000001", out1)
        out2 = data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close"])
        self.assertIn("000001", out2, "失败未缓存 → 下一次重试应能拿到数据")

    def test_missing_column_triggers_reread(self):
        """请求的列不在缓存里 → 必须补读，不能返回缺列的表。"""
        data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close"])
        out = data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close", "volume"])
        self.assertEqual(len(self.reads), 2, "缺列时应补读一次盘")
        self.assertIn("volume", out["000001"].columns,
                      "补读后必须真的带上缺的列（否则是静默的错数据）")

    def test_different_adjust_is_separate_cache_entry(self):
        """复权口径不同 → 不同数据，不能共用缓存。"""
        data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close"], adjust="hfq")
        data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close"], adjust="raw")
        self.assertEqual(len(self.reads), 2, "hfq 与 raw 是两份数据，必须各读一次")

    def test_full_flag_preloads_standard_columns(self):
        """full=True → 一次取齐标准列，后续子集请求直接命中。"""
        data.load_bars(["000001"], "2024-01-01", "2024-01-31",
                       fields=["close", "open"], full=True)
        data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close", "volume"])
        self.assertEqual(len(self.reads), 1,
                         "full=True 取齐标准列后，策略再取子集应命中缓存")

    def test_returned_frame_only_has_requested_columns(self):
        """缓存里存着更多列，但交给调用方的表**只含它要的列**。"""
        data.load_bars(["000001"], "2024-01-01", "2024-01-31",
                       fields=["close", "open"], full=True)
        out = data.load_bars(["000001"], "2024-01-01", "2024-01-31", fields=["close"])
        self.assertEqual(list(out["000001"].columns), ["close"])


class TestStageProgress(unittest.TestCase):
    """阶段化进度：单调不减 + 只有结束才到 100%。"""

    def test_percent_is_monotonic(self):
        prog = StageProgress(BT_STAGES)
        prog.begin("prepare")
        seen = []
        for done in range(1, 101):
            prog.count(done, 100)
            seen.append(prog.percent)
        self.assertEqual(seen, sorted(seen), "百分比必须单调不减")
        self.assertAlmostEqual(seen[-1], 100.0 * 2 / len(BT_STAGES), places=6)

    def test_percent_never_reaches_100_before_end(self):
        """任务没跑完 → 百分比不能到 100（旧行为：第 1 轮读完盘就 100%）。"""
        prog = StageProgress(BT_STAGES)
        prog.begin("prepare")
        prog.count(3936, 3936)
        self.assertLess(prog.percent, 100.0,
                        "只跑完第 1 轮时百分比不能是 100（这正是用户报的跳动）")

    def test_stage_switch_resets_counters(self):
        prog = StageProgress(BT_STAGES)
        prog.begin("prepare")
        prog.count(100, 100)
        prog.finish()
        prog.begin("strategy")
        state = prog.state
        self.assertEqual(state["stage"], "strategy")
        self.assertEqual(state["stage_done"], 0)
        self.assertEqual(state["stage_index"], 3)

    def test_multiple_rounds_accumulate(self):
        """同一阶段里多轮取数 → 计数累加，分母累加（不是各轮比例取最大）。"""
        prog = StageProgress(BT_STAGES)
        prog.begin("abnormal")
        prog.count(100, 100)          # 第 1 轮做完
        prog.count(50, 100)            # 第 2 轮做一半
        state = prog.state
        self.assertEqual(state["stage_total"], 200)
        self.assertEqual(state["stage_done"], 150)
        self.assertAlmostEqual(prog.percent, 100.0 * (4 + 150 / 200) / len(BT_STAGES), places=6)

    def test_emit_receives_state_fields(self):
        got: list[dict] = []
        prog = StageProgress(BT_STAGES, emit=got.append)
        prog.begin("prepare")
        prog.count(10, 100)
        self.assertTrue(got)
        for key in ("stage", "stage_label", "stage_index", "stage_count",
                    "stage_done", "stage_total", "percent"):
            self.assertIn(key, got[-1])

    def test_plain_callback_is_forwarded(self):
        """外部传普通 progress(done,total) 回调 → 不能被静默丢弃。"""
        got: list[tuple[int, int]] = []
        prog = as_stage_progress(lambda d, t: got.append((d, t)), BT_STAGES)
        prog.begin("prepare")
        prog.count(3, 10)
        self.assertEqual(got, [(3, 10)])

    def test_emit_exception_does_not_break(self):
        """进度上报失败不能拖垮任务。"""
        def _boom(_state):
            raise RuntimeError("emit 挂了")
        prog = StageProgress(BT_STAGES, emit=_boom)
        prog.begin("prepare")
        prog.count(1, 10)      # 不应抛异常
        self.assertIsNotNone(prog.state)


if __name__ == "__main__":
    unittest.main()
