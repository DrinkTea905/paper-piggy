# -*- coding: utf-8 -*-
"""
PaperPiggy 全平台 Zotero 活域引注闭环（100% Apache-2.0 合规）

三层架构：
  1. 只读与核对层（跨平台，零 Word/WPS 依赖，仅用 lxml）：
     - check_fields()            : 检查 ZOTERO_ITEM/ZOTERO_BIBL、拼接 ZOTERO_PREF、未刷新 {Citation}、
                                   非负分隔符 ID 撞号风险与域结构配平
     - export_footnotes()        : 按正文出现顺序逐条导出脚注文本与 Zotero 活域结构化映射
     - diff_fields()             : 严格按单域 citationID 逐域比对（彻底修复同段多域合并误报），
                                   报告 added / removed / target_changed / text_changed / unchanged
  2. 写入与定稿层（永不覆盖原稿，源/目标同路径直接抛错）：
     - insert_fields()           : 经 Zotero 本地只读 API 取真实 CSL-JSON，按锚点句注入规范 5-run 活域，
                                   支持 footnote / inline / endnote，自动迁离 WPS 非负分隔符 ID 防撞号
     - convert_plain_footnotes() : 整篇纯文本脚注原地转为 Zotero 活域（保留纯文本说明、支持复合多文献域、
                                   支持多段脚注、不耦合六角括号或固定字号手术）
     - unify_note_punctuation()  : Unlink 后中英混排注尾标点统一（内置硬安全闸：发现 ZOTERO_ITEM 立即中止；
                                   三层非汉字尾串判定；未改部件逐字节守恒校验）
  3. 刷新层（跨平台直连 Zotero 本体 + 可选 Windows COM 补充）：
     - refresh_direct_http()     : 无需 Word/WPS，直连 Zotero HTTPIntegrationClient（/connector/document/execCommand），
                                   仅在请求体内存态传 fieldType="Http"（原稿 custom.xml 的 fieldType="Field" 逐字节不动），
                                   分跑 rtf 与 html 两趟合并回写，保留斜体等 run 格式
     - refresh_via_office_com()  : 可选 Windows COM 补充路线（惰性导入 pywin32，无环境时优雅降级）
"""

from __future__ import annotations

import copy
import html
import json
import os
import pathlib
import random
import re
import shutil
import string
import sys
import time
import uuid
import zipfile
from html.parser import HTMLParser
from typing import Any, Sequence
from urllib.parse import urlsplit

import requests
from lxml import etree

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
XML_NS = "http://www.w3.org/XML/1998/namespace"

W = f"{{{W_NS}}}"
XML_SPACE = f"{{{XML_NS}}}space"

DEFAULT_ZOTERO_API = "http://127.0.0.1:23119"
CSL_SCHEMA = "https://github.com/citation-style-language/schema/raw/master/csl-citation.json"
PLACEHOLDER = "{Citation}"

_DOC_NAMESPACES = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
)

_FULLWIDTH_STOP = set("，。；：！？、《》（）【】“”‘’「」『』〔〕〈〉…—·　")
_MIN_WESTERN_TAIL = 4


def _q(tag: str, ns: str = W_NS) -> str:
    return f"{{{ns}}}{tag}"


def _xml_bytes(root: etree._Element) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _ensure_distinct_paths(src: str | pathlib.Path, dst: str | pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    s = pathlib.Path(src).resolve()
    d = pathlib.Path(dst).resolve()
    if s == d:
        raise ValueError(f"拒绝覆盖源文件，输出路径必须与源文件不同: {s}")
    return s, d


def _validate_local_zotero_api(zotero_api: str) -> str:
    """校验 Zotero 本地接口地址，仅允许本机 http://127.0.0.1[:port] 或 http://localhost[:port]，防 SSRF。"""
    raw = str(zotero_api or DEFAULT_ZOTERO_API).strip().rstrip("/")
    parsed = urlsplit(raw)
    if (parsed.scheme != "http"
            or parsed.hostname not in ("127.0.0.1", "localhost")
            or parsed.username or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise ValueError(
            f"Zotero 本地接口地址仅允许 http://127.0.0.1[:端口] 或 http://localhost[:端口]，已拒绝：{zotero_api!r}"
        )
    return raw


def _make_local_session() -> requests.Session:
    """构造绕过系统代理（如 HTTP_PROXY）的本地 requests.Session。"""
    sess = requests.Session()
    sess.trust_env = False
    return sess


def _read_zip_parts(path: pathlib.Path) -> tuple[list[zipfile.ZipInfo], dict[str, bytes]]:
    with zipfile.ZipFile(path, "r") as zin:
        infos = zin.infolist()
        parts = {info.filename: zin.read(info.filename) for info in infos if not info.is_dir()}
    return infos, parts


def _write_zip_parts(path: pathlib.Path, parts: dict[str, bytes], order_hint: list[zipfile.ZipInfo] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    written: set[str] = set()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zout:
        if order_hint:
            for info in order_hint:
                if info.filename in parts:
                    zout.writestr(info.filename, parts[info.filename])
                    written.add(info.filename)
        for name, data in parts.items():
            if name not in written:
                zout.writestr(name, data)


# ======================================================================
# 底层 OOXML 域解析器（严格按单域切分，支持同段多域）
# ======================================================================

def _extract_zotero_pref(custom_xml_bytes: bytes | None) -> dict[str, Any]:
    """拼接 docProps/custom.xml 中的 ZOTERO_PREF_* 分片，提取样式与 noteType。"""
    if not custom_xml_bytes:
        return {"has_pref": False, "raw": "", "style_id": None, "note_type": None, "field_type": None}
    try:
        root = etree.fromstring(custom_xml_bytes)
    except Exception:
        return {"has_pref": False, "raw": "", "style_id": None, "note_type": None, "field_type": None}

    chunks: list[tuple[int, str]] = []
    for prop in list(root):
        pname = prop.get("name", "")
        if pname.startswith("ZOTERO_PREF"):
            m = re.search(r"(\d+)$", pname)
            order = int(m.group(1)) if m else 0
            chunks.append((order, "".join(prop.itertext())))
    if not chunks:
        return {"has_pref": False, "raw": "", "style_id": None, "note_type": None, "field_type": None}

    chunks.sort(key=lambda x: x[0])
    raw = html.unescape("".join(t for _, t in chunks))
    if "&lt;" in raw and "<data" not in raw:
        raw = html.unescape(raw)

    style_id = None
    note_type = None
    field_type = None

    # 支持 XML 格式（v3）与 JSON 格式（v4）
    s = raw.strip()
    if s.startswith("{"):
        try:
            j = json.loads(s)
            style_id = (j.get("style") or {}).get("styleID") or j.get("styleID")
            prefs = j.get("prefs") or {}
            if "noteType" in prefs:
                note_type = int(prefs["noteType"])
            field_type = prefs.get("fieldType")
        except Exception:
            pass
    else:
        ms = re.search(r'<style[^>]*\bid="([^"]+)"', raw)
        if ms:
            style_id = ms.group(1)
        mn = re.search(r'name="noteType"\s+value="(\d+)"', raw)
        if mn:
            note_type = int(mn.group(1))
        mf = re.search(r'name="fieldType"\s+value="([^"]+)"', raw)
        if mf:
            field_type = mf.group(1)

    return {
        "has_pref": True,
        "raw": raw,
        "style_id": style_id,
        "note_type": note_type,
        "field_type": field_type,
    }


def _pref_with_http_field_type(raw_pref: str, session_id: str | None = None) -> str:
    """仅在内存中将 ZOTERO_PREF 的 fieldType 替换为 Http，并可注入临时 session id 隔离不同刷新趟（绝不写回 custom.xml）。"""
    s = raw_pref.strip()
    if s.startswith("{"):
        try:
            j = json.loads(s)
            j.setdefault("prefs", {})["fieldType"] = "Http"
            if session_id:
                j["sessionID"] = session_id
            return json.dumps(j, ensure_ascii=False)
        except Exception:
            return raw_pref
    out = raw_pref
    if re.search(r'name="fieldType"\s+value="[^"]+"', out):
        out = re.sub(r'(name="fieldType"\s+value=")[^"]+(")', r'\1Http\2', out, count=1)
    elif "<prefs>" in out:
        out = out.replace("<prefs>", '<prefs><pref name="fieldType" value="Http"/>', 1)
    if session_id:
        if re.search(r'<session\s+id="[^"]*"', out):
            out = re.sub(r'(<session\s+id=")[^"]*(")', rf'\g<1>{session_id}\2', out, count=1)
        elif "<data " in out:
            out = re.sub(r'(<data\b[^>]*>)', rf'\1<session id="{session_id}"/>', out, count=1)
    return out


def _parse_csl_json_from_code(code: str) -> dict[str, Any] | None:
    m = re.search(r"CSL_CITATION\s*(\{.*\})", code, flags=re.S)
    if not m:
        return None
    blob = m.group(1).strip()
    try:
        obj, _ = json.JSONDecoder().raw_decode(blob)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _extract_item_targets(csl_obj: dict[str, Any] | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """提取单域的 (uris_tuple, item_keys_tuple)。"""
    if not csl_obj:
        return (), ()
    uris: list[str] = []
    keys: list[str] = []
    for it in csl_obj.get("citationItems") or []:
        u_list = it.get("uris") or []
        if u_list:
            u0 = str(u_list[0])
            uris.append(u0)
            keys.append(u0.rsplit("/", 1)[-1])
        elif it.get("id") is not None:
            keys.append(str(it["id"]))
    return tuple(uris), tuple(keys)


def _iter_fields_in_element(container: etree._Element) -> list[dict[str, Any]]:
    """在指定 XML 容器（段落或脚注/尾注）中严格按单域边界提取所有 Word 复杂域。

    返回列表每项包含：
      - kind: "item" | "bibl" | "other"
      - code: 完整 instrText 拼接字符串
      - display_text: separate..end 之间的可见纯文本
      - begin_run / separate_run / end_run / code_runs / result_runs: lxml 元素引用
      - csl_json: 解析后的 CSL_CITATION dict（仅 kind=="item"）
    """
    fields: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []

    w_r = _q("r")
    w_fld = _q("fldChar")
    w_fld_type = _q("fldCharType")
    w_instr = _q("instrText")
    w_t = _q("t")

    for r in container.iter(w_r):
        has_fld_char = False
        added_to_result = False
        for ch in r:
            tag = ch.tag
            if tag == w_fld:
                has_fld_char = True
                ft = ch.get(w_fld_type, "")
                if ft == "begin":
                    stack.append({
                        "phase": "code",
                        "code_parts": [],
                        "text_parts": [],
                        "begin_run": r,
                        "separate_run": None,
                        "end_run": None,
                        "code_runs": [],
                        "result_runs": [],
                    })
                elif ft == "separate" and stack:
                    stack[-1]["phase"] = "result"
                    stack[-1]["separate_run"] = r
                elif ft == "end" and stack:
                    cur = stack.pop()
                    cur["end_run"] = r
                    code_str = "".join(cur["code_parts"])
                    disp_str = "".join(cur["text_parts"])
                    if "ZOTERO_ITEM" in code_str:
                        kind = "item"
                        csl_obj = _parse_csl_json_from_code(code_str)
                    elif "ZOTERO_BIBL" in code_str:
                        kind = "bibl"
                        csl_obj = None
                    else:
                        kind = "other"
                        csl_obj = None
                    fields.append({
                        "kind": kind,
                        "code": code_str,
                        "display_text": disp_str,
                        "csl_json": csl_obj,
                        "begin_run": cur["begin_run"],
                        "separate_run": cur["separate_run"],
                        "end_run": cur["end_run"],
                        "code_runs": cur["code_runs"],
                        "result_runs": cur["result_runs"],
                    })
            elif tag == w_instr and stack and stack[-1]["phase"] == "code":
                top = stack[-1]
                if not top["code_runs"] or top["code_runs"][-1] is not r:
                    top["code_runs"].append(r)
                top["code_parts"].append(ch.text or "")
            elif tag == w_t and stack and stack[-1]["phase"] == "result":
                top = stack[-1]
                if not top["result_runs"] or top["result_runs"][-1] is not r:
                    top["result_runs"].append(r)
                added_to_result = True
                top["text_parts"].append(ch.text or "")

        if not has_fld_char and not added_to_result and stack and stack[-1]["phase"] == "result":
            stack[-1]["result_runs"].append(r)

    return fields


def _collect_all_zotero_fields(parts: dict[str, bytes]) -> list[dict[str, Any]]:
    """按文档阅读顺序收集全部 Zotero 域（正文内嵌、脚注、尾注）。"""
    collected: list[dict[str, Any]] = []
    if "word/document.xml" not in parts:
        return collected

    doc_root = etree.fromstring(parts["word/document.xml"])

    # 1. 正文内嵌域
    for p_idx, p in enumerate(doc_root.iter(_q("p"))):
        for f in _iter_fields_in_element(p):
            if f["kind"] in ("item", "bibl"):
                collected.append({
                    **f,
                    "part": "word/document.xml",
                    "note_id": None,
                    "note_index": 0,
                    "para_index": p_idx,
                })

    # 2. 脚注域（严格按正文 footnoteReference 出现顺序，noteIndex=1..N）
    if "word/footnotes.xml" in parts:
        fn_root = etree.fromstring(parts["word/footnotes.xml"])
        fn_by_id = {
            fn.get(_q("id")): fn
            for fn in fn_root.findall(_q("footnote"))
            if fn.get(_q("type")) not in ("separator", "continuationSeparator", "continuationNotice")
        }
        ref_order = [r.get(_q("id")) for r in doc_root.iter(_q("footnoteReference")) if r.get(_q("id"))]
        seen: set[str] = set()
        seq_no = 0
        for fid in ref_order:
            if fid in seen or fid not in fn_by_id:
                continue
            seen.add(fid)
            seq_no += 1
            for f in _iter_fields_in_element(fn_by_id[fid]):
                if f["kind"] in ("item", "bibl"):
                    collected.append({
                        **f,
                        "part": "word/footnotes.xml",
                        "note_id": fid,
                        "note_index": seq_no,
                    })

    # 3. 尾注域（严格按正文 endnoteReference 出现顺序）
    if "word/endnotes.xml" in parts:
        en_root = etree.fromstring(parts["word/endnotes.xml"])
        en_by_id = {
            en.get(_q("id")): en
            for en in en_root.findall(_q("endnote"))
            if en.get(_q("type")) not in ("separator", "continuationSeparator", "continuationNotice")
        }
        en_order = [r.get(_q("id")) for r in doc_root.iter(_q("endnoteReference")) if r.get(_q("id"))]
        seen_e: set[str] = set()
        seq_no = 0
        for eid in en_order:
            if eid in seen_e or eid not in en_by_id:
                continue
            seen_e.add(eid)
            seq_no += 1
            for f in _iter_fields_in_element(en_by_id[eid]):
                if f["kind"] in ("item", "bibl"):
                    collected.append({
                        **f,
                        "part": "word/endnotes.xml",
                        "note_id": eid,
                        "note_index": seq_no,
                    })

    return collected


# ======================================================================
# 1. 只读核对层：check_fields / export_footnotes / diff_fields
# ======================================================================

def check_fields(docx_path: str | pathlib.Path) -> dict[str, Any]:
    """跨平台只读体检：统计 Zotero 域、ZOTERO_PREF、未刷新占位符与非负分隔符 ID 风险。"""
    p = pathlib.Path(docx_path)
    if not p.is_file():
        raise FileNotFoundError(f"DOCX 不存在: {p}")

    _, parts = _read_zip_parts(p)
    pref = _extract_zotero_pref(parts.get("docProps/custom.xml"))
    all_fields = _collect_all_zotero_fields(parts)

    by_part: dict[str, dict[str, int]] = {}
    field_balance_errors: list[str] = []
    separator_risks: list[dict[str, Any]] = []

    for part_name in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml"):
        if part_name not in parts:
            continue
        root = etree.fromstring(parts[part_name])
        b_cnt = s_cnt = e_cnt = 0
        for fc in root.iter(_q("fldChar")):
            ft = fc.get(_q("fldCharType"))
            if ft == "begin":
                b_cnt += 1
            elif ft == "separate":
                s_cnt += 1
            elif ft == "end":
                e_cnt += 1
        if not (b_cnt == e_cnt and s_cnt <= b_cnt):
            field_balance_errors.append(f"{part_name}: begin={b_cnt}, separate={s_cnt}, end={e_cnt}")

        part_items = sum(1 for f in all_fields if f["part"] == part_name and f["kind"] == "item")
        part_bibls = sum(1 for f in all_fields if f["part"] == part_name and f["kind"] == "bibl")
        by_part[part_name] = {
            "item_fields": part_items,
            "bibl_fields": part_bibls,
            "fld_begin": b_cnt,
            "fld_separate": s_cnt,
            "fld_end": e_cnt,
        }

        if part_name in ("word/footnotes.xml", "word/endnotes.xml"):
            item_tag = "footnote" if "footnotes" in part_name else "endnote"
            for el in root.findall(_q(item_tag)):
                ntype = el.get(_q("type"), "")
                if ntype in ("separator", "continuationSeparator", "continuationNotice"):
                    nid = el.get(_q("id"), "")
                    try:
                        if int(nid) >= 0:
                            separator_risks.append({
                                "part": part_name,
                                "type": ntype,
                                "id": nid,
                                "detail": f"{part_name} 的 {ntype} 占用了非负 ID={nid}，扩充注释时存在撞号风险",
                            })
                    except ValueError:
                        pass

    unrefreshed_placeholders: list[dict[str, Any]] = []
    display_mismatches: list[dict[str, Any]] = []
    for f in all_fields:
        if f["kind"] != "item":
            continue
        csl = f["csl_json"] or {}
        cid = csl.get("citationID", "")
        props = csl.get("properties") or {}
        disp = f["display_text"]
        plain = props.get("plainCitation")
        if PLACEHOLDER in disp or props.get("formattedCitation") == PLACEHOLDER or plain == PLACEHOLDER:
            unrefreshed_placeholders.append({
                "part": f["part"],
                "note_id": f["note_id"],
                "citation_id": cid,
                "display_text": disp,
            })
        elif isinstance(plain, str) and plain and disp != plain:
            display_mismatches.append({
                "part": f["part"],
                "note_id": f["note_id"],
                "citation_id": cid,
                "plain_citation": plain,
                "display_text": disp,
            })

    total_items = sum(1 for f in all_fields if f["kind"] == "item")
    total_bibls = sum(1 for f in all_fields if f["kind"] == "bibl")
    ok = (
        len(field_balance_errors) == 0
        and len(unrefreshed_placeholders) == 0
        and (pref["has_pref"] if (total_items + total_bibls) > 0 else True)
    )

    return {
        "ok": ok,
        "file": str(p),
        "total_item_fields": total_items,
        "total_bibl_fields": total_bibls,
        "by_part": by_part,
        "zotero_pref": {
            "has_pref": pref["has_pref"],
            "style_id": pref["style_id"],
            "note_type": pref["note_type"],
            "field_type": pref["field_type"],
        },
        "unrefreshed_placeholders": unrefreshed_placeholders,
        "separator_risks": separator_risks,
        "field_balance_errors": field_balance_errors,
        "display_mismatches": display_mismatches,
    }


def export_footnotes(
    docx_path: str | pathlib.Path,
    *,
    note_kind: str = "footnote",
) -> list[dict[str, Any]]:
    """按正文出现顺序逐条导出脚注（或尾注）可见文字与 Zotero 活域结构化映射。"""
    if note_kind not in ("footnote", "endnote"):
        raise ValueError("note_kind 必须为 footnote 或 endnote")
    p = pathlib.Path(docx_path)
    if not p.is_file():
        raise FileNotFoundError(f"DOCX 不存在: {p}")

    _, parts = _read_zip_parts(p)
    part_name = "word/endnotes.xml" if note_kind == "endnote" else "word/footnotes.xml"
    ref_tag = "endnoteReference" if note_kind == "endnote" else "footnoteReference"
    item_tag = "endnote" if note_kind == "endnote" else "footnote"
    mark_tag = "endnoteRef" if note_kind == "endnote" else "footnoteRef"

    if "word/document.xml" not in parts or part_name not in parts:
        return []

    doc_root = etree.fromstring(parts["word/document.xml"])
    notes_root = etree.fromstring(parts[part_name])

    by_id = {
        el.get(_q("id")): el
        for el in notes_root.findall(_q(item_tag))
        if el.get(_q("type")) not in ("separator", "continuationSeparator", "continuationNotice")
    }
    order = [r.get(_q("id")) for r in doc_root.iter(_q(ref_tag)) if r.get(_q("id"))]

    exported: list[dict[str, Any]] = []
    seen: set[str] = set()
    seq_no = 0
    for nid in order:
        if nid in seen or nid not in by_id:
            continue
        seen.add(nid)
        seq_no += 1
        note_el = by_id[nid]

        para_plain_list: list[str] = []
        para_annot_list: list[str] = []
        segments: list[dict[str, Any]] = []
        zfields: list[dict[str, Any]] = []

        for p_el in note_el.findall(_q("p")):
            stack: list[dict[str, Any]] = []
            plain_buf: list[str] = []
            annot_buf: list[str] = []
            cur_text_seg: list[str] = []

            def _flush_text_seg() -> None:
                if cur_text_seg:
                    tval = "".join(cur_text_seg)
                    segments.append({"type": "text", "text": tval})
                    cur_text_seg.clear()

            for r in p_el.iter(_q("r")):
                for ch in r:
                    local = etree.QName(ch).localname
                    if local == "fldChar":
                        ft = ch.get(_q("fldCharType"))
                        if ft == "begin":
                            if not stack:
                                _flush_text_seg()
                            stack.append({"phase": "code", "code": [], "res": []})
                        elif ft == "separate" and stack:
                            stack[-1]["phase"] = "result"
                        elif ft == "end" and stack:
                            cur = stack.pop()
                            if not stack:
                                code_str = "".join(cur["code"])
                                res_str = "".join(cur["res"])
                                plain_buf.append(res_str)
                                csl = _parse_csl_json_from_code(code_str)
                                if csl and "ZOTERO_ITEM" in code_str:
                                    items_info = []
                                    bits = []
                                    for ci in csl.get("citationItems") or []:
                                        uri = (ci.get("uris") or [""])[0]
                                        key = uri.rsplit("/", 1)[-1] if uri else str(ci.get("id", ""))
                                        loc = ci.get("locator", "")
                                        pre = ci.get("prefix", "")
                                        suf = ci.get("suffix", "")
                                        items_info.append({
                                            "key": key,
                                            "uri": uri,
                                            "locator": loc,
                                            "label": ci.get("label", ""),
                                            "prefix": pre,
                                            "suffix": suf,
                                        })
                                        bits.append(
                                            f"{key}@{loc}"
                                            + (f"|pre={pre}" if pre else "")
                                            + (f"|suf={suf}" if suf else "")
                                        )
                                    zf = {
                                        "citation_id": csl.get("citationID", ""),
                                        "items": items_info,
                                        "text": res_str,
                                    }
                                    zfields.append(zf)
                                    segments.append({"type": "zotero", **zf})
                                    annot_buf.append(f"⟦Z:{';'.join(bits)}|{res_str}⟧")
                                else:
                                    segments.append({"type": "field", "code": code_str.strip()[:60], "text": res_str})
                                    annot_buf.append(f"⟦F:{res_str}⟧")
                    elif local == "instrText" and stack and stack[-1]["phase"] == "code":
                        stack[-1]["code"].append(ch.text or "")
                    elif local == "t":
                        val = ch.text or ""
                        if stack:
                            if stack[-1]["phase"] == "result":
                                stack[-1]["res"].append(val)
                        else:
                            plain_buf.append(val)
                            annot_buf.append(val)
                            cur_text_seg.append(val)
                    elif local == "tab" and not stack:
                        plain_buf.append("\t")
                        annot_buf.append("\t")
                        cur_text_seg.append("\t")
                    elif local == mark_tag and not stack:
                        annot_buf.append("#")

            _flush_text_seg()
            para_plain_list.append("".join(plain_buf))
            para_annot_list.append("".join(annot_buf))

        exported.append({
            "index": seq_no,
            "id": nid,
            "kind": note_kind,
            "text": "\n".join(para_plain_list).strip(),
            "annotated": " ¶ ".join(para_annot_list),
            "segments": segments,
            "zotero_fields": zfields,
        })

    return exported


def _index_zotero_items_by_citation_id(docx_path: pathlib.Path) -> dict[str, dict[str, Any]]:
    """严格按单个 Zotero 域的 citationID 建索引（彻底杜绝同段多域合并误报）。"""
    _, parts = _read_zip_parts(docx_path)
    all_fields = _collect_all_zotero_fields(parts)
    indexed: dict[str, dict[str, Any]] = {}
    unnamed_seq = 0
    for f in all_fields:
        if f["kind"] != "item":
            continue
        csl = f["csl_json"] or {}
        cid = csl.get("citationID")
        if not cid:
            unnamed_seq += 1
            cid = f"__unnamed_{f['part']}_{f['note_id']}_{unnamed_seq}"
        uris, keys = _extract_item_targets(csl)
        indexed[str(cid)] = {
            "citation_id": str(cid),
            "uris": uris,
            "item_keys": keys,
            "display_text": f["display_text"].strip(),
            "part": f["part"],
            "note_id": f["note_id"],
            "note_index": f["note_index"],
        }
    return indexed


def diff_fields(
    before_docx: str | pathlib.Path,
    after_docx: str | pathlib.Path,
) -> dict[str, Any]:
    """严格按单域 citationID 逐域比对两份 DOCX 的 Zotero 活域变动。

    removed 或 target_changed 非空时返回 ok=False 阻断交付。
    """
    bp = pathlib.Path(before_docx)
    ap = pathlib.Path(after_docx)
    if not bp.is_file():
        raise FileNotFoundError(f"改前文件不存在: {bp}")
    if not ap.is_file():
        raise FileNotFoundError(f"改后文件不存在: {ap}")

    a = _index_zotero_items_by_citation_id(bp)
    b = _index_zotero_items_by_citation_id(ap)

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    target_changed: list[dict[str, Any]] = []
    text_changed: list[dict[str, Any]] = []
    unchanged: list[str] = []

    for cid, rec in b.items():
        if cid not in a:
            added.append(rec)

    for cid, rec_a in a.items():
        if cid not in b:
            removed.append(rec_a)
            continue
        rec_b = b[cid]
        if rec_a["uris"] != rec_b["uris"] or rec_a["item_keys"] != rec_b["item_keys"]:
            target_changed.append({
                "citation_id": cid,
                "before_uris": rec_a["uris"],
                "after_uris": rec_b["uris"],
                "before_keys": rec_a["item_keys"],
                "after_keys": rec_b["item_keys"],
                "before_text": rec_a["display_text"],
                "after_text": rec_b["display_text"],
            })
        elif rec_a["display_text"] != rec_b["display_text"]:
            text_changed.append({
                "citation_id": cid,
                "item_keys": rec_a["item_keys"],
                "before_text": rec_a["display_text"],
                "after_text": rec_b["display_text"],
            })
        else:
            unchanged.append(cid)

    ok = len(removed) == 0 and len(target_changed) == 0
    return {
        "ok": ok,
        "before_count": len(a),
        "after_count": len(b),
        "added": added,
        "removed": removed,
        "target_changed": target_changed,
        "text_changed": text_changed,
        "unchanged": unchanged,
        "summary": {
            "added": len(added),
            "removed": len(removed),
            "target_changed": len(target_changed),
            "text_changed": len(text_changed),
            "unchanged": len(unchanged),
        },
    }


# ======================================================================
# 2. Zotero 本地只读 API 客户端与活域 XML 构造器
# ======================================================================

def zotero_ping(zotero_api: str = DEFAULT_ZOTERO_API, timeout: float = 5.0) -> bool:
    """探活 Zotero 本地只读 API（绕过系统代理）。"""
    base = _validate_local_zotero_api(zotero_api)
    sess = _make_local_session()
    try:
        r = sess.get(f"{base}/api/users/0/items/top?limit=1", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def fetch_library_id(zotero_api: str = DEFAULT_ZOTERO_API, timeout: float = 15.0) -> str:
    base = _validate_local_zotero_api(zotero_api)
    sess = _make_local_session()
    r = sess.get(f"{base}/api/users/0/items/top?limit=1", timeout=timeout)
    r.raise_for_status()
    data = r.json()
    if not data:
        return "0"
    return str(data[0]["library"]["id"])


def fetch_csl_item(
    key: str,
    zotero_api: str = DEFAULT_ZOTERO_API,
    timeout: float = 15.0,
) -> tuple[dict[str, Any], str]:
    """从 Zotero 本地只读 API 取真实 CSL-JSON 与题名。"""
    base = _validate_local_zotero_api(zotero_api)
    sess = _make_local_session()
    r = sess.get(f"{base}/api/users/0/items/{key}?include=data,csljson", timeout=timeout)
    r.raise_for_status()
    it = r.json()
    cj = it.get("csljson")
    if isinstance(cj, str):
        cj = json.loads(cj)
    if isinstance(cj, list):
        cj = cj[0] if cj else None
    if not isinstance(cj, dict):
        raise RuntimeError(f"条目 {key} 缺少合法 CSL-JSON")
    return cj, str((it.get("data") or {}).get("title", ""))


def _random_citation_id() -> str:
    return "".join(random.choice(string.ascii_letters + string.digits) for _ in range(8))


def build_citation_code(
    cite_entries: list[dict[str, Any]],
    *,
    library_id: str,
    note_index: int,
    citation_id: str | None = None,
) -> tuple[str, str]:
    """构造规范的 ADDIN ZOTERO_ITEM CSL_CITATION 域代码（两端统一写 {Citation} 防触发弹窗）。"""
    citems: list[dict[str, Any]] = []
    for idx, entry in enumerate(cite_entries, 1):
        key = str(entry["key"])
        csl = copy.deepcopy(entry["csl"])
        csl["id"] = idx
        item: dict[str, Any] = {
            "id": idx,
            "uris": [f"http://zotero.org/users/{library_id}/items/{key}"],
            "itemData": csl,
        }
        if entry.get("locator"):
            item["locator"] = str(entry["locator"])
            item["label"] = str(entry.get("label") or "page")
        if entry.get("prefix"):
            item["prefix"] = str(entry["prefix"])
        if entry.get("suffix"):
            item["suffix"] = str(entry["suffix"])
        citems.append(item)

    cid = citation_id or _random_citation_id()
    payload = {
        "citationID": cid,
        "properties": {
            "formattedCitation": PLACEHOLDER,
            "plainCitation": PLACEHOLDER,
            "noteIndex": int(note_index),
        },
        "citationItems": citems,
        "schema": CSL_SCHEMA,
    }
    return cid, " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(payload, ensure_ascii=False) + " "


def build_field_runs(
    code: str,
    *,
    placeholder: str = PLACEHOLDER,
    template_rpr: etree._Element | None = None,
) -> list[etree._Element]:
    """构造规范的 5-run Word 复杂域（begin / instrText / separate / text / end）。"""
    def _el(tag: str, **attrs: str) -> etree._Element:
        e = etree.Element(_q(tag))
        for k, v in attrs.items():
            e.set(_q(k), v)
        return e

    def _run_with_rpr() -> etree._Element:
        r = etree.Element(_q("r"))
        if template_rpr is not None:
            r.append(copy.deepcopy(template_rpr))
        return r

    r1 = _run_with_rpr()
    r1.append(_el("fldChar", fldCharType="begin"))

    r2 = _run_with_rpr()
    instr = etree.SubElement(r2, _q("instrText"))
    instr.set(XML_SPACE, "preserve")
    instr.text = code

    r3 = _run_with_rpr()
    r3.append(_el("fldChar", fldCharType="separate"))

    r4 = _run_with_rpr()
    if template_rpr is None:
        rpr = etree.SubElement(r4, _q("rPr"))
        rf = etree.SubElement(rpr, _q("rFonts"))
        rf.set(_q("hint"), "eastAsia")
    t4 = etree.SubElement(r4, _q("t"))
    t4.set(XML_SPACE, "preserve")
    t4.text = placeholder

    r5 = _run_with_rpr()
    r5.append(_el("fldChar", fldCharType="end"))
    return [r1, r2, r3, r4, r5]


# ======================================================================
# 3. 写入层：安全分隔符迁移 / insert_fields / convert_plain_footnotes / unify_note_punctuation
# ======================================================================

def _ensure_notes_part_exists(
    parts: dict[str, bytes],
    *,
    note_kind: str,
) -> None:
    """若文档尚无 word/footnotes.xml 或 word/endnotes.xml，创建最小合规部件并完成注册。"""
    is_en = note_kind == "endnote"
    part_name = "word/endnotes.xml" if is_en else "word/footnotes.xml"
    root_tag = "endnotes" if is_en else "footnotes"
    item_tag = "endnote" if is_en else "footnote"
    rel_target = "endnotes.xml" if is_en else "footnotes.xml"
    rel_type = (
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes"
        if is_en
        else "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"
    )
    content_type = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"
        if is_en
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"
    )

    if part_name not in parts:
        parts[part_name] = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<w:{root_tag} {_DOC_NAMESPACES}>'
            f'<w:{item_tag} w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:{item_tag}>'
            f'<w:{item_tag} w:type="continuationSeparator" w:id="-2"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:{item_tag}>'
            f'</w:{root_tag}>'
        ).encode("utf-8")

    if "[Content_Types].xml" in parts:
        ct = etree.fromstring(parts["[Content_Types].xml"])
        ov_path = "/" + part_name
        if not any(el.get("PartName") == ov_path for el in ct.findall(f"{{{CT_NS}}}Override")):
            ov = etree.SubElement(ct, f"{{{CT_NS}}}Override")
            ov.set("PartName", ov_path)
            ov.set("ContentType", content_type)
            parts["[Content_Types].xml"] = _xml_bytes(ct)

    rels_key = "word/_rels/document.xml.rels"
    if rels_key in parts:
        rr = etree.fromstring(parts[rels_key])
        if not any(el.get("Target") == rel_target for el in rr.findall(f"{{{REL_PKG_NS}}}Relationship")):
            nums = [
                int(m.group(1))
                for el in rr.findall(f"{{{REL_PKG_NS}}}Relationship")
                for m in [re.fullmatch(r"rId(\d+)", el.get("Id", ""))]
                if m
            ]
            rel = etree.SubElement(rr, f"{{{REL_PKG_NS}}}Relationship")
            rel.set("Id", f"rId{(max(nums) + 1) if nums else 1}")
            rel.set("Type", rel_type)
            rel.set("Target", rel_target)
            parts[rels_key] = _xml_bytes(rr)


def _migrate_non_negative_separators(
    notes_root: etree._Element,
    settings_root: etree._Element | None,
    *,
    note_kind: str,
) -> list[dict[str, str]]:
    """扩充脚注/尾注前，自动将 WPS 等占用的非负分隔符 ID（如 30/31）迁离至 -1/-2，防止撞号。"""
    item_tag = "endnote" if note_kind == "endnote" else "footnote"
    pr_tag = "endnotePr" if note_kind == "endnote" else "footnotePr"
    migrated: list[dict[str, str]] = []
    old_to_new: dict[str, str] = {}

    next_neg = -1
    existing_neg = set()
    for el in notes_root.findall(_q(item_tag)):
        try:
            v = int(el.get(_q("id"), "0"))
            if v < 0:
                existing_neg.add(v)
        except ValueError:
            pass

    for el in notes_root.findall(_q(item_tag)):
        ntype = el.get(_q("type"), "")
        if ntype not in ("separator", "continuationSeparator", "continuationNotice"):
            continue
        old_id = el.get(_q("id"), "")
        try:
            old_num = int(old_id)
        except ValueError:
            continue
        if old_num >= 0:
            while next_neg in existing_neg:
                next_neg -= 1
            new_id = str(next_neg)
            existing_neg.add(next_neg)
            el.set(_q("id"), new_id)
            old_to_new[old_id] = new_id
            migrated.append({"type": ntype, "old_id": old_id, "new_id": new_id})

    if migrated and settings_root is not None:
        pr = settings_root.find(_q(pr_tag))
        if pr is not None:
            for item in pr.findall(_q(item_tag)):
                cur_id = item.get(_q("id"), "")
                if cur_id in old_to_new:
                    item.set(_q("id"), old_to_new[cur_id])
    return migrated


def _renumber_notes(
    doc_root: etree._Element,
    notes_root: etree._Element,
    new_pairs: list[tuple[etree._Element, etree._Element]],
    *,
    note_kind: str,
) -> None:
    """按正文中引用出现顺序，将全部脚注/尾注 ID 严格重排为 1..N（保留分隔符在前）。"""
    ref_tag = "endnoteReference" if note_kind == "endnote" else "footnoteReference"
    item_tag = "endnote" if note_kind == "endnote" else "footnote"

    body = doc_root.find(_q("body"))
    refs = list(body.iter(_q(ref_tag))) if body is not None else []

    # 先给新注释临时极小负 ID 防碰撞
    tmp = -10000
    for ref_el, note_el in new_pairs:
        ref_el.set(_q("id"), str(tmp))
        note_el.set(_q("id"), str(tmp))
        tmp -= 1

    by_id: dict[str, etree._Element] = {}
    seps: list[etree._Element] = []
    for el in notes_root.findall(_q(item_tag)):
        if el.get(_q("type")) in ("separator", "continuationSeparator", "continuationNotice"):
            seps.append(el)
        else:
            by_id[el.get(_q("id"), "")] = el

    order: list[tuple[str, etree._Element]] = []
    seen: set[str] = set()
    for ref_el in refs:
        nid = ref_el.get(_q("id"), "")
        if nid in by_id and nid not in seen:
            seen.add(nid)
            order.append((nid, ref_el))

    id_map = {old_id: str(i) for i, (old_id, _) in enumerate(order, 1)}
    for ref_el in refs:
        old_id = ref_el.get(_q("id"), "")
        if old_id in id_map:
            ref_el.set(_q("id"), id_map[old_id])
    for old_id, note_el in by_id.items():
        if old_id in id_map:
            new_id = id_map[old_id]
            note_el.set(_q("id"), new_id)
            # 同步更新注释内 Zotero 域代码中的 properties.noteIndex
            for f in _iter_fields_in_element(note_el):
                if f["kind"] == "item" and f.get("csl_json"):
                    instr_nodes = [
                        ins
                        for cr in (f.get("code_runs") or [])
                        for ins in cr.findall(_q("instrText"))
                    ]
                    if not instr_nodes:
                        continue
                    cj = copy.deepcopy(f["csl_json"])
                    props = cj.get("properties")
                    if not isinstance(props, dict):
                        props = {}
                        cj["properties"] = props
                    props["noteIndex"] = int(new_id)
                    new_json = json.dumps(cj, ensure_ascii=False)
                    raw_code = f.get("code") or ""
                    new_code: str | None = None
                    m_csl = re.search(r"CSL_CITATION\s*", raw_code)
                    if m_csl:
                        jstart = m_csl.end()
                        try:
                            _, jend = json.JSONDecoder().raw_decode(raw_code, jstart)
                            new_code = raw_code[:jstart] + new_json + raw_code[jend:]
                        except Exception:
                            new_code = None
                    if new_code is None:
                        new_code = " ADDIN ZOTERO_ITEM CSL_CITATION " + new_json + " "
                    instr_nodes[0].text = new_code
                    instr_nodes[0].set(XML_SPACE, "preserve")
                    for extra in instr_nodes[1:]:
                        extra.text = ""

    ordered_notes = [by_id[old_id] for old_id, _ in order]
    for el in list(notes_root.findall(_q(item_tag))):
        notes_root.remove(el)
    for el in seps + ordered_notes:
        notes_root.append(el)


def _para_visible_text_map(p: etree._Element) -> tuple[str, list[tuple[int, int, etree._Element]]]:
    """拼出段落可见文本（屏蔽 fldChar code 区间），并记录每个 <w:t> 对应的字符区间。"""
    chunks: list[tuple[int, int, etree._Element]] = []
    pos = 0
    fld_stack: list[str] = []
    for elem in p.iter():
        if elem.tag == _q("fldChar"):
            ft = elem.get(_q("fldCharType"), "")
            if ft == "begin":
                fld_stack.append("code")
            elif ft == "separate" and fld_stack:
                fld_stack[-1] = "result"
            elif ft == "end" and fld_stack:
                fld_stack.pop()
        elif elem.tag == _q("t") and "code" not in fld_stack:
            s = elem.text or ""
            chunks.append((pos, pos + len(s), elem))
            pos += len(s)
    return "".join(c[2].text or "" for c in chunks), chunks


def _split_run_after(t_el: etree._Element, offset: int) -> etree._Element:
    """在 t_el 的 offset 字符处切开所在 <w:r>，返回应在其后插入新节点的 <w:r>。"""
    text = t_el.text or ""
    run = t_el.getparent()
    if offset >= len(text):
        return run
    head, tail = text[:offset], text[offset:]
    t_el.text = head
    t_el.set(XML_SPACE, "preserve")

    new_run = copy.deepcopy(run)
    # 清除新 run 中的非文本标记元素（如 footnoteReference），仅保留 rPr 与切出的尾段 <w:t>
    for ch in list(new_run):
        if ch.tag not in (_q("rPr"), _q("t")):
            new_run.remove(ch)
    t_nodes = new_run.findall(_q("t"))
    for extra_t in t_nodes[1:]:
        new_run.remove(extra_t)
    if t_nodes:
        t_nodes[0].text = tail
        t_nodes[0].set(XML_SPACE, "preserve")
    run.addnext(new_run)
    return run


def insert_fields(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    specs: dict[str, Any] | Sequence[dict[str, Any]],
    *,
    zotero_api: str = DEFAULT_ZOTERO_API,
    require_pref: bool = True,
) -> dict[str, Any]:
    """按正文锚点句向 DOCX 副本注入规范 5-run Zotero 活域（支持 footnote / inline / endnote）。

    安全保障：
      - 绝不覆盖原文件；
      - 扩充脚注/尾注前自动检测并迁离非负分隔符 ID（防 WPS 导出稿撞号）；
      - formattedCitation / plainCitation / 可见文本统一写 {Citation}，杜绝阻塞弹窗。
    """
    src_p, out_p = _ensure_distinct_paths(src_docx, out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源文件不存在: {src_p}")

    if isinstance(specs, dict):
        default_mode = str(specs.get("mode", "footnote"))
        items = list(specs.get("items") or [])
        lib_id = specs.get("library_id")
        allow_missing_pref = bool(specs.get("allow_missing_pref", not require_pref))
    else:
        default_mode = "footnote"
        items = list(specs)
        lib_id = None
        allow_missing_pref = not require_pref

    if default_mode not in ("footnote", "inline", "endnote"):
        raise ValueError(f"不支持的引注模式: {default_mode}（可选 footnote / inline / endnote）")
    if not items:
        raise ValueError("待插入清单 items 不能为空")

    infos, parts = _read_zip_parts(src_p)
    pref = _extract_zotero_pref(parts.get("docProps/custom.xml"))
    if not pref["has_pref"] and not allow_missing_pref:
        raise ValueError(
            "目标文档缺少 docProps/custom.xml 中的 ZOTERO_PREF（尚未与 Zotero 建立样式关联），"
            "请先在 Zotero 设定文档首选项，或显式传入 require_pref=False。"
        )

    # 若有条目未预置 csl，则惰性拉取 library_id 与 CSL-JSON
    csl_cache: dict[str, tuple[dict[str, Any], str]] = {}

    def _resolve_entries(spec: dict[str, Any]) -> list[dict[str, Any]]:
        nonlocal lib_id
        raw_list = spec.get("items") if isinstance(spec.get("items"), list) else [spec]
        resolved: list[dict[str, Any]] = []
        for entry in raw_list:
            k = str(entry["key"])
            if "csl" in entry and isinstance(entry["csl"], dict):
                csl_obj = entry["csl"]
                title = str(csl_obj.get("title", ""))
            else:
                if k not in csl_cache:
                    csl_cache[k] = fetch_csl_item(k, zotero_api=zotero_api)
                csl_obj, title = csl_cache[k]
                if lib_id is None:
                    lib_id = fetch_library_id(zotero_api=zotero_api)
            resolved.append({
                "key": k,
                "csl": csl_obj,
                "title": title,
                "locator": entry.get("locator"),
                "label": entry.get("label", "page"),
                "prefix": entry.get("prefix", ""),
                "suffix": entry.get("suffix", ""),
            })
        if lib_id is None:
            lib_id = "0"
        return resolved

    parser = etree.XMLParser(remove_blank_text=False)
    doc_root = etree.fromstring(parts["word/document.xml"], parser)
    body = doc_root.find(_q("body"))
    settings_root = etree.fromstring(parts["word/settings.xml"], parser) if "word/settings.xml" in parts else None

    modes_needed = {str(sp.get("mode", default_mode)) for sp in items}
    notes_roots: dict[str, etree._Element] = {}
    separators_migrated: list[dict[str, str]] = []

    for nk in ("footnote", "endnote"):
        if nk in modes_needed:
            _ensure_notes_part_exists(parts, note_kind=nk)
            part_key = "word/endnotes.xml" if nk == "endnote" else "word/footnotes.xml"
            nroot = etree.fromstring(parts[part_key], parser)
            mig = _migrate_non_negative_separators(nroot, settings_root, note_kind=nk)
            separators_migrated.extend(mig)
            notes_roots[nk] = nroot

    # 从 word/styles.xml 解析脚注/尾注段落样式与注码样式 ID（回退标准默认名）
    note_style_ids = {
        "footnote_p": "FootnoteText",
        "footnote_r": "FootnoteReference",
        "endnote_p": "EndnoteText",
        "endnote_r": "EndnoteReference",
    }
    if "word/styles.xml" in parts:
        try:
            st_root = etree.fromstring(parts["word/styles.xml"])
            for st_el in st_root.findall(_q("style")):
                sid = st_el.get(_q("styleId"), "")
                nm_el = st_el.find(_q("name"))
                nm = (nm_el.get(_q("val"), "") if nm_el is not None else "").strip().lower()
                if nm == "footnote text" and sid:
                    note_style_ids["footnote_p"] = sid
                elif nm == "footnote reference" and sid:
                    note_style_ids["footnote_r"] = sid
                elif nm == "endnote text" and sid:
                    note_style_ids["endnote_p"] = sid
                elif nm == "endnote reference" and sid:
                    note_style_ids["endnote_r"] = sid
        except Exception:
            pass

    paras = list(body.iter(_q("p"))) if body is not None else []
    new_pairs: dict[str, list[tuple[etree._Element, etree._Element]]] = {"footnote": [], "endnote": []}
    inserted: list[dict[str, Any]] = []
    missing_anchors: list[str] = []
    duplicate_anchors: list[str] = []

    for spec in items:
        anchor = str(spec["anchor"])
        item_mode = str(spec.get("mode", default_mode))
        if item_mode not in ("footnote", "inline", "endnote"):
            raise ValueError(f"单条引注 mode 非法: {item_mode}")

        matches: list[tuple[etree._Element, etree._Element, int]] = []
        dup_in_para = False
        for p in paras:
            text, chunks = _para_visible_text_map(p)
            cnt = text.count(anchor)
            if cnt == 0:
                continue
            if cnt > 1:
                dup_in_para = True
                break
            end_pos = text.find(anchor) + len(anchor)
            for s_pos, e_pos, t_el in chunks:
                if s_pos < end_pos <= e_pos:
                    matches.append((p, t_el, end_pos - s_pos))
                    break
        if dup_in_para or len(matches) > 1:
            duplicate_anchors.append(anchor)
            continue
        if not matches:
            missing_anchors.append(anchor)
            continue

        _, t_el, offset = matches[0]
        entries = _resolve_entries(spec)
        target_run = _split_run_after(t_el, offset)

        if item_mode == "inline":
            cid, code = build_citation_code(entries, library_id=str(lib_id), note_index=0)
            prev = target_run
            for r in build_field_runs(code):
                prev.addnext(r)
                prev = r
        else:
            nroot = notes_roots[item_mode]
            item_tag = "endnote" if item_mode == "endnote" else "footnote"
            mark_tag = "endnoteRef" if item_mode == "endnote" else "footnoteRef"
            ref_tag = "endnoteReference" if item_mode == "endnote" else "footnoteReference"

            note_el = etree.SubElement(nroot, _q(item_tag))
            np = etree.SubElement(note_el, _q("p"))
            ppr = etree.SubElement(np, _q("pPr"))
            pstyle = etree.SubElement(ppr, _q("pStyle"))
            pstyle.set(_q("val"), note_style_ids["endnote_p" if item_mode == "endnote" else "footnote_p"])
            snap = etree.SubElement(ppr, _q("snapToGrid"))
            snap.set(_q("val"), "0")

            r_mark = etree.SubElement(np, _q("r"))
            rm_rpr = etree.SubElement(r_mark, _q("rPr"))
            rm_st = etree.SubElement(rm_rpr, _q("rStyle"))
            rm_st.set(_q("val"), note_style_ids["endnote_r" if item_mode == "endnote" else "footnote_r"])
            etree.SubElement(r_mark, _q(mark_tag))
            r_sp = etree.SubElement(np, _q("r"))
            t_sp = etree.SubElement(r_sp, _q("t"))
            t_sp.set(XML_SPACE, "preserve")
            t_sp.text = " "

            cid, code = build_citation_code(entries, library_id=str(lib_id), note_index=1)
            for r in build_field_runs(code):
                np.append(r)

            ref_run = etree.Element(_q("r"))
            rpr = etree.SubElement(ref_run, _q("rPr"))
            rf_st = etree.SubElement(rpr, _q("rStyle"))
            rf_st.set(_q("val"), note_style_ids["endnote_r" if item_mode == "endnote" else "footnote_r"])
            va = etree.SubElement(rpr, _q("vertAlign"))
            va.set(_q("val"), "superscript")
            ref_el = etree.SubElement(ref_run, _q(ref_tag))
            target_run.addnext(ref_run)
            new_pairs[item_mode].append((ref_el, note_el))

        inserted.append({
            "anchor": anchor,
            "mode": item_mode,
            "citation_id": cid,
            "keys": [e["key"] for e in entries],
        })

    for nk in ("footnote", "endnote"):
        if new_pairs[nk]:
            _renumber_notes(doc_root, notes_roots[nk], new_pairs[nk], note_kind=nk)

    parts["word/document.xml"] = _xml_bytes(doc_root)
    if settings_root is not None and separators_migrated:
        parts["word/settings.xml"] = _xml_bytes(settings_root)
    for nk, nroot in notes_roots.items():
        part_key = "word/endnotes.xml" if nk == "endnote" else "word/footnotes.xml"
        parts[part_key] = _xml_bytes(nroot)

    _write_zip_parts(out_p, parts, order_hint=infos)

    return {
        "ok": len(missing_anchors) == 0 and len(duplicate_anchors) == 0,
        "output_path": str(out_p),
        "mode": default_mode,
        "inserted_count": len(inserted),
        "inserted": inserted,
        "missing_anchors": missing_anchors,
        "duplicate_anchors": duplicate_anchors,
        "separators_migrated": separators_migrated,
    }


def _extract_plain_text_of_note(note_el: etree._Element) -> str:
    """提取单条脚注/尾注所有段落的可见纯文本（屏蔽域代码）。"""
    out: list[str] = []
    for p in note_el.findall(_q("p")):
        txt, _ = _para_visible_text_map(p)
        out.append(txt)
    return "\n".join(out)


def convert_plain_footnotes(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    mapping: dict[str, Any],
    *,
    zotero_api: str = DEFAULT_ZOTERO_API,
    strict_verbatim: bool = True,
) -> dict[str, Any]:
    """将整篇纯文本脚注原地转为 Zotero 活域（支持多段脚注、复合多文献域，不耦合六角括号与硬编码字号）。

    mapping 支持两种形态：
      - 简写：{"1": [["t", "保留说明文字"], ["f", [{"key": "ABC12345", "locator": "12"}]]], ...}
      - 完整：{"notes": {...}, "rebuild": {"2": [{"key": ...}]}, "library_id": "..."}
    """
    src_p, out_p = _ensure_distinct_paths(src_docx, out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源文件不存在: {src_p}")
    if not isinstance(mapping, dict):
        raise ValueError("convert_plain_footnotes 的 mapping 参数必须为字典（例如 {\"1\": [...]} 或 {\"notes\": {...}}）")

    if "notes" in mapping or "rebuild" in mapping:
        notes_plan: dict[str, Any] = mapping.get("notes") or {}
        rebuild_plan: dict[str, Any] = mapping.get("rebuild") or {}
        lib_id = mapping.get("library_id")
    else:
        notes_plan = mapping
        rebuild_plan = {}
        lib_id = None

    infos, parts = _read_zip_parts(src_p)
    if "word/document.xml" not in parts or "word/footnotes.xml" not in parts:
        raise ValueError("文档缺少 word/document.xml 或 word/footnotes.xml")

    parser = etree.XMLParser(remove_blank_text=False)
    doc_root = etree.fromstring(parts["word/document.xml"], parser)
    fns_root = etree.fromstring(parts["word/footnotes.xml"], parser)

    order = [r.get(_q("id")) for r in doc_root.iter(_q("footnoteReference")) if r.get(_q("id"))]
    by_id = {
        fn.get(_q("id")): fn
        for fn in fns_root.findall(_q("footnote"))
        if fn.get(_q("type")) not in ("separator", "continuationSeparator", "continuationNotice")
    }

    csl_cache: dict[str, tuple[dict[str, Any], str]] = {}

    def _resolve_cluster(raw_cites: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal lib_id
        out_list: list[dict[str, Any]] = []
        for entry in raw_cites:
            k = str(entry["key"])
            if "csl" in entry and isinstance(entry["csl"], dict):
                csl_obj = entry["csl"]
            else:
                if k not in csl_cache:
                    csl_cache[k] = fetch_csl_item(k, zotero_api=zotero_api)
                csl_obj, _ = csl_cache[k]
                if lib_id is None:
                    lib_id = fetch_library_id(zotero_api=zotero_api)
            out_list.append({
                "key": k,
                "csl": csl_obj,
                "locator": entry.get("locator"),
                "label": entry.get("label", "page"),
                "prefix": entry.get("prefix", ""),
                "suffix": entry.get("suffix", ""),
            })
        if lib_id is None:
            lib_id = "0"
        return out_list

    converted: list[dict[str, Any]] = []
    rebuilt: list[dict[str, Any]] = []
    untouched = 0

    seen_ids: set[str] = set()
    seq_no = 0
    for fid in order:
        if fid in seen_ids or fid not in by_id:
            continue
        seen_ids.add(fid)
        seq_no += 1
        fn = by_id[fid]
        skey = str(seq_no)
        old_full_text = _extract_plain_text_of_note(fn)

        if skey in notes_plan:
            segs = notes_plan[skey]
            # 校验纯文本段逐字取自原注（防意外篡改解释性文字）
            if strict_verbatim:
                for seg in segs:
                    if isinstance(seg, (list, tuple)):
                        kind, val = seg[0], seg[1]
                    else:
                        kind, val = seg.get("type"), seg.get("text") if seg.get("type") == "text" else seg.get("items")
                    if kind in ("t", "text"):
                        if str(val) not in old_full_text:
                            raise ValueError(f"脚注 #{seq_no} 的保留纯文本在原注中找不到: {val!r}")

            ps = fn.findall(_q("p"))
            first_p = ps[0] if ps else etree.SubElement(fn, _q("p"))

            # 保留首段原有的 pPr、注码前缀 run（含 footnoteRef 及紧随分隔符/空格/制表符）与首个正文 run 的 rPr 模板
            preserved_ppr = copy.deepcopy(first_p.find(_q("pPr"))) if first_p.find(_q("pPr")) is not None else None
            marker_runs: list[etree._Element] = []
            sample_rpr: etree._Element | None = None
            found_ref = False
            for r in first_p.findall(_q("r")):
                has_fnref = r.find(_q("footnoteRef")) is not None
                if not found_ref:
                    marker_runs.append(copy.deepcopy(r))
                    if has_fnref:
                        found_ref = True
                    continue
                # 收集紧跟在 footnoteRef 后的纯标记间隔 run（如 〕、空格、全角空格、制表符）
                kids = [etree.QName(c).localname for c in r if etree.QName(c).localname != "rPr"]
                txt = "".join(c.text or "" for c in r if etree.QName(c).localname == "t")
                if kids and all(k in ("t", "tab") for k in kids) and re.fullmatch(r"[〔〕\]\)）\.\s　\t]*", txt) and not sample_rpr:
                    marker_runs.append(copy.deepcopy(r))
                else:
                    if r.find(_q("rPr")) is not None:
                        sample_rpr = copy.deepcopy(r.find(_q("rPr")))
                    break

            if not found_ref:
                r_m = etree.Element(_q("r"))
                etree.SubElement(r_m, _q("footnoteRef"))
                r_s = etree.Element(_q("r"))
                ts = etree.SubElement(r_s, _q("t"))
                ts.set(XML_SPACE, "preserve")
                ts.text = " "
                marker_runs = [r_m, r_s]
            else:
                # 若原脚注把注码后空格写在首段正文 run 开头，marker_runs 末尾没有空白/制表符，则按需补一个空格 run 防粘连
                last_mr = marker_runs[-1]
                last_has_tab = last_mr.find(_q("tab")) is not None
                last_txt = "".join(c.text or "" for c in last_mr.findall(_q("t")))
                first_seg_starts_ws = False
                if segs:
                    s0 = segs[0]
                    k0 = s0[0] if isinstance(s0, (list, tuple)) else s0.get("type")
                    v0 = s0[1] if isinstance(s0, (list, tuple)) else s0.get("text")
                    if k0 in ("t", "text") and str(v0 or "").startswith((" ", "\t", "\u3000")):
                        first_seg_starts_ws = True
                if not last_has_tab and not last_txt.endswith((" ", "\t", "\u3000")) and not first_seg_starts_ws:
                    r_s = etree.Element(_q("r"))
                    ts = etree.SubElement(r_s, _q("t"))
                    ts.set(XML_SPACE, "preserve")
                    ts.text = " "
                    marker_runs.append(r_s)

            # 清空所有旧段落并重建（支持多段脚注：若纯文本含换行或显式段落切分则分段落，否则合并到首段）
            for old_p in list(ps):
                fn.remove(old_p)

            cur_p = etree.SubElement(fn, _q("p"))
            if preserved_ppr is not None:
                cur_p.append(copy.deepcopy(preserved_ppr))
            for mr in marker_runs:
                cur_p.append(mr)

            field_count_in_note = 0
            for seg in segs:
                if isinstance(seg, (list, tuple)):
                    kind, val = seg[0], seg[1]
                else:
                    kind = "t" if seg.get("type") == "text" else "f"
                    val = seg.get("text") if kind == "t" else seg.get("items")
                if kind in ("t", "text"):
                    lines_split = str(val).split("\n")
                    for li, line_txt in enumerate(lines_split):
                        if li > 0:
                            cur_p = etree.SubElement(fn, _q("p"))
                            if preserved_ppr is not None:
                                cur_p.append(copy.deepcopy(preserved_ppr))
                        if line_txt:
                            r_t = etree.Element(_q("r"))
                            if sample_rpr is not None:
                                r_t.append(copy.deepcopy(sample_rpr))
                            t_el = etree.SubElement(r_t, _q("t"))
                            t_el.set(XML_SPACE, "preserve")
                            t_el.text = line_txt
                            cur_p.append(r_t)
                else:
                    entries = _resolve_cluster(val)
                    _, code = build_citation_code(entries, library_id=str(lib_id), note_index=seq_no)
                    for fr in build_field_runs(code, template_rpr=sample_rpr):
                        cur_p.append(fr)
                    field_count_in_note += 1

            converted.append({
                "index": seq_no,
                "id": fid,
                "fields_inserted": field_count_in_note,
                "original_paragraphs": len(ps),
            })
        elif skey in rebuild_plan:
            entries = _resolve_cluster(rebuild_plan[skey])
            _, code = build_citation_code(entries, library_id=str(lib_id), note_index=seq_no)
            fields_in_fn = [f for f in _iter_fields_in_element(fn) if f["kind"] == "item"]
            if len(fields_in_fn) != 1:
                raise ValueError(f"rebuild 目标脚注 #{seq_no} 应恰好含 1 个 Zotero 域，实测 {len(fields_in_fn)} 个")
            f0 = fields_in_fn[0]
            _replace_field_code_and_display(f0, code, [(PLACEHOLDER, {})])
            rebuilt.append({"index": seq_no, "id": fid, "keys": [e["key"] for e in entries]})
        else:
            untouched += 1

    parts["word/footnotes.xml"] = _xml_bytes(fns_root)
    _write_zip_parts(out_p, parts, order_hint=infos)

    return {
        "ok": True,
        "output_path": str(out_p),
        "converted_count": len(converted),
        "rebuilt_count": len(rebuilt),
        "untouched_count": untouched,
        "converted": converted,
        "rebuilt": rebuilt,
    }


# ---------- Unlink 后注尾标点统一（带硬安全闸 + 字节守恒校验） ----------

def _is_cjk_char(c: str) -> bool:
    return ("\u4e00" <= c <= "\u9fff") or ("\u3400" <= c <= "\u4dbf") or ("\uf900" <= c <= "\ufaff")


def _western_tail_run(body: str) -> str:
    chars: list[str] = []
    for c in reversed(body):
        if _is_cjk_char(c) or c in _FULLWIDTH_STOP or ("\uff00" <= c <= "\uffef"):
            break
        chars.append(c)
    return "".join(reversed(chars))


def _looks_like_western_citation_tail(run: str) -> bool:
    low = run.lower()
    if "http" in low or "www." in low or "@" in run:
        return False
    if re.fullmatch(r"[\w\-/]+", run) and " " not in run:
        return False
    return (" " in run) or run.endswith(")") or (bool(re.search(r"\d", run)) and bool(re.search(r"[.,]", run)))


def decide_note_end_punctuation(text: str) -> tuple[bool, str | None]:
    """三层判定：脚注结尾全角「。」是否应改为半角「.」或删除（尾串已含「.」）。"""
    t = text.rstrip()
    if not t.endswith("。"):
        return False, None
    body = t[:-1].rstrip()
    if not body:
        return False, None
    run = _western_tail_run(body).strip()
    if len(run) < _MIN_WESTERN_TAIL or not re.search(r"[A-Za-z0-9]", run):
        return False, None
    if not _looks_like_western_citation_tail(run):
        return False, None
    return True, ("" if run.endswith(".") else ".")


_SKIP_NOTE_TEXT_TAGS = {_q("del"), _q("moveFrom"), _q("delText"), _q("instrText")}


def _collect_live_note_t_nodes(el: etree._Element, out: list[etree._Element]) -> None:
    """递归收集注释内当前生效的 <w:t> 节点，严格跳过 <w:del> / <w:moveFrom> / <w:instrText> 及格式修订历史。"""
    for ch in el:
        if not isinstance(ch.tag, str):
            continue
        if ch.tag in _SKIP_NOTE_TEXT_TAGS or (ch.tag.startswith(W) and ch.tag[len(W):].endswith("Change")):
            continue
        if ch.tag == _q("t"):
            out.append(ch)
        else:
            _collect_live_note_t_nodes(ch, out)


def _patch_note_element_tail(t_nodes: list[etree._Element], replacement: str) -> bool:
    """在注释最后一个非空白生效 <w:t> 节点中原位替换末尾全角句号，保留 XML 结构与空白属性。"""
    target: etree._Element | None = None
    for t_el in reversed(t_nodes):
        if (t_el.text or "").strip():
            target = t_el
            break
    if target is None:
        return False
    cur_text = target.text or ""
    if "。" not in cur_text:
        return False
    idx = cur_text.rfind("。")
    new_text = cur_text[:idx] + replacement + cur_text[idx + 1:]
    target.text = new_text
    if new_text and (new_text[0].isspace() or new_text[-1].isspace()):
        target.set(XML_SPACE, "preserve")
    return True


def unify_note_punctuation(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    *,
    raise_on_active_fields: bool = False,
) -> dict[str, Any]:
    """Unlink 后中英混排脚注/尾注句尾标点统一（基于 lxml XML 编辑，严格跳过 w:del 等删除修订）。

    硬安全闸：检测到任意残留 ZOTERO_ITEM 活域立即中止，绝不生成输出文件、绝不毁活域！
    """
    src_p, out_p = _ensure_distinct_paths(src_docx, out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源文件不存在: {src_p}")

    infos, parts = _read_zip_parts(src_p)

    # 硬安全闸：扫描 document/footnotes/endnotes 任意 ZOTERO_ITEM 残留
    active_fields = 0
    for check_part in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml"):
        if check_part in parts:
            active_fields += parts[check_part].decode("utf-8", "replace").count("ZOTERO_ITEM")

    if active_fields > 0:
        msg = (
            f"硬安全闸拦截：检测到 {active_fields} 处活跃 Zotero 域（ZOTERO_ITEM）。"
            "请先在 Zotero 中执行 Unlink Citations 将引注转为纯文本，再运行标点统一。"
        )
        if raise_on_active_fields:
            raise RuntimeError(msg)
        return {
            "ok": False,
            "aborted": True,
            "active_zotero_fields": active_fields,
            "error": msg,
            "output_path": None,
            "changed_count": 0,
            "changes": [],
        }

    targets = [n for n in ("word/footnotes.xml", "word/endnotes.xml") if n in parts]
    patched: dict[str, bytes] = {}
    changes: list[dict[str, str]] = []

    for part_name in targets:
        root = etree.fromstring(parts[part_name])
        item_tag = "endnote" if "endnotes" in part_name else "footnote"
        part_changed = 0
        for note_el in root.findall(_q(item_tag)):
            if note_el.get(_q("type")) in ("separator", "continuationSeparator", "continuationNotice"):
                continue
            t_nodes: list[etree._Element] = []
            _collect_live_note_t_nodes(note_el, t_nodes)
            if not t_nodes:
                continue
            txt = "".join(t.text or "" for t in t_nodes)
            should_change, repl = decide_note_end_punctuation(txt)
            if not should_change or repl is None:
                continue
            if not _patch_note_element_tail(t_nodes, repl):
                continue
            part_changed += 1
            shown = txt.strip()
            changes.append({
                "part": part_name,
                "before_tail": shown[-48:],
                "after_tail": (shown[:-1].rstrip() + repl)[-48:],
            })
        if part_changed > 0:
            patched[part_name] = _xml_bytes(root)

    # 写出新包（未改部件逐字节原样复制）
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_p, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in infos:
            if info.is_dir():
                continue
            zout.writestr(info, patched.get(info.filename, parts[info.filename]))

    # 未改部件逐字节守恒校验
    unexpected_diffs: list[str] = []
    unchanged_count = 0
    with zipfile.ZipFile(src_p, "r") as za, zipfile.ZipFile(out_p, "r") as zb:
        for name in za.namelist():
            if name.endswith("/") or name in patched:
                continue
            if za.read(name) != zb.read(name):
                unexpected_diffs.append(name)
            else:
                unchanged_count += 1

    return {
        "ok": len(unexpected_diffs) == 0,
        "aborted": False,
        "active_zotero_fields": 0,
        "output_path": str(out_p),
        "changed_count": len(changes),
        "changes": changes,
        "unchanged_parts_verified": unchanged_count,
        "unexpected_diffs": unexpected_diffs,
    }


# ======================================================================
# 4. 全平台直连 Zotero 本体刷新（HTTPIntegrationClient 协议）+ 可选 COM
# ======================================================================

class _RichHTMLParser(HTMLParser):
    """将 Zotero 返回的 HTML 渲染串解析为 [(text, {italic, bold, sup, sub}), ...]。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.segments: list[tuple[str, dict[str, bool]]] = []
        self._frames: list[tuple[str, dict[str, bool]]] = []
        self._div_count = 0

    def _cur_style(self) -> dict[str, bool]:
        st: dict[str, bool] = {}
        for _, ov in self._frames:
            for k, v in ov.items():
                if v:
                    st[k] = True
                else:
                    st.pop(k, None)
        return st

    def _tag_key(self, tag: str) -> str | None:
        t = tag.lower()
        if t in ("i", "em"):
            return "italic"
        if t in ("b", "strong"):
            return "bold"
        if t == "sup":
            return "sup"
        if t == "sub":
            return "sub"
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tl = tag.lower()
        if tl == "br":
            self.handle_data("\n")
            return
        if tl == "div":
            attr_map = dict(attrs)
            cls = (attr_map.get("class") or "").lower()
            if "csl-entry" in cls:
                if self._div_count > 0:
                    self.handle_data("\n")
                self._div_count += 1
        ov: dict[str, bool] = {}
        k = self._tag_key(tl)
        if k:
            ov[k] = True
        elif tl == "span":
            style = (dict(attrs).get("style") or "").lower()
            if re.search(r"font-style\s*:\s*italic", style):
                ov["italic"] = True
            elif re.search(r"font-style\s*:\s*normal", style):
                ov["italic"] = False
            if re.search(r"font-weight\s*:\s*(?:bold|[6-9]00)", style):
                ov["bold"] = True
            elif re.search(r"font-weight\s*:\s*normal", style):
                ov["bold"] = False
        self._frames.append((tl, ov))

    def handle_endtag(self, tag: str) -> None:
        tl = tag.lower()
        for idx in range(len(self._frames) - 1, -1, -1):
            if self._frames[idx][0] == tl:
                del self._frames[idx:]
                break

    def handle_data(self, data: str) -> None:
        if not data:
            return
        style = self._cur_style()
        if self.segments and self.segments[-1][1] == style:
            prev_txt, prev_st = self.segments[-1]
            self.segments[-1] = (prev_txt + data, prev_st)
        else:
            self.segments.append((data, style))


def _parse_html_to_styled_segments(html_str: str) -> tuple[str, list[tuple[str, dict[str, bool]]]]:
    parser = _RichHTMLParser()
    parser.feed(html_str)
    parser.close()
    segs = parser.segments or [("", {})]
    plain = "".join(t for t, _ in segs)
    return plain, segs


def _word_code_to_http_code(word_code: str) -> str:
    """将 Word 域代码转换为 Zotero HTTPIntegrationClient 期望的格式（去掉 ADDIN ZOTERO_ 前缀）。"""
    s = word_code.strip()
    if s.startswith("ADDIN "):
        s = s[len("ADDIN "):].strip()
    if s.startswith("ZOTERO_"):
        s = s[len("ZOTERO_"):].strip()
    return s


def _http_code_to_word_code(http_code: str) -> str:
    """将 Zotero 返回的域代码恢复为 Word ADDIN ZOTERO_* 规范格式。"""
    s = http_code.strip()
    if s.startswith("ADDIN ZOTERO_"):
        return f" {s} "
    if s.startswith("ZOTERO_"):
        return f" ADDIN {s} "
    return f" ADDIN ZOTERO_{s} "


def _replace_field_code_and_display(
    field_info: dict[str, Any],
    new_word_code: str,
    styled_segments: list[tuple[str, dict[str, bool]]],
) -> None:
    """原地更新单域的 instrText 与 separate..end 之间的富文本显示 runs（保留原有字体/字号 rPr）。"""
    # 1. 更新 code runs（写入首个 instrText，移除多余分片 code runs）
    code_runs: list[etree._Element] = field_info["code_runs"]
    if code_runs:
        first_cr = code_runs[0]
        instrs = first_cr.findall(_q("instrText"))
        if instrs:
            instrs[0].text = new_word_code
            instrs[0].set(XML_SPACE, "preserve")
            for extra in instrs[1:]:
                first_cr.remove(extra)
        else:
            ins = etree.SubElement(first_cr, _q("instrText"))
            ins.set(XML_SPACE, "preserve")
            ins.text = new_word_code
        for extra_r in code_runs[1:]:
            par = extra_r.getparent()
            if par is None:
                continue
            if extra_r.find(_q("fldChar")) is None and extra_r.find(_q("t")) is None:
                par.remove(extra_r)
            else:
                for ins in list(extra_r.findall(_q("instrText"))):
                    extra_r.remove(ins)

    # 2. 更新 separate..end 之间的可见 runs，保留原首个显示 run 的基础 rPr（字体/字号/颜色）
    sep_run: etree._Element | None = field_info["separate_run"]
    res_runs: list[etree._Element] = field_info["result_runs"]
    base_rpr: etree._Element | None = None
    if res_runs:
        existing_rpr = res_runs[0].find(_q("rPr"))
        if existing_rpr is not None:
            base_rpr = copy.deepcopy(existing_rpr)
            # 清除旧斜体/粗体/上下标，由新富文本片段精确控制
            for tag_name in ("i", "iCs", "b", "bCs", "vertAlign"):
                for old in list(base_rpr.findall(_q(tag_name))):
                    base_rpr.remove(old)
        for rr in res_runs:
            par = rr.getparent()
            if par is None:
                continue
            if rr.find(_q("fldChar")) is None and rr.find(_q("instrText")) is None:
                par.remove(rr)
            else:
                for t_el in list(rr.findall(_q("t"))):
                    rr.remove(t_el)

    if sep_run is None or sep_run.getparent() is None:
        return

    # 若 separate 与 end 共享同一 <w:r>，先把 end（及其后节点）拆出为紧随其后的独立 <w:r>，确保新显示 runs 落在 separate..end 之间
    sep_children = list(sep_run)
    sep_idx = next(
        (i for i, ch in enumerate(sep_children) if ch.tag == _q("fldChar") and ch.get(_q("fldCharType")) == "separate"),
        None,
    )
    if sep_idx is not None:
        tail_after_sep = sep_children[sep_idx + 1:]
        if tail_after_sep:
            end_r = etree.Element(_q("r"))
            sep_rpr = sep_run.find(_q("rPr"))
            if sep_rpr is not None:
                end_r.append(copy.deepcopy(sep_rpr))
            for nd in tail_after_sep:
                sep_run.remove(nd)
                end_r.append(nd)
            sep_run.addnext(end_r)

    anchor = sep_run
    for text_val, st in styled_segments:
        new_r = etree.Element(_q("r"))
        rpr = copy.deepcopy(base_rpr) if base_rpr is not None else etree.Element(_q("rPr"))
        if st.get("bold"):
            etree.SubElement(rpr, _q("b"))
            etree.SubElement(rpr, _q("bCs"))
        if st.get("italic"):
            etree.SubElement(rpr, _q("i"))
            etree.SubElement(rpr, _q("iCs"))
        if st.get("sup"):
            va = etree.SubElement(rpr, _q("vertAlign"))
            va.set(_q("val"), "superscript")
        elif st.get("sub"):
            va = etree.SubElement(rpr, _q("vertAlign"))
            va.set(_q("val"), "subscript")
        if len(rpr) > 0:
            new_r.append(rpr)
        t_el = etree.SubElement(new_r, _q("t"))
        t_el.set(XML_SPACE, "preserve")
        t_el.text = text_val
        anchor.addnext(new_r)
        anchor = new_r


def _run_http_refresh_pass(
    sess: requests.Session,
    *,
    zotero_api: str,
    doc_id: str,
    pref_http: str,
    fields_payload: list[dict[str, Any]],
    output_format: str,
    timeout: float,
) -> dict[str, Any]:
    """执行单趟 Zotero HTTPIntegrationClient refresh 事务（outputFormat='rtf' 或 'html'）。"""
    base = zotero_api.rstrip("/")
    exec_url = f"{base}/connector/document/execCommand"
    resp_url = f"{base}/connector/document/respond"
    headers = {
        "Content-Type": "application/json",
        "X-Zotero-Connector-API-Version": "3",
        "Zotero-Allowed-Request": "1",
    }

    state_by_id = {f["id"]: dict(f) for f in fields_payload}
    updated_codes: dict[str, str] = {}
    updated_texts: dict[str, str] = {}
    alerts: list[str] = []
    updated_doc_data: str | None = None

    r = sess.post(
        exec_url,
        data=json.dumps({"command": "refresh", "docId": doc_id}, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        timeout=timeout,
    )
    if r.status_code == 503:
        raise RuntimeError("Zotero 当前有其他集成事务正在进行（HTTP 503），请稍候或关闭 Zotero 弹窗后重试")
    r.raise_for_status()

    in_tx = True
    max_steps = max(200, len(fields_payload) * 20 + 60)
    steps = 0
    try:
        while steps < max_steps:
            steps += 1
            if r.status_code == 204 or not r.content.strip():
                in_tx = False
                break
            msg = r.json()
            cmd = msg.get("command", "")
            args = msg.get("arguments") or []

            if cmd == "Document.complete":
                # 协议规定：收到 Document.complete 后严禁再发 respond
                in_tx = False
                break

            reply: Any = None
            if cmd == "Application.getActiveDocument":
                reply = {
                    "documentID": doc_id,
                    "outputFormat": output_format,
                    "supportedNotes": ["footnotes", "endnotes"],
                    "processorName": "PaperPiggy",
                }
            elif cmd == "Document.getDocumentData":
                reply = updated_doc_data if updated_doc_data is not None else pref_http
            elif cmd == "Document.setDocumentData":
                if len(args) >= 2 and isinstance(args[1], str):
                    updated_doc_data = args[1]
                reply = None
            elif cmd == "Document.getFields":
                reply = [
                    {
                        "id": f["id"],
                        "code": state_by_id[f["id"]]["code"],
                        "text": state_by_id[f["id"]]["text"],
                        "noteIndex": f["noteIndex"],
                    }
                    for f in fields_payload
                ]
            elif cmd == "Document.canInsertField":
                reply = True
            elif cmd == "Document.cursorInField":
                reply = None
            elif cmd in ("Document.activate", "Document.setBibliographyStyle", "Document.convert", "Document.insertText"):
                reply = None
            elif cmd == "Document.displayAlert":
                if len(args) >= 2:
                    alerts.append(str(args[1]))
                reply = 0
            elif cmd == "Field.setCode":
                if len(args) >= 3:
                    fid, new_code = str(args[1]), str(args[2])
                    updated_codes[fid] = new_code
                    if fid in state_by_id:
                        state_by_id[fid]["code"] = new_code
                reply = None
            elif cmd == "Field.setText":
                if len(args) >= 3:
                    fid, new_text = str(args[1]), str(args[2])
                    updated_texts[fid] = new_text
                    if fid in state_by_id:
                        state_by_id[fid]["text"] = new_text
                reply = None
            elif cmd == "Field.getCode":
                fid = str(args[1]) if len(args) >= 2 else ""
                reply = state_by_id.get(fid, {}).get("code", "")
            elif cmd == "Field.getText":
                fid = str(args[1]) if len(args) >= 2 else ""
                reply = state_by_id.get(fid, {}).get("text", "")
            elif cmd in ("Field.select", "Field.delete", "Field.removeCode"):
                reply = None
            else:
                reply = None

            # 关键：使用 data=json.dumps(...) 确保 None 显式发送为 JSON 字面量 "null"
            r = sess.post(
                resp_url,
                data=json.dumps(reply, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                timeout=timeout,
            )
            r.raise_for_status()
        else:
            raise RuntimeError(f"Zotero HTTP 刷新超过最大步数上限 ({max_steps})")
    except Exception as exc:
        if in_tx:
            try:
                sess.post(
                    resp_url,
                    data=json.dumps(
                        {"error": type(exc).__name__, "message": str(exc), "stack": ""},
                        ensure_ascii=False,
                    ).encode("utf-8"),
                    headers=headers,
                    timeout=5,
                )
            except Exception:
                pass
        raise

    return {
        "codes": updated_codes,
        "texts": updated_texts,
        "alerts": alerts,
        "steps": steps,
    }


def refresh_direct_http(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    *,
    zotero_api: str = DEFAULT_ZOTERO_API,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """全平台直连 Zotero 本体刷新（无需 Word/WPS，不弹窗，跨 Windows/macOS/Linux）。

    机制：
      1. 读取 docProps/custom.xml 的 ZOTERO_PREF 与正文/脚注/尾注中的全部 ZOTERO_ITEM/ZOTERO_BIBL 域；
      2. 仅在 HTTP 请求体内存态将 fieldType 传为 "Http"（原稿与副本的 custom.xml 原样保留 fieldType="Field"）；
      3. 分跑 outputFormat="rtf"（取 Zotero 真实序列化 citationItems 与 RTF formattedCitation）和
         outputFormat="html"（取纯文本 plainCitation 与 <i>/<b> 等富文本格式）两趟；
      4. 将合并后的真实引文元数据与带格式 runs 精确回写至 out_docx 副本（原稿绝不修改）。
    """
    src_p, out_p = _ensure_distinct_paths(src_docx, out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源文件不存在: {src_p}")
    zotero_api = _validate_local_zotero_api(zotero_api)

    fallback_hint = "请确认 Zotero 桌面端已启动且未弹出阻塞对话框；如仍失败，可在 Word/WPS 中打开稿件手工点击 Zotero → Refresh。"

    infos, parts = _read_zip_parts(src_p)
    pref = _extract_zotero_pref(parts.get("docProps/custom.xml"))
    if not pref["has_pref"]:
        return {
            "ok": False,
            "error": "文档缺少 docProps/custom.xml 中的 ZOTERO_PREF，无法直接刷新",
            "zotero_api": zotero_api,
            "output_path": None,
            "fallback_hint": fallback_hint,
        }

    # 用单份可修改的 XML DOM 树集合收集全部域，保证修改能直接落盘
    parser = etree.XMLParser(remove_blank_text=False)
    doms: dict[str, etree._Element] = {}
    for pname in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml"):
        if pname in parts:
            doms[pname] = etree.fromstring(parts[pname], parser)

    live_fields: list[dict[str, Any]] = []
    doc_root = doms.get("word/document.xml")
    if doc_root is None:
        return {"ok": False, "error": "DOCX 缺少 word/document.xml", "output_path": None, "fallback_hint": fallback_hint}

    # 按阅读顺序提取并绑定真实 XML 节点引用
    for p in doc_root.iter(_q("p")):
        for f in _iter_fields_in_element(p):
            if f["kind"] in ("item", "bibl"):
                live_fields.append({**f, "part": "word/document.xml", "note_id": None, "note_index": 0})

    for nk, pname, ref_tag, item_tag in (
        ("footnote", "word/footnotes.xml", "footnoteReference", "footnote"),
        ("endnote", "word/endnotes.xml", "endnoteReference", "endnote"),
    ):
        if pname not in doms:
            continue
        nroot = doms[pname]
        by_id = {
            el.get(_q("id")): el
            for el in nroot.findall(_q(item_tag))
            if el.get(_q("type")) not in ("separator", "continuationSeparator", "continuationNotice")
        }
        order = [r.get(_q("id")) for r in doc_root.iter(_q(ref_tag)) if r.get(_q("id"))]
        seen: set[str] = set()
        seq_no = 0
        for nid in order:
            if nid in seen or nid not in by_id:
                continue
            seen.add(nid)
            seq_no += 1
            for f in _iter_fields_in_element(by_id[nid]):
                if f["kind"] in ("item", "bibl"):
                    live_fields.append({**f, "part": pname, "note_id": nid, "note_index": seq_no})

    if not live_fields:
        return {
            "ok": False,
            "error": "文档中未检测到任何 ZOTERO_ITEM 或 ZOTERO_BIBL 域",
            "output_path": None,
            "fallback_hint": fallback_hint,
        }

    fields_payload = [
        {
            "id": f"pp_f{idx}",
            "code": _word_code_to_http_code(f["code"]),
            "text": f["display_text"],
            "noteIndex": f["note_index"],
        }
        for idx, f in enumerate(live_fields)
    ]

    base_doc_id = f"paperpiggy-{uuid.uuid4().hex[:12]}"
    pref_http_rtf = _pref_with_http_field_type(pref["raw"], session_id=f"pp-rtf-{uuid.uuid4().hex[:8]}")
    pref_http_html = _pref_with_http_field_type(pref["raw"], session_id=f"pp-html-{uuid.uuid4().hex[:8]}")
    sess = _make_local_session()

    try:
        rtf_res = _run_http_refresh_pass(
            sess,
            zotero_api=zotero_api,
            doc_id=f"{base_doc_id}-rtf",
            pref_http=pref_http_rtf,
            fields_payload=fields_payload,
            output_format="rtf",
            timeout=timeout,
        )
        html_res = _run_http_refresh_pass(
            sess,
            zotero_api=zotero_api,
            doc_id=f"{base_doc_id}-html",
            pref_http=pref_http_html,
            fields_payload=fields_payload,
            output_format="html",
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return {
            "ok": False,
            "error": f"连接 Zotero 本地服务失败 ({zotero_api}): {exc}",
            "zotero_api": zotero_api,
            "output_path": None,
            "fallback_hint": fallback_hint,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Zotero HTTP 刷新失败: {exc}",
            "zotero_api": zotero_api,
            "output_path": None,
            "fallback_hint": fallback_hint,
        }

    refreshed_count = 0
    touched_parts: set[str] = set()
    for idx, f in enumerate(live_fields):
        fid = f"pp_f{idx}"
        rtf_code = rtf_res["codes"].get(fid)
        html_code = html_res["codes"].get(fid)
        html_text = html_res["texts"].get(fid)
        rtf_text = rtf_res["texts"].get(fid)

        if rtf_code is None and html_code is None and html_text is None and rtf_text is None:
            continue

        # 提取富文本片段与纯文本（优先 html 趟，兜底 rtf 趟或原文本）
        if html_text is not None:
            plain_text, styled_segs = _parse_html_to_styled_segments(html_text)
        elif rtf_text is not None:
            plain_text = rtf_text
            styled_segs = [(rtf_text, {})]
        else:
            plain_text = f["display_text"]
            styled_segs = [(plain_text, {})]

        # 合并域代码：绝不把 html 趟的 HTML 标签写进 Word 的 RTF formattedCitation；
        # 仅当 rtf 趟返回新 code 时更新 formattedCitation，否则保留原稿 RTF formattedCitation，只更新 plainCitation 与显示 runs。
        if f["kind"] == "item":
            orig_csl = f.get("csl_json") or _parse_csl_json_from_code(_word_code_to_http_code(f["code"]))
            orig_fmt = str(((orig_csl or {}).get("properties") or {}).get("formattedCitation") or "")
            if rtf_code is not None:
                csl_obj = _parse_csl_json_from_code(rtf_code)
            elif orig_csl is not None:
                csl_obj = copy.deepcopy(orig_csl)
                if html_code is not None:
                    csl_html = _parse_csl_json_from_code(html_code)
                    if csl_html and csl_html.get("citationItems"):
                        csl_obj["citationItems"] = csl_html["citationItems"]
            elif html_code is not None:
                csl_obj = _parse_csl_json_from_code(html_code)
            else:
                csl_obj = None

            if csl_obj is not None:
                props = csl_obj.setdefault("properties", {})
                props["plainCitation"] = plain_text
                if rtf_code is None:
                    if orig_fmt and orig_fmt != PLACEHOLDER:
                        props["formattedCitation"] = orig_fmt
                    else:
                        props["formattedCitation"] = plain_text
                elif not props.get("formattedCitation"):
                    props["formattedCitation"] = plain_text
                final_word_code = " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(csl_obj, ensure_ascii=False) + " "
            else:
                chosen_code = rtf_code or _word_code_to_http_code(f["code"])
                final_word_code = _http_code_to_word_code(chosen_code)
        else:
            chosen_code = rtf_code or html_code or _word_code_to_http_code(f["code"])
            final_word_code = _http_code_to_word_code(chosen_code)

        _replace_field_code_and_display(f, final_word_code, styled_segs)
        touched_parts.add(f["part"])
        refreshed_count += 1

    # 严格只写回被修改的 XML 部件，docProps/custom.xml 逐字节保持原样（fieldType="Field" 不动）
    for pname in touched_parts:
        parts[pname] = _xml_bytes(doms[pname])

    _write_zip_parts(out_p, parts, order_hint=infos)
    chk = check_fields(out_p)

    all_alerts = rtf_res["alerts"] + html_res["alerts"]
    already_clean = (len(all_alerts) == 0 and len(chk.get("unrefreshed_placeholders") or []) == 0)
    return {
        "ok": chk["ok"] and (refreshed_count > 0 or already_clean),
        "output_path": str(out_p),
        "total_fields": len(live_fields),
        "refreshed_count": refreshed_count,
        "already_up_to_date": bool(refreshed_count == 0 and already_clean),
        "touched_parts": sorted(touched_parts),
        "alerts": all_alerts,
        "check": chk,
        "fallback_hint": None if chk["ok"] else fallback_hint,
    }


def _is_zotero_blocking_dialog(cls_name: str, title: str) -> bool:
    if (cls_name or "").strip() != "MozillaDialogClass":
        return False
    t_low = (title or "").lower()
    return any(k in t_low for k in ("zotero", "citation", "引文", "错误", "error", "warning"))


_NON_OFFICE_WINDOW_CLASSES = {
    "chrome_widgetwin_0",
    "chrome_widgetwin_1",
    "mozillawindowclass",
    "applicationframewindow",
    "notepad",
    "cabinetwclass",
    "explorewclass",
    "consolewindowclass",
    "cascadia_hosting_window_class",
    "mintty",
    "px_window_class",
}


def _is_office_writer_window(cls_name: str, title: str) -> bool:
    """判断顶层可见窗口是否属于 Microsoft Word 或 WPS 文字（WPS Writer）。"""
    cls = (cls_name or "").strip()
    cls_low = cls.lower()
    t_low = (title or "").strip().lower()
    if cls_low == "opusapp":
        return True
    if cls_low in ("wpsapp", "wpsmainwindow", "kwpsmainwindow", "wpsofficemainwindow") or cls_low.startswith(
        ("kso", "kwps", "wpsapp", "wpsmain", "prometheus", "kingsoft")
    ):
        return True
    if cls_low in _NON_OFFICE_WINDOW_CLASSES or not t_low:
        return False
    # 现代 WPS（Qt 外壳等）类名多为通用窗口类，结合标题特征识别，避免把记事本/资源管理器/浏览器误判为 WPS
    is_qt_or_generic_shell = cls_low.startswith(("qt", "qwidget"))
    has_writer_brand = any(tok in t_low for tok in ("wps writer", "wps 文字", "wps文字"))
    has_wps_office_doc = (
        "wps office" in t_low
        and any(ext in t_low for ext in (".docx", ".doc", ".wps", ".rtf", ".odt", "文字", "writer"))
        and not any(ext in t_low for ext in (".xlsx", ".xls", ".et", ".pptx", ".ppt", ".dps"))
    )
    if is_qt_or_generic_shell:
        return has_writer_brand or has_wps_office_doc
    # 其余未知自定义壳：仅当标题以 WPS Writer / WPS 文字品牌后缀结尾时才认作 WPS 文字窗口
    return bool(re.search(r"(?:^|[\s\-—–|])(?:wps\s*writer|wps\s*文字)$", t_low))


def unstick_zotero_dialog() -> dict[str, Any]:
    """温和解除卡住 Word/WPS COM 队列的 Zotero 弹窗（MozillaDialogClass），并只读列出活跃 Word/WPS 文档窗口。
    绝不强杀 Word、WPS 或 Zotero 主进程。"""
    if sys.platform != "win32":
        return {
            "ok": True,
            "available": False,
            "closed_dialogs": [],
            "office_windows": [],
            "note": "仅 Windows 支持窗口消息解堵",
        }
    try:
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        WM_CLOSE = 0x0010
        closed_dialogs: list[dict[str, Any]] = []
        office_windows: list[dict[str, Any]] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lp):
            if not u32.IsWindowVisible(hwnd):
                return True
            cls_buf = ctypes.create_unicode_buffer(256)
            u32.GetClassNameW(hwnd, cls_buf, 256)
            cls_name = cls_buf.value
            txt_len = u32.GetWindowTextLengthW(hwnd)
            txt_buf = ctypes.create_unicode_buffer(max(1, txt_len + 1))
            if txt_len > 0:
                u32.GetWindowTextW(hwnd, txt_buf, txt_len + 1)
            title = txt_buf.value
            if _is_zotero_blocking_dialog(cls_name, title):
                u32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                closed_dialogs.append({"hwnd": int(hwnd), "class": cls_name, "title": title})
            elif _is_office_writer_window(cls_name, title):
                app_kind = "word" if (cls_name.strip().lower() == "opusapp" and "wps" not in title.lower()) else "wps"
                office_windows.append({"hwnd": int(hwnd), "class": cls_name, "title": title, "app": app_kind})
            return True

        u32.EnumWindows(WNDENUMPROC(_cb), 0)
        return {
            "ok": True,
            "available": True,
            "closed_dialogs": closed_dialogs,
            "closed_count": len(closed_dialogs),
            "office_windows": office_windows,
        }
    except Exception as exc:
        return {"ok": False, "available": True, "error": f"窗口解堵失败: {exc}", "closed_dialogs": [], "office_windows": []}


def refresh_via_office_com(
    src_docx: str | pathlib.Path,
    out_docx: str | pathlib.Path,
    *,
    zotero_api: str = DEFAULT_ZOTERO_API,
    timeout: int = 60,
) -> dict[str, Any]:
    """可选补充路线：在 Windows 且安装 pywin32 时通过 Word COM 调用 ZoteroRefresh。

    不作为默认依赖；非 Windows 或无 pywin32 时优雅降级返回结构化诊断。
    内置前后无窗自动化进程 PID 快照清理，防止 WPS /Automation -Embedding 残留进程堆积。
    """
    src_p, out_p = _ensure_distinct_paths(src_docx, out_docx)
    if not src_p.is_file():
        raise FileNotFoundError(f"源文件不存在: {src_p}")

    if sys.platform != "win32":
        return {
            "ok": False,
            "available": False,
            "error": "Office COM 刷新仅支持 Windows 平台，请使用跨平台的 refresh_direct_http()",
            "output_path": None,
        }

    try:
        import win32com.client  # type: ignore[import-not-found]
    except ImportError:
        return {
            "ok": False,
            "available": False,
            "error": "未安装可选依赖 pywin32，无法使用 Office COM 刷新，请改用 refresh_direct_http()",
            "output_path": None,
        }

    if not zotero_ping(zotero_api=zotero_api):
        return {
            "ok": False,
            "available": True,
            "error": f"Zotero 本地服务未响应 ({zotero_api})，请先启动 Zotero",
            "output_path": None,
        }

    try:
        import docx_kit as _DK
        before_pids = _DK._snapshot_invisible_office_pids()
    except Exception:
        _DK = None
        before_pids = set()

    out_p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src_p, out_p)

    def _com_retry(fn, tries: int = 20, wait: float = 1.5):
        last = None
        for _ in range(tries):
            try:
                return fn()
            except Exception as e:
                last = e
                time.sleep(wait)
        raise RuntimeError(f"Word COM 持续繁忙: {last!r}")

    app = win32com.client.DispatchEx("Word.Application")
    time.sleep(1.0)
    doc = None
    try:
        def _init():
            app.Visible = True
            app.DisplayAlerts = 0
            return True

        _com_retry(_init)
        doc = _com_retry(lambda: app.Documents.Open(str(out_p), ReadOnly=False, AddToRecentFiles=False))
        _com_retry(lambda: app.Run("ZoteroRefresh"))

        def _snap():
            try:
                body_t = str(doc.Content.Text)
                fn_t = "".join(str(doc.Footnotes(i).Range.Text) for i in range(1, doc.Footnotes.Count + 1))
                return body_t + fn_t
            except Exception:
                return None

        last_snap = None
        stable = 0
        settled = False
        for _ in range(max(5, int(timeout))):
            time.sleep(1.0)
            cur = _snap()
            if cur is None:
                stable = 0
                continue
            stable = stable + 1 if cur == last_snap else 0
            last_snap = cur
            if PLACEHOLDER in cur:
                stable = 0
                continue
            if stable >= 4:
                settled = True
                break

        _com_retry(lambda: doc.Save(), tries=10, wait=1.5)
        try:
            doc.Close(False)
        except Exception:
            pass
        doc = None
    except Exception as exc:
        return {
            "ok": False,
            "available": True,
            "error": f"Office COM 刷新失败: {exc}",
            "output_path": str(out_p),
        }
    finally:
        if doc is not None:
            try:
                doc.Close(False)
            except Exception:
                pass
        try:
            app.Quit()
        except Exception:
            pass
        if _DK is not None:
            _DK._cleanup_new_invisible_office_pids(before_pids)

    chk = check_fields(out_p)
    return {
        "ok": settled and chk["ok"],
        "available": True,
        "settled": settled,
        "output_path": str(out_p),
        "check": chk,
    }
