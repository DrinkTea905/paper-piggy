# -*- coding: utf-8 -*-
"""波次 2B（server.py + mcp_server.py 全量接线）综合单元测试。

全程使用临时目录与严格隔离（绝不访问正式安装目录 D:\\PaperPiggy 或 8770 生产端口）。
"""
from __future__ import annotations

import inspect
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agent_ws as AW  # noqa: E402
import config as C  # noqa: E402
import dedicated_browser as DB  # noqa: E402
import mcp_server as MCP  # noqa: E402
import page_map as PM  # noqa: E402
import sac as SAC  # noqa: E402
import server  # noqa: E402
import settings as S  # noqa: E402
import statute_store as SS  # noqa: E402
import wiki_store as W  # noqa: E402


def _make_minimal_pdf(text: str = "PaperPiggy Render Test Page 1") -> bytes:
    """生成最小合法单页 PDF 字节流（内置 Helvetica），供 pypdfium2 渲染验证。"""
    esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({esc}) Tj ET\n".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


class _TestClientBridge:
    """把 mcp_server._HTTP.get/post/delete 透明桥接到内存中的 FastAPI TestClient，零网络依赖。"""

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

    def put(self, url, json=None, params=None, timeout=None, **kwargs):
        return self.client.put(self._rel(url), json=json, params=params)


class _FakeResp:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code

    def json(self):
        return self._body


class HealthProxyAndSchemaValidationTests(unittest.TestCase):
    def test_http_session_bypasses_system_proxy_and_no_bare_requests_calls(self):
        self.assertIsInstance(MCP._HTTP, MCP.requests.Session)
        self.assertFalse(MCP._HTTP.trust_env)
        src = (SRC / "mcp_server.py").read_text(encoding="utf-8")
        bare_calls = re.findall(r"\brequests\.(?:get|post|put|delete|patch)\s*\(", src)
        self.assertEqual(bare_calls, [], f"仍存在裸 requests 调用：{bare_calls}")

    def test_health_exposes_data_dir_and_mcp_rejects_cross_instance_mismatch(self):
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            dir1 = Path(td1).resolve()
            dir2 = Path(td2).resolve()

            # 1) /health 返回当前进程的 data_dir
            with mock.patch.object(server.C, "DATA", dir1):
                h = server.health()
            self.assertEqual(h["app"], "paperpiggy")
            self.assertEqual(h["service"], "paperpiggy-local-api")
            self.assertEqual(Path(h["data_dir"]).resolve(), dir1)

            # 2) data_dir 一致时 MCP.health() 放行
            ok_resp = _FakeResp({
                "app": "paperpiggy",
                "service": "paperpiggy-local-api",
                "data_dir": str(dir1),
                "ready": True,
            })
            with mock.patch.object(MCP.C, "DATA", dir1), \
                    mock.patch.object(MCP._HTTP, "get", return_value=ok_resp):
                got = MCP.health()
                self.assertIsNotNone(got)
                self.assertEqual(MCP._LAST_HEALTH_ERROR, "")

            # 3) data_dir 不一致时 MCP.health() 拒绝误连，ensure_up() 立刻拦截且绝不 Popen 重复进程
            mismatch_resp = _FakeResp({
                "app": "paperpiggy",
                "service": "paperpiggy-local-api",
                "data_dir": str(dir2),
                "ready": True,
            })
            with mock.patch.object(MCP.C, "DATA", dir1), \
                    mock.patch.object(MCP._HTTP, "get", return_value=mismatch_resp), \
                    mock.patch.object(MCP.subprocess, "Popen") as popen:
                self.assertIsNone(MCP.health())
                self.assertIn("实例身份核验失败", MCP._LAST_HEALTH_ERROR)
                self.assertIn(str(dir2), MCP._LAST_HEALTH_ERROR)
                self.assertFalse(MCP.ensure_up(wait=1))
                popen.assert_not_called()
                st_text = MCP.do_tool("localkb_status", {})
                self.assertIn("mismatch", st_text)
                self.assertIn("实例身份核验失败", st_text)

    def test_validate_json_value_supports_union_types_for_add_statute_revision_dates(self):
        tool = next(t for t in MCP.TOOLS if t["name"] == "add_statute")
        valid_args = {
            "title": "中华人民共和国预防未成年人犯罪法",
            "issuing_authority": "全国人民代表大会常务委员会",
            "source_url": "https://www.npc.gov.cn/test.html",
            "body_markdown": "第一条 测试正文",
            "revision_dates": [
                "2012-10-26",
                {"date": "2020-12-26", "label": "修订"},
            ],
        }
        # 绝不抛 TypeError: unhashable type: 'list'
        MCP._validate_json_value(valid_args, tool["inputSchema"])

        bad_args = dict(valid_args, revision_dates=[12345])
        with self.assertRaises(ValueError):
            MCP._validate_json_value(bad_args, tool["inputSchema"])


class StatuteReadExtractCountsAndQueueTests(unittest.TestCase):
    def test_invalid_article_returns_400_and_statute_body_md_slicing_preserves_paragraphs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            statutes = root / "statutes"
            extracted = root / "extracted"
            chunks = root / "chunks"
            stat_key = "STAT-BODYTEST001"
            sdir = statutes / stat_key
            sdir.mkdir(parents=True)
            extracted.mkdir()
            chunks.mkdir()

            body_md = (
                "# 中华人民共和国测试少年法\n\n"
                "第一章 总则\n\n"
                "第一條 總則立法目的。\n\n"
                "第二章 分级干预\n\n"
                "第十七条 第一款内容：对涉罪未成年人坚持教育为主、惩罚为辅。\n"
                "第二款内容：分级干预措施应当遵循最有利于未成年人原则。\n\n"
                "第26条之2 支条第一款内容。\n"
                "支条第二款内容。\n\n"
                "第六条の五 日文支条测试内容。\n\n"
                "§ 1a Anwendungsbereich des Jugendgerichtsgesetzes.\n"
            )
            (sdir / "body.md").write_text(body_md, encoding="utf-8")
            paper = {
                "key": stat_key, "stem": stat_key, "title": "中华人民共和国测试少年法",
                "itemtype": "statute", "source_origin": "statute_store",
                "has_fulltext": True, "fulltext_format": "markdown",
                "fulltext_path": str(sdir / "body.md"),
            }
            with mock.patch.object(server, "_load_papers", return_value={stat_key: paper}), \
                    mock.patch.object(server.C, "STATUTES_DIR", statutes), \
                    mock.patch.object(server.C, "EXTRACTED", extracted), \
                    mock.patch.object(server.C, "CHUNKS", chunks):
                # 1) 非法 article 显式返回 HTTP 400，绝不滑落吐出整部法全文
                bad = server.read_source(stat_key, article="随便乱写一个非法条号")
                self.assertEqual(bad.status_code, 400)
                bad_payload = json.loads(bad.body.decode("utf-8"))
                self.assertFalse(bad_payload["ok"])
                self.assertEqual(bad_payload["reason"], "invalid_article")
                self.assertIn("第17条", bad_payload["detail"])
                self.assertNotIn("总则立法目的", bad_payload["detail"])

                # 2) 从 body.md 精确切片：保留全部「款」换行与章名，且支持阿拉伯/中文数字等价
                r17 = server.read_source(stat_key, article="17")
                self.assertTrue(r17["ok"])
                self.assertEqual(r17["source"], "statute_body_md")
                self.assertEqual(r17["chapter"], "第二章 分级干预")
                txt17 = r17["pages"][0]["text"]
                self.assertIn("第二章 分级干预", txt17)
                self.assertIn("第一款内容", txt17)
                self.assertIn("\n第二款内容", txt17)
                self.assertNotIn("第26条之2", txt17)

                # 3) 兼容繁体「條」、支条 26-2、日文「の」与德文 §
                r1 = server.read_source(stat_key, article="第一條")
                self.assertTrue(r1["ok"])
                self.assertIn("總則立法目的", r1["pages"][0]["text"])

                r26 = server.read_source(stat_key, article="26-2")
                self.assertTrue(r26["ok"])
                self.assertEqual(r26["article"], "第26条之2")
                self.assertIn("支条第一款内容", r26["pages"][0]["text"])
                self.assertIn("\n支条第二款内容", r26["pages"][0]["text"])

                r_jp = server.read_source(stat_key, article="第六條の五")
                self.assertTrue(r_jp["ok"])
                self.assertIn("日文支条测试内容", r_jp["pages"][0]["text"])

                r_de = server.read_source(stat_key, article="§1A")
                self.assertTrue(r_de["ok"])
                self.assertEqual(r_de["article"], "§ 1a")
                self.assertIn("Anwendungsbereich", r_de["pages"][0]["text"])

    def test_deep_extract_counts_reconciles_legacy_deep_papers(self):
        items = {"MODERN_OCR": {"status": "ok_ocr"}}
        deep_keys = {"MODERN_OCR", "LEGACY_PDF", "LEGACY_MD"}
        papers = {
            "MODERN_OCR": {"key": "MODERN_OCR", "stem": "MODERN_OCR", "fulltext_format": "pdf", "has_pdf": True},
            "LEGACY_PDF": {"key": "LEGACY_PDF", "stem": "LEGACY_PDF", "fulltext_format": "pdf", "has_pdf": True},
            "LEGACY_MD": {"key": "LEGACY_MD", "stem": "LEGACY_MD", "fulltext_format": "markdown", "has_pdf": False},
        }
        with mock.patch.object(server, "_deep_extract_items", return_value=items), \
                mock.patch.object(server, "_deep_keys", return_value=deep_keys), \
                mock.patch.object(server, "_load_papers", return_value=papers):
            counts = server._deep_extract_counts()
        self.assertEqual(counts["ok_ocr"], 1)
        self.assertEqual(counts["ok_native"], 1)
        self.assertEqual(counts["ok_text"], 1)
        self.assertEqual(counts["ok_ocr"] + counts["ok_native"] + counts["ok_text"], 3)

    def test_consecutive_add_statute_busy_lock_queues_and_drains_automatically(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            body = (
                "# 中华人民共和国连续入库测试法\n\n第一章 总则\n\n"
                "第一条 为了测试连续法规入库遇构建锁时自动排队补跑，制定本法。\n\n"
                "第二条 任何入库操作都不应静默丢失轻量刷新和条文索引。\n\n"
                "第三条 本法自公布之日起施行。\n"
            )
            payload = {
                "title": "中华人民共和国连续入库测试法",
                "issuing_authority": "全国人民代表大会常务委员会",
                "source_url": "https://www.npc.gov.cn/test/queue.html",
                "version_label": "2025年修订",
                "body_markdown": body,
            }
            with mock.patch.object(SS.C, "STATUTES_DIR", root / "statutes"), \
                    mock.patch.object(SAC, "SUM_FILE", root / "summaries.json"), \
                    mock.patch.object(server.W, "backlinks", return_value={"cited_by": []}), \
                    mock.patch.object(server, "_STATUTE_REFRESH_PENDING", False), \
                    mock.patch.object(server, "_STATUTE_PENDING_KEYS", []):
                prev = server.add_statute(server.StatuteAddQ(**payload))
                payload.update(confirm=True, confirmation_token=prev["confirmation_token"])

                # 模拟 _BUILD_LOCK 忙碌（已有构建任务在跑）
                with mock.patch.dict(server.BUILD, {"running": True, "stage": "all"}):
                    added = server.add_statute(server.StatuteAddQ(**payload))
                self.assertTrue(added["ok"])
                self.assertEqual(added["status"], "added")
                self.assertFalse(added["building"])
                self.assertTrue(added["queued"])
                self.assertTrue(server._STATUTE_REFRESH_PENDING)
                self.assertIn(added["key"], server._STATUTE_PENDING_KEYS)

                # 当前构建结束后自动排空补跑 all -> statute
                build_calls = []

                def fake_run_build(stage, extra=None, on_done=None, **kwargs):
                    build_calls.append((stage, extra))
                    if stage == "all" and on_done:
                        on_done(0)
                    return True

                with mock.patch.dict(server.BUILD, {"running": False, "stage": ""}), \
                        mock.patch.object(server, "_backup_running", return_value=False), \
                        mock.patch.object(server, "_run_build", side_effect=fake_run_build):
                    drained = server._drain_statute_refresh()
                self.assertTrue(drained)
                self.assertFalse(server._STATUTE_REFRESH_PENDING)
                self.assertEqual(build_calls[0][0], "all")
                self.assertEqual(build_calls[1][0], "statute")
                self.assertIn("keys:" + added["key"], build_calls[1][1])

    def test_deep_embed_skip_bm25_and_async_bm25_refresh_routing(self):
        # 1) agent_summary_repair 走 _run_stage_blocking("deep_embed", ["--only-stem", "K1"]) -> 传 --skip-bm25 给 embed_index.py
        captured_cmds = []

        def fake_run_cmd(cmd, log_tag="build"):
            captured_cmds.append((cmd, log_tag))
            return 0

        with mock.patch.dict(server.BUILD, {"stage": "agent_summary_repair"}), \
                mock.patch.object(server, "_run_cmd_blocking", side_effect=fake_run_cmd):
            rc = server._run_stage_blocking("deep_embed", ["--only-stem", "K1"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured_cmds), 1)
        cmd = captured_cmds[0][0]
        self.assertTrue(any("embed_index.py" in str(a) for a in cmd))
        self.assertIn("--skip-bm25", cmd)
        self.assertIn("--only-stem", cmd)
        self.assertIn("K1", cmd)

        # 2) _deep_agent_run 新增切块 -> 带 --skip-bm25 --defer-bm25 并调度去重异步 BM25 刷新
        good_sum = ("本文系统分析未成年人司法分流机制与附条件不起诉的适用边界，结合实证数据与规范分析，"
                    "总结我国检察机关在社会调查、考察帮教与多部门协作中的核心制度完善路径。")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            q = server.DeepAgentQ(summaries=[server.DeepAgentSummary(key="NEWK", summary=good_sum)], batch=5)
            with mock.patch.object(SAC, "SUM_FILE", root / "summaries.json"), \
                    mock.patch.object(server, "_stems_all_in_bm25", return_value=False), \
                    mock.patch.object(server, "_run_stage_blocking", return_value=0) as run_stage, \
                    mock.patch.object(server, "_schedule_bm25_refresh") as sched_bm25, \
                    mock.patch.object(server.R, "load_all"), \
                    mock.patch.object(server, "_wiki_suggest_async"), \
                    mock.patch.object(server, "_load_papers", return_value={}), \
                    mock.patch.object(server, "_deep_keys", return_value={"NEWK"}), \
                    mock.patch.object(server, "_deep_no_text_keys", return_value=set()):
                res = server._deep_agent_run(q)
            self.assertTrue(res["ok"])
            self.assertTrue(res["bm25_refresh_scheduled"])
            run_stage.assert_called_once_with("deep_embed", ["--skip-bm25", "--defer-bm25"])
            sched_bm25.assert_called_once()


class TasksWorkflowsUiPrefsAndBrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.settings_file = self.root / "settings.json"
        self.stack = ExitStack()
        self.stack.enter_context(mock.patch.object(S, "SETTINGS_FILE", self.settings_file))
        self.stack.enter_context(mock.patch.dict(S._CACHE, {"data": None, "mtime": -1}))

    def tearDown(self):
        self.stack.close()
        self.tmp.cleanup()

    def test_agent_tasks_parses_tristate_exec_status_and_manual_only(self):
        with mock.patch.object(AW, "base_dir", return_value=self.root):
            AW.ensure_scaffold()
            tdir = AW.tasks_dir()
            specs = {
                "t1_done": (
                    "---\n名称: 每周追踪\n频率: 每周一 09:00\n启用: true\n"
                    "执行状态: 已完成\n执行说明: 抓取 12 篇新文\n实际运行时间: 2026-08-20 09:02\n---\n搜什么：少年司法最新判例\n"
                ),
                "t2_partial": (
                    "---\n名称: 期刊目录巡检\n频率: 每月\n启用: true\n"
                    "执行状态: 有缺口（2 个源超时）\n执行说明: 需补抓 CNKI\n实际运行时间: 2026-08-19 20:10\n---\n搜什么：新刊目录\n"
                ),
                "t3_failed": (
                    "---\n名称: 法规监控\n频率: 每周\n启用: true\n"
                    "执行状态: 失败\n执行说明: 浏览器未开启\n实际运行时间: 2026-08-18 10:00\n---\n搜什么：最新司法解释\n"
                ),
                "t4_manual": (
                    "---\n名称: 手动专题深挖\n自动触发: 永不\n触发方式: 仅手动\n---\n搜什么：按需触发的专项检索\n"
                ),
            }
            for folder, content in specs.items():
                d = tdir / folder
                d.mkdir(parents=True, exist_ok=True)
                (d / "任务.md").write_text(content, encoding="utf-8")

            res = server.agent_tasks()
        by_name = {t["name"]: t for t in res["tasks"]}
        self.assertEqual(by_name["每周追踪"]["exec_status"], "done")
        self.assertEqual(by_name["每周追踪"]["exec_note"], "抓取 12 篇新文")
        self.assertEqual(by_name["每周追踪"]["actual_run_at"], "2026-08-20 09:02")
        self.assertFalse(by_name["每周追踪"]["manual_only"])

        self.assertEqual(by_name["期刊目录巡检"]["exec_status"], "partial")
        self.assertEqual(by_name["期刊目录巡检"]["exec_status_raw"], "有缺口（2 个源超时）")

        self.assertEqual(by_name["法规监控"]["exec_status"], "failed")
        self.assertEqual(by_name["法规监控"]["exec_note"], "浏览器未开启")

        # 仅手动任务：manual_only=True，不与草稿/暂停混淆
        self.assertTrue(by_name["手动专题深挖"]["manual_only"])
        self.assertFalse(by_name["手动专题深挖"]["has_enabled"])
        self.assertEqual(by_name["手动专题深挖"]["exec_status"], "")

    def test_agent_tasks_strips_markdown_syntax_and_skips_pure_headings(self):
        with mock.patch.object(AW, "base_dir", return_value=self.root):
            AW.ensure_scaffold()
            tdir = AW.tasks_dir()
            specs = {
                "t_md_bold": (
                    "---\n名称: 每日监控\n频率: 每天 11:00\n启用: true\n"
                    "执行状态: 已完成\n执行说明: 已更新 **重要记录** 与 `日报_2026-12-12.md`\n---\n\n"
                    "**执行状态：2026-12-12 11:05 已完成当日 11:00 定时增量监控"
                    "（已追加更新 `日报_2026-12-12.md` 并更新 `监控状态.json`），每日 11:00 自动执行增量监控。**\n"
                ),
                "t_heading_first": (
                    "---\n名称: 维护知识库\n触发方式: 仅手动\n---\n\n"
                    "## 目标\n\n"
                    "对本地 `PaperPiggy` 全文摘要与综述库执行一次维护。\n"
                ),
                "t_unclosed_bold": (
                    "---\n名称: 少年司法周报\n频率: 每4天一次\n启用: true\n执行状态: 有缺口\n---\n"
                    "**执行状态：2026-12-12 已执行，有检索缺口（内容详见周报）\n"
                ),
            }
            for folder, content in specs.items():
                d = tdir / folder
                d.mkdir(parents=True, exist_ok=True)
                (d / "任务.md").write_text(content, encoding="utf-8")

            res = server.agent_tasks()
        by_name = {t["name"]: t for t in res["tasks"]}
        self.assertNotIn("**", by_name["每日监控"]["desc"])
        self.assertNotIn("`", by_name["每日监控"]["desc"])
        self.assertIn("日报_2026-12-12.md", by_name["每日监控"]["desc"])
        self.assertIn("监控状态.json", by_name["每日监控"]["desc"])
        self.assertEqual(by_name["每日监控"]["exec_note"], "已更新 重要记录 与 日报_2026-12-12.md")

        # 跳过纯标题行 `## 目标`，取真正的正文说明并清理反引号
        self.assertNotIn("##", by_name["维护知识库"]["desc"])
        self.assertEqual(by_name["维护知识库"]["desc"], "对本地 PaperPiggy 全文摘要与综述库执行一次维护。")

        # 未闭合 ** 与正文内出现的“内容”二字都不会被破坏
        self.assertNotIn("**", by_name["少年司法周报"]["desc"])
        self.assertTrue(by_name["少年司法周报"]["desc"].startswith("执行状态：2026-12-12"))

    def test_ui_prefs_endpoints_validation_and_setup_status_attachment(self):
        client = TestClient(server.app)
        r0 = client.get("/setup/ui_prefs")
        self.assertEqual(r0.status_code, 200)
        self.assertEqual(
            r0.json(),
            {"brand_guide_tip_seen": False, "hidden_workflows": [], "workflow_groups": []},
        )

        # 非法文件名和空分组名必须返回 400
        bad = client.post("/setup/ui_prefs", json={"hidden_workflows": ["../escape.md"]})
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(bad.json()["ok"])
        bad_grp = client.post("/setup/ui_prefs", json={"workflow_groups": [{"name": "", "workflows": []}]})
        self.assertEqual(bad_grp.status_code, 400)
        self.assertFalse(bad_grp.json()["ok"])

        # 合法保存
        ok = client.post("/setup/ui_prefs", json={
            "brand_guide_tip_seen": True,
            "hidden_workflows": ["综述.md", "论文初稿（通用暂用版）.md"],
            "workflow_groups": [
                {"id": "grp_1", "name": "常用写作", "workflows": ["综述.md"], "collapsed": False},
            ],
        })
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()["ok"])
        self.assertEqual(ok.json()["ui"], {
            "brand_guide_tip_seen": True,
            "hidden_workflows": ["综述.md", "论文初稿（通用暂用版）.md"],
            "workflow_groups": [
                {"id": "grp_1", "name": "常用写作", "workflows": ["综述.md"], "collapsed": False},
            ],
        })

        # /setup/status 与 /setup/detect 同步附带 ui 字段
        for ep in ("/setup/status", "/setup/detect"):
            st = client.get(ep)
            self.assertEqual(st.status_code, 200)
            self.assertEqual(st.json().get("ui"), ok.json()["ui"])

        # /agent/workflows 附带丰富元数据、hidden_workflows 与 workflow_groups
        with mock.patch.object(AW, "base_dir", return_value=self.root):
            wf = client.get("/agent/workflows")
        self.assertEqual(wf.status_code, 200)
        wdata = wf.json()
        self.assertTrue(wdata["ok"])
        self.assertEqual(wdata["hidden_workflows"], ["综述.md", "论文初稿（通用暂用版）.md"])
        self.assertEqual(wdata["workflow_groups"], ok.json()["ui"]["workflow_groups"])
        first = wdata["workflows"][0]
        for k in ("filename", "stem", "name", "summary", "kind", "activation",
                  "triggers", "is_builtin", "is_optional", "is_custom"):
            self.assertIn(k, first)

    def test_browser_options_config_and_open_forwarding(self):
        b_data = self.root / "browser_data"
        b_data.mkdir()
        exe = self.root / "Chrome" / "chrome.exe"
        exe.parent.mkdir()
        exe.touch()
        profile = b_data / "browser_profile"
        profile.mkdir()
        cfg_file = b_data / "dedicated_browser.json"
        cfg_file.write_text(json.dumps({
            "schema": 1, "executable": str(exe), "user_data_dir": str(profile), "port": 49555,
        }), encoding="utf-8")

        client = TestClient(server.app)
        with mock.patch.object(DB, "CONFIG_FILE", cfg_file), \
                mock.patch.object(DB, "PROFILE_DIR", profile), \
                mock.patch.object(DB, "LOCK_FILE", b_data / "dedicated_browser.lock"), \
                mock.patch.object(DB, "legacy_configuration", return_value=None), \
                mock.patch.object(DB, "_verify", return_value=None), \
                mock.patch.object(DB, "_profile_processes", return_value=[]):
            # 非法协议拒绝 400
            bad = client.post("/browser/options", json={"startup_page": "javascript:alert(1)"})
            self.assertEqual(bad.status_code, 400)

            # 合法保存 startup_page + allow_agent_launch
            saved = client.post("/browser/options", json={
                "startup_page": "https://kns.cnki.net/",
                "allow_agent_launch": True,
            })
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.json()["startup_page"], "https://kns.cnki.net/")
            self.assertTrue(saved.json()["allow_agent_launch"])

            # GET /browser/config 透出最新选项
            got = client.get("/browser/config")
            self.assertEqual(got.status_code, 200)
            self.assertEqual(got.json()["startup_page"], "https://kns.cnki.net/")
            self.assertTrue(got.json()["allow_agent_launch"])

            # POST /browser/open 透传 by_agent 与 foreground
            with mock.patch.object(DB, "open_browser", return_value={"ok": True, "background_launched": True}) as op:
                resp = client.post(
                    "/browser/open",
                    json={"by_agent": True, "foreground": False},
                    headers={"origin": "http://testserver", "content-type": "application/json"},
                )
            self.assertEqual(resp.status_code, 200)
            op.assert_called_once_with(foreground=False, by_agent=True)


class McpEnhancementsAndSevenNewToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.client = TestClient(server.app)
        self.bridge = _TestClientBridge(self.client)

    def tearDown(self):
        self.tmp.cleanup()

    def test_seven_new_tools_contract_titles_annotations_and_dispatch(self):
        expected_new = {
            "set_page_override": (False, True),        # (readOnly, idempotent)
            "render_source_page": (True, True),
            "compact_project_memory": (False, False),
            "audit_draft": (True, True),
            "docx_toolkit": (False, False),
            "zotero_live_citations": (False, False),
            "list_journal_catalogs": (True, True),
        }
        by_name = {t["name"]: t for t in MCP.TOOLS}
        self.assertEqual(len(MCP.TOOLS), 55)
        dispatch_src = inspect.getsource(MCP.do_tool)
        for name, (ro, idem) in expected_new.items():
            self.assertIn(name, by_name)
            t = by_name[name]
            self.assertTrue(t.get("title"), name)
            self.assertEqual(t["inputSchema"]["type"], "object", name)
            self.assertEqual(t["annotations"]["readOnlyHint"], ro, name)
            self.assertEqual(t["annotations"]["idempotentHint"], idem, name)
            self.assertFalse(t["annotations"]["destructiveHint"], name)
            self.assertIn(f'if name == "{name}"', dispatch_src)

        # zotero_live_citations 描述包含全部安全约束
        zdesc = by_name["zotero_live_citations"]["description"]
        self.assertIn("绝不覆盖原稿", zdesc)
        self.assertIn("仅在用户明确点名", zdesc)
        self.assertIn("refresh_http", zdesc)

        # localkb://browser 资源说明透出 startup_page 与 allow_agent_launch
        br_res = next(r for r in MCP.RESOURCES if r["uri"] == "localkb://browser")
        self.assertIn("startup_page", br_res["description"])
        self.assertIn("allow_agent_launch", br_res["description"])

    def test_locate_quote_truncation_warning_first_line_and_cross_page_format(self):
        body = {
            "n": 1,
            "truncated": True,
            "scanned_files": 500,
            "total_files": 1400,
            "note": "全库已按 BM25 优先扫描前 500 篇，仍可能漏检。",
            "matches": [{
                "key": "K_CROSS",
                "pdf_page": 1,
                "pdf_page_end": 2,
                "printed_page": "15–16",
                "cross_page": True,
                "exact": True,
                "context": "社会调查报告应当由专业司法社工独立完成并接受质证",
            }],
        }
        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP._HTTP, "post", return_value=_FakeResp(body)):
            text, structured = MCP.do_tool("locate_quote", {"quote": "社会调查报告应当由专业司法社工独立完成"})
        lines = text.splitlines()
        self.assertIn("扫描截断警示", lines[0])
        self.assertIn("500/1400", lines[0])
        self.assertIn("BM25", lines[0])
        self.assertIn("第 15–16 页（跨页）", text)
        self.assertTrue(structured["truncated"])

    def test_list_sources_query_objective_label_sort_deep_and_compact_mode(self):
        captured = {}

        def fake_get(url, params=None, timeout=None):
            captured["url"] = url
            captured["params"] = dict(params or {})
            return _FakeResp({
                "total": 2,
                "papers": [
                    {"key": "K1", "title": "未成年人罪错分级干预研究", "author": "张三", "year": "2025",
                     "journal": "中国法学", "objective_label": "三大刊", "band_name": "权威", "has_fulltext": True},
                    {"key": "K2", "title": "少年司法分流考察期实证", "author": "李四", "year": "2024",
                     "journal": "法学研究", "objective_label": "三大刊", "band_name": "权威", "has_fulltext": True},
                ],
            })

        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP._HTTP, "get", side_effect=fake_get):
            text, structured = MCP.do_tool("list_sources", {
                "query": "未成年人",
                "objective_label": "三大刊",
                "sort": "year",
                "deep": "summary_no",
                "compact": True,
            })
        self.assertEqual(captured["params"]["query"], "未成年人")
        self.assertEqual(captured["params"]["objective_label"], "三大刊")
        self.assertEqual(captured["params"]["sort"], "year")
        self.assertEqual(captured["params"]["deep"], "summary_no")
        self.assertEqual(captured["params"]["limit"], 300)
        self.assertIn("K1 | 未成年人罪错分级干预研究 | 张三 | 2025 | 中国法学", text)
        self.assertIn("K2 | 少年司法分流考察期实证 | 李四 | 2024 | 法学研究", text)
        self.assertEqual(structured["total"], 2)

    def test_get_source_meta_search_similar_and_check_duplicates_enhancements(self):
        # get_source_meta: pdf_path + text_layer_suspect + objective_label_display
        meta_body = {
            "key": "KF", "title": "少年犯罪问题研究", "author": "王五", "year": "2025",
            "journal": "青少年犯罪问题", "deep": True, "has_fulltext": True, "has_pdf": True,
            "pdf_path": r"D:\docs\sample.pdf", "text_layer_suspect": True,
            "source_type_name": "期刊论文",
            "objective_label": "领域裁定·顶级",
            "objective_label_display": "领域裁定·顶级〔仅本地重点加权，未命中核心目录〕",
            "band_name": "顶级",
            "cited_by_wiki": [],
        }
        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP._HTTP, "get", return_value=_FakeResp(meta_body)):
            mtext, _ = MCP.do_tool("get_source_meta", {"key": "KF"})
        self.assertIn(r"本地 PDF 路径：D:\docs\sample.pdf", mtext)
        self.assertIn("伪文本层预警", mtext)
        self.assertIn("领域裁定·顶级〔仅本地重点加权，未命中核心目录〕", mtext)

        # search_localkb & similar_sources 优先展示 objective_label_display + band_name
        search_body = {
            "mode": "full", "took_ms": 12,
            "results": [{
                "key": "KF", "citation": "王五（2025）《少年犯罪问题研究》", "text": "正文片段",
                "objective_label": "领域裁定·顶级",
                "objective_label_display": "领域裁定·顶级〔仅本地重点加权，未命中核心目录〕",
                "band_name": "顶级", "journal_tier": "普刊",
            }],
        }
        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP._HTTP, "post", return_value=_FakeResp(search_body)):
            stext, _ = MCP.do_tool("search_localkb", {"query": "少年犯罪"})
        self.assertIn("领域裁定·顶级〔仅本地重点加权，未命中核心目录〕", stext)
        self.assertNotIn("(普刊)", stext)

        # check_duplicates 透传 doi
        sent_dedup = {}

        def fake_dedup_post(url, json=None, timeout=None):
            sent_dedup.update(json or {})
            return _FakeResp({"ok": True, "n_library": 10, "counts": {"exists": 1, "probable": 0, "missing": 0},
                              "results": [{"title": "T", "verdict": "exists", "reason": "DOI 精确一致",
                                           "matches": [{"key": "TW1", "title": "T", "year": "2024"}]}]})

        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP._HTTP, "post", side_effect=fake_dedup_post):
            dtext = MCP.do_tool("check_duplicates", {"items": [{"title": "T", "doi": "10.1234/abc"}]})
        self.assertEqual(sent_dedup["items"][0]["doi"], "10.1234/abc")
        self.assertIn("DOI 精确一致", dtext)

        # list_workflows 展示三组分组
        with mock.patch.object(AW, "base_dir", return_value=self.root):
            AW.ensure_scaffold()
            (AW.skills_dir() / "我的自定义实验.md").write_text("# 工作流：我的自定义实验\n\n> 自建测试。\n", encoding="utf-8")
            wftext = MCP.do_tool("list_workflows", {})
        self.assertIn("核心内置工作流", wftext)
        self.assertIn("按需扩展工作流（仅用户明确点名时启用）", wftext)
        self.assertIn("用户自建工作流", wftext)
        self.assertIn("我的自定义实验", wftext)

    def test_end_to_end_seven_new_mcp_tools_via_server(self):
        # 1) set_page_override (set -> get -> list -> clear)
        ov_file = self.root / "pagemap_overrides.json"
        with mock.patch.object(PM, "OVERRIDES_FILE", ov_file), \
                mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP, "_HTTP", self.bridge):
            PM._MEMO.clear()
            set_txt = MCP.do_tool("set_page_override", {
                "action": "set", "key": "K_PM", "page_map": {"1": 65, "2": 66}, "note": "人工核准"
            })
            self.assertIn("65", set_txt)
            self.assertIn("人工核准", set_txt)
            get_txt = MCP.do_tool("set_page_override", {"action": "get", "key": "K_PM"})
            self.assertIn("K_PM", get_txt)
            list_txt = MCP.do_tool("set_page_override", {"action": "list"})
            self.assertIn("共", list_txt)
            self.assertIn("K_PM", list_txt)
            clr_txt = MCP.do_tool("set_page_override", {"action": "clear", "key": "K_PM"})
            self.assertIn("已清除", clr_txt)

        # 2) render_source_page (真实 PDF 渲染，原 PDF 不被改写)
        pdf_file = self.root / "demo.pdf"
        pdf_bytes = _make_minimal_pdf("Render Page Test")
        pdf_file.write_bytes(pdf_bytes)
        fake_papers = {
            "K_PDF": {"key": "K_PDF", "stem": "K_PDF", "title": "测试渲染PDF",
                      "has_pdf": True, "has_fulltext": True, "fulltext_format": "pdf",
                      "pdf_path": str(pdf_file), "fulltext_path": str(pdf_file)},
        }
        with mock.patch.object(server, "_load_papers", return_value=fake_papers), \
                mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP, "_HTTP", self.bridge):
            r_txt = MCP.do_tool("render_source_page", {"key": "K_PDF", "pdf_page": 1, "dpi": 120})
        self.assertIn("已将《测试渲染PDF》PDF 第 1 页渲染为 PNG 图片", r_txt)
        m_path = re.search(r"图片路径：(.+)", r_txt)
        self.assertIsNotNone(m_path)
        rendered_png = Path(m_path.group(1).strip())
        self.assertTrue(rendered_png.is_file())
        self.assertTrue(rendered_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(pdf_file.read_bytes(), pdf_bytes)

        # 3) audit_draft (干净稿件 vs 污染稿件)
        clean_md = self.root / "clean.md"
        clean_md.write_text("# 标题\n\n人民法院坚持最有利于未成年人原则。\n", encoding="utf-8")
        dirty_md = self.root / "dirty.md"
        dirty_md.write_text("# 标题\n\n这里泄露了 «key:ABCD1234» 和 TODO。\n", encoding="utf-8")
        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP, "_HTTP", self.bridge):
            a_ok = MCP.do_tool("audit_draft", {"path": str(clean_md), "mode": "submission", "profile": "general"})
            a_bad = MCP.do_tool("audit_draft", {"path": str(dirty_md), "mode": "submission", "profile": "general"})
        self.assertIn("✅ 通过", a_ok)
        self.assertIn("❌ 未通过", a_bad)
        self.assertIn("paperpiggy_leak", a_bad)

        # 4) docx_toolkit (assemble -> build -> inspect -> anonymize) & zotero_live_citations (check / export)
        ch1 = self.root / "ch1.md"
        ch2 = self.root / "ch2.md"
        ch1.write_text("## 一、引言\n\n第一部分正文[^1]。\n\n[^1]: 张三：《少年司法论》，《中国法学》2024年第1期，第10页。\n", encoding="utf-8")
        ch2.write_text("## 二、结语\n\n第二部分正文。\n", encoding="utf-8")
        merged_md = self.root / "merged.md"
        built_docx = self.root / "manuscript.docx"
        anon_docx = self.root / "manuscript_anon.docx"
        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP, "_HTTP", self.bridge):
            asm = json.loads(MCP.do_tool("docx_toolkit", {
                "action": "assemble", "inputs": [str(ch1), str(ch2)], "output_path": str(merged_md),
            }))
            self.assertTrue(asm["ok"])
            self.assertTrue(merged_md.is_file())

            bld = json.loads(MCP.do_tool("docx_toolkit", {
                "action": "build", "md_path": str(merged_md), "out_docx": str(built_docx),
                "title": "测试论文", "author": "测试作者",
            }))
            self.assertTrue(bld["ok"])
            self.assertTrue(built_docx.is_file())

            insp = json.loads(MCP.do_tool("docx_toolkit", {"action": "inspect", "docx_path": str(built_docx)}))
            self.assertTrue(insp["ok"])

            anon = json.loads(MCP.do_tool("docx_toolkit", {
                "action": "anonymize", "src_docx": str(built_docx), "out_docx": str(anon_docx),
            }))
            self.assertTrue(anon["ok"])
            self.assertTrue(anon_docx.is_file())

            # zotero_live_citations check + export
            zchk = json.loads(MCP.do_tool("zotero_live_citations", {"action": "check", "docx_path": str(built_docx)}))
            self.assertTrue(zchk["ok"])
            zexp = json.loads(MCP.do_tool("zotero_live_citations", {"action": "export", "docx_path": str(built_docx)}))
            self.assertTrue(zexp["ok"])
            self.assertGreaterEqual(zexp["total"], 1)

        # 5) list_journal_catalogs
        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP, "_HTTP", self.bridge):
            cat_txt = MCP.do_tool("list_journal_catalogs", {"discipline": "law_personal"})
        self.assertIn("客观期刊目录登记", cat_txt)
        self.assertIn("cssci", cat_txt)

        # 6) compact_project_memory (dry_run + real compaction via agent_ws.compact_memory_entries)
        with mock.patch.object(AW, "base_dir", return_value=self.root), \
                mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP, "_HTTP", self.bridge):
            AW.ensure_scaffold()
            mfile = AW.memory_file()
            mfile.write_text(
                "# 项目记忆\n\n"
                "- [长期偏好] 始终保留中文法学脚注体例。\n\n"
                "- [历史记录-20260801] 完成了首批旧文献去重与目录整理。\n",
                encoding="utf-8",
            )
            dry_res = json.loads(MCP.do_tool("compact_project_memory", {
                "source": "core", "target": "log",
                "entry_snippets": ["[历史记录-20260801] 完成了首批旧文献去重与目录整理"],
                "summary_pointer": "- [已归档] 20260801 批次整理记录见变更日志。",
                "dry_run": True,
            }))
            self.assertTrue(dry_res["ok"])
            self.assertTrue(dry_res.get("dry_run"))
            # dry_run 不改源文件
            self.assertIn("[历史记录-20260801]", mfile.read_text(encoding="utf-8"))

            real_res = json.loads(MCP.do_tool("compact_project_memory", {
                "source": "core", "target": "log",
                "entry_snippets": ["[历史记录-20260801] 完成了首批旧文献去重与目录整理"],
                "summary_pointer": "- [已归档] 20260801 批次整理记录见变更日志。",
                "dry_run": False,
            }))
            self.assertTrue(real_res["ok"])
            self.assertNotIn("[历史记录-20260801]", mfile.read_text(encoding="utf-8"))
            self.assertIn("[历史记录-20260801]", AW.changelog_file().read_text(encoding="utf-8"))

    def test_wiki_pending_external_sources_and_merge_template_upgrade_fields(self):
        # 1) wiki external_sources & get_wiki_page(include_pending=True) & GET /wiki/pending/{pid}
        wroot = self.root / "wiki"
        paths = {
            "WIKI_DIR": wroot,
            "WIKI_ANSWERS_DIR": wroot / "answers",
            "WIKI_CONCEPTS_DIR": wroot / "concepts",
            "WIKI_TOPICS_DIR": wroot / "topics",
            "WIKI_DIGEST_DIR": wroot / "digests",
            "WIKI_OUTLINE_DIR": wroot / "outlines",
            "WIKI_ENTITY_DIR": wroot / "entities",
            "WIKI_OVERVIEW_DIR": wroot / "overviews",
            "WIKI_INDEX": wroot / "index.json",
            "WIKI_SCHEMA_MD": wroot / "WIKI.md",
            "WIKI_HISTORY_DIR": wroot / ".history",
            "PAPERS_JSONL": self.root / "papers.jsonl",
        }
        with ExitStack() as st:
            for attr, val in paths.items():
                st.enter_context(mock.patch.object(W.C, attr, val))
            st.enter_context(mock.patch.object(W, "_snapshot"))
            st.enter_context(mock.patch.object(server, "_load_papers", return_value={}))
            st.enter_context(mock.patch.object(MCP, "ensure_up", return_value=True))
            st.enter_context(mock.patch.object(MCP, "_HTTP", self.bridge))
            W.ensure_scaffold()

            s_txt = MCP.do_tool("save_synthesis", {
                "title": "未检工作白皮书统计",
                "content": "## 核心数据\n\n2024 年全国未检审查起诉同比下降。",
                "sources": [],
                "external_sources": ["最高人民检察院未成年人检察工作白皮书（2024）"],
            })
            self.assertIn("已沉淀为综合页", s_txt)

            u_txt = MCP.do_tool("update_wiki_page", {
                "page_id": "concept-ext-demo",
                "kind": "concept",
                "title": "外部权威数据概念",
                "content": "## 原始结论\n\n初版内容。",
                "sources": [],
                "external_sources": ["最高法 2024 工作报告"],
            })
            self.assertIn("concept-ext-demo", u_txt)
            W.set_verified("concept-ext-demo", True)
            # 对已核验页提交待审更新
            MCP.do_tool("update_wiki_page", {
                "page_id": "concept-ext-demo",
                "content": "## 更新结论\n\n待审补充内容。",
                "sources": [],
                "external_sources": ["最高法 2025 工作报告"],
            })
            pend_resp = self.client.get("/wiki/pending/concept-ext-demo")
            self.assertEqual(pend_resp.status_code, 200)
            self.assertTrue(pend_resp.json()["has_pending"])
            page_txt = MCP.do_tool("get_wiki_page", {"id": "concept-ext-demo", "include_pending": True})
            self.assertIn("待审修改（未发布）", page_txt)
            self.assertIn("待审补充内容", page_txt)

        # 2) merge_template_upgrade 透出 archived_pending / diff_summary
        merge_resp = _FakeResp({
            "ok": True,
            "backup": r"C:\tmp\backup.md",
            "archived_pending": [r"C:\tmp\pending.md"],
            "diff_summary": "--- a\n+++ b\n+新增条款",
        })
        with mock.patch.object(MCP, "ensure_up", return_value=True), \
                mock.patch.object(MCP._HTTP, "post", return_value=merge_resp):
            m_txt = MCP.do_tool("merge_template_upgrade", {
                "key": "rely/技能/综述.md", "current_hash": "h1", "main_hash": "h2", "merged_text": "body"
            })
        self.assertIn("已归档待合并新版", m_txt)
        self.assertIn("改动摘要", m_txt)


if __name__ == "__main__":
    unittest.main()
