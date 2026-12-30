# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

import backup_archive as A  # noqa: E402
import backup_api  # noqa: E402
import backup_jobs as J  # noqa: E402
import backup_runner as RUN  # noqa: E402
import config as C  # noqa: E402


class BackupResilienceAndDismissTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.data_dir = self.base / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = J.JobStore(self.data_dir / "backup_jobs", machine_id="machine-resilience")
        self.source = self.base / "src_zotero"
        self.source.mkdir()
        (self.source / "file.txt").write_text("hello", encoding="utf-8")
        self.old_dest = self.base / "old_dest"
        self.old_dest.mkdir()
        self.new_dest = self.base / "new_dest"
        self.new_dest.mkdir()
        jobs = self.store.ensure_defaults()
        self.job = next(j for j in jobs if j["kind"] == "zotero")
        self.job = self.store.save(self.job["job_id"], {
            "destination": str(self.old_dest),
            "sources": {"data_dir": str(self.source), "profile_dir": str(self.source)},
            "every_days": 1,
            "keep": 2,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def _create_archive(self, job=None):
        job = job or self.store.get(self.job["job_id"])
        res = A.create(job, [{"id": "zotero_data", "source": str(self.source)}])
        return self.store.record_success(job["job_id"], res)

    def test_atomic_json_retries_transient_winerror5_and_succeeds(self):
        target = self.base / "state.json"
        target.write_text('{"n": 0}', encoding="utf-8")
        orig_replace = J.os.replace
        calls = {"n": 0}

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] <= 3:
                err = PermissionError(13, "拒绝访问", src, 5, dst)
                err.winerror = 5
                raise err
            return orig_replace(src, dst)

        with mock.patch.object(J.os, "replace", side_effect=flaky_replace), \
             mock.patch.object(J.time, "sleep"):
            J.atomic_json(target, {"n": 42})

        self.assertEqual(calls["n"], 4)
        self.assertEqual(J.read_json(target, {}), {"n": 42})

    def test_progress_callback_ignores_transient_status_write_lock(self):
        cb = RUN._progress(self.store, self.job["job_id"])
        with mock.patch.object(self.store, "set_status", side_effect=PermissionError("WinError 5")):
            # Must not raise and abort the running backup
            cb(100, 100)

    def test_prune_after_destination_change_retires_removed_old_records_and_leaves_existing_untouched(self):
        # 在旧目录创建两份备份，其中第一份模拟遗留的旧清理事务，第二份模拟用户手动删除
        self._create_archive()
        self._create_archive()
        ledger_before = self.store.ledger(self.job["job_id"])
        first, second = ledger_before[0], ledger_before[1]

        # 给 first 伪造一份旧目录残留的 cleanup_journal + cleanup_pending
        jpath = self.store._cleanup_path(self.job["job_id"], first["backup_id"])
        J.atomic_json(jpath, {
            "schema": 1, "job_id": self.job["job_id"], "backup_id": first["backup_id"],
            "machine_id": self.store.machine_id, "destination": str(self.old_dest),
            "kind": "zotero", "source_fingerprint": first["source_fingerprint"],
            "transaction_id": "a" * 32, "phase": "deleting",
            "members": [{"path": first["path"], "size": first["size"], "sha256": first["sha256"],
                         "staged": first["path"] + ".pruning-" + ("a" * 32)}],
        })
        self.store._cleanup_mark(self.job["job_id"], first["backup_id"], True)

        # 删除旧目录里的全部旧包（模拟用户手动删包并换目录）
        for p in list(self.old_dest.glob("*")):
            p.unlink()

        # 更换到新目录并执行新备份
        self.job = self.store.save(self.job["job_id"], {"destination": str(self.new_dest)})
        third = self._create_archive()
        self.assertEqual(third["warnings"], [])
        self.assertFalse(jpath.exists())
        rows = {r["backup_id"]: r for r in self.store.ledger(self.job["job_id"])}
        self.assertTrue(rows[first["backup_id"]]["retired"])
        self.assertEqual(rows[first["backup_id"]]["retired_reason"], "old_destination_removed")
        self.assertTrue(rows[second["backup_id"]]["retired"])
        third_id = third["manifest"]["backup_id"]
        self.assertFalse(rows[third_id].get("retired", False))

    def test_retire_stale_records_never_deletes_disk_files_and_retires_old_dest_entries(self):
        old_kept = self._create_archive()
        old_file = Path(old_kept["path"])
        old_bytes = old_file.read_bytes()

        # 更换到新目录（但旧目录里的文件仍在硬盘上）
        self.job = self.store.save(self.job["job_id"], {"destination": str(self.new_dest)})
        retired = self.store.retire_stale_records(self.job["job_id"])
        self.assertEqual(len(retired), 1)
        self.assertEqual(retired[0]["reason"], "destination_changed_unmanaged")
        # 硬盘上的真实旧备份文件一字节未动
        self.assertTrue(old_file.is_file())
        self.assertEqual(old_file.read_bytes(), old_bytes)

    def test_dismiss_warning_clears_warning_only_and_never_hides_failure(self):
        app = FastAPI()

        class _DummyServer:
            def _backup_busy_reason(self):
                return ""

        with mock.patch.object(C, "DATA", self.data_dir), \
             mock.patch.object(backup_api, "JobStore", create=True):
            pass

        backup_api.register(app, _DummyServer())
        client = TestClient(app)

        with mock.patch.object(C, "DATA", self.data_dir), \
             mock.patch.object(J, "machine_identity", return_value="machine-resilience"):
            # 1. 制造一次带清理警告的成功记录（带真实 backup operation）
            self.store.set_status(self.job["job_id"], operation="backup")
            self.store._event(self.job["job_id"], {"state": "started", "trigger": "manual"})
            self.store.finish(
                self.job["job_id"], "success_with_warning", "",
                {"ok": True, "warnings": ["备份成功，旧版清理失败：测试旧包"]},
            )
            sum1 = client.get("/backup2/summary").json()
            z1 = next(j for j in sum1["jobs"] if j["kind"] == "zotero")
            self.assertEqual(z1["issue"]["level"], "warning")

            # 点击清除本次提醒
            r_ok = client.post("/backup2/dismiss_warning", json={"kind": "zotero"}).json()
            self.assertTrue(r_ok["ok"])
            self.assertTrue(r_ok["cleared"])

            # 顶栏只读摘要中该警告已消失，但 history 仍完整保留
            sum2 = client.get("/backup2/summary").json()
            z2 = next(j for j in sum2["jobs"] if j["kind"] == "zotero")
            self.assertIsNone(z2["issue"])
            self.assertTrue(self.store.status(self.job["job_id"]).get("warning_dismissed"))
            self.assertTrue(len(self.store.history(self.job["job_id"])) >= 1)

            # 2. 如果后续又出现一次新的警告（不同消息），必须重新出现
            self.store._event(self.job["job_id"], {"state": "started", "trigger": "manual"})
            self.store.finish(
                self.job["job_id"], "success_with_warning", "",
                {"ok": True, "warnings": ["备份成功，旧版清理失败：另一条新警告"]},
            )
            sum3 = client.get("/backup2/summary").json()
            z3 = next(j for j in sum3["jobs"] if j["kind"] == "zotero")
            self.assertEqual(z3["issue"]["level"], "warning")

            # 2b. 通过 HTTP 接口整理旧目录失效记录，应自动同步清除这条警告且不删硬盘文件
            old_pack = self._create_archive()
            old_file = Path(old_pack["path"])
            self.store.save(self.job["job_id"], {"destination": str(self.new_dest)})
            self.store._event(self.job["job_id"], {"state": "started", "trigger": "manual"})
            self.store.finish(
                self.job["job_id"], "success_with_warning", "",
                {"ok": True, "warnings": ["备份成功，旧版清理失败：旧目录记录"]},
            )
            r_retire = client.post("/backup2/retire_stale", json={"kind": "zotero"}).json()
            self.assertTrue(r_retire["ok"])
            self.assertEqual(r_retire["retired"], 1)
            self.assertTrue(r_retire["warning_cleared"])
            self.assertTrue(old_file.is_file())
            sum3b = client.get("/backup2/summary").json()
            z3b = next(j for j in sum3b["jobs"] if j["kind"] == "zotero")
            self.assertIsNone(z3b["issue"])

            # 3. 如果出现真正的失败，严禁通过 dismiss_warning 清除
            self.store._event(self.job["job_id"], {"state": "started", "trigger": "manual"})
            self.store.finish(self.job["job_id"], "failed", "磁盘空间不足", {})
            r_fail = client.post("/backup2/dismiss_warning", json={"kind": "zotero"}).json()
            self.assertFalse(r_fail["ok"])
            self.assertIn("失败记录不能直接清除", r_fail["error"])
            sum4 = client.get("/backup2/summary").json()
            z4 = next(j for j in sum4["jobs"] if j["kind"] == "zotero")
            self.assertEqual(z4["issue"]["level"], "failed")


if __name__ == "__main__":
    unittest.main()
