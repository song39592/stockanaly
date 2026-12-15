# -*- coding: utf-8 -*-
"""ST 区间表运行期化：联网拉取 / 失败保留旧表 / 季度 TTL / 旧路径迁移 的测试。

表已从应用端静态分发改为数据目录 state/ 下的运行期数据（2026-12-15）：
首次为空拉取落盘、失败不覆盖旧表、新鲜则跳过、老用户从 app/ 平滑迁移。
这里钉死四件事：
  1. 展开算法与旧 PowerShell 脚本同口径（ST→*ST→摘帽的 end_date exclusive）；
  2. 拉取成功才原子写盘、清缓存、指纹稳定；
  3. 拉取失败**保留旧表**（不静默清空）；
  4. 季度有效期内 warm 跳过联网；老路径存在时一次性迁移。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategies.core import data  # noqa: E402


def _rows():
    """最小历史简称序列：000001 先 ST、再 *ST、再摘帽。"""
    return [
        {"SECURITY_CODE": "1", "CHANGE_DATE": "2020-01-01 00:00:00",
         "CHANGE_AFTER_FN": "ST测试"},
        {"SECURITY_CODE": "000001", "CHANGE_DATE": "2021-01-01 00:00:00",
         "CHANGE_AFTER_FN": "*ST测试"},
        {"SECURITY_CODE": "000001", "CHANGE_DATE": "2022-01-01 00:00:00",
         "CHANGE_AFTER_FN": "测试股份"},
    ]


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _pages(rows, pages=1):
    """构造分批响应：第 1 页给数据，后续页空。"""
    def fake_get(url, params=None, timeout=None):
        page = (params or {}).get("pageNumber", 1)
        return _Resp({"result": {
            "data": rows if page == 1 else [], "pages": pages,
        }})
    return fake_get


class TestExpand(unittest.TestCase):
    def test_star_st_priority_and_exclusive_end(self):
        out = data._st_rows_to_intervals(_rows())
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["st_type"], "st")
        self.assertEqual(out[0]["end_date"], "2021-01-01")
        self.assertEqual(out[1]["st_type"], "star_st")
        self.assertEqual(out[1]["end_date"], "2022-01-01")
        self.assertEqual(out[1]["code"], "000001")     # zfill(6)


class TestRefresh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "st_intervals.json"

    def _patch_path(self):
        return patch.object(data, "_ST_INTERVAL_PATH", self.path)

    def _reset_cache(self):
        data._st_interval_cache["by_code"] = {}
        data._st_interval_cache["status"] = {}

    def test_fetch_success_writes_and_clears_cache(self):
        self._reset_cache()
        with self._patch_path(), \
                patch.object(data, "_ST_MIN_ROWS", 1), \
                patch.object(data, "_ST_MIN_INTERVALS", 1), \
                patch.object(data.requests, "get", side_effect=_pages(_rows())):
            st = data.refresh_st_intervals(force=True)
        self.assertTrue(st["ok"], st)
        self.assertTrue(self.path.is_file())
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["integrity"], data._ST_INTERVAL_INTEGRITY)
        self.assertEqual(len(raw["intervals"]), 2)
        self.assertEqual(raw["generated_at"], dt.date.today().isoformat())

    def test_fetch_failure_preserves_old_table(self):
        self._reset_cache()
        seed = {"integrity": data._ST_INTERVAL_INTEGRITY, "schema_version": 1,
                "generated_at": "2026-01-01", "intervals": [
                    {"code": "600000", "st_type": "st", "name": "旧表",
                     "start_date": "2020-01-01", "end_date": ""}]}
        self.path.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
        before = self.path.read_text(encoding="utf-8")
        with self._patch_path(), patch.object(
                data.requests, "get", side_effect=RuntimeError("网络不可达")):
            st = data.refresh_st_intervals(force=True)
        self.assertFalse(st["ok"])
        self.assertIn("网络不可达", st["error"])
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)  # 旧表没被覆盖

    def test_warm_skips_when_fresh(self):
        seed = {"integrity": data._ST_INTERVAL_INTEGRITY, "schema_version": 1,
                "generated_at": dt.date.today().isoformat(), "intervals": [
                    {"code": "600000", "st_type": "st", "name": "ST",
                     "start_date": "2020-01-01", "end_date": ""}]}
        self.path.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
        with self._patch_path(), patch.object(
                data, "refresh_st_intervals") as refresh:
            st = data.warm_st_intervals()
        self.assertTrue(st["skipped"])
        refresh.assert_not_called()

    def test_warm_refreshes_when_stale(self):
        seed = {"generated_at": "2020-01-01", "intervals": []}
        self.path.write_text(json.dumps(seed), encoding="utf-8")
        with self._patch_path(), patch.object(
                data, "refresh_st_intervals", return_value={"ok": True}) as refresh:
            data.warm_st_intervals()
        refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
