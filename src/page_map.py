# -*- coding: utf-8 -*-
"""
研究助手地基（Phase A）：PDF 顺序页 → 期刊印刷页码映射。

中文法学 PDF 的印刷页码稳定出现在每页文本尾部，多为间隔号包裹的数字（·53· / ·145· / 全角·４１９·），
少数为页尾裸数字。本模块检测这些标记，用 official_pages 值域 + 连续性(随PDF页序+1)三重约束互校，
锚定 pdf_page→printed_page，未检出的页按锚点内插/外推；整篇失败则偏移兜底并标 quality=low。
一切引注据此落到"读者翻期刊看到的那一页"，不确定项显式标"（页码推算）"。
sidecar 存 data/pagemap/<stem>.json（只写 DATA，可删可重建，幂等断点续跑）。
"""
import sys, os, re, json, time, threading
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C
from textutil import safe_name

# 人工核准印刷页码覆盖文件（持久化在 DATA；由 backup.py 纳入 CORE_IN_DATA）
OVERRIDES_FILE = C.DATA / "pagemap_overrides.json"
_OVERRIDES_LOCK = threading.Lock()

# 全角数字/连字符 → 半角
_FW = {ord("０") + i: ord("0") + i for i in range(10)}
_FW.update({ord("－"): ord("-"), ord("—"): ord("—"), ord("–"): ord("–")})
# 篇内序号：(2) / （2），用于双数字页脚中先剔除篇内序号再取通页号
_RE_INTRA_SEQ = re.compile(r"[（(]\s*[0-9]{1,3}\s*[）)]")
# 德文页码：Seite N von M / Seite N / M / 独立 Seite N
_RE_SEITE = re.compile(r"\bSeite\s+([0-9]{1,4})\s*(?:von|/)\s*([0-9]{1,4})\b", re.I)
_RE_SEITE_SOLO = re.compile(r"^\s*Seite\s+([0-9]{1,4})\s*$", re.I)
# 页眉/页脚包裹式通页号：间隔号或横线包裹（排除紧邻数字/字母的日期、ISSN、文章编号）
_RE_DOT_SYM = re.compile(
    r"(?<![0-9A-Za-z])[·•・‧．.\-—–]\s*([0-9](?:\s*[0-9]){0,3})\s*[·•・‧．.\-—–](?![0-9A-Za-z])"
)
# 尾随包裹式通页号：·53· / ·53 / —53—
_RE_DOT = re.compile(
    r"(?<![0-9A-Za-z])[·•・‧．.\-—–]\s*([0-9](?:\s*[0-9]){0,3})\s*[·•・‧．.\-—–]?\s*$"
)
# 页尾裸数字（排除紧跟数字/第/年/月/日/期/卷/总/标点分隔符，避免把 2025.02 / 第8期 误判）
_RE_BARE = re.compile(r"(?<![0-9第年月日期卷总\-—–./:：])([0-9]{1,4})\s*$")
_RE_BARE_PREFIX_GUARD = re.compile(r"(?:No\.?|Vol\.?|ISSN|DOI|第|总第)\s*$", re.I)
_RE_SOLO_NUM = re.compile(r"^\s*(?:第\s*)?([0-9]{1,4})\s*(?:页)?\s*$")
_RE_LEAD_BARE = re.compile(
    r"^\s*([0-9]{1,4})(?:\s+|\s*[|｜/]\s*)(?=[^\d年月日期卷.\-—–、）)\s])"
)
# 页眉刊期："《刊名》2023 年第 2 期" / "法学研究 2023 年第 2 期"
_RE_ISSUE = re.compile(r"([0-9]{4})\s*年\s*第\s*([0-9]{1,2})\s*期")
# 首页刊头文章编号：1000-5099(2025)02-0065-11 或全角括号版
_RE_ARTICLE_ID = re.compile(
    r"(?:文章编号\s*[：:]?\s*)?"
    r"([0-9]{4}-[0-9]{3}[0-9Xx])\s*[（(]\s*((?:19|20)[0-9]{2})\s*[）)]\s*"
    r"([0-9]{1,3})\s*[-－—–]\s*([0-9]{1,5})\s*[-－—–]\s*([0-9]{1,4})"
)
# 月旦知识库抽印本页末标记：[～65] / [~65] / ［～65］
_RE_YUEDAN = re.compile(r"[\[［]\s*[～~]\s*([0-9]{1,4})\s*[\]］]")
# 文末转页提示：下转第 128 页 / 下转128页
_RE_JUMP = re.compile(r"下转第?\s*([0-9]{1,4})\s*页")

MIN_PRINTED_PAGE = 1
MAX_PRINTED_PAGE = 2000


def _valid_page_no(n):
    return isinstance(n, int) and MIN_PRINTED_PAGE <= n <= MAX_PRINTED_PAGE


def _norm(s):
    return (s or "").translate(_FW)


def _extracted_path(stem):
    return C.EXTRACTED / f"{stem}.json"


def _sidecar_path(stem):
    return C.PAGEMAP_DIR / f"{stem}.json"


# ═══ 持久化人工核准覆盖 ═════════════════════════════════════════════
_OVERRIDES_CACHE = {"sig": None, "data": {}}
_MEMO_LOCK = threading.Lock()


def load_overrides():
    """读取人工核准页码覆盖表（{stem: entry}）；按 (mtime_ns, size) 缓存，文件缺失或损坏返回空字典。"""
    with _OVERRIDES_LOCK:
        if not OVERRIDES_FILE.exists():
            _OVERRIDES_CACHE["sig"] = None
            _OVERRIDES_CACHE["data"] = {}
            return {}
        try:
            st = OVERRIDES_FILE.stat()
            sig = (str(OVERRIDES_FILE), st.st_mtime_ns, st.st_size)
            if _OVERRIDES_CACHE["sig"] == sig:
                return dict(_OVERRIDES_CACHE["data"])
            data = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
            out = data if isinstance(data, dict) else {}
            _OVERRIDES_CACHE["sig"] = sig
            _OVERRIDES_CACHE["data"] = out
            return dict(out)
        except Exception:
            return {}


def _save_overrides_locked(data):
    OVERRIDES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = OVERRIDES_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, OVERRIDES_FILE)
    _OVERRIDES_CACHE["sig"] = None
    _OVERRIDES_CACHE["data"] = {}


def _normalize_override_rule(page_map_dict):
    if not isinstance(page_map_dict, dict) or not page_map_dict:
        raise ValueError("page_map_dict 必须为非空字典")
    rule = {}
    pages = {}

    if "offset" in page_map_dict:
        raw_off = page_map_dict["offset"]
        if isinstance(raw_off, bool):
            raise ValueError(f"offset 必须为整数：{raw_off!r}")
        try:
            rule["offset"] = int(raw_off)
        except (TypeError, ValueError) as e:
            raise ValueError(f"offset 必须为整数：{raw_off!r}") from e

    if "start_pdf" in page_map_dict or "start_printed" in page_map_dict:
        if "start_pdf" not in page_map_dict or "start_printed" not in page_map_dict:
            raise ValueError("start_pdf 与 start_printed 必须成对提供")
        raw_spdf, raw_spr = page_map_dict["start_pdf"], page_map_dict["start_printed"]
        if isinstance(raw_spdf, bool) or isinstance(raw_spr, bool):
            raise ValueError("start_pdf 与 start_printed 必须为整数")
        try:
            spdf = int(raw_spdf)
            spr = int(raw_spr)
        except (TypeError, ValueError) as e:
            raise ValueError("start_pdf 与 start_printed 必须为整数") from e
        if spdf < 1 or spr < 1:
            raise ValueError("start_pdf 与 start_printed 必须 >= 1")
        rule["start_pdf"] = spdf
        rule["start_printed"] = spr

    raw_pages = page_map_dict.get("pages") if isinstance(page_map_dict.get("pages"), dict) else {}
    combined_items = list(raw_pages.items()) + [
        (k, v) for k, v in page_map_dict.items()
        if k not in ("offset", "start_pdf", "start_printed", "pages")
    ]
    for k, v in combined_items:
        try:
            pk = int(str(k).strip())
        except (TypeError, ValueError) as e:
            raise ValueError(f"无法识别的 PDF 页码键：{k!r}") from e
        if pk < 1:
            raise ValueError(f"PDF 页码必须 >= 1：{pk}")
        if isinstance(v, bool) or v is None:
            raise ValueError(f"印刷页码无效：{v!r}")
        if isinstance(v, int):
            if v < 1:
                raise ValueError(f"印刷页码必须 >= 1：{v}")
            pages[str(pk)] = v
        else:
            sv = str(v).strip()
            if not sv:
                raise ValueError(f"PDF 第 {pk} 页的印刷页码不能为空")
            if sv.isdigit():
                iv = int(sv)
                if iv < 1:
                    raise ValueError(f"印刷页码必须 >= 1：{iv}")
                pages[str(pk)] = iv
            else:
                pages[str(pk)] = sv

    if pages:
        rule["pages"] = pages
    if not rule:
        raise ValueError("未提供有效的页码映射或偏移规则")
    return rule


def set_override(key_or_stem, page_map_dict, note=""):
    """保存一篇文献的人工核准页码覆盖（支持 {pdf_page: printed_page}、{offset: int} 或
    {start_pdf: int, start_printed: int}），原子写盘并清除 _MEMO。"""
    raw_key = str(key_or_stem or "").strip()
    if not raw_key:
        raise ValueError("key_or_stem 不能为空")
    stem = safe_name(raw_key)
    rule = _normalize_override_rule(page_map_dict)
    entry = {
        "key": raw_key,
        "stem": stem,
        "rule": rule,
        "note": str(note or "").strip(),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _OVERRIDES_LOCK:
        data = {}
        if OVERRIDES_FILE.exists():
            try:
                loaded = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        data[stem] = entry
        _save_overrides_locked(data)
    _MEMO.pop(stem, None)
    _MEMO.pop(raw_key, None)
    return entry


def clear_override(key_or_stem):
    """清除一篇文献的人工核准覆盖。返回是否确实删除了既有记录。"""
    raw_key = str(key_or_stem or "").strip()
    if not raw_key:
        return False
    stem = safe_name(raw_key)
    removed = False
    with _OVERRIDES_LOCK:
        if OVERRIDES_FILE.exists():
            try:
                data = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            if stem in data:
                data.pop(stem, None)
                removed = True
            if raw_key in data:
                data.pop(raw_key, None)
                removed = True
            if removed:
                _save_overrides_locked(data)
    _MEMO.pop(stem, None)
    _MEMO.pop(raw_key, None)
    return removed


def list_overrides():
    """列出全部已保存的人工核准页码覆盖（按 stem 排序）。"""
    data = load_overrides()
    out = []
    for stem in sorted(data):
        item = data[stem]
        if isinstance(item, dict):
            rec = dict(item)
            rec.setdefault("stem", stem)
            out.append(rec)
    return out


_OVERRIDE_UNMAPPED = object()


def _resolve_override(key_or_stem, pdf_page):
    """命中人工覆盖时返回 (printed_val, entry)；偏移/起点落入前置无页码区时返回 (_OVERRIDE_UNMAPPED, entry)；无覆盖返回 (None, None)。"""
    raw_key = str(key_or_stem or "").strip()
    if not raw_key:
        return None, None
    stem = safe_name(raw_key)
    overrides = load_overrides()
    entry = overrides.get(stem) or overrides.get(raw_key)
    if not isinstance(entry, dict):
        return None, None
    rule = entry.get("rule") if isinstance(entry.get("rule"), dict) else entry
    pages = rule.get("pages") if isinstance(rule.get("pages"), dict) else {}
    if str(pdf_page) in pages:
        return pages[str(pdf_page)], entry
    if "offset" in rule:
        val = pdf_page + int(rule["offset"])
        return (val, entry) if val >= 1 else (_OVERRIDE_UNMAPPED, entry)
    if "start_pdf" in rule and "start_printed" in rule:
        val = int(rule["start_printed"]) + (pdf_page - int(rule["start_pdf"]))
        return (val, entry) if val >= 1 else (_OVERRIDE_UNMAPPED, entry)
    return None, None


# ═══ 多信号印刷页码检测 ═════════════════════════════════════════════
def _parse_int_digits(raw):
    try:
        return int(re.sub(r"\s+", "", str(raw)))
    except Exception:
        return None


def _detect_line_high(line):
    """单行高置信检出：德文 Seite N von M / 点号或横线包裹的通页号。"""
    s = _norm(line or "").strip()
    if not s:
        return None, None
    m = _RE_SEITE.search(s) or _RE_SEITE_SOLO.match(s)
    if m:
        n = _parse_int_digits(m.group(1))
        if _valid_page_no(n):
            return n, "detected_seite"
    cleaned = _RE_INTRA_SEQ.sub(" ", s).strip()
    if not cleaned:
        return None, None
    # 优先对称包裹（如 ·11· / - 65 -），同线多处取末处有效值
    sym_hits = []
    for m in _RE_DOT_SYM.finditer(cleaned):
        n = _parse_int_digits(m.group(1))
        if _valid_page_no(n):
            sym_hits.append(n)
    if sym_hits:
        return sym_hits[-1], "detected"
    m = _RE_DOT.search(cleaned)
    if m:
        n = _parse_int_digits(m.group(1))
        if _valid_page_no(n):
            return n, "detected"
    return None, None


def _detect_line_bare(line, allow_leading=False):
    """单行裸数字检出（已先剥除双数字页脚中的篇内序号 (N)/(N)）。"""
    s = _norm(line or "").strip()
    if not s:
        return None, None
    cleaned = _RE_INTRA_SEQ.sub(" ", s).strip()
    if not cleaned:
        return None, None
    m = _RE_SOLO_NUM.match(cleaned)
    if m:
        n = _parse_int_digits(m.group(1))
        if _valid_page_no(n):
            return n, "detected_bare"
    m = _RE_BARE.search(cleaned)
    if m:
        prefix = cleaned[:m.start()]
        if not _RE_BARE_PREFIX_GUARD.search(prefix):
            n = _parse_int_digits(m.group(1))
            if _valid_page_no(n):
                return n, "detected_bare"
    if allow_leading:
        m = _RE_LEAD_BARE.match(cleaned)
        if m:
            rest = cleaned[m.end():]
            if not re.match(r"^[年月日期卷.\-—–]", rest):
                n = _parse_int_digits(m.group(1))
                if _valid_page_no(n):
                    return n, "detected_bare"
    return None, None


def _detect_printed(text, header_lines=None, footer_lines=None):
    """从一页的视觉排序页脚/页眉行（优先）或原始文本首尾检出印刷页码候选。
    返回 (int|None, method)。严格执行 1 <= n <= 2000 数值保护。"""
    f_lines = [str(x) for x in (footer_lines or []) if str(x or "").strip()]
    h_lines = [str(x) for x in (header_lines or []) if str(x or "").strip()]

    # 1) 优先视觉排序后的页脚/页眉行（高置信先于裸数字）
    if f_lines or h_lines:
        for ln in reversed(f_lines):
            n, meth = _detect_line_high(ln)
            if n is not None:
                return n, meth
        for ln in h_lines:
            n, meth = _detect_line_high(ln)
            if n is not None:
                return n, meth
        for ln in reversed(f_lines):
            n, meth = _detect_line_bare(ln, allow_leading=False)
            if n is not None:
                return n, meth
        for ln in h_lines:
            n, meth = _detect_line_bare(ln, allow_leading=True)
            if n is not None:
                return n, meth

    # 2) 兼容无 header_lines/footer_lines 的老 extracted JSON：扫页尾[-120:] 与页首[:160]
    t = _norm(text or "").rstrip()
    if not t:
        return None, None
    tail = t[-120:]
    head = t[:160]
    tail_lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    head_lines = [ln.strip() for ln in head.splitlines() if ln.strip()]

    # 高置信：先页尾后页首
    for ln in reversed(tail_lines[-2:]):
        n, meth = _detect_line_high(ln)
        if n is not None:
            return n, meth
    n, meth = _detect_line_high(tail)
    if n is not None:
        return n, meth
    for ln in head_lines[:2]:
        n, meth = _detect_line_high(ln)
        if n is not None:
            return n, meth

    # 裸数字：先页尾末行，再页首首行（避开正文首句）
    if tail_lines:
        n, meth = _detect_line_bare(tail_lines[-1], allow_leading=False)
        if n is not None:
            return n, meth
    if head_lines and len(head_lines[0]) <= 80:
        n, meth = _detect_line_bare(head_lines[0], allow_leading=True)
        if n is not None:
            return n, meth
    return None, None


def _detect_article_id(pages):
    """识别首页刊头「文章编号」（如 1000-5099(2025)02-0065-11 或全角括号版），
    返回强锚点 {pdf_page, start, count, end, issue, raw} 或 None。"""
    for p in (pages or [])[:2]:
        try:
            pp = int(p.get("page"))
        except Exception:
            continue
        chunks = list(p.get("header_lines") or []) + [str(p.get("text") or "")[:1200]]
        blob = _norm("\n".join(str(x) for x in chunks if x))
        m = _RE_ARTICLE_ID.search(blob)
        if not m:
            continue
        year = m.group(2)
        issue_no = _parse_int_digits(m.group(3))
        start = _parse_int_digits(m.group(4))
        count = _parse_int_digits(m.group(5))
        if not (_valid_page_no(start) and isinstance(count, int) and 1 <= count <= 500):
            continue
        return {
            "pdf_page": pp,
            "start": start,
            "count": count,
            "end": start + count - 1,
            "issue": f"{year}年第{issue_no}期" if issue_no else "",
            "raw": m.group(0).strip(),
        }
    return None


def _detect_online_first(pages, article_id_anchor):
    """检测知网网络首发特征：含「网络首发时间」与「link.cnki.net/urlid/」且无文章编号。"""
    if article_id_anchor is not None:
        return False
    parts = []
    for p in (pages or [])[:2]:
        parts.extend(str(x) for x in (p.get("header_lines") or []))
        parts.extend(str(x) for x in (p.get("footer_lines") or []))
        parts.append(str(p.get("text") or "")[:1500])
    blob = "\n".join(parts)
    return ("网络首发时间" in blob) and ("link.cnki.net/urlid/" in blob.lower())


def _detect_yuedan_marks(text):
    """检出月旦知识库抽印本页内 [～n] 标记，返回去重保序的整数列表。"""
    out = []
    for raw in _RE_YUEDAN.findall(_norm(text or "")):
        n = _parse_int_digits(raw)
        if _valid_page_no(n) and n not in out:
            out.append(n)
    return out


def _detect_jump_target(text):
    """检测页面尾部的「下转第 X 页」转页提示。"""
    tail = _norm(text or "")[-240:]
    m = _RE_JUMP.search(tail)
    if not m:
        return None
    n = _parse_int_digits(m.group(1))
    return n if _valid_page_no(n) else None


def _detect_issue(text, header_lines=None):
    parts = list(header_lines or []) + [str(text or "")[:240]]
    m = _RE_ISSUE.search(_norm("\n".join(str(x) for x in parts if x)))
    if m:
        return f"{m.group(1)}年第{m.group(2)}期"
    return ""


def _parse_range(official_pages):
    """'45-67' → (45,67)；'45-67+128' / '45-67, 128' → (45,67)；单页 '45' → (45,45)；无法解析 → None。"""
    s = _norm(str(official_pages or "")).strip()
    m = re.match(
        r"^\s*([0-9]{1,5})\s*[-–—~至]\s*([0-9]{1,5})"
        r"(?:\s*[+,，;；]\s*[0-9]{1,5}(?:\s*[-–—~至]\s*[0-9]{1,5})?)*\s*$",
        s,
    )
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b))
    m = re.match(r"^\s*([0-9]{1,5})\s*$", s)
    if m:
        return (int(m.group(1)), int(m.group(1)))
    return None


def _longest_monotonic_run(cands, rng):
    """cands: [(pdf_page, printed|None)]（按 pdf_page 升序）。找最长的、printed 随 pdf_page 单调+1、
       且（有值域则）落在 rng 内的运行段。返回该段 [(pdf_page, printed), ...]（可空）。"""
    best = []
    n = len(cands)
    for i in range(n):
        pp0, pr0 = cands[i]
        if pr0 is None:
            continue
        if rng and not (rng[0] <= pr0 <= rng[1]):
            continue
        run = [(pp0, pr0)]
        last_pp, last_pr = pp0, pr0
        for j in range(i + 1, n):
            pp, pr = cands[j]
            if pr is None:
                continue
            # 期望 printed 增量 == pdf_page 增量（一个 PDF 页=一个印刷页）
            if pr - last_pr == pp - last_pp and (not rng or rng[0] <= pr <= rng[1]):
                run.append((pp, pr)); last_pp, last_pr = pp, pr
        if len(run) > len(best):
            best = run
    return best


def build(stem, force=False):
    """为一篇建印刷页码映射并写 sidecar。返回 sidecar dict 或 None（无 extracted）。"""
    stem = safe_name(stem)
    sc = _sidecar_path(stem)
    if sc.exists() and not force:
        try:
            return json.loads(sc.read_text(encoding="utf-8"))
        except Exception:
            pass
    ex = _extracted_path(stem)
    if not ex.exists():
        return None
    try:
        d = json.loads(ex.read_text(encoding="utf-8"))
    except Exception:
        return None
    # EPUB/DOCX/Markdown/TXT 没有稳定的 PDF/印刷页码，绝不伪造页码映射。
    if (d.get("document_format") or (d.get("meta") or {}).get("fulltext_format") or "pdf") != "pdf":
        return None
    pages = d.get("pages") or []
    if not pages:
        return None
    official = d.get("official_pages") or (d.get("meta") or {}).get("official_pages") or ""
    rng = _parse_range(official)
    key = d.get("key") or stem

    # 首页文章编号强锚点 + 知网网络首发判定
    article_id = _detect_article_id(pages)
    online_first = _detect_online_first(pages, article_id)

    # 逐页检出候选 + 顺带解析刊期、月旦抽印本标记与转页提示
    cands_ext = []    # [(pp, pr|None, method|None)]
    issue = ""
    yuedan_marks = {}
    jump_hints = {}
    for p in pages:
        pp = p.get("page")
        try:
            pp = int(pp)
        except Exception:
            continue
        txt = p.get("text", "")
        h_lines = p.get("header_lines")
        f_lines = p.get("footer_lines")
        pr, meth = _detect_printed(txt, header_lines=h_lines, footer_lines=f_lines)
        cands_ext.append((pp, pr, meth))
        if not issue:
            issue = _detect_issue(txt, header_lines=h_lines)
        ym = _detect_yuedan_marks(txt)
        if ym:
            yuedan_marks[str(pp)] = ym
        jt = _detect_jump_target(txt)
        if jt is not None:
            jump_hints[pp] = jt
    cands_ext.sort(key=lambda x: x[0])

    if article_id:
        if not issue and article_id.get("issue"):
            issue = article_id["issue"]
        aid_rng = (article_id["start"], article_id["end"])
        if rng is None:
            rng = aid_rng
        elif rng != aid_rng:
            # 当文章编号范围与更多页内检出页码一致时，用文章编号校正 official_pages 范围
            hits_old = sum(1 for _pp, pr, _m in cands_ext if pr is not None and rng[0] <= pr <= rng[1])
            hits_aid = sum(1 for _pp, pr, _m in cands_ext if pr is not None and aid_rng[0] <= pr <= aid_rng[1])
            if hits_aid >= hits_old:
                rng = aid_rng
        # 把文章编号首页锚点写入对应页候选（仅当该页未检出或与文章编号不同）
        patched = []
        for pp, pr, meth in cands_ext:
            if pp == article_id["pdf_page"] and (pr is None or meth == "detected_bare"):
                patched.append((pp, article_id["start"], "article_id"))
            else:
                patched.append((pp, pr, meth))
        cands_ext = patched

    cand_methods = {pp: meth for pp, _pr, meth in cands_ext}
    cands = [(pp, pr) for pp, pr, _m in cands_ext]

    mp, quality, reason = {}, "low", ""
    if online_first:
        for pp, _pr in cands:
            mp[str(pp)] = {"printed": None, "method": "online_first", "conf": 0.0}
        quality = "online_first"
    else:
        run = _longest_monotonic_run(cands, rng)
        if run and len(run) >= 2:
            anchors = dict(run)
            base_pp, base_pr = run[0]
            last_run_pp = run[-1][0]
            active_jump_base = None
            for pp, pr, meth in cands_ext:
                if pp in anchors:
                    m_tag = "article_id" if cand_methods.get(pp) == "article_id" else "detected"
                    mp[str(pp)] = {"printed": anchors[pp], "method": m_tag, "conf": 0.98}
                    continue
                est = base_pr + (pp - base_pp)
                if pp > last_run_pp:
                    # 文末另起转页检测：显式「下转第 X 页」或高置信点号页码跳跃
                    prev_jump = jump_hints.get(pp - 1) or (
                        jump_hints.get(last_run_pp) if pp == last_run_pp + 1 else None
                    )
                    if prev_jump is not None and (pr == prev_jump or pr is None):
                        val = pr if pr is not None else prev_jump
                        mp[str(pp)] = {"printed": val, "method": "detected_jump", "conf": 0.9}
                        active_jump_base = (pp, val)
                        continue
                    if active_jump_base is not None:
                        j_est = active_jump_base[1] + (pp - active_jump_base[0])
                        if pr == j_est and _valid_page_no(pr):
                            mp[str(pp)] = {"printed": pr, "method": "detected_jump", "conf": 0.9}
                            continue
                        if pr is None and _valid_page_no(j_est):
                            mp[str(pp)] = {"printed": j_est, "method": "interp", "conf": 0.8}
                            continue
                    if (pr is not None and meth in ("detected", "detected_seite")
                            and _valid_page_no(pr) and abs(pr - est) >= 2):
                        mp[str(pp)] = {"printed": pr, "method": "detected_jump", "conf": 0.9}
                        active_jump_base = (pp, pr)
                        continue
                if est <= 0:
                    mp[str(pp)] = {"printed": None, "method": "unmapped", "conf": 0.1,
                                   "reason": "外推页码非正数，疑似前置/封面页"}
                else:
                    mp[str(pp)] = {"printed": est, "method": "interp", "conf": 0.8}
            quality = "high" if rng else "med"

            # 若 PDF 页数与 official_pages 跨度明显不符且锚点仅靠裸数字匹配，降置信并标明原因
            if rng:
                rng_span = rng[1] - rng[0] + 1
                pdf_count = len(cands_ext)
                bare_only = all(cand_methods.get(pp) == "detected_bare" for pp in anchors)
                if bare_only and abs(pdf_count - rng_span) >= max(3, int(rng_span * 0.35)):
                    quality = "low"
                    reason = (f"PDF 页数（{pdf_count}）与题录页码跨度（{rng_span}）明显不符，"
                              "且仅靠裸数字匹配")
                    for entry in mp.values():
                        if entry.get("printed") is not None:
                            entry["conf"] = min(float(entry.get("conf", 0.6)), 0.6)
                            entry["reason"] = reason
        elif article_id is not None:
            base_pp, base_pr = article_id["pdf_page"], article_id["start"]
            for pp, _pr in cands:
                est = base_pr + (pp - base_pp)
                if pp == base_pp:
                    mp[str(pp)] = {"printed": base_pr, "method": "article_id", "conf": 0.95}
                elif est <= 0:
                    mp[str(pp)] = {"printed": None, "method": "unmapped", "conf": 0.1,
                                   "reason": "外推页码非正数，疑似前置/封面页"}
                else:
                    mp[str(pp)] = {"printed": est, "method": "interp", "conf": 0.8}
            quality = "med"
        elif rng:
            # 偏移兜底：第一页=值域起点，逐页+1（外推 <= 0 绝不输出非正页码）
            first_pp = cands[0][0] if cands else 1
            for pp, _pr in cands:
                est = rng[0] + (pp - first_pp)
                if est <= 0:
                    mp[str(pp)] = {"printed": None, "method": "unmapped", "conf": 0.1,
                                   "reason": "外推页码非正数，疑似前置/封面页"}
                else:
                    mp[str(pp)] = {"printed": est, "method": "offset", "conf": 0.5}
            quality = "low"
        else:
            # 既无检出运行段又无 official_pages：无法可靠映射，退 PDF 顺序页（标最低）
            for pp, pr in cands:
                val = pr if _valid_page_no(pr) else (pp if pp >= 1 else None)
                mp[str(pp)] = {"printed": val, "method": "pdfseq", "conf": 0.3}
            quality = "low"

    out = {"stem": stem, "key": key, "official_pages": official,
           "issue": issue, "quality": quality, "map": mp}
    if online_first:
        out["online_first"] = True
    if article_id:
        out["article_id_anchor"] = article_id
    if yuedan_marks:
        out["yuedan_marks"] = yuedan_marks
    if reason:
        out["reason"] = reason
    try:
        C.PAGEMAP_DIR.mkdir(parents=True, exist_ok=True)
        sc.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    return out


_MEMO = {}

def _load(stem):
    stem = safe_name(stem)
    with _MEMO_LOCK:
        if stem in _MEMO:
            return _MEMO[stem]
    sc = _sidecar_path(stem)
    doc = None
    if sc.exists():
        try:
            doc = json.loads(sc.read_text(encoding="utf-8"))
        except Exception:
            doc = None
    if doc is None:
        doc = build(stem)          # 按需 lazy 建 + 缓存
    if doc is not None:
        with _MEMO_LOCK:
            _MEMO[stem] = doc          # 只缓存成功结果；None 不入缓存，否则 sidecar 重建后仍被旧空值毒住
    return doc


def printed(key_or_stem, pdf_page):
    """解析某篇某 PDF 页的印刷页码。返回 {printed, method, conf, display}。
       优先查人工核准覆盖；网络首发显式标「网络首发/无正式印刷页」；
       高置信直接给数字；推算/低置信标"（页码推算）"，让不确定显式暴露。"""
    try:
        pp = int(pdf_page)
    except Exception:
        pp = None
    if pp is None or pp < 1:
        return {"printed": None, "method": "none", "conf": 0.0, "display": ""}

    ov_val, ov_entry = _resolve_override(key_or_stem, pp)
    if ov_val is _OVERRIDE_UNMAPPED:
        res = {
            "printed": None,
            "method": "override_unmapped",
            "conf": 1.0,
            "display": "",
            "quality": "override",
            "reason": "人工核准规则下该页位于正文起始页之前（前置/封面页，无正式印刷页码）",
        }
        if ov_entry and ov_entry.get("note"):
            res["note"] = ov_entry["note"]
        return res
    if ov_val is not None:
        issue = ""
        try:
            doc = _load(key_or_stem)
            if doc:
                issue = doc.get("issue") or ""
        except Exception:
            pass
        res = {
            "printed": ov_val,
            "method": "override",
            "conf": 1.0,
            "display": str(ov_val),
            "quality": "override",
            "issue": issue,
        }
        if ov_entry and ov_entry.get("note"):
            res["note"] = ov_entry["note"]
        return res

    doc = _load(key_or_stem)
    if not doc:
        return {"printed": None, "method": "none", "conf": 0.0, "display": ""}
    if doc.get("online_first"):
        return {
            "printed": None,
            "method": "online_first",
            "conf": 0.0,
            "display": "网络首发/无正式印刷页",
            "online_first": True,
            "quality": "online_first",
            "issue": doc.get("issue") or "",
        }
    e = (doc.get("map") or {}).get(str(pp))
    if not e:
        return {"printed": None, "method": "none", "conf": 0.0, "display": ""}
    printed_n = e.get("printed")
    method = e.get("method", "")
    conf = e.get("conf", 0.0)
    if method == "online_first":
        return {
            "printed": None,
            "method": "online_first",
            "conf": 0.0,
            "display": "网络首发/无正式印刷页",
            "online_first": True,
            "quality": "online_first",
            "issue": doc.get("issue") or "",
        }
    if isinstance(printed_n, int) and printed_n <= 0:
        printed_n = None
    approx = method in ("interp", "offset", "pdfseq", "unmapped") or conf < 0.7
    disp = "" if printed_n is None else (f"{printed_n}（页码推算）" if approx else str(printed_n))
    res = {"printed": printed_n, "method": method, "conf": conf, "display": disp,
           "quality": doc.get("quality"), "issue": doc.get("issue")}
    ym = (doc.get("yuedan_marks") or {}).get(str(pp))
    if ym:
        res["yuedan_marks"] = ym
    if e.get("reason") or doc.get("reason"):
        res["reason"] = e.get("reason") or doc.get("reason")
    return res


def build_all(force=False):
    """批量为所有 extracted 建映射（随 deep-index 后调用）。返回 (n_built, n_total)。"""
    n = 0
    files = list(C.EXTRACTED.glob("*.json"))
    for f in files:
        if build(f.stem, force=force):
            n += 1
    return n, len(files)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--stem", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if a.all:
        print(page_map_all := build_all(force=a.force))
    elif a.stem:
        print(json.dumps(build(a.stem, force=a.force), ensure_ascii=False, indent=1))
