# -*- coding: utf-8 -*-
"""波次 1 引擎组核心修复单元测试（覆盖全部 9 项底层模块修复）。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import chunk as CH
import cite_format as CF
import dedup_match as DM
import embed_index as EI
import extract as EX
import legal_lexicon as LX
import page_map as PM
import sac as SAC
import textloc as TL
import textutil as TU


def _make_pdf(pages_specs):
    """用标准 Type1 Helvetica 构造多页真实 PDF。
    pages_specs: list[list[tuple[x, y, size, text]]]（MediaBox 595x842，y=0 底部、y=842 顶部）。"""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    page_refs = []
    next_id = 4
    page_objs = []
    for items in pages_specs:
        pid = next_id
        cid = next_id + 1
        next_id += 2
        page_refs.append(f"{pid} 0 R")
        parts = []
        for x, y, size, txt in items:
            esc = txt.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            parts.append(f"BT /F1 {size} Tf 1 0 0 1 {x} {y} Tm ({esc}) Tj ET")
        stream = "\n".join(parts).encode("latin-1")
        page_objs.append((
            pid,
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {cid} 0 R >>".encode("latin-1"),
            cid,
            f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1") + stream + b"\nendstream",
        ))
    kids = " ".join(page_refs).encode("latin-1")
    objs.append(b"<< /Type /Pages /Kids [" + kids + b"] /Count " + str(len(page_refs)).encode("latin-1") + b" >>")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for _, pbody, _, cbody in page_objs:
        objs.append(pbody)
        objs.append(cbody)

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objs, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("latin-1"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1"))
    return bytes(out)


class ExtractBatch1Tests(unittest.TestCase):
    def test_margin_lines_visual_sort_fixes_reversed_digits(self):
        # 在 PDF 流中故意先写右边的 '5' 再写左边的 '6'，视觉顺序应为 '. 6 5 .'
        pdf = _make_pdf([
            [
                (72, 815, 9, "Law Review 2025 No. 2"),
                (72, 795, 9, "Header Line Two"),
                (72, 775, 9, "Header Line Three"),
                (72, 755, 9, "Header Line Four Extra"),
                (72, 500, 11, "Substantive legal discussion on juvenile diversion and procedural fairness."),
                (300, 40, 10, "5"),
                (290, 40, 10, "6"),
                (280, 40, 10, "."),
                (310, 40, 10, "."),
            ]
        ])
        res = EX._extract_document(pdf, _tries=1, ocr_mode="off")
        pg = res["pages"][0]
        self.assertIn("header_lines", pg)
        self.assertIn("footer_lines", pg)
        self.assertLessEqual(len(pg["header_lines"]), 3)
        self.assertLessEqual(len(pg["footer_lines"]), 3)
        self.assertEqual(pg["header_lines"][0], "Law Review 2025 No. 2")
        # 视觉 x 升序后 '6' 在 '5' 之前，且 page_map 能正确识别为 65
        self.assertIn("6", pg["footer_lines"][-1])
        self.assertLess(pg["footer_lines"][-1].index("6"), pg["footer_lines"][-1].index("5"))
        n, meth = PM._detect_printed(pg["text"], header_lines=pg["header_lines"], footer_lines=pg["footer_lines"])
        self.assertEqual(n, 65)
        self.assertEqual(meth, "detected")

    def test_suspect_text_layer_detection_and_no_false_positives(self):
        # 疑似伪文本层：纯页码、PUA、替换符、控制符、低有效字符密度
        suspects = [
            "· 45 ·",
            "12",
            "第 12 页",
            "Page 12 of 30",
            "Seite 3 von 10",
            "\ue001\ue002\ue003\ue004\ue005\ue006 正文",
            "\ufffd\ufffd\ufffd\ufffd\ufffd法学",
            "\x01\x02\x03\x04\x05\x06 ab",
            "12345 67890 !@#$% ^&*() 999888777 a",
        ]
        for s in suspects:
            with self.subTest(suspect=s[:24]):
                self.assertTrue(EX._is_suspect_text_layer(s))

        # 正常短目录页、封面页、正常英文/德文页不得误判
        healthy = [
            "目 录\n第一章 总论 ................................ 1\n第二章 分论 ................................ 15",
            "刑事法评论\n第 45 卷\n2025",
            "Preface",
            "原生文字",
            "Chapter 1: Youth justice systems balance welfare and accountability.",
            "§ 1 Anwendungsbereich des Jugendgerichtsgesetzes für Jugendliche.",
        ]
        for h in healthy:
            with self.subTest(healthy=h[:24]):
                self.assertFalse(EX._is_suspect_text_layer(h))

    def test_suspect_page_triggers_ocr_or_marks_suspect_when_off(self):
        pdf = _make_pdf([
            [(280, 40, 10, "- 12 -")],   # 仅含页码的伪文本层
        ])
        # ocr_mode="off"：在页级和文档级打标 text_layer_suspect=True
        res_off = EX._extract_document(pdf, _tries=1, ocr_mode="off")
        self.assertTrue(res_off.get("text_layer_suspect"))
        self.assertTrue(res_off["pages"][0].get("text_layer_suspect"))
        self.assertEqual(res_off["pages"][0]["source"], "native")

        # ocr_mode="empty_pages"：触发 OCR，健康结果替代伪文本层
        class _Res:
            txts = ["本文系统分析未成年人司法分流制度的适用边界与改革方向。"]
            scores = [0.95]

        engine = mock.Mock(return_value=_Res())
        res_ocr = EX._extract_document(pdf, _tries=1, ocr_mode="empty_pages", ocr_engine=engine)
        self.assertEqual(engine.call_count, 1)
        self.assertEqual(res_ocr["ocr_pages"], 1)
        self.assertEqual(res_ocr["pages"][0]["source"], "ocr")
        self.assertFalse(res_ocr.get("text_layer_suspect", False))
        self.assertIn("footer_lines", res_ocr["pages"][0])

        # OCR 失败/返回空串时，保留伪文本并打标 text_layer_suspect=True
        empty_engine = mock.Mock(return_value=mock.Mock(txts=[], scores=[]))
        res_fallback = EX._extract_document(pdf, _tries=1, ocr_mode="empty_pages", ocr_engine=empty_engine)
        self.assertTrue(res_fallback.get("text_layer_suspect"))
        self.assertTrue(res_fallback["pages"][0].get("text_layer_suspect"))

    def test_render_pdf_page_png_bytes_dpi_cap_and_readonly(self):
        from PIL import Image
        import io
        pdf = _make_pdf([[(72, 700, 14, "Hello PaperPiggy Page 1")]])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sample.pdf"
            p.write_bytes(pdf)
            before = p.read_bytes()
            png_160 = EX.render_pdf_page_png(p, 1, dpi=160)
            png_300 = EX.render_pdf_page_png(p, 1, dpi=300)
            png_600 = EX.render_pdf_page_png(p, 1, dpi=600)
            self.assertEqual(p.read_bytes(), before)

        self.assertTrue(png_160.startswith(b"\x89PNG\r\n\x1a\n"))
        im160 = Image.open(io.BytesIO(png_160))
        im300 = Image.open(io.BytesIO(png_300))
        im600 = Image.open(io.BytesIO(png_600))
        self.assertGreater(im300.width, im160.width)
        self.assertEqual(im600.size, im300.size)   # dpi 上限 300 生效

        with self.assertRaises(FileNotFoundError):
            EX.render_pdf_page_png(Path(td) / "no_such.pdf", 1)
        with self.assertRaises(ValueError):
            EX.render_pdf_page_png(pdf, 2)
        with self.assertRaises(ValueError):
            EX.render_pdf_page_png(pdf, 0)
        with self.assertRaises(ValueError):
            EX.render_pdf_page_png(pdf, 1, dpi=0)


class PageMapBatch1Tests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.ex_dir = self.root / "extracted"
        self.pm_dir = self.root / "pagemap"
        self.ov_file = self.root / "pagemap_overrides.json"
        self.ex_dir.mkdir()
        self.pm_dir.mkdir()
        PM._MEMO.clear()
        self.patches = [
            mock.patch.object(PM.C, "EXTRACTED", self.ex_dir),
            mock.patch.object(PM.C, "PAGEMAP_DIR", self.pm_dir),
            mock.patch.object(PM, "OVERRIDES_FILE", self.ov_file),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        PM._MEMO.clear()
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()

    def _write_ex(self, stem, pages, official_pages="", key=None):
        rec = {
            "key": key or stem,
            "stem": stem,
            "document_format": "pdf",
            "meta": {"official_pages": official_pages, "fulltext_format": "pdf"},
            "pages": pages,
        }
        (self.ex_dir / f"{stem}.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")

    def test_persistent_overrides_crud_and_priority(self):
        self._write_ex("K_OV", [
            {"page": 1, "text": "正文\n·10·"},
            {"page": 2, "text": "正文\n·11·"},
        ], official_pages="10-11")
        self.assertEqual(PM.printed("K_OV", 1)["printed"], 10)

        # 直接页码映射
        PM.set_override("K_OV", {1: 65, 2: 66}, note="人工核准")
        r1 = PM.printed("K_OV", 1)
        self.assertEqual(r1["printed"], 65)
        self.assertEqual(r1["method"], "override")
        self.assertEqual(r1["conf"], 1.0)
        self.assertEqual(r1["display"], "65")
        self.assertNotIn("推算", r1["display"])
        self.assertEqual(len(PM.list_overrides()), 1)

        # offset 规则
        PM.set_override("K_OFF", {"offset": 100})
        self.assertEqual(PM.printed("K_OFF", 3)["printed"], 103)
        self.assertEqual(PM.printed("K_OFF", 3)["method"], "override")

        # start_pdf + start_printed 规则
        PM.set_override("K_ST", {"start_pdf": 2, "start_printed": 45})
        self.assertEqual(PM.printed("K_ST", 4)["printed"], 47)

        # 清除覆盖后回退到自动映射
        self.assertTrue(PM.clear_override("K_OV"))
        self.assertFalse(PM.clear_override("K_OV"))
        self.assertEqual(PM.printed("K_OV", 1)["printed"], 10)
        self.assertEqual(PM.printed("K_OV", 1)["method"], "detected")

    def test_numeric_bounds_intra_seq_and_no_nonpositive_extrapolation(self):
        # _RE_DOT 和 _RE_BARE 均拒绝 2025 / 0
        self.assertEqual(PM._detect_printed("正文\n·2025·")[0], None)
        self.assertEqual(PM._detect_printed("正文\n-0-")[0], None)
        self.assertEqual(PM._detect_printed("正文\n2025")[0], None)

        # 双数字页脚排除篇内序号 (N) / （N），取通页号
        self.assertEqual(PM._detect_printed("正文\n(2) ·11·"), (11, "detected"))
        self.assertEqual(PM._detect_printed("正文\n（3） 67"), (67, "detected_bare"))
        self.assertEqual(PM._detect_printed("正文\n(2)"), (None, None))

        # 德文 Seite N von M
        self.assertEqual(PM._detect_printed("Seite 14 von 28\nInhalt"), (14, "detected_seite"))

        # 老 JSON 无 header_lines/footer_lines 时扫描页眉[:160]
        self.assertEqual(PM._detect_printed("·88· 法学研究 2025年第2期\n" + "正文" * 200), (88, "detected"))

        # 封面页在印刷第 1 页前：绝不外推出 0 或负数
        self._write_ex("K_NEG", [
            {"page": 1, "text": "封面无页码"},
            {"page": 2, "text": "正文\n·1·"},
            {"page": 3, "text": "正文\n·2·"},
        ])
        r_cover = PM.printed("K_NEG", 1)
        self.assertIsNone(r_cover["printed"])
        self.assertEqual(r_cover["display"], "")
        self.assertEqual(PM.printed("K_NEG", 2)["printed"], 1)

    def test_article_id_anchor_online_first_yuedan_and_jump_page(self):
        # 1) 首页文章编号（含全角括号）强锚定 + 补足 official_pages / issue
        self._write_ex("K_AID", [
            {"page": 1, "text": "文章编号：1000-5099（2025）02-0065-11\n摘要：少年司法分流研究"},
            {"page": 2, "text": "正文内容\n·66·"},
            {"page": 3, "text": "正文内容\n·67·"},
        ], official_pages="")
        doc_aid = PM.build("K_AID", force=True)
        self.assertEqual(doc_aid["article_id_anchor"]["start"], 65)
        self.assertEqual(doc_aid["article_id_anchor"]["count"], 11)
        self.assertEqual(doc_aid["issue"], "2025年第2期")
        self.assertEqual(PM.printed("K_AID", 1)["printed"], 65)
        self.assertEqual(PM.printed("K_AID", 1)["display"], "65")

        # 2) 知网网络首发（无文章编号）
        self._write_ex("K_OF", [
            {"page": 1, "text": "网络首发时间：2025-05-01 10:00\nhttps://link.cnki.net/urlid/11.1234.D.20250501\n正文"},
            {"page": 2, "text": "正文第二页"},
        ])
        r_of = PM.printed("K_OF", 1)
        self.assertTrue(r_of.get("online_first"))
        self.assertIsNone(r_of["printed"])
        self.assertIn("网络首发", r_of["display"])
        # 人工核准覆盖优先级高于网络首发判定
        PM.set_override("K_OF", {1: 12}, note="补录正式版页码")
        self.assertEqual(PM.printed("K_OF", 1)["printed"], 12)
        self.assertEqual(PM.printed("K_OF", 1)["method"], "override")
        PM.clear_override("K_OF")

        # 2b) 首页文章编号校正错误的 official_pages（如 Zotero 误存 1-11）
        self._write_ex("K_FIX_OFF", [
            {"page": 1, "text": "文章编号：1000-5099(2025)02-0065-11\n摘要"},
            {"page": 2, "text": "正文\n·66·"},
            {"page": 3, "text": "正文\n·67·"},
        ], official_pages="1-11")
        self.assertEqual(PM.printed("K_FIX_OFF", 1)["printed"], 65)
        self.assertEqual(PM.printed("K_FIX_OFF", 2)["printed"], 66)

        # 3) 月旦知识库 [～n] 标记
        self._write_ex("K_YD", [
            {"page": 1, "text": "台灣少年事件處理法評析 [～65] 續文 ［～66］"},
        ])
        r_yd = PM.printed("K_YD", 1)
        self.assertEqual(r_yd.get("yuedan_marks"), [65, 66])

        # 4) 文末转页（显式下转 + 纯高置信点号跳跃两种情况）
        self._write_ex("K_JUMP", [
            {"page": 1, "text": "正文\n·65·"},
            {"page": 2, "text": "正文\n·66·"},
            {"page": 3, "text": "正文（下转第 128 页）\n·67·"},
            {"page": 4, "text": "接上页\n·128·"},
        ], official_pages="65-67+128")
        r_j = PM.printed("K_JUMP", 4)
        self.assertEqual(r_j["printed"], 128)
        self.assertEqual(r_j["method"], "detected_jump")
        self.assertEqual(r_j["conf"], 0.9)
        self.assertEqual(r_j["display"], "128")

        self._write_ex("K_JUMP2", [
            {"page": 1, "text": "正文\n·65·"},
            {"page": 2, "text": "正文\n·66·"},
            {"page": 3, "text": "正文\n·67·"},
            {"page": 4, "text": "尾页无下转文字但有高置信点号\n·188·"},
        ])
        r_j2 = PM.printed("K_JUMP2", 4)
        self.assertEqual(r_j2["printed"], 188)
        self.assertEqual(r_j2["method"], "detected_jump")
        self.assertEqual(r_j2["conf"], 0.9)

        # 5) PDF 页数与 official_pages 跨度明显不符且仅靠裸数字：降置信并标原因
        self._write_ex("K_MIS", [
            {"page": 1, "text": "正文\n10"},
            {"page": 2, "text": "正文\n11"},
            {"page": 3, "text": "正文\n12"},
        ], official_pages="10-30")
        doc_mis = PM.build("K_MIS", force=True)
        self.assertEqual(doc_mis["quality"], "low")
        r_mis = PM.printed("K_MIS", 1)
        self.assertLessEqual(r_mis["conf"], 0.6)
        self.assertIn("页码推算", r_mis["display"])
        self.assertIn("跨度", r_mis.get("reason", ""))


class ChunkBatch1Tests(unittest.TestCase):
    def test_sentences_and_to_children_preserve_paragraph_newlines(self):
        src = "第一款内容说明原则。\n第二款内容规定例外。"
        sents = CH.sentences(src)
        self.assertEqual("".join(sents), src)
        children = CH.to_children(src)
        self.assertEqual(len(children), 1)
        self.assertIn("\n", children[0])
        self.assertEqual(children[0], src)

        double_nl = "第一款内容。\n\n第二款内容。"
        self.assertEqual("".join(CH.sentences(double_nl)), double_nl)

    def test_statute_article_split_extended_and_normalize_query(self):
        text = (
            "第一條 總則規定。\n"
            "第26条之2 支条简体测试内容。\n"
            "第二十六条之二 中文支条测试内容。\n"
            "第26-2条 短横线前置支条测试。\n"
            "第26条-2 短横线后置支条测试。\n"
            "第六条の五 日文支条测试内容。\n"
            "第三条例外情形说明（不应误切）。\n"
            "第三条约规定（不应误切）。\n"
            "第三条件说明（不应误切）。\n"
            "§ 1 Anwendungsbereich des Gesetzes.\n"
            "§1a Sonderregelung für Jugendliche.\n"
            "Art. 12 Right to be heard.\n"
            "Article 13 Freedom of expression.\n"
            "Section 14 Youth diversion principles.\n"
        )
        segs = CH.split_statute_articles(text)
        headings = [h for h, _t in segs]
        self.assertEqual(headings, [
            "第一條", "第26条之2", "第二十六条之二", "第26-2条", "第26条-2",
            "第六条の五", "§ 1", "§1a", "Art. 12", "Article 13", "Section 14",
        ])
        # 验证「第三条例外/条约/条件」仍留在第六条の五段内，未被误切
        jp_body = dict(segs)["第六条の五"]
        self.assertIn("第三条例外", jp_body)
        self.assertIn("第三条约", jp_body)
        self.assertIn("第三条件", jp_body)

        # normalize_article_query 公共辅助函数
        self.assertEqual(CH.normalize_article_query("26"), "第26条")
        self.assertEqual(CH.normalize_article_query("26-2"), "第26条之2")
        self.assertEqual(CH.normalize_article_query("第26條之2"), "第26条之2")
        self.assertEqual(CH.normalize_article_query("第26-2条"), "第26条之2")
        self.assertEqual(CH.normalize_article_query("第26条-2"), "第26条之2")
        self.assertEqual(CH.normalize_article_query("第六條の五"), "第六条の五")
        self.assertEqual(CH.normalize_article_query("§1A"), "§ 1a")
        self.assertEqual(CH.normalize_article_query("Article 12"), "Art. 12")
        self.assertEqual(CH.normalize_article_query("Sec. 14"), "Section 14")

    def test_cross_page_statute_continuation_inherits_active_heading(self):
        rec = {
            "key": "STAT_X",
            "meta": {"title": "测试法", "itemtype": "statute", "fulltext_format": "pdf"},
            "pages": [
                {"page": 1, "text": "第一章 总则\n第一条 第一条正文内容比较充分。\n第二条 第二条前半部分在第一页。"},
                {"page": 2, "text": "第二条后半部分跨到第二页且无行首条号。\n第三条 第三条新起内容十分明确。"},
                {"page": 3, "text": "整页都是第三条的延续说明，没有新的行首条号。"},
                {"page": 4, "text": "第二章 附则\n第四条 第四条新章条文内容。"},
            ],
        }
        chunks = CH.chunk_doc(rec)
        p2_chunks = [c for c in chunks if c["page"] == 2]
        self.assertEqual(p2_chunks[0]["heading"], "第二条")
        self.assertIn("跨到第二页", p2_chunks[0]["text"])
        self.assertEqual(p2_chunks[1]["heading"], "第三条")

        p3_chunks = [c for c in chunks if c["page"] == 3]
        self.assertEqual(p3_chunks[0]["heading"], "第三条")

        # 第四页开头「第二章 附则」是纯章节横幅，不得误继承第三条
        p4_banner = [c for c in chunks if c["page"] == 4 and "第二章" in c["text"]]
        for bc in p4_banner:
            self.assertNotEqual(bc["heading"], "第三条")
        p4_art4 = [c for c in chunks if c["page"] == 4 and c["heading"] == "第四条"]
        self.assertTrue(p4_art4)


class TextlocBatch1Tests(unittest.TestCase):
    def test_bm25_prioritization_eliminates_cap_files_blind_spot(self):
        import bm25s
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ex_dir = root / "extracted"
            bm_dir = root / "bm25"
            bm_meta_dir = root / "bm25_meta"
            pm_dir = root / "pagemap"
            ex_dir.mkdir(); bm_dir.mkdir(); bm_meta_dir.mkdir(); pm_dir.mkdir()

            corpus_tokens = []
            bm_ids = []
            # 12 篇文献，目标引文在字母序最后的 z_target 中，远超 cap_files=4
            for i in range(11):
                st = f"a_doc_{i:02d}"
                txt = f"普通民事合同纠纷与商事仲裁管辖第{i}篇讨论内容。"
                (ex_dir / f"{st}.json").write_text(json.dumps({
                    "key": st, "stem": st, "pages": [{"page": 1, "text": txt}],
                }, ensure_ascii=False), encoding="utf-8")
                corpus_tokens.append(TU.tokenize(txt))
                bm_ids.append(f"{st}::p1::c0")

            target_text = "少年司法逆向移送制度在德国与美国具有不同的程序构造特征。"
            (ex_dir / "z_target.json").write_text(json.dumps({
                "key": "z_target", "stem": "z_target",
                "pages": [{"page": 1, "text": target_text}],
            }, ensure_ascii=False), encoding="utf-8")
            corpus_tokens.append(TU.tokenize(target_text))
            bm_ids.append("z_target::p1::c0")

            ret = bm25s.BM25()
            ret.index(corpus_tokens)
            ret.save(str(bm_dir))
            (bm_dir / "bm25_ids.json").write_text(json.dumps(bm_ids, ensure_ascii=False), encoding="utf-8")

            with mock.patch.object(TL.C, "EXTRACTED", ex_dir), \
                    mock.patch.object(TL.C, "BM25_DIR", bm_dir), \
                    mock.patch.object(TL.C, "BM25_META_DIR", bm_meta_dir), \
                    mock.patch.object(TL.C, "PAPERS_JSONL", root / "missing.jsonl"), \
                    mock.patch.object(PM.C, "EXTRACTED", ex_dir), \
                    mock.patch.object(PM.C, "PAGEMAP_DIR", pm_dir):
                res = TL.locate("少年司法逆向移送制度在德国与美国具有不同的程序构造", cap_files=4)
            self.assertEqual(res["n"], 1)
            self.assertEqual(res["matches"][0]["key"], "z_target")
            self.assertEqual(res["total_files"], 12)
            self.assertEqual(res["scanned_files"], 4)
            self.assertTrue(res["truncated"])
            self.assertIn("BM25", res["note"])

            # 仅存在 data/bm25_meta（无 data/bm25）时同样可优先召回 z_target
            ret_m = bm25s.BM25()
            ret_m.index(corpus_tokens)
            ret_m.save(str(bm_meta_dir))
            (bm_meta_dir / "bm25_meta_ids.json").write_text(
                json.dumps([cid.split("::", 1)[0] for cid in bm_ids], ensure_ascii=False),
                encoding="utf-8",
            )
            empty_bm_dir = root / "empty_bm25"
            empty_bm_dir.mkdir()
            with mock.patch.object(TL.C, "EXTRACTED", ex_dir), \
                    mock.patch.object(TL.C, "BM25_DIR", empty_bm_dir), \
                    mock.patch.object(TL.C, "BM25_META_DIR", bm_meta_dir), \
                    mock.patch.object(TL.C, "PAPERS_JSONL", root / "missing.jsonl"), \
                    mock.patch.object(PM.C, "EXTRACTED", ex_dir), \
                    mock.patch.object(PM.C, "PAGEMAP_DIR", pm_dir):
                res_m = TL.locate("少年司法逆向移送制度在德国与美国具有不同的程序构造", cap_files=4)
            self.assertEqual(res_m["n"], 1)
            self.assertEqual(res_m["matches"][0]["key"], "z_target")

    def test_cross_page_sliding_window_and_printed_range(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ex_dir = root / "extracted"
            pm_dir = root / "pagemap"
            ov_file = root / "overrides.json"
            ex_dir.mkdir(); pm_dir.mkdir()
            PM._MEMO.clear()
            (ex_dir / "K_CP.json").write_text(json.dumps({
                "key": "K_CP", "stem": "K_CP", "document_format": "pdf",
                "meta": {"official_pages": "15-16", "fulltext_format": "pdf"},
                "pages": [
                    {"page": 1, "text": "前文省略。" * 50 + "附条件不起诉考察期内的社会调查报告应当由专业司法社工"},
                    {"page": 2, "text": "独立完成并接受控辩双方的质证与法庭审查。\n·16·"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            # 预设第 1、2 页的印刷页码分别为 15 和 16
            (pm_dir / "K_CP.json").write_text(json.dumps({
                "stem": "K_CP", "key": "K_CP", "official_pages": "15-16",
                "issue": "2025年第1期", "quality": "high",
                "map": {
                    "1": {"printed": 15, "method": "detected", "conf": 0.98},
                    "2": {"printed": 16, "method": "detected", "conf": 0.98},
                },
            }, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(TL.C, "EXTRACTED", ex_dir), \
                    mock.patch.object(PM.C, "EXTRACTED", ex_dir), \
                    mock.patch.object(PM.C, "PAGEMAP_DIR", pm_dir), \
                    mock.patch.object(PM, "OVERRIDES_FILE", ov_file):
                res = TL.locate("社会调查报告应当由专业司法社工独立完成并接受控辩双方", key="K_CP")
            self.assertEqual(res["n"], 1)
            m = res["matches"][0]
            self.assertTrue(m["cross_page"])
            self.assertEqual(m["pdf_page"], 1)
            self.assertEqual(m["pdf_page_end"], 2)
            self.assertEqual(m["printed_page"], "15–16")
            self.assertIn("司法社工", m["context"])


class DedupCiteLexiconSacBatch1Tests(unittest.TestCase):
    def test_dedup_doi_exact_and_traditional_chinese_normalization(self):
        lib = [
            {
                "key": "TW1",
                "title": "臺灣少年事件處理法條文與實踐研究",
                "authors": "陳瑞華",
                "year": "2023",
                "doi": "https://doi.org/10.1234/TW.Law.2023.01",
            },
            {
                "key": "HK1",
                "title": "網絡數據權義規範與證據訴訟制度發展",
                "authors": "張明楷",
                "year": "2024",
            },
        ]
        idx = DM.build_index(lib)

        # DOI 精确匹配（不同前缀/大小写/空格，即便标题译为英文也应命中 exists）
        r_doi = DM.match_one(idx, "English Translated Title Completely Different",
                             doi="  DOI: 10.1234/tw.law.2023.01 ")
        self.assertEqual(r_doi["verdict"], "exists")
        self.assertTrue(r_doi["matches"][0]["doi_hit"])
        self.assertEqual(r_doi["matches"][0]["key"], "TW1")

        # 繁简归一查重（简体查繁体题录与作者）
        r_ts = DM.match_one(idx, "台湾少年事件处理法条文与实践研究", authors="陈瑞华", year="2023")
        self.assertEqual(r_ts["verdict"], "exists")
        self.assertEqual(r_ts["matches"][0]["key"], "TW1")

        r_hk = DM.match_one(idx, "网络数据权义规范与证据诉讼制度发展", authors="张明楷", year="2024")
        self.assertEqual(r_hk["verdict"], "exists")
        self.assertEqual(r_hk["matches"][0]["key"], "HK1")

        # check_batch 透传 doi
        batch = DM.check_batch(lib, [{"title": "Another Title", "doi": "10.1234/TW.LAW.2023.01"}])
        self.assertEqual(batch["counts"]["exists"], 1)

    def test_cite_format_webpage_standard_case_and_statute_branch_clause(self):
        wp = {
            "itemtype": "webpage",
            "author": "张三",
            "title": "少年司法改革动态",
            "website_title": "中国法学网",
            "date": "2025-06-01",
            "access_date": "2025-08-10",
            "url": "https://iolaw.org.cn/a/1",
        }
        wp_cite = CF.footnote(wp)
        self.assertIn("张三：《少年司法改革动态》", wp_cite)
        self.assertIn("载中国法学网2025年6月1日", wp_cite)
        self.assertIn("https://iolaw.org.cn/a/1", wp_cite)
        self.assertIn("2025年8月10日访问", wp_cite)
        self.assertEqual(CF.missing_fields(wp), [])

        std = {
            "itemtype": "standard",
            "title": "信息安全技术 个人信息安全规范",
            "standard_number": "GB/T 35273-2020",
        }
        self.assertEqual(CF.footnote(std), "《信息安全技术 个人信息安全规范》（GB/T 35273-2020）。")
        self.assertEqual(CF.missing_fields(std), [])

        case = {
            "itemtype": "case",
            "title": "张三故意伤害案",
            "court": "最高人民法院",
            "docket_number": "（2024）最高法刑终12号",
            "decision_date": "2024-05-10",
        }
        case_cite = CF.footnote(case)
        self.assertIn("张三故意伤害案", case_cite)
        self.assertIn("最高人民法院（2024）最高法刑终12号", case_cite)
        self.assertIn("2024年5月10日", case_cite)
        self.assertEqual(CF.missing_fields(case), [])

        # 法条支条与款号规范格式化
        stat = {"itemtype": "statute", "title": "中华人民共和国刑法", "year": "2020"}
        self.assertEqual(CF.footnote(stat, heading="第26条之2"), "《中华人民共和国刑法》（2020年）第26条之2。")
        self.assertEqual(CF.footnote(stat, heading="26-2"), "《中华人民共和国刑法》（2020年）第26条之2。")
        self.assertEqual(CF.footnote(stat, heading="第26-2条"), "《中华人民共和国刑法》（2020年）第26条之2。")
        self.assertEqual(CF.footnote(stat, heading="第17条第3款"), "《中华人民共和国刑法》（2020年）第17条第3款。")
        self.assertEqual(CF.footnote(stat, heading="26-2第3款"), "《中华人民共和国刑法》（2020年）第26条之2第3款。")

    def test_legal_lexicon_comparative_bilingual_synonyms(self):
        groups = TU.load_legal_synonyms()
        expected_pairs = [
            ("reverse waiver", "撤销放弃管辖"),
            ("reverse waiver", "移送回转"),
            ("reverse waiver", "反向豁免"),
            ("blended sentencing", "混合判决"),
            ("waiver", "放弃管辖"),
            ("waiver", "移送成人法院"),
            ("jgg", "德国少年法院法"),
            ("ycja", "加拿大青少年刑事司法法"),
            ("diversion", "分流转处"),
            ("parens patriae", "国家亲权"),
            ("best interests of the child", "儿童最大利益"),
            ("best interests of the child", "最有利于未成年人"),
            ("pre-delinquency", "虞犯"),
            ("pre-delinquency", "触法行为"),
        ]
        for a, b in expected_pairs:
            with self.subTest(pair=(a, b)):
                self.assertTrue(any(a in g and b in g for g in groups),
                                f"未找到同义词组同时包含 {a!r} 与 {b!r}")

    def test_sac_repeat_thresholds_and_reason_snippet(self):
        base = ("本文系统研究未成年人司法分流机制的制度逻辑与实践效果，结合多地实证样本与比较法经验，"
                "分析检察机关、法院与司法社工的协作路径并提出完善建议。")
        # 2-3 字词连续出现 2 次：放行
        ok_two = base + "完善少年司法，司法实践需要协同；强化未成年，未成年人权益保障。"
        self.assertTrue(SAC.validate_summary(ok_two)[0])

        # 2-3 字词连续出现 >= 3 次：拒绝并带上下文片段
        bad_three = base + "该机制强化了保护，保护，保护效果。"
        ok, reason = SAC.validate_summary(bad_three)
        self.assertFalse(ok)
        self.assertIn("保护", reason)
        self.assertIn("片段：", reason)
        snip = reason.split("片段：", 1)[1].split("）", 1)[0]
        self.assertLessEqual(len(snip), 20)

        # 4-8 字短语连续出现 >= 2 次：拒绝并带上下文片段
        bad_long = base + "文章比较了分级干预机制，分级干预机制在各地的运行差异。"
        ok2, reason2 = SAC.validate_summary(bad_long)
        self.assertFalse(ok2)
        self.assertIn("分级干预机制", reason2)
        self.assertIn("片段：", reason2)
        snip2 = reason2.split("片段：", 1)[1].split("）", 1)[0]
        self.assertLessEqual(len(snip2), 20)


class EmbedIndexSkipBm25Tests(unittest.TestCase):
    def _setup_env(self, root):
        chunks_dir = root / "chunks"
        lancedb_dir = root / "lancedb"
        bm25_dir = root / "bm25"
        state_dir = root / "state"
        summaries_dir = root / "summaries"
        for d in (chunks_dir, lancedb_dir, bm25_dir, state_dir, summaries_dir):
            d.mkdir(parents=True, exist_ok=True)
        return chunks_dir, lancedb_dir, bm25_dir, state_dir, summaries_dir

    def test_skip_bm25_only_when_existing_bm25_covers_all_chunks(self):
        import lancedb
        import numpy as np
        import upgrade_health as UH

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chunks_dir, lancedb_dir, bm25_dir, state_dir, summaries_dir = self._setup_env(root)
            manifest = root / "index_manifest.json"
            manifest.write_text(json.dumps({
                "index_contract_schema": UH.INDEX_CONTRACT_SCHEMA,
                "index_contracts": dict(UH.CURRENT_INDEX_CONTRACTS),
            }), encoding="utf-8")

            c1 = [{
                "chunk_id": "K1::p1::c0", "key": "K1", "page": 1, "heading": "",
                "text": "少年司法附条件不起诉实证研究正文内容。", "parent_text": "少年司法附条件不起诉实证研究正文内容。",
                "title": "甲文", "author": "张三", "year": "2024", "journal": "法学研究",
                "doi": "", "langid": "zh", "journal_tier": "CLSCI", "official_pages": "1-10",
                "itemtype": "journalArticle", "has_pdf": True, "row_type": "chunk",
            }]
            (chunks_dir / "K1.json").write_text(json.dumps(c1, ensure_ascii=False), encoding="utf-8")

            class _FakeEmbedder:
                def __init__(self, val):
                    self.val = val
                def encode(self, texts, batch_size=32, max_length=512):
                    return np.full((len(texts), 8), self.val, dtype=np.float32)

            patches = [
                mock.patch.object(EI.C, "CHUNKS", chunks_dir),
                mock.patch.object(EI.C, "LANCEDB_DIR", lancedb_dir),
                mock.patch.object(EI.C, "BM25_DIR", bm25_dir),
                mock.patch.object(EI.C, "STATE", state_dir),
                mock.patch.object(EI.C, "INDEX_MANIFEST", manifest),
                mock.patch.object(EI, "KEYS_FILE", state_dir / "embedded_keys.txt"),
                mock.patch.object(EI, "NO_TEXT_FILE", state_dir / "deep_no_text.txt"),
                mock.patch.object(EI.DES, "STATUS_FILE", state_dir / "deep_extract_status.json"),
                mock.patch.object(SAC, "SUM_FILE", summaries_dir / "summaries.json"),
            ]
            for p in patches:
                p.start()
            try:
                # 1) 首次入库（默认不带 --skip-bm25）：完整建立 LanceDB 与 BM25
                with mock.patch("embedder.get_embedder", return_value=_FakeEmbedder(0.1)), \
                        mock.patch("settings.is_api", return_value=False), \
                        mock.patch("settings.backend", return_value="local"), \
                        mock.patch("settings.embedding_identity", return_value="local:bge-m3"):
                    EI.main(["--only-stem", "K1", "--skip-sac"])
                ids_file = bm25_dir / "bm25_ids.json"
                self.assertTrue(ids_file.exists())
                self.assertEqual(json.loads(ids_file.read_text(encoding="utf-8")), ["K1::p1::c0"])
                sentinel = bm25_dir / "keep_me.txt"
                sentinel.write_text("preserved", encoding="utf-8")

                # 2) 纯补写 SAC 摘要 + 撤标重嵌入 + --skip-bm25：应更新向量且跳过 BM25 重建
                (state_dir / "embedded_keys.txt").write_text("", encoding="utf-8")
                with mock.patch("embedder.get_embedder", return_value=_FakeEmbedder(0.9)), \
                        mock.patch("settings.is_api", return_value=False), \
                        mock.patch("settings.backend", return_value="local"), \
                        mock.patch("settings.embedding_identity", return_value="local:bge-m3"), \
                        mock.patch("bm25s.BM25") as mock_bm25:
                    EI.main(["--only-stem", "K1", "--skip-sac", "--skip-bm25"])
                mock_bm25.assert_not_called()
                self.assertTrue(sentinel.exists())
                # 验证 LanceDB 向量已更新为 0.9
                db = lancedb.connect(str(lancedb_dir))
                rows = db.open_table(EI.C.TABLE_NAME).to_arrow().to_pylist()
                self.assertAlmostEqual(rows[0]["vector"][0], 0.9, places=5)

                # 3) 新增第二篇 K2 时即使误传 --skip-bm25，因 BM25 未覆盖 K2，必须安全重建 BM25
                c2 = [dict(c1[0], chunk_id="K2::p1::c0", key="K2", title="乙文")]
                (chunks_dir / "K2.json").write_text(json.dumps(c2, ensure_ascii=False), encoding="utf-8")
                with mock.patch("embedder.get_embedder", return_value=_FakeEmbedder(0.5)), \
                        mock.patch("settings.is_api", return_value=False), \
                        mock.patch("settings.backend", return_value="local"), \
                        mock.patch("settings.embedding_identity", return_value="local:bge-m3"):
                    EI.main(["--only-stem", "K2", "--skip-sac", "--skip-bm25"])
                self.assertEqual(
                    set(json.loads(ids_file.read_text(encoding="utf-8"))),
                    {"K1::p1::c0", "K2::p1::c0"},
                )
            finally:
                for p in reversed(patches):
                    p.stop()


if __name__ == "__main__":
    unittest.main()
