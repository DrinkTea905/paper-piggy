# -*- coding: utf-8 -*-
"""zotero_fields.py 专项回归测试：
  - _renumber_notes 通过 code_runs 定位并更新多 run 分片 <w:instrText> 中的 properties.noteIndex
  - unify_note_punctuation 基于 lxml 精准跳过 <w:del>/<w:moveFrom> 并保护 XML 实体与命名空间前缀
  - unstick_zotero_dialog 识别 Microsoft Word（OpusApp）及各类 WPS Writer 窗口（WpsApp / KSO* / 标题）且不误识浏览器
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

from lxml import etree

SRC = pathlib.Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import zotero_fields as ZF

W_NS = ZF.W_NS
W = f"{{{W_NS}}}"
XML_SPACE = ZF.XML_SPACE


def _make_minimal_docx(
    out_path: pathlib.Path,
    *,
    body_xml: str,
    footnotes_xml: str,
    endnotes_xml: str | None = None,
) -> pathlib.Path:
    ns = (
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'mc:Ignorable="w14"'
    )
    doc_xml = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {ns}><w:body>{body_xml}<w:sectPr/></w:body></w:document>'
    cts = [
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
        '<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>',
    ]
    rels = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>',
    ]
    if endnotes_xml is not None:
        cts.append('<Override PartName="/word/endnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"/>')
        rels.append('<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" Target="endnotes.xml"/>')
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(cts)
        + "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rels)
        + "</Relationships>"
    )
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct_xml.encode("utf-8"))
        z.writestr("_rels/.rels", root_rels.encode("utf-8"))
        z.writestr("word/document.xml", doc_xml.encode("utf-8"))
        z.writestr("word/footnotes.xml", footnotes_xml.encode("utf-8"))
        if endnotes_xml is not None:
            z.writestr("word/endnotes.xml", endnotes_xml.encode("utf-8"))
        z.writestr("word/_rels/document.xml.rels", doc_rels.encode("utf-8"))
    return out_path


class TestZoteroFieldsHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_renumber_notes_updates_csl_note_index_across_split_code_runs(self) -> None:
        """_renumber_notes 必须通过 code_runs 更新多 run 分片 instrText 的 properties.noteIndex 并清空多余分片。"""
        csl_old = {
            "citationID": "cidSplit01",
            "properties": {"formattedCitation": "Old Cite", "plainCitation": "Old Cite", "noteIndex": 1},
            "citationItems": [{"id": 1, "uris": ["http://zotero.org/users/99/items/AAA11111"]}],
            "schema": ZF.CSL_SCHEMA,
        }
        full_code = " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(csl_old, ensure_ascii=False) + " "
        mid = len(full_code) // 2
        part1, part2 = full_code[:mid], full_code[mid:]

        # 正文中新插入脚注 ref（id="new_tmp"）排在既有脚注 ref（id="1"）之前，重编后既有脚注应变为 id="2" 且 noteIndex=2
        doc_root = etree.fromstring(
            f'<w:document xmlns:w="{W_NS}"><w:body>'
            '<w:p><w:r><w:t>新引注</w:t></w:r><w:r><w:footnoteReference w:id="99"/></w:r>'
            '<w:r><w:t>旧引注</w:t></w:r><w:r><w:footnoteReference w:id="1"/></w:r></w:p>'
            "</w:body></w:document>"
        )
        notes_root = etree.fromstring(
            f'<w:footnotes xmlns:w="{W_NS}">'
            '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
            '<w:footnote w:id="1"><w:p>'
            '<w:r><w:footnoteRef/></w:r>'
            '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            f'<w:r><w:instrText>{part1}</w:instrText></w:r>'
            f'<w:r><w:instrText>{part2}</w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            '<w:r><w:t>Old Cite</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
            "</w:p></w:footnote>"
            "</w:footnotes>"
        )
        new_ref = doc_root.findall(f".//{W}footnoteReference")[0]
        new_note = etree.SubElement(notes_root, f"{W}footnote", {f"{W}id": "99"})
        p_new = etree.SubElement(new_note, f"{W}p")
        csl_new = {
            "citationID": "cidNew01",
            "properties": {"formattedCitation": "{Citation}", "plainCitation": "{Citation}", "noteIndex": 0},
            "citationItems": [{"id": 2, "uris": ["http://zotero.org/users/99/items/BBB22222"]}],
            "schema": ZF.CSL_SCHEMA,
        }
        r_b = etree.SubElement(p_new, f"{W}r")
        etree.SubElement(r_b, f"{W}fldChar", {f"{W}fldCharType": "begin"})
        r_c = etree.SubElement(p_new, f"{W}r")
        it_c = etree.SubElement(r_c, f"{W}instrText")
        it_c.text = " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(csl_new, ensure_ascii=False) + " "
        r_s = etree.SubElement(p_new, f"{W}r")
        etree.SubElement(r_s, f"{W}fldChar", {f"{W}fldCharType": "separate"})
        r_t = etree.SubElement(p_new, f"{W}r")
        etree.SubElement(r_t, f"{W}t").text = "{Citation}"
        r_e = etree.SubElement(p_new, f"{W}r")
        etree.SubElement(r_e, f"{W}fldChar", {f"{W}fldCharType": "end"})

        ZF._renumber_notes(doc_root, notes_root, [(new_ref, new_note)], note_kind="footnote")

        content_notes = [
            fn for fn in notes_root.findall(f"{W}footnote") if not fn.get(f"{W}type")
        ]
        self.assertEqual([fn.get(f"{W}id") for fn in content_notes], ["1", "2"])

        # 校验第 1 条（新插入）noteIndex == 1
        f1 = ZF._iter_fields_in_element(content_notes[0])[0]
        self.assertEqual(f1["csl_json"]["properties"]["noteIndex"], 1)

        # 校验第 2 条（原 id=1 顺延为 id=2）noteIndex == 2，首个 instrText 带 xml:space="preserve"，第二个已清空
        f2 = ZF._iter_fields_in_element(content_notes[1])[0]
        self.assertEqual(f2["csl_json"]["properties"]["noteIndex"], 2)
        instrs = [ins for cr in f2["code_runs"] for ins in cr.findall(f"{W}instrText")]
        self.assertEqual(len(instrs), 2)
        self.assertEqual(instrs[0].get(XML_SPACE), "preserve")
        self.assertEqual(instrs[1].text, "")

    def test_insert_fields_before_existing_footnote_renumbers_existing_note_index(self) -> None:
        """端到端测试：在既有 Zotero 脚注之前插入新脚注时，原脚注 id 与 CSL properties.noteIndex 同步从 1 更新为 2。"""
        csl_existing = {
            "citationID": "cidExist1",
            "properties": {"formattedCitation": "Existing Cite", "plainCitation": "Existing Cite", "noteIndex": 1},
            "citationItems": [{"id": 10, "uris": ["http://zotero.org/users/42/items/EXIST001"]}],
            "schema": ZF.CSL_SCHEMA,
        }
        existing_code = " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(csl_existing, ensure_ascii=False) + " "
        src = _make_minimal_docx(
            self.root / "e2e_renum_src.docx",
            body_xml=(
                "<w:p><w:r><w:t>前段锚点句需要前置插注。</w:t></w:r></w:p>"
                '<w:p><w:r><w:t>后段已有脚注</w:t></w:r><w:r><w:footnoteReference w:id="1"/></w:r><w:r><w:t>。</w:t></w:r></w:p>'
            ),
            footnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:footnotes xmlns:w="{W_NS}">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:footnoteRef/></w:r>'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                f'<w:r><w:instrText xml:space="preserve">{existing_code[:40]}</w:instrText></w:r>'
                f'<w:r><w:instrText xml:space="preserve">{existing_code[40:]}</w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>Existing Cite</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
                "</w:p></w:footnote></w:footnotes>"
            ),
        )
        out = self.root / "e2e_renum_out.docx"
        res = ZF.insert_fields(
            src,
            out,
            {
                "mode": "footnote",
                "library_id": "42",
                "allow_missing_pref": True,
                "items": [
                    {
                        "anchor": "前段锚点句需要前置插注",
                        "key": "NEWKEY01",
                        "csl": {"id": 11, "type": "article-journal", "title": "New Article"},
                    }
                ],
            },
            require_pref=False,
        )
        self.assertTrue(res["ok"], res)
        with zipfile.ZipFile(out, "r") as z:
            froot = etree.fromstring(z.read("word/footnotes.xml"))
            notes = {fn.get(f"{W}id"): fn for fn in froot.findall(f"{W}footnote") if not fn.get(f"{W}type")}
            self.assertEqual(sorted(notes.keys()), ["1", "2"])
            f1 = ZF._iter_fields_in_element(notes["1"])[0]
            f2 = ZF._iter_fields_in_element(notes["2"])[0]
            self.assertEqual(f1["csl_json"]["properties"]["noteIndex"], 1)
            self.assertEqual(f2["csl_json"]["citationID"], "cidExist1")
            self.assertEqual(f2["csl_json"]["properties"]["noteIndex"], 2)

    def test_unify_note_punctuation_skips_w_del_and_preserves_xml_structure(self) -> None:
        """unify_note_punctuation 用 lxml 编辑 XML，严格跳过 <w:del>/<w:moveFrom> 并保实体与命名空间前缀。"""
        ns = (
            'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
            'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
            'mc:Ignorable="w14"'
        )
        fn_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:footnotes {ns}>'
            '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
            # 注 1：生效尾串为英文引文（含 &amp; 实体）+ 全角句号，后面紧跟 <w:del> 含中文与 <w:t>
            '<w:footnote w:id="1"><w:p w14:paraId="FN01">'
            '<w:r><w:t>Smith &amp; Lee, </w:t></w:r>'
            '<w:r><w:rPr><w:i/></w:rPr><w:t>Harvard Law Review</w:t></w:r>'
            '<w:r><w:t> (2024)。</w:t></w:r>'
            '<w:del w:id="50" w:author="Editor"><w:r><w:delText>已删中文说明。</w:delText></w:r>'
            '<w:r><w:t>误放删除文本。</w:t></w:r></w:del>'
            "</w:p></w:footnote>"
            # 注 2：生效文本为中文，但末尾 <w:del> 中藏有西文引文句号——绝不能被误改！
            '<w:footnote w:id="2"><w:p w14:paraId="FN02">'
            '<w:r><w:t>参见张三文，第12页。</w:t></w:r>'
            '<w:del w:id="51" w:author="Editor"><w:r><w:t>Miller v. Alabama, 567 U.S. (2012)。</w:t></w:r></w:del>'
            "</w:p></w:footnote>"
            # 注 3：末尾已有半角点且句号在独立 run 中，应删去多余全角句号
            '<w:footnote w:id="3"><w:p w14:paraId="FN03">'
            '<w:r><w:t>Brunner/Doelling, JGG, 13. Aufl.</w:t></w:r>'
            '<w:r><w:t>。</w:t></w:r>'
            "</w:p></w:footnote>"
            # 注 4：<w:ins> 内的新增西文引文应正常生效并统一标点
            '<w:footnote w:id="4"><w:p w14:paraId="FN04">'
            '<w:ins w:id="52" w:author="Editor"><w:r><w:t>CRC/C/GC/24 (2019), para. 13。</w:t></w:r></w:ins>'
            "</w:p></w:footnote>"
            "</w:footnotes>"
        )
        src = _make_minimal_docx(
            self.root / "unify_del.docx",
            body_xml="<w:p><w:r><w:t>正文不变</w:t></w:r></w:p>",
            footnotes_xml=fn_xml,
        )
        out = self.root / "unify_del_out.docx"
        res = ZF.unify_note_punctuation(src, out)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["changed_count"], 3)
        self.assertEqual(res["unexpected_diffs"], [])

        with zipfile.ZipFile(out, "r") as z:
            raw = z.read("word/footnotes.xml")
            txt = raw.decode("utf-8")
            self.assertNotIn("ns0:", txt)
            self.assertIn('mc:Ignorable="w14"', txt)
            self.assertIn("Smith &amp; Lee, ", txt)

            froot = etree.fromstring(raw)
            notes = {fn.get(f"{W}id"): fn for fn in froot.findall(f"{W}footnote") if not fn.get(f"{W}type")}

            # 注 1：生效文本转为半角点，且 <w:del> 内部丝毫未动
            n1_live = []
            ZF._collect_live_note_t_nodes(notes["1"], n1_live)
            self.assertEqual("".join(t.text or "" for t in n1_live), "Smith & Lee, Harvard Law Review (2024).")
            del1 = notes["1"].find(f".//{W}del")
            self.assertEqual(del1.find(f".//{W}delText").text, "已删中文说明。")
            self.assertEqual(del1.find(f".//{W}t").text, "误放删除文本。")

            # 注 2：中文生效文本不动，且 <w:del> 内西文句号未被误改
            n2_live = []
            ZF._collect_live_note_t_nodes(notes["2"], n2_live)
            self.assertEqual("".join(t.text or "" for t in n2_live), "参见张三文，第12页。")
            self.assertEqual(notes["2"].find(f".//{W}del//{W}t").text, "Miller v. Alabama, 567 U.S. (2012)。")

            # 注 3：多余全角句号被删除
            n3_live = []
            ZF._collect_live_note_t_nodes(notes["3"], n3_live)
            self.assertEqual("".join(t.text or "" for t in n3_live), "Brunner/Doelling, JGG, 13. Aufl.")

            # 注 4：<w:ins> 内西文引文句号统一为半角点
            n4_live = []
            ZF._collect_live_note_t_nodes(notes["4"], n4_live)
            self.assertEqual("".join(t.text or "" for t in n4_live), "CRC/C/GC/24 (2019), para. 13.")

        # 二次运行（无需修改）应保持 footnotes.xml 逐字节不变
        out2 = self.root / "unify_noop_out.docx"
        res2 = ZF.unify_note_punctuation(out, out2)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["changed_count"], 0)
        with zipfile.ZipFile(out, "r") as za, zipfile.ZipFile(out2, "r") as zb:
            self.assertEqual(za.read("word/footnotes.xml"), zb.read("word/footnotes.xml"))

    def test_unify_note_punctuation_endnotes_and_move_from_and_raise_gate(self) -> None:
        """覆盖尾注、w:moveFrom 跳过以及 raise_on_active_fields=True 硬抛出。"""
        en_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:endnotes xmlns:w="{W_NS}">'
            '<w:endnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:endnote>'
            '<w:endnote w:id="1"><w:p>'
            '<w:r><w:t>Miller v. Alabama, 567 U.S. (2012)。</w:t></w:r>'
            '<w:moveFrom w:id="9" w:author="A"><w:r><w:t>被移走中文。</w:t></w:r></w:moveFrom>'
            "</w:p></w:endnote></w:endnotes>"
        )
        src = _make_minimal_docx(
            self.root / "en_unify.docx",
            body_xml="<w:p><w:r><w:t>正文</w:t></w:r></w:p>",
            footnotes_xml=f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:footnotes xmlns:w="{W_NS}"/>',
            endnotes_xml=en_xml,
        )
        out = self.root / "en_unify_out.docx"
        res = ZF.unify_note_punctuation(src, out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["changed_count"], 1)
        with zipfile.ZipFile(out, "r") as z:
            en_str = z.read("word/endnotes.xml").decode("utf-8")
            self.assertIn("(2012).", en_str)
            self.assertIn("被移走中文。", en_str)

        # 活域拦截 raise_on_active_fields=True
        live_src = _make_minimal_docx(
            self.root / "live_raise.docx",
            body_xml='<w:p><w:r><w:instrText> ADDIN ZOTERO_ITEM CSL_CITATION {} </w:instrText></w:r></w:p>',
            footnotes_xml=f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:footnotes xmlns:w="{W_NS}"/>',
        )
        blocked_out = self.root / "never_created.docx"
        with self.assertRaises(RuntimeError):
            ZF.unify_note_punctuation(live_src, blocked_out, raise_on_active_fields=True)
        self.assertFalse(blocked_out.exists())

    def test_unstick_zotero_dialog_detects_word_and_wps_classes(self) -> None:
        """_is_office_writer_window 与 unstick_zotero_dialog 同时识别 Word（OpusApp）与 WPS（WpsApp/KSO*/标题）且排除浏览器。"""
        # 直接校验分类规则
        self.assertTrue(ZF._is_office_writer_window("OpusApp", "draft.docx - Word"))
        self.assertTrue(ZF._is_office_writer_window("WpsApp", "draft.docx - WPS"))
        self.assertTrue(ZF._is_office_writer_window("KwpsMainWindow", "法学稿.docx"))
        self.assertTrue(ZF._is_office_writer_window("KSOWpsMainWindow", "论文初稿.docx"))
        self.assertTrue(ZF._is_office_writer_window("KSO_MainWindow", "未命名"))
        self.assertTrue(ZF._is_office_writer_window("Qt5152QWindowIcon", "论文.docx - WPS 文字"))
        self.assertTrue(ZF._is_office_writer_window("Qt5152QWindowIcon", "论文初稿.docx - WPS Office"))
        self.assertTrue(ZF._is_office_writer_window("PrometheusMainWindow", "paper.docx - WPS Writer"))
        # 浏览器、记事本、资源管理器及 WPS 表格窗口不应误报为 Office/WPS 文字窗口
        self.assertFalse(ZF._is_office_writer_window("Chrome_WidgetWin_1", "WPS Writer Tutorial - Google Chrome"))
        self.assertFalse(ZF._is_office_writer_window("MozillaWindowClass", "WPS 文字帮助 - Firefox"))
        self.assertFalse(ZF._is_office_writer_window("Notepad", "WPS Writer notes.txt - Notepad"))
        self.assertFalse(ZF._is_office_writer_window("CabinetWClass", "WPS 文字模板"))
        self.assertFalse(ZF._is_office_writer_window("Qt5152QWindowIcon", "预算表.xlsx - WPS Office"))
        self.assertFalse(ZF._is_office_writer_window("Notepad", "notes.txt - Notepad"))

        # 模拟 Windows EnumWindows 全链路验证关闭 Zotero 弹窗并同时列举 Word + WPS 窗口
        fake_windows = [
            (101, True, "MozillaDialogClass", "Zotero Integration Error"),
            (102, True, "OpusApp", "paper.docx - Microsoft Word"),
            (103, True, "WpsApp", "法学初稿.docx"),
            (104, True, "KSOWpsMainWindow", "修订稿.docx"),
            (105, True, "Qt5152QWindowIcon", "定稿.docx - WPS 文字"),
            (106, True, "Chrome_WidgetWin_1", "WPS Writer - Chrome"),
            (107, False, "WpsApp", "hidden_window.docx"),
            (108, True, "Notepad", "WPS Writer notes.txt - Notepad"),
            (109, True, "CabinetWClass", "WPS 文字资料"),
            (110, True, "Qt5152QWindowIcon", "终稿.docx - WPS Office"),
            (111, True, "OpusApp", "兼容模式.docx - WPS 文字"),
        ]
        win_by_hwnd = {h: (vis, cls, title) for h, vis, cls, title in fake_windows}
        posted: list[tuple[int, int]] = []

        class _FakeU32:
            def IsWindowVisible(self, hwnd):
                return 1 if win_by_hwnd[hwnd][0] else 0

            def GetClassNameW(self, hwnd, buf, _n):
                buf.value = win_by_hwnd[hwnd][1]
                return len(buf.value)

            def GetWindowTextLengthW(self, hwnd):
                return len(win_by_hwnd[hwnd][2])

            def GetWindowTextW(self, hwnd, buf, _n):
                buf.value = win_by_hwnd[hwnd][2]
                return len(buf.value)

            def PostMessageW(self, hwnd, msg, _wp, _lp):
                posted.append((int(hwnd), int(msg)))
                return 1

            def EnumWindows(self, cb, lp):
                for h, _, _, _ in fake_windows:
                    cb(h, lp)
                return 1

        if sys.platform == "win32":
            import ctypes
            with mock.patch.object(ctypes.windll, "user32", _FakeU32()):
                res = ZF.unstick_zotero_dialog()
            self.assertTrue(res["ok"])
            self.assertEqual(res["closed_count"], 1)
            self.assertEqual(posted, [(101, 0x0010)])
            found_hwnds = [w["hwnd"] for w in res["office_windows"]]
            self.assertEqual(found_hwnds, [102, 103, 104, 105, 110, 111])
            apps = {w["hwnd"]: w["app"] for w in res["office_windows"]}
            self.assertEqual(apps, {102: "word", 103: "wps", 104: "wps", 105: "wps", 110: "wps", 111: "wps"})

    def test_renumber_notes_same_run_fldchar_instrtext_and_multi_fields_in_one_note(self) -> None:
        """同 <w:r> 内并存 fldChar 与 instrText、单条脚注含多个 Zotero 域及 properties=None / 尾缀令牌时均能正确重编且不毁域界标。"""
        csl_a = {
            "citationID": "cidSameRunA",
            "properties": {"formattedCitation": "Cite A", "plainCitation": "Cite A", "noteIndex": 1},
            "citationItems": [{"id": 1, "uris": ["http://zotero.org/users/99/items/AAA11111"]}],
            "schema": ZF.CSL_SCHEMA,
        }
        csl_b = {
            "citationID": "cidNullPropsB",
            "properties": None,
            "citationItems": [{"id": 2, "uris": ["http://zotero.org/users/99/items/BBB22222"]}],
            "schema": ZF.CSL_SCHEMA,
        }
        code_a = " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(csl_a, ensure_ascii=False) + " RNDtail99 "
        code_b = " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(csl_b, ensure_ascii=False) + " "

        doc_root = etree.fromstring(
            f'<w:document xmlns:w="{W_NS}"><w:body>'
            '<w:p><w:r><w:footnoteReference w:id="99"/></w:r><w:r><w:footnoteReference w:id="1"/></w:r></w:p>'
            "</w:body></w:document>"
        )
        notes_root = etree.fromstring(
            f'<w:footnotes xmlns:w="{W_NS}">'
            '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
            '<w:footnote w:id="1"><w:p>'
            '<w:r><w:footnoteRef/></w:r>'
            # 域 A：begin 与 instrText 共享同一 <w:r>，separate / t / end 共享同一 <w:r>
            f'<w:r><w:fldChar w:fldCharType="begin"/><w:instrText>{code_a[:45]}</w:instrText></w:r>'
            f'<w:r><w:instrText>{code_a[45:]}</w:instrText><w:fldChar w:fldCharType="separate"/><w:t>Cite A</w:t><w:fldChar w:fldCharType="end"/></w:r>'
            '<w:r><w:t>；</w:t></w:r>'
            # 域 B：properties=None
            f'<w:r><w:fldChar w:fldCharType="begin"/><w:instrText>{code_b}</w:instrText><w:fldChar w:fldCharType="separate"/><w:t>Cite B</w:t><w:fldChar w:fldCharType="end"/></w:r>'
            "</w:p></w:footnote>"
            "</w:footnotes>"
        )
        new_ref = doc_root.findall(f".//{W}footnoteReference")[0]
        new_note = etree.SubElement(notes_root, f"{W}footnote", {f"{W}id": "99"})
        p_new = etree.SubElement(new_note, f"{W}p")
        etree.SubElement(etree.SubElement(p_new, f"{W}r"), f"{W}t").text = "Plain new note."

        ZF._renumber_notes(doc_root, notes_root, [(new_ref, new_note)], note_kind="footnote")

        notes = {fn.get(f"{W}id"): fn for fn in notes_root.findall(f"{W}footnote") if not fn.get(f"{W}type")}
        self.assertEqual(sorted(notes.keys()), ["1", "2"])
        flds = ZF._iter_fields_in_element(notes["2"])
        self.assertEqual(len(flds), 2)
        self.assertEqual(flds[0]["kind"], "item")
        self.assertEqual(flds[0]["csl_json"]["properties"]["noteIndex"], 2)
        self.assertIn("RNDtail99", flds[0]["code"], "更新 noteIndex 时应保留原始 JSON 后的尾缀")
        self.assertEqual(flds[1]["kind"], "item")
        self.assertEqual(flds[1]["csl_json"]["properties"]["noteIndex"], 2)

        # 验证 _replace_field_code_and_display 在共享 run 下绝不删除 separate/end fldChar
        ZF._replace_field_code_and_display(flds[0], flds[0]["code"], [("Refreshed A", {})])
        flds_after = ZF._iter_fields_in_element(notes["2"])
        self.assertEqual(len(flds_after), 2)
        self.assertEqual(flds_after[0]["display_text"], "Refreshed A")


if __name__ == "__main__":
    unittest.main()
