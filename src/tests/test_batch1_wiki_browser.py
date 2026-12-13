# -*- coding: utf-8 -*-
"""波次 1 综合回归测试：综述库修复、纯综述检索通道、期刊目录透明化、专用浏览器选项与 UI 持久设置。

全程使用临时目录与严格 mock 隔离，绝不触碰真实用户库、正式安装目录或网络。
"""
import importlib
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import lancedb
import numpy as np

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import config as C  # noqa: E402
import dedicated_browser as DB  # noqa: E402
import grading_svc as GS  # noqa: E402
import journal_grading as JG  # noqa: E402
import retriever as R  # noqa: E402
import settings as S  # noqa: E402
import wiki_store as W  # noqa: E402


class WikiBatch1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "wiki"
        self.statutes_dir = self.base / "statutes"
        self.extracted_dir = self.base / "extracted"
        self.extracted_dir.mkdir(parents=True)
        self.stack = ExitStack()
        paths = {
            "WIKI_DIR": self.root,
            "WIKI_ANSWERS_DIR": self.root / "answers",
            "WIKI_CONCEPTS_DIR": self.root / "concepts",
            "WIKI_TOPICS_DIR": self.root / "topics",
            "WIKI_DIGEST_DIR": self.root / "digests",
            "WIKI_OUTLINE_DIR": self.root / "outlines",
            "WIKI_ENTITY_DIR": self.root / "entities",
            "WIKI_OVERVIEW_DIR": self.root / "overviews",
            "WIKI_INDEX": self.root / "index.json",
            "WIKI_SCHEMA_MD": self.root / "WIKI.md",
            "WIKI_HISTORY_DIR": self.root / ".history",
            "STATUTES_DIR": self.statutes_dir,
            "EXTRACTED": self.extracted_dir,
            "PAPERS_JSONL": self.base / "papers.jsonl",
        }
        for name, value in paths.items():
            self.stack.enter_context(mock.patch.object(W.C, name, value))
        self.stack.enter_context(mock.patch.object(W, "_snapshot"))
        self.retriever_mock = SimpleNamespace(
            index_wiki_page=mock.Mock(return_value=True),
            delete_wiki_page=mock.Mock(return_value=True),
            M={"wiki": {}, "papers": {
                "K1": {"key": "K1", "title": "未成年人附条件不起诉实证研究", "author": "张三", "year": "2024"},
                "K2": {"key": "K2", "title": "少年司法分流制度比较研究", "author": "李四", "year": "2025"},
            }},
            STATE={"ready": True, "mode": "full"},
            _page_cite=lambda p: f"{p.get('author', '')}（{p.get('year', '')}）《{p.get('title', '')}》",
        )
        self.stack.enter_context(mock.patch.dict(sys.modules, {"retriever": self.retriever_mock}))
        W.ensure_scaffold()

    def tearDown(self):
        self.stack.close()
        self.tmp.cleanup()

    def test_frontmatter_persists_verified_at_and_external_sources_across_rebuild(self):
        ext = [{"title": "最高人民检察院未成年人检察工作白皮书（2024）", "url": "https://www.spp.gov.cn/demo"}]
        W.save_research_page(
            "digest-ext", "digest", "白皮书汇编", "未检白皮书",
            "## 核心统计\n\n全国未检受理审查起诉同比下降。",
            sources=[], generated_by="agent-v1", by_agent=True, external_sources=ext,
        )
        W.set_verified("digest-ext", True)
        # 人工修订正文路径（走 _persist_page）必须写出 verified_at 和 external_sources
        edited = W.edit_page_by_human("digest-ext", "## 核心统计\n\n人工复核后的统计数据。")
        self.assertTrue(edited["verified_at"])
        md_text = W.page_path("digest-ext", "digest").read_text(encoding="utf-8")
        self.assertIn(f"verified_at: {edited['verified_at']}", md_text)
        self.assertIn("external_sources:", md_text)

        # Agent 提交待审修改后再由人接受（走 accept_pending_review -> _persist_page）同样落盘 verified_at
        W.update_page("digest-ext", content="## 核心统计\n\nAgent 补充数据。", by_agent=True, generated_by="agent-v2")
        accepted = W.accept_pending_review("digest-ext")
        self.assertTrue(accepted["verified_at"])
        md_after = W.page_path("digest-ext", "digest").read_text(encoding="utf-8")
        self.assertIn(f"verified_at: {accepted['verified_at']}", md_after)
        self.assertIn("external_sources:", md_after)

        # 删掉 index.json 强制从磁盘重建：核验章与外部出处完整保留
        W.C.WIKI_INDEX.unlink()
        rebuilt = W.index_map()["digest-ext"]
        self.assertEqual(rebuilt["verified_at"], accepted["verified_at"])
        self.assertEqual(rebuilt.get("external_sources"), ext)

    def test_ensure_scaffold_maintains_wiki_requests_gitignore_without_clobbering(self):
        gi = self.root / ".gitignore"
        self.assertTrue(gi.exists())
        self.assertIn(".wiki_requests.json", gi.read_text(encoding="utf-8"))

        # 模拟老仓库已有自定义 .gitignore（缺 .wiki_requests.json）
        gi.write_text("index.json\n# 用户自定义规则\n*.tmp\n", encoding="utf-8")
        W.ensure_scaffold()
        after = gi.read_text(encoding="utf-8")
        self.assertIn("*.tmp", after)
        self.assertIn("# 用户自定义规则", after)
        self.assertEqual(after.count(".wiki_requests.json"), 1)

        # 重复调用幂等，不重复追加
        W.ensure_scaffold()
        self.assertEqual(gi.read_text(encoding="utf-8").count(".wiki_requests.json"), 1)

    def test_set_links_remove_cleans_dangling_and_noop_never_creates_empty_pending(self):
        W.save_research_page("p1", "concept", "页一", "页一", "正文一 [1]", ["K1"], by_agent=True)
        W.save_research_page("p2", "concept", "页二", "页二", "正文二 [1]", ["K1"], by_agent=True)
        W.set_links("p1", ["p2"], mode="replace", by_agent=False)
        W.set_verified("p1", True)

        # 模拟 p2 被删后遗留在 p1 的断链
        W.delete_page("p2")
        self.assertEqual(W.index_map()["p1"]["links"], ["p2"])

        # 无实质变化（删一个本来不在 links 里的 id）：严禁为已核验页创建空待审稿
        noop = W.set_links("p1", ["never-existed"], mode="remove", by_agent=True)
        self.assertFalse(noop["changed"])
        self.assertFalse(W.has_pending_review("p1"))
        self.assertEqual(noop["links"], ["p2"])

        # 真正删除断链 p2：允许移除已不在 by_id 的断链，并生成有效待审稿
        removed = W.set_links("p1", ["p2"], mode="remove", by_agent=True)
        self.assertTrue(removed["changed"])
        self.assertEqual(removed["links"], [])
        self.assertEqual(removed["skipped"], [])
        self.assertTrue(removed["pending_review"])
        self.assertTrue(W.has_pending_review("p1"))

        # 接受待审稿后，空 links=[] 必须生效，不能复活旧断链！
        W.accept_pending_review("p1")
        self.assertEqual(W.index_map()["p1"]["links"], [])
        self.assertFalse(W.has_pending_review("p1"))

    def test_no_duplicate_references_block_on_persist_and_pending(self):
        W.save_research_page(
            "p-ref", "concept", "重复引用测试", "测试问题",
            "## 第一节\n\n正文段落 [1]。\n\n---\n\n## 第二节\n\n正常分隔线后的正文。",
            ["K1"], generated_by="gpt-test", by_agent=True,
        )
        full_md = W.get_page("p-ref")["markdown"]
        # 故意把完整渲染后的 Markdown（外加再叠一层参考来源和尾注）传回 update_page
        dirty_content = (
            full_md
            + "\n\n---\n\n**参考来源**（可回溯到论文页码）：\n\n1. 重复条目\n\n"
            + "*（本页为本地综合，生成于 2026-08-20 · 基于 1 篇 · 模型 gpt；可能已过时，请以原文为准。）*"
        )
        W.update_page("p-ref", content=dirty_content, sources=["K1"], mode="replace", by_agent=True)
        md1 = W.page_path("p-ref", "concept").read_text(encoding="utf-8")
        self.assertEqual(md1.count("**参考来源**"), 1)
        self.assertEqual(md1.count("本页为本地综合，生成于"), 1)
        self.assertIn("## 第二节", md1)

        # 已核验页的待审稿路径同样必须剥除重复参考来源块
        W.set_verified("p-ref", True)
        W.update_page("p-ref", content=dirty_content + "\n", sources=["K1", "K2"], mode="replace", by_agent=True)
        pending_md = W.pending_page_path("p-ref", "concept").read_text(encoding="utf-8")
        self.assertEqual(pending_md.count("**参考来源**"), 1)
        self.assertEqual(pending_md.count("本页为本地综合，生成于"), 1)
        self.assertIn("## 第二节", pending_md)

    def test_get_pending_review_and_get_page_include_pending(self):
        W.save_research_page("p-rev", "concept", "待审测试", "待审问题", "## 原文\n\n旧判断 [1]", ["K1"], by_agent=True)
        W.set_verified("p-rev", True)
        self.assertIsNone(W.get_pending_review("p-rev"))
        no_pend = W.get_page("p-rev", include_pending=True)
        self.assertEqual(no_pend["pending_body"], "")
        self.assertIsNone(no_pend["pending_meta"])
        self.assertIsNone(no_pend["pending_diff"])

        W.update_page("p-rev", content="## 原文\n\n更新后的判断 [1][2]", sources=["K1", "K2"],
                      generated_by="agent-new", by_agent=True)
        pr = W.get_pending_review("p-rev")
        self.assertIsNotNone(pr)
        self.assertTrue(pr["has_pending"])
        self.assertIn("更新后的判断", pr["pending_body"])
        self.assertEqual(pr["pending_meta"]["id"], "p-rev")
        self.assertIn("更新后的判断", pr["pending_diff"]["body_diff"])
        self.assertGreaterEqual(pr["age_days"], 0.0)

        pg = W.read_page("p-rev", include_pending=True)
        self.assertEqual(pg["pending_body"], pr["pending_body"])
        self.assertEqual(pg["pending_meta"]["generated_by"], "agent-new")
        self.assertEqual(pg["pending_diff"]["sources_added"], ["K2"])

    def test_propose_updates_uses_search_wiki_only_threshold_and_fallback(self):
        W.save_research_page("concept-diversion", "concept", "附条件不起诉", "附条件不起诉",
                             "制度分析 [1]", ["K1"], by_agent=True)
        W.save_research_page("concept-other", "concept", "民事合同", "民事合同",
                             "无关内容 [1]", ["K1"], by_agent=True)

        # 1) search_wiki_only 召回：高分过阈值入选 update，低分噪声被过滤
        self.retriever_mock.search_wiki_only = mock.Mock(return_value=[
            {"page_id": "concept-diversion", "title": "附条件不起诉", "kind": "concept",
             "score": 0.78, "theme": "少年司法", "score_type": "cosine"},
            {"page_id": "concept-other", "title": "民事合同", "kind": "concept",
             "score": 0.12, "theme": "", "score_type": "cosine"},
        ])
        res = W.propose_updates("K2", topk=8)
        self.assertEqual(res["search_channel"], "wiki_only")
        self.assertEqual(res["recommendation"], "update")
        self.assertEqual([x["id"] for x in res["affected"]], ["concept-diversion"])
        self.assertAlmostEqual(res["affected"][0]["score"], 0.78)

        # 2) 全低于阈值 → 归类为 new_page
        self.retriever_mock.search_wiki_only = mock.Mock(return_value=[
            {"page_id": "concept-other", "title": "民事合同", "kind": "concept",
             "score": -2.5, "theme": "", "score_type": "rerank_local"},
        ])
        res_new = W.propose_updates("K2", topk=8)
        self.assertEqual(res_new["recommendation"], "new_page")
        self.assertEqual(res_new["n_affected"], 0)

        # 3) search_wiki_only 抛错时优雅回退旧 R.search 路径
        self.retriever_mock.search_wiki_only = mock.Mock(side_effect=RuntimeError("boom"))
        self.retriever_mock.search = mock.Mock(return_value=[
            {"is_wiki": True, "key": "concept-diversion", "score": 3.2},
        ])
        res_fb = W.propose_updates("K2", topk=8)
        self.assertEqual(res_fb["search_channel"], "fallback_search")
        self.assertEqual([x["id"] for x in res_fb["affected"]], ["concept-diversion"])

    def test_lint_pending_fix_awareness_external_sources_unthemed_and_age_days(self):
        # 1) 建两页：p-ok（有主题）和 p-fix（已核验、无主题、有断链、正文断链、stale）
        W.save_research_page("p-ok", "concept", "正常页", "正常页", "正文 [1]", ["K1"], by_agent=True)
        W.set_page_theme("p-ok", "少年司法")

        W.save_research_page("p-fix", "concept", "待修页", "待修页",
                             "正文引用 [[missing-target]] [1]", ["K1"], by_agent=True)
        W.set_links("p-fix", ["p-ok"], by_agent=False)
        # 人工注入一条断链 + stale 后核验
        idx = W.load_index()
        for p in idx["pages"]:
            if p["id"] == "p-fix":
                p["links"] = ["ghost-link"]
        W._save_index(idx)
        W.set_stale("p-fix", True, "旧观点")
        W.set_verified("p-fix", True)

        # 2) 建一页仅带 external_sources 的 digest 页（不应落入阻断 no_sources）
        W.save_research_page(
            "digest-official", "digest", "官方数据汇编", "官方数据",
            "## 数据\n\n来自最高法工作报告。",
            sources=[], by_agent=True,
            external_sources=[{"title": "最高法2024工作报告", "url": "https://www.court.gov.cn/"}],
        )
        W.set_links("digest-official", ["p-ok"], by_agent=False)

        # 3) Agent 对 p-fix 提交修复待审稿（清掉断链、修好正文断链、补有效互链并更新正文）
        W.update_page("p-fix", content="## 修订结论\n\n已改引 [[p-ok]] 并更新 [1]",
                      sources=["K1"], links=["p-ok"], by_agent=True, generated_by="agent-fix")
        # 把待审稿时间调回 5 天前，验证 age_days 计算
        p_path = W.pending_page_path("p-fix", "concept")
        old_ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 5 * 86400))
        txt = p_path.read_text(encoding="utf-8")
        p_path.write_text(txt.replace(W._parse_frontmatter(txt)["generated_at"], old_ts, 1), encoding="utf-8")

        report = W.lint()
        # external_sources 不触发 no_sources，只在 external_only_sources 提示
        self.assertEqual(report["issues"]["no_sources"], [])
        self.assertEqual([x["id"] for x in report["external_only_sources"]], ["digest-official"])

        # p-fix 的 broken_link / body_broken_link / stale 均应标 fix_pending_review=True
        for key in ("broken_link", "body_broken_link", "stale"):
            items = report["issues"][key]
            self.assertEqual(len(items), 1, key)
            self.assertTrue(items[0].get("has_pending_review"), key)
            self.assertTrue(items[0].get("fix_pending_review"), key)
        self.assertEqual(report["pending_fixed_issues"], 3)
        self.assertEqual(report["actionable_issues"], report["n_issues"] - 3)

        # unthemed_pages 应含未设主题的 p-fix 和 digest-official，不含已设主题的 p-ok
        self.assertIn("p-fix", report["unthemed_pages"])
        self.assertIn("digest-official", report["unthemed_pages"])
        self.assertNotIn("p-ok", report["unthemed_pages"])

        # pending_reviews 含滞留天数 age_days ≈ 5
        self.assertEqual(len(report["pending_reviews"]), 1)
        pr = report["pending_reviews"][0]
        self.assertEqual(pr["id"], "p-fix")
        self.assertGreaterEqual(pr["age_days"], 4.9)

    def test_paper_keys_includes_statute_store_metadata_realtime(self):
        stat_key = "STAT-ABCDEF12345678"
        sdir = self.statutes_dir / stat_key
        sdir.mkdir(parents=True)
        (sdir / "body.md").write_text("# 中华人民共和国预防未成年人犯罪法\n\n第一条 立法目的。\n", encoding="utf-8")
        (sdir / "metadata.json").write_text(json.dumps({
            "key": stat_key,
            "title": "中华人民共和国预防未成年人犯罪法",
            "issuing_authority": "全国人民代表大会常务委员会",
            "statute_version_label": "2020年修订",
            "effective_date": "2021-06-01",
        }, ensure_ascii=False), encoding="utf-8")

        keys = W._paper_keys()
        self.assertIn(stat_key, keys)
        # 立即可挂进综述页来源，不必等 papers.jsonl 刷新
        meta = W.save_research_page("concept-stat", "concept", "罪错分级干预", "罪错分级",
                                    "依法实行分级干预 [1]。", [stat_key], by_agent=True)
        self.assertEqual(meta["sources"][0]["key"], stat_key)
        self.assertIn("预防未成年人犯罪法", meta["sources"][0]["citation"])


class RetrieverBatch1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = dict(R.STATE)
        self.old_m = dict(R.M)
        self.old_memo = dict(GS._MEMO)
        self.old_memo_loaded = GS._MEMO_LOADED

    def tearDown(self):
        R.STATE.clear()
        R.STATE.update(self.old_state)
        R.M.clear()
        R.M.update(self.old_m)
        GS._MEMO = self.old_memo
        GS._MEMO_LOADED = self.old_memo_loaded
        self.tmp.cleanup()

    def test_search_wiki_only_filters_wiki_rows_without_anti_wiki_penalty(self):
        # 建真实临时 LanceDB 表：混入 30 条论文切块 + 2 条 wiki 行（其中 1 条是 stale + unverified answer 页）
        db = lancedb.connect(str(Path(self.tmp.name) / "lancedb"))
        rows = []
        for i in range(30):
            rows.append({
                "chunk_id": f"P{i}::p1", "key": f"P{i}", "page": 1, "heading": "",
                "text": "附条件不起诉考察期实证研究论文段落", "parent_text": "",
                "title": f"论文{i}", "author": "作者", "year": "2024", "journal": "中国法学",
                "issn": "", "doi": "", "langid": "zh", "journal_tier": "CLSCI",
                "row_type": "chunk", "itemtype": "journalArticle", "official_pages": "",
                "has_pdf": True, "ingested_at": "2026-08-01",
                "vector": [1.0, 0.0, 0.0, 0.0],
            })
        rows.append({
            "chunk_id": "answer-stale::wiki", "key": "answer-stale", "page": None, "heading": "附条件不起诉综述",
            "text": "附条件不起诉考察期与社会调查制度综述", "parent_text": "",
            "title": "附条件不起诉综述", "author": "", "year": "", "journal": "",
            "issn": "", "doi": "", "langid": "zh", "journal_tier": "",
            "row_type": "wiki", "itemtype": "wiki", "official_pages": "",
            "has_pdf": False, "ingested_at": "2026-08-01",
            "vector": [0.99, 0.14, 0.0, 0.0],
        })
        rows.append({
            "chunk_id": "concept-other::wiki", "key": "concept-other", "page": None, "heading": "行政处罚时效",
            "text": "行政处罚追责时效制度", "parent_text": "",
            "title": "行政处罚时效", "author": "", "year": "", "journal": "",
            "issn": "", "doi": "", "langid": "zh", "journal_tier": "",
            "row_type": "wiki", "itemtype": "wiki", "official_pages": "",
            "has_pdf": False, "ingested_at": "2026-08-01",
            "vector": [0.0, 0.0, 1.0, 0.0],
        })
        tbl = db.create_table("chunks", rows)

        class _FakeEmbed:
            def encode(self, texts, max_length=256):
                return np.asarray([[1.0, 0.0, 0.0, 0.0] for _ in texts], dtype=np.float32)

        class _FakeRerank:
            def scores(self, _q, texts):
                return [8.5 if "附条件不起诉" in t else -1.2 for t in texts]

        R.STATE.update({"ready": True, "mode": "full", "retrieval_loaded": True, "active_retrievals": 0})
        R.M.clear()
        R.M.update({
            "tbl": tbl,
            "embed": _FakeEmbed(),
            "rerank": _FakeRerank(),
            "wiki": {
                "answer-stale": {"id": "answer-stale", "title": "附条件不起诉综述", "kind": "answer",
                                 "theme": "少年司法", "stale": True, "by_agent": True, "verified_at": ""},
                "concept-other": {"id": "concept-other", "title": "行政处罚时效", "kind": "concept",
                                  "theme": "行政法", "stale": False, "by_agent": False, "verified_at": "2026-08-01"},
            },
        })
        with mock.patch("settings.is_api", return_value=False):
            hits = R.search_wiki_only("附条件不起诉考察期", topk=5)

        # 只召回 wiki 行，绝不含 P0..P29 论文行；且 stale+unverified answer 页不吃反综述降权（保持原始 8.5 分）
        self.assertEqual([h["page_id"] for h in hits], ["answer-stale", "concept-other"])
        self.assertAlmostEqual(hits[0]["score"], 8.5, places=3)
        self.assertEqual(hits[0]["theme"], "少年司法")
        self.assertEqual(hits[0]["kind"], "answer")
        self.assertEqual(hits[0]["score_type"], "rerank_local")

        # 空库 / 无 wiki 行时安全返回 []
        R.M.clear()
        R.STATE.update({"ready": False, "mode": None, "retrieval_loaded": False})
        with mock.patch("wiki_store.index_map", return_value={}):
            self.assertEqual(R.search_wiki_only("附条件不起诉"), [])

    def test_unified_grading_labels_across_full_light_and_similar(self):
        # 构造真实期刊 + 法源 + field_focus 刊
        papers = {
            "K_TOP3": {"key": "K_TOP3", "itemtype": "journalArticle", "title": "中国法学论文",
                       "journal": "中国法学", "issn": "1003-1707", "journal_tier": "CLSCI", "has_pdf": True},
            "K_FOCUS": {"key": "K_FOCUS", "itemtype": "journalArticle", "title": "少年犯罪研究",
                        "journal": "青少年犯罪问题", "issn": "1006-1509", "journal_tier": "普刊", "has_pdf": True},
            "K_LAW": {"key": "K_LAW", "itemtype": "statute", "title": "未成年人保护法",
                      "journal": "", "journal_tier": "未知", "has_pdf": False},
        }
        R.M.clear()
        R.M.update({
            "papers": papers,
            "wiki": {},
            "statute_status": {},
            "rerank": SimpleNamespace(scores=lambda _q, ts: [float(len(ts) - i) for i in range(len(ts))]),
        })
        # 1) search_full：旧表行里 journal_tier 是旧离散标签，但 papers.jsonl 有最新题录
        full_rows = {
            "K_TOP3::p1": {"chunk_id": "K_TOP3::p1", "key": "K_TOP3", "row_type": "chunk",
                           "title": "中国法学论文", "journal": "", "journal_tier": "未知", "text": "t1"},
            "K_FOCUS::p1": {"chunk_id": "K_FOCUS::p1", "key": "K_FOCUS", "row_type": "chunk",
                            "title": "少年犯罪研究", "journal": "青少年犯罪问题", "journal_tier": "普刊", "text": "t2"},
            "K_LAW::p1": {"chunk_id": "K_LAW::p1", "key": "K_LAW", "row_type": "chunk",
                          "title": "未成年人保护法", "journal": "", "journal_tier": "未知", "text": "t3"},
        }
        with mock.patch("settings.discipline", return_value="law_personal"), \
                mock.patch.object(R, "dense_search", return_value=list(full_rows)), \
                mock.patch.object(R, "bm25_search", return_value=list(full_rows)), \
                mock.patch.object(R, "fetch_records", return_value=full_rows):
            full_out = R.search_full("未成年人", 5, "relevance")
        by_key = {x["key"]: x for x in full_out}
        self.assertEqual(by_key["K_TOP3"]["objective_label"], "三大刊")
        self.assertEqual(by_key["K_TOP3"]["band"], "authority")
        self.assertEqual(by_key["K_TOP3"]["band_name"], "权威")
        self.assertEqual(by_key["K_TOP3"]["journal_tier"], "三大刊")

        self.assertEqual(by_key["K_FOCUS"]["objective_label"], "领域裁定·顶级")
        self.assertEqual(by_key["K_FOCUS"]["band"], "top")
        self.assertEqual(by_key["K_FOCUS"]["band_name"], "顶级")
        self.assertEqual(by_key["K_FOCUS"]["journal_tier"], "领域裁定·顶级")
        self.assertIn("未命中核心目录", by_key["K_FOCUS"]["underlying_objective_label"])

        self.assertEqual(by_key["K_LAW"]["objective_label"], "法源")
        self.assertEqual(by_key["K_LAW"]["band"], "top")
        self.assertEqual(by_key["K_LAW"]["journal_tier"], "法源")

        # 2) search_light 同样统一
        R.M["meta_ids"] = ["K_TOP3", "K_FOCUS", "K_LAW"]
        R.M["meta_bm25"] = SimpleNamespace(retrieve=lambda _t, k: ([[0, 1, 2]], [[5.0, 4.0, 3.0]]))
        with mock.patch("settings.discipline", return_value="law_personal"):
            light_out = R.search_light("未成年人", 3, "relevance")
        l_by_key = {x["key"]: x for x in light_out}
        self.assertEqual(l_by_key["K_FOCUS"]["objective_label"], "领域裁定·顶级")
        self.assertEqual(l_by_key["K_FOCUS"]["band_name"], "顶级")
        self.assertEqual(l_by_key["K_FOCUS"]["journal_tier"], "领域裁定·顶级")
        self.assertFalse(l_by_key["K_FOCUS"]["is_wiki"])

        # 3) neighbors (similar) 同样统一
        db = lancedb.connect(str(Path(self.tmp.name) / "sim_db"))
        sim_tbl = db.create_table("chunks", [
            {"chunk_id": "K_TOP3::p1", "key": "K_TOP3", "page": 1, "heading": "", "text": "t1",
             "parent_text": "", "title": "中国法学论文", "author": "", "year": "2024", "journal": "中国法学",
             "issn": "1003-1707", "doi": "", "langid": "zh", "journal_tier": "CLSCI", "row_type": "chunk",
             "itemtype": "journalArticle", "official_pages": "", "has_pdf": True, "ingested_at": "",
             "vector": [1.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "K_FOCUS::p1", "key": "K_FOCUS", "page": 1, "heading": "", "text": "t2",
             "parent_text": "", "title": "少年犯罪研究", "author": "", "year": "2024", "journal": "青少年犯罪问题",
             "issn": "1006-1509", "doi": "", "langid": "zh", "journal_tier": "普刊", "row_type": "chunk",
             "itemtype": "journalArticle", "official_pages": "", "has_pdf": True, "ingested_at": "",
             "vector": [0.95, 0.1, 0.0, 0.0]},
        ])
        R.STATE.update({"ready": True, "mode": "full", "retrieval_loaded": True, "active_retrievals": 0})
        R.M["tbl"] = sim_tbl
        with mock.patch("settings.discipline", return_value="law_personal"):
            sim_out = R.neighbors("K_TOP3", topk=5)
        self.assertEqual(len(sim_out), 1)
        self.assertEqual(sim_out[0]["objective_label"], "领域裁定·顶级")
        self.assertEqual(sim_out[0]["band"], "top")
        self.assertEqual(sim_out[0]["band_name"], "顶级")
        self.assertEqual(sim_out[0]["journal_tier"], "领域裁定·顶级")


class GradingTransparencyBatch1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = os.environ.get("LOCALKB_DATA")
        os.environ["LOCALKB_DATA"] = self.tmp.name
        GS._MEMO = {}
        GS._MEMO_LOADED = True
        GS._SIG_CACHE = None
        GS._CATALOG_EDITIONS_CACHE = {"key": None, "summary": None}
        JG.reload()

    def tearDown(self):
        if self.old_data is None:
            os.environ.pop("LOCALKB_DATA", None)
        else:
            os.environ["LOCALKB_DATA"] = self.old_data
        GS._MEMO = {}
        GS._SIG_CACHE = None
        GS._CATALOG_EDITIONS_CACHE = {"key": None, "summary": None}
        JG.reload()
        self.tmp.cleanup()

    def test_field_focus_exposes_underlying_objective_label_and_catalogs(self):
        # 1) 未命中核心目录的出厂 field_focus 刊
        no_core = GS.evaluate_paper(
            {"itemtype": "journalArticle", "title": "文", "journal": "青少年犯罪问题", "issn": "1006-1509"},
            discipline="law_personal",
        )
        self.assertEqual(no_core["band"], "top")
        self.assertEqual(no_core["objective_label"], "领域裁定·顶级")
        self.assertEqual(no_core["underlying_catalogs"], [])
        self.assertEqual(no_core["underlying_objective_label"], "仅本地重点加权，未命中核心目录")
        self.assertEqual(no_core["objective_label_display"], "领域裁定·顶级〔仅本地重点加权，未命中核心目录〕")

        # 2) 同时命中 CSSCI 来源目录的 field_focus 刊
        jdir = Path(self.tmp.name) / "journals"
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "field_focus.json").write_text(json.dumps({
            "_meta": {"catalog": "field_focus", "version": "2026-test"},
            "journals": [
                {"name": "法律适用", "issn": "", "level": "权威"},
                {"name": "青少年犯罪问题", "issn": "1006-1509", "level": "顶级"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        GS._MEMO = {}
        GS._SIG_CACHE = None
        JG.reload()

        with_cssci = GS.evaluate_paper(
            {"itemtype": "journalArticle", "title": "文", "journal": "法律适用"},
            discipline="law_personal",
        )
        self.assertEqual(with_cssci["band"], "authority")
        self.assertEqual(with_cssci["objective_label"], "领域裁定·权威")
        self.assertEqual(with_cssci["underlying_objective_label"], "CSSCI来源")
        self.assertEqual(with_cssci["objective_label_display"], "领域裁定·权威〔CSSCI来源〕")
        self.assertTrue(any(c["catalog"] == "cssci" for c in with_cssci["underlying_catalogs"]))
        self.assertEqual(with_cssci["explain"]["underlyingWinner"]["catalog"], "cssci")

        # 3) 兼容旧 memo（不含 underlying_* 字段）时，_localized 仍应自动补全
        legacy_cached = dict(with_cssci)
        for k in ("underlying_catalogs", "underlying_objective_label", "objective_label_display"):
            legacy_cached.pop(k, None)
        localized = GS._localized(legacy_cached, "law_personal")
        self.assertEqual(localized["underlying_objective_label"], "CSSCI来源")
        self.assertEqual(localized["objective_label_display"], "领域裁定·权威〔CSSCI来源〕")

    def test_overview_and_catalog_editions_expose_versions_sources_and_dates(self):
        editions = GS.catalog_editions("law_personal")
        by_cat = {x["catalog"]: x for x in editions}
        self.assertIn("cssci", by_cat)
        self.assertIn("ssci", by_cat)
        self.assertIn("tssci_law", by_cat)
        self.assertTrue(by_cat["cssci"]["edition"])
        self.assertTrue(by_cat["cssci"]["source"])
        self.assertTrue(by_cat["cssci"]["last_checked"])
        self.assertTrue(by_cat["cssci"]["active_in_discipline"])
        self.assertTrue(by_cat["field_focus"]["active_in_discipline"])

        std_by_cat = {x["catalog"]: x for x in GS.catalog_editions("law")}
        self.assertFalse(std_by_cat["field_focus"]["active_in_discipline"])

        with mock.patch.object(GS, "_requested_disc", return_value="law_personal"):
            ov = GS.overview({})
        self.assertIn("catalog_editions", ov)
        self.assertIn("catalog_summary", ov)
        self.assertGreater(len(ov["catalog_editions"]), 10)
        self.assertTrue(ov["catalog_summary"]["last_checked"])


class DedicatedBrowserBatch1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.exe = self.root / "Chrome" / "chrome.exe"
        self.exe.parent.mkdir()
        self.exe.touch()
        self.profile = self.data / "browser_profile"
        self.profile.mkdir()
        self.cfg = {
            "schema": 1,
            "executable": str(self.exe),
            "user_data_dir": str(self.profile),
            "port": 49321,
        }
        self.file = self.data / "dedicated_browser.json"
        self.home_html = self.root / "submission_home.html"
        self.home_html.write_text("<html><body>home</body></html>", encoding="utf-8")
        self.stack = ExitStack()
        for name, value in (
            ("CONFIG_FILE", self.file),
            ("PROFILE_DIR", self.profile),
            ("LOCK_FILE", self.data / "dedicated_browser.lock"),
        ):
            self.stack.enter_context(mock.patch.object(DB, name, value))
        for name in ("_listener_pids", "_process", "_processes", "_version", "_cdp"):
            self.stack.enter_context(mock.patch.object(DB, name, side_effect=AssertionError("未隔离访问: " + name)))
        self.stack.enter_context(mock.patch.object(DB, "legacy_configuration", return_value=None))

    def tearDown(self):
        self.stack.close()
        self.tmp.cleanup()

    def _save_cfg(self, extra=None):
        cfg = {**self.cfg, **(extra or {})}
        self.file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        return cfg

    def test_startup_page_validation_accepts_safe_and_rejects_unsafe(self):
        self._save_cfg()
        # 接受本地 .html 绝对路径、https、http、本机 file://*.html
        r1 = DB.set_options(startup_page=str(self.home_html))
        self.assertEqual(r1["startup_page"], str(self.home_html))
        r2 = DB.set_options(startup_page="https://kns.cnki.net/kns8s/")
        self.assertEqual(r2["startup_page"], "https://kns.cnki.net/kns8s/")
        r3 = DB.set_options(startup_page="http://127.0.0.1:8770/")
        self.assertEqual(r3["startup_page"], "http://127.0.0.1:8770/")
        r4 = DB.set_options(startup_page=self.home_html.resolve().as_uri())
        self.assertTrue(r4["startup_page"].lower().endswith(".html"))

        # 拒绝不安全协议与非 .html 文件
        bad_values = [
            "javascript:alert(1)",
            "JAVASCRIPT:void(0)",
            "data:text/html,<h1>x</h1>",
            "vbscript:msgbox(1)",
            "chrome://settings",
            "edge://settings",
            "file:///C:/Windows/win.ini",
            "file://evil-host/share/page.html",
            str(self.root / "secret.txt"),
            "relative/page.html",
            str(self.root / ".." / "escape.html"),
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                with self.assertRaises(DB.BrowserError):
                    DB.set_options(startup_page=bad)

        # 清空启动主页
        cleared = DB.set_options(startup_page="")
        self.assertEqual(cleared["startup_page"], "")

    def test_open_start_page_waits_restore_and_deduplicates_ignoring_hash(self):
        self._save_cfg({"startup_page": str(self.home_html)})
        uri = self.home_html.resolve().as_uri()
        calls = []

        def fake_cdp(cfg, method, params=None):
            calls.append((method, params))
            if method == "Target.getTargets":
                # 第 1 次空（Chrome 仍在恢复会话），第 2 次恢复出带 #hash 的首页标签
                if sum(1 for m, _ in calls if m == "Target.getTargets") == 1:
                    return {"targetInfos": []}
                return {"targetInfos": [{"type": "page", "targetId": "T-EXISTING", "url": uri + "#tab=pending"}]}
            return {"targetId": "T-NEW"}

        with mock.patch.object(DB, "_verify", side_effect=[None, 8888, 8888]), \
                mock.patch.object(DB, "_profile_processes", return_value=[]), \
                mock.patch.object(DB, "_cdp", side_effect=fake_cdp), \
                mock.patch.object(DB, "_show_window", return_value=True), \
                mock.patch.object(DB.time, "sleep"), \
                mock.patch.object(DB.subprocess, "Popen"):
            got = DB.open_browser(foreground=True)

        self.assertTrue(got["ok"])
        self.assertIsNotNone(got["start_page"])
        self.assertTrue(got["start_page"]["reused"])
        self.assertEqual(got["start_page"]["target_id"], "T-EXISTING")
        self.assertFalse(any(m == "Target.createTarget" for m, _ in calls))
        self.assertTrue(any(m == "Target.activateTarget" for m, _ in calls))

        # 若无匹配标签，则新开启动主页（支持 https 网址）
        DB.set_options(startup_page="https://example.org/portal")
        calls.clear()
        with mock.patch.object(DB, "_verify", return_value=8888), \
                mock.patch.object(DB, "_cdp", side_effect=lambda cfg, m, p=None: (
                    {"targetInfos": [{"type": "page", "targetId": "T-OTHER", "url": "https://other.org/"}]}
                    if m == "Target.getTargets" else {"targetId": "T-CREATED"}
                )) as cdp_mock, \
                mock.patch.object(DB, "_show_window", return_value=True):
            got2 = DB.open_browser(foreground=True)
        self.assertFalse(got2["start_page"]["reused"])
        self.assertEqual(got2["start_page"]["target_id"], "T-CREATED")
        self.assertTrue(any(c.args[1] == "Target.createTarget" for c in cdp_mock.call_args_list))

    def test_get_config_and_set_options_preserved_across_settings_reset(self):
        unconf = DB.get_config()
        self.assertFalse(unconf["configured"])
        self.assertFalse(unconf["allow_agent_launch"])
        self.assertEqual(unconf["startup_page"], "")
        with self.assertRaises(DB.BrowserError):
            DB.set_options(allow_agent_launch=True)

        self._save_cfg()
        DB.set_options(startup_page=str(self.home_html), allow_agent_launch=True)
        cfg_before = DB.get_config()
        self.assertTrue(cfg_before["allow_agent_launch"])
        self.assertEqual(cfg_before["startup_page"], str(self.home_html))

        settings_file = self.data / "settings.json"
        settings_file.write_text('{"backend":"api"}', encoding="utf-8")
        with mock.patch.object(S, "SETTINGS_FILE", settings_file), \
                mock.patch.dict(S._CACHE, {"data": None, "mtime": -1}):
            S.reset()

        cfg_after = DB.get_config()
        self.assertEqual(cfg_after["startup_page"], str(self.home_html))
        self.assertTrue(cfg_after["allow_agent_launch"])
        self.assertEqual(cfg_after["port"], 49321)

    def test_allow_agent_launch_switch_controls_silent_background_launch(self):
        # 1) 默认关闭：by_agent=True 后台未运行时仍禁止启动
        self._save_cfg()
        with mock.patch.object(DB, "_verify", return_value=None), \
                mock.patch.object(DB, "_profile_processes", return_value=[]), \
                mock.patch.object(DB.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(DB.BrowserError, "后台任务不会弹窗"):
                DB.open_browser(foreground=False, by_agent=True)
        launch.assert_not_called()

        # 2) 开启开关后：允许后台静默拉起已绑定实例，不调 _show_window，不抢焦点，带无黑窗与 SW_SHOWMINNOACTIVE
        DB.set_options(allow_agent_launch=True)
        with mock.patch.object(DB, "_verify", side_effect=[None, 9123]), \
                mock.patch.object(DB, "_profile_processes", return_value=[]), \
                mock.patch.object(DB, "_show_window") as show, \
                mock.patch.object(DB.subprocess, "Popen") as launch:
            got = DB.open_browser(foreground=False, by_agent=True)
        self.assertTrue(got["ok"])
        self.assertFalse(got["reused"])
        self.assertFalse(got["activated"])
        self.assertTrue(got["background_launched"])
        self.assertIsNone(got["start_page"])
        show.assert_not_called()
        launch.assert_called_once()
        self.assertEqual(launch.call_args.kwargs["creationflags"], DB.C.SUBPROC_NO_WINDOW)
        if sys.platform == "win32":
            si = launch.call_args.kwargs["startupinfo"]
            self.assertEqual(si.wShowWindow, 7)

        # 3) 即使开启开关，若端口被其他程序占用，仍严格拒启
        with mock.patch.object(DB, "_verify", side_effect=DB.BrowserError("端口被其他程序占用")), \
                mock.patch.object(DB.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(DB.BrowserError, "端口被其他程序占用"):
                DB.open_browser(foreground=False, by_agent=True)
        launch.assert_not_called()

        # 4) 未绑定时即使 by_agent=True 也拒绝后台新建浏览器资料
        self.file.unlink()
        with mock.patch.object(DB.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(DB.BrowserError, "尚未关联专用浏览器"):
                DB.open_browser(foreground=False, by_agent=True)
        launch.assert_not_called()


class SettingsUiBatch1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_file = Path(self.tmp.name) / "settings.json"
        self.stack = ExitStack()
        self.stack.enter_context(mock.patch.object(S, "SETTINGS_FILE", self.settings_file))
        self.stack.enter_context(mock.patch.dict(S._CACHE, {"data": None, "mtime": -1}))

    def tearDown(self):
        self.stack.close()
        self.tmp.cleanup()

    def test_ui_defaults_save_sanitize_dedup_and_reset_preserves_ui(self):
        # 1) 默认值检查
        self.assertEqual(
            S.DEFAULT["ui"],
            {"brand_guide_tip_seen": False, "hidden_workflows": [], "workflow_groups": []},
        )
        self.assertEqual(
            S.ui_conf(),
            {"brand_guide_tip_seen": False, "hidden_workflows": [], "workflow_groups": []},
        )

        # 2) 保存、去重、清洗、过滤非法文件名与分组跨组唯一归属
        saved = S.save_ui({
            "brand_guide_tip_seen": True,
            "hidden_workflows": [
                " 综述.md ",
                "综述.md",
                "../escape.md",
                "sub/dir.md",
                r"sub\dir.md",
                "not_markdown.txt",
                "",
                123,
                "论文初稿（通用暂用版）.md",
                "bad<name>.md",
            ],
            "workflow_groups": [
                {
                    "id": "writing",
                    "name": " 论文写作 ",
                    "workflows": ["综述.md", "../bad.md", "综述.md", "论文文字润色.md"],
                    "collapsed": True,
                },
                {
                    "id": "tools",
                    "name": "日常工具",
                    # 综述.md 已归属前一组，非严格模式下自动去重（一技能归一组）
                    "workflows": ["综述.md", "LinuxSearch.md"],
                    "collapsed": False,
                },
                {"id": "empty_name", "name": "   ", "workflows": ["Ref-to-PPTX.md"]},
            ],
        })
        self.assertTrue(saved["brand_guide_tip_seen"])
        self.assertEqual(saved["hidden_workflows"], ["综述.md", "论文初稿（通用暂用版）.md"])
        self.assertEqual(
            saved["workflow_groups"],
            [
                {
                    "id": "writing",
                    "name": "论文写作",
                    "workflows": ["综述.md", "论文文字润色.md"],
                    "collapsed": True,
                },
                {
                    "id": "tools",
                    "name": "日常工具",
                    "workflows": ["LinuxSearch.md"],
                    "collapsed": False,
                },
            ],
        )
        self.assertEqual(S.ui_conf(), saved)

        # 3) strict=True 对非法文件名、空组名或非列表抛 ValueError
        with self.assertRaises(ValueError):
            S.save_ui({"hidden_workflows": ["../evil.md"]}, strict=True)
        with self.assertRaises(ValueError):
            S.save_ui({"hidden_workflows": "综述.md"}, strict=True)
        with self.assertRaises(ValueError):
            S.save_ui({"workflow_groups": [{"name": "   ", "workflows": []}]}, strict=True)
        with self.assertRaises(ValueError):
            S.save_ui({"workflow_groups": [{"name": "坏组", "workflows": ["../evil.md"]}]}, strict=True)

        # 4) reset() 恢复默认设置必须保留 ui 偏好（不重弹新手指引提示，不清空隐藏工作流与分组）
        S.save({"backend": "api"})
        after_reset = S.reset()
        self.assertEqual(after_reset["backend"], "local")
        self.assertTrue(after_reset["ui"]["brand_guide_tip_seen"])
        self.assertEqual(after_reset["ui"]["hidden_workflows"], ["综述.md", "论文初稿（通用暂用版）.md"])
        self.assertEqual(after_reset["ui"]["workflow_groups"], saved["workflow_groups"])
        self.assertEqual(S.ui_conf(), {
            "brand_guide_tip_seen": True,
            "hidden_workflows": ["综述.md", "论文初稿（通用暂用版）.md"],
            "workflow_groups": saved["workflow_groups"],
        })


if __name__ == "__main__":
    unittest.main()
