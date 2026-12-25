# -*- coding: utf-8 -*-
"""draft_gate.py 专项回归测试：
  - hangul_leak 在默认 general 档案中作为温和提示（advisories）浮现，forbid_hangul=True 时升格为硬检查，
    且 format_human_report() 输出人类可读中文标签
  - load_docx() 与 load_markdown() 在参考文献后遇到顶层章节（附录 / Appendix / 后记 / 致谢）时复位 in_references，
    不静默跳过附录正文；同时保留参考文献内分类小标题（一、著作类）不提前退出
  - DOCX 提取：<w:br/> 与 <w:cr/> 作为换行分隔、<w:txbxContent> 独立隔离（不混拼进宿主段落且处理 mc:AlternateContent）、
    页眉/页脚缺陷扫描不误报页码、_parse_notes_part 使用 .iter() 提取脚注内嵌套段落（SDT/表格）
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
import zipfile

SRC = pathlib.Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import draft_gate as DG


def _make_docx(
    out_path: pathlib.Path,
    *,
    body_xml: str,
    footnotes_xml: str | None = None,
    header1_xml: str | None = None,
    footer1_xml: str | None = None,
    styles_xml: str | None = None,
) -> pathlib.Path:
    ns = (
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
        'xmlns:v="urn:schemas-microsoft-com:vml"'
    )
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document {ns}><w:body>{body_xml}<w:sectPr/></w:body></w:document>'
    )
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", doc_xml.encode("utf-8"))
        if footnotes_xml is not None:
            z.writestr("word/footnotes.xml", footnotes_xml.encode("utf-8"))
        if header1_xml is not None:
            z.writestr("word/header1.xml", header1_xml.encode("utf-8"))
        if footer1_xml is not None:
            z.writestr("word/footer1.xml", footer1_xml.encode("utf-8"))
        if styles_xml is not None:
            z.writestr("word/styles.xml", styles_xml.encode("utf-8"))
    return out_path


class TestDraftGateHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hangul_leak_in_default_general_profile_and_human_report_label(self) -> None:
        """默认 general 档案下 hangul_leak 以提示项呈现且不判失败；启用 forbid_hangul 升格为硬失败；人类报告输出中文标签。"""
        md = self.root / "hangul.md"
        md.write_text("# 测试标题\n\n正文段落正常论述，但意外夹入韩文乱码 테스트 字符。\n", encoding="utf-8")

        res_gen = DG.audit_file(md, mode="draft", profile="general")
        self.assertTrue(res_gen["ok"])
        self.assertEqual(res_gen["exit_code"], 0)
        self.assertIn("hangul_leak", res_gen["advisories"])
        self.assertNotIn("hangul_leak", res_gen["hard_fails"])

        report_gen = DG.format_human_report(res_gen)
        self.assertIn("异常韩文字符漏入", report_gen)

        res_hard = DG.audit_file(md, mode="draft", profile="general", custom_rules={"forbid_hangul": True})
        self.assertFalse(res_hard["ok"])
        self.assertEqual(res_hard["exit_code"], 1)
        self.assertTrue(res_hard["hard_fails"].get("hangul_leak"))
        self.assertNotIn("hangul_leak", res_hard["advisories"])

        report_hard = DG.format_human_report(res_hard)
        self.assertIn("异常韩文字符漏入", report_hard)
        self.assertIn("FAIL (1)", report_hard)

    def test_in_references_resets_on_appendix_in_markdown(self) -> None:
        """Markdown 参考文献后出现附录/Appendix/后记/致谢时必须复位 in_references，确保附录正文受全部规则检查。"""
        md = self.root / "with_appendix.md"
        md.write_text(
            "# 论文主标题\n\n"
            "## 一、正文首章\n\n"
            "正文规范论述。\n\n"
            "## 参考文献\n\n"
            "### 一、著作类\n\n"
            "1. 张三：《未成年人司法》，法律出版社2024年版。\n\n"
            "## 附录一：编码说明\n\n"
            '附录正文误留 "直引号" 以及 «key:ABCD1234» 泄露。\n\n'
            "## 后记\n\n"
            "后记内容同样应纳入正文检测，包含 TODO 占位。\n",
            encoding="utf-8",
        )
        loaded = DG.load_markdown(md)
        # 著作类与条目留在 ref_paras；附录正文与后记正文进入 body_paras
        self.assertEqual(len(loaded["ref_paras"]), 2)
        self.assertTrue(any("附录正文" in p for p in loaded["body_paras"]))
        self.assertTrue(any("后记内容" in p for p in loaded["body_paras"]))
        self.assertTrue(any("附录一" in h["text"] for h in loaded["headings"]))
        self.assertTrue(any("后记" in h["text"] for h in loaded["headings"]))

        res = DG.audit_file(md, mode="submission", profile="general")
        self.assertFalse(res["ok"])
        self.assertTrue(res["hard_fails"]["straight_quotes_body"], "附录正文中的半角直引号不应被跳过")
        self.assertTrue(res["hard_fails"]["paperpiggy_leak"], "附录正文中的内部 key 泄露不应被跳过")
        self.assertTrue(res["pollution_hits"], "后记中的 TODO 占位不应被跳过")

        # 测试英文 References + Appendix A + Acknowledgements（无 # 号纯文本标题）
        en_md = self.root / "en_appendix.md"
        en_md.write_text(
            "# Study Title\n\n"
            "Main body paragraph with normal prose.\n\n"
            "References\n\n"
            "Smith, J. (2024). Appendix to Report on Reform, Oxford Press.\n\n"
            "Appendix A: Data Codebook\n\n"
            "This appendix paragraph leaves [INSERT TABLE HERE] uncleaned.\n\n"
            "Acknowledgements\n\n"
            "Thanks to reviewers.\n",
            encoding="utf-8",
        )
        en_loaded = DG.load_markdown(en_md)
        self.assertEqual(len(en_loaded["ref_paras"]), 1, "句号结尾的参考文献条目不应误退出 in_references")
        self.assertTrue(any("INSERT TABLE HERE" in p for p in en_loaded["body_paras"]))
        en_res = DG.audit_file(en_md, mode="submission", profile="en-journal")
        self.assertFalse(en_res["ok"])
        self.assertTrue(en_res["pollution_hits"])

    def test_in_references_resets_on_appendix_in_docx(self) -> None:
        """DOCX 参考文献后出现附录/致谢/Appendix（含带 Heading 样式与无样式）时复位 in_references，不静默跳过附录。"""
        src = _make_docx(
            self.root / "docx_appendix.docx",
            body_xml=(
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>一、引言</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>正常中文正文。</w:t></w:r></w:p>'
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>参考文献</w:t></w:r></w:p>'
                '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>一、著作类</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>张三：《法学研究》，2024年。</w:t></w:r></w:p>'
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>附录</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>附录里残留 "半角直引号" 与 **残留粗体**。</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>致谢</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>致谢部分包含待补信息与 TODO。</w:t></w:r></w:p>'
            ),
        )
        loaded = DG.load_docx(src)
        self.assertEqual(len(loaded["ref_paras"]), 2)
        self.assertTrue(any("附录里残留" in p for p in loaded["body_paras"]))
        self.assertTrue(any("致谢部分包含" in p for p in loaded["body_paras"]))

        res = DG.audit_file(src, mode="submission", profile="general")
        self.assertFalse(res["ok"])
        self.assertTrue(res["hard_fails"]["straight_quotes_body"])
        self.assertTrue(res["hard_fails"]["docx_markdown_leak"])
        self.assertTrue(res["pollution_hits"])

    def test_docx_br_cr_separators_and_textbox_isolation(self) -> None:
        """<w:br/> 与 <w:cr/> 作为换行分隔不粘连词；<w:txbxContent> 独立隔离（不污染宿主段落，且自身缺陷仍被捕获，mc:AlternateContent 不重复）。"""
        src = _make_docx(
            self.root / "br_txbx.docx",
            body_xml=(
                # 1. <w:br/> 与 <w:cr/> 隔开 TODO 与邻词（若不转换行，会粘连成 前文TODO后文 导致漏检或词数错乱）
                '<w:p><w:r><w:t>前文</w:t><w:br/><w:t>TODO</w:t><w:cr/><w:t>后文</w:t></w:r></w:p>'
                # 2. 中文宿主段落内嵌英文文本框（含 mc:AlternateContent Choice+Fallback）：
                #    文本框的英文直引号不应污染中文宿主段落，但文本框内的 «key:TXBX1234» 泄露必须被检出且仅报一次！
                '<w:p>'
                '<w:r><w:t>纯中文宿主段落开始，</w:t></w:r>'
                '<w:r><mc:AlternateContent>'
                '<mc:Choice Requires="wps"><w:drawing><wps:txbx><w:txbxContent>'
                '<w:p><w:r><w:t>Figure 1: "English note" «key:TXBX1234»</w:t></w:r></w:p>'
                '</w:txbxContent></wps:txbx></w:drawing></mc:Choice>'
                '<mc:Fallback><w:pict><v:shape><v:textbox><w:txbxContent>'
                '<w:p><w:r><w:t>Figure 1: "English note" «key:TXBX1234»</w:t></w:r></w:p>'
                '</w:txbxContent></v:textbox></v:shape></w:pict></mc:Fallback>'
                '</mc:AlternateContent></w:r>'
                '<w:r><w:t>纯中文宿主段落结束。</w:t></w:r>'
                '</w:p>'
            ),
        )
        loaded = DG.load_docx(src)
        self.assertEqual(loaded["body_paras"][0], "前文\nTODO\n后文")
        self.assertEqual(loaded["body_paras"][1], "纯中文宿主段落开始，纯中文宿主段落结束。")
        self.assertEqual(loaded["textbox_paras"], ['Figure 1: "English note" «key:TXBX1234»'])

        res = DG.audit_file(src, mode="submission", profile="general")
        # 宿主段落不受文本框内英文直引号污染
        self.assertEqual(res["hard_fails"]["straight_quotes_body"], [])
        # 文本框泄露精确检出且因 AlternateContent 去重仅命中 1 次
        self.assertEqual(len(res["hard_fails"]["paperpiggy_leak"]), 1)
        self.assertIn("文本框1", res["hard_fails"]["paperpiggy_leak"][0])
        # <w:br/> 隔开的 TODO 被污染防火墙精准捕获
        self.assertTrue(any("TODO" in h for h in res["pollution_hits"]))

    def test_docx_header_footer_scan_no_false_positive_on_page_numbers(self) -> None:
        """页眉/页脚中常见页码格式（含罗马数字 XXX、第X页共Y页、Page X of Y）零误报，但残留 key 与占位符必被捕获。"""
        # 1. 干净页眉与各类页码页脚
        clean_docx = _make_docx(
            self.root / "hf_clean.docx",
            body_xml='<w:p><w:r><w:t>规范中文正文。</w:t></w:r></w:p>',
            header1_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:r><w:t>法学研究 2025年第1期</w:t></w:r></w:p>'
                "</w:hdr>"
            ),
            footer1_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText> PAGE </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>XXX</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
                '<w:p><w:r><w:t>第 1 页 共 20 页</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>- 12 -</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>Page 3 of 15</w:t></w:r></w:p>'
                "</w:ftr>"
            ),
        )
        r_clean = DG.audit_file(clean_docx, mode="submission", profile="cn-law-strict")
        self.assertTrue(r_clean["ok"], f"合法页眉与页码绝不应误报: {r_clean['hard_fails']} / {r_clean['pollution_hits']}")

        # 2. 含内部 key 泄露与未填占位词的页眉/页脚
        dirty_docx = _make_docx(
            self.root / "hf_dirty.docx",
            body_xml='<w:p><w:r><w:t>规范中文正文。</w:t></w:r></w:p>',
            header1_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:r><w:t>审稿稿 «key:HDR99999»</w:t></w:r></w:p>'
                "</w:hdr>"
            ),
            footer1_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:r><w:t>[AUTHOR NAME] 待替换页脚</w:t></w:r></w:p>'
                "</w:ftr>"
            ),
        )
        r_dirty = DG.audit_file(dirty_docx, mode="submission", profile="general")
        self.assertFalse(r_dirty["ok"])
        self.assertTrue(any("页眉(header1.xml)" in x for x in r_dirty["hard_fails"]["paperpiggy_leak"]))
        self.assertTrue(any("页脚(footer1.xml)" in x for x in r_dirty["pollution_hits"]))

    def test_parse_notes_part_iter_finds_nested_paragraphs_in_sdt_and_table(self) -> None:
        """_parse_notes_part 使用 .iter() 提取脚注内嵌于 SDT 或表格中的 <w:p>，不遗漏缺陷。"""
        src = _make_docx(
            self.root / "nested_fn.docx",
            body_xml='<w:p><w:r><w:t>正文引用</w:t></w:r><w:r><w:footnoteReference w:id="1"/></w:r></w:p>',
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1">'
                '<w:sdt><w:sdtContent><w:p><w:r><w:t>SDT内脚注 «key:FNSDT123»</w:t></w:r></w:p></w:sdtContent></w:sdt>'
                '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>脚注表内 TODO</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
                "</w:footnote></w:footnotes>"
            ),
        )
        loaded = DG.load_docx(src)
        self.assertEqual(len(loaded["footnotes"]), 1)
        self.assertIn("SDT内脚注", loaded["footnotes"][0]["text"])
        self.assertIn("脚注表内 TODO", loaded["footnotes"][0]["text"])

        res = DG.audit_file(src, mode="submission", profile="general")
        self.assertFalse(res["ok"])
        self.assertTrue(res["hard_fails"]["paperpiggy_leak"])
        self.assertTrue(res["pollution_hits"])

    def test_docx_deleted_defect_in_header_and_br_between_cjk_ascii_and_txbx_in_table(self) -> None:
        """页眉中已删除的修订缺陷不误报；中文与英文间的 <w:br/> 不误报 cjk_ascii_space；表格内嵌文本框独立扫描不重复。"""
        src = _make_docx(
            self.root / "edge_combos.docx",
            body_xml=(
                # 中文 + <w:br/> + English 在 cn-law-strict 下不应误报 cjk_ascii_space
                '<w:p><w:r><w:t>中文标题行</w:t><w:br/><w:t>EnglishSubtitle</w:t></w:r></w:p>'
                # 表格单元格内嵌文本框（含 mc:AlternateContent）
                '<w:tbl><w:tr><w:tc><w:p>'
                '<w:r><w:t>单元格文字</w:t></w:r>'
                '<w:r><mc:AlternateContent>'
                '<mc:Choice Requires="wps"><w:drawing><wps:txbx><w:txbxContent>'
                '<w:p><w:r><w:t>表内文本框 «key:TBLTX123»</w:t></w:r></w:p>'
                '</w:txbxContent></wps:txbx></w:drawing></mc:Choice>'
                '<mc:Fallback><w:pict><v:shape><v:textbox><w:txbxContent>'
                '<w:p><w:r><w:t>表内文本框 «key:TBLTX123»</w:t></w:r></w:p>'
                '</w:txbxContent></v:textbox></v:shape></w:pict></mc:Fallback>'
                '</mc:AlternateContent></w:r>'
                '</w:p></w:tc></w:tr></w:tbl>'
            ),
            header1_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:r><w:t>正常页眉</w:t></w:r>'
                '<w:del w:id="1" w:author="A"><w:r><w:delText>TODO «key:DEL99999»</w:delText></w:r></w:del>'
                "</w:p></w:hdr>"
            ),
        )
        loaded = DG.load_docx(src)
        self.assertEqual(loaded["table_paras"], ["单元格文字"])
        self.assertEqual(loaded["textbox_paras"], ["表内文本框 «key:TBLTX123»"])

        res = DG.audit_file(src, mode="submission", profile="cn-law-strict")
        self.assertEqual(res["hard_fails"]["cjk_ascii_space"], [])
        self.assertEqual(res["pollution_hits"], [])
        # 仅命中 1 处表格内文本框的 key 泄露，未误报页眉已删的 DEL99999
        self.assertEqual(len(res["hard_fails"]["paperpiggy_leak"]), 1)
        self.assertIn("TBLTX123", res["hard_fails"]["paperpiggy_leak"][0])

    def test_header_footer_plain_xxx_caught_and_mixed_title_page_field_clean(self) -> None:
        """页眉纯文本 XXX 占位符与 LLM 禁用词绝不被罗马页码吞掉；而跑题页眉/页脚与 PAGE/NUMPAGES 域（含 fldSimple）同段混排零误报。"""
        # 1. 跑题页眉/页脚与 PAGE 域（罗马 XXX）及 fldSimple、第[PAGE]页共[NUMPAGES]页混排 → 零误报
        mixed_ok = _make_docx(
            self.root / "hf_mixed_ok.docx",
            body_xml='<w:p><w:r><w:t>规范中文正文。</w:t></w:r></w:p>',
            header1_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:r><w:t>法学研究 2025年第1期</w:t></w:r><w:r><w:tab/></w:r>'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText> PAGE \\* ROMAN </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>XXX</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
                "</w:hdr>"
            ),
            footer1_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:fldSimple w:instr=" PAGE \\* ROMAN "><w:r><w:t>XXX</w:t></w:r></w:fldSimple></w:p>'
                '<w:p><w:r><w:t>第 </w:t></w:r>'
                '<w:fldSimple w:instr=" PAGE "><w:r><w:t>1</w:t></w:r></w:fldSimple>'
                '<w:r><w:t> 页 共 </w:t></w:r>'
                '<w:fldSimple w:instr=" NUMPAGES "><w:r><w:t>20</w:t></w:r></w:fldSimple>'
                '<w:r><w:t> 页</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>— iv —</w:t></w:r></w:p>'
                "</w:ftr>"
            ),
        )
        r_ok = DG.audit_file(mixed_ok, mode="submission", profile="cn-law-strict")
        self.assertTrue(r_ok["ok"], f"跑题与真实 PAGE 域混排不应误报: {r_ok['pollution_hits']} / {r_ok['hard_fails']}")

        # 2. 纯文本 XXX（非 PAGE 域）必须被占位符防火墙捕获；纯文本 LLM 必须受自定义禁用词约束
        plain_bad = _make_docx(
            self.root / "hf_plain_xxx.docx",
            body_xml='<w:p><w:r><w:t>规范中文正文。</w:t></w:r></w:p>',
            header1_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:r><w:t>XXX</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>LLM</w:t></w:r></w:p>'
                "</w:hdr>"
            ),
        )
        r_bad = DG.audit_file(plain_bad, mode="submission", profile="general", custom_rules={"forbid_phrases": ["LLM"]})
        self.assertFalse(r_bad["ok"])
        self.assertTrue(any("XXX" in x for x in r_bad["pollution_hits"]), "非 PAGE 域的纯文本 XXX 占位符绝不能被误跳过")
        self.assertTrue(r_bad["hard_fails"].get("custom_forbidden_phrases"), "纯文本 LLM 不应被当成罗马数字页码跳过")

    def test_in_references_compound_subcats_spaced_appendices_and_custom_docx_styles(self) -> None:
        """参考文献内复合子类（期刊论文/法律法规/司法解释）不提前退出；附录一、问卷 / 附 录 / 自定义 styles.xml 标题准确复位 in_references。"""
        md = self.root / "ref_subcat_and_spaced.md"
        md.write_text(
            "# 论文标题\n\n"
            "附表1显示了2024年的统计结果，详见下文\n\n"
            "## 参考文献\n\n"
            "## 一、期刊论文\n\n"
            '1. 张三：《"引号测试"》，《法学研究》2024年第1期。\n\n'
            "## 二、法律法规\n\n"
            "2. 《中华人民共和国未成年人保护法》。\n\n"
            "附录一、调研问卷\n\n"
            '问卷正文残留 "直引号" 与 TODO。\n\n'
            "参 考 文 献\n\n"
            "3. 李四：《第二参考文献》，2024年。\n\n"
            "附 录\n\n"
            "附录二含 «key:APP23456»。\n",
            encoding="utf-8",
        )
        loaded = DG.load_markdown(md)
        self.assertTrue(any("附表1显示了" in p for p in loaded["body_paras"]), "含逗号的正文句子不应被误判为 post-ref 标题")
        self.assertEqual(len(loaded["ref_paras"]), 5, f"复合子类与条目应留在 ref_paras: {loaded['ref_paras']}")
        self.assertTrue(any("问卷正文残留" in p for p in loaded["body_paras"]))
        self.assertTrue(any("APP23456" in p for p in loaded["body_paras"]))
        res_md = DG.audit_file(md, mode="submission", profile="general")
        self.assertFalse(res_md["ok"])
        self.assertTrue(res_md["hard_fails"]["straight_quotes_body"])
        self.assertTrue(res_md["hard_fails"]["paperpiggy_leak"])
        self.assertTrue(res_md["pollution_hits"])

        # DOCX 中文 Word/WPS 常见自定义样式（styleId="a3" -> name="heading 1" + outlineLvl=0）及 标题 1
        docx_p = _make_docx(
            self.root / "docx_custom_styles.docx",
            body_xml=(
                '<w:p><w:pPr><w:pStyle w:val="a3"/></w:pPr><w:r><w:t>参考文献</w:t></w:r></w:p>'
                '<w:p><w:pPr><w:pStyle w:val="标题 2"/></w:pPr><w:r><w:t>一、司法解释</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>1. 张三：《未成年人司法》，2024年。</w:t></w:r></w:p>'
                '<w:p><w:pPr><w:pStyle w:val="a3"/></w:pPr><w:r><w:t>数据与变量说明</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>附录数据中残留 "直引号" 与 TODO。</w:t></w:r></w:p>'
            ),
            styles_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:style w:type="paragraph" w:styleId="a3"><w:name w:val="heading 1"/>'
                '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
                "</w:styles>"
            ),
        )
        loaded_docx = DG.load_docx(docx_p)
        self.assertEqual(len(loaded_docx["ref_paras"]), 2)
        self.assertEqual(loaded_docx["body_paras"], ['附录数据中残留 "直引号" 与 TODO。'])
        res_docx = DG.audit_file(docx_p, mode="submission", profile="general")
        self.assertFalse(res_docx["ok"])
        self.assertTrue(res_docx["hard_fails"]["straight_quotes_body"])
        self.assertTrue(res_docx["pollution_hits"])

    def test_parse_notes_deduplicates_mc_alternate_content_and_nested_tables(self) -> None:
        """脚注内 mc:AlternateContent（Choice+Fallback）绝不重复抽取；嵌套表格单元格与文本框均准确分离。"""
        src = _make_docx(
            self.root / "fn_mc_nested_tbl.docx",
            body_xml=(
                '<w:p><w:r><w:t>正文引用</w:t></w:r><w:r><w:footnoteReference w:id="1"/></w:r></w:p>'
                '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>外层单元格</w:t></w:r></w:p>'
                '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>内层嵌套单元格 «key:NEST1234»</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
                "</w:tc></w:tr></w:tbl>"
            ),
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
                'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
                'xmlns:v="urn:schemas-microsoft-com:vml">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:t>脚注主干</w:t></w:r>'
                '<w:r><mc:AlternateContent>'
                '<mc:Choice Requires="wps"><w:drawing><wps:txbx><w:txbxContent>'
                '<w:p><w:r><w:t>框内唯一词</w:t></w:r></w:p>'
                '</w:txbxContent></wps:txbx></w:drawing></mc:Choice>'
                '<mc:Fallback><w:pict><v:shape><v:textbox><w:txbxContent>'
                '<w:p><w:r><w:t>框内唯一词</w:t></w:r></w:p>'
                '</w:txbxContent></v:textbox></v:shape></w:pict></mc:Fallback>'
                '</mc:AlternateContent></w:r></w:p></w:footnote></w:footnotes>'
            ),
        )
        loaded = DG.load_docx(src)
        self.assertEqual(loaded["footnotes"][0]["text"], "脚注主干 框内唯一词")
        self.assertEqual(loaded["table_paras"], ["外层单元格", "内层嵌套单元格 «key:NEST1234»"])
        res = DG.audit_file(src, mode="submission", profile="general")
        self.assertFalse(res["ok"])
        self.assertTrue(any("NEST1234" in x for x in res["hard_fails"]["paperpiggy_leak"]))


if __name__ == "__main__":
    unittest.main()
