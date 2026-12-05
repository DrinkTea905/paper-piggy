# -*- coding: utf-8 -*-
"""
第三批交付工具链综合单元测试：
  - src/draft_gate.py（三层学术稿件质量体检门控）
  - src/docx_kit.py + src/templates/*.docx（学术 DOCX 组装、空白官方范本、四层双盲深清、英文坑清理、选择性接受修订、pypdfium2 校验与渲染）
  - src/zotero_fields.py（核对、导出、逐域 diff、注入含 WPS 非负分隔符避撞与 endnote、纯文本脚注转域、注尾标点安全闸、直连 Zotero HTTP execCommand 往返刷新）
"""

from __future__ import annotations

import ast
import hashlib
import http.server
import json
import pathlib
import shutil
import socketserver
import tempfile
import threading
import unittest
import zipfile

from lxml import etree

from src import docx_kit, draft_gate, zotero_fields

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W15_NS = "http://schemas.microsoft.com/office/word/2012/wordml"
W = f"{{{W_NS}}}"
REL_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

SRC_DIR = pathlib.Path(__file__).resolve().parents[1]


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_minimal_zotero_pref_custom_xml(
    *,
    style_id: str = "http://www.zotero.org/styles/china-law-review",
    note_type: int = 1,
    field_type: str = "Field",
    extra_props_xml: str = "",
) -> bytes:
    pref_str = (
        f'<data data-version="3" zotero-version="7.0.10">'
        f'<session id="sess0001"/>'
        f'<style id="{style_id}" hasBibliography="0" bibliographyStyleHasBeenSet="0"/>'
        f'<prefs>'
        f'<pref name="fieldType" value="{field_type}"/>'
        f'<pref name="noteType" value="{note_type}"/>'
        f'</prefs></data>'
    )
    mid = len(pref_str) // 2
    p1 = pref_str[:mid].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    p2 = pref_str[mid:].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        f'{extra_props_xml}'
        f'<property fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="2" name="ZOTERO_PREF_1"><vt:lpwstr>{p1}</vt:lpwstr></property>'
        f'<property fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="3" name="ZOTERO_PREF_2"><vt:lpwstr>{p2}</vt:lpwstr></property>'
        '</Properties>'
    )
    return xml.encode("utf-8")


def _build_custom_docx(
    out_path: pathlib.Path,
    *,
    body_xml: str,
    footnotes_xml: str | None = None,
    endnotes_xml: str | None = None,
    custom_xml: bytes | None = None,
    settings_xml: str | None = None,
    core_xml: str | None = None,
    app_xml: str | None = None,
    comments_xml: str | None = None,
    people_xml: str | None = None,
    extra_parts: dict[str, bytes] | None = None,
    extra_doc_rels: str = "",
) -> pathlib.Path:
    """构造任意测试场景所需的真实合法 OOXML .docx 包。"""
    ns = (
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    )
    sect = (
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1800" w:bottom="1440" w:left="1800" w:header="851" w:footer="992" w:gutter="0"/>'
        '<w:docGrid w:type="lines" w:linePitch="312"/></w:sectPr>'
    )
    doc_bytes = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document {ns}><w:body>{body_xml}{sect}</w:body></w:document>'
    ).encode("utf-8")

    if footnotes_xml is None:
        footnotes_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:footnotes {ns}>'
            f'<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
            f'<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
            f'</w:footnotes>'
        )
    if settings_xml is None:
        settings_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:settings {ns}><w:footnotePr><w:footnote w:id="-1"/><w:footnote w:id="-2"/></w:footnotePr></w:settings>'
        )
    if core_xml is None:
        core_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test</dc:title></cp:coreProperties>'
        )
    if app_xml is None:
        app_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
            '<Application>Microsoft Office Word</Application></Properties>'
        )

    ct_overrides = [
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>',
        '<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>',
        '<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
    ]
    root_rels = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>',
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>',
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>',
    ]
    doc_rels = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>',
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>',
    ]
    if endnotes_xml is not None:
        ct_overrides.append('<Override PartName="/word/endnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"/>')
        doc_rels.append('<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" Target="endnotes.xml"/>')
    if custom_xml is not None:
        ct_overrides.append('<Override PartName="/docProps/custom.xml" ContentType="application/vnd.openxmlformats-officedocument.custom-properties+xml"/>')
        root_rels.append('<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/custom-properties" Target="docProps/custom.xml"/>')
    if extra_doc_rels:
        doc_rels.append(extra_doc_rels)

    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        + "".join(ct_overrides) + "</Types>"
    ).encode("utf-8")

    r_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(root_rels) + "</Relationships>"
    ).encode("utf-8")

    d_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(doc_rels) + "</Relationships>"
    ).encode("utf-8")

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct_xml)
        z.writestr("_rels/.rels", r_rels_xml)
        z.writestr("word/document.xml", doc_bytes)
        z.writestr("word/styles.xml", docx_kit._blank_styles_xml(include_endnote=(endnotes_xml is not None)))
        z.writestr("word/settings.xml", settings_xml.encode("utf-8"))
        z.writestr("word/footnotes.xml", footnotes_xml.encode("utf-8"))
        if endnotes_xml is not None:
            z.writestr("word/endnotes.xml", endnotes_xml.encode("utf-8"))
        z.writestr("word/_rels/document.xml.rels", d_rels_xml)
        z.writestr("docProps/core.xml", core_xml.encode("utf-8"))
        z.writestr("docProps/app.xml", app_xml.encode("utf-8"))
        if custom_xml is not None:
            z.writestr("docProps/custom.xml", custom_xml)
        if comments_xml is not None:
            z.writestr("word/comments.xml", comments_xml.encode("utf-8"))
        if people_xml is not None:
            z.writestr("word/people.xml", people_xml.encode("utf-8"))
        if extra_parts:
            for k, v in extra_parts.items():
                z.writestr(k, v)
    return out_path


def _zotero_field_xml(cid: str, key: str, display: str, note_index: int = 0, lib: str = "99") -> str:
    payload = {
        "citationID": cid,
        "properties": {"formattedCitation": display, "plainCitation": display, "noteIndex": note_index},
        "citationItems": [
            {"id": 1, "uris": [f"http://zotero.org/users/{lib}/items/{key}"], "itemData": {"id": 1, "type": "article-journal", "title": f"Title {key}"}}
        ],
        "schema": zotero_fields.CSL_SCHEMA,
    }
    code = " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(payload, ensure_ascii=False) + " "
    code_esc = code.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    disp_esc = display.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve">{code_esc}</w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        f'<w:r><w:t xml:space="preserve">{disp_esc}</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


def _create_minimal_pdf_with_text(pdf_path: pathlib.Path, lines: list[str]) -> pathlib.Path:
    """不依赖第三方库，生成标准 PDF 1.4 字节流（内置 Helvetica 文本），供 pypdfium2 提取文本与渲染 PNG。"""
    def _pdf_esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    stream_cmds = ["BT", "/F1 11 Tf", "50 760 Td", "16 TL"]
    for idx, line in enumerate(lines):
        if idx == 0:
            stream_cmds.append(f"({_pdf_esc(line)}) Tj")
        else:
            stream_cmds.append(f"T* ({_pdf_esc(line)}) Tj")
    stream_cmds.append("ET")
    content_bytes = ("\n".join(stream_cmds) + "\n").encode("latin-1")

    objs: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(content_bytes)} >>\nstream\n".encode("ascii") + content_bytes + b"endstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    pdf_path.write_bytes(bytes(out))
    return pdf_path


# ======================================================================
# 1. draft_gate.py 单元测试
# ======================================================================

class TestDraftGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_docx_revisions_and_zotero_field_masking(self) -> None:
        """DOCX 内存中只读接受修订 + 屏蔽 Zotero 域代码 JSON 引号 + 不误伤显著性星号与中性法学词。"""
        zf = _zotero_field_xml("cid00001", "ABCD1234", "（参见规范文献）", note_index=0)
        body = (
            '<w:p>'
            '<w:r><w:t>人民法院依法推进待核准机制的制度完善，回归系数为 0.100*** 与 0.045**，对照组为 0.031**。</w:t></w:r>'
            # 被删除修订里的 TODO、直引号与内部 key 在内存中接受修订后不应误报！
            '<w:del w:id="1" w:author="Editor" w:date="2026-08-01T00:00:00Z">'
            '<w:r><w:delText>TODO "deleted" «key:DEL99999»</w:delText></w:r>'
            '</w:del>'
            '<w:ins w:id="2" w:author="Editor" w:date="2026-08-02T00:00:00Z">'
            '<w:r><w:t>既有研究亦有论述，并参考[美]与[J]体例及한국어原文术语。</w:t></w:r>'
            '</w:ins>'
            f'{zf}'
            '</w:p>'
            # 英文摘要段：包含英文撇号与直引号，不应触发中文正文误报
            '<w:p><w:r><w:t>Abstract: This article examines children\'s procedural safeguards and "due process" norms.</w:t></w:r></w:p>'
            # 日文含假名段：直角引号「」应自动豁免
            '<w:p><w:r><w:t>日本実務では「少年審判」の手続が重視される。</w:t></w:r></w:p>'
        )
        p = _build_custom_docx(self.root / "clean_rev.docx", body_xml=body)
        sha_before = _sha256(p)

        res = draft_gate.audit_file(p, mode="submission", profile="general")
        self.assertEqual(_sha256(p), sha_before, "audit_file 绝不能改动原文件")
        self.assertTrue(res["ok"], f"期望全绿，实际失败: {res['hard_fails']} / {res['pollution_hits']}")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["metrics"]["body_paras_en"], 1)

    def test_universal_redlines_and_draft_vs_submission(self) -> None:
        """通用红线拦截 PaperPiggy 泄露与 MD 残留；占位词在 draft 仅告警、submission 硬拦截。"""
        md_safe = self.root / "safe_brackets.md"
        md_safe.write_text(
            "# 合法标记验证\n\n"
            "本段包含待核准追诉条款与合法文献标记[美][J][M][^1]，不应误报任何污染。\n\n"
            "[^1]: 正常脚注内容。\n",
            encoding="utf-8",
        )
        res_safe = draft_gate.audit_file(md_safe, mode="submission", profile="general")
        self.assertTrue(res_safe["ok"], res_safe["pollution_hits"])
        self.assertEqual(res_safe["pollution_total"], 0)

        md_polluted = self.root / "polluted.md"
        md_polluted.write_text(
            "# 论文标题\n\n"
            "这是正文内容，仍留有 TODO 与【表位1】和[补法条原文][^1]。\n\n"
            "[^1]: 正常脚注内容。\n",
            encoding="utf-8",
        )
        res_draft = draft_gate.audit_file(md_polluted, mode="draft", profile="general")
        self.assertEqual(res_draft["exit_code"], 0)
        joined_pol = "\n".join(res_draft["pollution_hits"])
        for expected_tok in ("TODO", "【表位1】", "[补法条原文]"):
            self.assertIn(expected_tok, joined_pol)

        res_sub = draft_gate.audit_file(md_polluted, mode="submission", profile="general")
        self.assertEqual(res_sub["exit_code"], 1)
        self.assertFalse(res_sub["ok"])

        # PaperPiggy 泄露 + 脚注碰撞分隔符 + DOCX 残留 MD 符号
        bad_docx = _build_custom_docx(
            self.root / "bad_redline.docx",
            body_xml=(
                '<w:p><w:r><w:t>这里泄露了 «key:ABCD1234» 和 http://127.0.0.1:8770/jump 还有 **残留粗体** 和 `code`。</w:t></w:r>'
                '<w:r><w:footnoteReference w:id="30"/></w:r></w:p>'
            ),
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:type="separator" w:id="30"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="30"><w:p><w:r><w:t>撞号脚注</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="99"><w:p><w:r><w:t>孤儿脚注</w:t></w:r></w:p></w:footnote>'
                '</w:footnotes>'
            ),
        )
        res_bad = draft_gate.audit_file(bad_docx, mode="draft", profile="general")
        self.assertEqual(res_bad["exit_code"], 1)
        self.assertTrue(res_bad["hard_fails"]["paperpiggy_leak"])
        self.assertTrue(res_bad["hard_fails"]["docx_markdown_leak"])
        self.assertGreaterEqual(len(res_bad["hard_fails"]["footnote_integrity"]), 2)

    def test_discipline_profiles_and_custom_rules(self) -> None:
        """验证 general / cn-law / cn-law-strict / en-journal 与 custom_rules 分层隔离。"""
        # 含中文法学体例偏好项：标点后注码、破折号、中西文空格、重复引注词、参见
        cn_docx = _build_custom_docx(
            self.root / "cn_style.docx",
            body_xml=(
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>一、短题</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>这一机制在 2025 年形成——具体包含三项维度以及十日审查期。</w:t></w:r>'
                '<w:r><w:footnoteReference w:id="1"/></w:r></w:p>'
            ),
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:t>参见前引张三文，第12页。</w:t></w:r></w:p></w:footnote>'
                '</w:footnotes>'
            ),
        )
        r_gen = draft_gate.audit_file(cn_docx, profile="general")
        self.assertEqual(r_gen["exit_code"], 0)

        r_law = draft_gate.audit_file(cn_docx, profile="cn-law")
        self.assertEqual(r_law["exit_code"], 0, "cn-law 只作提醒与报数，不应硬拦截")
        self.assertIn("note_after_punct", r_law["advisories"])
        self.assertIn("repeat_cite", r_law["advisories"])
        self.assertGreaterEqual(r_law["metrics"]["cn_num_verifiable_external"], 1)

        r_strict = draft_gate.audit_file(cn_docx, profile="cn-law-strict")
        self.assertEqual(r_strict["exit_code"], 1)
        for key in ("note_after_punct", "repeat_cite", "footnote_canjian", "cjk_ascii_space", "body_em_dash"):
            self.assertTrue(r_strict["hard_fails"][key], f"cn-law-strict 应硬拦截 {key}")

        # 用户自定义 JSON 规则
        rules_json = self.root / "rules.json"
        rules_json.write_text(
            json.dumps({
                "forbid_phrases": ["特定禁词", "允许豁免词"],
                "allow_phrases": ["允许豁免词"],
                "note_before_punct": True,
                "forbid_dash": True,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        custom_md = self.root / "custom.md"
        custom_md.write_text("本段包含特定禁词与允许豁免词——以及标点后注。[^1]\n\n[^1]: 测试注。\n", encoding="utf-8")
        r_custom = draft_gate.audit_file(custom_md, profile="general", custom_rules=rules_json)
        self.assertEqual(r_custom["exit_code"], 1)
        self.assertEqual(len(r_custom["hard_fails"]["custom_forbidden_phrases"]), 1)
        self.assertTrue(r_custom["hard_fails"]["note_after_punct"])
        self.assertTrue(r_custom["hard_fails"]["body_em_dash"])

        # en-journal 档案检查直弯引号混用与残留中文标点；规范英文弯引号须全绿放行
        en_md = self.root / "en_paper.md"
        en_md.write_text(
            'This study examines "straight quotes" alongside “curly quotes” and stray Chinese comma，in prose.\n',
            encoding="utf-8",
        )
        r_en = draft_gate.audit_file(en_md, profile="en-journal")
        self.assertEqual(r_en["exit_code"], 1)
        self.assertTrue(r_en["hard_fails"]["en_mixed_quote_style"])
        self.assertTrue(r_en["hard_fails"]["en_stray_cn_punct"])

        en_clean = self.root / "en_clean.md"
        en_clean.write_text(
            "This article examines children\u2019s rights and \u201cdue process\u201d norms across jurisdictions.\n",
            encoding="utf-8",
        )
        r_en_ok = draft_gate.audit_file(en_clean, profile="en-journal")
        self.assertTrue(r_en_ok["ok"], r_en_ok["hard_fails"])

        # CLI JSON 模式
        rc = draft_gate.main([str(en_md), "--profile", "en-journal", "--json"])
        self.assertEqual(rc, 1)


# ======================================================================
# 2. docx_kit.py 与 3 套脱敏空白官方模板单元测试
# ======================================================================

class TestDocxKitAndTemplates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_official_blank_templates_clean_and_inspectable(self) -> None:
        """验证 src/templates 下 3 套空白官方范本存在、结构规范且完全脱敏。"""
        for tpl in (
            docx_kit.DEFAULT_CN_LAW_FOOTNOTE_TPL,
            docx_kit.DEFAULT_CN_ENDNOTE_TPL,
            docx_kit.DEFAULT_REVIEW_RESPONSE_TPL,
        ):
            self.assertTrue(tpl.is_file(), f"缺少官方范本: {tpl}")
            info = docx_kit.inspect_template(tpl)
            self.assertIn("normal", info["name_to_id"])
            self.assertIn("heading 1", info["name_to_id"])
            self.assertFalse(info["footnotes"]["has_non_negative_separator"])
            self.assertEqual(info["footnotes"]["count"], 0)
            self.assertFalse(info["zotero"]["has_pref"])
            # 扫描包内无个人/私密路径痕迹
            with zipfile.ZipFile(tpl, "r") as z:
                blob = " ".join(z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith(".xml"))
            for forbidden in ("python-docx", "KSOTemplateDocerSaveRecord", "D:\\PaperPiggy"):
                self.assertNotIn(forbidden, blob)

        en_info = docx_kit.inspect_template(docx_kit.DEFAULT_CN_ENDNOTE_TPL)
        self.assertTrue(en_info["endnotes"]["present"])
        self.assertIn("bibliography", en_info["name_to_id"])

    def test_assemble_markdown_collision_proof_and_diagnostics(self) -> None:
        """分章拼接、语义脚注防碰撞重编（[^2]→[^1], [^1]→[^2]）及缺失/孤儿/冲突检测。"""
        c1 = self.root / "ch1.md"
        c2 = self.root / "ch2.md"
        c1.write_text(
            "## 一、引言\n\n第一句引用[^2]，第二句引用[^1]，第三句引用[^sem_a]。\n\n"
            "[^1]: 原本编号为一的注。\n"
            "[^2]: 原本编号为二的注。\n"
            "[^sem_a]: 语义标签注，\n    带缩进续行。\n"
            "[^orphan_1]: 未被正文引用的孤儿注。\n",
            encoding="utf-8",
        )
        c2.write_text(
            "## 二、分析\n\n第四句引用[^sem_b]与缺失注[^missing_x]。\n\n"
            "[^sem_b]: 第二章脚注。\n"
            "[^sem_a]: 重名但内容不同的冲突定义。\n",
            encoding="utf-8",
        )
        out_md = self.root / "merged.md"
        res = docx_kit.assemble_markdown([c1, c2], output_path=out_md)
        self.assertFalse(res["ok"])
        self.assertEqual(res["label_mapping"], {"2": "1", "1": "2", "sem_a": "3", "sem_b": "4", "missing_x": "5"})
        self.assertEqual(res["missing_definitions"], ["missing_x"])
        self.assertEqual(res["orphan_definitions"], ["orphan_1"])
        self.assertEqual(len(res["duplicate_conflicts"]), 1)
        self.assertGreater(res["body_cjk_chars"], 20)

        merged_text = out_md.read_text(encoding="utf-8")
        self.assertIn("第一句引用[^1]，第二句引用[^2]，第三句引用[^3]。", merged_text)
        self.assertIn("[^1]: 原本编号为二的注。", merged_text)
        self.assertIn("[^2]: 原本编号为一的注。", merged_text)

    def test_build_manuscript_docx_three_line_table_and_dynamic_styles(self) -> None:
        """构建完整学术 DOCX（三线表、空表头安全、脚注/尾注、自定义 styleId 动态映射、通过 draft_gate）。"""
        md_file = self.root / "paper.md"
        md_file.write_text(
            "# 规范分析方法与实证检验\n\n"
            "## 一、问题的提出\n\n"
            "本文结合**规范法学**与*empirical study*方法探讨制度运行[^n1]，并检验系数 0.045** 与 0.100*** 以及 0.021*、0.019*，保留上标^2^与行内代码 `sample_code`。\n\n"
            "### （一）对照表分析\n\n"
            "|  | 维度一 | 维度二 | 维度三 |\n"
            "| --- | --- | --- | --- |\n"
            "| 方案甲 | 有效 | 稳定 | 0.045** |\n"
            "| 方案乙 | 可行 | 均衡 | 0.100*** |\n\n"
            "- 无序要点一[^n2]\n"
            "1. 有序要点一\n"
            "> 块引用示例内容。\n\n"
            "[^n1]: 第一条规范脚注内容。\n"
            "[^n2]: 第二条规范脚注内容。\n",
            encoding="utf-8",
        )
        out_fn = self.root / "manuscript_fn.docx"
        res_fn = docx_kit.build_manuscript_docx(
            md_file,
            out_fn,
            abstract="这是规范摘要文本。",
            keywords="方法论；实证研究",
            note_mode="footnote",
            run_gate=True,
        )
        self.assertTrue(res_fn["ok"], res_fn["verification"])
        self.assertEqual(res_fn["table_count"], 1)
        self.assertEqual(res_fn["note_count"], 2)
        self.assertTrue(res_fn["gate_report"]["ok"], res_fn["gate_report"]["hard_fails"])

        # 检查三线表结构与空表头无 **** 残留
        with zipfile.ZipFile(out_fn, "r") as z:
            doc_xml = z.read("word/document.xml").decode("utf-8")
            self.assertIn('w:top w:val="single" w:sz="12"', doc_xml)
            self.assertIn('w:bottom w:val="single" w:sz="12"', doc_xml)
            self.assertIn('w:insideV w:val="none"', doc_xml)
            self.assertIn('w:bottom w:val="single" w:sz="6"', doc_xml)
            self.assertIn("<w:tblHeader/>", doc_xml)
            self.assertNotIn("****", doc_xml)

        # 测试尾注模式 + 自定义任意 styleId 模板（动态映射 styleName -> styleId）
        custom_tpl = self.root / "custom_tpl.docx"
        shutil.copyfile(docx_kit.DEFAULT_CN_ENDNOTE_TPL, custom_tpl)
        with zipfile.ZipFile(custom_tpl, "r") as zin:
            parts = {n: zin.read(n) for n in zin.namelist()}
        s_txt = parts["word/styles.xml"].decode("utf-8").replace('w:styleId="Heading1"', 'w:styleId="CustomAlphaH1"')
        parts["word/styles.xml"] = s_txt.encode("utf-8")
        with zipfile.ZipFile(custom_tpl, "w", zipfile.ZIP_DEFLATED) as zout:
            for k, v in parts.items():
                zout.writestr(k, v)

        out_en = self.root / "manuscript_en.docx"
        res_en = docx_kit.build_manuscript_docx(md_file, out_en, template_docx=custom_tpl, note_mode="endnote")
        self.assertTrue(res_en["ok"])
        with zipfile.ZipFile(out_en, "r") as z:
            self.assertIn('w:pStyle w:val="CustomAlphaH1"', z.read("word/document.xml").decode("utf-8"))
            self.assertIn("word/endnotes.xml", z.namelist())

    def test_anonymize_docx_four_layers_and_preserve_zotero(self) -> None:
        """四层双盲深清：清 core/app/WPS指纹/修订人/people/孤儿媒体，同时严格保留 ZOTERO_PREF 与日期和活域。"""
        zf = _zotero_field_xml("cidZ001", "ZKEY1111", "张三：《论文》，2025年。")
        extra_custom = (
            '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="KSOTemplateDocerSaveRecord"><vt:lpwstr>eyJoZGlkIjoiMTIzIn0=</vt:lpwstr></property>'
            '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="3" name="ICV"><vt:lpwstr>WPS_FP_999</vt:lpwstr></property>'
        )
        custom_bytes = _make_minimal_zotero_pref_custom_xml(extra_props_xml=extra_custom)
        body = (
            '<w:p>'
            '<w:ins w:id="1" w:author="Alice Researcher" w:date="2026-08-25T10:00:00Z">'
            '<w:r><w:t>修订正文</w:t></w:r></w:ins>'
            f'{zf}'
            '<w:r><w:drawing><a:blip xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" r:embed="rId10"/></w:drawing></w:r>'
            '</w:p>'
        )
        src = _build_custom_docx(
            self.root / "with_identity.docx",
            body_xml=body,
            custom_xml=custom_bytes,
            core_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:creator>Alice Researcher</dc:creator>'
                '<cp:lastModifiedBy>Alice Researcher</cp:lastModifiedBy>'
                '<dc:description>generated by python-docx</dc:description>'
                '</cp:coreProperties>'
            ),
            app_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                '<Application>python-docx</Application><Company>Example School</Company><Manager>Dean</Manager>'
                '</Properties>'
            ),
            comments_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:comment w:id="0" w:author="Alice Researcher" w:initials="AR" w:date="2026-08-25T11:00:00Z">'
                '<w:p><w:r><w:t>批注内容</w:t></w:r></w:p></w:comment></w:comments>'
            ),
            people_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w15:people xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml">'
                '<w15:person w15:author="Alice Researcher">'
                '<w15:presenceInfo w15:providerId="AD" w15:userId="alice@example.edu"/>'
                '</w15:person></w15:people>'
            ),
            extra_doc_rels=(
                '<Relationship Id="rId10" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/kept.png"/>'
                '<Relationship Id="rId11" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/orphan.png"/>'
            ),
            extra_parts={"word/media/kept.png": b"\x89PNGkept", "word/media/orphan.png": b"\x89PNGorphan"},
        )
        dst = self.root / "blinded.docx"
        res = docx_kit.anonymize_docx(
            src,
            dst,
            author_alias="作者",
            extra_sensitive_terms=["Alice Researcher", "Example School", "alice@example.edu"],
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["leak_hits"], [])
        self.assertEqual(res["zotero_prefs_preserved"], 2)
        self.assertEqual(res["zotero_fields_preserved"], 1)
        self.assertIn("KSOTemplateDocerSaveRecord", res["custom_removed"])
        self.assertIn("ICV", res["custom_removed"])
        self.assertEqual(res["orphan_media_removed"], ["word/media/orphan.png"])

        with zipfile.ZipFile(dst, "r") as z:
            self.assertIn("word/media/kept.png", z.namelist())
            self.assertNotIn("word/media/orphan.png", z.namelist())
            # 校验 custom.xml 的 pid 从 2 起连续重排
            croot = etree.fromstring(z.read("docProps/custom.xml"))
            self.assertEqual([e.get("pid") for e in list(croot)], ["2", "3"])
            # 校验修订 author 归一为“作者”且 date 原样保留
            droot = etree.fromstring(z.read("word/document.xml"))
            ins = droot.find(f".//{W}ins")
            self.assertEqual(ins.get(f"{W}author"), "作者")
            self.assertEqual(ins.get(f"{W}date"), "2026-08-25T10:00:00Z")

    def test_clean_en_word_traps_and_selective_revisions(self) -> None:
        """测试英文稿四坑清理与纯 XML 选择性接受修订（含段落合并与失效脚注清理）。"""
        zf = _zotero_field_xml("cidEN01", "ENKEY001", "(O'Connor, 2024)")
        en_src = _build_custom_docx(
            self.root / "en_traps.docx",
            body_xml=(
                '<w:p><w:pPr><w:ind w:firstLine="0" w:firstLineChars="200"/></w:pPr>'
                '<w:r><w:rPr><w:rFonts w:ascii="Times New Roman" w:hint="eastAsia"/></w:rPr>'
                '<w:t>The author\'s study shows students\' rights don\'t fade.</w:t></w:r>'
                f'{zf}</w:p>'
            ),
        )
        en_dst = self.root / "en_clean.docx"
        r_en = docx_kit.clean_en_word_traps(en_src, en_dst)
        self.assertTrue(r_en["ok"])
        self.assertEqual(r_en["doc_grids_removed"], 1)
        self.assertGreaterEqual(r_en["east_asia_hints_fixed"], 1)
        self.assertEqual(r_en["first_line_chars_cleared"], 1)
        self.assertEqual(r_en["apostrophes_unified"], 3)
        with zipfile.ZipFile(en_dst, "r") as z:
            doc_str = z.read("word/document.xml").decode("utf-8")
            self.assertNotIn("<w:docGrid", doc_str)
            self.assertIn("author\u2019s study shows students\u2019 rights don\u2019t fade.", doc_str)
            # Zotero 域内原文不受影响
            self.assertIn("(O'Connor, 2024)", doc_str)

        # 选择性接受修订：保留插入，接受删除与格式修订、合并删除段标、清除失效脚注 id=2
        rev_src = _build_custom_docx(
            self.root / "rev_sel.docx",
            body_xml=(
                '<w:p>'
                '<w:pPr><w:rPr><w:del w:id="10" w:author="A" w:date="2026-08-01T00:00:00Z"/></w:rPr></w:pPr>'
                '<w:r><w:rPr><w:rPrChange w:id="11" w:author="A"><w:rPr/></w:rPrChange></w:rPr><w:t>前半句</w:t></w:r>'
                '<w:del w:id="12" w:author="A"><w:r><w:delText>旧词</w:delText></w:r>'
                '<w:r><w:footnoteReference w:id="2"/></w:r></w:del>'
                '<w:r><w:footnoteReference w:id="1"/></w:r>'
                '</w:p>'
                '<w:p><w:ins w:id="13" w:author="A"><w:r><w:t>后半句新增</w:t></w:r></w:ins></w:p>'
            ),
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:t>有效脚注一</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="2"><w:p><w:r><w:t>随删除失效的脚注二</w:t></w:r></w:p></w:footnote>'
                '</w:footnotes>'
            ),
        )
        rev_keep = self.root / "rev_keep_ins.docx"
        r_keep = docx_kit.accept_revisions_selective(rev_src, rev_keep, keep_insertions=True)
        self.assertTrue(r_keep["ok"])
        self.assertEqual(r_keep["para_merges"], 1)
        self.assertEqual(r_keep["format_changes_removed"], 1)
        self.assertEqual(r_keep["insertions_kept"], 1)
        self.assertEqual(r_keep["orphan_notes_removed"], 1)
        with zipfile.ZipFile(rev_keep, "r") as z:
            droot = etree.fromstring(z.read("word/document.xml"))
            self.assertEqual(len(droot.findall(f".//{W}p")), 1, "段落标记删除应将两段合并为一段")
            self.assertEqual(len(droot.findall(f".//{W}del")), 0)
            self.assertEqual(len(droot.findall(f".//{W}ins")), 1)
            froot = etree.fromstring(z.read("word/footnotes.xml"))
            live_ids = [el.get(f"{W}id") for el in froot.findall(f"{W}footnote") if not el.get(f"{W}type")]
            self.assertEqual(live_ids, ["1"])

        rev_all = self.root / "rev_accept_all.docx"
        r_all = docx_kit.accept_revisions_selective(rev_src, rev_all, keep_insertions=False)
        self.assertEqual(r_all["insertions_unwrapped"], 1)
        with zipfile.ZipFile(rev_all, "r") as z:
            droot = etree.fromstring(z.read("word/document.xml"))
            self.assertEqual(len(droot.findall(f".//{W}ins")), 0)

    def test_pypdfium2_verify_footnotes_and_render_pages(self) -> None:
        """验证 pypdfium2 脚注回读校验与 PDF 页面转 PNG 渲染（零 PyMuPDF 依赖）。"""
        src_docx = _build_custom_docx(
            self.root / "pdf_check.docx",
            body_xml=(
                '<w:p><w:r><w:t>Body text</w:t></w:r>'
                '<w:r><w:footnoteReference w:id="1"/></w:r>'
                '<w:r><w:footnoteReference w:id="2"/></w:r></w:p>'
            ),
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:t>Smith &amp; Lee, Legal Methods, 2024, p. 12.</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="2"><w:p><w:r><w:t>Brown, Comparative Justice, 2025, p. 88.</w:t></w:r></w:p></w:footnote>'
                '</w:footnotes>'
            ),
        )
        pdf_file = _create_minimal_pdf_with_text(
            self.root / "sample.pdf",
            [
                "Body text",
                "1 Smith & Lee, Legal Methods, 2024, p. 12.",
                "2 Brown, Comparative Justice, 2025, p. 88.",
            ],
        )
        ver = docx_kit.verify_pdf_footnotes(src_docx, pdf_file)
        self.assertTrue(ver["ok"], ver)
        self.assertEqual(ver["total_footnotes"], 2)
        self.assertEqual(ver["matched"], 2)

        pngs = docx_kit.render_pdf_pages(pdf_file, self.root / "png_out", pages=[1], dpi=96)
        self.assertEqual(len(pngs), 1)
        png_path = pathlib.Path(pngs[0])
        self.assertTrue(png_path.is_file())
        self.assertEqual(png_path.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


# ======================================================================
# 3. zotero_fields.py 单元测试（含 Mock Zotero HTTP execCommand 全链路刷新）
# ======================================================================

class _MockZoteroState:
    """支持本地只读 API + Zotero HTTPIntegrationClient (execCommand/respond) 双趟刷新协议的模拟服务端状态。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sessions: dict[str, dict] = {}
        self.active_doc_id: str | None = None
        self.observed_doc_datas: list[str] = []
        self.observed_output_formats: list[str] = []
        self.respond_after_complete: int = 0
        self.items: dict[str, dict] = {
            "KEYA1111": {
                "data": {"title": "Juvenile Diversion Study"},
                "csljson": [{"id": 1, "type": "article-journal", "title": "Juvenile Diversion Study", "author": [{"family": "Smith", "given": "Alex"}]}],
                "library": {"id": 42},
            },
            "KEYB2222": {
                "data": {"title": "Procedural Justice Review"},
                "csljson": [{"id": 2, "type": "book", "title": "Procedural Justice Review", "author": [{"family": "Lee", "given": "M."}]}],
                "library": {"id": 42},
            },
        }


def _start_mock_zotero_server(state: _MockZoteroState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _send_json(self, code: int, payload):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path.startswith("/api/users/0/items/top"):
                self._send_json(200, [{"library": {"id": 42}}])
                return
            if self.path.startswith("/api/users/0/items/"):
                key = self.path.split("/api/users/0/items/", 1)[1].split("?", 1)[0]
                if key in state.items:
                    self._send_json(200, state.items[key])
                    return
                self._send_json(404, {"error": "not found"})
                return
            self._send_json(404, {"error": "unknown"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"null"
            body = json.loads(raw.decode("utf-8"))

            if self.path == "/connector/document/execCommand":
                doc_id = body["docId"]
                with state.lock:
                    state.active_doc_id = doc_id
                    state.sessions[doc_id] = {
                        "stage": "ask_active_doc",
                        "output_format": "html",
                        "fields": [],
                        "queue": [],
                    }
                self._send_json(200, {"command": "Application.getActiveDocument", "arguments": []})
                return

            if self.path == "/connector/document/respond":
                with state.lock:
                    doc_id = state.active_doc_id
                    if not doc_id or doc_id not in state.sessions:
                        state.respond_after_complete += 1
                        self._send_json(400, {"error": "no active tx"})
                        return
                    tx = state.sessions[doc_id]
                    stage = tx["stage"]

                    if stage == "ask_active_doc":
                        tx["output_format"] = body["outputFormat"]
                        state.observed_output_formats.append(tx["output_format"])
                        tx["stage"] = "ask_doc_data"
                        self._send_json(200, {"command": "Document.getDocumentData", "arguments": [doc_id]})
                        return

                    if stage == "ask_doc_data":
                        state.observed_doc_datas.append(str(body))
                        tx["stage"] = "ask_fields"
                        self._send_json(200, {"command": "Document.getFields", "arguments": [doc_id, "Http"]})
                        return

                    if stage == "ask_fields":
                        tx["fields"] = body
                        cmds = []
                        fmt = tx["output_format"]
                        for f in body:
                            fid = f["id"]
                            csl = zotero_fields._parse_csl_json_from_code(f["code"]) or {}
                            uris = [ci["uris"][0] for ci in (csl.get("citationItems") or []) if ci.get("uris")]
                            key = uris[0].rsplit("/", 1)[-1] if uris else "UNKNOWN"
                            if fmt == "rtf":
                                csl.setdefault("properties", {})["formattedCitation"] = r"Smith, {\i Italic Journal}, {\b Vol. 3}, p. 12."
                                csl["properties"]["plainCitation"] = f"Smith, Italic Journal, Vol. 3, p. 12. [{key}]"
                                new_code = "ITEM CSL_CITATION " + json.dumps(csl, ensure_ascii=False)
                                cmds.append({"command": "Field.setCode", "arguments": [doc_id, fid, new_code]})
                                cmds.append({"command": "Field.setText", "arguments": [doc_id, fid, r"Smith, {\i Italic Journal}, {\b Vol. 3}, p. 12.", True]})
                            else:
                                html_out = f"Smith, <i>Italic Journal</i>, <b>Vol. 3</b>, p. 12. [{key}]"
                                csl.setdefault("properties", {})["formattedCitation"] = html_out
                                csl["properties"]["plainCitation"] = f"Smith, Italic Journal, Vol. 3, p. 12. [{key}]"
                                new_code = "ITEM CSL_CITATION " + json.dumps(csl, ensure_ascii=False)
                                cmds.append({"command": "Field.setCode", "arguments": [doc_id, fid, new_code]})
                                cmds.append({"command": "Field.setText", "arguments": [doc_id, fid, html_out, True]})
                        cmds.append({"command": "Document.setDocumentData", "arguments": [doc_id, state.observed_doc_datas[-1]]})
                        cmds.append({"command": "Document.activate", "arguments": [doc_id]})
                        cmds.append({"command": "Document.complete", "arguments": [doc_id]})
                        tx["queue"] = cmds
                        tx["stage"] = "drain"

                    if tx["stage"] == "drain":
                        nxt = tx["queue"].pop(0)
                        if nxt["command"] == "Document.complete":
                            state.active_doc_id = None
                        self._send_json(200, nxt)
                        return

            self._send_json(404, {"error": "unknown post"})

    class _ReusableTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = _ReusableTCPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class TestZoteroFields(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_diff_fields_multiple_fields_same_paragraph_no_false_positive(self) -> None:
        """回归验证：同段含多个 Zotero 域时，严格按单域 citationID 比对，绝不误报指向变更。"""
        before = _build_custom_docx(
            self.root / "before.docx",
            body_xml=(
                "<w:p><w:r><w:t>同一段落含两个域：</w:t></w:r>"
                + _zotero_field_xml("cidA", "AAAA1111", "(Alpha, 2020)")
                + "<w:r><w:t>以及</w:t></w:r>"
                + _zotero_field_xml("cidB", "BBBB2222", "(Beta, 2021)")
                + "</w:p>"
            ),
            custom_xml=_make_minimal_zotero_pref_custom_xml(),
        )
        # 仅 cidB 文字微调，同段新增 cidC，cidA 完全不变
        after_ok = _build_custom_docx(
            self.root / "after_ok.docx",
            body_xml=(
                "<w:p><w:r><w:t>同一段落含三个域：</w:t></w:r>"
                + _zotero_field_xml("cidA", "AAAA1111", "(Alpha, 2020)")
                + "<w:r><w:t>以及</w:t></w:r>"
                + _zotero_field_xml("cidB", "BBBB2222", "(Beta, 2021, p. 5)")
                + _zotero_field_xml("cidC", "CCCC3333", "(Gamma, 2024)")
                + "</w:p>"
            ),
            custom_xml=_make_minimal_zotero_pref_custom_xml(),
        )
        d_ok = zotero_fields.diff_fields(before, after_ok)
        self.assertTrue(d_ok["ok"], d_ok)
        self.assertEqual(d_ok["summary"], {"added": 1, "removed": 0, "target_changed": 0, "text_changed": 1, "unchanged": 1})

        # 若 cidA 指向 key 被篡改，必须阻断交付 ok=False
        after_rekey = _build_custom_docx(
            self.root / "after_rekey.docx",
            body_xml=(
                "<w:p>"
                + _zotero_field_xml("cidA", "ZZZZ9999", "(Alpha, 2020)")
                + _zotero_field_xml("cidB", "BBBB2222", "(Beta, 2021)")
                + "</w:p>"
            ),
            custom_xml=_make_minimal_zotero_pref_custom_xml(),
        )
        d_bad = zotero_fields.diff_fields(before, after_rekey)
        self.assertFalse(d_bad["ok"])
        self.assertEqual(len(d_bad["target_changed"]), 1)

    def test_insert_fields_wps_separator_migration_endnote_and_direct_http_refresh(self) -> None:
        """全链路验证：WPS 非负分隔符(30/31)避撞迁移 + footnote/inline/endnote 注入 + Mock Zotero HTTP 直连刷新往返。"""
        state = _MockZoteroState()
        srv, api_url = _start_mock_zotero_server(state)
        try:
            # 构造带有 WPS 典型非负分隔符 ID=30/31 的源文档
            src = _build_custom_docx(
                self.root / "wps_src.docx",
                body_xml=(
                    "<w:p><w:r><w:t>第一句需要页下脚注锚点。</w:t></w:r></w:p>"
                    "<w:p><w:r><w:t>第二句需要正文内嵌锚点。</w:t></w:r></w:p>"
                    "<w:p><w:r><w:t>第三句需要文末尾注锚点。</w:t></w:r></w:p>"
                ),
                footnotes_xml=(
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    '<w:footnote w:type="separator" w:id="30"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                    '<w:footnote w:type="continuationSeparator" w:id="31"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
                    "</w:footnotes>"
                ),
                settings_xml=(
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<w:settings xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    '<w:footnotePr><w:footnote w:id="30"/><w:footnote w:id="31"/></w:footnotePr></w:settings>'
                ),
                custom_xml=_make_minimal_zotero_pref_custom_xml(field_type="Field", note_type=1),
            )

            # 1. check_fields 应检出 WPS 非负分隔符撞号风险
            chk0 = zotero_fields.check_fields(src)
            self.assertEqual(len(chk0["separator_risks"]), 2)
            self.assertEqual(chk0["zotero_pref"]["field_type"], "Field")

            # 2. 拒绝覆盖源文件
            with self.assertRaises(ValueError):
                zotero_fields.insert_fields(src, src, [{"anchor": "第一句", "key": "KEYA1111"}], zotero_api=api_url)

            # 3. 混合注入 footnote + inline + endnote
            inserted_doc = self.root / "inserted.docx"
            ins_res = zotero_fields.insert_fields(
                src,
                inserted_doc,
                {
                    "mode": "footnote",
                    "items": [
                        {"anchor": "第一句需要页下脚注锚点", "key": "KEYA1111", "locator": "12", "mode": "footnote"},
                        {"anchor": "第二句需要正文内嵌锚点", "key": "KEYB2222", "mode": "inline"},
                        {"anchor": "第三句需要文末尾注锚点", "key": "KEYA1111", "locator": "55", "mode": "endnote"},
                    ],
                },
                zotero_api=api_url,
            )
            self.assertTrue(ins_res["ok"], ins_res)
            self.assertEqual(ins_res["inserted_count"], 3)
            self.assertEqual(len(ins_res["separators_migrated"]), 2)

            # 校验分隔符已迁离至 -1/-2，settings.xml 同步更新，且有未刷新占位符 {Citation}
            chk1 = zotero_fields.check_fields(inserted_doc)
            self.assertEqual(chk1["separator_risks"], [])
            self.assertEqual(chk1["total_item_fields"], 3)
            self.assertEqual(len(chk1["unrefreshed_placeholders"]), 3)
            with zipfile.ZipFile(inserted_doc, "r") as z:
                self.assertIn('w:id="-1"', z.read("word/settings.xml").decode("utf-8"))
                self.assertIn("word/endnotes.xml", z.namelist())

            # 4. 导出脚注与尾注
            exported_fn = zotero_fields.export_footnotes(inserted_doc, note_kind="footnote")
            self.assertEqual(len(exported_fn), 1)
            self.assertEqual(exported_fn[0]["zotero_fields"][0]["items"][0]["key"], "KEYA1111")
            exported_en = zotero_fields.export_footnotes(inserted_doc, note_kind="endnote")
            self.assertEqual(len(exported_en), 1)

            # 5. 直连 Mock Zotero HTTP 刷新往返（rtf + html 双趟合并回写）
            with zipfile.ZipFile(inserted_doc, "r") as z:
                custom_bytes_before = z.read("docProps/custom.xml")

            refreshed_doc = self.root / "refreshed.docx"
            ref_res = zotero_fields.refresh_direct_http(inserted_doc, refreshed_doc, zotero_api=api_url)
            self.assertTrue(ref_res["ok"], ref_res)
            self.assertEqual(ref_res["refreshed_count"], 3)
            self.assertEqual(state.observed_output_formats, ["rtf", "html"])
            self.assertEqual(state.respond_after_complete, 0, "Document.complete 后绝不能继续发 respond")

            # 核心断言 1：HTTP 请求体内存态必须发送 fieldType="Http"
            for sent_pref in state.observed_doc_datas:
                self.assertIn('name="fieldType" value="Http"', sent_pref)

            # 核心断言 2：输出 DOCX 的 docProps/custom.xml 逐字节保持原样（fieldType="Field" 不动）
            with zipfile.ZipFile(refreshed_doc, "r") as z:
                custom_bytes_after = z.read("docProps/custom.xml")
                self.assertEqual(custom_bytes_before, custom_bytes_after)
                self.assertIn("Field", zotero_fields.check_fields(refreshed_doc)["zotero_pref"]["field_type"])

                # 核心断言 3：保留斜体 <i> 与粗体 <b> 格式并回写至 Word runs，且无 {Citation} 残留
                fn_xml = z.read("word/footnotes.xml").decode("utf-8")
                self.assertNotIn("{Citation}", fn_xml)
                self.assertIn("Italic Journal", fn_xml)
                self.assertIn("<w:i/>", fn_xml)
                self.assertIn("<w:b/>", fn_xml)
                # RTF formattedCitation 保留在 instrText JSON 中
                self.assertIn("\\\\i Italic Journal", fn_xml)

            chk2 = zotero_fields.check_fields(refreshed_doc)
            self.assertTrue(chk2["ok"], chk2)
            self.assertEqual(chk2["unrefreshed_placeholders"], [])
            self.assertEqual(chk2["display_mismatches"], [])
        finally:
            srv.shutdown()
            srv.server_close()

        # 6. Zotero 不可达时返回清晰诊断且绝不生成损坏副本
        fail_out = self.root / "unreachable.docx"
        fail_res = zotero_fields.refresh_direct_http(refreshed_doc, fail_out, zotero_api="http://127.0.0.1:1", timeout=2)
        self.assertFalse(fail_res["ok"])
        self.assertIsNotNone(fail_res["fallback_hint"])
        self.assertFalse(fail_out.exists())

    def test_convert_plain_footnotes_multi_paragraph_and_no_forced_brackets(self) -> None:
        """纯文本多段脚注原地转复合活域，不强行加六角括号或覆盖原字体大小。"""
        src = _build_custom_docx(
            self.root / "plain_fn.docx",
            body_xml=(
                '<w:p><w:r><w:t>正文引注</w:t></w:r>'
                '<w:r><w:footnoteReference w:id="1"/></w:r>'
                '<w:r><w:footnoteReference w:id="2"/></w:r></w:p>'
            ),
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1">'
                '<w:p><w:r><w:footnoteRef/></w:r><w:r><w:t xml:space="preserve"> 解释说明第一段：参见甲文与乙书。</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>补充第二段背景。</w:t></w:r></w:p>'
                '</w:footnote>'
                '<w:footnote w:id="2"><w:p><w:r><w:footnoteRef/></w:r><w:r><w:t> 保持原样的第二条脚注。</w:t></w:r></w:p></w:footnote>'
                '</w:footnotes>'
            ),
            custom_xml=_make_minimal_zotero_pref_custom_xml(),
        )
        dst = self.root / "converted_fn.docx"
        res = zotero_fields.convert_plain_footnotes(
            src,
            dst,
            {
                "library_id": "42",
                "notes": {
                    "1": [
                        ["t", "解释说明第一段："],
                        [
                            "f",
                            [
                                {"key": "KEYA1111", "locator": "10", "prefix": "参见", "csl": {"type": "article-journal", "title": "A"}},
                                {"key": "KEYB2222", "locator": "20", "csl": {"type": "book", "title": "B"}},
                            ],
                        ],
                        ["t", "\n补充第二段背景。"],
                    ]
                },
            },
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["converted_count"], 1)
        self.assertEqual(res["untouched_count"], 1)
        exported = zotero_fields.export_footnotes(dst)
        self.assertEqual(len(exported[0]["zotero_fields"][0]["items"]), 2)
        self.assertIn("补充第二段背景。", exported[0]["text"])
        self.assertNotIn("〔", exported[0]["annotated"], "不应强行耦合六角括号手术")
        self.assertIn("保持原样的第二条脚注。", exported[1]["text"])

    def test_unify_note_punctuation_safety_gate_and_three_layer_rules(self) -> None:
        """注尾标点统一：遇活域立即中止不产出文件；Unlink 后三层判定准确且未改部件逐字节守恒。"""
        # 1. 硬安全闸测试（含 ZOTERO_ITEM 活域）
        live_docx = _build_custom_docx(
            self.root / "has_live.docx",
            body_xml='<w:p><w:r><w:t>正文</w:t></w:r><w:r><w:footnoteReference w:id="1"/></w:r></w:p>',
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:footnoteRef/></w:r>'
                + _zotero_field_xml("cidLive1", "KEYA1111", "CRC/C/GC/24 (2019), para. 13。", note_index=1)
                + "</w:p></w:footnote></w:footnotes>"
            ),
        )
        blocked_out = self.root / "blocked_out.docx"
        r_blk = zotero_fields.unify_note_punctuation(live_docx, blocked_out)
        self.assertFalse(r_blk["ok"])
        self.assertTrue(r_blk["aborted"])
        self.assertGreater(r_blk["active_zotero_fields"], 0)
        self.assertFalse(blocked_out.exists())

        # 2. Unlink 后纯文本脚注三层判定 + 未改部件逐字节守恒
        unlinked = _build_custom_docx(
            self.root / "unlinked.docx",
            body_xml="<w:p><w:r><w:t>正文不变</w:t></w:r></w:p>",
            footnotes_xml=(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
                '<w:footnote w:id="1"><w:p><w:r><w:t>联合国儿童权利委员会，CRC/C/GC/24 (2019)，para. 13。</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="2"><w:p><w:r><w:t>Brunner/Doelling, JGG, 13. Aufl.。</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="3"><w:p><w:r><w:t>Miller v. Alabama, 567 U.S. 460, 471 (2012)。</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="4"><w:p><w:r><w:t>中文论文，第 76 页注 37。</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="5"><w:p><w:r><w:t>通常译为"观护办法"。</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="6"><w:p><w:r><w:t>访问日期：2024-01-01。</w:t></w:r></w:p></w:footnote>'
                '<w:footnote w:id="7"><w:p><w:r><w:t>参见网页：https://example.org/doc。</w:t></w:r></w:p></w:footnote>'
                "</w:footnotes>"
            ),
        )
        unified_out = self.root / "unified.docx"
        r_uni = zotero_fields.unify_note_punctuation(unlinked, unified_out)
        self.assertTrue(r_uni["ok"], r_uni)
        self.assertEqual(r_uni["changed_count"], 3)
        self.assertEqual(r_uni["unexpected_diffs"], [])
        self.assertGreater(r_uni["unchanged_parts_verified"], 5)

        with zipfile.ZipFile(unified_out, "r") as z:
            fn_txt = z.read("word/footnotes.xml").decode("utf-8")
            self.assertIn("para. 13.", fn_txt)
            self.assertIn("13. Aufl.</w:t>", fn_txt)
            self.assertIn("(2012).", fn_txt)
            self.assertIn("第 76 页注 37。", fn_txt)
            self.assertIn('译为"观护办法"。', fn_txt)
            self.assertIn("2024-01-01。", fn_txt)
            self.assertIn("https://example.org/doc。", fn_txt)

    def test_apache_license_and_desensitization_static_guard(self) -> None:
        """静态合规守卫：AST 检查三模块零 fitz/pymupdf 导入，且零硬编码私有路径或个人文风开关。"""
        for mod_name in ("draft_gate.py", "docx_kit.py", "zotero_fields.py"):
            code = (SRC_DIR / mod_name).read_text(encoding="utf-8")
            tree = ast.parse(code, filename=mod_name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0].lower()
                        self.assertNotIn(top, {"fitz", "pymupdf"}, f"{mod_name} 禁止导入 {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    top = (node.module or "").split(".")[0].lower()
                    self.assertNotIn(top, {"fitz", "pymupdf"}, f"{mod_name} 禁止导入 {node.module}")
            self.assertNotIn("--zhiwu", code, f"{mod_name} 禁止残留个人文风开关")
            self.assertNotIn("D:\\PaperPiggy", code, f"{mod_name} 禁止硬编码私有路径")
            self.assertNotIn("D:\\zotero", code.lower(), f"{mod_name} 禁止硬编码私有路径")
            self.assertNotIn("renmin_fayuan", code, f"{mod_name} 禁止残留个人文风规则")
            self.assertNotIn("hangul_in_refs", code, f"{mod_name} 禁止残留个人文风规则")
            self.assertNotIn("youlunshu", code, f"{mod_name} 禁止残留个人文风规则")


if __name__ == "__main__":
    unittest.main()
