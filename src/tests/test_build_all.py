# -*- coding: utf-8 -*-
"""build_all 单元测试：阶段路由、参数透传、致命/软失败处理、UTF-8 环境传播与无窗子进程标志。"""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import build_all as BA  # noqa: E402


class _FakeProc:
    def __init__(self, lines=(), returncode=0):
        self.stdout = list(lines)
        self.returncode = returncode
        self.waited = False

    def wait(self):
        self.waited = True
        return self.returncode


class BuildAllTests(unittest.TestCase):
    def _run_main(self, argv, popen_side_effect):
        stdout_buf = io.StringIO()
        spawned = []
        if callable(popen_side_effect):
            def _wrapped(*a, **kw):
                p = popen_side_effect(*a, **kw)
                spawned.append(p)
                return p
            effect = _wrapped
        else:
            it = iter(popen_side_effect)
            def _wrapped(*a, **kw):
                p = next(it)
                spawned.append(p)
                return p
            effect = _wrapped

        with mock.patch.object(sys, "argv", ["build_all.py"] + list(argv)), \
                mock.patch.object(BA.subprocess, "Popen", side_effect=effect) as popen_mock, \
                mock.patch.object(sys, "stdout", stdout_buf):
            BA.main()
        # 每个拉起的子进程都必须调用过 wait()
        self.assertEqual(len(spawned), popen_mock.call_count)
        for p in spawned:
            self.assertTrue(p.waited)
        return popen_mock, stdout_buf.getvalue()

    def test_stage_routing_all_eight_stages_and_default(self):
        expected = {
            None: ["index_light.py", "build_categories.py", "index_semantic.py", "build_ai_topics.py"],
            "all": ["index_light.py", "build_categories.py", "index_semantic.py", "build_ai_topics.py"],
            "light": ["index_light.py", "build_categories.py"],
            "semantic": ["index_semantic.py", "build_ai_topics.py"],
            "deep": ["extract.py", "chunk.py", "embed_index.py", "page_map.py"],
            "statute": ["extract.py", "chunk.py", "embed_index.py"],
            "folder": ["folder_ingest.py", "index_light.py", "index_semantic.py", "build_ai_topics.py"],
            "deep_prepare": ["extract.py", "chunk.py"],
            "deep_embed": ["embed_index.py", "page_map.py"],
        }
        for stage, expected_scripts in expected.items():
            with self.subTest(stage=stage):
                argv = [] if stage is None else ["--stage", stage]
                popen_mock, out = self._run_main(argv, lambda *a, **kw: _FakeProc([b"ok\n"], 0))
                actual_scripts = [Path(c.args[0][1]).name for c in popen_mock.call_args_list]
                self.assertEqual(actual_scripts, expected_scripts)
                self.assertIn(f"BUILD_COMPLETE stage={stage or 'all'}", out)

    def test_argument_and_flag_propagation_for_deep_and_folder(self):
        popen_mock, _ = self._run_main(
            [
                "--stage", "deep",
                "--scope", "recent",
                "--workers", "7",
                "--limit", "25",
                "--only-stem", "STEM_A",
                "--only-stem", "STEM_B",
                "--skip-sac",
            ],
            lambda *a, **kw: _FakeProc(),
        )
        cmds = [c.args[0] for c in popen_mock.call_args_list]
        self.assertEqual(len(cmds), 4)
        self.assertEqual(cmds[0], [
            BA.PY, str(BA.C.APP / "extract.py"),
            "--scope", "recent", "--workers", "7", "--limit", "25",
        ])
        self.assertEqual(cmds[1], [
            BA.PY, str(BA.C.APP / "chunk.py"),
            "--limit", "25",
        ])
        self.assertEqual(cmds[2], [
            BA.PY, str(BA.C.APP / "embed_index.py"),
            "--batch", "32",
            "--only-stem", "STEM_A", "--only-stem", "STEM_B",
            "--skip-sac",
            "--limit", "25",
        ])
        self.assertEqual(cmds[3], [
            BA.PY, str(BA.C.APP / "page_map.py"),
            "--all",
        ])

        # --stage deep 默认参数：--scope all, --workers 4, --batch 32，不含 --limit/--only-stem/--skip-sac
        popen_deep_def, _ = self._run_main(["--stage", "deep"], lambda *a, **kw: _FakeProc())
        def_cmds = [c.args[0] for c in popen_deep_def.call_args_list]
        self.assertEqual(def_cmds, [
            [BA.PY, str(BA.C.APP / "extract.py"), "--scope", "all", "--workers", "4"],
            [BA.PY, str(BA.C.APP / "chunk.py")],
            [BA.PY, str(BA.C.APP / "embed_index.py"), "--batch", "32"],
            [BA.PY, str(BA.C.APP / "page_map.py"), "--all"],
        ])

        # --stage deep_prepare 与 deep_embed 与 statute 的参数隔离与路由
        popen_prep, _ = self._run_main(
            ["--stage", "deep_prepare", "--scope", "mine", "--workers", "2", "--limit", "5",
             "--only-stem", "S1", "--skip-sac"],
            lambda *a, **kw: _FakeProc(),
        )
        self.assertEqual([c.args[0] for c in popen_prep.call_args_list], [
            [BA.PY, str(BA.C.APP / "extract.py"), "--scope", "mine", "--workers", "2", "--limit", "5"],
            [BA.PY, str(BA.C.APP / "chunk.py"), "--limit", "5"],
        ])

        popen_emb, _ = self._run_main(
            ["--stage", "deep_embed", "--limit", "8", "--only-stem", "S1", "--skip-sac"],
            lambda *a, **kw: _FakeProc(),
        )
        self.assertEqual([c.args[0] for c in popen_emb.call_args_list], [
            [BA.PY, str(BA.C.APP / "embed_index.py"), "--batch", "32", "--only-stem", "S1", "--skip-sac", "--limit", "8"],
            [BA.PY, str(BA.C.APP / "page_map.py"), "--all"],
        ])

        popen_stat, _ = self._run_main(
            ["--stage", "statute", "--scope", "law", "--workers", "3", "--limit", "10", "--skip-sac"],
            lambda *a, **kw: _FakeProc(),
        )
        self.assertEqual([c.args[0] for c in popen_stat.call_args_list], [
            [BA.PY, str(BA.C.APP / "extract.py"), "--scope", "law", "--workers", "3", "--limit", "10"],
            [BA.PY, str(BA.C.APP / "chunk.py"), "--limit", "10"],
            [BA.PY, str(BA.C.APP / "embed_index.py"), "--batch", "32", "--skip-sac", "--limit", "10"],
        ])

        # --limit 0 不传 --limit；--stage folder 将 --workers 传给 folder_ingest.py
        popen_folder, _ = self._run_main(
            ["--stage", "folder", "--workers", "6", "--limit", "0"],
            lambda *a, **kw: _FakeProc(),
        )
        first_cmd = popen_folder.call_args_list[0].args[0]
        self.assertEqual(first_cmd, [BA.PY, str(BA.C.APP / "folder_ingest.py"), "--workers", "6"])
        for call in popen_folder.call_args_list:
            self.assertNotIn("--limit", call.args[0])

    def test_fatal_step_failure_halts_pipeline_exits_and_closes_log(self):
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "build.log"
            procs = [
                _FakeProc([b"extracted\n"], 0),
                _FakeProc([b"chunk boom\n"], 3),
                _FakeProc([b"should not run\n"], 0),
                _FakeProc([b"should not run\n"], 0),
            ]
            stdout_buf = io.StringIO()
            with mock.patch.object(sys, "argv", ["build_all.py", "--stage", "deep", "--log", str(log_path)]), \
                    mock.patch.object(BA.subprocess, "Popen", side_effect=procs) as popen_mock, \
                    mock.patch.object(sys, "stdout", stdout_buf):
                with self.assertRaises(SystemExit) as cm:
                    BA.main()

            self.assertEqual(cm.exception.code, 3)
            self.assertEqual(popen_mock.call_count, 2)
            self.assertTrue(procs[0].waited)
            self.assertTrue(procs[1].waited)
            self.assertFalse(procs[2].waited)
            self.assertFalse(procs[3].waited)
            self.assertEqual(Path(popen_mock.call_args_list[1].args[0][1]).name, "chunk.py")

            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("chunk boom", log_text)
            self.assertIn("「结构切块」失败(code=3)", log_text)
            self.assertNotIn("BUILD_COMPLETE", log_text)
            # Windows 上如果 logf 未关闭则 unlink 会抛 PermissionError
            log_path.unlink()

    def test_fatal_step_failure_without_log_and_mid_pipeline_all_folder_statute(self):
        # 1) 不带 --log 时致命步骤失败，不能因 logf=None 崩，且精确传播退出码
        procs_all = [
            _FakeProc([b"light ok\n"], 0),
            _FakeProc([b"cat skip\n"], 9),   # 软步骤，跳过继续
            _FakeProc([b"sem boom\n"], 4),   # 致命步骤，应在此截断，不再跑 AI 主题
            _FakeProc([b"never\n"], 0),
        ]
        stdout_buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["build_all.py", "--stage", "all"]), \
                mock.patch.object(BA.subprocess, "Popen", side_effect=procs_all) as popen_mock, \
                mock.patch.object(sys, "stdout", stdout_buf):
            with self.assertRaises(SystemExit) as cm:
                BA.main()
        self.assertEqual(cm.exception.code, 4)
        self.assertEqual(popen_mock.call_count, 3)
        self.assertTrue(procs_all[2].waited)
        self.assertFalse(procs_all[3].waited)
        out = stdout_buf.getvalue()
        self.assertIn("「收藏夹树」跳过(code=9)", out)
        self.assertIn("「快速语义」失败(code=4)", out)
        self.assertNotIn("BUILD_COMPLETE", out)

        # 2) folder 阶段首步 folder_ingest 失败立即终止
        procs_folder = [_FakeProc([b"ingest err\n"], 6), _FakeProc([], 0)]
        with mock.patch.object(sys, "argv", ["build_all.py", "--stage", "folder"]), \
                mock.patch.object(BA.subprocess, "Popen", side_effect=procs_folder) as popen_f, \
                mock.patch.object(sys, "stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as cm_f:
                BA.main()
        self.assertEqual(cm_f.exception.code, 6)
        self.assertEqual(popen_f.call_count, 1)
        self.assertFalse(procs_folder[1].waited)

        # 3) statute 阶段最后一步 embed_index 失败仍是致命错误（非软步骤）
        procs_stat = [_FakeProc([], 0), _FakeProc([], 0), _FakeProc([b"embed fail\n"], 11)]
        with mock.patch.object(sys, "argv", ["build_all.py", "--stage", "statute"]), \
                mock.patch.object(BA.subprocess, "Popen", side_effect=procs_stat), \
                mock.patch.object(sys, "stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as cm_s:
                BA.main()
        self.assertEqual(cm_s.exception.code, 11)

    def test_soft_step_failures_skip_and_continue(self):
        # all 阶段中「收藏夹树」与「AI 主题」均为软步骤
        all_procs = [
            _FakeProc([b"light ok\n"], 0),
            _FakeProc([b"cat err\n"], 2),
            _FakeProc([b"sem ok\n"], 0),
            _FakeProc([b"topics err\n"], 5),
        ]
        popen_all, out_all = self._run_main(["--stage", "all"], all_procs)
        self.assertEqual(popen_all.call_count, 4)
        self.assertIn("「收藏夹树」跳过(code=2)", out_all)
        self.assertIn("「AI 主题」跳过(code=5)", out_all)
        self.assertIn("BUILD_COMPLETE stage=all", out_all)

        # deep 阶段中「印刷页码映射」为软步骤
        deep_procs = [
            _FakeProc([], 0),
            _FakeProc([], 0),
            _FakeProc([], 0),
            _FakeProc([b"pagemap failed\n"], 7),
        ]
        popen_deep, out_deep = self._run_main(["--stage", "deep"], deep_procs)
        self.assertEqual(popen_deep.call_count, 4)
        self.assertIn("「印刷页码映射」跳过(code=7)", out_deep)
        self.assertIn("BUILD_COMPLETE stage=deep", out_deep)

        # light / semantic / deep_embed 各自末步软失败均应完成阶段
        for stage, soft_name in (
            ("light", "收藏夹树"),
            ("semantic", "AI 主题"),
            ("deep_embed", "印刷页码映射"),
        ):
            with self.subTest(stage=stage):
                pm, out = self._run_main(
                    ["--stage", stage],
                    [_FakeProc([], 0), _FakeProc([b"soft err\n"], 1)],
                )
                self.assertEqual(pm.call_count, 2)
                self.assertIn(f"「{soft_name}」跳过(code=1)", out)
                self.assertIn(f"BUILD_COMPLETE stage={stage}", out)

    def test_environment_propagation_and_windowless_flags(self):
        captured_kwargs = []

        def fake_popen(cmd, **kwargs):
            captured_kwargs.append(kwargs)
            return _FakeProc([b"line\r\n"], 0)

        env_override = dict(os.environ)
        env_override["BUILD_ALL_SENTINEL"] = "preserve-me"
        env_override["PYTHONIOENCODING"] = "gbk"
        env_override.pop("PYTHONUTF8", None)

        with mock.patch.dict(os.environ, env_override, clear=True):
            self._run_main(["--stage", "light"], fake_popen)
            # 父进程环境不应被篡改
            self.assertEqual(os.environ["PYTHONIOENCODING"], "gbk")
            self.assertNotIn("PYTHONUTF8", os.environ)

        self.assertEqual(len(captured_kwargs), 2)
        for kw in captured_kwargs:
            self.assertEqual(kw["stdout"], subprocess.PIPE)
            self.assertEqual(kw["stderr"], subprocess.STDOUT)
            self.assertEqual(kw["creationflags"], BA.C.SUBPROC_NO_WINDOW)
            if sys.platform == "win32":
                self.assertEqual(kw["creationflags"], 0x08000000)
            self.assertEqual(kw["env"]["PYTHONIOENCODING"], "utf-8")
            self.assertEqual(kw["env"]["PYTHONUTF8"], "1")
            self.assertEqual(kw["env"]["BUILD_ALL_SENTINEL"], "preserve-me")

    def test_utf8_and_invalid_bytes_decoding_and_log_appending(self):
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "append.log"
            log_path.write_text("PREVIOUS_ENTRY\n", encoding="utf-8")

            bad_and_good = [
                "中文进度：完成 10 篇\r\n".encode("utf-8"),
                b"bad-bytes:\xff\xfe:tail\r\n",
            ]
            _, out = self._run_main(
                ["--stage", "deep_prepare", "--log", str(log_path)],
                [_FakeProc(bad_and_good, 0), _FakeProc([], 0)],
            )

            self.assertIn("中文进度：完成 10 篇", out)
            self.assertIn("bad-bytes:\ufffd\ufffd:tail", out)

            saved = log_path.read_text(encoding="utf-8")
            self.assertTrue(saved.startswith("PREVIOUS_ENTRY\n"))
            self.assertIn("中文进度：完成 10 篇", saved)
            self.assertIn("BUILD_COMPLETE stage=deep_prepare", saved)
            log_path.unlink()

    def test_invalid_stage_exits_before_spawning(self):
        stderr_buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["build_all.py", "--stage", "unknown_stage"]), \
                mock.patch.object(BA.subprocess, "Popen") as popen_mock, \
                mock.patch.object(sys, "stderr", stderr_buf):
            with self.assertRaises(SystemExit) as cm:
                BA.main()
        self.assertEqual(cm.exception.code, 2)
        popen_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
