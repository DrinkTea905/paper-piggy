# -*- coding: utf-8 -*-
"""atomic_io 共享原子写入工具单元测试（并发安全、Windows 重试、失败清理、目录切换）。"""
import ast
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import atomic_io  # noqa: E402


class AtomicIOTests(unittest.TestCase):
    def test_stdlib_only_imports(self):
        tree = ast.parse((SRC / "atomic_io.py").read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        non_stdlib = imported - set(sys.stdlib_module_names)
        self.assertEqual(non_stdlib, set(), f"atomic_io 不得依赖非标准库模块：{non_stdlib}")

    def test_unique_temp_path_includes_pid_tid_and_varies(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"
            p1 = atomic_io.unique_temp_path(target)
            p2 = atomic_io.unique_temp_path(target)
            self.assertEqual(p1.parent, target.parent)
            self.assertNotEqual(p1, p2)
            self.assertIn(str(os.getpid()), p1.name)
            self.assertIn(str(threading.get_ident()), p1.name)
            self.assertNotEqual(p1.name, "state.json.tmp")

    def test_write_bytes_text_json_roundtrip_and_auto_mkdir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bpath = root / "nested" / "a.bin"
            atomic_io.atomic_write_bytes(bpath, bytearray(b"\x00\x01\xffhello"))
            self.assertEqual(bpath.read_bytes(), b"\x00\x01\xffhello")

            tpath = root / "nested" / "b.txt"
            atomic_io.atomic_write_text(tpath, "少年司法与程序正义\n第二行")
            self.assertEqual(tpath.read_text(encoding="utf-8"), "少年司法与程序正义\n第二行")

            jpath = root / "nested" / "c.json"
            payload = {"标题": "测试", "items": [1, 2, 3], "nested": {"ok": True}}
            atomic_io.atomic_write_json(jpath, payload)
            self.assertEqual(json.loads(jpath.read_text(encoding="utf-8")), payload)

            # 无遗留临时文件
            leftovers = [p.name for p in (root / "nested").iterdir() if ".tmp." in p.name]
            self.assertEqual(leftovers, [])

    def test_serialization_and_type_errors_leave_disk_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "data.json"
            atomic_io.atomic_write_json(target, {"v": 1})

            with self.assertRaises(TypeError):
                atomic_io.atomic_write_json(target, {"bad": object()})
            with self.assertRaises(TypeError):
                atomic_io.atomic_write_bytes(target, "not-bytes")
            with self.assertRaises(TypeError):
                atomic_io.atomic_write_text(target, b"not-str")

            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"v": 1})
            self.assertEqual([p.name for p in Path(td).iterdir()], ["data.json"])

    def test_retry_on_transient_windows_permission_error(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "retry.json"
            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src, dst):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise PermissionError("locked by av")
                if calls["n"] == 2:
                    err = OSError("sharing violation")
                    err.winerror = 32
                    raise err
                return real_replace(src, dst)

            with mock.patch("atomic_io.os.replace", side_effect=flaky_replace), \
                    mock.patch("atomic_io.time.sleep"):
                atomic_io.atomic_write_json(target, {"ok": True}, retries=4)

            self.assertEqual(calls["n"], 3)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
            self.assertEqual([p.name for p in Path(td).iterdir()], ["retry.json"])

    def test_permanent_replace_failure_cleans_up_temp_file_and_keeps_original(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "keep.txt"
            target.write_text("original", encoding="utf-8")

            with mock.patch("atomic_io.os.replace", side_effect=PermissionError("always locked")), \
                    mock.patch("atomic_io.time.sleep"):
                with self.assertRaises(PermissionError):
                    atomic_io.atomic_write_text(target, "new-content", retries=2)

            self.assertEqual(target.read_text(encoding="utf-8"), "original")
            self.assertEqual([p.name for p in Path(td).iterdir()], ["keep.txt"])

    def test_concurrent_atomic_writes_never_corrupt_or_leak_temps(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "shared.json"
            atomic_io.atomic_write_json(target, {"writer": -1, "step": -1})
            errors = []
            stop_reader = threading.Event()

            def writer(wid):
                try:
                    for step in range(30):
                        atomic_io.atomic_write_json(
                            target,
                            {"writer": wid, "step": step, "pad": "法学" * 40},
                            retries=12,
                        )
                except Exception as exc:
                    errors.append(exc)

            def reader():
                while not stop_reader.is_set():
                    try:
                        raw = target.read_text(encoding="utf-8")
                        parsed = json.loads(raw)
                        if "writer" not in parsed or "step" not in parsed:
                            errors.append(AssertionError(f"不完整 JSON: {parsed}"))
                    except PermissionError:
                        # Windows 上并发读偶发句柄冲突属于正常现象，绝不能出现 JSONDecodeError
                        pass
                    except Exception as exc:
                        errors.append(exc)

            rt = threading.Thread(target=reader)
            rt.start()
            threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            stop_reader.set()
            rt.join()

            self.assertEqual(errors, [])
            final = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("writer", final)
            self.assertEqual([p.name for p in Path(td).iterdir()], ["shared.json"])

    def test_atomic_replace_dir_fresh_overwrite_and_locked_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "bm25"

            # 1) 目标不存在时直接原子切入
            tmp1 = atomic_io.unique_temp_path(target, tag="tmp")
            tmp1.mkdir()
            (tmp1 / "a.txt").write_text("v1", encoding="utf-8")
            atomic_io.atomic_replace_dir(tmp1, target)
            self.assertFalse(tmp1.exists())
            self.assertEqual((target / "a.txt").read_text(encoding="utf-8"), "v1")

            # 2) 目标存在时整目录原子切换，旧文件随之清掉
            tmp2 = atomic_io.unique_temp_path(target, tag="tmp")
            (tmp2 / "sub").mkdir(parents=True)
            (tmp2 / "b.txt").write_text("v2", encoding="utf-8")
            (tmp2 / "sub" / "c.txt").write_text("nested", encoding="utf-8")
            atomic_io.atomic_replace_dir(tmp2, target)
            self.assertFalse(tmp2.exists())
            self.assertFalse((target / "a.txt").exists())
            self.assertEqual((target / "b.txt").read_text(encoding="utf-8"), "v2")
            self.assertEqual((target / "sub" / "c.txt").read_text(encoding="utf-8"), "nested")

            # 3) 模拟 Windows 目录句柄被并发读锁住：退回逐文件原子替换且清理过期文件、处理类型冲突
            (target / "stale_old.npy").write_text("must-be-removed", encoding="utf-8")
            (target / "old_dir").mkdir()
            (target / "old_dir" / "legacy.txt").write_text("gone", encoding="utf-8")
            (target / "was_file").write_text("type-conflict", encoding="utf-8")
            (target / "was_dir").mkdir()
            (target / "was_dir" / "inner.txt").write_text("dir-to-file", encoding="utf-8")

            tmp3 = atomic_io.unique_temp_path(target, tag="tmp")
            (tmp3 / "sub").mkdir(parents=True)
            (tmp3 / "was_file").mkdir()
            (tmp3 / "was_file" / "now_dir.txt").write_text("ok", encoding="utf-8")
            (tmp3 / "was_dir").write_text("now-a-file", encoding="utf-8")
            (tmp3 / "b.txt").write_text("v3", encoding="utf-8")
            (tmp3 / "sub" / "c.txt").write_text("nested-v3", encoding="utf-8")
            real_replace = os.replace

            def block_dir_rename(src, dst):
                if Path(src) == target:
                    raise PermissionError("directory handle locked")
                return real_replace(src, dst)

            with mock.patch("atomic_io.os.replace", side_effect=block_dir_rename), \
                    mock.patch("atomic_io.time.sleep"):
                atomic_io.atomic_replace_dir(tmp3, target, retries=1)

            self.assertFalse(tmp3.exists())
            self.assertEqual((target / "b.txt").read_text(encoding="utf-8"), "v3")
            self.assertEqual((target / "sub" / "c.txt").read_text(encoding="utf-8"), "nested-v3")
            self.assertFalse((target / "stale_old.npy").exists())
            self.assertFalse((target / "old_dir").exists())
            self.assertEqual((target / "was_file" / "now_dir.txt").read_text(encoding="utf-8"), "ok")
            self.assertEqual((target / "was_dir").read_text(encoding="utf-8"), "now-a-file")
            leftovers = [p.name for p in root.iterdir() if p.name != "bm25"]
            self.assertEqual(leftovers, [])

    def test_guard_same_dir_and_type_mismatch_errors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = root / "important"
            d.mkdir()
            (d / "precious.txt").write_text("do not delete", encoding="utf-8")

            # tmp_dir == target_dir 必须拒绝且绝不能误删原目录
            with self.assertRaises(ValueError):
                atomic_io.atomic_replace_dir(d, d)
            self.assertTrue((d / "precious.txt").exists())
            self.assertEqual((d / "precious.txt").read_text(encoding="utf-8"), "do not delete")

            # atomic_write_bytes 指向已有目录时必须立即报 IsADirectoryError
            with self.assertRaises(IsADirectoryError):
                atomic_io.atomic_write_bytes(d, b"abc", retries=0)

            # atomic_replace_dir 目标是普通文件时报错且保留原文件
            f = root / "regular.txt"
            f.write_text("keep", encoding="utf-8")
            with self.assertRaises(NotADirectoryError):
                atomic_io.atomic_replace_dir(d, f)
            self.assertEqual(f.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
