# -*- coding: utf-8 -*-
"""
PaperPiggy 统一学术稿件质量体检门控（纯 Python 标准库，零第三方依赖）

支持格式：
  - .docx（OOXML 内存中只读接受全部修订 + fldChar 状态机屏蔽域代码 + XML 脚注/尾注解析）
  - .md / .markdown / .txt（支持数字与语义标签脚注、多行脚注定义、代码块跳过）

三层架构：
  1. 通用不可违背硬红线（所有 Profile 默认开启）：
     - 内部引用符与本地跳页链接泄露（«key:...» / key=... / 127.0.0.1 / localhost）
     - 正文污染与未填占位防火墙（draft 模式告警，submission 模式硬拦截）
     - 脚注/尾注完整性（ID 重复、撞分隔符 ID、缺定义、孤儿脚注）
     - DOCX 正文/脚注残留 Markdown 符号（不误伤实证统计显著性星号 ***）
     - 中文正文引号卫生（全角引号配平、半角直引号与直角引号检测；自动豁免英文段与日文假名段）
  2. 可选学科体例档案（profile）：
     - general（默认）：仅通用硬红线 + 基础报数指标
     - cn-law：叠加中文法学常用体检提醒与两栏数字报数（不判失败）
     - cn-law-strict：将注码置于标点前、禁重复引注词、禁「参见」、中西文零空格、禁正文破折号升为硬检查
     - en-journal：英文期刊投稿检查（直弯引号一致性、残留中文标点、英文常见占位词）
  3. 用户自定义规则（custom_rules dict 或 JSON 文件）：
     - forbid_phrases / allow_phrases / note_before_punct / forbid_dash /
       forbid_repeat_cite / forbid_canjian / forbid_cjk_ascii_space /
       forbid_corner_brackets / ignore_rules

设计原则（反指标异化）：
  字数、段落数、直接引语占比、标题字数、中文数字两栏分布、学者具名提示等
  一律归入 metrics / advisories（只报数、永不判失败、不设删减配额）。

用法：
  python draft_gate.py <file> [--draft|--submission] [--profile general|cn-law|cn-law-strict|en-journal] [--rules rules.json] [--json]

退出码：
  0 = 全部硬检查通过（submission 模式下同时要求零正文污染/未填占位）
  1 = 存在硬检查违规（或 submission 模式下存在正文污染/未填占位）
  2 = 文件不存在、参数错误或解析失败
"""

from __future__ import annotations

import argparse
import copy
import io
import json
import pathlib
import re
import sys
import zipfile
from typing import Any
from xml.etree import ElementTree as ET

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"

VALID_PROFILES = ("general", "cn-law", "cn-law-strict", "en-journal")
VALID_MODES = ("draft", "submission")

# ---------- 基础字符集与通用正则 ----------
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
URL_RE = re.compile(r"https?://\S+")

# PaperPiggy 自身内部标记与本地跳页链接泄露
PAPERPIGGY_LEAK_RE = re.compile(
    r"«key:[^»]*»|«key:|"
    r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?(?:/\S*)?|"
    r"(?<![A-Za-z0-9_])key=[A-Z0-9]{6,12}\b|"
    r"\[key:[A-Z0-9]{6,12}\]|"
    r"(?<![A-Za-z0-9_])key:[A-Z0-9]{6,12}\b|"
    r"\bSTAT-[0-9A-Z]{4,}\b"
)

# 正文污染 / 未填占位关键词（精确排除法学术语“待核准”以及常规学术表述“有待补充/尚待确认/有待核实”）
POLLUTION_KW_RE = re.compile(
    r"(?:(?<![有尚仍亟亦尚待])待核(?!准|实)|(?<![有尚仍亟亦])待补[充齐入写]?|待回填|(?<![有尚仍亟亦])待确认|待替换|待真实实验替换|请用户替换|请认领或删|"
    r"回填模板|PLANNING DATA|\bmock_[a-zA-Z0-9_]+|\bsynthetic_[a-zA-Z0-9_]+|"
    r"\bTODO\b|\bTBD\b|\bFIXME\b|"
    r"【(?:表位|图位|待补|待核|占位|插入)[^】]*】|"
    r"\[(?:表位|图位|待补|待核|占位|插入)[^\]]*\])"
)

# 英文投稿常见占位词（避开学术引文正常括注如 [author's emphasis]）
EN_POLLUTION_KW_RE = re.compile(
    r"(?:\[(?:INSERT(?:\s|$)|ADD(?:\s+(?:CITE|REF|TEXT|HERE)|$)|CITE(?:\s|$)|CITATION\s+NEEDED|AUTHOR(?:\s*(?:NAME|BLINDED|INFO|OMITTED)|$)|BLINDED(?:\s|$)|REF(?:\s+NEEDED|$)|TABLE\s+HERE|FIGURE\s+HERE)[^\]]*\]|"
    r"\bXXX\b|\bLorem ipsum\b)",
    flags=re.I,
)

# 合法方括号（国别标、GB/T 文献类型码、法律修订年份标注、纯数字注码、Markdown 脚注引用）
LEGAL_BRACKET_RE = re.compile(
    r"^(\[\^[^\]]+\]|\[\d+(?:[-—–]\d+)?\]|〔\d+〕|"
    r"\[\d{4}年?(?:修改|修订|修正|通过|施行|颁布)\]|"
    r"\[(?:美|日|德|英|法|意|荷|澳|加|台|港|奥|瑞|苏|俄|韩|古希腊|古罗马|新加坡|新西兰|比利时|瑞典|挪威|丹麦|芬兰|西班牙|葡萄牙|波兰|巴西|印度)\]|"
    r"\[(?:J|M|D|C|N|R|S|P|G|A|Z|DB|CP|EB)(?:/[A-Z]+)?\])$"
)

BRACKET_SPAN_RE = re.compile(r"([\[［][^\]］]{1,48}[\]］])")
INSTR_HINT_RE = re.compile(
    r"(?:以脚注|补[充齐入写]?|替换|此处|待[核补查]|列一下|插入|核对|删[除掉]|修改|改写|过渡|加上|说明一下)"
)

# DOCX 中残留的 Markdown 语法（精确避开实证显著性星号如 0.100***、(0.045)**、p<0.05* 与单独作者星号 *）
STAT_SIG_STAR_RE = re.compile(r"(?:\b\d+(?:\.\d+)?|\)|p\s*[<≤]\s*0?\.\d+)\*{1,3}(?!\w)", flags=re.I)
DOCX_MD_BOLD_RE = re.compile(r"(?<!\*)\*\*[^\s*](?:[^*]*[^\s*])?\*\*(?!\*)")
DOCX_MD_BACKTICK_RE = re.compile(r"`[^`\n]+`|`")
DOCX_MD_FNREF_RE = re.compile(r"\[\^[^\s\]]+\]")
DOCX_MD_HEADING_RE = re.compile(r"^#{1,6}\s+\S")

# 中文全角标点（用于 en-journal 检测英文段残留中文标点；严禁包含英文通用的弯引号 “”‘’）
CN_PUNCT_RE = re.compile(r"[，。；：！？、（）【】《》「」『』〔〕]")

# ---------- 中文法学体例正则（仅 cn-law / cn-law-strict 启用） ----------
REPEAT_CITE_RE = re.compile(
    r"(?:前引|同前注|同上注|\bIbid\.?|\bibid\.?|\bop\.\s*cit\.?|\bloc\.\s*cit\.?)"
)
FOOTNOTE_CANJIAN_RE = re.compile(r"(?:^|[，。；\s])(?<!另)(?<!转引)参见")
FOOTNOTE_LING_CANJIAN_RE = re.compile(r"另参见")
CJK_ASCII_SPACE_RE = re.compile(
    r"([\u4e00-\u9fff][ \t]+[A-Za-z0-9]|[A-Za-z0-9][ \t]+[\u4e00-\u9fff])"
)
MD_NOTE_AFTER_PUNCT_RE = re.compile(r"[。，、；：！？][”’）]?\s*\[\^[^\]]+\]")
TEXT_NOTE_AFTER_PUNCT_RE = re.compile(r"[。，、；：！？][”’）]?(?:\[\d+\]|〔\d+〕)")

# ---------- 中文数字五类法学常规例外两栏报数（只报数不判失败） ----------
CN_NUM = "〇零一二三四五六七八九十百千万两"
EX_ARTICLE = re.compile(
    r"第[" + CN_NUM + r"]+(条|款|项|编|章|节|号|批|届|次)(之[" + CN_NUM + r"]+)?"
)
EX_ORDINAL = re.compile(r"[一二三四五六七八九]是")
EX_FIXED = [
    "一事不再罚", "两高", "两高两部", "两高三部", "三大法系", "三大刊", "一体化",
    "一律", "一般", "一旦", "一方面", "另一方面", "进一步", "一步", "一致", "一体",
    "一并", "统一", "一系列", "一定", "唯一", "同一", "另一", "单一", "不一",
    "一元", "二元", "三元", "多元", "一时", "一贯", "一直", "一样", "万一",
    "第一", "第二", "第三", "第四", "第五", "第六", "第七", "第八", "第九", "第十",
    "两难", "一二", "这一", "之一", "那一", "某一", "任一", "其一", "其二", "其三",
    "其四", "其五", "一切", "一套", "一整", "一件", "一场", "一带", "一如", "一举",
    "一概", "一味", "一头", "一线", "一环", "一角", "一手", "一面", "缺一不可",
    "一一", "一刀切", "一放了之", "一罚了之", "一判了之", "一关了之", "一诉了之",
    "一了百了", "一以贯之", "一视同仁", "一揽子", "五位一体",
    "六大保护", "三审终审", "两审终审", "四级两审", "三阶层", "四要件",
    "百年", "千年", "万分", "千方百计", "百般", "千差万别", "十分", "百分",
    "零散", "零星", "一脉", "一脉相承", "一度", "无一不是", "一审判决", "二审判决",
    "一审", "二审", "再审", "翻一番", "十余年", "二十余年", "百余年",
]
QUANT_STRUCT = re.compile(
    r"^[一二三四五六七八九十两]("
    r"项|个|种|层|段|类|方面|端|头|道|点|步|面|方|重|途|径|轨|线|维|翼|极|难|义|论|说|"
    r"侧|栏|语|处|组|级|轮|时|者|事|回|则|半|成|来|下|上|中|之)"
)

# ---------- 学者具名检测（只作辅助提示，不判失败） ----------
SURNAMES = (
    "王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董袁潘于蒋蔡"
    "余杜叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛闫段雷侯"
    "龙史陶黎贺顾毛郝龚邵万钱严覃武戴莫孔向汤狄卞童"
)
NAMED_SCHOLAR_RE = re.compile(
    r"[" + SURNAMES + r"][\u4e00-\u9fff]{1,2}(?:教授|老师|学者|博士|研究员|院长)?(?:认为|指出|主张|提出|强调|批评|反对|统计|调研)"
)

# 韩文字符异常漏入检测（常见于外文题录乱码或机器识别误拼）
HANGUL_RE = re.compile(r"[\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318F]")

# 常见对冲/防御叠甲/审稿回复口吻提醒词（仅提醒，永不判失败）
HEDGE_TONE_WORDS = [
    "或许", "似乎", "大体上", "恐怕", "在某种程度上", "在一定程度上",
    "不难看出", "显而易见", "众所周知", "值得注意的是", "需要指出的是",
    "不可否认", "毋庸置疑", "综上所述", "总而言之",
    "该指标反映的是", "用于避免口径悬空", "这只是", "这里仅作说明",
    "本文并非旨在", "需要特别说明的是", "换言之并非", "谨此说明",
]


def cjk_count(text: str) -> int:
    return len(CJK_RE.findall(text))


def word_count_en(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", text))


def is_english_dominant(text: str) -> bool:
    """判断段落是否为英文为主（如英文标题、Abstract、Keywords、英文正文/参考文献）。"""
    s = text.strip()
    if not s:
        return False
    if re.match(r"^(?:Abstract|Key\s*words|Keywords|References|Acknowledgements?)\b", s, flags=re.I):
        return True
    cjk = cjk_count(s)
    ascii_letters = len(re.findall(r"[A-Za-z]", s))
    if ascii_letters >= 12 and cjk == 0:
        return True
    return ascii_letters >= 20 and ascii_letters > cjk * 3


def is_chinese_heading_text(text: str) -> tuple[bool, int, str]:
    """返回 (是否中文章节标题, 层级 1/2/3, 剥离序号后的核心标题)。"""
    s = text.strip()
    m1 = re.match(r"^([一二三四五六七八九十]+)、\s*(.+)$", s)
    if m1:
        return True, 1, m1.group(2).strip()
    m2 = re.match(r"^（([一二三四五六七八九十]+)）\s*(.+)$", s)
    if m2:
        return True, 2, m2.group(2).strip()
    m3 = re.match(r"^(\d+)\.\s*(.+)$", s)
    if m3 and len(s) <= 40 and not s.endswith("。"):
        return True, 3, m3.group(2).strip()
    return False, 0, s


def accept_revisions_in_memory(root: ET.Element) -> ET.Element:
    """对 OOXML 根节点在内存中只读接受全部修订（绝不改原文件）。

    处理逻辑：
      - 深拷贝 XML 树；
      - 移除 w:del / w:moveFrom / w:delText（保留 w:pPr/w:rPr/w:del 以便必要时知晓段落标记删除，其下无文本）；
      - 移除格式修订历史（*Change，如 rPrChange / pPrChange / sectPrChange）；
      - 原地展开 w:ins / w:moveTo 的子节点。
    """
    cloned = copy.deepcopy(root)
    parent_map = {child: parent for parent in cloned.iter() for child in parent}

    # 1. 删除内容类删除修订与格式修订历史
    for el in list(cloned.iter()):
        tag = el.tag
        if tag in (f"{W}del", f"{W}moveFrom", f"{W}delText") or (
            tag.startswith(W) and tag[len(W):].endswith("Change")
        ):
            par = parent_map.get(el)
            if par is None:
                continue
            if tag == f"{W}del" and par.tag == f"{W}rPr":
                gpar = parent_map.get(par)
                if gpar is not None and gpar.tag == f"{W}pPr":
                    continue
            try:
                par.remove(el)
            except ValueError:
                pass

    # 2. 重建 parent_map 后展开 w:ins / w:moveTo
    parent_map = {child: parent for parent in cloned.iter() for child in parent}
    for tag in (f"{W}ins", f"{W}moveTo"):
        for el in list(cloned.iter(tag)):
            par = parent_map.get(el)
            if par is None:
                continue
            if par.tag == f"{W}rPr":
                gpar = parent_map.get(par)
                if gpar is not None and gpar.tag == f"{W}pPr":
                    try:
                        par.remove(el)
                    except ValueError:
                        pass
                    continue
            try:
                idx = list(par).index(el)
            except ValueError:
                continue
            children = list(el)
            for ch in children:
                el.remove(ch)
                par.insert(idx, ch)
                parent_map[ch] = par
                idx += 1
            par.remove(el)
    return cloned


def extract_docx_para_with_notes(p_el: ET.Element) -> tuple[str, list[str], list[str], list[tuple[str, str]]]:
    """提取段落接受修订后的可见纯文本，并用 fldChar 深度状态机屏蔽域代码（如 Zotero JSON）。

    返回：(可见文本, footnote_ref_ids, endnote_ref_ids, after_punct_hits)
    """
    chunks: list[str] = []
    after_punct_hits: list[tuple[str, str]] = []
    fn_refs: list[str] = []
    en_refs: list[str] = []

    # 栈记录嵌套域状态："code"（begin..separate）或 "result"（separate..end）
    fld_stack: list[str] = []

    def _in_code() -> bool:
        return "code" in fld_stack

    for elem in p_el.iter():
        tag = elem.tag
        if tag == f"{W}fldChar":
            ftype = elem.get(f"{W}fldCharType", "")
            if ftype == "begin":
                fld_stack.append("code")
            elif ftype == "separate":
                if fld_stack:
                    fld_stack[-1] = "result"
            elif ftype == "end":
                if fld_stack:
                    fld_stack.pop()
        elif tag == f"{W}instrText":
            continue
        elif tag == f"{W}t" and not _in_code():
            if elem.text:
                chunks.append(elem.text)
        elif tag == f"{W}tab" and not _in_code():
            chunks.append("\t")
        elif tag in (f"{W}footnoteReference", f"{W}endnoteReference") and not _in_code():
            nid = elem.get(f"{W}id")
            if nid is not None:
                if tag == f"{W}footnoteReference":
                    fn_refs.append(nid)
                else:
                    en_refs.append(nid)
            cur = "".join(chunks).rstrip()
            if cur and cur[-1] in "。，、；：！？":
                after_punct_hits.append((nid or "?", cur[-20:]))
            elif len(cur) >= 2 and cur[-1] in "”’）" and cur[-2] in "。，、；：！？":
                after_punct_hits.append((nid or "?", cur[-20:]))

    return "".join(chunks), fn_refs, en_refs, after_punct_hits


def _parse_notes_part(
    xml_bytes: bytes,
    item_tag: str,
    kind_label: str,
) -> tuple[list[dict[str, str]], list[str], list[str]]:
    """解析 footnotes.xml 或 endnotes.xml，返回 (notes_list, content_ids, integrity_issues)。"""
    root = accept_revisions_in_memory(ET.fromstring(xml_bytes))
    notes: list[dict[str, str]] = []
    content_ids: list[str] = []
    issues: list[str] = []

    sep_ids: set[str] = set()
    all_items = root.findall(f"{W}{item_tag}")
    for item in all_items:
        nid = item.get(f"{W}id", "")
        ntype = item.get(f"{W}type", "")
        if ntype in ("separator", "continuationSeparator", "continuationNotice"):
            sep_ids.add(nid)

    seen_ids: set[str] = set()
    for item in all_items:
        nid = item.get(f"{W}id", "")
        ntype = item.get(f"{W}type", "")
        if ntype in ("separator", "continuationSeparator", "continuationNotice"):
            continue
        if nid in seen_ids:
            issues.append(f"{kind_label} ID 重复: {nid}")
        seen_ids.add(nid)
        if nid in sep_ids:
            issues.append(f"{kind_label}内容 ID 撞分隔符编号: {nid}")
        content_ids.append(nid)

        txt_parts = []
        for p in item.findall(f"{W}p"):
            ptxt, _, _, _ = extract_docx_para_with_notes(p)
            if ptxt.strip():
                txt_parts.append(ptxt.strip())
        notes.append({"id": nid, "kind": item_tag, "text": " ".join(txt_parts)})

    return notes, content_ids, issues


def load_docx(path: pathlib.Path | str) -> dict[str, Any]:
    path = pathlib.Path(path)
    with zipfile.ZipFile(path, "r") as z:
        names = set(z.namelist())
        if "word/document.xml" not in names:
            raise ValueError("DOCX 缺少 word/document.xml")

        doc_root = accept_revisions_in_memory(ET.fromstring(z.read("word/document.xml")))

        footnotes: list[dict[str, str]] = []
        endnotes: list[dict[str, str]] = []
        fn_def_ids: list[str] = []
        en_def_ids: list[str] = []
        fn_integrity_issues: list[str] = []

        if "word/footnotes.xml" in names:
            footnotes, fn_def_ids, fn_issues = _parse_notes_part(
                z.read("word/footnotes.xml"), "footnote", "脚注"
            )
            fn_integrity_issues.extend(fn_issues)

        if "word/endnotes.xml" in names:
            endnotes, en_def_ids, en_issues = _parse_notes_part(
                z.read("word/endnotes.xml"), "endnote", "尾注"
            )
            fn_integrity_issues.extend(en_issues)

    body_paras: list[str] = []
    table_paras: list[str] = []
    headings: list[dict[str, Any]] = []
    all_fn_refs: list[str] = []
    all_en_refs: list[str] = []
    xml_after_punct: list[str] = []
    in_references = False
    ref_paras: list[str] = []

    body_el = doc_root.find(f"{W}body")
    if body_el is None:
        raise ValueError("DOCX 缺少 w:body")

    def _iter_body_blocks(container):
        for child in container:
            if child.tag in (f"{W}p", f"{W}tbl"):
                yield child
            elif child.tag == f"{W}sdt":
                sdt_c = child.find(f"{W}sdtContent")
                if sdt_c is not None:
                    yield from _iter_body_blocks(sdt_c)

    for child in _iter_body_blocks(body_el):
        if child.tag == f"{W}p":
            style = ""
            pPr = child.find(f"{W}pPr")
            if pPr is not None:
                pStyle = pPr.find(f"{W}pStyle")
                if pStyle is not None:
                    style = pStyle.get(f"{W}val", "")
            txt, fn_refs, en_refs, ap_hits = extract_docx_para_with_notes(child)
            all_fn_refs.extend(fn_refs)
            all_en_refs.extend(en_refs)
            for nid, ctx in ap_hits:
                xml_after_punct.append(f"注[{nid}]前文: ...{ctx}")

            s = txt.strip()
            if not s:
                continue

            if re.match(r"^(?:参考文献|References)[：:]?$", s, flags=re.I):
                in_references = True
                continue
            if in_references:
                ref_paras.append(s)
                continue

            is_h, lvl, core = is_chinese_heading_text(s)
            low_style = style.lower()
            if low_style.startswith("heading") or style in ("1", "2", "3", "4") or is_h:
                if not is_h:
                    if style in ("1", "Heading1") or low_style == "heading 1":
                        lvl = 1
                    elif style in ("2", "Heading2") or low_style == "heading 2":
                        lvl = 2
                    elif style in ("3", "Heading3") or low_style == "heading 3":
                        lvl = 3
                    else:
                        lvl = 0
                    core = s
                headings.append({"level": lvl, "text": s, "core": core, "style": style})
            else:
                body_paras.append(s)
        elif child.tag == f"{W}tbl":
            for p in child.iter(f"{W}p"):
                txt, fn_refs, en_refs, ap_hits = extract_docx_para_with_notes(p)
                all_fn_refs.extend(fn_refs)
                all_en_refs.extend(en_refs)
                for nid, ctx in ap_hits:
                    xml_after_punct.append(f"表内注[{nid}]前文: ...{ctx}")
                s = txt.strip()
                if s:
                    table_paras.append(s)

    # 脚注引用与定义双向一致性检查
    fn_ref_set = set(all_fn_refs)
    fn_def_set = set(fn_def_ids)
    if all_fn_refs or fn_def_ids:
        missing_fn = [fid for fid in all_fn_refs if fid not in fn_def_set]
        orphan_fn = [fid for fid in fn_def_ids if fid not in fn_ref_set]
        if missing_fn:
            fn_integrity_issues.append(f"正文引用了不存在的脚注 ID: {missing_fn[:10]}")
        if orphan_fn:
            fn_integrity_issues.append(f"存在正文未引用的孤立脚注定义 ID: {orphan_fn[:10]}")

    # 尾注引用与定义双向一致性检查
    en_ref_set = set(all_en_refs)
    en_def_set = set(en_def_ids)
    if all_en_refs or en_def_ids:
        missing_en = [eid for eid in all_en_refs if eid not in en_def_set]
        orphan_en = [eid for eid in en_def_ids if eid not in en_ref_set]
        if missing_en:
            fn_integrity_issues.append(f"正文引用了不存在的尾注 ID: {missing_en[:10]}")
        if orphan_en:
            fn_integrity_issues.append(f"存在正文未引用的孤立尾注定义 ID: {orphan_en[:10]}")

    return {
        "kind": "docx",
        "body_paras": body_paras,
        "table_paras": table_paras,
        "headings": headings,
        "footnotes": footnotes + endnotes,
        "ref_paras": ref_paras,
        "xml_after_punct": xml_after_punct,
        "fn_integrity_issues": fn_integrity_issues,
    }


def load_markdown(path: pathlib.Path | str) -> dict[str, Any]:
    path = pathlib.Path(path)
    raw = path.read_text(encoding="utf-8")

    # 逐行解析，先精确剥离所有脚注定义（支持分散在文末或节末的 [^label]: 定义及多行缩进续行），避免被正文引用误切
    lines = raw.splitlines()
    main_lines: list[str] = []
    footnotes: list[dict[str, str]] = []
    fn_integrity_issues: list[str] = []
    seen_fn_ids: set[str] = set()

    in_code = False
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            main_lines.append(line)
            i += 1
            continue
        if not in_code:
            m_def = re.match(r"^\[\^([^\s\]]+)\]:\s*(.*)$", line)
            if m_def:
                fid = m_def.group(1)
                buf = [m_def.group(2).strip()]
                i += 1
                while i < len(lines) and (lines[i].startswith("    ") or lines[i].startswith("\t")):
                    buf.append(lines[i].strip())
                    i += 1
                if fid in seen_fn_ids:
                    fn_integrity_issues.append(f"Markdown 脚注定义重复: [^{fid}]")
                seen_fn_ids.add(fid)
                footnotes.append({"id": fid, "kind": "footnote", "text": " ".join(x for x in buf if x)})
                continue
        main_lines.append(line)
        i += 1

    main_text = "\n".join(main_lines)

    # 排除代码块后再统计正文脚注引用
    main_no_code = re.sub(r"```.*?```", "", main_text, flags=re.S)
    body_refs = re.findall(r"\[\^([^\s\]]+)\]", main_no_code)
    fn_ids = [f["id"] for f in footnotes]
    if body_refs or fn_ids:
        fn_id_set = set(fn_ids)
        body_ref_set = set(body_refs)
        missing = [r for r in body_refs if r not in fn_id_set]
        unused = [f for f in fn_ids if f not in body_ref_set]
        if missing:
            fn_integrity_issues.append(f"正文注码缺少对应定义: {missing[:10]}")
        if unused:
            fn_integrity_issues.append(f"存在正文未引用的孤立脚注定义: {unused[:10]}")

    body_paras: list[str] = []
    table_paras: list[str] = []
    headings: list[dict[str, Any]] = []
    ref_paras: list[str] = []
    in_code = False
    in_references = False

    for line in main_lines:
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not s:
            continue
        if re.match(r"^#{1,3}\s*(?:参考文献|References)[：:]?$", s, flags=re.I) or re.match(
            r"^(?:参考文献|References)[：:]?$", s, flags=re.I
        ):
            in_references = True
            continue
        if in_references:
            ref_paras.append(s)
            continue

        # Markdown 表格行
        if s.startswith("|") and s.endswith("|"):
            if not re.fullmatch(r"\|[\s:|-]+\|", s):
                table_paras.append(s)
            continue

        mh = re.match(r"^(#{1,4})\s+(.+)$", s)
        if mh:
            hashes, htxt = mh.group(1), mh.group(2).strip()
            is_h, clvl, core = is_chinese_heading_text(htxt)
            lvl = clvl if is_h else max(0, len(hashes) - 1)
            headings.append({"level": lvl, "text": htxt, "core": core, "style": f"md-h{len(hashes)}"})
            continue

        is_h, clvl, core = is_chinese_heading_text(s)
        if is_h:
            headings.append({"level": clvl, "text": s, "core": core, "style": "cn-heading"})
            continue

        if re.match(r"^[-*_]{3,}$", s):
            continue
        body_paras.append(s)

    return {
        "kind": "md",
        "body_paras": body_paras,
        "table_paras": table_paras,
        "headings": headings,
        "footnotes": footnotes,
        "ref_paras": ref_paras,
        "xml_after_punct": [],
        "fn_integrity_issues": fn_integrity_issues,
    }


def strip_md_syntax(text: str) -> str:
    """清理 Markdown 链接、行内代码与脚注标记，便于汉字与空格统计。"""
    t = re.sub(r"\[\^[^\s\]]+\]", "", text)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"`[^`]+`", "", t)
    return t


def _mask_allowed_phrases(text: str, allow_phrases: list[str]) -> str:
    if not allow_phrases:
        return text
    out = text
    for ph in sorted((p for p in allow_phrases if p), key=len, reverse=True):
        out = out.replace(ph, " " * len(ph))
    return out


def check_chinese_numerals(cn_body_paras: list[str]) -> tuple[list[tuple[int, str, str]], list[tuple[int, str, str]]]:
    """例外五类之外的中文数字分两栏报数（只报数、永不判失败）。"""
    quant_hits: list[tuple[int, str, str]] = []
    verifiable_hits: list[tuple[int, str, str]] = []
    for idx, p in enumerate(cn_body_paras, 1):
        masked = EX_ARTICLE.sub(lambda m: "　" * len(m.group(0)), p)
        masked = re.sub(r"[" + CN_NUM + r"]+届", lambda m: "　" * len(m.group(0)), masked)
        masked = re.sub(r"\d+(?:\.\d+)?[万亿千百]", lambda m: "　" * len(m.group(0)), masked)
        masked = EX_ORDINAL.sub("　　", masked)
        for w in sorted(EX_FIXED, key=len, reverse=True):
            masked = masked.replace(w, "　" * len(w))
        masked = re.sub(r"“[^”]*”", lambda m: "　" * len(m.group(0)), masked)
        masked = re.sub(r"《[^》]*》", lambda m: "　" * len(m.group(0)), masked)
        for m in re.finditer(r"[" + CN_NUM + r"]+", masked):
            seg = p[max(0, m.start() - 10): m.end() + 12]
            tail = p[m.start(): m.start() + 4]
            if re.match(
                r"^[" + CN_NUM + r"]+(?:年|个月|月|日|天|周岁|岁|人|件|起|案|宗|页|篇|条|元|万|亿|倍|小时|分钟)",
                p[m.start():],
            ):
                verifiable_hits.append((idx, m.group(0), seg))
            elif QUANT_STRUCT.match(tail):
                quant_hits.append((idx, m.group(0), seg))
            else:
                verifiable_hits.append((idx, m.group(0), seg))
    return quant_hits, verifiable_hits


def _resolve_custom_rules(custom_rules: dict[str, Any] | str | pathlib.Path | None) -> dict[str, Any]:
    if custom_rules is None:
        return {}
    if isinstance(custom_rules, (str, pathlib.Path)):
        p = pathlib.Path(custom_rules)
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("自定义规则 JSON 顶层必须是对象")
        return data
    if isinstance(custom_rules, dict):
        return dict(custom_rules)
    raise TypeError("custom_rules 必须是 dict、JSON 文件路径或 None")


def _detect_docx_md_leak(text: str) -> list[str]:
    """检测 DOCX 文本中残留的 Markdown 符号，精确放行实证统计显著性星号与孤立作者星号。"""
    hits: list[str] = []
    masked_stat = STAT_SIG_STAR_RE.sub("", text)
    if DOCX_MD_BOLD_RE.search(masked_stat):
        hits.append("bold(**)")
    if DOCX_MD_BACKTICK_RE.search(text):
        hits.append("backtick(`)")
    if DOCX_MD_FNREF_RE.search(text):
        hits.append("md_footnote([^...])")
    if DOCX_MD_HEADING_RE.search(text.strip()):
        hits.append("md_heading(#)")
    return hits


def _has_cn_straight_quote(no_url_text: str) -> bool:
    """检查中文正文段落中的半角直引号（放行夹杂英文单词内部的所有格/缩写撇号如 Smith's / don't）。"""
    if '"' in no_url_text:
        return True
    for m in re.finditer(r"'", no_url_text):
        pos = m.start()
        prev_is_alpha = pos > 0 and no_url_text[pos - 1].isascii() and no_url_text[pos - 1].isalpha()
        next_is_alpha = pos + 1 < len(no_url_text) and no_url_text[pos + 1].isascii() and no_url_text[pos + 1].isalpha()
        if prev_is_alpha and next_is_alpha:
            continue
        return True
    return False


def audit_document(
    doc: dict[str, Any],
    mode: str = "draft",
    profile: str = "general",
    custom_rules: dict[str, Any] | str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """对已加载的文档结构执行三层体检门控。"""
    if mode not in VALID_MODES:
        raise ValueError(f"不支持的 mode: {mode}（可选: {VALID_MODES}）")
    if profile not in VALID_PROFILES:
        raise ValueError(f"不支持的 profile: {profile}（可选: {VALID_PROFILES}）")

    rules = _resolve_custom_rules(custom_rules)
    forbid_phrases: list[str] = [str(x) for x in rules.get("forbid_phrases", []) if str(x)]
    allow_phrases: list[str] = [str(x) for x in rules.get("allow_phrases", []) if str(x)]
    ignore_rules: set[str] = {str(x) for x in rules.get("ignore_rules", [])}

    # 决定各学科/可配置规则是否作为硬检查
    strict_cn_law = profile == "cn-law-strict"
    is_cn_law = profile in ("cn-law", "cn-law-strict")
    is_en_journal = profile == "en-journal"

    hard_note_before_punct = bool(rules.get("note_before_punct", strict_cn_law))
    hard_forbid_dash = bool(rules.get("forbid_dash", strict_cn_law))
    hard_repeat_cite = bool(rules.get("forbid_repeat_cite", strict_cn_law))
    hard_canjian = bool(rules.get("forbid_canjian", strict_cn_law))
    hard_cjk_space = bool(rules.get("forbid_cjk_ascii_space", strict_cn_law))
    hard_corner_brackets = bool(rules.get("forbid_corner_brackets", True))
    hard_hangul = bool(rules.get("forbid_hangul", False))
    skip_title_len = bool(rules.get("skip_title_len", False))

    body_paras: list[str] = doc.get("body_paras", [])
    table_paras: list[str] = doc.get("table_paras", [])
    headings: list[dict[str, Any]] = doc.get("headings", [])
    footnotes: list[dict[str, Any]] = doc.get("footnotes", [])
    ref_paras: list[str] = doc.get("ref_paras", [])

    if is_en_journal:
        en_body_paras = [p for p in body_paras if cjk_count(p) == 0 or len(re.findall(r"[A-Za-z]", p)) > cjk_count(p)]
        cn_body_paras = [p for p in body_paras if p not in en_body_paras]
    else:
        cn_body_paras = [p for p in body_paras if not is_english_dominant(p)]
        en_body_paras = [p for p in body_paras if is_english_dominant(p)]

    # Layer 1 通用硬红线 + Layer 2/3 启用的硬检查
    hard_fails: dict[str, list[str]] = {
        "paperpiggy_leak": [],
        "footnote_integrity": list(doc.get("fn_integrity_issues", [])),
        "docx_markdown_leak": [],
        "straight_quotes_body": [],
        "unbalanced_fullwidth_quotes": [],
        "corner_brackets_body": [],
    }
    if hard_note_before_punct:
        hard_fails["note_after_punct"] = list(doc.get("xml_after_punct", []))
    if hard_repeat_cite:
        hard_fails["repeat_cite"] = []
    if hard_canjian:
        hard_fails["footnote_canjian"] = []
    if hard_cjk_space:
        hard_fails["cjk_ascii_space"] = []
    if hard_forbid_dash:
        hard_fails["body_em_dash"] = []
    if is_en_journal:
        hard_fails["en_stray_cn_punct"] = []
        hard_fails["en_mixed_quote_style"] = []
    if forbid_phrases:
        hard_fails["custom_forbidden_phrases"] = []
    if hard_hangul:
        hard_fails["hangul_leak"] = []

    pollution_hits: list[str] = []
    advisories: dict[str, list[str]] = {
        "note_after_punct": [] if hard_note_before_punct else list(doc.get("xml_after_punct", [])),
        "repeat_cite": [],
        "footnote_canjian": [],
        "footnote_ling_canjian": [],
        "cjk_ascii_space": [],
        "body_em_dash": [],
        "heading_length_outside_8_15": [],
        "heading_special_elements": [],
        "named_scholars_body": [],
        "hedge_tone": [],
        "hangul_leak": [],
    }

    def _scan_pollution(label: str, raw_text: str) -> None:
        masked = _mask_allowed_phrases(raw_text, allow_phrases)
        if POLLUTION_KW_RE.search(masked):
            hits = POLLUTION_KW_RE.findall(masked)
            pollution_hits.append(f"{label} 命中占位/过程词 {hits}: {raw_text[:65]}")
        if EN_POLLUTION_KW_RE.search(masked):
            hits = EN_POLLUTION_KW_RE.findall(masked)
            pollution_hits.append(f"{label} 命中英文占位词 {hits}: {raw_text[:65]}")
        for bm in BRACKET_SPAN_RE.finditer(masked):
            tok = bm.group(1)
            if LEGAL_BRACKET_RE.match(tok):
                continue
            if INSTR_HINT_RE.search(tok):
                pollution_hits.append(f"{label} 疑似未清理过程指令 {tok}")

    def _scan_leak_and_custom(label: str, raw_text: str) -> None:
        masked = _mask_allowed_phrases(raw_text, allow_phrases)
        if PAPERPIGGY_LEAK_RE.search(masked):
            hard_fails["paperpiggy_leak"].append(f"{label}: {PAPERPIGGY_LEAK_RE.findall(masked)}")
        if forbid_phrases:
            for ph in forbid_phrases:
                if ph in masked:
                    hard_fails["custom_forbidden_phrases"].append(f"{label} 命中「{ph}」: {raw_text[:60]}")
        if HANGUL_RE.search(masked):
            msg = f"{label}: {raw_text[:60]}"
            if hard_hangul:
                hard_fails["hangul_leak"].append(msg)
            elif is_cn_law:
                advisories["hangul_leak"].append(msg)

    # --- 1. 扫描中文正文段落 ---
    total_ldq = total_rdq = total_lsq = total_rsq = 0
    for idx, p in enumerate(cn_body_paras, 1):
        clean_p = strip_md_syntax(p) if doc["kind"] == "md" else p
        no_url = URL_RE.sub("", clean_p)

        _scan_leak_and_custom(f"正文段{idx}", p)
        _scan_pollution(f"正文段{idx}", clean_p)

        # DOCX Markdown 残留
        if doc["kind"] == "docx":
            md_leaks = _detect_docx_md_leak(p)
            if md_leaks:
                hard_fails["docx_markdown_leak"].append(f"正文段{idx}({','.join(md_leaks)}): {p[:60]}")

        # 中文正文引号卫生
        if _has_cn_straight_quote(no_url):
            hard_fails["straight_quotes_body"].append(f"段{idx}: {no_url[:65]}")
        total_ldq += no_url.count("\u201c")
        total_rdq += no_url.count("\u201d")
        # 剥除英文单词内部/复数所有格弯撇号（如 children’s、girls’），避免被误计为未配对中文右单引号 ’
        no_en_apos = re.sub(r"(?<=[A-Za-z])\u2019(?=[A-Za-z])|(?<=[A-Za-z]s)\u2019(?=\s|$|[.,;:?!，。；：])", "", no_url)
        total_lsq += no_en_apos.count("\u2018")
        total_rsq += no_en_apos.count("\u2019")

        if hard_corner_brackets and any(ch in clean_p for ch in "「」『』") and not KANA_RE.search(clean_p):
            hard_fails["corner_brackets_body"].append(f"段{idx}: {clean_p[:65]}")

        # 注码在标点后（MD 侧或 DOCX 纯文本注码）
        ap_local: list[str] = []
        if doc["kind"] == "md":
            for m in MD_NOTE_AFTER_PUNCT_RE.finditer(p):
                ap_local.append(f"段{idx}: {m.group(0)}")
        else:
            for m in TEXT_NOTE_AFTER_PUNCT_RE.finditer(p):
                ap_local.append(f"段{idx}文本注码: {m.group(0)}")
        if ap_local:
            if hard_note_before_punct:
                hard_fails["note_after_punct"].extend(ap_local)
            elif is_cn_law:
                advisories["note_after_punct"].extend(ap_local)

        # 破折号（排除书名号内副标题）
        no_book = re.sub(r"《[^》]*》", "", clean_p)
        if "——" in no_book:
            msg = f"段{idx}: {clean_p[:65]}"
            if hard_forbid_dash:
                hard_fails["body_em_dash"].append(msg)
            elif is_cn_law:
                advisories["body_em_dash"].append(msg)

        # 重复引注词
        if REPEAT_CITE_RE.search(clean_p):
            msg = f"正文段{idx}: {clean_p[:65]}"
            if hard_repeat_cite:
                hard_fails["repeat_cite"].append(msg)
            elif is_cn_law:
                advisories["repeat_cite"].append(msg)

        # 中西文/数字间空格
        sp_target = re.sub(r"^\s*(?:[-*+]|\d+\.)\s+", "", no_url)
        for m in CJK_ASCII_SPACE_RE.finditer(sp_target):
            msg = f"段{idx}: '{m.group(0)}'"
            if hard_cjk_space:
                hard_fails["cjk_ascii_space"].append(msg)
            elif is_cn_law:
                advisories["cjk_ascii_space"].append(msg)

        # 中文法学只报不判的辅助提示
        if is_cn_law:
            no_quote_law = re.sub(r"“[^”]*”|《[^》]*》", "", clean_p)
            for nm in NAMED_SCHOLAR_RE.finditer(clean_p):
                j = nm.start()
                if j == 0 or clean_p[j - 1] in "。；？！，、：“”（）() ":
                    advisories["named_scholars_body"].append(f"段{idx}「{nm.group(0)}」")
            for hw in HEDGE_TONE_WORDS:
                if hw in no_quote_law:
                    advisories["hedge_tone"].append(f"段{idx}「{hw}」")

    if total_ldq != total_rdq:
        hard_fails["unbalanced_fullwidth_quotes"].append(
            f"全角双引号不等: 左“={total_ldq}, 右”={total_rdq}"
        )
    if total_lsq != total_rsq:
        hard_fails["unbalanced_fullwidth_quotes"].append(
            f"全角单引号不等: 左‘={total_lsq}, 右’={total_rsq}"
        )

    # --- 2. 扫描英文为主段落（隔离中文规则，支持 en-journal 专属检查） ---
    en_straight_dq = en_curly_dq = en_straight_sq = en_curly_sq = 0
    for idx, p in enumerate(en_body_paras, 1):
        clean_p = strip_md_syntax(p) if doc["kind"] == "md" else p
        no_url = URL_RE.sub("", clean_p)
        _scan_leak_and_custom(f"英文段{idx}", p)
        _scan_pollution(f"英文段{idx}", clean_p)
        if doc["kind"] == "docx":
            md_leaks = _detect_docx_md_leak(p)
            if md_leaks:
                hard_fails["docx_markdown_leak"].append(f"英文段{idx}({','.join(md_leaks)}): {p[:60]}")

        en_straight_dq += no_url.count('"')
        en_curly_dq += no_url.count("\u201c") + no_url.count("\u201d")
        en_straight_sq += no_url.count("'")
        en_curly_sq += no_url.count("\u2018") + no_url.count("\u2019")

        if is_en_journal:
            cn_hits = CN_PUNCT_RE.findall(no_url)
            if cn_hits:
                hard_fails["en_stray_cn_punct"].append(
                    f"英文段{idx}残留中文标点 {''.join(sorted(set(cn_hits)))}: {no_url[:65]}"
                )

    if is_en_journal and en_body_paras:
        if en_straight_dq > 0 and en_curly_dq > 0:
            hard_fails["en_mixed_quote_style"].append(
                f"英文正文双引号混用直引号({en_straight_dq})与弯引号({en_curly_dq})"
            )
        if en_straight_sq > 0 and en_curly_sq > 0:
            hard_fails["en_mixed_quote_style"].append(
                f"英文正文单引号/撇号混用直撇号({en_straight_sq})与弯撇号({en_curly_sq})"
            )

    # --- 3. 扫描表格单元格（仅查泄露、污染、自定义禁用词与 DOCX MD 残留） ---
    for idx, tp in enumerate(table_paras, 1):
        _scan_leak_and_custom(f"表格单元{idx}", tp)
        _scan_pollution(f"表格单元{idx}", tp)
        if doc["kind"] == "docx":
            md_leaks = _detect_docx_md_leak(tp)
            if md_leaks:
                hard_fails["docx_markdown_leak"].append(f"表格单元{idx}({','.join(md_leaks)}): {tp[:60]}")

    # --- 4. 扫描标题 ---
    for h in headings:
        htxt = h["text"]
        _scan_leak_and_custom(f"标题({htxt[:20]})", htxt)
        _scan_pollution(f"标题({htxt[:20]})", htxt)
        if is_cn_law and h["level"] in (1, 2):
            ln = cjk_count(h["core"])
            if not skip_title_len and h["core"] not in ("引言", "结语", "问题的提出", "余论", "结论") and not (8 <= ln <= 15):
                advisories["heading_length_outside_8_15"].append(f"L{h['level']}({ln}字): {htxt}")
            if any(q in htxt for q in ('"', "'", "\u201c", "\u201d")) or re.search(
                r"第[一二三四五六七八九十百千]+条", htxt
            ):
                advisories["heading_special_elements"].append(f"L{h['level']}: {htxt}")

    # --- 5. 扫描脚注与尾注 ---
    for f in footnotes:
        ftxt = f["text"]
        fid = f["id"]
        _scan_leak_and_custom(f"注[{fid}]", ftxt)
        _scan_pollution(f"注[{fid}]", ftxt)
        if doc["kind"] == "docx":
            md_leaks = _detect_docx_md_leak(ftxt)
            if md_leaks:
                hard_fails["docx_markdown_leak"].append(f"注[{fid}]({','.join(md_leaks)}): {ftxt[:60]}")

        if REPEAT_CITE_RE.search(ftxt):
            msg = f"注[{fid}]: {ftxt[:65]}"
            if hard_repeat_cite:
                hard_fails["repeat_cite"].append(msg)
            elif is_cn_law:
                advisories["repeat_cite"].append(msg)

        if FOOTNOTE_CANJIAN_RE.search(ftxt):
            msg = f"注[{fid}]: {ftxt[:65]}"
            if hard_canjian:
                hard_fails["footnote_canjian"].append(msg)
            elif is_cn_law:
                advisories["footnote_canjian"].append(msg)

        if is_cn_law and FOOTNOTE_LING_CANJIAN_RE.search(ftxt):
            advisories["footnote_ling_canjian"].append(f"注[{fid}]: {ftxt[:65]}")

    # --- 6. 扫描文末参考文献 ---
    for idx, rp in enumerate(ref_paras, 1):
        _scan_leak_and_custom(f"参考文献#{idx}", rp)
        _scan_pollution(f"参考文献#{idx}", rp)

    # 允许通过 custom_rules.ignore_rules 静音非通用规则（通用红线 paperpiggy_leak / footnote_integrity 不允许被静音）
    protected_universal = {"paperpiggy_leak", "footnote_integrity"}
    for rkey in ignore_rules:
        if rkey in hard_fails and rkey not in protected_universal:
            hard_fails[rkey] = []

    # --- 7. 统计指标（严格只报数，永不判失败） ---
    full_cn_body = "\n".join(strip_md_syntax(p) for p in cn_body_paras)
    full_en_body = "\n".join(strip_md_syntax(p) for p in en_body_paras)
    total_body_cjk = cjk_count(full_cn_body)
    total_en_words = word_count_en(full_en_body)
    direct_quotes = re.findall(r"“([^”]{15,})”", full_cn_body)
    dq_cjk = sum(cjk_count(q) for q in direct_quotes)
    dq_pct = (100.0 * dq_cjk / total_body_cjk) if total_body_cjk else 0.0

    quant_hits, verifiable_hits = (
        check_chinese_numerals(cn_body_paras) if is_cn_law else ([], [])
    )

    metrics: dict[str, Any] = {
        "body_paras_cn": len(cn_body_paras),
        "body_paras_en": len(en_body_paras),
        "table_cells": len(table_paras),
        "headings": len(headings),
        "footnotes": len(footnotes),
        "references": len(ref_paras),
        "body_cjk_chars": total_body_cjk,
        "body_en_words": total_en_words,
        "direct_quote_count": len(direct_quotes),
        "direct_quote_cjk_pct": round(dq_pct, 2),
    }
    if is_cn_law:
        metrics["cn_num_structural_quant"] = len(quant_hits)
        metrics["cn_num_verifiable_external"] = len(verifiable_hits)
        metrics["cn_num_verifiable_sample"] = [
            f"段{i}「{n}」…{seg}" for i, n, seg in verifiable_hits[:20]
        ]

    # 裁剪空的非相关 advisories 以保持输出清爽
    active_advisories = {k: v for k, v in advisories.items() if v}

    hard_fail_total = sum(len(v) for v in hard_fails.values())
    pollution_total = len(pollution_hits)
    exit_code = 0
    if hard_fail_total > 0:
        exit_code = 1
    if mode == "submission" and pollution_total > 0:
        exit_code = 1

    return {
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "mode": mode,
        "profile": profile,
        "kind": doc["kind"],
        "hard_fail_total": hard_fail_total,
        "hard_fails": hard_fails,
        "pollution_total": pollution_total,
        "pollution_hits": pollution_hits,
        "metrics": metrics,
        "advisories": active_advisories,
    }


def audit_file(
    path: str | pathlib.Path,
    mode: str = "draft",
    profile: str = "general",
    custom_rules: dict[str, Any] | str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """统一 Python API：加载 .docx / .md / .txt 并执行三层体检门控。"""
    p = pathlib.Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在: {p}")
    ext = p.suffix.lower()
    if ext == ".docx":
        doc = load_docx(p)
    elif ext in (".md", ".markdown", ".txt"):
        doc = load_markdown(p)
    else:
        raise ValueError(f"不支持的文件扩展名 {ext}（仅支持 .docx / .md / .markdown / .txt）")
    res = audit_document(doc, mode=mode, profile=profile, custom_rules=custom_rules)
    res["file"] = str(p)
    return res


def format_human_report(res: dict[str, Any]) -> str:
    m = res["metrics"]
    lines = [
        "=" * 72,
        f"PaperPiggy 稿件质量体检 | 模式: {res['mode']} | 档案: {res['profile']} | 类型: {res['kind']}",
        f"文件: {res.get('file', '<memory>')}",
        (
            f"规模: 中文正文 {m['body_paras_cn']} 段（{m['body_cjk_chars']} 汉字）| "
            f"英文段 {m['body_paras_en']}（{m['body_en_words']} 词）| "
            f"标题 {m['headings']} | 脚注/尾注 {m['footnotes']} | 参考文献 {m['references']}"
        ),
        "=" * 72,
        f"\n【一、硬红线与已启用硬检查】总违规: {res['hard_fail_total']} 项",
    ]
    labels = {
        "paperpiggy_leak": "内部引用符/本地跳页链接泄露",
        "footnote_integrity": "脚注/尾注完整性（重复ID/撞分隔符/缺定义/孤儿）",
        "docx_markdown_leak": "DOCX 残留 Markdown 符号",
        "straight_quotes_body": "中文正文半角直引号",
        "unbalanced_fullwidth_quotes": "中文正文全角引号未配平",
        "corner_brackets_body": "中文正文直角引号(「」『』)",
        "note_after_punct": "注码置于标点之后",
        "repeat_cite": "重复引注词(前引/同前注/Ibid.)",
        "footnote_canjian": "脚注引领词「参见」",
        "cjk_ascii_space": "中西文与数字间多余空格",
        "body_em_dash": "正文破折号(——)",
        "en_stray_cn_punct": "英文正文残留中文标点",
        "en_mixed_quote_style": "英文正文直弯引号混用",
        "custom_forbidden_phrases": "用户自定义禁用词",
    }
    for k, items in res["hard_fails"].items():
        mark = "PASS" if not items else f"FAIL ({len(items)})"
        lines.append(f"  [{mark:10s}] {labels.get(k, k)}")
        for it in items[:8]:
            lines.append(f"               -> {it}")
        if len(items) > 8:
            lines.append(f"               -> ... 其余 {len(items) - 8} 处省略")

    pol_label = "硬闸拦截" if res["mode"] == "submission" else "草稿告警"
    lines.append(f"\n【二、正文污染与未填占位防火墙（{pol_label}）】命中: {res['pollution_total']} 处")
    if res["pollution_hits"]:
        for it in res["pollution_hits"][:15]:
            lines.append(f"  [!] {it}")
        if len(res["pollution_hits"]) > 15:
            lines.append(f"  ... 其余 {len(res['pollution_hits']) - 15} 处省略")
    else:
        lines.append("  [PASS] 0 处未清理占位词、过程说明或指令括号")

    lines.append("\n【三、只报数不判失败的体检指标（不设删减配额）】")
    lines.append(f"  • 直接引语(≥15字): {m['direct_quote_count']} 处，占中文正文 {m['direct_quote_cjk_pct']:.2f}%")
    if "cn_num_structural_quant" in m:
        lines.append(
            f"  • 五类常规例外外中文数字: 结构/量词性 {m['cn_num_structural_quant']} 处；"
            f"待复核外部计量 {m['cn_num_verifiable_external']} 处"
        )
    if res["advisories"]:
        lines.append("  • 提示项:")
        for k, vals in res["advisories"].items():
            lines.append(f"      - {k}: {len(vals)} 处（示例: {', '.join(vals[:3])}）")

    verdict = "通过 (EXIT 0)" if res["exit_code"] == 0 else "未通过 (EXIT 1)"
    lines.extend(["\n" + "=" * 72, f"结论: {verdict}", "=" * 72])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "buffer") and getattr(sys.stdout, "encoding", "").lower() != "utf-8":
        try:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="PaperPiggy 统一学术稿件质量体检门控")
    parser.add_argument("target", help="待检 .docx / .md / .txt 稿件路径")
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("--draft", action="store_true", help="草稿模式（占位符仅告警，默认）")
    mode_grp.add_argument("--submission", action="store_true", help="投稿终审模式（占位符硬拦截）")
    parser.add_argument(
        "--profile",
        choices=VALID_PROFILES,
        default="general",
        help="学科体例档案（默认 general）",
    )
    parser.add_argument("--rules", help="用户自定义规则 JSON 文件路径")
    parser.add_argument("--skip-title-len", action="store_true", help="跳过一级/二级标题 8–15 字长度提示")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    args = parser.parse_args(argv)

    mode = "submission" if args.submission else "draft"
    rules_arg: Any = args.rules
    if args.skip_title_len:
        resolved_rules = _resolve_custom_rules(args.rules)
        resolved_rules["skip_title_len"] = True
        rules_arg = resolved_rules
    try:
        res = audit_file(
            args.target,
            mode=mode,
            profile=args.profile,
            custom_rules=rules_arg,
        )
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_human_report(res))
    return int(res["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
