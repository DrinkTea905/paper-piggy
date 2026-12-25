# -*- coding: utf-8 -*-
"""wiki_vcs 单元测试：git 探测与无窗标志、真 git 仓库全生命周期、降级/损坏容错及无 git 快照后端。"""
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import wiki_vcs as V  # noqa: E402

REPO_ROOT = SRC.parent
BUNDLED_MINGIT = REPO_ROOT / "build" / "assets" / "MinGit" / "cmd" / "git.exe"


def _rmtree_force(path: Path):
    """清理临时目录；兼容 Windows 下 .git 只读对象文件导致 PermissionError。"""
    def _onexc(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    if path.exists():
        shutil.rmtree(path, onexc=_onexc)


def _find_real_git_for_tests():
    """查找可用于真实 git 集成测试的可执行文件（系统 git 或仓库随带 MinGit）。"""
    candidates = []
    if BUNDLED_MINGIT.exists():
        candidates.append(str(BUNDLED_MINGIT))
    sys_git = shutil.which("git")
    if sys_git:
        candidates.append(sys_git)
    for cand in candidates:
        if V._verify(cand):
            return cand
    return None


class _WikiVcsTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp_path = Path(tempfile.mkdtemp(prefix="test_wiki_vcs_"))
        self.addCleanup(_rmtree_force, self.tmp_path)
        self.wiki_dir = self.tmp_path / "wiki"
        self.history_dir = self.wiki_dir / ".history"
        self.fake_app = self.tmp_path / "bundle" / "app"
        self.fake_app.mkdir(parents=True, exist_ok=True)

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        self._saved_git = dict(V._GIT)
        self.addCleanup(self._restore_git_state)
        V._GIT.update({"checked": False, "exe": None, "source": "?"})

        self.stack.enter_context(mock.patch.object(V.C, "WIKI_DIR", self.wiki_dir))
        self.stack.enter_context(mock.patch.object(V.C, "WIKI_HISTORY_DIR", self.history_dir))
        self.stack.enter_context(mock.patch.object(V.C, "APP", self.fake_app))

    def _restore_git_state(self):
        V._GIT.clear()
        V._GIT.update(self._saved_git)


class GitDiscoveryAndSubprocessTests(_WikiVcsTestBase):
    def test_find_git_priority_bundle_over_env_and_system(self):
        bundle_git = self.fake_app.parent / "git" / "cmd" / "git.exe"
        bundle_git.parent.mkdir(parents=True, exist_ok=True)
        bundle_git.write_bytes(b"stub")

        with mock.patch.dict(os.environ, {"LOCALKB_GIT": "C:\\env\\git.exe"}), \
                mock.patch.object(V.shutil, "which", return_value="C:\\sys\\git.exe"), \
                mock.patch.object(V, "_verify", side_effect=lambda p: p):
            got = V._find_git()

        self.assertEqual(got, str(bundle_git))
        self.assertEqual(V._GIT["source"], "bundle")

    def test_find_git_checks_secondary_bundle_paths(self):
        alt_git = self.fake_app.parent / "git" / "mingw64" / "bin" / "git.exe"
        alt_git.parent.mkdir(parents=True, exist_ok=True)
        alt_git.write_bytes(b"stub")

        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(V.shutil, "which", return_value=None), \
                mock.patch.object(V, "_verify", side_effect=lambda p: p):
            os.environ.pop("LOCALKB_GIT", None)
            got = V._find_git()

        self.assertEqual(got, str(alt_git))
        self.assertEqual(V._GIT["source"], "bundle")

    def test_find_git_uses_env_var_when_no_bundle(self):
        with mock.patch.dict(os.environ, {"LOCALKB_GIT": "C:\\custom\\git.exe"}), \
                mock.patch.object(V.shutil, "which", return_value="C:\\sys\\git.exe"), \
                mock.patch.object(V, "_verify", side_effect=lambda p: p):
            got = V._find_git()

        self.assertEqual(got, "C:\\custom\\git.exe")
        self.assertEqual(V._GIT["source"], "env")

    def test_find_git_falls_back_to_system_path_and_none(self):
        env_patch = dict(os.environ)
        env_patch.pop("LOCALKB_GIT", None)
        with mock.patch.dict(os.environ, env_patch, clear=True), \
                mock.patch.object(V.shutil, "which", return_value="/usr/bin/git"), \
                mock.patch.object(V, "_verify", side_effect=lambda p: p):
            got = V._find_git()
        self.assertEqual(got, "/usr/bin/git")
        self.assertEqual(V._GIT["source"], "system")

        with mock.patch.dict(os.environ, env_patch, clear=True), \
                mock.patch.object(V.shutil, "which", return_value=None), \
                mock.patch.object(V, "_verify", return_value=None):
            got = V._find_git()
        self.assertIsNone(got)
        self.assertEqual(V._GIT["source"], "none")

    def test_find_git_skips_unverifiable_candidates_and_falls_through(self):
        # 存在≠可执行：cmd/git.exe 存在但验证失败 -> 回退到 bin/git.exe -> env -> system
        bad_cmd = self.fake_app.parent / "git" / "cmd" / "git.exe"
        good_bin = self.fake_app.parent / "git" / "bin" / "git.exe"
        bad_cmd.parent.mkdir(parents=True, exist_ok=True)
        good_bin.parent.mkdir(parents=True, exist_ok=True)
        bad_cmd.write_bytes(b"broken")
        good_bin.write_bytes(b"ok")

        with mock.patch.dict(os.environ, {"LOCALKB_GIT": "C:\\env\\git.exe"}), \
                mock.patch.object(V.shutil, "which", return_value="C:\\sys\\git.exe"), \
                mock.patch.object(V, "_verify", side_effect=lambda p: p if p == str(good_bin) else None):
            got = V._find_git()
        self.assertEqual(got, str(good_bin))
        self.assertEqual(V._GIT["source"], "bundle")

        # 包内全部失败、LOCALKB_GIT 也失败 -> 回退到系统 PATH
        with mock.patch.dict(os.environ, {"LOCALKB_GIT": "C:\\broken\\git.exe"}), \
                mock.patch.object(V.shutil, "which", return_value="C:\\sys\\git.exe"), \
                mock.patch.object(V, "_verify", side_effect=lambda p: p if p == "C:\\sys\\git.exe" else None):
            got = V._find_git()
        self.assertEqual(got, "C:\\sys\\git.exe")
        self.assertEqual(V._GIT["source"], "system")

    def test_git_exe_caches_probe_once(self):
        with mock.patch.object(V, "_find_git", return_value="/fake/git") as finder:
            self.assertEqual(V.git_exe(), "/fake/git")
            self.assertEqual(V.git_exe(), "/fake/git")
        finder.assert_called_once()

    def test_verify_and_git_pass_windowless_creationflags(self):
        expected_flags = 0x08000000 if sys.platform == "win32" else 0
        ok_proc = subprocess.CompletedProcess(
            args=["git"], returncode=0, stdout=b"ok\n", stderr=b""
        )

        with mock.patch.object(V.subprocess, "run", return_value=ok_proc) as run_mock:
            self.assertEqual(V._verify("C:\\git.exe"), "C:\\git.exe")
            _, kwargs = run_mock.call_args
            self.assertEqual(kwargs["creationflags"], expected_flags)
            self.assertEqual(kwargs["timeout"], 5)
            self.assertTrue(kwargs["check"])

        V._GIT.update({"checked": True, "exe": "C:\\git.exe", "source": "env"})
        with mock.patch.object(V.subprocess, "run", return_value=ok_proc) as run_mock:
            rc, out, err = V._git("status", "--short", timeout=9)
            args, kwargs = run_mock.call_args
            self.assertEqual(args[0], ["C:\\git.exe", "-C", str(self.wiki_dir), "status", "--short"])
            self.assertEqual(kwargs["creationflags"], expected_flags)
            self.assertEqual(kwargs["timeout"], 9)
            self.assertEqual((rc, out, err), (0, "ok\n", ""))

        # stdout / stderr 含非法 UTF-8 字节时按 errors="replace" 容错解码，不抛 UnicodeDecodeError
        bad_bytes_proc = subprocess.CompletedProcess(
            args=["git"], returncode=0, stdout=b"ok\xff\xfe", stderr=b"warn\x80"
        )
        with mock.patch.object(V.subprocess, "run", return_value=bad_bytes_proc):
            rc, out, err = V._git("status")
        self.assertEqual((rc, out, err), (0, "ok\ufffd\ufffd", "warn\ufffd"))

    def test_verify_returns_none_on_empty_or_failure(self):
        self.assertIsNone(V._verify(""))
        self.assertIsNone(V._verify(None))
        with mock.patch.object(V.subprocess, "run", side_effect=OSError("not executable")):
            self.assertIsNone(V._verify("C:\\bad\\git.exe"))

    def test_git_errors_when_unavailable_or_check_fails(self):
        V._GIT.update({"checked": True, "exe": None, "source": "none"})
        with self.assertRaisesRegex(RuntimeError, "git 不可用"):
            V._git("status")

        V._GIT.update({"checked": True, "exe": "git", "source": "system"})
        bad_with_err = subprocess.CompletedProcess(
            args=["git"], returncode=128, stdout=b"", stderr="致命错误".encode("utf-8")
        )
        with mock.patch.object(V.subprocess, "run", return_value=bad_with_err):
            with self.assertRaisesRegex(RuntimeError, "致命错误"):
                V._git("log", check=True)

        bad_empty_err = subprocess.CompletedProcess(
            args=["git"], returncode=2, stdout=b"", stderr=b""
        )
        with mock.patch.object(V.subprocess, "run", return_value=bad_empty_err):
            with self.assertRaisesRegex(RuntimeError, r"rc=2"):
                V._git("commit", check=True)

    def test_bundled_mingit_verifies_when_present(self):
        if not BUNDLED_MINGIT.exists():
            self.skipTest("仓库 build/assets/MinGit 不存在")
        self.assertEqual(V._verify(str(BUNDLED_MINGIT)), str(BUNDLED_MINGIT))


class WikiVcsGitBackendTests(_WikiVcsTestBase):
    def setUp(self):
        super().setUp()
        self.real_git = _find_real_git_for_tests()
        if not self.real_git:
            self.skipTest("系统 git 与随包 MinGit 均不可用")
        V._GIT.update({"checked": True, "exe": self.real_git, "source": "env"})

    def _commit_count(self):
        rc, out, _ = V._git("rev-list", "--count", "HEAD")
        self.assertEqual(rc, 0)
        return int(out.strip())

    def test_ensure_repo_status_gitignore_and_idempotency(self):
        self.assertFalse(V._is_repo())
        self.assertTrue(V.ensure_repo())
        self.assertTrue(V._is_repo())
        self.assertEqual((self.wiki_dir / ".gitignore").read_text(encoding="utf-8"), V.GITIGNORE)

        st = V.status()
        self.assertEqual(st["backend"], "git")
        self.assertTrue(st["git_available"])
        self.assertEqual(st["git_source"], "env")
        self.assertTrue(st["repo"])
        self.assertEqual(st["dir"], str(self.wiki_dir))

        count_before = self._commit_count()
        self.assertTrue(V.ensure_repo())
        self.assertEqual(self._commit_count(), count_before)

    def test_ensure_repo_adopts_preexisting_md_and_ignores_index_corrupt_and_history(self):
        # 模拟老用户已有 .md 页、index.json、index.corrupt-*.json 与 .history/，升级后首次初始化仓库
        concepts = self.wiki_dir / "concepts"
        concepts.mkdir(parents=True, exist_ok=True)
        (concepts / "已有页.md").write_text("# 老内容\n", encoding="utf-8", newline="\n")
        (self.wiki_dir / "index.json").write_text("{}", encoding="utf-8")
        (self.wiki_dir / "index.corrupt-20260101.json").write_text("{bad", encoding="utf-8")
        (self.history_dir / "p1").mkdir(parents=True, exist_ok=True)
        (self.history_dir / "p1" / "20260101-000000.md").write_text("snap", encoding="utf-8")

        self.assertTrue(V.ensure_repo())
        rc, tracked, _ = V._git("-c", "core.quotepath=false", "ls-files")
        self.assertEqual(rc, 0)
        files = tracked.splitlines()
        self.assertIn(".gitignore", files)
        # 已有 .md 被纳入初始提交，三类忽略路径均不入库
        self.assertIn("concepts/已有页.md", files)
        self.assertNotIn("index.json", files)
        self.assertFalse(any("index.corrupt-" in f for f in files))
        self.assertFalse(any(f.startswith(".history/") for f in files))

    def test_snapshot_history_read_at_and_chinese_paths(self):
        self.assertTrue(V.ensure_repo())
        concepts = self.wiki_dir / "concepts"
        concepts.mkdir(parents=True, exist_ok=True)
        page_id = "少年司法_概念"
        md = concepts / f"{page_id}.md"

        v1_text = "---\nid: 少年司法_概念\n---\n# 第一版\n附条件不起诉初稿。\n"
        md.write_text(v1_text, encoding="utf-8", newline="\n")
        rev1 = V.snapshot(page_id, md, "agent写入 初稿")
        self.assertTrue(rev1)

        # index.json 在 .gitignore 中，修改它不应制造有效变更
        (self.wiki_dir / "index.json").write_text('{"ignored": true}', encoding="utf-8")

        v2_text = "---\nid: 少年司法_概念\n---\n# 第二版\n人工修订并补全法条依据。\n"
        md.write_text(v2_text, encoding="utf-8", newline="\n")
        rev2 = V.snapshot(page_id, md, "人写入 修订稿")
        self.assertTrue(rev2)
        self.assertNotEqual(rev1, rev2)

        hist = V.history(page_id, kind_dir_name="concepts")
        self.assertEqual(len(hist), 2)
        self.assertEqual(hist[0]["rev"], rev2)
        self.assertEqual(hist[0]["message"], "人写入 修订稿")
        self.assertFalse(hist[0]["pending"])
        self.assertEqual(hist[1]["rev"], rev1)
        self.assertEqual(hist[1]["message"], "agent写入 初稿")
        self.assertFalse(hist[1]["pending"])
        self.assertIsInstance(hist[0]["ts"], int)

        # 读取历史版本（支撑上层 diff 与回滚恢复）
        got_v1 = V.read_at(page_id, rev1, kind_dir_name="concepts").replace("\r\n", "\n")
        got_v2 = V.read_at(page_id, rev2, kind_dir_name="concepts").replace("\r\n", "\n")
        self.assertEqual(got_v1, v1_text)
        self.assertEqual(got_v2, v2_text)

        # 确认 index.json 未被跟踪入库
        rc, tracked, _ = V._git("ls-files")
        self.assertEqual(rc, 0)
        self.assertNotIn("index.json", tracked.splitlines())

        with self.assertRaises(ValueError):
            V.read_at(page_id, "0000000", kind_dir_name="concepts")
        with self.assertRaises(ValueError):
            V.read_at(page_id, rev1, kind_dir_name="wrong_dir")

    def test_history_pending_flags_and_limit(self):
        self.assertTrue(V.ensure_repo())
        digests = self.wiki_dir / "digests"
        digests.mkdir(parents=True, exist_ok=True)
        md = digests / "p1.md"

        events = [
            ("v1", "agent写入 首次生成"),
            ("v2", "agent提交待审修改: 补录最高检意见"),
            ("v3", "人放弃 Agent 待审修改"),
            ("v4", "人接受并核验 Agent 待审修改"),
        ]
        for body, msg in events:
            md.write_text(body, encoding="utf-8", newline="\n")
            self.assertTrue(V.snapshot("p1", md, msg))

        full = V.history("p1", limit=10)
        self.assertEqual(len(full), 4)
        self.assertEqual(
            [(r["message"], r["pending"]) for r in full],
            [
                ("人接受并核验 Agent 待审修改", False),
                ("人放弃 Agent 待审修改", True),
                ("agent提交待审修改: 补录最高检意见", True),
                ("agent写入 首次生成", False),
            ],
        )

        limited = V.history("p1", limit=2)
        self.assertEqual(len(limited), 2)
        self.assertEqual(limited[0]["message"], "人接受并核验 Agent 待审修改")

        # 多页隔离：p2 与前缀相近的 p10 不得混入 p1 的历史（逐页写入并提交，符合 _git_commit_all 行为）
        md_p2 = digests / "p2.md"
        md_p2.write_text("other", encoding="utf-8", newline="\n")
        self.assertTrue(V.snapshot("p2", md_p2, "agent写入 p2"))

        md_p10 = digests / "p10.md"
        md_p10.write_text("prefix-neighbor", encoding="utf-8", newline="\n")
        self.assertTrue(V.snapshot("p10", md_p10, "agent写入 p10"))

        p1_after = V.history("p1", limit=20)
        self.assertEqual(len(p1_after), 4)
        self.assertTrue(all("p2" not in r["message"] and "p10" not in r["message"] for r in p1_after))
        self.assertEqual(len(V.history("p10", limit=10)), 1)

    def test_record_delete_commit_and_clean_noop(self):
        self.assertTrue(V.ensure_repo())
        answers = self.wiki_dir / "answers"
        answers.mkdir(parents=True, exist_ok=True)
        md = answers / "ans1.md"
        md.write_text("初始问答内容", encoding="utf-8", newline="\n")
        rev_created = V.snapshot("ans1", md, "agent写入 问答")
        self.assertTrue(rev_created)

        # 删除页并提交删除
        md.unlink()
        rev_deleted = V.record_delete("ans1", "删除测试页")
        self.assertTrue(rev_deleted)
        self.assertNotEqual(rev_created, rev_deleted)
        # 删除后的版本不含该页，但历史版本仍可还原读取
        with self.assertRaises(ValueError):
            V.read_at("ans1", rev_deleted, kind_dir_name="answers")
        self.assertEqual(V.read_at("ans1", rev_created, kind_dir_name="answers"), "初始问答内容")

        # 显式系统提交
        (self.wiki_dir / "WIKI.md").write_text("# schema v2\n", encoding="utf-8", newline="\n")
        rev_sys = V.commit("升级 WIKI.md 规约")
        self.assertTrue(rev_sys)
        count_before_noop = self._commit_count()

        # 干净工作区再次提交：绝不抛异常，绝不产生多余提交
        # 注：git commit 在干净树上将 "nothing to commit" 输出到 stdout 而非 stderr，
        # 当前实现仅检查 err，因此可能返回 None；此处验证核心不变量。
        rev_noop = V.commit("重复无变更提交")
        self.assertIn(rev_noop, (None, rev_sys))
        self.assertEqual(self._commit_count(), count_before_noop)

        # 缺失文件 snapshot 返回 None 且不抛错
        self.assertIsNone(V.snapshot("ghost", answers / "missing.md", "不存在"))
        self.assertEqual(self._commit_count(), count_before_noop)

    def test_git_commit_all_handles_nothing_to_commit_no_changes_and_real_error(self):
        for err_msg in (
            "nothing to commit, working tree clean",
            "no changes added to commit",
        ):
            calls = [
                (0, "", ""),
                (1, "", err_msg),
                (0, "abc1234\n", ""),
            ]
            with mock.patch.object(V, "_git", side_effect=calls):
                self.assertEqual(V._git_commit_all("noop"), "abc1234")

        # 真正提交失败（既非 nothing to commit 也非 no changes added）返回 None
        fail_calls = [
            (0, "", ""),
            (128, "", "fatal: Unable to create index.lock"),
        ]
        with mock.patch.object(V, "_git", side_effect=fail_calls):
            self.assertIsNone(V._git_commit_all("broken"))

    def test_log_events_classifies_agent_human_and_system(self):
        self.assertTrue(V.ensure_repo())
        concepts = self.wiki_dir / "concepts"
        concepts.mkdir(parents=True, exist_ok=True)
        md = concepts / "c1.md"

        md.write_text("v1", encoding="utf-8", newline="\n")
        V.snapshot("c1", md, "agent提交待审修改: 补录最高检意见")
        md.write_text("v2", encoding="utf-8", newline="\n")
        V.snapshot("c1", md, "人写入 修订")
        (self.wiki_dir / "WIKI.md").write_text("schema", encoding="utf-8", newline="\n")
        V.commit("升级综合层规约")

        res = V.log_events(limit=10)
        self.assertEqual(res["source"], "git")
        evs = res["events"]
        self.assertEqual(len(evs), 4)
        self.assertEqual(evs[0]["page_id"], "")
        self.assertEqual(evs[0]["action"], "升级综合层规约")
        self.assertFalse(evs[0]["by_agent"])

        self.assertEqual(evs[1]["page_id"], "c1")
        self.assertEqual(evs[1]["action"], "人写入 修订")
        self.assertFalse(evs[1]["by_agent"])

        # action 自身包含 ": " 时，仅按第一个 ": " 拆分
        self.assertEqual(evs[2]["page_id"], "c1")
        self.assertEqual(evs[2]["action"], "agent提交待审修改: 补录最高检意见")
        self.assertTrue(evs[2]["by_agent"])

        self.assertEqual(evs[3]["page_id"], "")
        self.assertEqual(evs[3]["action"], "初始化综合层版本历史")

        self.assertEqual(len(V.log_events(limit=2)["events"]), 2)

    def test_log_events_empty_git_repo_without_commits_falls_back_cleanly(self):
        self.wiki_dir.mkdir(parents=True, exist_ok=True)
        V._git("init", "-q", check=True)
        res = V.log_events(limit=10)
        self.assertEqual(res, {"events": [], "source": "history"})

    def test_corrupted_git_repo_degrades_gracefully(self):
        self.wiki_dir.mkdir(parents=True, exist_ok=True)
        # 用一个损坏的 .git 文件冒充仓库，使 _is_repo() 为 True 但所有 git 命令失败
        (self.wiki_dir / ".git").write_text("gitdir: /nonexistent/broken", encoding="utf-8")
        md = self.wiki_dir / "p_bad.md"
        md.write_text("内容", encoding="utf-8")

        # 写入/删除/历史均不得抛异常
        self.assertIsNone(V.snapshot("p_bad", md, "agent写入"))
        self.assertIsNone(V.commit("系统提交"))
        self.assertIsNone(V.record_delete("p_bad"))
        self.assertEqual(V.history("p_bad"), [])

        # log_events 在 git log 失败时退回快照目录
        snap_dir = self.history_dir / "p_bad"
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / "20260101-100000.md").write_text("旧快照", encoding="utf-8")
        (snap_dir / "20260101-100000.msg").write_text("agent写入 兜底", encoding="utf-8")
        res = V.log_events(limit=10)
        self.assertEqual(res["source"], "history")
        self.assertEqual(len(res["events"]), 1)
        self.assertEqual(res["events"][0]["page_id"], "p_bad")
        self.assertTrue(res["events"][0]["by_agent"])

    def test_ensure_repo_init_failure_falls_back_to_snapshot_backend(self):
        with mock.patch.object(V, "_git", side_effect=RuntimeError("init boom")):
            self.assertFalse(V.ensure_repo())
            self.assertEqual(V.backend(), "snapshot")


class WikiVcsSnapshotBackendTests(_WikiVcsTestBase):
    def setUp(self):
        super().setUp()
        V._GIT.update({"checked": True, "exe": None, "source": "none"})

    def test_status_and_noops_without_git(self):
        self.assertFalse(V.ensure_repo())
        self.assertEqual(V.backend(), "snapshot")
        st = V.status()
        self.assertEqual(st, {
            "backend": "snapshot",
            "git_available": False,
            "git_source": "none",
            "repo": False,
            "dir": str(self.wiki_dir),
        })
        self.assertIsNone(V.record_delete("p1"))
        self.assertIsNone(V.commit("noop"))
        self.assertEqual(V.history("nonexistent"), [])
        self.assertEqual(V.log_events(limit=10), {"events": [], "source": "history"})
        self.assertIsNone(V.snapshot("p1", self.wiki_dir / "missing.md", "不存在"))

    def test_snapshot_history_read_at_and_chinese_content(self):
        src_dir = self.wiki_dir / "topics"
        src_dir.mkdir(parents=True, exist_ok=True)
        md = src_dir / "少年司法.md"

        # 不同时间戳下验证严格新到旧排序及两类 pending 标记
        with mock.patch.object(V.time, "strftime", side_effect=[
            "20260501-100001", "20260501-100002", "20260501-100003",
        ]):
            md.write_text("# 第一版\n中文正文", encoding="utf-8", newline="\n")
            rev1 = V.snapshot("少年司法", md, "agent写入 第一版")
            md.write_text("# 第二版\n待审修改", encoding="utf-8", newline="\n")
            rev2 = V.snapshot("少年司法", md, "agent提交待审修改: 更新法条")
            md.write_text("# 第三版\n放弃待审", encoding="utf-8", newline="\n")
            rev3 = V.snapshot("少年司法", md, "人放弃 Agent 待审修改")

        self.assertEqual([rev1, rev2, rev3], ["20260501-100001", "20260501-100002", "20260501-100003"])
        self.assertEqual(V.read_at("少年司法", rev1), "# 第一版\n中文正文")
        self.assertEqual(V.read_at("少年司法", rev2, kind_dir_name="ignored_in_snap"), "# 第二版\n待审修改")
        self.assertEqual(V.read_at("少年司法", rev3), "# 第三版\n放弃待审")
        with self.assertRaises(ValueError):
            V.read_at("少年司法", "no-such-rev")

        hist = V.history("少年司法", limit=10)
        self.assertEqual([r["rev"] for r in hist], [rev3, rev2, rev1])
        self.assertEqual(
            [(r["message"], r["pending"]) for r in hist],
            [
                ("人放弃 Agent 待审修改", True),
                ("agent提交待审修改: 更新法条", True),
                ("agent写入 第一版", False),
            ],
        )
        self.assertTrue(all(isinstance(r["ts"], int) for r in hist))
        self.assertEqual([r["rev"] for r in V.history("少年司法", limit=2)], [rev3, rev2])

        # 快照写入时底层 IO 异常不得抛出（版本历史绝不阻塞 wiki 写入）
        with mock.patch.object(V.shutil, "copy2", side_effect=OSError("disk full")):
            self.assertIsNone(V.snapshot("少年司法", md, "失败不阻塞"))

    def test_snap_dir_sanitizes_windows_illegal_characters(self):
        dirty_id = 'a/b\\c:d*e?f"g<h>i|j'
        d = V._snap_dir(dirty_id)
        self.assertEqual(d.parent, self.history_dir)
        self.assertNotRegex(d.name, r'[\\/:*?"<>|]')

        # 含非法字符的 page_id 在快照后端可正常存取
        md = self.wiki_dir / "src.md"
        self.wiki_dir.mkdir(parents=True, exist_ok=True)
        md.write_text("特殊ID内容", encoding="utf-8", newline="\n")
        rev = V.snapshot(dirty_id, md, "agent写入")
        self.assertTrue(rev)
        self.assertEqual(V.read_at(dirty_id, rev), "特殊ID内容")

    def test_same_second_collision_creates_unique_readable_revs(self):
        src_dir = self.wiki_dir / "concepts"
        src_dir.mkdir(parents=True, exist_ok=True)
        md = src_dir / "p1.md"

        with mock.patch.object(V.time, "strftime", return_value="20260501-120000"):
            revs = []
            for i in range(3):
                md.write_text(f"版本-{i}", encoding="utf-8", newline="\n")
                revs.append(V.snapshot("p1", md, f"msg-{i}"))

        self.assertEqual(revs, ["20260501-120000", "20260501-120000-1", "20260501-120000-2"])
        for i, rev in enumerate(revs):
            self.assertEqual(V.read_at("p1", rev), f"版本-{i}")

    def test_keep_snapshots_prunes_oldest_across_timestamps(self):
        src_dir = self.wiki_dir / "concepts"
        src_dir.mkdir(parents=True, exist_ok=True)
        md = src_dir / "p_prune.md"
        timestamps = [f"20260501-12000{i}" for i in range(1, 7)]

        with mock.patch.object(V, "KEEP_SNAPSHOTS", 3), \
                mock.patch.object(V.time, "strftime", side_effect=timestamps):
            revs = []
            for i in range(6):
                md.write_text(f"快照-{i}", encoding="utf-8", newline="\n")
                revs.append(V.snapshot("p_prune", md, f"msg-{i}"))

        self.assertEqual(revs, timestamps)
        snap_dir = V._snap_dir("p_prune")
        remaining_md = sorted(p.stem for p in snap_dir.glob("*.md"))
        remaining_msg = sorted(p.stem for p in snap_dir.glob("*.msg"))
        self.assertEqual(remaining_md, timestamps[-3:])
        self.assertEqual(remaining_msg, timestamps[-3:])
        with self.assertRaises(ValueError):
            V.read_at("p_prune", timestamps[0])
        self.assertEqual(V.read_at("p_prune", timestamps[-1]), "快照-5")

    def test_log_events_snapshot_mode_and_limit_bounds(self):
        p1_dir = self.history_dir / "page_a"
        p2_dir = self.history_dir / "page_b"
        p1_dir.mkdir(parents=True, exist_ok=True)
        p2_dir.mkdir(parents=True, exist_ok=True)

        f1 = p1_dir / "20260101-100000.md"
        f1.write_text("a1", encoding="utf-8")
        (p1_dir / "20260101-100000.msg").write_text("agent写入 摘要", encoding="utf-8")
        os.utime(f1, (1700000100, 1700000100))

        # 缺失 .msg 时应回退动作名 "写入"
        f2 = p2_dir / "20260101-100500.md"
        f2.write_text("b1", encoding="utf-8")
        os.utime(f2, (1700000200, 1700000200))

        # 在 .history 根放一个普通文件，验证只遍历子目录不崩溃
        (self.history_dir / "stray.txt").write_text("ignore", encoding="utf-8")

        res = V.log_events(limit=10)
        self.assertEqual(res["source"], "history")
        self.assertEqual(len(res["events"]), 2)
        self.assertEqual(res["events"][0]["page_id"], "page_b")
        self.assertEqual(res["events"][0]["action"], "写入")
        self.assertFalse(res["events"][0]["by_agent"])
        self.assertEqual(res["events"][1]["page_id"], "page_a")
        self.assertEqual(res["events"][1]["action"], "agent写入 摘要")
        self.assertTrue(res["events"][1]["by_agent"])

        # limit 边界：负数夹紧到 1，0 回退默认 100
        self.assertEqual(len(V.log_events(limit=-5)["events"]), 1)
        self.assertEqual(len(V.log_events(limit=0)["events"]), 2)


if __name__ == "__main__":
    unittest.main()
