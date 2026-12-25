# -*- coding: utf-8 -*-
"""docx_kit.py 专项回归测试：
  - lxml 序列化保留命名空间前缀（w:/w14:/mc:）与 mc:Ignorable（杜绝 ns0: 改写）
  - strip_comments 清理 document / footnotes / endnotes / header* / footer* 全部批注引用与部件
  - apply_track_changes 动态 w:id、跨 run 匹配、跳过脚注/尾注/域代码、保留 tab/br/cr/drawing、可选 footnotes/endnotes 目标及防篡改验收
  - move_note_refs_before_punct 处理紧随标点后的中英文右引号/括号簇与跨透明节点（bookmark/proofErr）
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
import zipfile

from lxml import etree

SRC = pathlib.Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import docx_kit as DK
import draft_gate as DG

W_NS = DK.W_NS
W14_NS = "http://schemas.microsoft.com/office/word/2010/wordml"
W15_NS = DK.W15_NS
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
W = f"{{{W_NS}}}"
W14 = f"{{{W14_NS}}}"
MC = f"{{{MC_NS}}}"

MODERN_DOC_NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
    'xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'mc:Ignorable="w14 w15"'
)


def _make_modern_docx(
    out_path: pathlib.Path,
    *,
    body_xml: str,
    footnotes_xml: str | None = None,
    endnotes_xml: str | None = None,
    header1_xml: str | None = None,
    footer1_xml: str | None = None,
    extra_parts: dict[str, bytes] | None = None,
    extra_doc_rels: str = "",
    extra_ct: str = "",
) -> pathlib.Path:
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document {MODERN_DOC_NS}><w:body>{body_xml}<w:sectPr/></w:body></w:document>'
    )
    if footnotes_xml is None:
        footnotes_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:footnotes {MODERN_DOC_NS}>'
            f'<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
            f'<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
            f'</w:footnotes>'
        )
    rels = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>',
    ]
    cts = [
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
        '<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>',
    ]
    if endnotes_xml is not None:
        rels.append('<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" Target="endnotes.xml"/>')
        cts.append('<Override PartName="/word/endnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"/>')
    if header1_xml is not None:
        rels.append('<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>')
        cts.append('<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>')
    if footer1_xml is not None:
        rels.append('<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>')
        cts.append('<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>')
    if extra_doc_rels:
        rels.append(extra_doc_rels)
    if extra_ct:
        cts.append(extra_ct)

    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(cts)
        + "</Types>"
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rels)
        + "</Relationships>"
    )

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct_xml.encode("utf-8"))
        z.writestr("_rels/.rels", root_rels_xml.encode("utf-8"))
        z.writestr("word/document.xml", doc_xml.encode("utf-8"))
        z.writestr("word/footnotes.xml", footnotes_xml.encode("utf-8"))
        if endnotes_xml is not None:
            z.writestr("word/endnotes.xml", endnotes_xml.encode("utf-8"))
        if header1_xml is not None:
            z.writestr("word/header1.xml", header1_xml.encode("utf-8"))
        if footer1_xml is not None:
            z.writestr("word/footer1.xml", footer1_xml.encode("utf-8"))
        z.writestr("word/_rels/document.xml.rels", doc_rels_xml.encode("utf-8"))
        if extra_parts:
            for k, v in extra_parts.items():
                z.writestr(k, v)
    return out_path


class TestDocxKitHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _assert_xml_prefixes_preserved(self, xml_bytes: bytes) -> None:
        text = xml_bytes.decode("utf-8")
        self.assertNotIn("ns0:", text, "绝不能由 stdlib ET 改写为 ns0: 前缀")
        self.assertNotIn("ns1:", text, "绝不能出现 ns1: 改写前缀")
        self.assertIn("xmlns:w14=", text, "必须保留 xmlns:w14 声明")
        self.assertIn('mc:Ignorable="w14 w15"', text, "必须保留 mc:Ignorable")
        root = etree.fromstring(xml_bytes)
        self.assertEqual(root.nsmap.get("w"), W_NS)
        self.assertEqual(root.nsmap.get("w14"), W14_NS)
        self.assertEqual(root.get(f"{MC}Ignorable"), "w14 w15")

    def test_strip_comments_all_parts_and_preserves_namespaces(self) -> None:
        """strip_comments 同时清理正文/脚注/尾注/页眉/页脚中的批注引用，且保留 w14 前缀与 mc:Ignorable。"""
        src = _make_modern_docx(
            self.root / "comments_all.docx",
            body_xml=(
                '<w:p w14:paraId="11111111" w14:textId="22222222">'
                '<w:commentRangeStart w:id="1"/>'
                '<w:r><w:t>正文内容</w:t></w:r>'
                '<w:commentRangeEnd w:id="1"/>'
                '<w:r><w:rPr><w:rStyle w:val="CommentReference"/></w:rPr><w:commentReference w:id="1"/></w:r>'
                '<w:r><w:t>保留</w:t><w:commentReference w:id="9"/></w:r>'
                "</w:p>"
            ),
            footnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:footnotes {MODERN_DOC_NS}>'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p w14:paraId="33333333">'
                '<w:commentRangeStart w:id="2"/><w:r><w:t>脚注内容</w:t></w:r><w:commentRangeEnd w:id="2"/>'
                '<w:r><w:commentReference w:id="2"/></w:r>'
                "</w:p></w:footnote></w:footnotes>"
            ),
            endnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:endnotes {MODERN_DOC_NS}>'
                '<w:endnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:endnote>'
                '<w:endnote w:id="1"><w:p w14:paraId="44444444">'
                '<w:commentRangeStart w:id="3"/><w:r><w:t>尾注内容</w:t></w:r><w:commentRangeEnd w:id="3"/>'
                '<w:r><w:commentReference w:id="3"/></w:r>'
                "</w:p></w:endnote></w:endnotes>"
            ),
            header1_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:hdr {MODERN_DOC_NS}><w:p w14:paraId="55555555">'
                '<w:commentRangeStart w:id="4"/><w:r><w:t>页眉内容</w:t></w:r><w:commentRangeEnd w:id="4"/>'
                '<w:r><w:commentReference w:id="4"/></w:r>'
                "</w:p></w:hdr>"
            ),
            footer1_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:ftr {MODERN_DOC_NS}><w:p w14:paraId="66666666">'
                '<w:commentRangeStart w:id="5"/><w:r><w:t>页脚内容</w:t></w:r><w:commentRangeEnd w:id="5"/>'
                '<w:r><w:commentReference w:id="5"/></w:r>'
                "</w:p></w:ftr>"
            ),
            extra_doc_rels=(
                '<Relationship Id="rId90" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="comments.xml"/>'
                '<Relationship Id="rId91" Type="http://schemas.microsoft.com/office/2011/relationships/commentsExtended" Target="commentsExtended.xml"/>'
                '<Relationship Id="rId92" Type="http://schemas.microsoft.com/office/2016/09/relationships/commentsIds" Target="commentsIds.xml"/>'
                '<Relationship Id="rId93" Type="http://schemas.microsoft.com/office/2018/08/relationships/commentsExtensible" Target="commentsExtensible.xml"/>'
            ),
            extra_ct=(
                '<Override PartName="/word/comments.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>'
                '<Override PartName="/word/commentsExtended.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtended+xml"/>'
                '<Override PartName="/word/commentsIds.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.commentsIds+xml"/>'
                '<Override PartName="/word/commentsExtensible.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtensible+xml"/>'
            ),
            extra_parts={
                "word/comments.xml": b'<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>',
                "word/commentsExtended.xml": b'<w15:commentsEx xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml"/>',
                "word/commentsIds.xml": b'<w16cid:commentsIds xmlns:w16cid="http://schemas.microsoft.com/office/word/2016/wordml/cid"/>',
                "word/commentsExtensible.xml": b'<w16cex:commentsExtensible xmlns:w16cex="http://schemas.microsoft.com/office/word/2018/wordml/cex"/>',
                "word/_rels/comments.xml.rels": b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
                "word/people.xml": b'<w15:people xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml"/>',
            },
        )
        out = self.root / "stripped.docx"
        res = DK.strip_comments(src, out)
        self.assertTrue(res["ok"])
        # 正文 4 处（start/end/ref1/ref9）+ 脚注 3 + 尾注 3 + 页眉 3 + 页脚 3 = 16
        self.assertEqual(res["removed_refs"], 16)
        self.assertEqual(
            set(res["cleaned_parts"]),
            {"word/document.xml", "word/footnotes.xml", "word/endnotes.xml", "word/header1.xml", "word/footer1.xml"},
        )
        with zipfile.ZipFile(out, "r") as z:
            names = set(z.namelist())
            for cp in ("word/comments.xml", "word/commentsExtended.xml", "word/commentsIds.xml", "word/commentsExtensible.xml", "word/_rels/comments.xml.rels"):
                self.assertNotIn(cp, names)
            self.assertIn("word/people.xml", names)
            for xml_part in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml", "word/header1.xml", "word/footer1.xml"):
                raw = z.read(xml_part)
                self._assert_xml_prefixes_preserved(raw)
                txt = raw.decode("utf-8")
                self.assertNotIn("commentRangeStart", txt)
                self.assertNotIn("commentRangeEnd", txt)
                self.assertNotIn("commentReference", txt)
            # 确认混合 run（<w:t>保留</w:t><w:commentReference/>）的文字完好保留，而纯批注引用 run 已清理
            doc_txt = z.read("word/document.xml").decode("utf-8")
            self.assertIn("保留", doc_txt)
            self.assertNotIn("CommentReference", doc_txt)
            self.assertIn('w14:paraId="11111111"', doc_txt)
            # 确认 rels 与 Content_Types 无 ns0: 改写且批注条目清空
            rels_txt = z.read("word/_rels/document.xml.rels").decode("utf-8")
            ct_txt = z.read("[Content_Types].xml").decode("utf-8")
            self.assertNotIn("ns0:", rels_txt)
            self.assertNotIn("ns0:", ct_txt)
            self.assertNotIn("comments", rels_txt.lower())
            self.assertNotIn("comments", ct_txt.lower())

    def test_apply_track_changes_dynamic_id_cross_run_and_preserves_siblings_and_namespaces(self) -> None:
        """动态 w:id（大于已有最大 w:id）、跨 run 匹配（含 proofErr）、无损保留 tab/br/cr/drawing 与 w14 前缀。"""
        src = _make_modern_docx(
            self.root / "tc_complex.docx",
            body_xml=(
                # 已有 w:id="9500" 的修订，确保新修订 ID 动态取 9501/9502 而绝不与 9000..9500 冲突
                '<w:p w14:paraId="AAA11111">'
                '<w:ins w:id="9500" w:author="OldAuthor" w:date="2026-01-01T00:00:00Z">'
                '<w:r><w:t>已有修订</w:t></w:r></w:ins>'
                "</w:p>"
                # 跨 3 个 run + proofErr 的匹配
                '<w:p w14:paraId="BBB22222">'
                '<w:r><w:rPr><w:b/></w:rPr><w:t>应当坚持教</w:t></w:r>'
                '<w:proofErr w:type="spellStart"/>'
                '<w:r><w:rPr><w:i/></w:rPr><w:t>育为</w:t></w:r>'
                '<w:proofErr w:type="spellEnd"/>'
                '<w:r><w:t>主原则。</w:t></w:r>'
                "</w:p>"
                # 单 run 内含 <w:tab/>、<w:br/>、<w:cr/>、<w:drawing> 兄弟节点
                '<w:p w14:paraId="CCC33333">'
                '<w:r><w:rPr><w:sz w:val="24"/></w:rPr>'
                '<w:drawing><wp:inline><wp:docPr id="1" name="Pic1"/></wp:inline></w:drawing>'
                '<w:tab/>'
                '<w:t>甲项旧表述</w:t>'
                '<w:br/>'
                '<w:t>乙项正文</w:t>'
                '<w:cr/>'
                '<w:t>丙项结尾</w:t>'
                "</w:r></w:p>"
            ),
        )
        out = self.root / "tc_out.docx"
        res = DK.apply_track_changes(
            src,
            out,
            [
                {"old": "教育为主原则", "new": "最有利于未成年人原则"},
                {"old": "旧表述", "new": "新表述"},
            ],
            author="审校专家",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["applied_count"], 2)
        self.assertTrue(res["original_reconstruct_verify"]["ok"])

        with zipfile.ZipFile(out, "r") as z:
            raw = z.read("word/document.xml")
            self._assert_xml_prefixes_preserved(raw)
            root = etree.fromstring(raw)

            # 校验动态 rev_id：新增修订 ID 严格大于 9500 且互不重复
            new_rev_ids = []
            for el in root.iter():
                if el.tag in (f"{W}del", f"{W}ins") and el.get(f"{W}author") == "审校专家":
                    new_rev_ids.append(int(el.get(f"{W}id")))
            self.assertEqual(new_rev_ids, [9501, 9502, 9503, 9504])

            # 校验 w14:paraId 完整保留（未被旧 hack 误删）
            paras = root.findall(f".//{W}p")
            self.assertEqual(paras[0].get(f"{W14}paraId"), "AAA11111")
            self.assertEqual(paras[1].get(f"{W14}paraId"), "BBB22222")
            self.assertEqual(paras[2].get(f"{W14}paraId"), "CCC33333")

            # 校验第 3 段内 drawing / tab / br / cr 全部无损保留
            p3 = paras[2]
            self.assertIsNotNone(p3.find(f".//{W}drawing"))
            self.assertIsNotNone(p3.find(f".//{W}tab"))
            self.assertIsNotNone(p3.find(f".//{W}br"))
            self.assertIsNotNone(p3.find(f".//{W}cr"))
            # 校验接受修订后的文本完全正确（含未 strip 的前导 \t 与内部 \n）
            from xml.etree import ElementTree as _ET
            acc_root = DG.accept_revisions_in_memory(_ET.fromstring(raw))
            acc_paras = [DG.extract_docx_para_with_notes(p)[0] for p in acc_root.findall(f".//{W}p")]
            self.assertEqual(acc_paras[1], "应当坚持最有利于未成年人原则。")
            self.assertEqual(acc_paras[2], "\t甲项新表述\n乙项正文\n丙项结尾")

    def test_apply_track_changes_pure_deletion_multi_same_para_and_cross_run_siblings(self) -> None:
        """覆盖纯删除（new=''）、同段多处连续替换、跨 run 两端均含非文本子节点以及 target=all/endnotes/非法值。"""
        src = _make_modern_docx(
            self.root / "tc_edge.docx",
            body_xml=(
                # 跨 run 且两端均有非文本节点（run1 前置 tab，run2 后置 br + drawing）+ 同段两次替换 + 纯删除
                '<w:p w14:paraId="E001">'
                '<w:r><w:tab/><w:t>前置甲</w:t></w:r>'
                '<w:r><w:t>乙词与多余词和丙词</w:t><w:br/><w:drawing><wp:inline/></w:drawing><w:t>尾段</w:t></w:r>'
                "</w:p>"
            ),
            endnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:endnotes {MODERN_DOC_NS}>'
                '<w:endnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:endnote>'
                '<w:endnote w:id="1"><w:p><w:r><w:endnoteRef/></w:r><w:r><w:t>尾注旧词。</w:t></w:r></w:p></w:endnote>'
                "</w:endnotes>"
            ),
        )
        out = self.root / "tc_edge_out.docx"
        res = DK.apply_track_changes(
            src,
            out,
            [
                {"old": "甲乙词", "new": "新甲乙"},
                {"old": "多余词", "new": ""},
                {"old": "丙词", "new": "新丙"},
                {"old": "尾注旧词", "new": "尾注新词"},
            ],
            target="all",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["applied_count"], 4)
        self.assertTrue(res["original_reconstruct_verify"]["ok"])

        with zipfile.ZipFile(out, "r") as z:
            doc_raw = z.read("word/document.xml")
            en_raw = z.read("word/endnotes.xml")
            self._assert_xml_prefixes_preserved(doc_raw)
            self._assert_xml_prefixes_preserved(en_raw)
            droot = etree.fromstring(doc_raw)
            self.assertEqual(len(droot.findall(f".//{W}del")), 3)
            self.assertEqual(len(droot.findall(f".//{W}ins")), 2, "纯删除不应生成空的 w:ins")
            self.assertIsNotNone(droot.find(f".//{W}tab"))
            self.assertIsNotNone(droot.find(f".//{W}br"))
            self.assertIsNotNone(droot.find(f".//{W}drawing"))
            self.assertIn("尾注新词", en_raw.decode("utf-8"))

        with self.assertRaises(ValueError):
            DK.apply_track_changes(src, self.root / "bad_tgt.docx", [{"old": "a", "new": "b"}], target="invalid")

    def test_apply_track_changes_skips_footnotes_and_field_codes(self) -> None:
        """严禁跨脚注引注符或触碰 Word 域代码/域结果，确保 Zotero 活域与脚注零损坏。"""
        src = _make_modern_docx(
            self.root / "tc_protected.docx",
            body_xml=(
                '<w:p>'
                '<w:r><w:t>跨注前</w:t></w:r>'
                '<w:r><w:footnoteReference w:id="1"/></w:r>'
                '<w:r><w:t>跨注后</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText xml:space="preserve"> ADDIN ZOTERO_ITEM CSL_CITATION {} </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>域内目标词</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
                '<w:r><w:t>域外目标词</w:t></w:r>'
                "</w:p>"
            ),
            footnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:footnotes {MODERN_DOC_NS}>'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:footnoteRef/></w:r><w:r><w:t>脚注旧引文</w:t></w:r></w:p></w:footnote>'
                "</w:footnotes>"
            ),
        )
        out = self.root / "tc_protected_out.docx"
        res = DK.apply_track_changes(
            src,
            out,
            [
                {"old": "跨注前跨注后", "new": "绝不应命中"},
                {"old": "域内目标词", "new": "绝不应改域结果"},
                {"old": "域外目标词", "new": "域外已替换"},
            ],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["applied_count"], 1)
        with zipfile.ZipFile(out, "r") as z:
            doc_str = z.read("word/document.xml").decode("utf-8")
            self.assertIn('w:footnoteReference w:id="1"', doc_str)
            self.assertIn("<w:t>域内目标词</w:t>", doc_str)
            self.assertIn("域外已替换", doc_str)

        # 测试 target="footnotes" 仅修改脚注且保留 footnoteRef + 通过防篡改验收
        out_fn = self.root / "tc_fn_out.docx"
        res_fn = DK.apply_track_changes(
            src,
            out_fn,
            [{"old": "脚注旧引文", "new": "脚注新引文"}],
            target="footnotes",
        )
        self.assertTrue(res_fn["ok"], res_fn)
        self.assertEqual(res_fn["applied_count"], 1)
        self.assertTrue(res_fn["original_reconstruct_verify"]["ok"])
        with zipfile.ZipFile(out_fn, "r") as z:
            fn_raw = z.read("word/footnotes.xml")
            self._assert_xml_prefixes_preserved(fn_raw)
            fn_str = fn_raw.decode("utf-8")
            self.assertIn("<w:footnoteRef/>", fn_str)
            self.assertIn("<w:delText", fn_str)
            self.assertIn("脚注新引文", fn_str)

    def test_verify_track_changes_catches_lost_tab_or_footnote_corruption(self) -> None:
        """防篡改验收不仅核对文字，还捕获 tab/br 丢失与脚注篡改。"""
        src = _make_modern_docx(
            self.root / "v_orig.docx",
            body_xml='<w:p><w:r><w:t>前</w:t><w:tab/><w:t>后</w:t></w:r></w:p>',
            footnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:footnotes {MODERN_DOC_NS}>'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:t>原脚注</w:t></w:r></w:p></w:footnote>'
                "</w:footnotes>"
            ),
        )
        lost_tab = _make_modern_docx(
            self.root / "v_lost_tab.docx",
            body_xml='<w:p><w:r><w:t>前</w:t><w:t>后</w:t></w:r></w:p>',
            footnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:footnotes {MODERN_DOC_NS}>'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:t>原脚注</w:t></w:r></w:p></w:footnote>'
                "</w:footnotes>"
            ),
        )
        chk1 = DK.verify_track_changes_original(src, lost_tab)
        self.assertFalse(chk1["ok"])
        self.assertGreater(chk1["mismatch_count"], 0)

        bad_fn = _make_modern_docx(
            self.root / "v_bad_fn.docx",
            body_xml='<w:p><w:r><w:t>前</w:t><w:tab/><w:t>后</w:t></w:r></w:p>',
            footnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:footnotes {MODERN_DOC_NS}>'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:t>被篡改脚注</w:t></w:r></w:p></w:footnote>'
                "</w:footnotes>"
            ),
        )
        chk2 = DK.verify_track_changes_original(src, bad_fn)
        self.assertFalse(chk2["ok"])
        self.assertEqual(chk2["mismatches"][0]["part"], "word/footnotes.xml")

    def test_move_note_refs_closing_quotes_brackets_and_intervening_nodes(self) -> None:
        """move_note_refs_before_punct 精准处理 。” / 。） / 。’ / ？” / ！” / .) / ."、分 run 标点簇、书签/proofErr 透明节点，且不误移无标点右引号与缩写。"""
        src = _make_modern_docx(
            self.root / "note_refs.docx",
            body_xml=(
                # 1. 。” + bookmarkEnd + proofErr 隔开
                '<w:p w14:paraId="D001">'
                '<w:bookmarkStart w:id="1" w:name="b1"/>'
                '<w:r><w:t>他说：“法益保护优先。”</w:t></w:r>'
                '<w:bookmarkEnd w:id="1"/>'
                '<w:proofErr w:type="spellEnd"/>'
                '<w:r><w:footnoteReference w:id="1"/></w:r>'
                "</w:p>"
                # 2. 。）与 。’（其中 。 与 ’ 分属不同 run）
                '<w:p w14:paraId="D002">'
                '<w:r><w:t>（见前文论述。）</w:t></w:r><w:r><w:footnoteReference w:id="2"/></w:r>'
                '<w:r><w:t>以及‘局部引文。</w:t></w:r><w:r><w:t>’</w:t></w:r><w:r><w:footnoteReference w:id="3"/></w:r>'
                "</w:p>"
                # 3. ？” 与 ！”
                '<w:p w14:paraId="D003">'
                '<w:r><w:t>他反问：“何以如此？”</w:t></w:r><w:r><w:footnoteReference w:id="4"/></w:r>'
                '<w:r><w:t>他呼吁：“务必慎重！”</w:t></w:r><w:r><w:footnoteReference w:id="5"/></w:r>'
                "</w:p>"
                # 4. 英文 .) 与 ."
                '<w:p w14:paraId="D004">'
                '<w:r><w:t>See comparative rule (Article 5.)</w:t></w:r><w:r><w:footnoteReference w:id="6"/></w:r>'
                '<w:r><w:t> He wrote "due process."</w:t></w:r><w:r><w:footnoteReference w:id="7"/></w:r>'
                "</w:p>"
                # 5. 合法不该移动：无标点右引号 “概念”[8]、英文缩写 U.S.[9]
                '<w:p w14:paraId="D005">'
                '<w:r><w:t>所谓“最有利于未成年人”</w:t></w:r><w:r><w:footnoteReference w:id="8"/></w:r>'
                '<w:r><w:t>源自 U.S.</w:t></w:r><w:r><w:footnoteReference w:id="9"/></w:r>'
                '<w:r><w:t>实务。</w:t></w:r>'
                "</w:p>"
            ),
            footnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:footnotes {MODERN_DOC_NS}>'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                + "".join(
                    f'<w:footnote w:id="{i}"><w:p><w:r><w:t>注{i}</w:t></w:r></w:p></w:footnote>'
                    for i in range(1, 10)
                )
                + "</w:footnotes>"
            ),
        )
        out = self.root / "note_refs_fixed.docx"
        res = DK.move_note_refs_before_punct(src, out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["moved_count"], 7)

        with zipfile.ZipFile(out, "r") as z:
            raw = z.read("word/document.xml")
            self._assert_xml_prefixes_preserved(raw)
            root = etree.fromstring(raw)

            # 逐段序列验证注码精确位于标点簇之前，且 bookmark/proofErr 保留完好
            def _para_tokens(p_el: etree._Element) -> str:
                toks: list[str] = []
                for el in p_el.iter():
                    if el.tag == f"{W}t" and el.text:
                        toks.append(el.text)
                    elif el.tag == f"{W}footnoteReference":
                        toks.append(f"[{el.get(f'{W}id')}]")
                return "".join(toks)

            paras = root.findall(f".//{W}p")
            self.assertEqual(_para_tokens(paras[0]), "他说：“法益保护优先[1]。”")
            self.assertIsNotNone(paras[0].find(f"{W}bookmarkStart"))
            self.assertIsNotNone(paras[0].find(f"{W}bookmarkEnd"))
            self.assertIsNotNone(paras[0].find(f"{W}proofErr"))
            self.assertEqual(_para_tokens(paras[1]), "（见前文论述[2]。）以及‘局部引文[3]。’")
            self.assertEqual(_para_tokens(paras[2]), "他反问：“何以如此[4]？”他呼吁：“务必慎重[5]！”")
            self.assertEqual(_para_tokens(paras[3]), 'See comparative rule (Article 5[6].) He wrote "due process[7]."')
            # 第 5 段两个合法注码原位不动
            self.assertEqual(_para_tokens(paras[4]), "所谓“最有利于未成年人”[8]源自 U.S.[9]实务。")

        # 经 draft_gate cn-law-strict 验证不再出现中文标点后注码
        gate = DG.audit_file(out, mode="draft", profile="cn-law-strict")
        self.assertEqual(gate["hard_fails"].get("note_after_punct", []), [])

    def test_move_note_refs_consecutive_endnotes_tab_preserve_and_noop_bytes(self) -> None:
        """覆盖连续双注码（。”[1][2]）、尾注引用、含前置 tab 的单标点 run 保留 tab，以及无错位时 document.xml 逐字节不变。"""
        src = _make_modern_docx(
            self.root / "note_edge.docx",
            body_xml=(
                '<w:p w14:paraId="F001">'
                '<w:r><w:t>连续双注：“引文。”</w:t></w:r>'
                '<w:r><w:footnoteReference w:id="1"/></w:r>'
                '<w:r><w:footnoteReference w:id="2"/></w:r>'
                "</w:p>"
                '<w:p w14:paraId="F002">'
                '<w:r><w:tab/><w:t>。</w:t></w:r>'
                '<w:r><w:endnoteReference w:id="1"/></w:r>'
                "</w:p>"
            ),
            endnotes_xml=(
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:endnotes {MODERN_DOC_NS}>'
                '<w:endnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:endnote>'
                '<w:endnote w:id="1"><w:p><w:r><w:t>尾注1</w:t></w:r></w:p></w:endnote>'
                "</w:endnotes>"
            ),
        )
        out = self.root / "note_edge_out.docx"
        res = DK.move_note_refs_before_punct(src, out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["moved_count"], 3)
        with zipfile.ZipFile(out, "r") as z:
            root = etree.fromstring(z.read("word/document.xml"))
            paras = root.findall(f".//{W}p")
            # 第 1 段两个连续注码均移至 。” 之前
            toks0 = []
            for el in paras[0].iter():
                if el.tag == f"{W}t" and el.text:
                    toks0.append(el.text)
                elif el.tag == f"{W}footnoteReference":
                    toks0.append(f"[{el.get(f'{W}id')}]")
            self.assertEqual("".join(toks0), "连续双注：“引文[1][2]。”")
            # 第 2 段前置 <w:tab/> 完好保留，尾注移到句号前
            self.assertIsNotNone(paras[1].find(f".//{W}tab"))
            toks1 = []
            for el in paras[1].iter():
                if el.tag == f"{W}tab":
                    toks1.append("\t")
                elif el.tag == f"{W}t" and el.text:
                    toks1.append(el.text)
                elif el.tag == f"{W}endnoteReference":
                    toks1.append(f"[E{el.get(f'{W}id')}]")
            self.assertEqual("".join(toks1), "\t[E1]。")

        # 再次运行应为 0 处移动且 document.xml 逐字节不变
        out2 = self.root / "note_edge_noop.docx"
        res2 = DK.move_note_refs_before_punct(out, out2)
        self.assertEqual(res2["moved_count"], 0)
        with zipfile.ZipFile(out, "r") as z1, zipfile.ZipFile(out2, "r") as z2:
            self.assertEqual(z1.read("word/document.xml"), z2.read("word/document.xml"))

    def test_apply_track_changes_multi_paragraph_field_goback_bookmark_and_instr_verify(self) -> None:
        """跨段复杂域（如 ZOTERO_BIBL/TOC）绝不被修改；Word 自动插入的 _GoBack 书签不阻断跨 run 匹配；验收同时捕获 instrText 篡改。"""
        src = _make_modern_docx(
            self.root / "tc_multifld.docx",
            body_xml=(
                # 跨 3 段的 ZOTERO_BIBL 复杂域
                '<w:p w14:paraId="M001">'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText xml:space="preserve"> ADDIN ZOTERO_BIBL {} </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>第一条文献</w:t></w:r>'
                "</w:p>"
                '<w:p w14:paraId="M002"><w:r><w:t>第二条文献跨段目标词</w:t></w:r></w:p>'
                '<w:p w14:paraId="M003"><w:r><w:t>第三条跨段目标词</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
                # 同段内既有 Zotero 域内目标词，又有域外目标词
                '<w:p w14:paraId="M004">'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText> ADDIN ZOTERO_ITEM {} </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>重复目标词</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
                '<w:r><w:t>后接重复目标词</w:t></w:r>'
                "</w:p>"
                # 正文跨段目标词 + _GoBack 书签跨 run 切分
                '<w:p w14:paraId="M005">'
                '<w:r><w:t>正文跨段目标词与最有利</w:t></w:r>'
                '<w:bookmarkStart w:id="0" w:name="_GoBack"/><w:bookmarkEnd w:id="0"/>'
                '<w:r><w:t>于未成年人。</w:t></w:r>'
                "</w:p>"
            ),
        )
        out = self.root / "tc_multifld_out.docx"
        res = DK.apply_track_changes(
            src,
            out,
            [
                {"old": "跨段目标词", "new": "替换词"},
                {"old": "重复目标词", "new": "域外已改"},
                {"old": "最有利于未成年人", "new": "儿童利益最大化"},
            ],
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["applied_count"], 3)
        with zipfile.ZipFile(out, "r") as z:
            raw = z.read("word/document.xml")
            self._assert_xml_prefixes_preserved(raw)
            root = etree.fromstring(raw)
            paras = root.findall(f".//{W}p")
            # 跨段域内第 2、3 段完全未动
            self.assertEqual(paras[1].find(f".//{W}del"), None)
            self.assertEqual(paras[2].find(f".//{W}del"), None)
            # 第 4 段仅域外命中，域内原样保留
            p4_txt = etree.tostring(paras[3], encoding="unicode")
            self.assertIn("<w:t>重复目标词</w:t>", p4_txt)
            self.assertIn("域外已改", p4_txt)
            # 第 5 段跨 _GoBack 书签命中且书签成对保留
            self.assertIsNotNone(paras[4].find(f"{W}bookmarkStart"))
            self.assertIsNotNone(paras[4].find(f"{W}bookmarkEnd"))
            self.assertIn("儿童利益最大化", etree.tostring(paras[4], encoding="unicode"))

        # 验证 verify_track_changes_original 能捕获 instrText 篡改
        corrupted = _make_modern_docx(
            self.root / "tc_instr_bad.docx",
            body_xml=(
                '<w:p w14:paraId="M001">'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText xml:space="preserve"> CORRUPTED_FIELD </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>第一条文献</w:t></w:r>'
                "</w:p>"
                '<w:p w14:paraId="M002"><w:r><w:t>第二条文献目标词</w:t></w:r></w:p>'
                '<w:p w14:paraId="M003"><w:r><w:t>第三条目标词</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
                '<w:p w14:paraId="M004">'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText> ADDIN ZOTERO_ITEM {} </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>重复目标词</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
                '<w:r><w:t>后接重复目标词</w:t></w:r>'
                "</w:p>"
                '<w:p w14:paraId="M005">'
                '<w:r><w:t>正文目标词与最有利</w:t></w:r>'
                '<w:bookmarkStart w:id="0" w:name="_GoBack"/><w:bookmarkEnd w:id="0"/>'
                '<w:r><w:t>于未成年人。</w:t></w:r>'
                "</w:p>"
            ),
        )
        v_bad = DK.verify_track_changes_original(src, corrupted)
        self.assertFalse(v_bad["ok"])
        self.assertTrue(v_bad["mismatches"][0].get("struct_mismatch"))

    def test_move_note_refs_mixed_runs_abbreviations_and_ellipsis(self) -> None:
        """混合 run（同 <w:r> 内并存正文与注码）不跨句错搬句号；英文缩写 (U.S.)/(Smith et al.) 与省略号 \"wait...\" 不被拆分。"""
        # 1. 不应移动的安全样本（必须 0 处移动且 document.xml 逐字节不变）
        noop_src = _make_modern_docx(
            self.root / "note_noop_safe.docx",
            body_xml=(
                # 前句有句号，后一个混合 run 内正文在注码之前 → 绝不能把前句句号搬到本句末！
                '<w:p><w:r><w:t>上句结束。</w:t></w:r><w:r><w:t>下句内容</w:t><w:footnoteReference w:id="1"/></w:r></w:p>'
                # 英文/法学缩写（含跨 run 拆分 U.S + .)）与英文省略号
                '<w:p>'
                '<w:r><w:t>See (U.S.)</w:t></w:r><w:r><w:footnoteReference w:id="2"/></w:r>'
                '<w:r><w:t> and (Smith et al.)</w:t></w:r><w:r><w:footnoteReference w:id="3"/></w:r>'
                '<w:r><w:t> and (U.S</w:t></w:r><w:r><w:t>.)</w:t></w:r><w:r><w:footnoteReference w:id="4"/></w:r>'
                '<w:r><w:t> and "wait..."</w:t></w:r><w:r><w:footnoteReference w:id="5"/></w:r>'
                "</w:p>"
            ),
        )
        noop_out = self.root / "note_noop_safe_out.docx"
        r_noop = DK.move_note_refs_before_punct(noop_src, noop_out)
        self.assertEqual(r_noop["moved_count"], 0)
        with zipfile.ZipFile(noop_src, "r") as z1, zipfile.ZipFile(noop_out, "r") as z2:
            self.assertEqual(z1.read("word/document.xml"), z2.read("word/document.xml"))

        # 2. 混合 run 中真正错位的注码应精准拆 run 并把标点放在注码之后、后续正文之前
        mix_src = _make_modern_docx(
            self.root / "note_mixed.docx",
            body_xml=(
                '<w:p><w:r><w:t>上句结束。</w:t></w:r><w:r><w:footnoteReference w:id="1"/><w:t>下句内容</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>结束。”</w:t><w:footnoteReference w:id="2"/></w:r></w:p>'
                '<w:p><w:r><w:t>前文</w:t><w:footnoteReference w:id="3"/><w:t>后文。</w:t><w:footnoteReference w:id="4"/></w:r></w:p>'
            ),
        )
        mix_out = self.root / "note_mixed_out.docx"
        r_mix = DK.move_note_refs_before_punct(mix_src, mix_out)
        self.assertEqual(r_mix["moved_count"], 3)
        with zipfile.ZipFile(mix_out, "r") as z:
            root = etree.fromstring(z.read("word/document.xml"))
            paras = root.findall(f".//{W}p")

            def _tok(p_el: etree._Element) -> str:
                return "".join(
                    (el.text or "") if el.tag == f"{W}t" else f"[{el.get(f'{W}id')}]"
                    for el in p_el.iter()
                    if el.tag in (f"{W}t", f"{W}footnoteReference")
                )

            self.assertEqual(_tok(paras[0]), "上句结束[1]。下句内容")
            self.assertEqual(_tok(paras[1]), "结束[2]。”")
            self.assertEqual(_tok(paras[2]), "前文[3]后文[4]。")


if __name__ == "__main__":
    unittest.main()
