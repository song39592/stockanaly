"""PIT 财报下载任务（kind=financial）回归：接主进度条、断点续跑、失败留根因。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import db, financial_store
from features.download import store as download_store
from features.system import financial as financial_service
from test_support import isolate_data_dir

# 与 test_settings_download.py 同理：导入时禁止启动调度线程
with patch.object(download_store, "recover_stale"), patch("threading.Thread.start"):
    from features.download import routes as download_routes
    from features.download import service


class DownloadFinancialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        isolate_data_dir(self, Path(self.tmp.name))
        db.init_db()
        download_store.init_db()
        financial_store.init_db()
        with db.connect(db.FACTORS_DB) as conn:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS stock_meta ("
                "code TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', "
                "pinyin TEXT NOT NULL DEFAULT '', pinyin_initial TEXT NOT NULL DEFAULT '', "
                "market TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL) WITHOUT ROWID;")
            conn.executemany(
                "INSERT INTO stock_meta(code, updated_at) VALUES(?,?)",
                [(c, "2026-12-29") for c in ("600000", "000001", "300001")])
        self.spawn = patch.object(service, "_spawn")
        self.spawn.start()
        self.addCleanup(self.spawn.stop)

    def _rows(self, code):
        return [{"code": code, "report_period": "2026-09-30",
                 "announce_date": "2026-10-28", "report_type": "三季报",
                 "parent_netprofit": 123.0}]

    def test_pending_skips_synced_and_retries_failed(self):
        financial_store.upsert_reports("600000", self._rows("600000"))
        financial_store.mark_failed("000001", "TimeoutError: 连接超时")
        self.assertEqual(service._financial_pending(), ["000001", "300001"])
        self.assertEqual(service._financial_pending(force=True),
                         ["000001", "300001", "600000"])

    def test_start_task_uses_main_queue_and_progress_fields(self):
        financial_store.upsert_reports("600000", self._rows("600000"))
        task_id = service.start_task(kind="financial", concurrency=8, rate_limit=20.0)
        self.assertTrue(task_id.startswith("fn-"), task_id)
        task = download_store.get_task(task_id)
        self.assertEqual(task["total"], 2)
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["options"]["kind"], "financial")
        self.assertEqual(task["options"]["phases"], 1)
        self.assertEqual(task["options"]["concurrency"], 4)
        self.assertEqual(task["options"]["rate_limit"], 4.0)
        self.assertFalse(task["options"]["with_reference"])
        item = download_store.claim_code(task_id)
        self.assertEqual(item["code"], "000001")
        view = service.task_view(task_id)
        self.assertEqual(view["kind"], "financial")
        self.assertEqual(view["phase_percent"], 0.0)
        self.assertIsNone(view["requested_begin"])
        self.assertIsNone(view["requested_end"])

    def test_download_one_updates_financial_store_and_task_progress(self):
        task_id = service.start_task(kind="financial", concurrency=4, rate_limit=4.0)
        runtime = service._Runtime(download_store.get_task(task_id)["options"])

        def _fetch(code, *, timeout=financial_service.FETCH_TIMEOUT, min_announce_date=None):
            if code == "000001":
                raise RuntimeError("数据源 502")
            return self._rows(code)

        with patch.object(financial_service, "fetch_code", side_effect=_fetch), \
                patch.object(service, "MAX_RETRIES", 0):
            while True:
                item = download_store.claim_code(task_id)
                if item is None:
                    break
                service._download_one(task_id, runtime, item)

        state = financial_store.status()
        self.assertEqual(state["synced_codes"], 2)
        self.assertEqual(state["failed_codes"], 1)
        self.assertIn("300001", financial_store.load_reports())
        view = service.task_view(task_id)
        self.assertEqual(view["completed"], 2)
        self.assertEqual(view["failed"], 1)
        self.assertEqual(view["percent"], 100.0)
        self.assertEqual([f["code"] for f in view["failures"]], ["000001"])
        self.assertIn("数据源 502", view["failures"][0]["error"])

    def test_financial_window_follows_bars_start_date(self):
        task_id = service.start_task(kind="financial", start_date="2020-01-01")
        task = download_store.get_task(task_id)
        self.assertEqual(task["options"]["start_date"], "2020-01-01")
        item = download_store.claim_code(task_id)
        runtime = service._Runtime(task["options"])
        seen = {}

        def _fetch(code, *, timeout=financial_service.FETCH_TIMEOUT, min_announce_date=None):
            seen["min_announce_date"] = min_announce_date
            return self._rows(code)

        with patch.object(financial_service, "fetch_code", side_effect=_fetch):
            service._download_one(task_id, runtime, item)
        self.assertEqual(seen["min_announce_date"], "2020-01-01")

    def test_refreshing_guard_blocks_concurrent_write(self):
        with patch.object(financial_service, "refreshing", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "已有财报刷新正在运行"):
                service.start_task(kind="financial")

    def test_route_accepts_financial_and_force(self):
        req = download_routes.StartRequest(kind="financial", force=True)
        self.assertEqual(req.kind, "financial")
        self.assertTrue(req.force)
        with self.assertRaises(Exception):
            download_routes.StartRequest(kind="unknown")


if __name__ == "__main__":
    unittest.main()
