# -*- coding: utf-8 -*-
"""
EN-A3：引文定位器（契约6）——在 data/extracted/{stem}.json 的全文定位单元里查找引文。
PDF 返回页码/印刷页码，其他格式返回章节、标题或行号范围。

为什么要有它：引注核验（蓝图 G1/G2）的最后一步永远是"回到原文那一页"——检索只能给
相关块，给不出可供脚注引用的精确页位；agent 替用户核对引文时必须有这个原子能力。

匹配策略（刻意不上编辑距离库——归一化后子串匹配已覆盖 PDF 抽取文本的主要噪声源）：
  - exact：去空白 + 全角→半角 + 引号剥除后做子串匹配（PDF 抽取最常见的差异就是
    空白被打散、全半角混用、引号被换样式）；
  - fuzzy：在 exact 基础上再剥掉全部常见中英标点（容忍「，」vs「,」、顿号/逗号互换、
    书名号有无等纯标点差异；文字有一字之差就不算命中——那正是需要人工复核的信号）。
归一化时同步维护"归一化位置→原文位置"的映射，命中后能取回原文上下文（context）。
printed_page 用 page_map.printed()——此处 extracted 必然存在（我们正是从它里面搜的），
page_map 的前置条件天然满足。
只读 EXTRACTED / PAPERS_JSONL / pagemap sidecar，不写任何文件。
"""
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C
import document_formats as DF
from textutil import safe_name

# 全角 ASCII 可见区（！～ = U+FF01..U+FF5E）→ 半角，外加全角空格；与 page_map._FW 同思路，
# 这里覆盖整个可见区（page_map 只需要数字）。
_FW = {i + 0xFF01: i + 0x21 for i in range(0x5E)}
_FW[0x3000] = 0x20
# 引号族：中英弯直引号/角引号——引文被抄写时最常被换的就是引号样式，exact 档也剥掉。
# 注意 ＂＇ 是全角、先被 _FW 折到半角，所以这里只需列半角与弯/角引号。
_QUOTES = set(map(ord, "“”‘’「」『』〝〞\"'"))
# fuzzy 档追加剥除的标点（中英对照差异的主要来源）。绝不剥文字/数字。
_PUNCT = set(map(ord, "，。、；：？！（）【】《》〈〉—－…·,.;:?!()[]<>~～/\\|＿_*＊%％#＃&＆+＋=＝^`"))
# PDF 常见连字（ligature）：拆回等价 ASCII 字符，逐字映射回原索引 i，既能对齐又能精确切取 context。
_LIGATURES = {
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl",
    "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "ft", "ﬆ": "st",
}
_FUZZY_SKIP = {0x2D, 0xFFFD, 0xFFFE}   # 跨行断词连字符 '-' 与解码替换符


def _norm_map(text, fuzzy=False):
    """归一化 + 位置映射。返回 (norm_str, pos_list)：norm_str[i] 来自原文 text[pos_list[i]]。
       有了这张映射，归一化串上的命中区间才能换回原文坐标去取 context。"""
    out, pos = [], []
    for i, ch in enumerate(text or ""):
        if ch in _LIGATURES:
            for sub in _LIGATURES[ch]:
                out.append(sub)
                pos.append(i)
            continue
        o = ord(ch)
        o = _FW.get(o, o)
        c = chr(o)
        if c.isspace():
            continue
        if o in _QUOTES:
            continue
        if fuzzy and (o in _PUNCT or o in _FUZZY_SKIP):
            continue
        out.append(c.lower())
        pos.append(i)
    return "".join(out), pos


def norm_text(s, fuzzy=False):
    """只要归一化串（verify_claim 的句子重叠度计算复用它——归一化只此一份，勿另写副本）。"""
    return _norm_map(s, fuzzy)[0]


def _stem_of(key):
    """key → extracted 文件 stem。先试 safe_name(key)（zotero/folder 的常规命名），
       不中再查 papers.jsonl 的 stem 字段（个别篇 stem 与 key 不同，read_source 同款兜底）。"""
    cand = safe_name(key or "")
    if (C.EXTRACTED / f"{cand}.json").exists():
        return cand
    try:
        for line in open(C.PAPERS_JSONL, encoding="utf-8"):
            if not line.strip():
                continue
            p = json.loads(line)
            if p.get("key") == key:
                st = p.get("stem")
                if st and (C.EXTRACTED / f"{st}.json").exists():
                    return st
                break
    except Exception:
        pass
    return None


def _read_doc(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None    # 单篇提取文件损坏不该炸掉整次定位，跳过即可


def _find_in_page(text, nq_exact, nq_fuzzy):
    """在一页文本里找归一化子串。返回 (原文起, 原文止, exact:bool) 或 None。
       先 exact 后 fuzzy——exact 命中说明连标点都对得上，是更硬的核验证据。"""
    ne, pe = _norm_map(text, fuzzy=False)
    j = ne.find(nq_exact)
    if j >= 0:
        return pe[j], pe[j + len(nq_exact) - 1] + 1, True
    if nq_fuzzy:
        nf, pf = _norm_map(text, fuzzy=True)
        j = nf.find(nq_fuzzy)
        if j >= 0:
            return pf[j], pf[j + len(nq_fuzzy) - 1] + 1, False
    return None


CAP_FILES = 500      # 全库扫描上限（契约：cap 500 篇并在结果注明截断）
BM25_CANDIDATE_TOP = 150
CROSS_PAGE_WINDOW = 400


def _key_to_stem_map():
    mp = {}
    try:
        if C.PAPERS_JSONL.exists():
            with open(C.PAPERS_JSONL, encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    p = json.loads(line)
                    k = p.get("key") or ""
                    st = p.get("stem") or safe_name(k)
                    if k and st:
                        mp[k] = st
    except Exception:
        pass
    return mp


def _tokenize_for_prefilter(text):
    try:
        import textutil as TU
        toks = TU.tokenize(text or "")
        if toks:
            return toks
    except Exception:
        pass
    import re
    return [t.lower() for t in re.findall(r"[\u3400-\u9fff]{2,}|[A-Za-z0-9]{2,}", text or "")]


def _bm25_prioritized_stems(quote, available_stems, limit=BM25_CANDIDATE_TOP):
    """不传 key 且全库超 cap_files 时，先借用 data/bm25 与 data/bm25_meta（及题录轻扫兜底）
    召回与引文最相关的前 150 篇候选取并集，排在扫描队列最前面消除前 500 篇盲区。"""
    toks = _tokenize_for_prefilter(quote)
    if not toks or not available_stems:
        return []
    key_to_stem = _key_to_stem_map()
    ordered = []
    seen = set()

    def _add_key(raw_key):
        if len(ordered) >= limit:
            return
        k = str(raw_key or "").split("::", 1)[0]
        if not k:
            return
        st = key_to_stem.get(k) or safe_name(k)
        if st in available_stems and st not in seen:
            seen.add(st)
            ordered.append(st)

    # ① 正文级 data/bm25
    try:
        ids_path = C.BM25_DIR / "bm25_ids.json"
        if ids_path.exists():
            import bm25s
            ids = json.loads(ids_path.read_text(encoding="utf-8"))
            if ids:
                bm = bm25s.BM25.load(str(C.BM25_DIR), load_corpus=False)
                k_q = min(len(ids), max(limit * 4, 300))
                res, scores = bm.retrieve([toks], k=k_q)
                for idx, sc in zip(res[0], scores[0]):
                    if float(sc) <= 0:
                        continue
                    ii = int(idx)
                    if 0 <= ii < len(ids):
                        _add_key(ids[ii])
                    if len(ordered) >= limit:
                        break
    except Exception:
        pass

    # ② 题录级 data/bm25_meta（与正文级取并集补足）
    if len(ordered) < limit:
        try:
            meta_ids_path = C.BM25_META_DIR / "bm25_meta_ids.json"
            if meta_ids_path.exists():
                import bm25s
                m_ids = json.loads(meta_ids_path.read_text(encoding="utf-8"))
                if m_ids:
                    bm_m = bm25s.BM25.load(str(C.BM25_META_DIR), load_corpus=False)
                    k_q = min(len(m_ids), limit)
                    res, scores = bm_m.retrieve([toks], k=k_q)
                    for idx, sc in zip(res[0], scores[0]):
                        if float(sc) <= 0:
                            continue
                        ii = int(idx)
                        if 0 <= ii < len(m_ids):
                            _add_key(m_ids[ii])
                        if len(ordered) >= limit:
                            break
        except Exception:
            pass

    # ③ 若 bm25 均不可用，轻扫 papers.jsonl 题录词重合兜底
    if not ordered and C.PAPERS_JSONL.exists():
        try:
            q_set = set(toks)
            scored = []
            with open(C.PAPERS_JSONL, encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    p = json.loads(line)
                    st = p.get("stem") or safe_name(p.get("key", ""))
                    if st not in available_stems:
                        continue
                    blob = " ".join(str(p.get(x) or "") for x in ("title", "abstract", "keywords")).lower()
                    hit = sum(1 for t in q_set if t in blob)
                    if hit > 0:
                        scored.append((hit, st))
            scored.sort(key=lambda x: (-x[0], x[1]))
            for _h, st in scored[:limit]:
                if st not in seen:
                    seen.add(st)
                    ordered.append(st)
        except Exception:
            pass

    return ordered


def _format_cross_printed(pm_mod, stem, pn1, pn2, fmt):
    if fmt != "pdf":
        return ""
    try:
        r1 = pm_mod.printed(stem, pn1) or {}
        r2 = pm_mod.printed(stem, pn2) or {}
    except Exception:
        return ""
    d1 = r1.get("display") or ""
    d2 = r2.get("display") or ""
    if not d1 and not d2:
        return ""
    if d1 == d2:
        return d1
    p1 = r1.get("printed")
    p2 = r2.get("printed")
    if p1 is not None and p2 is not None and p1 != p2:
        approx = ("页码推算" in d1) or ("页码推算" in d2)
        return f"{p1}–{p2}（页码推算）" if approx else f"{p1}–{p2}"
    if d1 and d2:
        return f"{d1}–{d2}"
    return d1 or d2


def locate(quote, key=None, fuzzy=True, max_matches=20, cap_files=CAP_FILES):
    """定位引文。返回 {"matches":[{key,pdf_page,printed_page,exact,context}], "n":int,
       "scanned_files":int, "total_files":int}
       （契约6；截断时附 truncated/note——多出的键只增不改，不破坏契约字段）。
       key 给定只搜单篇；否则全库（超 cap_files 时先借 BM25 优先扫最相关候选 150 篇）。"""
    q = (quote or "").strip()
    nq_exact = norm_text(q, fuzzy=False)
    if len(nq_exact) < 6:
        # 太短的串（如"第3条"）在全库里到处都是，命中没有核验价值，诚实拒绝
        raise ValueError("引文太短（归一化后不足 6 字），无法可靠定位")
    nq_fuzzy = norm_text(q, fuzzy=True) if fuzzy else ""
    if len(nq_fuzzy) < 4:
        nq_fuzzy = ""            # 引文几乎全是标点：fuzzy 归一化后没剩什么，退纯 exact

    truncated = False
    prioritized_count = 0
    if key:
        st = _stem_of(key)
        files = [C.EXTRACTED / f"{st}.json"] if st else []
        total_files = len(files)
    else:
        all_files = sorted(C.EXTRACTED.glob("*.json"))
        total_files = len(all_files)
        if total_files > cap_files:
            by_stem = {f.stem: f for f in all_files}
            pri_stems = _bm25_prioritized_stems(q, set(by_stem.keys()), limit=BM25_CANDIDATE_TOP)
            pri_files = [by_stem[s] for s in pri_stems if s in by_stem]
            prioritized_count = len(pri_files)
            pri_set = set(pri_stems)
            rest_files = [f for f in all_files if f.stem not in pri_set]
            files = (pri_files + rest_files)[:cap_files]
            truncated = True
        else:
            files = all_files

    import page_map as PM
    matches = []
    scanned_files = 0
    for f in files:
        scanned_files += 1
        d = _read_doc(f)
        if not d:
            continue
        k = key or d.get("key") or f.stem
        fmt = d.get("document_format") or (d.get("meta") or {}).get("fulltext_format") or "pdf"
        pages = d.get("pages") or []
        doc_matched = False
        for pg in pages:
            text = pg.get("text") or ""
            if not text:
                continue
            found = _find_in_page(text, nq_exact, nq_fuzzy)
            if not found:
                continue
            doc_matched = True
            i0, i1, exact = found
            ctx = text[max(0, i0 - 60): i1 + 60].replace("\n", " ").strip()
            try:
                pn = int(pg.get("page") or pg.get("pdf_page") or 0)
            except Exception:
                pn = 0
            # 印刷页：pagemap sidecar 按 stem 存，用 f.stem 查最稳（key≠stem 的个别篇也不落空）
            try:
                pr = ((PM.printed(f.stem, pn) or {}).get("display") or "") if fmt == "pdf" else ""
            except Exception:
                pr = ""
            matches.append({"key": k, "position": pn, "pdf_page": pn if fmt == "pdf" else None,
                            "printed_page": pr, "fulltext_format": fmt,
                            "locator": DF.locator_label(fmt, pn, pg.get("heading"), pg.get("locator_label")),
                            "exact": bool(exact), "context": ctx})
            if len(matches) >= max_matches:
                break

        # 跨页引文滑窗匹配：拼接相邻两页（前页末 400 字 + 次页首 400 字），仅采真正跨边界命中
        if not doc_matched and len(matches) < max_matches and len(pages) >= 2:
            for idx in range(len(pages) - 1):
                pg_a, pg_b = pages[idx], pages[idx + 1]
                text_a = pg_a.get("text") or ""
                text_b = pg_b.get("text") or ""
                if not text_a or not text_b:
                    continue
                tail_a = text_a[-CROSS_PAGE_WINDOW:]
                head_b = text_b[:CROSS_PAGE_WINDOW]
                joined = tail_a + "\n" + head_b
                found = _find_in_page(joined, nq_exact, nq_fuzzy)
                if not found:
                    continue
                i0, i1, exact = found
                split_pos = len(tail_a)
                if not (i0 < split_pos and i1 > split_pos + 1):
                    continue
                ctx = joined[max(0, i0 - 60): i1 + 60].replace("\n", " ").strip()
                try:
                    pn1 = int(pg_a.get("page") or pg_a.get("pdf_page") or 0)
                except Exception:
                    pn1 = 0
                try:
                    pn2 = int(pg_b.get("page") or pg_b.get("pdf_page") or 0)
                except Exception:
                    pn2 = 0
                pr = _format_cross_printed(PM, f.stem, pn1, pn2, fmt)
                loc1 = DF.locator_label(fmt, pn1, pg_a.get("heading"), pg_a.get("locator_label"))
                loc2 = DF.locator_label(fmt, pn2, pg_b.get("heading"), pg_b.get("locator_label"))
                matches.append({
                    "key": k,
                    "position": pn1,
                    "pdf_page": pn1 if fmt == "pdf" else None,
                    "pdf_page_end": pn2 if fmt == "pdf" else None,
                    "printed_page": pr,
                    "fulltext_format": fmt,
                    "locator": f"{loc1}–{loc2}" if loc1 != loc2 else loc1,
                    "exact": bool(exact),
                    "cross_page": True,
                    "context": ctx,
                })
                if len(matches) >= max_matches:
                    break

        if len(matches) >= max_matches:
            truncated = truncated or (key is None)   # 命中截断也如实相告
            break

    out = {"matches": matches, "n": len(matches),
           "scanned_files": scanned_files, "total_files": total_files}
    if truncated:
        out["truncated"] = True
        if prioritized_count:
            out["note"] = (
                f"结果已截断（已优先扫描 BM25 相关候选 {prioritized_count} 篇，"
                f"共扫描 {scanned_files}/{total_files} 篇；全库扫描上限 {cap_files} 篇 / "
                f"命中上限 {max_matches} 条），建议带 key 精确定位"
            )
        else:
            out["note"] = (
                f"结果已截断（共扫描 {scanned_files}/{total_files} 篇；"
                f"全库扫描上限 {cap_files} 篇 / 命中上限 {max_matches} 条），建议带 key 精确定位"
            )
    return out
