# -*- coding: utf-8 -*-
"""三方独立复核（Reviewer 1 / 2 / 3）P0 与 P1 问题专项回归测试。"""

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from lxml import etree

SRC = Path(__file__).resolve().parent.parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agent_ws as AW
import chunk as CH
import cite_format as CF
import dedicated_browser as DB
import docx_kit as DK
import draft_gate as DG
import maintenance as MT
import mcp_server as MCP
import page_map as PM
import server as SV
import settings as S
import wiki_store as W
import zotero_fields as ZF


class ReviewFixesTests(unittest.TestCase):
    def test_zotero_fields_http_and_mcp_accept_dict_mapping_and_specs_and_block_ssrf_com_unc(self):
        client = TestClient(SV.app)
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            md = tdp / "draft.md"
            md.write_text("# 标题\n\n正文引用[^1]。\n\n[^1]: 保留说明，张三：《测试论文》，载《法学研究》2025年第1期，第12页。\n", encoding="utf-8")
            src_docx = tdp / "src.docx"
            out_conv = tdp / "conv.docx"
            out_ins = tdp / "ins.docx"
            DK.build_manuscript_docx(md, src_docx)

            # P0-1: convert_footnotes accepts dict mapping cleanly (no 422, real conversion)
            csl = {"id": "K1", "type": "article-journal", "title": "测试论文",
                   "author": [{"family": "张", "given": "三"}], "issued": {"date-parts": [[2025]]}}
            r_conv = client.post("/tools/zotero_fields", json={
                "action": "convert_footnotes",
                "src_docx": str(src_docx),
                "out_docx": str(out_conv),
                "mapping": {"1": [["t", "保留说明，"], ["f", [{"key": "K1", "csl": csl, "locator": "12"}]]]},
            })
            self.assertEqual(r_conv.status_code, 200, r_conv.text)
            j_conv = r_conv.json()
            self.assertTrue(j_conv["ok"])
            self.assertEqual(j_conv["converted_count"], 1)

            # P0-1: insert accepts dict specs with mode/items
            r_ins = client.post("/tools/zotero_fields", json={
                "action": "insert",
                "src_docx": str(src_docx),
                "out_docx": str(out_ins),
                "require_pref": False,
                "specs": {"mode": "endnote", "items": [{"anchor": "正文引用", "key": "K1", "csl": csl, "locator": "12"}]},
            })
            self.assertEqual(r_ins.status_code, 200, r_ins.text)
            self.assertEqual(r_ins.json()["inserted_count"], 1)
            # Check Footnote/Endnote style & noteIndex synced
            with zipfile.ZipFile(out_ins, "r") as z:
                en_xml = z.read("word/endnotes.xml").decode("utf-8")
                self.assertIn("EndnoteText", en_xml)
                self.assertIn('"noteIndex": 1', en_xml)

            # P0-2: SSRF rejected, refresh_com removed, UNC rejected
            r_ssrf = client.post("/tools/zotero_fields", json={
                "action": "check",
                "docx_path": str(src_docx),
                "zotero_api": "http://evil.example.com:23119",
            })
            self.assertEqual(r_ssrf.status_code, 400)
            r_com = client.post("/tools/zotero_fields", json={
                "action": "refresh_com",
                "src_docx": str(src_docx),
                "out_docx": str(tdp / "c.docx"),
            })
            self.assertEqual(r_com.status_code, 400)
            r_unc = client.post("/tools/audit_draft", json={"path": r"\\evil.example.com\share\a.docx"})
            self.assertEqual(r_unc.status_code, 400)

        # MCP schema allows object for mapping and array/object for specs
        z_tool = next(t for t in MCP.TOOLS if t["name"] == "zotero_live_citations")
        self.assertIsNone(MCP._validate_json_value({
            "action": "convert_footnotes",
            "src_docx": "a.docx",
            "out_docx": "b.docx",
            "mapping": {"1": [["t", "x"]]},
        }, z_tool["inputSchema"]))
        self.assertIsNone(MCP._validate_json_value({
            "action": "insert",
            "src_docx": "a.docx",
            "out_docx": "b.docx",
            "specs": {"mode": "footnote", "items": []},
        }, z_tool["inputSchema"]))

    def test_rich_html_parser_pops_span_and_handles_normal_and_csl_entry(self):
        plain, segs = ZF._parse_html_to_styled_segments(
            'Smith, <span style="font-style:italic;">Harvard <span style="font-style:normal;">Law</span> Review</span>, Vol. 138 (2025), p. 12.'
        )
        self.assertEqual(plain, "Smith, Harvard Law Review, Vol. 138 (2025), p. 12.")
        self.assertEqual(segs[-1], (", Vol. 138 (2025), p. 12.", {}))
        self.assertTrue(any(t == "Harvard " and st.get("italic") for t, st in segs))
        self.assertTrue(any(t == "Law" and not st.get("italic") for t, st in segs))

    def test_dedicated_browser_blocks_unc_paths(self):
        for bad in (
            r"\\attacker.example\share\evil.html",
            "//attacker.example/share/evil.html",
            r"file:///\\attacker.example\share\evil.html",
        ):
            with self.assertRaises(DB.BrowserError):
                DB._validate_startup_page(bad)

    def test_pagemap_override_frontmatter_and_bool_guard_and_cite_online_first(self):
        with self.assertRaises(ValueError):
            PM._normalize_override_rule({"offset": True})
        with tempfile.TemporaryDirectory() as td:
            ov_file = Path(td) / "pagemap_overrides.json"
            with mock.patch.object(PM, "OVERRIDES_FILE", ov_file):
                PM._OVERRIDES_CACHE["sig"] = None
                PM.set_override("KEY_OV1", {"start_pdf": 3, "start_printed": 1})
                # Frontmatter page 1 must NOT fall through to automatic sidecar
                with mock.patch.object(PM, "_load", return_value={"map": {"1": {"printed": 99, "method": "detected", "conf": 0.9}}}):
                    r1 = PM.printed("KEY_OV1", 1)
                    r3 = PM.printed("KEY_OV1", 3)
                self.assertIsNone(r1["printed"])
                self.assertEqual(r1["method"], "override_unmapped")
                self.assertEqual(r3["printed"], 1)
                self.assertEqual(r3["method"], "override")

        with mock.patch.object(CF, "_printed_display", return_value="网络首发/无正式印刷页"):
            self.assertEqual(CF._locator({"key": "K", "page": 1, "has_pdf": True}), "网络首发/无正式印刷页")

    def test_statute_clause_markdown_heading_and_chapter_reset(self):
        self.assertEqual(CH.normalize_article_query("第17条第3款"), "第17条")
        self.assertEqual(CH.normalize_article_query("第十七条第一款第二项"), "第十七条")
        sliced = SV._slice_statute_articles_from_text(
            "# 测试法\n\n## 第一章 总则\n\n### 第十七条\n第一款正文。\n\n第二款正文。\n"
        )
        self.assertEqual(len(sliced), 1)
        self.assertEqual(sliced[0][0], "第十七条")
        self.assertIn("第二款正文", sliced[0][2])

    def test_docx_kit_anonymize_preserves_abs_media_and_chained_merges_and_en_quotes(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            md = tdp / "m.md"
            md.write_text("# 标题\n\nThe concept of 'rights' and children's protection applies.\n", encoding="utf-8")
            src = tdp / "src.docx"
            DK.build_manuscript_docx(md, src, title="标题")
            # Title shouldn't duplicate
            with zipfile.ZipFile(src, "r") as z:
                doc_xml = z.read("word/document.xml").decode("utf-8")
                self.assertEqual(doc_xml.count("标题"), 1)

            # clean_en should preserve 'rights' and convert children's
            en_out = tdp / "en.docx"
            DK.clean_en_word_traps(src, en_out)
            with zipfile.ZipFile(en_out, "r") as z:
                txt = z.read("word/document.xml").decode("utf-8")
                self.assertIn("'rights'", txt)
                self.assertIn("children\u2019s", txt)

            # anonymize must keep absolute /word/media/kept_abs.png
            abs_src = tdp / "abs_src.docx"
            abs_out = tdp / "abs_out.docx"
            with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(abs_src, "w") as zout:
                for info in zin.infolist():
                    data = zin.read(info.filename)
                    if info.filename == "word/document.xml":
                        data = data.replace(
                            b"</w:body>",
                            b'<w:p><w:r><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                            b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rId99"/></w:r></w:p></w:body>',
                        )
                    elif info.filename == "word/_rels/document.xml.rels":
                        data = data.replace(
                            b"</Relationships>",
                            b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                            b'Target="/word/media/kept_abs.png"/></Relationships>',
                        )
                    zout.writestr(info, data)
                zout.writestr("word/media/kept_abs.png", b"\x89PNG\r\n\x1a\n")
            ares = DK.anonymize_docx(abs_src, abs_out)
            self.assertNotIn("word/media/kept_abs.png", ares["orphan_media_removed"])

            # accept_revisions_selective 3-paragraph chain merge
            rev_src = tdp / "rev_src.docx"
            rev_out = tdp / "rev_out.docx"
            with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(rev_src, "w") as zout:
                for info in zin.infolist():
                    data = zin.read(info.filename)
                    if info.filename == "word/document.xml":
                        body_xml = (
                            b'<w:body>'
                            b'<w:p><w:pPr><w:rPr><w:del w:id="1" w:author="A"/></w:rPr></w:pPr><w:r><w:t>P1</w:t></w:r></w:p>'
                            b'<w:p><w:pPr><w:rPr><w:del w:id="2" w:author="A"/></w:rPr></w:pPr><w:r><w:t>P2</w:t></w:r></w:p>'
                            b'<w:p><w:r><w:t>P3</w:t></w:r></w:p>'
                            b'</w:body>'
                        )
                        root = etree.fromstring(data)
                        old_body = root.find(f"{{{DK.W_NS}}}body")
                        root.remove(old_body)
                        root.append(etree.fromstring(
                            b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                            + body_xml + b'</w:document>'
                        ).find(f"{{{DK.W_NS}}}body"))
                        data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
                    zout.writestr(info, data)
            rres = DK.accept_revisions_selective(rev_src, rev_out)
            self.assertEqual(rres["para_merges"], 2)
            with zipfile.ZipFile(rev_out, "r") as z:
                root = etree.fromstring(z.read("word/document.xml"))
                texts = ["".join(t.text or "" for t in p.iter(f"{{{DK.W_NS}}}t")) for p in root.findall(f".//{{{DK.W_NS}}}p")]
                self.assertEqual(texts, ["P1P2P3"])

    def test_draft_gate_smart_apostrophe_legal_prose_and_en_journal_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            md_cn = Path(td) / "cn.md"
            md_cn.write_text(
                "# 标题\n\n"
                "在未成年人司法中，美国法上的 children\u2019s rights 理念与我国立法存在差异[^1]。\n\n"
                "该项配套规则尚待补充完善，涉案权利属性仍有待确认，有关数据亦待核实。\n\n"
                "[^1]: 参见《中华人民共和国未成年人保护法》[2020年修改]。\n",
                encoding="utf-8",
            )
            res_cn = DG.audit_file(md_cn, mode="submission", profile="cn-law")
            self.assertTrue(res_cn["ok"], res_cn)

            md_en = Path(td) / "en.md"
            md_en.write_text(
                '# Title\n\nSee "Part I".\n\nThis note adds [author\'s emphasis] for clarity.\n',
                encoding="utf-8",
            )
            res_en = DG.audit_file(md_en, mode="submission", profile="en-journal")
            self.assertTrue(res_en["ok"], res_en)

    def test_task_status_negation_and_agent_ws_compaction_and_frontmatter(self):
        self.assertEqual(SV._normalize_task_exec_status("已完成（无缺口）"), "done")
        self.assertEqual(SV._normalize_task_exec_status("已完成（0 失败）"), "done")
        self.assertEqual(SV._normalize_task_exec_status("正常，无异常"), "done")
        self.assertEqual(SV._normalize_task_exec_status("有检索缺口"), "partial")
        self.assertEqual(SV._normalize_task_exec_status("执行失败"), "failed")

        # Frontmatter allows custom YAML list keys & trailing space on opening ---
        fm = AW.parse_workflow_frontmatter("--- \nkind: custom\nactivation: auto_match\ntags:\n  - 法学\n---\n# 标题\n正文\n")
        self.assertEqual(fm["error"], "")

        # Compaction: leading blank lines still protect # title; --- divider doesn't trigger false zero-dup error
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(AW, "base_dir", return_value=Path(td)):
                AW.ensure_scaffold()
                AW.memory_file().write_text(
                    "\n\n# 项目记忆\n\n---\n\n- 保留条目A\n\n---\n\n- 移出条目B\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    AW.compact_memory_entries(source="core", target="log", entry_snippets=["# 项目记忆"])
                cres = AW.compact_memory_entries(source="core", target="log", entry_snippets=["---\n\n- 移出条目B"])
                self.assertTrue(cres["ok"])

        # Settings allows double dots inside workflow name
        self.assertTrue(S.is_valid_workflow_filename("测试..v2.md"))
        self.assertFalse(S.is_valid_workflow_filename("../evil.md"))

    def test_wiki_accept_pending_clears_stale(self):
        import retriever as R
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            wdir = tdp / "wiki"
            with mock.patch.object(W.C, "WIKI_DIR", wdir), \
                    mock.patch.object(W.C, "WIKI_INDEX", wdir / "index.json"), \
                    mock.patch.object(W.C, "WIKI_SCHEMA_MD", wdir / "WIKI.md"), \
                    mock.patch.object(W.C, "WIKI_ANSWERS_DIR", wdir / "answers"), \
                    mock.patch.object(W.C, "WIKI_CONCEPTS_DIR", wdir / "concepts"), \
                    mock.patch.object(W.C, "WIKI_TOPICS_DIR", wdir / "topics"), \
                    mock.patch.object(W.C, "WIKI_DIGEST_DIR", wdir / "digests"), \
                    mock.patch.object(W.C, "WIKI_OUTLINE_DIR", wdir / "outlines"), \
                    mock.patch.object(W.C, "WIKI_ENTITY_DIR", wdir / "entities"), \
                    mock.patch.object(W.C, "WIKI_OVERVIEW_DIR", wdir / "overviews"), \
                    mock.patch.object(W.C, "WIKI_HISTORY_DIR", wdir / ".history"), \
                    mock.patch.object(W, "_paper_keys", return_value={"K1"}), \
                    mock.patch.object(R, "index_wiki_page", return_value=True), \
                    mock.patch.object(W, "_snapshot"):
                W.ensure_scaffold()
                m = W.update_page("topic-stale1", kind="topic", title="过时页测试", content="初始正文内容足够长", sources=["K1"], by_agent=True)
                W.set_verified("topic-stale1")
                W.set_stale("topic-stale1", stale=True, reason="新文献更新")
                W.update_page("topic-stale1", kind="topic", title="过时页测试", content="Agent 刷新后的最新正文内容", sources=["K1"], by_agent=True)
                acc = W.accept_pending_review("topic-stale1")
                self.assertFalse(acc.get("stale"))
                idx_ent = W.index_map()["topic-stale1"]
                self.assertFalse(idx_ent.get("stale"))


if __name__ == "__main__":
    unittest.main()
