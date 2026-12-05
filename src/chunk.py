# -*- coding: utf-8 -*-
"""
步骤2：把提取的定位单元文本切成"父子块"。
- 子块(child)：检索单元，~500字、句子边界、轻度重叠。
- 父块(parent)：该块所在"页"的完整文本（≤PARENT_MAX_CHARS），作为给 Claude 的上下文。
- 每块携带可引用元数据：title/author/year/journal/doi/page/heading。
- 断点续跑：每篇输出 data/chunks/<key>.json，已存在则跳过。
用法: python 02_chunk.py [--limit N]
"""
import sys, re, json, argparse, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C
from textutil import safe_name

# 保留句末紧随的换行符，避免把法规各「款」与段落换行压平
SENT_SPLIT = re.compile(r'(?<=[。！？；!?])(?![\r\n])|(?<=\n)(?!\n)')

# EN-L1：法条"条"边界。只认**行首**的条号——正文里的交叉引用（如"依照第二百八十条的规定"）
# 出现在句中，若按任意位置切会把一条切得粉碎。支持简繁体「条/條」、支条（第26条之2 /
# 第二十六条之二 / 第26-2条 / 第26条-2 / 日文第六条の五）及外文法典行首条号
# （§ 1 / §1a / Art. 12 / Article 12 / Section 12），保持负向前瞻防「第三条例外/条约/条件」误切。
_CN_NUM = r'[一二三四五六七八九十百千零〇\d]+'
_ZH_ARTICLE_PAT = (
    rf'第{_CN_NUM}(?:[-－–]{_CN_NUM})?[条條](?!例|约|約|件)'
    rf'(?:(?:[之の]|[-－–]){_CN_NUM})*'
)
_FOREIGN_ARTICLE_PAT = (
    r'(?i:§\s*\d+[a-z]?(?:[-–]\d+[a-z]?)?'
    r'|(?:Article|Art\.?|Section|Sec\.)\s+\d+[a-z]?(?:[-–.]\d+[a-z]?)?)'
    r'(?=\s|$|[:：.\)）(（—–-])'
)
_ARTICLE_PAT = rf'(?:{_ZH_ARTICLE_PAT}|{_FOREIGN_ARTICLE_PAT})'

RE_ARTICLE_SPLIT = re.compile(rf'(?m)(?=^\s*{_ARTICLE_PAT})')
RE_ARTICLE_NO    = re.compile(_ARTICLE_PAT)

_FW_ART = {ord("０") + i: ord("0") + i for i in range(10)}
_FW_ART.update({ord("－"): ord("-"), ord("—"): ord("-"), ord("–"): ord("-")})

_RE_STRUCT_BANNER = re.compile(
    r'^(?:第[一二三四五六七八九十百千零〇\d]+[编編分编章節节部分]'
    r'|总\s*则|總\s*則|分\s*则|分\s*則|附\s*则|附\s*則|目\s*录|目\s*錄'
    r'|(?:Chapter|Part|Title|Book)\s+[IVXLCDM\d]+)\b',
    re.I,
)
_RE_PAGE_NO_LINE = re.compile(
    r'^\s*(?:[·•・‧．.\-—–]\s*\d{1,4}\s*[·•・‧．.\-—–]?|第\s*\d{1,4}\s*页|\d{1,4})\s*$'
)


def normalize_article_query(raw):
    """把用户输入或切块条号归一为稳定可比的条号标签，供 server.py / kb.py 复用。

    支持：
    - 裸数字/中文数："26" -> "第26条"，"二十六" -> "第二十六条"，"26-2" -> "第26条之2"
    - 简繁主条与支条："第26條之2" / "第26-2条" / "第26条-2" -> "第26条之2"
    - 日文支条："第六條の五" -> "第六条の五"
    - 外文法典："§1a" -> "§ 1a"，"Article 12" / "art. 12" -> "Art. 12"，"Sec. 12" -> "Section 12"
    """
    s = str(raw or "").translate(_FW_ART).strip()
    if not s:
        return ""
    # 外文法典条号
    m_sec = re.fullmatch(r"§\s*(\d+[a-zA-Z]?(?:-\d+[a-zA-Z]?)?)", s)
    if m_sec:
        return f"§ {m_sec.group(1).lower()}"
    m_art = re.fullmatch(r"(?:Article|Art\.?)\s*(\d+[a-zA-Z]?(?:[-.]\d+[a-zA-Z]?)?)", s, re.I)
    if m_art:
        return f"Art. {m_art.group(1).lower()}"
    m_s = re.fullmatch(r"(?:Section|Sec\.?)\s*(\d+[a-zA-Z]?(?:[-.]\d+[a-zA-Z]?)?)", s, re.I)
    if m_s:
        return f"Section {m_s.group(1).lower()}"

    compact = re.sub(r"\s+", "", s).replace("條", "条")
    # 剥离尾随的款/项/目（如「第17条第3款」「第十七条第一款第二项」），以便主条精确匹配
    compact_base = re.sub(rf"(?:第{_CN_NUM}[款项目])+$", "", compact)
    if re.fullmatch(_CN_NUM, compact_base):
        return f"第{compact_base}条"
    m_bare_br = re.fullmatch(rf"({_CN_NUM})(?:[之-])({_CN_NUM})", compact_base)
    if m_bare_br:
        return f"第{m_bare_br.group(1)}条之{m_bare_br.group(2)}"
    m_zh = re.fullmatch(
        rf"第({_CN_NUM})(?:-({_CN_NUM}))?条((?:(?:[之の-]){_CN_NUM})*)",
        compact_base,
    )
    if m_zh:
        main, pre_sub, tail = m_zh.group(1), m_zh.group(2), m_zh.group(3) or ""
        parts = []
        if pre_sub:
            parts.append(f"之{pre_sub}")
        if tail:
            for sep, num in re.findall(rf"([之の-])({_CN_NUM})", tail):
                parts.append(f"{'之' if sep == '-' else sep}{num}")
        return f"第{main}条{''.join(parts)}"
    return ""


def _is_article_continuation(seg_text):
    """判断下一页首段（无行首新条号）是否属于上一页法条的正文延续，而非纯页码或纯章节横幅。"""
    lines = [ln.strip() for ln in (seg_text or "").splitlines() if ln.strip()]
    body_lines = [ln for ln in lines if not _RE_PAGE_NO_LINE.match(ln)]
    if not body_lines:
        return False
    if all(_RE_STRUCT_BANNER.match(ln) and len(ln) <= 40 for ln in body_lines):
        return False
    return True

def sentences(text):
    return [s for s in SENT_SPLIT.split(text) if s.strip()]

def to_children(text):
    """贪心按句聚成 ~CHILD_MAX_CHARS 的子块，相邻块有 overlap。"""
    out, cur = [], ""
    for s in sentences(text):
        # 单句超长：硬切
        while len(s) > C.CHILD_MAX_CHARS:
            head, s = s[:C.CHILD_MAX_CHARS], s[C.CHILD_MAX_CHARS:]
            if cur: out.append(cur); cur = ""
            out.append(head)
        if cur and len(cur) + len(s) > C.CHILD_MAX_CHARS:
            out.append(cur)
            cur = cur[-C.CHILD_OVERLAP_CHARS:] if C.CHILD_OVERLAP_CHARS else ""
        cur += s
    if cur.strip():
        out.append(cur)
    return [c.strip() for c in out if len(c.strip()) >= C.MIN_CHUNK_CHARS]

def page_heading(text):
    for line in text.splitlines():
        ls = line.lstrip()
        if ls.startswith("#"):
            return ls.lstrip("# ").strip()[:80]
    return ""

def _parent_window(ptext, start, child_len):
    """父块以子块位置为中心取 ≤PARENT_MAX_CHARS 的窗口，保证窗口覆盖该子块本身。
    旧实现恒取页首 ptext[:PARENT_MAX_CHARS]，中文法学单页常超 2400 字，页内后半段子块的
    parent 不含自身 → daemon 返回的整页上下文与命中段错位、破坏 grounding。短页(<=上限)时
    窗口即整页，与旧行为一致。"""
    half = max(0, (C.PARENT_MAX_CHARS - child_len) // 2)
    p0 = max(0, start - half)
    p0 = min(p0, max(0, len(ptext) - C.PARENT_MAX_CHARS))
    return ptext[p0: p0 + C.PARENT_MAX_CHARS]

def split_statute_articles(ptext):
    """EN-L1：把一页法条文本按「条」切段，返回 [(条号, 段文本), ...]。
       页首第一处条号之前的部分（章节名/页眉/上一条跨页的尾巴）条号为 ""，
       调用方回退用页级标题。整页找不到行首条号（目录页/附则说明页）→ None，走普通切块。"""
    parts = [p for p in RE_ARTICLE_SPLIT.split(ptext) if p.strip()]
    segs = [(RE_ARTICLE_NO.match(p.lstrip()), p) for p in parts]
    if not any(m for m, _ in segs):
        return None
    return [((m.group(0) if m else ""), p) for m, p in segs]

def _itemtype_map():
    """EN-L1：chunk 阶段拿 itemtype——新提取的 extracted json 的 meta 带 itemtype，
       但历史存量文件可能没有；从 papers.jsonl 建 stem→itemtype 映射兜底。
       papers.jsonl 不存在（如极旧库）→ 空映射，全按普通文献切，行为与旧版一致。"""
    mp = {}
    try:
        if C.PAPERS_JSONL.exists():
            with open(C.PAPERS_JSONL, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        p = json.loads(line)
                        mp[p.get("stem") or safe_name(p.get("key", ""))] = p.get("itemtype", "")
    except Exception:
        return {}
    return mp

def chunk_doc(rec, itemtype_map=None):
    meta = rec["meta"]
    key = rec["key"]
    # EN-L1：itemtype 两级来源：extracted meta 自带 > papers.jsonl 映射兜底（历史存量文件缺该字段）
    itemtype = meta.get("itemtype") or (itemtype_map or {}).get(safe_name(key), "") or ""
    chunks = []
    source_format = rec.get("document_format") or meta.get("fulltext_format") or "pdf"
    active_article_heading = ""
    for pg in rec.get("pages", []):
        page = pg["page"]
        ptext = pg["text"]
        heading = pg.get("heading") or pg.get("locator_label") or page_heading(ptext)
        # EN-L1：法条先按"条"切段再在条内走既有句聚合；heading 置为条号（引用即指到条）
        segs = split_statute_articles(ptext) if itemtype == "statute" else None
        if segs is None:
            segs = [("", ptext)]
        cursor = 0
        ci = 0
        for seg_idx, (seg_heading, seg_text) in enumerate(segs):
            inherited = False
            if itemtype == "statute":
                if seg_heading:
                    active_article_heading = seg_heading
                elif seg_idx == 0 and active_article_heading:
                    if _is_article_continuation(seg_text):
                        seg_heading = active_article_heading
                        inherited = True
                    else:
                        # 纯章节/编横幅页断开前一条跨页延续，避免后页非条文段落误继承旧条号
                        active_article_heading = ""
            children = to_children(seg_text)
            if not children and seg_heading and seg_text.strip() and (not inherited or _is_article_continuation(seg_text)):
                # EN-L1：单条不足最小块长(MIN_CHUNK_CHARS)也**独立成块**，绝不并进下一条——
                # "条"就是法条的引用单位，并块会让「第X条」的引注指到别的条文。
                # 只对带条号的段兜底（seg_heading 非空）：普通文献的超短页（页码/页眉噪声）
                # 维持旧行为产 0 块，不引入噪声块。
                children = [seg_text.strip()]
            for child in children:
                # 前向扫描定位 child 在整页中的起点（用前缀匹配，容忍 strip/overlap 差异）
                core = child[:40]
                idx = ptext.find(core, cursor)
                if idx < 0:
                    idx = ptext.find(core)
                start = idx if idx >= 0 else cursor
                cursor = start + max(1, len(child) - C.CHILD_OVERLAP_CHARS)
                chunks.append({
                    "chunk_id": f"{key}::p{page}::c{ci}",
                    "key": key,
                    "page": page,
                    "heading": seg_heading or heading,
                    "text": child,
                    "parent_text": _parent_window(ptext, start, len(child)),
                    "title": meta.get("title", ""),
                    "author": meta.get("author", ""),
                    "year": meta.get("year", ""),
                    "journal": meta.get("journal", ""),
                    "doi": meta.get("doi", ""),
                    "langid": meta.get("langid", ""),
                    # F 档新列（与 meta 行同 schema，便于统一表检索/去重）
                    "journal_tier": meta.get("journal_tier", ""),
                    "official_pages": meta.get("official_pages", ""),
                    # EN-L1：写解析后的 itemtype（含 papers.jsonl 兜底），statute 行下游
                    # （retriever 的 _weight_res / cite_format 模板分派）都靠它认法条
                    "itemtype": itemtype,
                    "has_pdf": source_format == "pdf",
                    "row_type": "chunk",
                })
                ci += 1
    return chunks

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    files = sorted(C.EXTRACTED.glob("*.json"))
    if args.limit: files = files[:args.limit]
    import upgrade_health as UH
    manifest = (json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8"))
                if C.INDEX_MANIFEST.exists() else {})
    has_existing_chunks = next(C.CHUNKS.glob("*.json"), None) is not None
    if not UH.group_contract_is_compatible(
            manifest, "deep", has_artifacts=has_existing_chunks):
        print("[chunk] 现有全文切块的生成契约无法确认或与当前版本不同；"
              "为避免混用两套切块，已停止增量写入。请按应用提示备份后重建索引。")
        raise SystemExit(3)
    def _needs(f):
        cf = C.CHUNKS / f.name
        if not cf.exists():
            return True
        try:
            if cf.read_text(encoding="utf-8").strip() not in ("[]", ""):
                return False                    # 已有真实块 → 跳过
            # 空块（当时 extracted ok=False 写的 "[]"）：若现在 extracted 已恢复 ok=True → 重切
            return bool(json.loads(f.read_text(encoding="utf-8")).get("ok"))
        except Exception:
            return False
    todo = [f for f in files if _needs(f)]
    print(f"[chunk] 提取文件 {len(files)}，待切块 {len(todo)}（含恢复重切）")
    imap = _itemtype_map()   # EN-L1：整批建一次 stem→itemtype 映射（历史 extracted 缺 itemtype 时兜底）
    t0 = time.time(); total = 0; ndoc = 0; skipped = 0
    for i, f in enumerate(todo, 1):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            # 空/损坏的 extracted json（如提取时被休眠杀掉留下的半截文件）：跳过不切块，
            # 不写输出，交由 01 重做该篇；避免整批 build 因单个坏文件崩溃。
            print(f"  [skip] {f.name} 读取失败(空/损坏)，跳过: {e}")
            skipped += 1
            continue
        if not rec.get("ok"):
            (C.CHUNKS / f.name).write_text("[]", encoding="utf-8"); continue
        ch = chunk_doc(rec, itemtype_map=imap)
        (C.CHUNKS / f.name).write_text(json.dumps(ch, ensure_ascii=False), encoding="utf-8")
        total += len(ch); ndoc += 1
        if i % 100 == 0 or i == len(todo):
            print(f"  {i}/{len(todo)}  累计块 {total}  {time.time()-t0:.0f}s")
    print(f"[done] {ndoc} 篇 -> {total} 块"
          + (f"，跳过损坏 {skipped}" if skipped else "") + f"  用时 {time.time()-t0:.0f}s")
    if C.INDEX_MANIFEST.exists():
        manifest = json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8"))
        UH.record_built_contract(manifest, "deep")
        UH.write_index_manifest(manifest)

if __name__ == "__main__":
    main()
