# -*- coding: utf-8 -*-
"""task_log 单元测试：体积轮转、归档上限、线程安全、从尾部高效读取与有界汇总。"""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import task_log as TL  # noqa: E402


class TaskLogRotationAndTailTests(unittest.TestCase):
    def test_rotation_stays_inside_logs_dir_and_caps_archive_count(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs_dir = root / "logs"
            with mock.patch.object(TL.C, "LOGS", logs_dir), \
                    mock.patch.object(TL, "MAX_LOG_BYTES", 750), \
                    mock.patch.object(TL, "MAX_ARCHIVES", 3):
                for i in range(45):
                    TL.write({"seq": i, "tool": "search_localkb", "ok": True, "ms": 10 + i, "pad": "测试" * 20})

                # 归档全部落在 logs/ 目录下，绝不污染上级目录（即 C.DATA）
                self.assertEqual([p.name for p in root.iterdir()], ["logs"])
                names = sorted(p.name for p in logs_dir.iterdir())
                self.assertIn("task_log.jsonl", names)
                self.assertIn("task_log.1.jsonl", names)
                self.assertIn("task_log.3.jsonl", names)
                self.assertNotIn("task_log.4.jsonl", names)
                self.assertLessEqual(len(names), 4)

                # 最新写入必须在当前活动文件中（每文件约 4 条，活动文件不足 10 条）
                active_rows = TL.tail(10, include_archives=False)
                self.assertTrue(0 < len(active_rows) < 10)
                self.assertEqual(active_rows[-1]["seq"], 44)

                # 跨归档 tail 保持严格时间递增顺序（跨过 active + .1 + .2 三个文件）
                recent = TL.tail(10, include_archives=True)
                self.assertEqual([r["seq"] for r in recent], list(range(35, 45)))

    def test_concurrent_writes_under_rotation_never_interleave_or_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            errors = []
            with mock.patch.object(TL.C, "LOGS", logs_dir), \
                    mock.patch.object(TL, "MAX_LOG_BYTES", 600), \
                    mock.patch.object(TL, "MAX_ARCHIVES", 4):
                def worker(wid):
                    try:
                        for step in range(25):
                            TL.write({
                                "wid": wid, "step": step, "tool": f"tool_{wid}",
                                "ok": True, "ms": step, "note": "少年司法" * 12,
                            })
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                self.assertEqual(errors, [])
                files = list(logs_dir.glob("task_log*.jsonl"))
                self.assertLessEqual(len(files), 5)
                # 每个文件中的每一行都必须是完整可解析 JSON
                total_valid = 0
                for fp in files:
                    for raw_line in fp.read_text(encoding="utf-8").splitlines():
                        self.assertTrue(raw_line.strip())
                        parsed = json.loads(raw_line)
                        self.assertIn("wid", parsed)
                        total_valid += 1
                self.assertGreater(total_valid, 0)

    def test_tail_reads_from_end_across_chunk_boundaries_and_edge_cases(self):
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            logs_dir.mkdir(parents=True)
            log_path = logs_dir / "task_log.jsonl"

            with mock.patch.object(TL.C, "LOGS", logs_dir):
                # 缺失文件 / 空文件 / n<=0
                self.assertEqual(TL.tail(10), [])
                log_path.write_text("", encoding="utf-8")
                self.assertEqual(TL.tail(10), [])
                self.assertEqual(TL.tail(0), [])
                self.assertEqual(TL.tail(-3), [])

                # 写入 >50KB 含多字节中文字符、空行、坏 JSON 行，且末尾无换行符
                lines = []
                for i in range(300):
                    rec = {"seq": i, "tool": "search", "ok": True, "ms": i, "zh": "未成年人保护法条文解读" * 6}
                    lines.append(json.dumps(rec, ensure_ascii=False))
                    if i == 295:
                        lines.append("")
                        lines.append("{corrupt json line")
                log_path.write_text("\n".join(lines), encoding="utf-8")
                self.assertGreater(log_path.stat().st_size, 50_000)

                # 验证只读末尾若干块，而不是整文件读完
                raw_lines, bytes_read = TL._read_tail_lines_bytes(log_path, 10, chunk_size=4096)
                self.assertLess(bytes_read, log_path.stat().st_size // 2)
                self.assertEqual(len(raw_lines), 10)

                last_ten = TL.tail(10)
                self.assertEqual(len(last_ten), 9)  # 10 行中含 1 条坏 JSON 被安全跳过
                self.assertEqual([r["seq"] for r in last_ten], [291, 292, 293, 294, 295, 296, 297, 298, 299])

    def test_summary_is_bounded_and_aggregates_tool_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            with mock.patch.object(TL.C, "LOGS", logs_dir), \
                    mock.patch.object(TL, "MAX_LOG_BYTES", 500), \
                    mock.patch.object(TL, "MAX_ARCHIVES", 5):
                for i in range(60):
                    TL.write({
                        "seq": i,
                        "tool": "search_localkb" if i % 2 == 0 else "get_paper_text",
                        "ok": (i % 5 != 0),
                        "ms": 20,
                        "model_calls": {"embed": 1, "rerank": 1} if i % 2 == 0 else {},
                    })
                s = TL.summary(max_records=10)
                self.assertEqual(s["total"], 10)
                self.assertEqual(s["by_tool"]["search_localkb"]["n"], 5)
                self.assertEqual(s["by_tool"]["search_localkb"]["embed"], 5)
                self.assertEqual(s["by_tool"]["search_localkb"]["rerank"], 5)
                self.assertEqual(s["by_tool"]["search_localkb"]["ms_avg"], 20)
                self.assertEqual(s["by_tool"]["get_paper_text"]["n"], 5)
                self.assertEqual(s["by_tool"]["search_localkb"]["fail"] + s["by_tool"]["get_paper_text"]["fail"], 2)

    def test_locked_active_log_never_destroys_existing_archives(self):
        import os

        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            with mock.patch.object(TL.C, "LOGS", logs_dir), \
                    mock.patch.object(TL, "MAX_LOG_BYTES", 200), \
                    mock.patch.object(TL, "MAX_ARCHIVES", 3):
                for i in range(25):
                    TL.write({"seq": i, "tool": "search_localkb", "ok": True, "pad": "x" * 60})

                before_files = sorted(p.name for p in logs_dir.iterdir())
                self.assertEqual(
                    before_files,
                    ["task_log.1.jsonl", "task_log.2.jsonl", "task_log.3.jsonl", "task_log.jsonl"],
                )
                arch1_before = (logs_dir / "task_log.1.jsonl").read_text(encoding="utf-8")
                arch3_before = (logs_dir / "task_log.3.jsonl").read_text(encoding="utf-8")

                # 模拟 Windows 外部查看器长时间锁住 task_log.jsonl 导致轮转改名失败
                log_path = logs_dir / "task_log.jsonl"
                real_replace = os.replace

                def lock_active(src, dst):
                    if Path(src) == log_path:
                        raise PermissionError("active log locked by viewer")
                    return real_replace(src, dst)

                with mock.patch("atomic_io.os.replace", side_effect=lock_active), \
                        mock.patch("atomic_io.time.sleep"):
                    for i in range(25, 35):
                        TL.write({"seq": i, "tool": "search_localkb", "ok": True, "pad": "x" * 60})

                # 所有历史归档必须原样保留，绝不能被逐轮删空；且新日志继续安全追加到活动文件
                after_files = sorted(p.name for p in logs_dir.iterdir())
                self.assertEqual(after_files, before_files)
                self.assertEqual((logs_dir / "task_log.1.jsonl").read_text(encoding="utf-8"), arch1_before)
                self.assertEqual((logs_dir / "task_log.3.jsonl").read_text(encoding="utf-8"), arch3_before)
                recent = TL.tail(5, include_archives=False)
                self.assertEqual([r["seq"] for r in recent], [30, 31, 32, 33, 34])

    def test_step_context_manager_digests_secrets_and_reraises(self):
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            with mock.patch.object(TL.C, "LOGS", logs_dir):
                with TL.step("mcp", "search_localkb", {"query": "涉密检索词原文", "topk": 8}) as st:
                    TL.bump("embed", 1)
                    st.note(hits=3)

                with self.assertRaises(ValueError):
                    with TL.step("http", "bad_tool", {"k": "v"}):
                        raise ValueError("boom")

                rows = TL.tail(10)
                self.assertEqual(len(rows), 2)
                self.assertTrue(rows[0]["ok"])
                self.assertEqual(rows[0]["result"], {"hits": 3})
                self.assertNotIn("涉密检索词原文", json.dumps(rows[0], ensure_ascii=False))
                self.assertFalse(rows[1]["ok"])
                self.assertIn("ValueError: boom", rows[1]["error"])


if __name__ == "__main__":
    unittest.main()
