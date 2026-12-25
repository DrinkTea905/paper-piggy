# -*- coding: utf-8 -*-
"""
PaperPiggy 学术 DOCX 组装、官方空白范本与定稿手术箱（100% Apache-2.0 合规）

核心能力：
  1. assemble_markdown()          : 分章 Markdown 拼接、语义脚注防碰撞重编 1..N、完整性与字数统计
  2. inspect_template()           : 纯标准库探查任意 .docx 的 styleId↔styleName、页边距、脚注 ID 与 Zotero 偏好
  3. build_manuscript_docx()      : 基于空白官方范本或用户自定义范本（动态映射 styleName→styleId）组装学术 DOCX
                                    （含标题/摘要/关键词/多级标题/三线表/列表/块引用/页下脚注或尾注/自动回读校验）
  4. anonymize_docx()             : 纯 XML 四层双盲深清（core/app + custom 保留 ZOTERO_PREF 且 pid 从 2 重排
                                    + 修订/批注 author 归一化保留 date + people.xml + 孤儿媒体清理 + 全包零泄露扫描）
  5. clean_en_word_traps()        : 清理中文版 Word 写英文稿的四类隐藏坑（docGrid、eastAsia hint、firstLineChars、直撇号）
  6. accept_revisions_selective() : 纯 XML 精准接受删除类与格式类修订、可选保留插入红字（含段落合并与失效脚注清理）
  7. verify_pdf_footnotes()       : 基于 pypdfium2 的导出 PDF 脚注逐条回读对齐校验与断行页码检测
  8. render_pdf_pages()           : 基于 pypdfium2 + Pillow 将 PDF 关键页导出为 PNG 供视觉复核
  9. generate_official_templates(): 生成 3 套完全脱敏、零隐私、样式规范的官方空白 Word 范本

硬约束：
  - 严禁依赖 fitz/PyMuPDF，仅用 Python 标准库 + lxml / python-docx / pypdfium2 / Pillow。
  - 所有修改类操作绝不覆盖原文件（源与目标路径相同直接抛错）。
  - Windows 上任何可选子进程调用均强制携带 CREATE_NO_WINDOW (0x08000000)，绝不弹黑窗。
"""

from __future__ import annotations

import copy
import hashlib
import html
import os
import pathlib
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from typing import Any, Sequence
from xml.etree import ElementTree as ET

from lxml import etree

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W15_NS = "http://schemas.microsoft.com/office/word/2012/wordml"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
CP_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
DC_NS = "http://purl.org/dc/elements/1.1/"
DCTERMS_NS = "http://purl.org/dc/terms/"
EP_NS = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
CUSTOM_NS = "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
VT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
XML_NS = "http://www.w3.org/XML/1998/namespace"

W = f"{{{W_NS}}}"
R = f"{{{R_NS}}}"
XML_SPACE = f"{{{XML_NS}}}space"

try:
    from extract import _PDFIUM_LOCK  # type: ignore
except Exception:
    _PDFIUM_LOCK = threading.Lock()

TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent / "templates"
DEFAULT_CN_LAW_FOOTNOTE_TPL = TEMPLATES_DIR / "blank_cn_law_footnote.docx"
DEFAULT_CN_ENDNOTE_TPL = TEMPLATES_DIR / "blank_cn_endnote.docx"
DEFAULT_REVIEW_RESPONSE_TPL = TEMPLATES_DIR / "blank_review_response.docx"

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
CREATE_NO_WINDOW = 0x08000000


def _q(tag: str, ns: str = W_NS) -> str:
    return f"{{{ns}}}{tag}"


def _ensure_distinct_paths(src: str | pathlib.Path, dst: str | pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    s = pathlib.Path(src).resolve()
    d = pathlib.Path(dst).resolve()
    if s == d:
        raise ValueError(f"拒绝覆盖源文件，输出路径必须与源文件不同: {s}")
    return s, d


def _xml_bytes(root: etree._Element) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _strip_md_for_cjk(text: str) -> str:
    t = re.sub(r"\[\^[^\s\]]+\]", "", text)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"`[^`]+`", "", t)
    t = re.sub(r"[#*_>|~]", "", t)
    return t


# ======================================================================
# 1. 分章 Markdown 拼装与语义脚注重编
# ======================================================================

def _extract_md_chapter(raw: str) -> tuple[str, list[tuple[str, str]]]:
    """拆分单章 Markdown 的正文与脚注定义列表（支持多行缩进续行、跳过代码块）。"""
    lines = raw.splitlines()
    body_lines: list[str] = []
    defs: list[tuple[str, str]] = []
    in_code = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            in_code = not in_code
            body_lines.append(line)
            i += 1
            continue
        if not in_code:
            m = re.match(r"^\[\^([^\s\]]+)\]:\s*(.*)$", line)
            if m:
                label = m.group(1)
                buf = [m.group(2).strip()]
                i += 1
                while i < len(lines) and (lines[i].startswith("    ") or lines[i].startswith("\t")):
                    buf.append(lines[i].strip())
                    i += 1
                defs.append((label, " ".join(x for x in buf if x)))
                continue
        body_lines.append(line)
        i += 1
    return "\n".join(body_lines).strip(), defs


def assemble_markdown(
    inputs: Sequence[str | pathlib.Path],
    output_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """拼接分章 Markdown，将语义脚注 [^label] 按首次出现顺序防碰撞重编为 [^1]..[^N]。"""
    if not inputs:
        raise ValueError("inputs 不能为空")

    body_chunks: list[str] = []
    def_map: dict[str, str] = {}
    def_source: dict[str, str] = {}
    duplicate_conflicts: list[dict[str, str]] = []
    duplicate_same: list[str] = []

    for inp in inputs:
        p = pathlib.Path(inp)
        if not p.is_file():
            raise FileNotFoundError(f"输入章节不存在: {p}")
        raw = p.read_text(encoding="utf-8")
        body_txt, defs = _extract_md_chapter(raw)
        if body_txt:
            body_chunks.append(body_txt)
        for label, content in defs:
            if label in def_map:
                if def_map[label] != content:
                    duplicate_conflicts.append({
                        "label": label,
                        "first_source": def_source[label],
                        "dup_source": str(p),
                        "first_text": def_map[label],
                        "dup_text": content,
                    })
                else:
                    duplicate_same.append(label)
                continue
            def_map[label] = content
            def_source[label] = str(p)

    joined_body = "\n\n".join(body_chunks)

    # 跳过代码块收集正文中的脚注引用顺序
    ref_order: list[str] = []
    ref_counts: dict[str, int] = {}
    code_mask_parts = re.split(r"(```.*?```)", joined_body, flags=re.S)
    for idx, part in enumerate(code_mask_parts):
        if idx % 2 == 1:
            continue
        for m in re.finditer(r"\[\^([^\s\]]+)\]", part):
            lbl = m.group(1)
            ref_counts[lbl] = ref_counts.get(lbl, 0) + 1
            if lbl not in ref_order:
                ref_order.append(lbl)

    missing_definitions = [lbl for lbl in ref_order if lbl not in def_map]
    orphan_definitions = [lbl for lbl in def_map if lbl not in ref_counts]
    repeated_refs = {lbl: cnt for lbl, cnt in ref_counts.items() if cnt > 1}

    # 两阶段防碰撞替换：[^label] -> 唯一内部令牌 -> [^1..N]
    mapping = {lbl: str(i) for i, lbl in enumerate(ref_order, 1)}
    remapped_parts: list[str] = []
    for idx, part in enumerate(code_mask_parts):
        if idx % 2 == 1:
            remapped_parts.append(part)
            continue
        stage1 = re.sub(
            r"\[\^([^\s\]]+)\]",
            lambda m: f"\x00FN_SLOT_{mapping[m.group(1)]}\x00" if m.group(1) in mapping else m.group(0),
            part,
        )
        stage2 = re.sub(r"\x00FN_SLOT_(\d+)\x00", lambda m: f"[^{m.group(1)}]", stage1)
        remapped_parts.append(stage2)

    final_body = "".join(remapped_parts).strip()
    fn_lines = [
        f"[^{mapping[lbl]}]: {def_map[lbl]}"
        for lbl in ref_order
        if lbl in def_map
    ]
    if fn_lines:
        assembled = final_body + "\n\n" + "\n".join(fn_lines) + "\n"
    else:
        assembled = final_body + "\n"

    out_str: str | None = None
    if output_path is not None:
        out_p = pathlib.Path(output_path)
        for inp in inputs:
            if pathlib.Path(inp).resolve() == out_p.resolve():
                raise ValueError(f"输出路径不能覆盖输入章节: {out_p}")
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(assembled, encoding="utf-8")
        out_str = str(out_p)

    body_cjk = len(CJK_RE.findall(_strip_md_for_cjk(final_body)))
    ok = (len(missing_definitions) == 0) and (len(duplicate_conflicts) == 0)

    return {
        "ok": ok,
        "chapter_count": len(inputs),
        "footnote_count": len(fn_lines),
        "body_cjk_chars": body_cjk,
        "label_mapping": mapping,
        "missing_definitions": missing_definitions,
        "orphan_definitions": orphan_definitions,
        "duplicate_conflicts": duplicate_conflicts,
        "duplicate_same": duplicate_same,
        "repeated_refs": repeated_refs,
        "output_path": out_str,
        "assembled_markdown": assembled,
    }


# ======================================================================
# 2. 纯标准库探查 DOCX 模板与样式结构
# ======================================================================

def _extract_zotero_pref_string(custom_xml_bytes: bytes) -> str:
    """拼接 docProps/custom.xml 中的 ZOTERO_PREF_* 分片并反转义。"""
    if not custom_xml_bytes:
        return ""
    try:
        root = ET.fromstring(custom_xml_bytes)
    except Exception:
        return ""
    chunks: list[tuple[int, str]] = []
    for prop in list(root):
        name = prop.get("name", "")
        if name.startswith("ZOTERO_PREF"):
            m = re.search(r"(\d+)$", name)
            order = int(m.group(1)) if m else 0
            text = "".join(prop.itertext())
            chunks.append((order, text))
    if not chunks:
        return ""
    chunks.sort(key=lambda x: x[0])
    joined = "".join(t for _, t in chunks)
    # Word 有时对 custom property 做过实体转义
    unescaped = html.unescape(joined)
    if "&lt;" in unescaped and "<data" not in unescaped:
        unescaped = html.unescape(unescaped)
    return unescaped


def inspect_template(docx_path: str | pathlib.Path) -> dict[str, Any]:
    """纯标准库解压探查任意 .docx 的样式映射、页面设置、脚注/尾注 ID 与 Zotero 偏好。"""
    p = pathlib.Path(docx_path)
    if not p.is_file():
        raise FileNotFoundError(f"DOCX 文件不存在: {p}")

    styles_list: list[dict[str, Any]] = []
    name_to_id: dict[str, str] = {}
    id_to_name: dict[str, str] = {}
    page_setup: dict[str, Any] = {}
    footnotes_info: dict[str, Any] = {"present": False, "separator_ids": [], "content_ids": [], "count": 0, "has_non_negative_separator": False}
    endnotes_info: dict[str, Any] = {"present": False, "separator_ids": [], "content_ids": [], "count": 0, "has_non_negative_separator": False}
    zotero_info: dict[str, Any] = {"has_pref": False, "style_id": None, "note_type": None, "item_field_count": 0, "bibl_field_count": 0}

    with zipfile.ZipFile(p, "r") as z:
        names = set(z.namelist())
        media_files = sorted(n for n in names if n.startswith("word/media/") and not n.endswith("/"))

        # 1. styles.xml
        if "word/styles.xml" in names:
            sroot = ET.fromstring(z.read("word/styles.xml"))
            for st in sroot.findall(f"{W}style"):
                sid = st.get(f"{W}styleId", "")
                stype = st.get(f"{W}type", "")
                is_def = st.get(f"{W}default") in ("1", "true")
                nm_el = st.find(f"{W}name")
                sname = nm_el.get(f"{W}val", "") if nm_el is not None else sid
                styles_list.append({"style_id": sid, "name": sname, "type": stype, "default": is_def})
                if sname:
                    name_to_id[sname.lower()] = sid
                if sid:
                    id_to_name[sid] = sname

        # 2. document.xml -> sectPr + Zotero count
        if "word/document.xml" in names:
            doc_raw = z.read("word/document.xml")
            doc_txt = doc_raw.decode("utf-8", "replace")
            zotero_info["item_field_count"] += doc_txt.count("ZOTERO_ITEM")
            zotero_info["bibl_field_count"] += doc_txt.count("ZOTERO_BIBL")
            droot = ET.fromstring(doc_raw)
            body = droot.find(f"{W}body")
            sect = body.find(f"{W}sectPr") if body is not None else None
            if sect is not None:
                pg_sz = sect.find(f"{W}pgSz")
                pg_mar = sect.find(f"{W}pgMar")
                cols = sect.find(f"{W}cols")
                grid = sect.find(f"{W}docGrid")
                page_setup = {
                    "w_twips": int(pg_sz.get(f"{W}w", 0)) if pg_sz is not None else None,
                    "h_twips": int(pg_sz.get(f"{W}h", 0)) if pg_sz is not None else None,
                    "margins": {
                        k: int(pg_mar.get(f"{W}{k}", 0))
                        for k in ("top", "right", "bottom", "left", "header", "footer")
                        if pg_mar is not None and pg_mar.get(f"{W}{k}") is not None
                    },
                    "cols": int(cols.get(f"{W}num", 1)) if cols is not None else 1,
                    "has_doc_grid": grid is not None,
                    "doc_grid": dict(grid.attrib) if grid is not None else None,
                }

        # 3. footnotes.xml / endnotes.xml
        for part_name, tag, target in (
            ("word/footnotes.xml", "footnote", footnotes_info),
            ("word/endnotes.xml", "endnote", endnotes_info),
        ):
            if part_name not in names:
                continue
            raw_b = z.read(part_name)
            txt = raw_b.decode("utf-8", "replace")
            zotero_info["item_field_count"] += txt.count("ZOTERO_ITEM")
            zotero_info["bibl_field_count"] += txt.count("ZOTERO_BIBL")
            nroot = ET.fromstring(raw_b)
            sep_ids: list[str] = []
            cnt_ids: list[str] = []
            non_neg_sep = False
            for el in nroot.findall(f"{W}{tag}"):
                nid = el.get(f"{W}id", "")
                ntype = el.get(f"{W}type", "")
                if ntype in ("separator", "continuationSeparator", "continuationNotice"):
                    sep_ids.append(nid)
                    try:
                        if int(nid) >= 0:
                            non_neg_sep = True
                    except ValueError:
                        pass
                else:
                    cnt_ids.append(nid)
            target.update({
                "present": True,
                "separator_ids": sep_ids,
                "content_ids": cnt_ids,
                "count": len(cnt_ids),
                "has_non_negative_separator": non_neg_sep,
            })

        # 4. custom.xml -> ZOTERO_PREF
        if "docProps/custom.xml" in names:
            pref = _extract_zotero_pref_string(z.read("docProps/custom.xml"))
            if pref:
                zotero_info["has_pref"] = True
                m_style = re.search(r'<style[^>]*\bid="([^"]+)"', pref)
                if m_style:
                    zotero_info["style_id"] = m_style.group(1)
                m_note = re.search(r'name="noteType"\s+value="(\d+)"', pref)
                if m_note:
                    zotero_info["note_type"] = int(m_note.group(1))
                elif '"noteType"' in pref:
                    m_jn = re.search(r'"noteType"\s*:\s*(\d+)', pref)
                    if m_jn:
                        zotero_info["note_type"] = int(m_jn.group(1))

    return {
        "file": str(p),
        "styles": styles_list,
        "name_to_id": name_to_id,
        "id_to_name": id_to_name,
        "page_setup": page_setup,
        "footnotes": footnotes_info,
        "endnotes": endnotes_info,
        "zotero": zotero_info,
        "media_files": media_files,
    }


# ======================================================================
# 3. 官方完全脱敏空白 Word 范本生成（3 套）
# ======================================================================

_DOC_NAMESPACES = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
)


def _blank_styles_xml(include_endnote: bool = False, review_response: bool = False) -> bytes:
    """生成干净、脱敏、包含规范中文学术样式的 word/styles.xml。"""
    extra_styles = ""
    if include_endnote:
        extra_styles += """
  <w:style w:type="paragraph" w:styleId="EndnoteText">
    <w:name w:val="endnote text"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:snapToGrid w:val="0"/>
      <w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/>
      <w:ind w:left="420" w:hanging="420" w:firstLine="0" w:firstLineChars="0"/>
      <w:jc w:val="left"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:sz w:val="18"/><w:szCs w:val="18"/>
    </w:rPr>
  </w:style>
  <w:style w:type="character" w:styleId="EndnoteReference">
    <w:name w:val="endnote reference"/>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman"/>
      <w:vertAlign w:val="superscript"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Bibliography">
    <w:name w:val="Bibliography"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:snapToGrid w:val="0"/>
      <w:spacing w:before="0" w:after="60" w:line="240" w:lineRule="auto"/>
      <w:ind w:left="504" w:hanging="504" w:firstLine="0" w:firstLineChars="0"/>
      <w:jc w:val="both"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:sz w:val="18"/><w:szCs w:val="18"/>
    </w:rPr>
  </w:style>"""

    if review_response:
        extra_styles += """
  <w:style w:type="paragraph" w:styleId="ReviewPaperTitle">
    <w:name w:val="Review Paper Title"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/>
      <w:spacing w:before="0" w:after="80" w:line="288" w:lineRule="auto"/>
      <w:ind w:firstLine="0" w:firstLineChars="0"/>
      <w:jc w:val="center"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:b/><w:bCs/><w:color w:val="111111"/><w:sz w:val="28"/><w:szCs w:val="28"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="ReviewDocTitle">
    <w:name w:val="Review Doc Title"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/>
      <w:spacing w:before="40" w:after="180" w:line="300" w:lineRule="auto"/>
      <w:ind w:firstLine="0" w:firstLineChars="0"/>
      <w:jc w:val="center"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="黑体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:b/><w:bCs/><w:color w:val="000000"/><w:sz w:val="32"/><w:szCs w:val="32"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="ReviewCommentHeading">
    <w:name w:val="Review Comment Heading"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/>
      <w:spacing w:before="200" w:after="80" w:line="320" w:lineRule="auto"/>
      <w:ind w:firstLine="0" w:firstLineChars="0"/>
      <w:jc w:val="left"/>
      <w:outlineLvl w:val="0"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="黑体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:b/><w:bCs/><w:color w:val="1F4E79"/><w:sz w:val="24"/><w:szCs w:val="24"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="ReviewCommentQuote">
    <w:name w:val="Review Comment Quote"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:spacing w:before="40" w:after="100" w:line="320" w:lineRule="auto"/>
      <w:ind w:firstLine="420" w:firstLineChars="200"/>
      <w:jc w:val="both"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="楷体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:b w:val="0"/><w:bCs w:val="0"/><w:color w:val="595959"/><w:sz w:val="21"/><w:szCs w:val="21"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="ReviewReplyHeading">
    <w:name w:val="Review Reply Heading"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/>
      <w:spacing w:before="100" w:after="60" w:line="320" w:lineRule="auto"/>
      <w:ind w:firstLine="0" w:firstLineChars="0"/>
      <w:jc w:val="left"/>
      <w:outlineLvl w:val="1"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="黑体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:b/><w:bCs/><w:color w:val="C00000"/><w:sz w:val="24"/><w:szCs w:val="24"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="ReviewReplyBody">
    <w:name w:val="Review Reply Body"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:spacing w:before="40" w:after="100" w:line="360" w:lineRule="auto"/>
      <w:ind w:firstLine="420" w:firstLineChars="200"/>
      <w:jc w:val="both"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:b w:val="0"/><w:bCs w:val="0"/><w:color w:val="262626"/><w:sz w:val="21"/><w:szCs w:val="21"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="ReviewExcerpt">
    <w:name w:val="Review Excerpt"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:pBdr><w:left w:val="single" w:sz="12" w:space="8" w:color="C9C9C9"/></w:pBdr>
      <w:spacing w:before="40" w:after="100" w:line="320" w:lineRule="auto"/>
      <w:ind w:left="360" w:firstLine="420" w:firstLineChars="200"/>
      <w:jc w:val="both"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:color w:val="262626"/><w:sz w:val="21"/><w:szCs w:val="21"/>
    </w:rPr>
  </w:style>"""

    xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles {_DOC_NAMESPACES}>
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
        <w:sz w:val="21"/><w:szCs w:val="21"/>
        <w:lang w:val="en-US" w:eastAsia="zh-CN"/>
      </w:rPr>
    </w:rPrDefault>
    <w:pPrDefault/>
  </w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
    <w:pPr>
      <w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/>
      <w:ind w:firstLine="420" w:firstLineChars="200"/>
      <w:jc w:val="both"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:sz w:val="21"/><w:szCs w:val="21"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Title">
    <w:name w:val="Title"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/>
      <w:spacing w:before="0" w:after="160" w:line="280" w:lineRule="auto"/>
      <w:ind w:firstLine="0" w:firstLineChars="0"/>
      <w:jc w:val="center"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:sz w:val="28"/><w:szCs w:val="28"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/>
      <w:spacing w:before="120" w:after="80" w:line="360" w:lineRule="auto"/>
      <w:ind w:firstLine="420" w:firstLineChars="200"/>
      <w:jc w:val="left"/>
      <w:outlineLvl w:val="0"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="黑体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:b/><w:bCs/><w:sz w:val="24"/><w:szCs w:val="24"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/>
      <w:spacing w:before="80" w:after="60" w:line="320" w:lineRule="auto"/>
      <w:ind w:firstLine="420" w:firstLineChars="200"/>
      <w:jc w:val="both"/>
      <w:outlineLvl w:val="1"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:sz w:val="24"/><w:szCs w:val="24"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:pPr>
      <w:keepNext/><w:keepLines/>
      <w:spacing w:before="40" w:after="40" w:line="240" w:lineRule="auto"/>
      <w:ind w:firstLine="420" w:firstLineChars="200"/>
      <w:jc w:val="both"/>
      <w:outlineLvl w:val="2"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:b/><w:bCs/><w:sz w:val="21"/><w:szCs w:val="21"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="FootnoteText">
    <w:name w:val="footnote text"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:snapToGrid w:val="0"/>
      <w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/>
      <w:ind w:left="420" w:hanging="420" w:firstLine="0" w:firstLineChars="0"/>
      <w:jc w:val="left"/>
    </w:pPr>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman" w:hint="eastAsia"/>
      <w:sz w:val="18"/><w:szCs w:val="18"/>
    </w:rPr>
  </w:style>
  <w:style w:type="character" w:styleId="FootnoteReference">
    <w:name w:val="footnote reference"/>
    <w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman"/>
      <w:vertAlign w:val="superscript"/>
    </w:rPr>
  </w:style>
  <w:style w:type="table" w:default="1" w:styleId="TableNormal">
    <w:name w:val="Normal Table"/>
    <w:tblPr>
      <w:tblCellMar>
        <w:top w:w="60" w:type="dxa"/><w:left w:w="108" w:type="dxa"/>
        <w:bottom w:w="60" w:type="dxa"/><w:right w:w="108" w:type="dxa"/>
      </w:tblCellMar>
    </w:tblPr>
  </w:style>{extra_styles}
</w:styles>
"""
    return xml.encode("utf-8")


def _write_clean_blank_docx(
    out_path: pathlib.Path,
    *,
    body_xml: str,
    include_endnote: bool = False,
    review_response: bool = False,
) -> pathlib.Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sect_pr = (
        '<w:sectPr>'
        '<w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1800" w:bottom="1440" w:left="1800" '
        'w:header="851" w:footer="992" w:gutter="0"/>'
        '<w:cols w:space="425" w:num="1"/>'
        '<w:docGrid w:type="lines" w:linePitch="312" w:charSpace="0"/>'
        '</w:sectPr>'
    )
    document_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:document {_DOC_NAMESPACES}><w:body>{body_xml}{sect_pr}</w:body></w:document>'
    ).encode("utf-8")

    footnotes_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:footnotes {_DOC_NAMESPACES}>'
        f'<w:footnote w:type="separator" w:id="-1"><w:p><w:pPr><w:pStyle w:val="FootnoteText"/></w:pPr><w:r><w:separator/></w:r></w:p></w:footnote>'
        f'<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:pPr><w:pStyle w:val="FootnoteText"/></w:pPr><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
        f'</w:footnotes>'
    ).encode("utf-8")

    endnotes_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:endnotes {_DOC_NAMESPACES}>'
        f'<w:endnote w:type="separator" w:id="-1"><w:p><w:pPr><w:pStyle w:val="EndnoteText"/></w:pPr><w:r><w:separator/></w:r></w:p></w:endnote>'
        f'<w:endnote w:type="continuationSeparator" w:id="-2"><w:p><w:pPr><w:pStyle w:val="EndnoteText"/></w:pPr><w:r><w:continuationSeparator/></w:r></w:p></w:endnote>'
        f'</w:endnotes>'
    ).encode("utf-8")

    endnote_settings = (
        '<w:endnotePr><w:endnote w:id="-1"/><w:endnote w:id="-2"/></w:endnotePr>'
        if include_endnote
        else ""
    )
    settings_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:settings {_DOC_NAMESPACES}>'
        f'<w:defaultTabStop w:val="420"/>'
        f'<w:footnotePr><w:footnote w:id="-1"/><w:footnote w:id="-2"/></w:footnotePr>'
        f'{endnote_settings}'
        f'<w:compat><w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" w:val="15"/></w:compat>'
        f'</w:settings>'
    ).encode("utf-8")

    ct_extra = (
        '<Override PartName="/word/endnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"/>'
        if include_endnote
        else ""
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>'
        '<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>'
        f'{ct_extra}'
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        '</Types>'
    ).encode("utf-8")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
        '</Relationships>'
    ).encode("utf-8")

    doc_rels_extra = (
        '<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" Target="endnotes.xml"/>'
        if include_endnote
        else ""
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>'
        f'{doc_rels_extra}'
        '</Relationships>'
    ).encode("utf-8")

    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        '<dc:title></dc:title>'
        '</cp:coreProperties>'
    ).encode("utf-8")

    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        '<Application>Microsoft Office Word</Application>'
        '</Properties>'
    ).encode("utf-8")

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("word/document.xml", document_xml)
        z.writestr("word/styles.xml", _blank_styles_xml(include_endnote=include_endnote, review_response=review_response))
        z.writestr("word/settings.xml", settings_xml)
        z.writestr("word/footnotes.xml", footnotes_xml)
        if include_endnote:
            z.writestr("word/endnotes.xml", endnotes_xml)
        z.writestr("word/_rels/document.xml.rels", doc_rels)
        z.writestr("docProps/core.xml", core_xml)
        z.writestr("docProps/app.xml", app_xml)
    return out_path


def generate_official_templates(templates_dir: str | pathlib.Path | None = None) -> dict[str, str]:
    """生成 3 套完全脱敏、零隐私、样式规范的官方空白 Word 范本。"""
    tdir = pathlib.Path(templates_dir) if templates_dir else TEMPLATES_DIR
    tdir.mkdir(parents=True, exist_ok=True)

    p1 = _write_clean_blank_docx(
        tdir / "blank_cn_law_footnote.docx",
        body_xml='<w:p><w:pPr><w:pStyle w:val="Normal"/></w:pPr></w:p>',
        include_endnote=False,
        review_response=False,
    )
    p2 = _write_clean_blank_docx(
        tdir / "blank_cn_endnote.docx",
        body_xml='<w:p><w:pPr><w:pStyle w:val="Normal"/></w:pPr></w:p>',
        include_endnote=True,
        review_response=False,
    )

    # 审稿意见答复汇总空白通用范本（零个人姓名、零真实刊名、零论文内容）
    def _rp(style_id: str, text: str) -> str:
        return (
            f'<w:p><w:pPr><w:pStyle w:val="{style_id}"/></w:pPr>'
            f'<w:r><w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r></w:p>'
        )

    divider = (
        '<w:p><w:pPr>'
        '<w:pBdr><w:bottom w:val="single" w:sz="6" w:space="4" w:color="BFBFBF"/></w:pBdr>'
        '<w:spacing w:before="40" w:after="140"/><w:ind w:firstLine="0" w:firstLineChars="0"/>'
        '</w:pPr></w:p>'
    )
    review_body = "".join([
        _rp("ReviewPaperTitle", "《论文题名》"),
        _rp("ReviewDocTitle", "审稿意见答复汇总"),
        _rp("ReviewReplyBody", "尊敬的编辑老师、审稿专家："),
        _rp(
            "ReviewReplyBody",
            "非常感谢您对稿件的细致审阅与宝贵意见。我们已对照各条审稿意见逐项完成核查与修改，现按原顺序说明如下。",
        ),
        divider,
        _rp("ReviewCommentHeading", "审稿意见 1："),
        _rp("ReviewCommentQuote", "【此处粘贴审稿专家意见原文】"),
        _rp("ReviewReplyHeading", "作者答复："),
        _rp("ReviewReplyBody", "【此处填写修改说明及页码定位】"),
        _rp("ReviewExcerpt", "【此处摘录修改稿对应片段，保留左侧灰色竖线】"),
    ])
    p3 = _write_clean_blank_docx(
        tdir / "blank_review_response.docx",
        body_xml=review_body,
        include_endnote=False,
        review_response=True,
    )
    return {
        "blank_cn_law_footnote": str(p1),
        "blank_cn_endnote": str(p2),
        "blank_review_response": str(p3),
    }


# ======================================================================
# 4. 学术 DOCX 组装器（动态样式映射 + 三线表 + 脚注/尾注 + 自动回读校验）
# ======================================================================

def _make_run_xml(
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    superscript: bool = False,
    sz: int | None = None,
    east_asia: str | None = None,
    hint: str | None = None,
) -> str:
    if text == "":
        return ""
    rpr_parts: list[str] = []
    if east_asia or hint:
        attrs = []
        if hint:
            attrs.append(f'w:hint="{hint}"')
        if east_asia:
            attrs.append('w:ascii="Times New Roman"')
            attrs.append('w:hAnsi="Times New Roman"')
            attrs.append(f'w:eastAsia="{east_asia}"')
            attrs.append('w:cs="Times New Roman"')
        rpr_parts.append(f'<w:rFonts {" ".join(attrs)}/>')
    if bold:
        rpr_parts.append("<w:b/><w:bCs/>")
    if italic:
        rpr_parts.append("<w:i/><w:iCs/>")
    if sz is not None:
        rpr_parts.append(f'<w:sz w:val="{sz}"/><w:szCs w:val="{sz}"/>')
    if superscript:
        rpr_parts.append('<w:vertAlign w:val="superscript"/>')
    rpr = f"<w:rPr>{''.join(rpr_parts)}</w:rPr>" if rpr_parts else ""
    return f'<w:r>{rpr}<w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r>'


def _render_inline_runs(
    seg: str,
    *,
    note_mode: str,
    note_ref_style: str | None,
    note_allocator: list[str],
    sz: int | None = None,
    east_asia: str | None = None,
    default_bold: bool = False,
) -> str:
    """将单段 Markdown 内联文本转为 OOXML <w:r> 序列。

    处理顺序严格保证不误伤实证显著性星号：
      1. 行内代码 `code` -> 剥除反引号保留内容
      2. 脚注/尾注引用 [^label]
      3. 粗体 **text** (严格成对、非 *** 显著性星号)
      4. 上标 ^text^ / <sup>text</sup>
      5. 斜体 *text* (严格成对非空白首尾)
    """
    cleaned = re.sub(r"`([^`]+?)`", lambda m: m.group(1), seg)
    cleaned = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", lambda m: m.group(1), cleaned)

    tokens = re.split(r"(\[\^[^\s\]]+\])", cleaned)
    out: list[str] = []

    def _emit_styled(text_chunk: str, bold: bool = False) -> None:
        # 上标 ^text^ 或 <sup>text</sup>
        sup_parts = re.split(r"(<sup>[^<]+</sup>|\^[^\s^]+\^)", text_chunk)
        for sp in sup_parts:
            if not sp:
                continue
            m_html_sup = re.fullmatch(r"<sup>([^<]+)</sup>", sp)
            m_md_sup = re.fullmatch(r"\^([^\s^]+)\^", sp)
            if m_html_sup or m_md_sup:
                val = (m_html_sup or m_md_sup).group(1)  # type: ignore[union-attr]
                out.append(_make_run_xml(val, bold=bold, superscript=True, sz=sz, east_asia=east_asia, hint="default"))
                continue
            # 斜体 *text*（排除单星号与实证显著性星号如 0.021*，0.019*）
            pos = 0
            for mi in re.finditer(r"(?<![*\d])\*([^\s*，。；：、）)\].,;:](?:[^*]*[^\s*])?)\*(?!\*)", sp):
                if mi.start() > pos:
                    plain = sp[pos:mi.start()]
                    h = "eastAsia" if CJK_RE.search(plain) else "default"
                    out.append(_make_run_xml(plain, bold=bold, sz=sz, east_asia=east_asia, hint=h))
                it_txt = mi.group(1)
                h = "eastAsia" if CJK_RE.search(it_txt) else "default"
                out.append(_make_run_xml(it_txt, bold=bold, italic=True, sz=sz, east_asia=east_asia, hint=h))
                pos = mi.end()
            if pos < len(sp):
                tail = sp[pos:]
                h = "eastAsia" if CJK_RE.search(tail) else "default"
                out.append(_make_run_xml(tail, bold=bold, sz=sz, east_asia=east_asia, hint=h))

    for tok in tokens:
        if not tok:
            continue
        m_fn = re.fullmatch(r"\[\^([^\s\]]+)\]", tok)
        if m_fn:
            lbl = m_fn.group(1)
            note_allocator.append(lbl)
            nid = len(note_allocator)
            ref_tag = "endnoteReference" if note_mode == "endnote" else "footnoteReference"
            if note_ref_style:
                rpr = f'<w:rPr><w:rStyle w:val="{note_ref_style}"/><w:vertAlign w:val="superscript"/></w:rPr>'
            else:
                rpr = '<w:rPr><w:vertAlign w:val="superscript"/></w:rPr>'
            out.append(f'<w:r>{rpr}<w:{ref_tag} w:id="{nid}"/></w:r>')
            continue

        # 粗体 **...**（避免误伤实证 0.100*** / 0.045**）
        pos = 0
        for mb in re.finditer(r"(?<![*\d])\*\*([^\s*，。；：、）)\].,;:](?:[^*]*[^\s*])?)\*\*(?!\*)", tok):
            if mb.start() > pos:
                _emit_styled(tok[pos:mb.start()], bold=default_bold)
            _emit_styled(mb.group(1), bold=True)
            pos = mb.end()
        if pos < len(tok):
            _emit_styled(tok[pos:], bold=default_bold)

    return "".join(out)


def _render_three_line_table(
    rows: list[list[str]],
    *,
    text_width: int,
    note_mode: str,
    note_ref_style: str | None,
    note_allocator: list[str],
) -> str:
    """生成 Word 学术标准三线表（顶线 1.5pt / 栏目线 0.75pt / 底线 1.5pt / 无竖线）。"""
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    if ncols <= 0:
        return ""
    if ncols == 3:
        widths = [int(text_width * 0.20), int(text_width * 0.30), text_width - int(text_width * 0.20) - int(text_width * 0.30)]
    elif ncols == 4:
        first = int(text_width * 0.16)
        rest = (text_width - first) // 3
        widths = [first, rest, rest, text_width - first - rest * 2]
    elif ncols >= 5:
        first = max(900, int(text_width * 0.13))
        rest = (text_width - first) // (ncols - 1)
        widths = [first] + [rest] * (ncols - 2) + [text_width - first - rest * (ncols - 2)]
    else:
        base = text_width // ncols
        widths = [base] * (ncols - 1) + [text_width - base * (ncols - 1)]

    small_sz = 18 if ncols >= 5 else 21
    tbl_borders = (
        "<w:tblBorders>"
        '<w:top w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
        '<w:bottom w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
        '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        "</w:tblBorders>"
    )
    parts = [
        f'<w:tbl><w:tblPr><w:tblW w:w="{text_width}" w:type="dxa"/>'
        f'<w:tblLayout w:type="fixed"/><w:jc w:val="center"/>{tbl_borders}</w:tblPr>',
        "<w:tblGrid>" + "".join(f'<w:gridCol w:w="{w}"/>' for w in widths) + "</w:tblGrid>",
    ]

    for r_idx, raw_row in enumerate(rows):
        padded = list(raw_row[:ncols]) + [""] * max(0, ncols - len(raw_row))
        is_header = r_idx == 0
        tr_pr = "<w:trPr><w:cantSplit/>" + ("<w:tblHeader/>" if is_header else "") + "</w:trPr>"
        cell_xmls: list[str] = []
        for c_idx, cell_text in enumerate(padded):
            # 表头下加 0.75pt 栏目细线（sz="6"），构成完整标准三线表
            tc_borders = (
                '<w:tcBorders><w:bottom w:val="single" w:sz="6" w:space="0" w:color="000000"/></w:tcBorders>'
                if is_header
                else ""
            )
            align = "center" if (is_header or c_idx == 0) else "left"
            runs = (
                _render_inline_runs(
                    cell_text,
                    note_mode=note_mode,
                    note_ref_style=note_ref_style,
                    note_allocator=note_allocator,
                    sz=small_sz,
                    default_bold=(is_header and bool(cell_text.strip())),
                )
                if cell_text.strip()
                else ""
            )
            cell_xmls.append(
                f'<w:tc><w:tcPr><w:tcW w:w="{widths[c_idx]}" w:type="dxa"/>{tc_borders}'
                f'<w:vAlign w:val="center"/></w:tcPr>'
                f'<w:p><w:pPr><w:ind w:firstLine="0" w:firstLineChars="0"/>'
                f'<w:spacing w:before="40" w:after="40" w:line="240" w:lineRule="auto"/>'
                f'<w:jc w:val="{align}"/></w:pPr>{runs}</w:p></w:tc>'
            )
        parts.append(f"<w:tr>{tr_pr}{''.join(cell_xmls)}</w:tr>")

    parts.append("</w:tbl>")
    parts.append('<w:p><w:pPr><w:ind w:firstLine="0" w:firstLineChars="0"/></w:pPr></w:p>')
    return "".join(parts)


def _ensure_part_registered(
    parts: dict[str, bytes],
    *,
    part_name: str,
    rel_target: str,
    rel_type: str,
    content_type: str,
) -> None:
    """确保 word/footnotes.xml 或 word/endnotes.xml 在 [Content_Types].xml 与 document.xml.rels 中已注册。"""
    # 1. [Content_Types].xml
    ct_root = etree.fromstring(parts["[Content_Types].xml"])
    override_name = "/" + part_name.lstrip("/")
    exists_ct = any(el.get("PartName") == override_name for el in ct_root.findall(f"{{{CT_NS}}}Override"))
    if not exists_ct:
        ov = etree.SubElement(ct_root, f"{{{CT_NS}}}Override")
        ov.set("PartName", override_name)
        ov.set("ContentType", content_type)
        parts["[Content_Types].xml"] = _xml_bytes(ct_root)

    # 2. word/_rels/document.xml.rels
    rels_key = "word/_rels/document.xml.rels"
    rels_root = etree.fromstring(parts[rels_key])
    exists_rel = any(el.get("Target") == rel_target for el in rels_root.findall(f"{{{REL_PKG_NS}}}Relationship"))
    if not exists_rel:
        used_nums = []
        for el in rels_root.findall(f"{{{REL_PKG_NS}}}Relationship"):
            m = re.fullmatch(r"rId(\d+)", el.get("Id", ""))
            if m:
                used_nums.append(int(m.group(1)))
        next_rid = f"rId{(max(used_nums) + 1) if used_nums else 1}"
        rel = etree.SubElement(rels_root, f"{{{REL_PKG_NS}}}Relationship")
        rel.set("Id", next_rid)
        rel.set("Type", rel_type)
        rel.set("Target", rel_target)
        parts[rels_key] = _xml_bytes(rels_root)


def build_manuscript_docx(
    md_path: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    template_docx: str | pathlib.Path | None = None,
    *,
    title: str = "",
    author: str = "",
    abstract: str = "",
    keywords: str = "",
    note_mode: str = "footnote",
    run_gate: bool = False,
    gate_profile: str = "general",
) -> dict[str, Any]:
    """基于脱敏官方空白范本（或用户自定义范本）从 Markdown 构建规范学术 DOCX 并自动回读校验。"""
    if note_mode not in ("footnote", "endnote"):
        raise ValueError(f"note_mode 仅支持 footnote 或 endnote，收到: {note_mode}")

    md_p = pathlib.Path(md_path)
    if not md_p.is_file():
        raise FileNotFoundError(f"源 Markdown 不存在: {md_p}")
    out_p = pathlib.Path(out_docx)
    if md_p.resolve() == out_p.resolve():
        raise ValueError("输出 DOCX 路径不能与源 Markdown 相同")

    # 若未指定模板则使用内置脱敏官方空白范本（若不存在则即时生成）
    if template_docx is None:
        tpl_p = DEFAULT_CN_ENDNOTE_TPL if note_mode == "endnote" else DEFAULT_CN_LAW_FOOTNOTE_TPL
        if not tpl_p.is_file():
            generate_official_templates()
    else:
        tpl_p = pathlib.Path(template_docx)
        if not tpl_p.is_file():
            raise FileNotFoundError(f"模板 DOCX 不存在: {tpl_p}")
        if tpl_p.resolve() == out_p.resolve():
            raise ValueError("拒绝覆盖模板文件")

    # 动态探查模板样式（按 styleName 映射 styleId，绝不硬编码数字 ID）
    tpl_info = inspect_template(tpl_p)
    n2i = tpl_info["name_to_id"]

    def _style_id(*candidates: str) -> str | None:
        for c in candidates:
            if c.lower() in n2i:
                return n2i[c.lower()]
        return None

    st_normal = _style_id("normal") or "Normal"
    st_title = _style_id("title")
    st_h1 = _style_id("heading 1", "heading1", "标题 1")
    st_h2 = _style_id("heading 2", "heading2", "标题 2")
    st_h3 = _style_id("heading 3", "heading3", "标题 3")
    st_fn_text = _style_id("footnote text") or "FootnoteText"
    st_fn_ref = _style_id("footnote reference")
    st_en_text = _style_id("endnote text") or "EndnoteText"
    st_en_ref = _style_id("endnote reference")

    # 计算版心宽度（dxa）
    ps = tpl_info["page_setup"]
    pg_w = ps.get("w_twips") or 11906
    m_left = ps.get("margins", {}).get("left", 1800)
    m_right = ps.get("margins", {}).get("right", 1800)
    text_width = max(4000, pg_w - m_left - m_right)

    # 解析 Markdown 正文与脚注定义
    raw_md = md_p.read_text(encoding="utf-8")
    body_md, fn_defs_list = _extract_md_chapter(raw_md)
    fn_def_map = dict(fn_defs_list)

    body_xml_parts: list[str] = []
    note_allocator: list[str] = []
    headings_built: list[dict[str, Any]] = []
    table_count = 0

    lines = body_md.splitlines()
    inferred_title = title.strip()
    start_idx = 0
    for k, ln in enumerate(lines):
        st_ln = ln.strip()
        if not st_ln:
            continue
        if st_ln.startswith("# "):
            md_h1 = st_ln[2:].strip()
            if not inferred_title:
                inferred_title = md_h1
                start_idx = k + 1
            elif md_h1 == inferred_title:
                # 显式传入与正文首行 H1 同名的 title 时跳过重复 H1
                start_idx = k + 1
        break

    # 1. 论文大标题
    if inferred_title:
        pstyle_xml = f'<w:pStyle w:val="{st_title}"/>' if st_title else ""
        body_xml_parts.append(
            f'<w:p><w:pPr>{pstyle_xml}<w:ind w:firstLine="0" w:firstLineChars="0"/>'
            f'<w:jc w:val="center"/><w:spacing w:after="160"/></w:pPr>'
            f'{_make_run_xml(inferred_title, sz=28, east_asia="宋体", hint="eastAsia")}</w:p>'
        )

    # 2. 可选作者行
    if author.strip():
        body_xml_parts.append(
            '<w:p><w:pPr><w:ind w:firstLine="0" w:firstLineChars="0"/>'
            '<w:jc w:val="center"/><w:spacing w:after="120"/></w:pPr>'
            f'{_make_run_xml(author.strip(), sz=21, east_asia="宋体", hint="eastAsia")}</w:p>'
        )

    # 3. 可选摘要 / 关键词
    if abstract.strip():
        body_xml_parts.append(
            '<w:p><w:pPr><w:ind w:firstLine="420" w:firstLineChars="200"/>'
            '<w:spacing w:after="80"/><w:jc w:val="both"/></w:pPr>'
            f'{_make_run_xml("【摘要】", bold=True, sz=21, east_asia="楷体", hint="eastAsia")}'
            f'{_make_run_xml(abstract.strip(), sz=21, east_asia="楷体", hint="eastAsia")}</w:p>'
        )
    if keywords.strip():
        body_xml_parts.append(
            '<w:p><w:pPr><w:ind w:firstLine="420" w:firstLineChars="200"/>'
            '<w:spacing w:after="140"/><w:jc w:val="both"/></w:pPr>'
            f'{_make_run_xml("【关键词】", bold=True, sz=21, east_asia="楷体", hint="eastAsia")}'
            f'{_make_run_xml(keywords.strip(), sz=21, east_asia="楷体", hint="eastAsia")}</w:p>'
        )

    note_ref_style = st_en_ref if note_mode == "endnote" else st_fn_ref

    # 4. 逐块解析正文 Markdown
    i = start_idx
    in_code = False
    while i < len(lines):
        raw_line = lines[i].rstrip()
        st = raw_line.strip()
        if st.startswith("```"):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            body_xml_parts.append(
                '<w:p><w:pPr><w:ind w:left="360" w:firstLine="0" w:firstLineChars="0"/></w:pPr>'
                f'{_make_run_xml(raw_line, sz=18, hint="default")}</w:p>'
            )
            i += 1
            continue
        if not st or re.fullmatch(r"[-*_]{3,}", st):
            i += 1
            continue

        # Markdown 表格 -> 学术三线表
        if st.startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rline = lines[i].strip()
                if not re.fullmatch(r"\|[\s:|-]+\|", rline):
                    inner = rline[1:] if rline.startswith("|") else rline
                    inner = inner[:-1] if inner.endswith("|") else inner
                    rows.append([c.strip() for c in inner.split("|")])
                i += 1
            if rows:
                body_xml_parts.append(
                    _render_three_line_table(
                        rows,
                        text_width=text_width,
                        note_mode=note_mode,
                        note_ref_style=note_ref_style,
                        note_allocator=note_allocator,
                    )
                )
                table_count += 1
            continue

        # 标题（# / ## / ### / #### / ##### / ######）
        mh = re.match(r"^(#{1,6})\s+(.+)$", st)
        if mh:
            hashes, htxt = mh.group(1), mh.group(2).strip()
            lvl = max(1, min(3, len(hashes) - 1 if len(hashes) >= 2 else 1))
            if lvl == 1:
                sid, extra = st_h1, '<w:keepNext/><w:keepLines/><w:outlineLvl w:val="0"/>'
            elif lvl == 2:
                sid, extra = st_h2, '<w:keepNext/><w:keepLines/><w:outlineLvl w:val="1"/>'
            else:
                sid, extra = st_h3, '<w:keepNext/><w:keepLines/><w:outlineLvl w:val="2"/>'
            pstyle = f'<w:pStyle w:val="{sid}"/>' if sid else ""
            runs = _render_inline_runs(
                htxt,
                note_mode=note_mode,
                note_ref_style=note_ref_style,
                note_allocator=note_allocator,
                default_bold=(lvl in (1, 3) and sid is None),
            )
            body_xml_parts.append(f"<w:p><w:pPr>{pstyle}{extra}</w:pPr>{runs}</w:p>")
            headings_built.append({"level": lvl, "text": htxt, "style_id": sid})
            i += 1
            continue

        # 块引用 (> ...)
        if st.startswith("> "):
            qtxt = st[2:].strip()
            runs = _render_inline_runs(
                qtxt, note_mode=note_mode, note_ref_style=note_ref_style, note_allocator=note_allocator
            )
            body_xml_parts.append(
                '<w:p><w:pPr>'
                '<w:pBdr><w:left w:val="single" w:sz="12" w:space="8" w:color="C9C9C9"/></w:pBdr>'
                '<w:ind w:left="420" w:firstLine="0" w:firstLineChars="0"/>'
                f"</w:pPr>{runs}</w:p>"
            )
            i += 1
            continue

        # 无序列表 (- / * )
        m_ul = re.match(r"^[-*+]\s+(.+)$", st)
        if m_ul:
            runs = _render_inline_runs(
                "• " + m_ul.group(1).strip(),
                note_mode=note_mode,
                note_ref_style=note_ref_style,
                note_allocator=note_allocator,
            )
            body_xml_parts.append(
                '<w:p><w:pPr><w:ind w:left="420" w:hanging="210" w:firstLine="0" w:firstLineChars="0"/></w:pPr>'
                f"{runs}</w:p>"
            )
            i += 1
            continue

        # 有序列表 (1. ...)
        m_ol = re.match(r"^(\d+\.)\s+(.+)$", st)
        if m_ol:
            runs = _render_inline_runs(
                f"{m_ol.group(1)} {m_ol.group(2).strip()}",
                note_mode=note_mode,
                note_ref_style=note_ref_style,
                note_allocator=note_allocator,
            )
            body_xml_parts.append(
                '<w:p><w:pPr><w:ind w:left="420" w:hanging="260" w:firstLine="0" w:firstLineChars="0"/></w:pPr>'
                f"{runs}</w:p>"
            )
            i += 1
            continue

        # 普通正文段落
        runs = _render_inline_runs(
            st, note_mode=note_mode, note_ref_style=note_ref_style, note_allocator=note_allocator
        )
        body_xml_parts.append(f'<w:p><w:pPr><w:pStyle w:val="{st_normal}"/></w:pPr>{runs}</w:p>')
        i += 1

    # 5. 检查所有正文脚注引用是否均有定义
    missing_note_defs = [lbl for lbl in note_allocator if lbl not in fn_def_map]
    if missing_note_defs:
        raise ValueError(f"Markdown 存在缺失定义的脚注引用: {missing_note_defs}")

    # 6. 读取模板并构建输出 ZIP 部件
    with zipfile.ZipFile(tpl_p, "r") as zin:
        parts = {n: zin.read(n) for n in zin.namelist() if not n.endswith("/")}

    # 从模板提取 sectPr 保留其页面规格
    tpl_doc_root = etree.fromstring(parts["word/document.xml"])
    tpl_body = tpl_doc_root.find(_q("body"))
    tpl_sect = tpl_body.find(_q("sectPr")) if tpl_body is not None else None
    sect_xml = (
        etree.tostring(tpl_sect, encoding="unicode")
        if tpl_sect is not None
        else (
            '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1440" w:right="1800" w:bottom="1440" w:left="1800" w:header="851" w:footer="992" w:gutter="0"/>'
            "</w:sectPr>"
        )
    )

    new_doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:document {_DOC_NAMESPACES}><w:body>{"".join(body_xml_parts)}{sect_xml}</w:body></w:document>'
    ).encode("utf-8")
    parts["word/document.xml"] = new_doc_xml

    # 构造脚注或尾注 XML（分隔符强制使用 -1/-2，绝不与正文注 1..N 撞号）
    dummy_alloc: list[str] = []
    if note_mode == "footnote":
        fn_items = [
            f'<w:footnote w:type="separator" w:id="-1"><w:p><w:pPr><w:pStyle w:val="{st_fn_text}"/></w:pPr><w:r><w:separator/></w:r></w:p></w:footnote>',
            f'<w:footnote w:type="continuationSeparator" w:id="-2"><w:p><w:pPr><w:pStyle w:val="{st_fn_text}"/></w:pPr><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>',
        ]
        for nid, lbl in enumerate(note_allocator, 1):
            ftxt = fn_def_map[lbl]
            f_runs = _render_inline_runs(
                " " + ftxt, note_mode="footnote", note_ref_style=None, note_allocator=dummy_alloc, sz=18
            )
            fn_items.append(
                f'<w:footnote w:id="{nid}"><w:p><w:pPr><w:pStyle w:val="{st_fn_text}"/><w:snapToGrid w:val="0"/></w:pPr>'
                f'<w:r><w:rPr><w:sz w:val="18"/><w:szCs w:val="18"/><w:vertAlign w:val="baseline"/></w:rPr><w:footnoteRef/></w:r>'
                f"{f_runs}</w:p></w:footnote>"
            )
        parts["word/footnotes.xml"] = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<w:footnotes {_DOC_NAMESPACES}>{"".join(fn_items)}</w:footnotes>'
        ).encode("utf-8")
        _ensure_part_registered(
            parts,
            part_name="word/footnotes.xml",
            rel_target="footnotes.xml",
            rel_type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
        )
    else:
        en_items = [
            f'<w:endnote w:type="separator" w:id="-1"><w:p><w:pPr><w:pStyle w:val="{st_en_text}"/></w:pPr><w:r><w:separator/></w:r></w:p></w:endnote>',
            f'<w:endnote w:type="continuationSeparator" w:id="-2"><w:p><w:pPr><w:pStyle w:val="{st_en_text}"/></w:pPr><w:r><w:continuationSeparator/></w:r></w:p></w:endnote>',
        ]
        for nid, lbl in enumerate(note_allocator, 1):
            etxt = fn_def_map[lbl]
            e_runs = _render_inline_runs(
                " " + etxt, note_mode="endnote", note_ref_style=None, note_allocator=dummy_alloc, sz=18
            )
            en_items.append(
                f'<w:endnote w:id="{nid}"><w:p><w:pPr><w:pStyle w:val="{st_en_text}"/><w:snapToGrid w:val="0"/></w:pPr>'
                f'<w:r><w:rPr><w:sz w:val="18"/><w:szCs w:val="18"/><w:vertAlign w:val="baseline"/></w:rPr><w:endnoteRef/></w:r>'
                f"{e_runs}</w:p></w:endnote>"
            )
        parts["word/endnotes.xml"] = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<w:endnotes {_DOC_NAMESPACES}>{"".join(en_items)}</w:endnotes>'
        ).encode("utf-8")
        _ensure_part_registered(
            parts,
            part_name="word/endnotes.xml",
            rel_target="endnotes.xml",
            rel_type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml",
        )

    # 同步 settings.xml 的 footnotePr / endnotePr 分隔符 ID 为 -1/-2
    if "word/settings.xml" in parts:
        sroot = etree.fromstring(parts["word/settings.xml"])
        pr_tag = "endnotePr" if note_mode == "endnote" else "footnotePr"
        item_tag = "endnote" if note_mode == "endnote" else "footnote"
        pr_el = sroot.find(_q(pr_tag))
        if pr_el is None:
            pr_el = etree.SubElement(sroot, _q(pr_tag))
        for old_fn in list(pr_el.findall(_q(item_tag))):
            pr_el.remove(old_fn)
        for sid in ("-1", "-2"):
            el = etree.SubElement(pr_el, _q(item_tag))
            el.set(_q("id"), sid)
        parts["word/settings.xml"] = _xml_bytes(sroot)

    # 清理模板残留的未引用媒体文件、旧关系项与旧 custom.xml
    for mkey in [k for k in list(parts.keys()) if k.startswith("word/media/")]:
        del parts[mkey]
    for rkey in [k for k in list(parts.keys()) if k.startswith("word/") and k.endswith(".rels")]:
        rels_root = etree.fromstring(parts[rkey])
        rchanged = False
        for rel in list(rels_root.findall(f"{{{REL_PKG_NS}}}Relationship")):
            tgt = (rel.get("Target") or "").replace("\\", "/")
            if tgt.startswith("media/") or "/media/" in tgt:
                rels_root.remove(rel)
                rchanged = True
        if rchanged:
            parts[rkey] = _xml_bytes(rels_root)

    if "docProps/custom.xml" in parts:
        del parts["docProps/custom.xml"]
        if "_rels/.rels" in parts:
            rr = etree.fromstring(parts["_rels/.rels"])
            for rel in list(rr.findall(f"{{{REL_PKG_NS}}}Relationship")):
                if "custom.xml" in rel.get("Target", ""):
                    rr.remove(rel)
            parts["_rels/.rels"] = _xml_bytes(rr)
        if "[Content_Types].xml" in parts:
            ct = etree.fromstring(parts["[Content_Types].xml"])
            for ov in list(ct.findall(f"{{{CT_NS}}}Override")):
                if ov.get("PartName") == "/docProps/custom.xml":
                    ct.remove(ov)
            parts["[Content_Types].xml"] = _xml_bytes(ct)

    # 写入脱敏干净的 core.xml / app.xml
    parts["docProps/core.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{_xml_escape(inferred_title)}</dc:title>"
        "</cp:coreProperties>"
    ).encode("utf-8")
    parts["docProps/app.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>Microsoft Office Word</Application>"
        "</Properties>"
    ).encode("utf-8")

    out_p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_p, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in parts.items():
            zout.writestr(name, data)

    # 自动回读校验（XML 合法性 + 脚注双向闭合与严格递增 1..N + 零 MD 残留）
    verify = _verify_built_docx(out_p, note_mode=note_mode, expected_note_count=len(note_allocator))
    result: dict[str, Any] = {
        "ok": verify["ok"],
        "output_path": str(out_p),
        "template_used": str(tpl_p),
        "note_mode": note_mode,
        "title": inferred_title,
        "headings_count": len(headings_built),
        "table_count": table_count,
        "note_count": len(note_allocator),
        "verification": verify,
    }
    if run_gate:
        try:
            from . import draft_gate
        except ImportError:
            import draft_gate  # type: ignore[no-redef]
        result["gate_report"] = draft_gate.audit_file(out_p, mode="draft", profile=gate_profile)
    return result


def _verify_built_docx(docx_path: pathlib.Path, *, note_mode: str, expected_note_count: int) -> dict[str, Any]:
    issues: list[str] = []
    with zipfile.ZipFile(docx_path, "r") as z:
        for name in z.namelist():
            if name.endswith(".xml") or name.endswith(".rels"):
                etree.fromstring(z.read(name))

        doc_root = etree.fromstring(z.read("word/document.xml"))
        ref_tag = "endnoteReference" if note_mode == "endnote" else "footnoteReference"
        part_name = "word/endnotes.xml" if note_mode == "endnote" else "word/footnotes.xml"
        item_tag = "endnote" if note_mode == "endnote" else "footnote"

        ref_ids = [el.get(_q("id")) for el in doc_root.iter(_q(ref_tag))]
        expected_ids = [str(i) for i in range(1, expected_note_count + 1)]
        if ref_ids != expected_ids:
            issues.append(f"正文注码序列不匹配: {ref_ids} != {expected_ids}")

        note_root = etree.fromstring(z.read(part_name))
        all_ids: list[str] = []
        content_ids: list[str] = []
        for el in note_root.findall(_q(item_tag)):
            nid = el.get(_q("id"), "")
            all_ids.append(nid)
            if el.get(_q("type")) not in ("separator", "continuationSeparator", "continuationNotice"):
                content_ids.append(nid)
        if len(all_ids) != len(set(all_ids)):
            issues.append(f"注释区存在重复 ID: {all_ids}")
        if content_ids != expected_ids:
            issues.append(f"注释定义 ID 序列不匹配: {content_ids} != {expected_ids}")

        all_wt = "".join(t.text or "" for t in doc_root.iter(_q("t"))) + "".join(
            t.text or "" for t in note_root.iter(_q("t"))
        )
        if "[^" in all_wt:
            issues.append("检测到残留 Markdown 脚注标记 [^")
        if "`" in all_wt:
            issues.append("检测到残留 Markdown 反引号 `")
        all_wt_no_stat = re.sub(r"(?:\b\d+(?:\.\d+)?|p\s*[<≤]\s*0?\.\d+)\*{1,3}(?!\w)", "", all_wt, flags=re.I)
        if re.search(r"(?<!\*)\*\*[^\s*](?:[^*]*[^\s*])?\*\*(?!\*)", all_wt_no_stat):
            issues.append("检测到残留 Markdown 粗体标记 **")

    return {
        "ok": len(issues) == 0,
        "xml_valid": True,
        "ref_count": len(ref_ids),
        "def_count": len(content_ids),
        "issues": issues,
    }


# ======================================================================
# 5. 四层双盲深清（纯 XML，绝不经过 Word 保存，严格保留 ZOTERO_PREF）
# ======================================================================

_SENSITIVE_CUSTOM_PROP_NAMES = {
    "KSOTemplateDocerSaveRecord",
    "ICV",
    "GrammarlyDocumentId",
    "KSOProductBuildVer",
    "ClientId",
    "Author",
    "Creator",
}


def _is_revision_elem(el: etree._Element) -> bool:
    if not isinstance(el.tag, str) or not el.tag.startswith(W):
        return False
    local = el.tag[len(W):]
    return local in {
        "ins", "del", "moveFrom", "moveTo",
        "cellIns", "cellDel", "cellMerge", "numberingChange",
    } or local.endswith("Change")


def anonymize_docx(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    *,
    author_alias: str = "作者",
    extra_sensitive_terms: Sequence[str] | None = None,
) -> dict[str, Any]:
    """纯 XML 四层双盲深清（绝不经过 Word/WPS 保存，绝不覆盖原文件）。

    四层清理：
      1. core.xml / app.xml：清除 creator / lastModifiedBy / title / subject / keywords /
         description / category / Company / Manager 及脚本生成痕迹；
      2. custom.xml：清除 WPS 设备/账号指纹（KSOTemplateDocerSaveRecord / ICV 等），
         严格保留全部 ZOTERO_PREF_* 并将剩余属性 pid 从 2 起连续重排；
      3. 修订与批注：统一 word/*.xml 中所有修订元素与批注的 w:author 为 author_alias（保留 w:date），
         清空批注 w:initials，并清理 word/people.xml；
      4. 孤儿媒体清理与全包零泄露扫描校验。
    """
    src_p, out_p = _ensure_distinct_paths(src_docx, out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源文件不存在: {src_p}")

    with zipfile.ZipFile(src_p, "r") as zin:
        infos = zin.infolist()
        parts = {info.filename: zin.read(info.filename) for info in infos if not info.is_dir()}

    core_cleared: list[str] = []
    app_cleared: list[str] = []
    custom_removed: list[str] = []
    zotero_prefs_preserved = 0
    revisions_anonymized = 0
    comments_anonymized = 0
    people_cleaned = 0
    zotero_fields_before = sum(
        parts[k].decode("utf-8", "replace").count("ZOTERO_ITEM")
        for k in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml")
        if k in parts
    )

    # Layer 1a: core.xml
    if "docProps/core.xml" in parts:
        croot = etree.fromstring(parts["docProps/core.xml"])
        for el in list(croot):
            local = etree.QName(el).localname
            if local in {"creator", "lastModifiedBy", "title", "subject", "keywords", "description", "category", "contentStatus", "identifier"}:
                if (el.text or "").strip():
                    core_cleared.append(local)
                croot.remove(el)
        parts["docProps/core.xml"] = _xml_bytes(croot)

    # Layer 1b: app.xml
    if "docProps/app.xml" in parts:
        aroot = etree.fromstring(parts["docProps/app.xml"])
        for el in list(aroot):
            local = etree.QName(el).localname
            if local in {"Company", "Manager", "Template", "HyperlinkBase"}:
                if (el.text or "").strip():
                    app_cleared.append(local)
                aroot.remove(el)
            elif local == "Application" and "python-docx" in (el.text or "").lower():
                app_cleared.append("Application")
                el.text = "Microsoft Office Word"
        parts["docProps/app.xml"] = _xml_bytes(aroot)

    # Layer 2: custom.xml（清指纹 + 严格保留 ZOTERO_PREF_* + pid 从 2 重排）
    if "docProps/custom.xml" in parts:
        xroot = etree.fromstring(parts["docProps/custom.xml"])
        for prop in list(xroot):
            pname = prop.get("name", "")
            if pname.startswith("ZOTERO_PREF"):
                zotero_prefs_preserved += 1
                continue
            if (
                pname in _SENSITIVE_CUSTOM_PROP_NAMES
                or pname.startswith("KSO")
                or pname.startswith("MSIP_Label_")
                or "SaveRecord" in pname
            ):
                custom_removed.append(pname)
                xroot.remove(prop)
        for pid, prop in enumerate(list(xroot), start=2):
            prop.set("pid", str(pid))
        parts["docProps/custom.xml"] = _xml_bytes(xroot)

    # Layer 3: 所有 word/*.xml 的修订 author（保留 date）+ 批注 + word/people.xml
    for name in list(parts.keys()):
        if not (name.startswith("word/") and name.endswith(".xml")):
            continue
        root = etree.fromstring(parts[name])
        changed = False
        if name == "word/people.xml":
            for person in list(root):
                if etree.QName(person).localname == "person":
                    person.set(f"{{{W15_NS}}}author", author_alias)
                    for child in list(person):
                        if etree.QName(child).localname == "presenceInfo":
                            person.remove(child)
                    people_cleaned += 1
                    changed = True
        else:
            for el in root.iter():
                if _is_revision_elem(el):
                    if el.get(_q("author")) is not None:
                        el.set(_q("author"), author_alias)
                        revisions_anonymized += 1
                        changed = True
                elif isinstance(el.tag, str) and el.tag == _q("comment"):
                    if el.get(_q("author")) is not None:
                        el.set(_q("author"), author_alias)
                        comments_anonymized += 1
                        changed = True
                    if el.get(_q("initials")) is not None:
                        el.set(_q("initials"), "")
                        changed = True
        if changed:
            parts[name] = _xml_bytes(root)

    # Layer 4: 清理未引用的孤儿 word/media/* 文件及其关系（支持任意子目录 .rels、绝对 /word/media/... 与 ../media/... 目标及 VML o:relid）
    def _resolve_rel_target(owner_part: str, target: str) -> str:
        t = (target or "").replace("\\", "/").strip()
        if not t or "://" in t:
            return ""
        if t.startswith("/"):
            return posixpath.normpath(t.lstrip("/"))
        owner_dir = posixpath.dirname(owner_part)
        return posixpath.normpath(posixpath.join(owner_dir, t))

    referenced_targets: set[str] = set()
    rel_map: dict[str, tuple[str, dict[str, str]]] = {}
    for name, raw_b in list(parts.items()):
        if name.startswith("word/") and "/_rels/" in name and name.endswith(".rels"):
            base_dir, rel_fn = name.rsplit("/_rels/", 1)
            owner_part = posixpath.join(base_dir, rel_fn[:-len(".rels")])
            rroot = etree.fromstring(raw_b)
            rel_map[name] = (
                owner_part,
                {
                    rel.get("Id", ""): rel.get("Target", "")
                    for rel in rroot.findall(f"{{{REL_PKG_NS}}}Relationship")
                },
            )

    for rels_key, (owner_part, rm) in rel_map.items():
        raw_b = parts.get(owner_part)
        if not raw_b:
            continue
        root = etree.fromstring(raw_b)
        for el in root.iter():
            for ak, av in el.attrib.items():
                if av in rm and (ak.startswith(R) or ak.endswith("}relid") or ak.endswith("}id")):
                    resolved = _resolve_rel_target(owner_part, rm[av])
                    if resolved.startswith("word/media/"):
                        referenced_targets.add(resolved)

    orphan_media_removed: list[str] = []
    for mfile in sorted(k for k in list(parts.keys()) if k.startswith("word/media/")):
        if mfile not in referenced_targets:
            del parts[mfile]
            orphan_media_removed.append(mfile)

    if orphan_media_removed:
        orphan_set = set(orphan_media_removed)
        for rkey, (owner_part, _rm) in rel_map.items():
            rroot = etree.fromstring(parts[rkey])
            rchanged = False
            for rel in list(rroot.findall(f"{{{REL_PKG_NS}}}Relationship")):
                resolved = _resolve_rel_target(owner_part, rel.get("Target", ""))
                if resolved in orphan_set:
                    rroot.remove(rel)
                    rchanged = True
            if rchanged:
                parts[rkey] = _xml_bytes(rroot)

    # 写出新包
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_p, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in parts.items():
            zout.writestr(name, data)

    # 全包文本层敏感词零泄露扫描校验
    scan_terms = ["KSOTemplateDocerSaveRecord", "python-docx"]
    if extra_sensitive_terms:
        scan_terms.extend(str(t) for t in extra_sensitive_terms if str(t).strip())
    leak_hits: list[dict[str, str]] = []
    with zipfile.ZipFile(out_p, "r") as zchk:
        for name in zchk.namelist():
            if not (name.endswith(".xml") or name.endswith(".rels")):
                continue
            txt = zchk.read(name).decode("utf-8", "replace")
            for term in scan_terms:
                if term.lower() in txt.lower():
                    leak_hits.append({"part": name, "term": term})

    zotero_fields_after = sum(
        parts[k].decode("utf-8", "replace").count("ZOTERO_ITEM")
        for k in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml")
        if k in parts
    )

    return {
        "ok": len(leak_hits) == 0 and zotero_fields_before == zotero_fields_after,
        "output_path": str(out_p),
        "author_alias": author_alias,
        "core_cleared": core_cleared,
        "app_cleared": app_cleared,
        "custom_removed": custom_removed,
        "zotero_prefs_preserved": zotero_prefs_preserved,
        "zotero_fields_preserved": zotero_fields_after,
        "revisions_anonymized": revisions_anonymized,
        "comments_anonymized": comments_anonymized,
        "people_cleaned": people_cleaned,
        "orphan_media_removed": orphan_media_removed,
        "leak_hits": leak_hits,
    }


# ======================================================================
# 6. 清理中文版 Word 写英文投稿的四类隐藏坑
# ======================================================================

def clean_en_word_traps(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
) -> dict[str, Any]:
    """一键清理中文版 Word 写英文稿的四类隐藏坑（纯 XML，绝不破坏 Zotero 域）。

    1. 移除拉高双倍行距约 30% 的 <w:docGrid/>；
    2. 将非汉字英文 run 上错设的 w:rFonts/@w:hint="eastAsia" 复原为 "default"（防英文弯引号变全角）；
    3. 清除与 w:firstLine="0" 冲突或留在表格单元中的 w:firstLineChars；
    4. 将英文正文（域外）中的直撇号 '（如 author's / don't / students'）统一为弯撇号 ’ (U+2019)。
    """
    src_p, out_p = _ensure_distinct_paths(src_docx, out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源文件不存在: {src_p}")

    with zipfile.ZipFile(src_p, "r") as zin:
        parts = {info.filename: zin.read(info.filename) for info in zin.infolist() if not info.is_dir()}

    doc_grids_removed = 0
    east_asia_hints_fixed = 0
    first_line_chars_cleared = 0
    apostrophes_unified = 0

    for part_name in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml", "word/styles.xml"):
        if part_name not in parts:
            continue
        root = etree.fromstring(parts[part_name])
        changed = False

        # 1. 移除 docGrid
        if part_name == "word/document.xml":
            for grid in list(root.iter(_q("docGrid"))):
                par = grid.getparent()
                if par is not None:
                    par.remove(grid)
                    doc_grids_removed += 1
                    changed = True

        # 2. 清除覆盖 firstLine=0（或位于表格单元格内）的非零 firstLineChars
        for ind in root.iter(_q("ind")):
            flc = ind.get(_q("firstLineChars"))
            if flc is None or flc == "0":
                continue
            fl = ind.get(_q("firstLine"))
            in_table = any(anc.tag == _q("tc") for anc in ind.iterancestors())
            if fl == "0" or in_table:
                del ind.attrib[_q("firstLineChars")]
                if in_table and fl is None:
                    ind.set(_q("firstLine"), "0")
                first_line_chars_cleared += 1
                changed = True

        # 3 & 4. 逐段追踪 fldChar，避免触碰 Zotero 域代码与域结果
        if part_name == "word/styles.xml":
            for rf in root.iter(_q("rFonts")):
                if rf.get(_q("hint")) == "eastAsia":
                    rf.set(_q("hint"), "default")
                    east_asia_hints_fixed += 1
                    changed = True
        else:
            for p in root.iter(_q("p")):
                fld_depth = 0
                for r in p.iter(_q("r")):
                    # 更新域深度
                    has_fld = False
                    for fc in r.findall(_q("fldChar")):
                        has_fld = True
                        ft = fc.get(_q("fldCharType"))
                        if ft == "begin":
                            fld_depth += 1
                        elif ft == "end" and fld_depth > 0:
                            fld_depth -= 1
                    if has_fld or fld_depth > 0:
                        continue
                    if r.find(_q("instrText")) is not None:
                        continue

                    run_text = "".join(t.text or "" for t in r.findall(_q("t")))
                    if run_text and not CJK_RE.search(run_text):
                        rpr = r.find(_q("rPr"))
                        if rpr is not None:
                            rf = rpr.find(_q("rFonts"))
                            if rf is not None and rf.get(_q("hint")) == "eastAsia":
                                rf.set(_q("hint"), "default")
                                east_asia_hints_fixed += 1
                                changed = True

                        # 统一英文单词内部/复数所有格直撇号为弯撇号 U+2019（避开单引号包裹词如 'rights'）
                        for t in r.findall(_q("t")):
                            if not t.text or "'" not in t.text:
                                continue
                            new_t, n1 = re.subn(r"(?<=[A-Za-z])'(?=[A-Za-z])", "\u2019", t.text)
                            n2 = 0
                            def _possessive_repl(m: re.Match[str]) -> str:
                                nonlocal n2
                                word = m.group(1)
                                # 若紧挨词前是开单引号 '，则末尾的 ' 是配对闭单引号，不转为弯撇号
                                start = m.start()
                                if start > 0 and new_t[start - 1] == "'":
                                    return m.group(0)
                                n2 += 1
                                return word + "\u2019"
                            new_t = re.sub(r"\b([A-Za-z]+s)'(?=\s|$|[.,;:?!])", _possessive_repl, new_t)
                            if n1 + n2 > 0:
                                t.text = new_t
                                apostrophes_unified += n1 + n2
                                changed = True

        if changed:
            parts[part_name] = _xml_bytes(root)

    out_p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_p, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in parts.items():
            zout.writestr(name, data)

    return {
        "ok": True,
        "output_path": str(out_p),
        "doc_grids_removed": doc_grids_removed,
        "east_asia_hints_fixed": east_asia_hints_fixed,
        "first_line_chars_cleared": first_line_chars_cleared,
        "apostrophes_unified": apostrophes_unified,
    }


# ======================================================================
# 7. 纯 XML 选择性接受修订（接受删除与格式类修订，可选保留插入红字）
# ======================================================================

def _has_deleted_para_mark(p: etree._Element) -> bool:
    ppr = p.find(_q("pPr"))
    if ppr is None:
        return False
    rpr = ppr.find(_q("rPr"))
    if rpr is None:
        return False
    return rpr.find(_q("del")) is not None


def _remove_para_mark_del(p: etree._Element) -> None:
    ppr = p.find(_q("pPr"))
    if ppr is None:
        return
    rpr = ppr.find(_q("rPr"))
    if rpr is None:
        return
    for d in list(rpr.findall(_q("del"))):
        rpr.remove(d)


def accept_revisions_selective(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    *,
    keep_insertions: bool = True,
) -> dict[str, Any]:
    """在纯 XML 层精准接受删除类与格式类修订，可选保留插入红字（含段落合并与失效脚注定义清理）。"""
    src_p, out_p = _ensure_distinct_paths(src_docx, out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源文件不存在: {src_p}")

    with zipfile.ZipFile(src_p, "r") as zin:
        parts = {info.filename: zin.read(info.filename) for info in zin.infolist() if not info.is_dir()}

    deletions_removed = 0
    format_changes_removed = 0
    para_merges = 0
    insertions_kept = 0
    insertions_unwrapped = 0
    deleted_fn_ids: set[str] = set()
    deleted_en_ids: set[str] = set()

    def _process_tree(root: etree._Element) -> bool:
        nonlocal deletions_removed, format_changes_removed, para_merges, insertions_kept, insertions_unwrapped
        changed = False

        # 1. 移除全部格式修订历史 (*Change)
        for el in list(root.iter()):
            if isinstance(el.tag, str) and el.tag.startswith(W):
                local = el.tag[len(W):]
                if local.endswith("Change") or local == "numberingChange":
                    par = el.getparent()
                    if par is not None:
                        par.remove(el)
                        format_changes_removed += 1
                        changed = True

        # 2. 移除正文删除类修订 (w:del / w:moveFrom / w:delText)，收集被删脚注/尾注引用 ID
        for tag_name in ("del", "moveFrom", "delText"):
            for el in list(root.iter(_q(tag_name))):
                par = el.getparent()
                if par is None:
                    continue
                # 段落标记删除留给步骤 3 做段落合并
                if tag_name == "del" and par.tag == _q("rPr"):
                    gpar = par.getparent()
                    if gpar is not None and gpar.tag == _q("pPr"):
                        continue
                for fnr in el.iter(_q("footnoteReference")):
                    fid = fnr.get(_q("id"))
                    if fid is not None:
                        deleted_fn_ids.add(fid)
                for enr in el.iter(_q("endnoteReference")):
                    eid = enr.get(_q("id"))
                    if eid is not None:
                        deleted_en_ids.add(eid)
                par.remove(el)
                deletions_removed += 1
                changed = True

        # 3. 段落标记删除（pPr/rPr/del）：将后继兄弟段落的非 pPr 内容并入当前段（支持 3+ 段连续链式合并）
        for container in list(root.iter()):
            children = list(container)
            idx = 0
            while idx < len(children):
                ch = children[idx]
                if ch.tag == _q("p") and _has_deleted_para_mark(ch):
                    _remove_para_mark_del(ch)
                    changed = True
                    while idx + 1 < len(children) and children[idx + 1].tag == _q("p"):
                        nxt = children[idx + 1]
                        nxt_also_deleted = _has_deleted_para_mark(nxt)
                        for sub in list(nxt):
                            if sub.tag == _q("pPr"):
                                continue
                            nxt.remove(sub)
                            ch.append(sub)
                        container.remove(nxt)
                        children.pop(idx + 1)
                        para_merges += 1
                        if not nxt_also_deleted:
                            break
                idx += 1

        # 4. 插入类修订：keep_insertions=True 保留，False 展开接受
        for tag_name in ("ins", "moveTo"):
            for el in list(root.iter(_q(tag_name))):
                par = el.getparent()
                if par is None:
                    continue
                if keep_insertions:
                    if not (par.tag == _q("rPr") and par.getparent() is not None and par.getparent().tag == _q("pPr")):
                        insertions_kept += 1
                    continue
                if par.tag == _q("rPr") and par.getparent() is not None and par.getparent().tag == _q("pPr"):
                    par.remove(el)
                    changed = True
                    continue
                pos = list(par).index(el)
                for sub in list(el):
                    el.remove(sub)
                    par.insert(pos, sub)
                    pos += 1
                par.remove(el)
                insertions_unwrapped += 1
                changed = True

        return changed

    for name in list(parts.keys()):
        if not (name.startswith("word/") and name.endswith(".xml")):
            continue
        if name in ("word/styles.xml", "word/settings.xml", "word/fontTable.xml", "word/people.xml"):
            continue
        root = etree.fromstring(parts[name])
        if _process_tree(root):
            parts[name] = _xml_bytes(root)

    # 5. 清理因正文 w:del 接受而失效的孤儿脚注/尾注定义
    orphan_notes_removed = 0
    if "word/document.xml" in parts:
        doc_root = etree.fromstring(parts["word/document.xml"])
        live_fn_ids = {el.get(_q("id")) for el in doc_root.iter(_q("footnoteReference"))}
        live_en_ids = {el.get(_q("id")) for el in doc_root.iter(_q("endnoteReference"))}

        for part_name, item_tag, del_ids, live_ids in (
            ("word/footnotes.xml", "footnote", deleted_fn_ids, live_fn_ids),
            ("word/endnotes.xml", "endnote", deleted_en_ids, live_en_ids),
        ):
            if part_name not in parts or not del_ids:
                continue
            nroot = etree.fromstring(parts[part_name])
            nchanged = False
            for el in list(nroot.findall(_q(item_tag))):
                if el.get(_q("type")) in ("separator", "continuationSeparator", "continuationNotice"):
                    continue
                nid = el.get(_q("id"))
                if nid in del_ids and nid not in live_ids:
                    nroot.remove(el)
                    orphan_notes_removed += 1
                    nchanged = True
            if nchanged:
                parts[part_name] = _xml_bytes(nroot)

    out_p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_p, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in parts.items():
            zout.writestr(name, data)

    return {
        "ok": True,
        "output_path": str(out_p),
        "keep_insertions": keep_insertions,
        "deletions_removed": deletions_removed,
        "format_changes_removed": format_changes_removed,
        "para_merges": para_merges,
        "insertions_kept": insertions_kept,
        "insertions_unwrapped": insertions_unwrapped,
        "orphan_notes_removed": orphan_notes_removed,
    }


# ======================================================================
# 8. 基于 pypdfium2 + Pillow 的 PDF 脚注回读校验与关键页渲染（100% Apache-2.0）
# ======================================================================

def _extract_docx_ordered_footnotes(docx_path: pathlib.Path) -> list[dict[str, str]]:
    """按正文 footnoteReference 出现顺序提取脚注内容（跳过分隔符，正确反转义）。"""
    with zipfile.ZipFile(docx_path, "r") as z:
        names = set(z.namelist())
        if "word/document.xml" not in names or "word/footnotes.xml" not in names:
            return []
        doc_root = etree.fromstring(z.read("word/document.xml"))
        fn_root = etree.fromstring(z.read("word/footnotes.xml"))

    # 跳过修订删除(<w:del>/<w:moveFrom>)内的失效脚注引用，与导出 PDF 视图一致
    def _inside_del(el: etree._Element) -> bool:
        par = el.getparent()
        while par is not None:
            if par.tag in (_q("del"), _q("moveFrom")):
                return True
            par = par.getparent()
        return False

    ref_order = [
        el.get(_q("id"))
        for el in doc_root.iter(_q("footnoteReference"))
        if el.get(_q("id")) and not _inside_del(el)
    ]
    by_id: dict[str, etree._Element] = {}
    for fn in fn_root.findall(_q("footnote")):
        if fn.get(_q("type")) in ("separator", "continuationSeparator", "continuationNotice"):
            continue
        fid = fn.get(_q("id"))
        if fid is not None:
            by_id[fid] = fn

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    seq_idx = 0
    for fid in ref_order:
        if fid in seen or fid not in by_id:
            continue
        seen.add(fid)
        seq_idx += 1
        fn = by_id[fid]
        # 仅取可见文字，跳过域代码 instrText
        chunks: list[str] = []
        fld_stack: list[str] = []
        for elem in fn.iter():
            if elem.tag == _q("fldChar"):
                ft = elem.get(_q("fldCharType"), "")
                if ft == "begin":
                    fld_stack.append("code")
                elif ft == "separate" and fld_stack:
                    fld_stack[-1] = "result"
                elif ft == "end" and fld_stack:
                    fld_stack.pop()
            elif elem.tag == _q("t") and "code" not in fld_stack:
                if elem.text:
                    chunks.append(elem.text)
        txt = html.unescape("".join(chunks)).strip()
        txt = re.sub(r"^[〔〕\[\]\s　]+", "", txt)
        out.append({"seq": str(seq_idx), "id": fid, "text": txt})
    return out


def verify_pdf_footnotes(
    docx_path: str | pathlib.Path,
    pdf_path: str | pathlib.Path,
    probe_len: int = 16,
) -> dict[str, Any]:
    """用 pypdfium2 逐条核验 DOCX 脚注是否完整准确出现在导出 PDF 中，并检测断行页码。"""
    import pypdfium2 as pdfium

    dp = pathlib.Path(docx_path)
    pp = pathlib.Path(pdf_path)
    if not dp.is_file():
        raise FileNotFoundError(f"DOCX 不存在: {dp}")
    if not pp.is_file():
        raise FileNotFoundError(f"PDF 不存在: {pp}")

    notes = _extract_docx_ordered_footnotes(dp)
    raw_pdf = pp.read_bytes()
    page_texts: list[str] = []
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(raw_pdf)
        try:
            page_count = len(pdf)
            for i in range(page_count):
                page = pdf[i]
                tp = page.get_textpage()
                try:
                    page_texts.append(tp.get_text_range() or "")
                finally:
                    tp.close()
                    page.close()
        finally:
            pdf.close()

    full_raw = "\n".join(page_texts)
    # 双向一致剥除空白与六角括号（避免〔美〕类国别标记假阳性）
    pdf_flat = re.sub(r"[\s〔〕]+", "", full_raw)

    matched = 0
    mismatched: list[dict[str, str]] = []
    for item in notes:
        clean_body = re.sub(r"[\s〔〕]+", "", item["text"])
        if not clean_body:
            matched += 1
            continue
        probe = clean_body[: max(6, probe_len)]
        seq = item["seq"]
        if (f"{seq}{probe}" in pdf_flat) or (probe in pdf_flat):
            matched += 1
        else:
            mismatched.append({
                "seq": seq,
                "id": item["id"],
                "expected_probe": probe,
                "text_preview": item["text"][:60],
            })

    # 检测断行页码（如 "第1\n76页"）
    broken_pages = re.findall(r"第\s*\d+\s*[\r\n]+\s*\d+\s*页", full_raw)

    return {
        "ok": len(mismatched) == 0 and len(broken_pages) == 0,
        "pdf_pages": len(page_texts),
        "total_footnotes": len(notes),
        "matched": matched,
        "mismatched": mismatched,
        "broken_page_numbers": broken_pages,
    }


def render_pdf_pages(
    pdf_path: str | pathlib.Path,
    out_dir: str | pathlib.Path,
    pages: Sequence[int] | None = None,
    dpi: int = 150,
) -> list[str]:
    """用 pypdfium2 + Pillow 将 PDF 指定页（1-based，省略则全部页）渲染为 PNG 供视觉复核。"""
    import pypdfium2 as pdfium

    pp = pathlib.Path(pdf_path)
    if not pp.is_file():
        raise FileNotFoundError(f"PDF 不存在: {pp}")
    od = pathlib.Path(out_dir)
    od.mkdir(parents=True, exist_ok=True)

    clamped_dpi = min(300, max(36, int(dpi)))
    scale = float(clamped_dpi) / 72.0
    raw_pdf = pp.read_bytes()
    rendered: list[tuple[int, Any]] = []
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(raw_pdf)
        try:
            total = len(pdf)
            target_pages = list(range(1, total + 1)) if pages is None else [int(x) for x in pages]
            for pno in target_pages:
                if pno < 1 or pno > total:
                    raise IndexError(f"页码越界: {pno}（总页数 {total}）")
                page = pdf[pno - 1]
                bitmap = page.render(scale=scale)
                try:
                    rendered.append((pno, bitmap.to_pil().copy()))
                finally:
                    bitmap.close()
                    page.close()
        finally:
            pdf.close()
    saved: list[str] = []
    for pno, pil_img in rendered:
        out_file = od / f"page_{pno:03d}.png"
        pil_img.save(str(out_file), format="PNG")
        saved.append(str(out_file))
    return saved


def _make_ascii_tempdir(prefix: str = "pp_lo_") -> tuple[str, bool]:
    """在 Windows 下返回保证纯 ASCII 的临时目录路径（避免中文用户名导致 LibreOffice 无响应）。
    返回 (tmpdir, cleanup_root)。"""
    raw = tempfile.mkdtemp(prefix=prefix)
    if sys.platform != "win32":
        return raw, True
    # 若默认临时路径已是纯 ASCII，直接用
    if raw.isascii():
        return raw, True
    # 优先尝试 Win32 8.3 短路径
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(raw, buf, len(buf))
        if n > 0 and buf.value.isascii() and os.path.isdir(buf.value):
            return buf.value, True
    except Exception:
        pass
    # 兜底：尝试当前盘符或 C:\Temp 下的纯 ASCII 临时目录
    drive = os.path.splitdrive(os.path.abspath(raw))[0] or "C:"
    for base in (f"{drive}\\Temp", r"C:\Temp", r"C:\Users\Public"):
        try:
            if os.path.isdir(base) and base.isascii():
                cand = tempfile.mkdtemp(prefix=prefix, dir=base)
                shutil.rmtree(raw, ignore_errors=True)
                return cand, True
        except Exception:
            continue
    return raw, True


def _snapshot_invisible_office_pids() -> set[int]:
    """只读拍取当前 Windows 上无可见顶层窗口的 Word/WPS 进程 PID 快照（零 WMI、零黑窗）。"""
    if sys.platform != "win32":
        return set()
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        u32 = ctypes.windll.user32

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        target_names = {"wps.exe", "winword.exe", "et.exe", "wpp.exe"}
        all_office: set[int] = set()
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap in (0, -1, wintypes.HANDLE(-1).value):
            return set()
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if k32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    if str(pe.szExeFile or "").lower() in target_names:
                        all_office.add(int(pe.th32ProcessID))
                    if not k32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            k32.CloseHandle(snap)
        if not all_office:
            return set()

        visible_pids: set[int] = set()
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd, _lp):
            if u32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    visible_pids.add(int(pid.value))
            return True

        u32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        return all_office - visible_pids
    except Exception:
        return set()


def _cleanup_new_invisible_office_pids(before_pids: set[int]) -> list[int]:
    """仅终止本次 COM 调用期间新增且无任何可见窗口的后台 Office/WPS 自动化僵尸进程，绝不误杀用户文档窗口。"""
    if sys.platform != "win32":
        return []
    after_invisible = _snapshot_invisible_office_pids()
    new_zombies = sorted(after_invisible - set(before_pids or set()))
    cleaned: list[int] = []
    if not new_zombies:
        return cleaned
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        for pid in new_zombies:
            h = k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
            if h:
                try:
                    if k32.TerminateProcess(h, 0):
                        cleaned.append(pid)
                finally:
                    k32.CloseHandle(h)
    except Exception:
        pass
    return cleaned


def _check_anti_overwrite(out_path: pathlib.Path, expected_sha256: str | None) -> None:
    """写回前可选防覆写守卫：目标已存在且内容哈希与预期不符时拒绝静默覆盖。"""
    if not expected_sha256 or not out_path.is_file():
        return
    h = hashlib.sha256(out_path.read_bytes()).hexdigest().lower()
    want = str(expected_sha256).strip().lower()
    if h != want:
        raise ValueError(
            f"目标文件自上次核验后已被外部改动（当前 sha256={h[:12]}，预期={want[:12]}），已拒绝静默覆盖：{out_path}"
        )


def normalize_corner_quotes(text: str) -> str:
    """将中文正文中的外层与内层直角引号（「」→“”，『』→‘’）统一为全角弯引号；含日文假名时保持原样。"""
    s = str(text or "")
    if re.search(r"[\u3040-\u30ff]", s):
        return s
    return s.replace("「", "\u201c").replace("」", "\u201d").replace("『", "\u2018").replace("』", "\u2019")


def convert_docx_to_pdf_libreoffice(
    docx_path: str | pathlib.Path,
    pdf_path: str | pathlib.Path,
    *,
    soffice_bin: str | None = None,
    timeout: int = 90,
) -> dict[str, Any]:
    """使用纯 ASCII 隔离临时路径（兼容中文 Windows 用户名）调用 LibreOffice 无头导出 PDF（强制 CREATE_NO_WINDOW）。"""
    src_p = pathlib.Path(docx_path)
    dst_p = pathlib.Path(pdf_path)
    if not src_p.is_file():
        raise FileNotFoundError(f"DOCX 不存在: {src_p}")

    exe = soffice_bin or shutil.which("soffice")
    if not exe and sys.platform == "win32":
        for cand in (
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        ):
            if os.path.isfile(cand):
                exe = cand
                break
    if not exe:
        return {"ok": False, "engine": "libreoffice", "error": "未找到 LibreOffice (soffice) 可执行文件"}

    tmpdir, _ = _make_ascii_tempdir(prefix="pp_lo_")
    try:
        prof_dir = os.path.join(tmpdir, "prof").replace("\\", "/")
        os.makedirs(prof_dir, exist_ok=True)
        ascii_docx = os.path.join(tmpdir, "input.docx")
        ascii_pdf = os.path.join(tmpdir, "input.pdf")
        log_path = os.path.join(tmpdir, "lo.log")
        shutil.copyfile(src_p, ascii_docx)

        cmd = [
            exe,
            "--headless",
            "--norestore",
            f"-env:UserInstallation=file:///{prof_dir}",
            "--convert-to",
            "pdf",
            "--outdir",
            tmpdir,
            ascii_docx,
        ]
        popen_kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW

        t0 = time.time()
        with open(log_path, "w", encoding="utf-8") as logf:
            proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, **popen_kwargs)
            stable = 0
            last_size = -1
            while time.time() - t0 < timeout:
                if os.path.isfile(ascii_pdf):
                    sz = os.path.getsize(ascii_pdf)
                    if sz > 512 and sz == last_size:
                        stable += 1
                        if stable >= 2:
                            break
                    else:
                        stable = 0
                    last_size = sz
                if proc.poll() is not None and os.path.isfile(ascii_pdf) and os.path.getsize(ascii_pdf) > 512:
                    break
                time.sleep(0.4)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        if not os.path.isfile(ascii_pdf):
            return {"ok": False, "engine": "libreoffice", "error": "LibreOffice 未产出 PDF"}
        data = pathlib.Path(ascii_pdf).read_bytes()
        if data[:5] != b"%PDF-" or b"%%EOF" not in data[-2048:]:
            return {"ok": False, "engine": "libreoffice", "error": "产出的 PDF 头部或尾部校验失败"}
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ascii_pdf, dst_p)
        return {
            "ok": True,
            "engine": "libreoffice",
            "pdf_path": str(dst_p),
            "size_bytes": len(data),
            "elapsed_sec": round(time.time() - t0, 2),
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def convert_docx_to_pdf_word_com(
    docx_path: str | pathlib.Path,
    pdf_path: str | pathlib.Path,
    *,
    with_markup: bool = False,
) -> dict[str, Any]:
    """Windows 下经 Word/WPS COM 只读导出 PDF（支持带修订标记 Item=7，含新增无窗僵尸进程精准清理）。"""
    src_p = pathlib.Path(docx_path).resolve()
    dst_p = pathlib.Path(pdf_path).resolve()
    if not src_p.is_file():
        raise FileNotFoundError(f"DOCX 不存在: {src_p}")
    if sys.platform != "win32":
        return {"ok": False, "engine": "word_com", "available": False, "error": "Word/WPS COM 仅支持 Windows"}
    try:
        import win32com.client  # type: ignore[import-not-found]
    except ImportError:
        return {"ok": False, "engine": "word_com", "available": False, "error": "未安装可选依赖 pywin32"}

    before_pids = _snapshot_invisible_office_pids()
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    app = None
    doc = None
    t0 = time.time()
    pages = None
    words = None
    try:
        app = win32com.client.DispatchEx("Word.Application")
        app.Visible = False
        app.DisplayAlerts = 0
        # ReadOnly=True + AddToRecentFiles=False 绝不写回原稿或污染最近文件与 lastModifiedBy
        doc = app.Documents.Open(str(src_p), ReadOnly=True, AddToRecentFiles=False)
        try:
            pages = int(doc.ComputeStatistics(2))  # wdStatisticPages
            words = int(doc.ComputeStatistics(0))  # wdStatisticWords
        except Exception:
            pass
        # wdExportFormatPDF=17; Item: 0=wdExportDocumentContent, 7=wdExportDocumentWithMarkup
        item_flag = 7 if with_markup else 0
        doc.ExportAsFixedFormat(
            OutputFileName=str(dst_p),
            ExportFormat=17,
            OpenAfterExport=False,
            OptimizeFor=0,
            Range=0,
            Item=item_flag,
        )
        doc.Close(False)
        doc = None
        app.Quit()
        app = None
        if not dst_p.is_file():
            return {"ok": False, "engine": "word_com", "available": True, "error": "Word/WPS COM 未生成 PDF"}
        data = dst_p.read_bytes()
        if data[:5] != b"%PDF-" or b"%%EOF" not in data[-2048:]:
            return {"ok": False, "engine": "word_com", "available": True, "error": "导出 PDF 头尾校验失败"}
        cleaned = _cleanup_new_invisible_office_pids(before_pids)
        return {
            "ok": True,
            "engine": "word_com",
            "available": True,
            "pdf_path": str(dst_p),
            "with_markup": bool(with_markup),
            "pages": pages,
            "words": words,
            "size_bytes": len(data),
            "cleaned_automation_pids": cleaned,
            "elapsed_sec": round(time.time() - t0, 2),
        }
    except Exception as exc:
        return {"ok": False, "engine": "word_com", "available": True, "error": f"Word/WPS COM 导出失败: {exc}"}
    finally:
        if doc is not None:
            try:
                doc.Close(False)
            except Exception:
                pass
        if app is not None:
            try:
                app.Quit()
            except Exception:
                pass
        _cleanup_new_invisible_office_pids(before_pids)


def convert_docx_to_pdf(
    docx_path: str | pathlib.Path,
    pdf_path: str | pathlib.Path,
    *,
    with_markup: bool = False,
    prefer: str = "auto",
    timeout: int = 90,
) -> dict[str, Any]:
    """统一 DOCX→PDF 导出入口：Windows 下优先 Word/WPS COM，失败自动降级纯 ASCII 短路径 LibreOffice。"""
    mode = str(prefer or "auto").strip().lower()
    if mode == "libreoffice":
        return convert_docx_to_pdf_libreoffice(docx_path, pdf_path, timeout=timeout)
    if mode == "word_com":
        return convert_docx_to_pdf_word_com(docx_path, pdf_path, with_markup=with_markup)
    if sys.platform == "win32":
        r = convert_docx_to_pdf_word_com(docx_path, pdf_path, with_markup=with_markup)
        if r.get("ok"):
            return r
        lo = convert_docx_to_pdf_libreoffice(docx_path, pdf_path, timeout=timeout)
        lo["fallback_from_word_com"] = r.get("error") or "unavailable"
        return lo
    return convert_docx_to_pdf_libreoffice(docx_path, pdf_path, timeout=timeout)


def _is_comment_target_xml(part_name: str) -> bool:
    if part_name in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml"):
        return True
    return bool(re.fullmatch(r"word/(?:header|footer)\d*\.xml", part_name, flags=re.I))


def strip_comments(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    *,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """彻底清理 DOCX 批注部件与正文/脚注/尾注/页眉/页脚中的批注引用（lxml 保前缀与 mc:Ignorable；保留 people.xml 防 Word 打开警告，绝不覆盖原稿）。"""
    src_p = pathlib.Path(src_docx)
    out_p = pathlib.Path(out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源 DOCX 不存在: {src_p}")
    if src_p.resolve() == out_p.resolve():
        raise ValueError("out_docx 不能与 src_docx 相同（绝不覆盖原稿）")
    _check_anti_overwrite(out_p, expected_sha256)

    comment_parts = {
        "word/comments.xml",
        "word/commentsExtended.xml",
        "word/commentsIds.xml",
        "word/commentsExtensible.xml",
    }
    comment_basenames = {cp.split("/", 1)[-1].lower() for cp in comment_parts}
    comment_rels_parts = {
        f"word/_rels/{cp.split('/', 1)[-1]}.rels" for cp in comment_parts
    }
    comment_ext_markers = ("commentsExtended", "commentsIds", "commentsExtensible")
    comment_tags = {
        _q("commentRangeStart"),
        _q("commentRangeEnd"),
        _q("commentReference"),
    }

    removed_parts: list[str] = []
    cleaned_parts: list[str] = []
    removed_refs = 0
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src_p, "r") as zin, zipfile.ZipFile(out_p, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            name = item.filename
            if name in comment_parts or name in comment_rels_parts:
                removed_parts.append(name)
                continue
            raw = zin.read(name)
            if _is_comment_target_xml(name):
                root = etree.fromstring(raw)
                part_removed = 0
                for el in list(root.iter()):
                    if el.tag not in comment_tags:
                        continue
                    parent = el.getparent()
                    if parent is None:
                        continue
                    parent.remove(el)
                    removed_refs += 1
                    part_removed += 1
                    # 若移除 commentReference 后所在 <w:r> 不再含内容子节点（空或仅剩 w:rPr），一并移除避免残留空 run
                    if el.tag == _q("commentReference") and parent.tag == _q("r"):
                        remaining = [c for c in parent if isinstance(c.tag, str) and c.tag != _q("rPr")]
                        if not remaining:
                            gparent = parent.getparent()
                            if gparent is not None:
                                gparent.remove(parent)
                if part_removed > 0:
                    cleaned_parts.append(name)
                    raw = _xml_bytes(root)
            elif name.startswith("word/_rels/") and name.endswith(".rels"):
                root = etree.fromstring(raw)
                changed_rel = False
                for ch in list(root):
                    if not isinstance(ch.tag, str):
                        continue
                    rtype = ch.get("Type", "")
                    tgt = ch.get("Target", "")
                    tgt_base = posixpath.basename(tgt.replace("\\", "/")).lower()
                    if (
                        rtype.endswith("/comments")
                        or tgt_base in comment_basenames
                        or any(mk in rtype or mk in tgt for mk in comment_ext_markers)
                    ):
                        root.remove(ch)
                        changed_rel = True
                if changed_rel:
                    raw = _xml_bytes(root)
            elif name == "[Content_Types].xml":
                root = etree.fromstring(raw)
                changed_ct = False
                for ch in list(root):
                    if not isinstance(ch.tag, str):
                        continue
                    pn = (ch.get("PartName") or "").lower()
                    if any(pn.endswith("/" + bn) for bn in comment_basenames):
                        root.remove(ch)
                        changed_ct = True
                if changed_ct:
                    raw = _xml_bytes(root)
            zout.writestr(item, raw)

    return {
        "ok": True,
        "output_path": str(out_p),
        "removed_parts": removed_parts,
        "cleaned_parts": cleaned_parts,
        "removed_refs": removed_refs,
        "preserved_people_xml": True,
    }


def _reconstruct_para_original(p_el: etree._Element) -> tuple[str, list[tuple[str, str]]]:
    """跳过 w:ins 并还原 w:delText，返回 (原始段落文本, 非文本结构签名列表)。"""
    w_ins = _q("ins")
    w_t = _q("t")
    w_del_t = _q("delText")
    w_tab = _q("tab")
    w_br = _q("br")
    w_cr = _q("cr")
    w_txbx = _q("txbxContent")
    w_fn = _q("footnoteReference")
    w_en = _q("endnoteReference")
    w_fld = _q("fldChar")
    w_instr = _q("instrText")
    w_draw = _q("drawing")
    w_pict = _q("pict")
    w_obj = _q("object")
    w_id = _q("id")
    w_fld_type = _q("fldCharType")

    buf: list[str] = []
    struct_sig: list[tuple[str, str]] = []

    def _collect(el: etree._Element) -> None:
        tag = el.tag
        if not isinstance(tag, str):
            return
        if tag in (w_ins, w_txbx):
            return
        if tag in (w_t, w_del_t):
            if el.text:
                buf.append(el.text)
            return
        if tag == w_tab:
            buf.append("\t")
            struct_sig.append(("tab", ""))
            return
        if tag in (w_br, w_cr):
            buf.append("\n")
            struct_sig.append((etree.QName(tag).localname, el.get(_q("type"), "")))
            return
        if tag in (w_fn, w_en):
            struct_sig.append((etree.QName(tag).localname, el.get(w_id, "")))
            return
        if tag == w_fld:
            struct_sig.append(("fldChar", el.get(w_fld_type, "")))
            return
        if tag == w_instr:
            struct_sig.append(("instrText", el.text or ""))
            return
        if tag in (w_draw, w_pict, w_obj):
            struct_sig.append((etree.QName(tag).localname, ""))
            return
        for ch in el:
            _collect(ch)

    for ch in p_el:
        _collect(ch)
    return "".join(buf), struct_sig


def _iter_part_paragraphs_for_verify(xml_bytes: bytes, part_name: str) -> list[etree._Element]:
    root = etree.fromstring(xml_bytes)
    if part_name == "word/document.xml":
        body = root.find(_q("body"))
        return list(body.iter(_q("p"))) if body is not None else []
    item_tag = "endnote" if "endnotes" in part_name else "footnote"
    paras: list[etree._Element] = []
    for item in root.findall(_q(item_tag)):
        if item.get(_q("type")) in ("separator", "continuationSeparator", "continuationNotice"):
            continue
        paras.extend(item.iter(_q("p")))
    return paras


def _reconstruct_original_paragraphs_from_docx(
    docx_path: pathlib.Path,
    *,
    part_name: str = "word/document.xml",
) -> list[str]:
    """跳过 w:ins 并还原 w:delText，重建带修订 DOCX 的原始段落文本序列（供防篡改终极验收）。"""
    with zipfile.ZipFile(docx_path, "r") as z:
        if part_name not in z.namelist():
            return []
        raw = z.read(part_name)
    return [_reconstruct_para_original(p)[0] for p in _iter_part_paragraphs_for_verify(raw, part_name)]


def verify_track_changes_original(
    orig_docx: str | pathlib.Path,
    tracked_docx: str | pathlib.Path,
) -> dict[str, Any]:
    """终极防篡改验收：带修订稿在「跳过 w:ins + 还原 w:delText」后必须与原稿在正文与注释中逐段逐字及非文本结构完全一致。"""
    p1 = pathlib.Path(orig_docx)
    p2 = pathlib.Path(tracked_docx)
    if not p1.is_file() or not p2.is_file():
        raise FileNotFoundError("orig_docx 或 tracked_docx 不存在")

    with zipfile.ZipFile(p1, "r") as z1, zipfile.ZipFile(p2, "r") as z2:
        names1 = set(z1.namelist())
        names2 = set(z2.namelist())
        check_parts = ["word/document.xml"]
        for extra_part in ("word/footnotes.xml", "word/endnotes.xml"):
            if extra_part in names1 or extra_part in names2:
                check_parts.append(extra_part)

        mismatches: list[dict[str, Any]] = []
        paragraphs_orig = 0
        paragraphs_tracked = 0
        for part in check_parts:
            orig_items = (
                [_reconstruct_para_original(p) for p in _iter_part_paragraphs_for_verify(z1.read(part), part)]
                if part in names1
                else []
            )
            rec_items = (
                [_reconstruct_para_original(p) for p in _iter_part_paragraphs_for_verify(z2.read(part), part)]
                if part in names2
                else []
            )
            if part == "word/document.xml":
                paragraphs_orig = len(orig_items)
                paragraphs_tracked = len(rec_items)
            n = max(len(orig_items), len(rec_items))
            for i in range(n):
                a_txt, a_sig = orig_items[i] if i < len(orig_items) else ("<MISSING>", [])
                b_txt, b_sig = rec_items[i] if i < len(rec_items) else ("<MISSING>", [])
                if a_txt != b_txt or a_sig != b_sig:
                    entry: dict[str, Any] = {
                        "part": part,
                        "paragraph": i + 1,
                        "orig": a_txt[:80],
                        "reconstructed": b_txt[:80],
                    }
                    if a_sig != b_sig:
                        entry["struct_mismatch"] = True
                    mismatches.append(entry)

    return {
        "ok": len(mismatches) == 0,
        "paragraphs_orig": paragraphs_orig,
        "paragraphs_tracked": paragraphs_tracked,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:20],
    }


def _max_w_id_in_xml_roots(roots: Sequence[etree._Element]) -> int:
    w_id = _q("id")
    max_id = 0
    for root in roots:
        for el in root.iter():
            if not isinstance(el.tag, str):
                continue
            val = el.get(w_id)
            if val is not None:
                try:
                    num = int(val)
                    if num > max_id:
                        max_id = num
                except ValueError:
                    pass
    return max_id


def _clone_rpr_clean(rpr_orig: etree._Element | None) -> etree._Element | None:
    if rpr_orig is None:
        return None
    c = copy.deepcopy(rpr_orig)
    # 剥离主题字体属性防引号退化
    rf = c.find(_q("rFonts"))
    if rf is not None:
        for attr in list(rf.attrib):
            if attr.endswith("Theme"):
                del rf.attrib[attr]
    return c


def _apply_single_replacement_in_para(
    p: etree._Element,
    old_txt: str,
    new_txt: str,
    *,
    author: str,
    ts: str,
    next_rev_id: int,
    initial_fld_depth: int = 0,
) -> tuple[bool, int]:
    """在单段中执行单次精确片段替换（支持跨 run 拼接，严格避开脚注/尾注/单段及跨段域代码，无损保留同 run 内 tab/br/cr/drawing 等非文本节点）。"""
    w_r = _q("r")
    w_t = _q("t")
    w_rpr = _q("rPr")
    w_del = _q("del")
    w_del_t = _q("delText")
    w_ins = _q("ins")
    w_fld = _q("fldChar")
    transparent_tags = {
        _q("proofErr"),
        _q("bookmarkStart"),
        _q("bookmarkEnd"),
    }
    forbidden_run_children = {
        _q("footnoteReference"),
        _q("endnoteReference"),
        _q("footnoteRef"),
        _q("endnoteRef"),
        _q("instrText"),
        _q("delText"),
        _q("commentReference"),
    }

    # 按段落顺序切分为若干连续可编辑文本组（遇到域代码、脚注/尾注、已有修订、run 内 tab/br/cr/drawing 等即断组）
    groups: list[list[tuple[etree._Element, etree._Element, str]]] = []
    cur_group: list[tuple[etree._Element, etree._Element, str]] = []
    fld_depth = max(0, int(initial_fld_depth))

    def _flush() -> None:
        nonlocal cur_group
        if cur_group:
            groups.append(cur_group)
            cur_group = []

    for ch in list(p):
        if not isinstance(ch.tag, str):
            continue
        if ch.tag in transparent_tags:
            # 拼写波浪线与书签（如 Word 自动写入的 _GoBack）本身无文本，允许跨其匹配并按原顺序原地保留以维持成对合法性
            continue
        if ch.tag != w_r:
            _flush()
            continue

        # 维护 Word 复杂域深度，凡处于 begin..end 之间（含跨段域与结果 runs）均严禁触碰
        fld_chars = ch.findall(w_fld)
        was_in_field = fld_depth > 0
        for fc in fld_chars:
            ft = fc.get(_q("fldCharType"), "")
            if ft == "begin":
                fld_depth += 1
            elif ft == "end":
                fld_depth = max(0, fld_depth - 1)
        if fld_chars or was_in_field or fld_depth > 0:
            _flush()
            continue

        # 含脚注/尾注引注符、域代码、删除文本或批注引用的 run 严禁触碰
        if any(isinstance(sub.tag, str) and sub.tag in forbidden_run_children for sub in ch):
            _flush()
            continue

        # 检查 run 内部子节点：相邻 <w:t> 进入同一连续文本组，遇到 <w:tab/>/<w:br/>/<w:cr/>/<w:drawing> 等即断组但保留原节点
        content_children = [sub for sub in ch if isinstance(sub.tag, str) and sub.tag != w_rpr]
        if not content_children:
            # 仅含 rPr 的空 run 不阻断也不贡献文本
            continue
        for sub in content_children:
            if sub.tag == w_t:
                cur_group.append((ch, sub, sub.text or ""))
            else:
                _flush()
    _flush()

    for grp in groups:
        combined = "".join(item[2] for item in grp)
        pos = combined.find(old_txt)
        if pos < 0:
            continue
        end_pos = pos + len(old_txt)

        # 定位命中区间覆盖的所有 (run, t_el, local_start, local_end, piece_text)
        affected: list[tuple[etree._Element, etree._Element, int, int, str]] = []
        cursor = 0
        for run_el, t_el, txt in grp:
            nxt = cursor + len(txt)
            if nxt > pos and cursor < end_pos:
                ls = max(0, pos - cursor)
                le = min(len(txt), end_pos - cursor)
                affected.append((run_el, t_el, ls, le, txt))
            cursor = nxt
        if not affected:
            continue

        first_run, first_t, first_ls, _, first_txt = affected[0]
        last_run, last_t, _, last_le, last_txt = affected[-1]
        pre = first_txt[:first_ls]
        suf = last_txt[last_le:]

        p_children = list(p)
        start_idx = p_children.index(first_run)
        end_idx = p_children.index(last_run)

        # 保留夹在 first_run..last_run 之间的透明节点（w:proofErr / w:bookmarkStart / w:bookmarkEnd），维持成对合法性
        intervening_transparent = [
            nd for nd in p_children[start_idx + 1:end_idx] if isinstance(nd.tag, str) and nd.tag in transparent_tags
        ]

        # 1. 前置 run：保留 first_run 中位于 first_t 之前的全部非文本/文本子节点（如 tab/br/drawing）+ 切分前缀 pre
        first_rpr = first_run.find(w_rpr)
        first_content = [sub for sub in first_run if isinstance(sub.tag, str) and sub.tag != w_rpr]
        first_t_pos = first_content.index(first_t)
        before_children = first_content[:first_t_pos]

        nodes: list[etree._Element] = []
        if before_children or pre:
            r_pre = etree.Element(w_r)
            cp = _clone_rpr_clean(first_rpr)
            if cp is not None:
                r_pre.append(cp)
            for bc in before_children:
                r_pre.append(copy.deepcopy(bc))
            if pre:
                t_pre = etree.SubElement(r_pre, w_t)
                t_pre.set(XML_SPACE, "preserve")
                t_pre.text = pre
            nodes.append(r_pre)

        for iv in intervening_transparent:
            nodes.append(copy.deepcopy(iv))

        # 2. <w:del>：按各受影响 run 原格式保留 <w:delText>
        rev_id_del = next_rev_id
        next_rev_id += 1
        d_el = etree.Element(
            w_del,
            {
                _q("id"): str(rev_id_del),
                _q("author"): author,
                _q("date"): ts,
            },
        )
        # 将同一 run 内相邻的被删 <w:t> 合并为单 run，跨 run 各自保留原 rPr
        del_runs_grouped: list[tuple[etree._Element, list[str]]] = []
        for run_el, _t_el, ls, le, txt in affected:
            seg = txt[ls:le]
            if not seg:
                continue
            if del_runs_grouped and del_runs_grouped[-1][0] is run_el:
                del_runs_grouped[-1][1].append(seg)
            else:
                del_runs_grouped.append((run_el, [seg]))
        for run_el, segs in del_runs_grouped:
            rd = etree.SubElement(d_el, w_r)
            cp = _clone_rpr_clean(run_el.find(w_rpr))
            if cp is not None:
                rd.append(cp)
            dt = etree.SubElement(rd, w_del_t)
            dt.set(XML_SPACE, "preserve")
            dt.text = "".join(segs)
        nodes.append(d_el)

        # 3. <w:ins>（非纯删除时插入，继承首个命中 run 的格式）
        if new_txt:
            rev_id_ins = next_rev_id
            next_rev_id += 1
            i_el = etree.Element(
                w_ins,
                {
                    _q("id"): str(rev_id_ins),
                    _q("author"): author,
                    _q("date"): ts,
                },
            )
            ri = etree.SubElement(i_el, w_r)
            cp = _clone_rpr_clean(first_rpr)
            if cp is not None:
                ri.append(cp)
            it = etree.SubElement(ri, w_t)
            it.set(XML_SPACE, "preserve")
            it.text = new_txt
            nodes.append(i_el)

        # 4. 后置 run：切分后缀 suf + 保留 last_run 中位于 last_t 之后的全部子节点（如 tab/br/cr/drawing/后续 w:t）
        last_rpr = last_run.find(w_rpr)
        last_content = [sub for sub in last_run if isinstance(sub.tag, str) and sub.tag != w_rpr]
        last_t_pos = last_content.index(last_t)
        after_children = last_content[last_t_pos + 1:]

        if suf or after_children:
            r_suf = etree.Element(w_r)
            cp = _clone_rpr_clean(last_rpr)
            if cp is not None:
                r_suf.append(cp)
            if suf:
                t_suf = etree.SubElement(r_suf, w_t)
                t_suf.set(XML_SPACE, "preserve")
                t_suf.text = suf
            for ac in after_children:
                r_suf.append(copy.deepcopy(ac))
            nodes.append(r_suf)

        # 原位替换 p[start_idx : end_idx + 1]
        for old_nd in p_children[start_idx:end_idx + 1]:
            p.remove(old_nd)
        for offset, nd in enumerate(nodes):
            p.insert(start_idx + offset, nd)
        return True, next_rev_id

    return False, next_rev_id


def apply_track_changes(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    replacements: list[dict[str, str]],
    *,
    author: str = "Reviewer",
    date: str | None = None,
    expected_sha256: str | None = None,
    target: str = "body",
) -> dict[str, Any]:
    """在 DOCX 副本中以规范 OOXML 修订痕迹（w:del / w:ins）执行精确片段替换（lxml 保前缀与 mc:Ignorable；支持跨 run 与非文本子节点保留；动态递增 w:id；可选 target=body/footnotes/endnotes/all），并自动通过原文反向重建验收。"""
    src_p = pathlib.Path(src_docx)
    out_p = pathlib.Path(out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源 DOCX 不存在: {src_p}")
    if src_p.resolve() == out_p.resolve():
        raise ValueError("out_docx 不能与 src_docx 相同（绝不覆盖原稿）")
    _check_anti_overwrite(out_p, expected_sha256)
    if not replacements:
        raise ValueError("replacements 不能为空")
    tgt_mode = str(target or "body").strip().lower()
    if tgt_mode not in ("body", "footnotes", "endnotes", "all"):
        raise ValueError(f"不支持的 target: {target!r}（可选 body / footnotes / endnotes / all）")

    ts = date or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    with zipfile.ZipFile(src_p, "r") as zin:
        infos = zin.infolist()
        parts = {info.filename: zin.read(info.filename) for info in infos if not info.is_dir()}

    if tgt_mode == "body":
        target_parts = ["word/document.xml"] if "word/document.xml" in parts else []
    elif tgt_mode == "footnotes":
        target_parts = ["word/footnotes.xml"] if "word/footnotes.xml" in parts else []
    elif tgt_mode == "endnotes":
        target_parts = ["word/endnotes.xml"] if "word/endnotes.xml" in parts else []
    else:
        target_parts = [p for p in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml") if p in parts]

    # 扫描包内全部核心 word/*.xml 已有 w:id，动态计算下一个无碰撞修订 ID
    id_scan_roots: list[etree._Element] = []
    parsed_targets: dict[str, etree._Element] = {}
    for pname, raw_b in parts.items():
        if pname in target_parts:
            r = etree.fromstring(raw_b)
            parsed_targets[pname] = r
            id_scan_roots.append(r)
        elif pname in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml", "word/comments.xml") or re.fullmatch(
            r"word/(?:header|footer)\d*\.xml", pname, flags=re.I
        ):
            try:
                id_scan_roots.append(etree.fromstring(raw_b))
            except Exception:
                pass

    next_rev_id = _max_w_id_in_xml_roots(id_scan_roots) + 1
    applied = 0
    modified_parts: set[str] = set()

    def _collect_story_paras_with_fld_depth(story_root: etree._Element) -> list[tuple[etree._Element, int]]:
        """按文档流收集故事容器内全部 <w:p> 及其入口处的跨段复杂域深度（w:txbxContent 独立起算，跳过 w:del 内已删域界标）。"""
        w_p = _q("p")
        w_fld = _q("fldChar")
        w_fld_type = _q("fldCharType")
        w_txbx = _q("txbxContent")
        w_del = _q("del")
        out: list[tuple[etree._Element, int]] = []
        depth = 0

        def _update_depth_in_para(p_el: etree._Element, cur_depth: int) -> int:
            d = cur_depth

            def _scan(node: etree._Element) -> None:
                nonlocal d
                for ch in node:
                    if not isinstance(ch.tag, str) or ch.tag in (w_txbx, w_del):
                        continue
                    if ch.tag == w_fld:
                        ft = ch.get(w_fld_type, "")
                        if ft == "begin":
                            d += 1
                        elif ft == "end":
                            d = max(0, d - 1)
                    else:
                        _scan(ch)

            _scan(p_el)
            return d

        def _walk(container: etree._Element) -> None:
            nonlocal depth
            for ch in container:
                if not isinstance(ch.tag, str):
                    continue
                if ch.tag == w_txbx:
                    out.extend(_collect_story_paras_with_fld_depth(ch))
                    continue
                if ch.tag == w_p:
                    out.append((ch, depth))
                    depth = _update_depth_in_para(ch, depth)
                    # 段落内嵌文本框作为独立故事从 depth=0 起算
                    for txbx in ch.iter(w_txbx):
                        # 避免重复遍历嵌套在更外层 txbx 中的 txbx
                        anc = txbx.getparent()
                        nested_in_txbx = False
                        while anc is not None and anc is not ch:
                            if anc.tag == w_txbx:
                                nested_in_txbx = True
                                break
                            anc = anc.getparent()
                        if not nested_in_txbx:
                            out.extend(_collect_story_paras_with_fld_depth(txbx))
                    continue
                _walk(ch)

        _walk(story_root)
        return out

    target_paras_by_part: dict[str, list[tuple[etree._Element, int]]] = {}
    for pname in target_parts:
        root = parsed_targets[pname]
        if pname == "word/document.xml":
            body = root.find(_q("body"))
            target_paras_by_part[pname] = _collect_story_paras_with_fld_depth(body) if body is not None else []
        else:
            item_tag = "endnote" if "endnotes" in pname else "footnote"
            plist: list[tuple[etree._Element, int]] = []
            for item in root.findall(_q(item_tag)):
                if item.get(_q("type")) in ("separator", "continuationSeparator", "continuationNotice"):
                    continue
                plist.extend(_collect_story_paras_with_fld_depth(item))
            target_paras_by_part[pname] = plist

    for rep in replacements:
        old_txt = str(rep.get("old") or "")
        new_txt = str(rep.get("new") or "")
        if not old_txt or old_txt == new_txt:
            continue
        done_this = False
        for pname in target_parts:
            for p, entry_fld_depth in target_paras_by_part[pname]:
                matched, next_rev_id = _apply_single_replacement_in_para(
                    p,
                    old_txt,
                    new_txt,
                    author=author,
                    ts=ts,
                    next_rev_id=next_rev_id,
                    initial_fld_depth=entry_fld_depth,
                )
                if matched:
                    applied += 1
                    modified_parts.add(pname)
                    done_this = True
                    break
            if done_this:
                break

    out_p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_p, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in infos:
            if info.is_dir():
                continue
            if info.filename in modified_parts:
                zout.writestr(info, _xml_bytes(parsed_targets[info.filename]))
            else:
                zout.writestr(info, parts[info.filename])

    verify = verify_track_changes_original(src_p, out_p)
    return {
        "ok": verify["ok"],
        "output_path": str(out_p),
        "applied_count": applied,
        "target": tgt_mode,
        "original_reconstruct_verify": verify,
    }


_CN_NOTE_PUNCTS = set("。，、；：！？")
_EN_NOTE_PUNCTS_BEFORE_CLOSER = set(".,;:!?")
_CLOSING_QUOTES_BRACKETS = set("”’）)」』】\"']")
_EN_ABBREV_MULTI_DOT_RE = re.compile(r"(?:^|[^A-Za-z])(?:[A-Za-z]{1,2}\.){2,}$")
_EN_ABBREV_SINGLE_DOT_RE = re.compile(
    r"(?:^|[^A-Za-z])(?:et\s+al|op\.\s*cit|loc\.\s*cit|ibid|etc|supra|infra|vs|v|"
    r"No|Nos|Vol|Vols|Art|Arts|Sec|Secs|Para|Paras|Ch|Ed|Eds|Rev|Inc|Corp|Ltd|Co|"
    r"Prof|Dr|Mr|Mrs|Ms|Jr|Sr|pp|p|ff|cf|viz|ca|approx|"
    r"Jan|Feb|Mar|Apr|Aug|Sept|Sep|Oct|Nov|Dec)\.$",
    flags=re.I,
)


def _trailing_punct_cluster_len(text: str, *, prefix_context: str = "") -> int:
    """计算注码前待移位的末尾标点簇长度。

    规则：
      - 末尾为中文句读标点（。，、；：！？）→ 返回 1；
      - 末尾为一个或多个右引号/右括号（”’）)」』】"']），且其紧前字符为中/英文句读标点 → 返回完整标点+右引号/括号簇长度；
        但紧前为英文省略号（..）或英文/法学缩写（如 U.S. / et al. / e.g. / No. / pp.）时不拆分缩写，返回 0；
      - 其余情况（如无标点的右引号 “概念”[1]、或英文缩写 U.S.[1]）→ 返回 0（不误移）。
    """
    if not text:
        return 0
    end = len(text)
    pos = end
    while pos > 0 and text[pos - 1] in _CLOSING_QUOTES_BRACKETS:
        pos -= 1
    has_closers = pos < end
    if pos == 0:
        return 0
    punct_ch = text[pos - 1]
    if has_closers:
        if punct_ch in _CN_NOTE_PUNCTS:
            return end - (pos - 1)
        if punct_ch in _EN_NOTE_PUNCTS_BEFORE_CLOSER:
            if punct_ch == ".":
                before_closer = prefix_context + text[:pos]
                if before_closer.endswith(".."):
                    return 0
                if _EN_ABBREV_MULTI_DOT_RE.search(before_closer) or _EN_ABBREV_SINGLE_DOT_RE.search(before_closer):
                    return 0
            return end - (pos - 1)
        return 0
    if punct_ch in _CN_NOTE_PUNCTS:
        return 1
    return 0


def move_note_refs_before_punct(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    *,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """修正 DOCX 正文中位于句读标点（含紧随标点后的中英文右引号/右括号如 。” / 。） / 。’ / ？” / ！” / .) / ."）之后的错位脚注/尾注引注符，跨透明节点（bookmarkStart/End、proofErr）安全移回标点簇之前。"""
    src_p = pathlib.Path(src_docx)
    out_p = pathlib.Path(out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源 DOCX 不存在: {src_p}")
    if src_p.resolve() == out_p.resolve():
        raise ValueError("out_docx 不能与 src_docx 相同（绝不覆盖原稿）")
    _check_anti_overwrite(out_p, expected_sha256)

    w_r = _q("r")
    w_t = _q("t")
    w_fn = _q("footnoteReference")
    w_en = _q("endnoteReference")
    w_rpr = _q("rPr")
    w_fld = _q("fldChar")
    w_instr = _q("instrText")
    w_del_t = _q("delText")
    note_ref_tags = {w_fn, w_en}
    transparent_tags = {
        _q("bookmarkStart"),
        _q("bookmarkEnd"),
        _q("proofErr"),
        _q("permStart"),
        _q("permEnd"),
        _q("commentRangeStart"),
        _q("commentRangeEnd"),
    }

    def _is_note_ref_run(el: etree._Element) -> bool:
        return el.tag == w_r and (el.find(w_fn) is not None or el.find(w_en) is not None)

    def _is_empty_run(el: etree._Element) -> bool:
        if el.tag != w_r or _is_note_ref_run(el):
            return False
        content = [c for c in el if isinstance(c.tag, str) and c.tag != w_rpr]
        if not content:
            return True
        return all(c.tag == w_t and not (c.text or "") for c in content)

    def _trailing_t_nodes_of_run(el: etree._Element) -> tuple[list[etree._Element], bool]:
        if el.tag != w_r:
            return [], True
        if el.find(w_fld) is not None or el.find(w_instr) is not None or el.find(w_del_t) is not None:
            return [], True
        content = [c for c in el if isinstance(c.tag, str) and c.tag != w_rpr]
        if not content or content[-1].tag != w_t:
            return [], True
        t_list: list[etree._Element] = []
        has_prior_barrier = False
        for c in reversed(content):
            if c.tag == w_t:
                if c.text:
                    t_list.append(c)
            else:
                has_prior_barrier = True
                break
        t_list.reverse()
        return t_list, has_prior_barrier

    def _collect_tail_entries_and_prefix(
        children: list[etree._Element],
        prev_start_idx: int,
        in_run_prefix: tuple[etree._Element, list[etree._Element]] | None = None,
    ) -> tuple[list[tuple[etree._Element, etree._Element]], str]:
        """收集紧邻注码前的连续尾部 <w:t> 节点列表，并在需要辨识英文缩写时向前窥探额外前文上下文。"""
        tail_entries: list[tuple[etree._Element, etree._Element]] = []
        stop_before_prev_runs = False
        can_peek_earlier = True
        first_run_idx = prev_start_idx

        if in_run_prefix is not None:
            run_el, pre_nodes = in_run_prefix
            local_t: list[etree._Element] = []
            local_barrier = False
            for c in reversed(pre_nodes):
                if c.tag == w_t:
                    if c.text:
                        local_t.append(c)
                else:
                    local_barrier = True
                    break
            for t_el in local_t:
                tail_entries.append((run_el, t_el))
            joined_local = "".join(t.text or "" for t in reversed(local_t))
            if local_barrier:
                stop_before_prev_runs = True
                can_peek_earlier = False
            elif any(ch not in _CLOSING_QUOTES_BRACKETS for ch in joined_local):
                stop_before_prev_runs = True

        j = prev_start_idx
        if not stop_before_prev_runs:
            while j >= 0:
                cand = children[j]
                if not isinstance(cand.tag, str) or cand.tag in transparent_tags or _is_empty_run(cand):
                    j -= 1
                    continue
                t_nodes, has_barrier = _trailing_t_nodes_of_run(cand)
                if not t_nodes:
                    can_peek_earlier = False
                    break
                for t_el in reversed(t_nodes):
                    tail_entries.append((cand, t_el))
                joined_cand = "".join(t.text or "" for t in t_nodes)
                first_run_idx = j - 1
                if has_barrier:
                    can_peek_earlier = False
                    break
                if any(ch not in _CLOSING_QUOTES_BRACKETS for ch in joined_cand):
                    break
                j -= 1

        tail_entries.reverse()
        combined = "".join(t.text or "" for _, t in tail_entries)
        # 若末尾含英文点号+右引号/括号（如跨 run 的 U.S + .)），向前再窥探少量上下文防误拆缩写
        prefix_ctx = ""
        if combined and any(ch in _CLOSING_QUOTES_BRACKETS for ch in combined) and "." in combined and can_peek_earlier:
            ctx_parts: list[str] = []
            ctx_len = 0
            k = first_run_idx
            while k >= 0 and ctx_len < 24:
                cand = children[k]
                if not isinstance(cand.tag, str) or cand.tag in transparent_tags or _is_empty_run(cand):
                    k -= 1
                    continue
                t_nodes, has_barrier = _trailing_t_nodes_of_run(cand)
                if not t_nodes:
                    break
                piece = "".join(t.text or "" for t in t_nodes)
                ctx_parts.append(piece)
                ctx_len += len(piece)
                if has_barrier:
                    break
                k -= 1
            ctx_parts.reverse()
            prefix_ctx = "".join(ctx_parts)[-24:]
        return tail_entries, prefix_ctx

    def _build_split_run(src_run: etree._Element, content_nodes: list[etree._Element]) -> etree._Element:
        nr = etree.Element(w_r)
        rpr = src_run.find(w_rpr)
        if rpr is not None:
            nr.append(copy.deepcopy(rpr))
        for nd in content_nodes:
            nr.append(copy.deepcopy(nd))
        return nr

    moved = 0
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src_p, "r") as zin, zipfile.ZipFile(out_p, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            raw = zin.read(item.filename)
            if item.filename == "word/document.xml":
                root = etree.fromstring(raw)
                for p in root.iter(_q("p")):
                    idx = 0
                    fld_depth = 0
                    while True:
                        children = list(p)
                        if idx >= len(children):
                            break
                        cur = children[idx]
                        if not isinstance(cur.tag, str):
                            idx += 1
                            continue
                        if cur.tag == w_r:
                            fcs = cur.findall(w_fld)
                            if fcs:
                                for fc in fcs:
                                    ft = fc.get(_q("fldCharType"), "")
                                    if ft == "begin":
                                        fld_depth += 1
                                    elif ft == "end":
                                        fld_depth = max(0, fld_depth - 1)
                                idx += 1
                                continue
                        if fld_depth > 0 or not _is_note_ref_run(cur):
                            idx += 1
                            continue
                        if cur.find(w_instr) is not None or cur.find(w_del_t) is not None:
                            idx += 1
                            continue

                        cur_content = [c for c in cur if isinstance(c.tag, str) and c.tag != w_rpr]
                        is_pure_note_run = len(cur_content) == 1 and cur_content[0].tag in note_ref_tags

                        if not is_pure_note_run:
                            # 混合 run（同 <w:r> 内并存 <w:t> 与 <w:footnoteReference> 等）：
                            # 逐个检查其中的注码，仅在确实需要移位时才原位拆分该 run，避免误把前句句号跨本 run 正文搬走
                            split_done = False
                            for npos, nd in enumerate(cur_content):
                                if nd.tag not in note_ref_tags:
                                    continue
                                pre_nodes = cur_content[:npos]
                                cand_entries, cand_prefix = _collect_tail_entries_and_prefix(
                                    children, idx - 1, in_run_prefix=(cur, pre_nodes)
                                )
                                if not cand_entries:
                                    continue
                                cand_tail = "".join(t.text or "" for _, t in cand_entries)
                                if _trailing_punct_cluster_len(cand_tail, prefix_context=cand_prefix) <= 0:
                                    continue
                                # 确认需要移位：先将混合 run 拆分为 [pre_run?, pure_note_run, post_run?] 再交由纯注码逻辑处理
                                post_nodes = cur_content[npos + 1:]
                                repl_runs: list[etree._Element] = []
                                note_offset = 0
                                if pre_nodes:
                                    repl_runs.append(_build_split_run(cur, pre_nodes))
                                    note_offset = 1
                                repl_runs.append(_build_split_run(cur, [nd]))
                                if post_nodes:
                                    repl_runs.append(_build_split_run(cur, post_nodes))
                                p.remove(cur)
                                for off, nr in enumerate(repl_runs):
                                    p.insert(idx + off, nr)
                                idx = idx + note_offset
                                split_done = True
                                break
                            if split_done:
                                continue
                            idx += 1
                            continue

                        # 纯注码 run：向前回溯跳过透明节点收集连续尾部文本 run
                        tail_entries, prefix_ctx = _collect_tail_entries_and_prefix(children, idx - 1)
                        if not tail_entries:
                            idx += 1
                            continue

                        combined_tail = "".join(t.text or "" for _, t in tail_entries)
                        cluster_len = _trailing_punct_cluster_len(combined_tail, prefix_context=prefix_ctx)
                        if cluster_len <= 0:
                            idx += 1
                            continue

                        # 从末尾 run 逆向剥离 cluster_len 个字符，按原顺序与各自格式重建标点簇 run 插到注码之后
                        rem = cluster_len
                        moved_runs: list[etree._Element] = []
                        runs_to_drop: list[etree._Element] = []
                        for run_el, t_el in reversed(tail_entries):
                            if rem <= 0:
                                break
                            txt = t_el.text or ""
                            take = min(rem, len(txt))
                            seg = txt[len(txt) - take:]
                            left = txt[:len(txt) - take]
                            t_el.text = left
                            if left and (left[0].isspace() or left[-1].isspace()):
                                t_el.set(XML_SPACE, "preserve")
                            if not left:
                                # 若剥离后该 run 已无任何内容，记录待清理；否则仅移除空 <w:t> 保留其前置 tab/br 等节点
                                run_el.remove(t_el)
                                remaining_content = [c for c in run_el if isinstance(c.tag, str) and c.tag != w_rpr]
                                if not remaining_content and run_el not in runs_to_drop:
                                    runs_to_drop.append(run_el)

                            punct_r = etree.Element(w_r)
                            rpr = run_el.find(w_rpr)
                            if rpr is not None:
                                punct_r.append(copy.deepcopy(rpr))
                            pt = etree.SubElement(punct_r, w_t)
                            pt.set(XML_SPACE, "preserve")
                            pt.text = seg
                            moved_runs.append(punct_r)
                            rem -= take

                        moved_runs.reverse()
                        for r_drop in runs_to_drop:
                            p.remove(r_drop)

                        cur_pos = list(p).index(cur)
                        for offset, pr in enumerate(moved_runs):
                            p.insert(cur_pos + 1 + offset, pr)

                        moved += 1
                        # 跳过刚插入的标点簇 run，下一个位置即原 cur 之后的下一个节点（可顺势处理连续注码）
                        idx = cur_pos + 1 + len(moved_runs)
                if moved > 0:
                    raw = _xml_bytes(root)
            zout.writestr(item, raw)

    return {"ok": True, "output_path": str(out_p), "moved_count": moved}
