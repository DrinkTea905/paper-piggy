# -*- coding: utf-8 -*-
"""Wave 2 集成与安全加固回归测试。

覆盖：
1. mcp_server.ensure_up() 跨线程与跨进程互斥锁串行化（消除并发 WinError 10048 重复拉起）；
2. compact_project_memory 的 dst_space 存在性校验、目标空间记忆闸门、非学术与强隔离围栏；
3. POST /search 空查询 400、控制字符与孤立 UTF-16 代理字符清洗、超长查询截断；
4. GET /browser/jump 防跨站子资源 drive-by CSRF 拦截与正常导航/本地跳转放行；
5. 全局 Host 防 DNS 重绑定与写操作跨站 Origin/Sec-Fetch-Site 中间件；
6. POST /tools/docx_kit 对 orig_docx/tracked_docx 的 UNC 路径拦截、target 透传与 MCP schema；
7. /table/* 与 MCP table_* 多空间参数传播与隔离；
8. POST /maintenance/optimize_vectors 正常执行及 _BUILD_LOCK / BUILD / BACKUP 忙碌 409；
9. _lib_rev() 覆盖 spaces_core/registry.json、spaces/* 与 skills/ 变更；
10. wiki_store.reindex_missing_pages() 通过 index_wiki_pages_batch 批量入表；
11. update_catalogs.build_ssci 过滤空 level 与 check_guides 第 ⑪ 项校验。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import lancedb
from fastapi.testclient import TestClient

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agent_ws as AW  # noqa: E402
import check_guides as CG  # noqa: E402
import config as C  # noqa: E402
import dedicated_browser as DB  # noqa: E402
import docx_kit as DK  # noqa: E402
import maintenance as MT  # noqa: E402
import mcp_server as MCP  # noqa: E402
import retriever as R  # noqa: E402
import server  # noqa: E402
import space_store as SS  # noqa: E402
import wiki_store as W  # noqa: E402
from journal_grading import update_catalogs as UC  # noqa: E402


class _TestClientBridge:
    def __init__(self, client: TestClient):
        self.client = client

    def _rel(self, url: str) -> str:
        if url.startswith(MCP.URL):
            return url[len(MCP.URL):] or "/"
        return url

    def get(self, url, params=None, timeout=None, **kwargs):
        return self.client.get(self._rel(url), params=params)

    def post(self, url, json=None, params=None, timeout=None, **kwargs):
        return self.client.post(self._rel(url), json=json, params=params)

    def delete(self, url, params=None, timeout=None, **kwargs):
        return self.client.delete(self._rel(url), params=params)


def _make_isolated_home(tc: unittest.TestCase) -> tuple[Path, Path]:
    td = tempfile.TemporaryDirectory(prefix="pp_wave2_")
    tc.addCleanup(td.cleanup)
    home = Path(td.name)
    data = home / "data"
    state = data / "state"
    logs = data / "logs"
    wiki = data / "wiki"
    for d in (data, state, logs, wiki):
        d.mkdir(parents=True, exist_ok=True)
    for attr, val in (
        ("DATA", data),
        ("STATE", state),
        ("LOGS", logs),
        ("WIKI_DIR", wiki),
        ("WIKI_ANSWERS_DIR", wiki / "answers"),
        ("WIKI_CONCEPTS_DIR", wiki / "concepts"),
        ("WIKI_TOPICS_DIR", wiki / "topics"),
        ("WIKI_DIGEST_DIR", wiki / "digests"),
        ("WIKI_OUTLINE_DIR", wiki / "outlines"),
        ("WIKI_ENTITY_DIR", wiki / "entities"),
        ("WIKI_OVERVIEW_DIR", wiki / "overviews"),
        ("WIKI_INDEX", wiki / "index.json"),
        ("WIKI_SCHEMA_MD", wiki / "WIKI.md"),
        ("WIKI_HISTORY_DIR", wiki / ".history"),
        ("PAPERS_JSONL", data / "papers.jsonl"),
        ("LANCEDB_DIR", data / "lancedb"),
    ):
        p = mock.patch.object(C, attr, val)
        p.start()
        tc.addCleanup(p.stop)
    p_aw = mock.patch.object(AW, "base_dir", return_value=home)
    p_aw.start()
    tc.addCleanup(p_aw.stop)
    AW.ensure_scaffold()
    return home, data


def _run_mcp_rpc(requests, *, bridge=None):
    stdin = io.StringIO("\n".join(json.dumps(x, ensure_ascii=False) for x in requests) + "\n")
    stdout = io.StringIO()
    MCP._SESSION["active_space"] = "default"
    MCP._SESSION["read_spaces"] = set()
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(mock.patch.object(sys, "stdin", stdin))
        stack.enter_context(mock.patch.object(sys, "stdout", stdout))
        stack.enter_context(mock.patch.object(MCP, "_watch_parent", return_value=None))
        if bridge is not None:
            stack.enter_context(mock.patch.object(MCP, "ensure_up", return_value=True))
            stack.enter_context(mock.patch.object(MCP, "_HTTP", bridge))
        MCP.main()
    finally:
        stack.close()
        MCP._SESSION["active_space"] = "default"
        MCP._SESSION["read_spaces"] = set()
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]


class EnsureUpConcurrencyTests(unittest.TestCase):
    def test_concurrent_threads_spawn_server_only_once(self):
        with tempfile.TemporaryDirectory(prefix="pp_ensureup_") as td:
            data_dir = Path(td) / "data"
            logs_dir = data_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            is_up = threading.Event()
            popen_calls = []
            popen_lock = threading.Lock()
            barrier = threading.Barrier(6)

            def fake_health():
                return {"ready": True, "app": "paperpiggy"} if is_up.is_set() else None

            def fake_popen(*args, **kwargs):
                with popen_lock:
                    popen_calls.append((args, kwargs))
                threading.Timer(0.12, is_up.set).start()
                return mock.MagicMock()

            results = []
            errors = []

            def worker():
                try:
                    barrier.wait(timeout=5)
                    results.append(MCP.ensure_up(wait=5))
                except Exception as exc:
                    errors.append(exc)

            with mock.patch.object(MCP.C, "DATA", data_dir), \
                    mock.patch.object(MCP.C, "LOGS", logs_dir), \
                    mock.patch.object(MCP, "health", side_effect=fake_health), \
                    mock.patch.object(MCP, "_server_log", return_value=subprocess.DEVNULL), \
                    mock.patch.object(MCP.subprocess, "Popen", side_effect=fake_popen):
                threads = [threading.Thread(target=worker) for _ in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)

            self.assertEqual(errors, [])
            self.assertEqual(results, [True] * 6)
            self.assertEqual(len(popen_calls), 1, f"期望只 Popen 1 次，实际 {len(popen_calls)} 次")

    @unittest.skipUnless(sys.platform == "win32", "Windows Named Mutex 跨进程专项")
    def test_cross_process_named_mutex_blocks_duplicate_spawn(self):
        with tempfile.TemporaryDirectory(prefix="pp_ensureup_proc_") as td:
            data_dir = Path(td) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(MCP.C, "DATA", data_dir):
                mutex_name = MCP._ensure_up_mutex_name()

            ready_flag = Path(td) / "held.flag"
            done_flag = Path(td) / "released.flag"
            child_code = (
                "import ctypes, pathlib, time\n"
                "from ctypes import wintypes\n"
                "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
                "k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]\n"
                "k32.CreateMutexW.restype = wintypes.HANDLE\n"
                "k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]\n"
                "k32.WaitForSingleObject.restype = wintypes.DWORD\n"
                "k32.ReleaseMutex.argtypes = [wintypes.HANDLE]\n"
                "k32.CloseHandle.argtypes = [wintypes.HANDLE]\n"
                f"h = k32.CreateMutexW(None, False, {mutex_name!r})\n"
                "assert k32.WaitForSingleObject(h, 5000) in (0, 0x80)\n"
                f"pathlib.Path({str(ready_flag)!r}).write_text('held', encoding='utf-8')\n"
                "time.sleep(0.35)\n"
                f"pathlib.Path({str(done_flag)!r}).write_text('up', encoding='utf-8')\n"
                "k32.ReleaseMutex(h)\n"
                "k32.CloseHandle(h)\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=C.SUBPROC_NO_WINDOW,
            )
            try:
                t_wait = time.time()
                while not ready_flag.exists() and time.time() - t_wait < 5.0:
                    time.sleep(0.02)
                self.assertTrue(ready_flag.exists(), "子进程未能及时获取互斥锁")

                def fake_health():
                    # 子进程释放锁之前服务尚未就绪，释放前写 done_flag 模拟兄弟进程已拉起服务
                    return {"ready": True} if done_flag.exists() else None

                t0 = time.perf_counter()
                with mock.patch.object(MCP.C, "DATA", data_dir), \
                        mock.patch.object(MCP, "health", side_effect=fake_health), \
                        mock.patch.object(MCP.subprocess, "Popen") as popen:
                    ok = MCP.ensure_up(wait=5)
                elapsed = time.perf_counter() - t0
                self.assertTrue(ok)
                self.assertGreaterEqual(elapsed, 0.2, "父进程应等待子进程释放跨进程互斥锁")
                popen.assert_not_called()
            finally:
                proc.wait(timeout=5)


class CompactMemoryDstSpaceSecurityTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_home(self)
        SS.create_space("tech", "技术与工程", template="tech")
        SS.create_space("life", "个人生活", template="life")
        SS.create_space("collab", "强隔离课题", template="topic")
        AW.append_memory("core", "DEFAULT-ENTRY-TO-MOVE：一条待分流的技术经验。", space_id="default")
        AW.append_memory("core", "LIFE-ENTRY：一条生活账单笔记。", space_id="life")
        AW.append_memory("core", "COLLAB-ENTRY：一条强隔离课题记录。", space_id="collab")
        self.client = TestClient(server.app)
        self.bridge = _TestClientBridge(self.client)

    def test_agent_ws_rejects_nonexistent_dst_space(self):
        with self.assertRaises(ValueError):
            AW.compact_memory_entries(
                source="core",
                target="core",
                entry_snippets=["DEFAULT-ENTRY-TO-MOVE"],
                src_space="default",
                dst_space="ghost_space",
            )

    def test_mcp_enforces_dst_space_existence_read_gate_and_fences(self):
        # 1) 不存在的 dst_space -> 被拦截
        resps_ghost = _run_mcp_rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "default"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "compact_project_memory", "arguments": {
                 "source": "core", "target": "core",
                 "entry_snippets": ["DEFAULT-ENTRY-TO-MOVE"],
                 "space": "default", "dst_space": "nonexistent_sp",
             }}},
        ], bridge=self.bridge)
        self.assertTrue(resps_ghost[1]["result"]["isError"])
        self.assertIn("不存在", resps_ghost[1]["result"]["content"][0]["text"])

        # 2) 未读目标空间 tech 的项目记忆 -> 记忆闸门拦截
        resps_unread = _run_mcp_rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "default"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "compact_project_memory", "arguments": {
                 "source": "core", "target": "core",
                 "entry_snippets": ["DEFAULT-ENTRY-TO-MOVE"],
                 "space": "default", "dst_space": "tech",
             }}},
        ], bridge=self.bridge)
        self.assertTrue(resps_unread[1]["result"]["isError"])
        self.assertIn("尚未读取", resps_unread[1]["result"]["content"][0]["text"])
        self.assertIn("tech", resps_unread[1]["result"]["content"][0]["text"])

        # 3) 非学术空间 life 即使读过 default 记忆，也严禁向 default 写入
        resps_life_to_default = _run_mcp_rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "default"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "life"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "compact_project_memory", "arguments": {
                 "source": "core", "target": "core",
                 "entry_snippets": ["LIFE-ENTRY"],
                 "dst_space": "default",
             }}},
            # 试图伪造 space="default" 绕过同样被拦
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "compact_project_memory", "arguments": {
                 "source": "core", "target": "core",
                 "entry_snippets": ["DEFAULT-ENTRY-TO-MOVE"],
                 "space": "default", "dst_space": "default",
             }}},
        ], bridge=self.bridge)
        self.assertTrue(resps_life_to_default[2]["result"]["isError"])
        self.assertIn("安全围栏拦截", resps_life_to_default[2]["result"]["content"][0]["text"])
        self.assertTrue(resps_life_to_default[3]["result"]["isError"])
        self.assertIn("安全围栏拦截", resps_life_to_default[3]["result"]["content"][0]["text"])

        # 4) 强隔离空间 collab 不能写入 default/life，其他空间也不能跨空间写入 collab；
        #    但 collab 内部同空间 core -> log 搬迁正常放行
        resps_strict = _run_mcp_rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "life"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "collab"}}},
            # active=collab -> dst=life 被拦
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "compact_project_memory", "arguments": {
                 "source": "core", "target": "core",
                 "entry_snippets": ["COLLAB-ENTRY"],
                 "dst_space": "life",
             }}},
            # active=collab 内部 core -> log 放行
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "compact_project_memory", "arguments": {
                 "source": "core", "target": "log",
                 "entry_snippets": ["COLLAB-ENTRY"],
                 "dry_run": True,
             }}},
            # 切回 life -> dst=collab（强隔离目标）被拦
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "life"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "compact_project_memory", "arguments": {
                 "source": "core", "target": "core",
                 "entry_snippets": ["LIFE-ENTRY"],
                 "dst_space": "collab",
             }}},
        ], bridge=self.bridge)
        self.assertTrue(resps_strict[2]["result"]["isError"])
        self.assertIn("强隔离", resps_strict[2]["result"]["content"][0]["text"])
        self.assertFalse(resps_strict[3]["result"].get("isError"))
        self.assertTrue(json.loads(resps_strict[3]["result"]["content"][0]["text"])["ok"])
        self.assertTrue(resps_strict[5]["result"]["isError"])
        self.assertIn("强隔离", resps_strict[5]["result"]["content"][0]["text"])

        # 5) 合法路径：default 读过 tech 和 default（active=default）后，可搬迁到非强隔离 tech
        resps_ok = _run_mcp_rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "tech"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "read_project_memory", "arguments": {"space": "default"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "compact_project_memory", "arguments": {
                 "source": "core", "target": "core",
                 "entry_snippets": ["DEFAULT-ENTRY-TO-MOVE"],
                 "space": "default", "dst_space": "tech",
                 "dry_run": True,
             }}},
        ], bridge=self.bridge)
        self.assertFalse(resps_ok[2]["result"].get("isError"))
        body = json.loads(resps_ok[2]["result"]["content"][0]["text"])
        self.assertTrue(body["ok"])
        self.assertEqual(body["src_space"], "default")
        self.assertEqual(body["dst_space"], "tech")


class ServerSecurityAndSearchTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server.app)

    def test_global_host_and_origin_middleware(self):
        # 1) 非本机 Host 无论 GET/POST 均 403
        for bad_host in ("evil.com:8770", "127.0.0.1.evil.com", "127.0.0.1@evil.com", "192.168.1.5:8770", ""):
            with self.subTest(bad_host=bad_host):
                r = self.client.get("/health", headers={"host": bad_host})
                self.assertEqual(r.status_code, 403)
                r_post = self.client.post("/search", json={"query": "少年司法"}, headers={"host": bad_host})
                self.assertEqual(r_post.status_code, 403)

        # 2) 本机 Host 正常放行
        for good_host in ("127.0.0.1:8770", "localhost:8770", "[::1]:8770", "testserver"):
            with self.subTest(good_host=good_host):
                r = self.client.get("/health", headers={"host": good_host})
                self.assertEqual(r.status_code, 200)

        # 3) 写操作跨站 Origin / null Origin / Sec-Fetch-Site: cross-site -> 403
        for bad_headers in (
            {"origin": "https://evil.example"},
            {"origin": "http://127.0.0.1.evil.example:8770"},
            {"origin": "null"},
            {"sec-fetch-site": "cross-site"},
        ):
            with self.subTest(bad_headers=bad_headers):
                r = self.client.post("/search", json={"query": "少年司法"}, headers=bad_headers)
                self.assertEqual(r.status_code, 403)
                r_patch = self.client.patch("/spaces/default", json={"name": "hack"}, headers=bad_headers)
                self.assertEqual(r_patch.status_code, 403)

        # 4) 回环 Origin 与无 Origin 均不被中间件拦截（空查询应走到 /search 的 400 而非 403）
        for ok_headers in (
            {},
            {"origin": "http://127.0.0.1:8770"},
            {"origin": "http://localhost:8770"},
            {"origin": "http://[::1]:8770"},
            {"origin": "http://testserver"},
        ):
            with self.subTest(ok_headers=ok_headers):
                r = self.client.post("/search", json={"query": "   "}, headers=ok_headers)
                self.assertEqual(r.status_code, 400)

    def test_search_sanitizes_empty_control_chars_surrogates_and_oversize(self):
        with mock.patch.dict(R.STATE, {"ready": True, "mode": "light"}), \
                mock.patch.object(R, "search", return_value=[]) as mock_search:
            # 空串、纯空白、纯控制字符均返回 400 且绝不调用 R.search
            for bad_q in ("", "   \t\n ", "\x00\x01\x07\x0b\x0c\x1f\x7f"):
                with self.subTest(bad_q=repr(bad_q)):
                    r = self.client.post("/search", json={"query": bad_q})
                    self.assertEqual(r.status_code, 400)
                    self.assertEqual(r.json()["detail"], "检索词不能为空")
            # 孤立 UTF-16 代理字符：既直接测清洗函数，也测 HTTP 原始 JSON 字节入口
            self.assertEqual(server._sanitize_search_query("\ud800\udfff"), "")
            self.assertEqual(server._sanitize_search_query("  少年\x00司法\x0b核准\ud800追诉\x7f  "), "少年司法核准追诉")
            r_surr = self.client.post(
                "/search",
                content=b'{"query": "\\ud800"}',
                headers={"content-type": "application/json"},
            )
            self.assertEqual(r_surr.status_code, 400)
            mock_search.assert_not_called()

            # 夹带控制字符会被剥离
            r_clean = self.client.post("/search", json={"query": "  少年\x00司法\x0b核准追诉\x7f  "})
            self.assertEqual(r_clean.status_code, 200)
            self.assertEqual(r_clean.json()["query"], "少年司法核准追诉")
            self.assertEqual(mock_search.call_args[0][0], "少年司法核准追诉")

            # 超长查询被温和截断至 2000 字符
            r_long = self.client.post("/search", json={"query": "法" * 3500})
            self.assertEqual(r_long.status_code, 200)
            self.assertEqual(len(r_long.json()["query"]), 2000)
            self.assertEqual(len(mock_search.call_args[0][0]), 2000)

    def test_browser_jump_blocks_subresource_csrf_and_allows_navigation(self):
        with mock.patch.object(DB, "open_url", return_value={
            "ok": True, "url": "https://example.com", "activated": True, "reused": False, "pid": 1,
        }) as mock_open:
            blocked_cases = [
                {"sec-fetch-dest": "image"},
                {"sec-fetch-dest": "script"},
                {"sec-fetch-dest": "empty"},
                {"sec-fetch-dest": "iframe", "sec-fetch-mode": "navigate", "sec-fetch-site": "cross-site"},
                {"sec-fetch-mode": "no-cors"},
                {"sec-fetch-site": "cross-site", "sec-fetch-mode": "cors"},
                {"sec-fetch-site": "cross-site"},
            ]
            for hdrs in blocked_cases:
                with self.subTest(blocked=hdrs):
                    r_json = self.client.get("/browser/jump", params={"url": "https://example.com", "json": 1}, headers=hdrs)
                    self.assertEqual(r_json.status_code, 403)
                    r_html = self.client.get("/browser/jump", params={"url": "https://example.com"}, headers=hdrs)
                    self.assertEqual(r_html.status_code, 403)
            mock_open.assert_not_called()

            allowed_cases = [
                {},
                {"sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"},
                {"sec-fetch-site": "none", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"},
            ]
            for hdrs in allowed_cases:
                with self.subTest(allowed=hdrs):
                    r = self.client.get("/browser/jump", params={"url": "https://example.com", "json": 1}, headers=hdrs)
                    self.assertEqual(r.status_code, 200)
                    self.assertTrue(r.json()["ok"])
            self.assertEqual(mock_open.call_count, len(allowed_cases))

    def test_docx_kit_rejects_unc_in_orig_and_tracked_and_forwards_target(self):
        with mock.patch.object(DK, "verify_track_changes_original") as mock_verify:
            for payload in (
                {"action": "verify_track_changes", "orig_docx": r"\\evil\share\a.docx", "tracked_docx": r"C:\ok\b.docx"},
                {"action": "verify_track_changes", "orig_docx": r"C:\ok\a.docx", "tracked_docx": "//evil/share/b.docx"},
            ):
                r = self.client.post("/tools/docx_kit", json=payload)
                self.assertEqual(r.status_code, 400)
                self.assertIn("UNC", r.json()["detail"])
            mock_verify.assert_not_called()

        with mock.patch.object(DK, "apply_track_changes", return_value={"ok": True, "applied": 1}) as mock_tc:
            r = self.client.post("/tools/docx_kit", json={
                "action": "track_changes",
                "src_docx": r"C:\ok\a.docx",
                "out_docx": r"C:\ok\b.docx",
                "replacements": [{"old": "甲", "new": "乙"}],
                "target": "footnotes",
            })
            self.assertEqual(r.status_code, 200)
            self.assertEqual(mock_tc.call_args.kwargs["target"], "footnotes")

        # 验证 MCP docx_toolkit schema 暴露 render_pdf（out_dir/pages/dpi）与 target
        tool = next(t for t in MCP.TOOLS if t["name"] == "docx_toolkit")
        MCP._validate_json_value({
            "action": "render_pdf", "pdf_path": r"C:\a.pdf", "out_dir": r"C:\out", "pages": [1, 2], "dpi": 180,
        }, tool["inputSchema"])
        MCP._validate_json_value({
            "action": "track_changes", "src_docx": r"C:\a.docx", "out_docx": r"C:\b.docx",
            "replacements": [{"old": "a", "new": "b"}], "target": "all",
        }, tool["inputSchema"])


class TableMultiSpaceAndLibRevTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_home(self)
        SS.create_space("tech", "技术与工程", template="tech")
        SS.create_space("life", "个人生活", template="life")
        self.client = TestClient(server.app)
        self.bridge = _TestClientBridge(self.client)

    def test_http_and_mcp_table_endpoints_propagate_space(self):
        # 1) HTTP /table/* 隔离写入 default 与 tech
        cols = [{"id": "k", "name": "项", "type": "text"}, {"id": "v", "name": "值", "type": "number"}]
        r_def = self.client.post("/table/create", json={
            "path": "研究表格/m.table.json", "title": "默认表", "columns": cols, "space": "default",
        })
        r_tech = self.client.post("/table/create", json={
            "path": "研究表格/m.table.json", "title": "技术表", "columns": cols, "space": "tech",
        })
        self.assertEqual(r_def.status_code, 200)
        self.assertEqual(r_tech.status_code, 200)
        Path(r_tech.json()["path"]).resolve().relative_to((self.home / "spaces" / "tech").resolve())

        r_up = self.client.post("/table/upsert", json={
            "path": "研究表格/m.table.json", "rows": [{"k": "qps", "v": 100}], "space": "tech",
        })
        self.assertEqual(r_up.status_code, 200)
        rid = r_up.json()["row_ids"][0]
        r_pat = self.client.post("/table/patch", json={
            "path": "研究表格/m.table.json", "patches": [{"row_id": rid, "cells": {"v": 250}}], "space": "tech",
        })
        self.assertEqual(r_pat.status_code, 200)

        q_tech = self.client.post("/table/query", json={"path": "研究表格/m.table.json", "space": "tech"}).json()
        q_def = self.client.post("/table/query", json={"path": "研究表格/m.table.json", "space": "default"}).json()
        self.assertEqual(q_tech["total_rows"], 1)
        self.assertEqual(q_tech["rows"][0]["cells"]["v"], 250)
        self.assertEqual(q_def["total_rows"], 0)

        exp = self.client.post("/table/export", json={
            "path": "研究表格/m.table.json", "format": "csv", "space": "tech",
        })
        self.assertEqual(exp.status_code, 200)
        Path(exp.json()["path"]).resolve().relative_to((self.home / "spaces" / "tech").resolve())

        # 2) MCP table_* 工具支持 space 参数并遵循活跃空间隔离
        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP, "_HTTP", self.bridge):
            MCP._SESSION["active_space"] = "life"
            try:
                out_c = MCP.do_tool("table_create", {
                    "path": "预算/b.table.json", "title": "生活账本", "columns": cols,
                })
                self.assertIn("新建", out_c)
                self.assertIn("spaces", out_c)
                out_q_life, sc_life = MCP.do_tool("table_query", {})
                self.assertEqual([t["title"] for t in sc_life["tables"]], ["生活账本"])
                out_q_tech, sc_tech = MCP.do_tool("table_query", {"space": "tech"})
                self.assertEqual([t["title"] for t in sc_tech["tables"]], ["技术表"])
            finally:
                MCP._SESSION["active_space"] = "default"

    def test_lib_rev_tracks_spaces_and_skills_updates(self):
        rev0 = server._lib_rev()["agent"]
        time.sleep(0.02)
        SS.create_space("fresh_sp", "新空间", template="blank")
        rev1 = server._lib_rev()["agent"]
        self.assertNotEqual(rev0, rev1)

        time.sleep(0.02)
        (AW.skills_dir("default") / "临时技能.md").write_text("# 技能\n", encoding="utf-8")
        rev2 = server._lib_rev()["agent"]
        self.assertNotEqual(rev1, rev2)


class OptimizeVectorsEndpointTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_home(self)
        self.client = TestClient(server.app)

    def test_optimize_vectors_success_and_409_when_busy(self):
        # 1) 真实空 LanceDB 目录（跳过）与有表目录正常返回 before/after 指标
        db = lancedb.connect(str(C.LANCEDB_DIR))
        db.create_table(C.TABLE_NAME, data=[{
            "chunk_id": "K1::0", "key": "K1", "page": 1, "heading": "",
            "text": "正文", "parent_text": "正文", "title": "标题",
            "author": "张三", "year": "2024", "journal": "法学研究",
            "doi": "", "langid": "zh", "vector": [1.0, 0.0, 0.0, 0.0],
            "journal_tier": "CLSCI", "row_type": "chunk", "itemtype": "journalArticle",
            "official_pages": "1-10", "has_pdf": True, "ingested_at": "2026-08-01 00:00:00",
        }])
        r_ok = self.client.post("/maintenance/optimize_vectors")
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        body = r_ok.json()
        self.assertTrue(body["ok"])
        self.assertIn("before", body)
        self.assertIn("after", body)
        self.assertEqual(set(body["indexes_after"]), {"chunk_id_idx", "key_idx"})

        # 2) _BUILD_LOCK 被占用 -> 立即返回 409（不死锁）
        locked = server._BUILD_LOCK.acquire(blocking=False)
        self.assertTrue(locked)
        try:
            r_lock = self.client.post("/maintenance/optimize_vectors")
            self.assertEqual(r_lock.status_code, 409)
            self.assertTrue(r_lock.json()["busy"])
        finally:
            server._BUILD_LOCK.release()

        # 3) BUILD["running"] == True -> 409
        with mock.patch.dict(server.BUILD, {"running": True, "stage": "deep"}):
            r_build = self.client.post("/maintenance/optimize_vectors")
            self.assertEqual(r_build.status_code, 409)
            self.assertTrue(r_build.json()["busy"])

        # 4) BACKUP["running"] == True -> 409
        with mock.patch.dict(server.BACKUP, {"running": True, "stage": "备份中", "started_at": 0.0}):
            r_bak = self.client.post("/maintenance/optimize_vectors")
            self.assertEqual(r_bak.status_code, 409)
            self.assertTrue(r_bak.json()["busy"])


class WikiBatchReindexAndCatalogGuardTests(unittest.TestCase):
    def test_reindex_missing_pages_batches_via_index_wiki_pages_batch(self):
        home, _data = _make_isolated_home(self)
        with mock.patch.object(W, "_snapshot"):
            W.ensure_scaffold()
            # 构造 3 个待回灌页、1 个已入表页、1 个降级页
            idx_pages = []
            for pid, title, gen in (
                ("concept-a", "概念甲", "agent"),
                ("concept-b", "概念乙", "deepseek"),
                ("concept-c", "概念丙", "agent"),
                ("concept-already", "已在表", "agent"),
                ("answer-degraded", "降级页", "no-key"),
            ):
                kind = "answer" if pid.startswith("answer-") else "concept"
                p = W.page_path(pid, kind)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"---\nid: {pid}\nkind: {kind}\ntitle: {title}\n---\n\n正文：{title}\n", encoding="utf-8")
                idx_pages.append({
                    "id": pid, "kind": kind, "title": title, "subject": title,
                    "sources": [], "generated_at": "2026-12-25T00:00:00",
                    "generated_by": gen, "stale": False, "by_agent": True, "links": [],
                })
            W._save_index({"pages": idx_pages, "by_source": {}})

            captured = []

            def fake_batch(items):
                captured.append(list(items))
                return len(items)

            with mock.patch.dict(R.M, {"tbl": object()}, clear=False), \
                    mock.patch.object(R, "existing_chunk_ids", return_value={"concept-already::wiki"}), \
                    mock.patch.object(R, "index_wiki_pages_batch", side_effect=fake_batch) as mock_batch, \
                    mock.patch.object(R, "index_wiki_page") as mock_single:
                n = W.reindex_missing_pages()

        self.assertEqual(n, 3)
        mock_batch.assert_called_once()
        mock_single.assert_not_called()
        batch_ids = [item[0] for item in captured[0]]
        self.assertEqual(set(batch_ids), {"concept-a", "concept-b", "concept-c"})

    def test_update_catalogs_omits_unranked_jcr_rows_and_check_guides_11_catches_bad_catalog(self):
        with tempfile.TemporaryDirectory(prefix="pp_cat_") as td:
            root = Path(td)
            csv_p = root / "jcr.csv"
            out_p = root / "ssci.json"
            csv_p.write_text(
                "Journal,Web of Science,ISSN,IF Quartile(LAW),IF Quartile(POL)\n"
                "Top Law Journal,SSCI,1111-1111,Q1,Q2\n"
                "Unranked New Journal,SSCI,2222-2222,N/A,\n"
                "Non SSCI Journal,SCIE,3333-3333,Q1,\n",
                encoding="utf-8",
            )
            cnt = UC.build_ssci(csv_p, out_p, commit="abc123", checked_at="2026-12-25")
            self.assertEqual(cnt, 1)
            data = json.loads(out_p.read_text(encoding="utf-8"))
            self.assertEqual(len(data["journals"]), 1)
            self.assertEqual(data["journals"][0]["name"], "Top Law Journal")
            self.assertEqual(data["journals"][0]["level"], "Q1")

            # 验证 check_guides 第 ⑪ 项能捕获空 level 与本机路径泄露
            fake_src = root / "src"
            fake_cats = fake_src / "journal_grading" / "catalogs"
            fake_cats.mkdir(parents=True)
            (root / "AGENTS.md").write_text("same\n", encoding="utf-8")
            (root / "CLAUDE.md").write_text("same\n", encoding="utf-8")
            (fake_cats / "bad.json").write_text(json.dumps({
                "_meta": {"source": r"D:\LocalKB\secret.csv"},
                "journals": [{"name": "Bad J", "level": ""}],
            }, ensure_ascii=False), encoding="utf-8")

            saved_failed = list(CG.FAILED)
            CG.FAILED.clear()
            buf = io.StringIO()
            try:
                with mock.patch.object(CG, "SRC", fake_src), contextlib.redirect_stdout(buf):
                    CG.check_catalogs_and_agents_sync()
                self.assertEqual(len(CG.FAILED), 1)
                self.assertIn("空 level", buf.getvalue())
                self.assertIn("本机路径泄露", buf.getvalue())
            finally:
                CG.FAILED[:] = saved_failed


if __name__ == "__main__":
    unittest.main()
