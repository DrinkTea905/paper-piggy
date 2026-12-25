# -*- coding: utf-8 -*-
"""
检索核心（被 server.py in-process import：R.load_all / R.search / R.STATE / R.M）。
三档就绪分级：
  - L-only 词法模式：只有 bm25_meta（无 LanceDB 表）→ 纯词法搜题录，0 模型加载、秒级就绪。
  - full 模式：有 LanceDB 表 → bge-m3 稠密 + bm25 词法 → RRF → reranker 精排（表已含 meta/chunk 行）。
standalone（python retriever.py）为备用，产品不用。
"""
import sys, json, time, threading, os, re
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C
import document_formats as DF
from textutil import tokenize, load_legal_synonyms

import lancedb
import bm25s
import journal_tiers as JT
import source_rules as SR          # 法源/报告规则定档 + 手动改档（优先级高于期刊分级引擎）
try:
    import journal_grading as JG   # 期刊权重引擎（可选；缺失/出错则回退旧离散档，不影响检索）
except Exception as _jg_e:
    JG = None
    print("[retriever] journal_grading 未加载，期刊权重回退旧离散档：", _jg_e, flush=True)
from fastapi import FastAPI
from pydantic import BaseModel
from typing import Optional
import uvicorn

STATE = {
    "last_active": time.time(), "ready": False, "mode": None,
    "error": None,
    "retrieval_loaded": False, "retrieval_loading": False, "active_retrievals": 0,
    "optimizing": False,
}
M = {}  # 模型与索引句柄
_DICT_MTIME = 0   # 上次载入时 jieba 法律词典的 mtime；变化才热重载（见 load_all）
_RETRIEVAL_CV = threading.Condition(threading.RLock())
_RETRIEVAL_KEYS = ("embed", "rerank", "bm25", "bm25_ids", "bm25_key_index", "meta_bm25", "meta_ids")
_PREFILTER_MAX_KEYS = 200
_NEIGHBORS_MAX_CHUNKS = 64
_WIKI_OPTIMIZE_VERSION_THRESHOLD = 200
_WIKI_OPTIMIZE_COOLDOWN_S = 300.0
_LAST_WIKI_OPTIMIZE_TS = 0.0
_SEARCH_POOL = None
_SEARCH_POOL_LOCK = threading.Lock()
_BM25_KEY_IDX_LOCK = threading.Lock()
_TBL_REFRESH_LOCK = threading.Lock()
_WIKI_OPT_LOCK = threading.Lock()


def _get_search_pool():
    global _SEARCH_POOL
    if _SEARCH_POOL is None:
        with _SEARCH_POOL_LOCK:
            if _SEARCH_POOL is None:
                _SEARCH_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="retriever-recall")
    return _SEARCH_POOL


def _is_stale_lance_error(exc):
    """识别 LanceDB 外部压缩删除旧分片后，旧表句柄报出的文件/清单缺失错误。"""
    if not isinstance(exc, (RuntimeError, OSError, ValueError)):
        return False
    msg = str(exc).lower()
    return any(tok in msg for tok in (
        "not found", "notfound", "no such file", "missing file",
        "os error 2", "系统找不到指定的文件", "manifest",
    ))


def _try_refresh_tbl_inplace():
    """在检测到外部压缩导致句柄过期时，互斥地切到最新版本或重开同一表句柄。"""
    with _TBL_REFRESH_LOCK:
        tbl = M.get("tbl")
        if tbl is None:
            return False
        try:
            if hasattr(tbl, "checkout_latest"):
                tbl.checkout_latest()
                M["row_count"] = tbl.count_rows()
                return True
        except Exception:
            pass
        try:
            uri = getattr(getattr(tbl, "_conn", None), "uri", None) or str(C.LANCEDB_DIR)
            tname = getattr(tbl, "name", None) or C.TABLE_NAME
            db = lancedb.connect(str(uri))
            new_tbl = db.open_table(str(tname))
            M["tbl"] = new_tbl
            M["row_count"] = new_tbl.count_rows()
            return True
        except Exception:
            return False


def refresh_table_handle():
    """在无活动检索时安全刷新内存中的 LanceDB 表句柄（供维护压缩后调用）。"""
    with _RETRIEVAL_CV:
        while STATE.get("active_retrievals", 0) > 0:
            _RETRIEVAL_CV.wait(timeout=0.5)
        if "tbl" not in M:
            return False
        ok = _try_refresh_tbl_inplace()
        _RETRIEVAL_CV.notify_all()
        return ok

def log(*a): print("[retriever]", *a, flush=True)

# ═══ 加载 ════════════════════════════════════════════════════════
def load_all():
    """刷新库目录与轻量句柄；检索模型/BM25 留到首次检索再加载。"""
    victims = []
    try:
        with _RETRIEVAL_CV:
            # 建库收尾可能与上一条慢查询相撞；等它退出后再换目录/表句柄，避免半新半旧。
            while STATE.get("active_retrievals", 0) > 0:
                _RETRIEVAL_CV.wait(timeout=0.5)
            victims = _drop_retrieval_locked()
            STATE["ready"] = False
            try:
                _load_catalog_locked()
            finally:
                _RETRIEVAL_CV.notify_all()
    finally:
        # ONNX Session / BM25 数组在锁外析构，避免下一条请求长时间卡在生命周期锁上。
        victims.clear()
        try:
            import gc; gc.collect()
        except Exception:
            pass


def _load_catalog_locked():
    t0 = time.time()
    STATE["mode"] = None
    STATE["error"] = None
    _WEIGHT_MEMO.clear()   # 换库/改档/重载后清权重缓存，避免串旧值
    # 重载前先丢掉旧目录/句柄。最重要的是清掉历史版本留下的 records：它曾把 LanceDB
    # 全表（含 1024 维向量）物化成 Python dict/list/float，20 万行会膨胀到约 10GB。
    for _k in ("tbl", "row_count", "records", "papers", "statute_status", "wiki"):
        M.pop(_k, None)
    # 词典/分级热重载：build 子进程重写了 jieba 法律词典与 journal_tiers.json 后，server 进程若不重载，
    # 查询侧分词/期刊分级会一直用旧数据、新入典术语搜不到（#48/#49）。按 mtime 变化才重载，避免每次重建 FREQ。
    try:
        import textutil as _TU
        global _DICT_MTIME
        _mt = os.path.getmtime(C.LEGAL_DICT) if C.LEGAL_DICT.exists() else 0
        if _mt != _DICT_MTIME:
            _TU.reload_userdict()
            _DICT_MTIME = _mt
    except Exception as e:
        log("jieba 词典热重载跳过：", e)
    try:
        JT.reload()
    except Exception as e:
        log("journal_tiers 热重载跳过：", e)
    db = lancedb.connect(str(C.LANCEDB_DIR))
    if hasattr(db, "list_tables"):
        try:
            _resp = db.list_tables()
            _names = getattr(_resp, "tables", _resp)
            tbl_exists = C.TABLE_NAME in list(_names or ())
        except Exception:
            tbl_exists = C.TABLE_NAME in db.table_names()
    else:
        tbl_exists = C.TABLE_NAME in db.table_names()
    meta_ready = (C.BM25_META_DIR / "bm25_meta_ids.json").exists()

    # 向量由不同引擎/模型生成时不可混用。index_semantic 是 manifest.backend 的唯一写入者；
    # 若设置与已建表不一致，必须 fail closed，提示用户重建，而不是悄悄用新查询向量搜旧表。
    if tbl_exists and C.INDEX_MANIFEST.exists():
        try:
            man = json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8"))
            built_backend = man.get("backend")
        except Exception as e:
            STATE["mode"] = "manifest_error"
            STATE["error"] = f"索引清单损坏，已停止检索以保护结果可靠性：{e}。请清空并重建索引。"
            log(STATE["error"])
            return
        import upgrade_health as _UH
        contract_mismatch = _UH.incompatible_built_groups(man)
        if contract_mismatch:
            labels = "、".join(_UH.INDEX_CONTRACT_DETAILS[x] for x in contract_mismatch)
            STATE["mode"] = "contract_mismatch"
            STATE["error"] = (f"现有索引的生成契约无法确认或与当前版本不兼容（{labels}）。"
                              "已停止检索以避免混用错误结果；请按应用提示备份后重建索引。")
            log(STATE["error"])
            return
        if built_backend:
            import settings as _S
            current_backend = _S.backend()
            built_identity = man.get("embedding_identity")
            identity_mismatch = bool(built_identity and built_identity != _S.embedding_identity())
            if built_backend != current_backend or identity_mismatch:
                STATE["mode"] = "backend_mismatch"
                STATE["error"] = (f"现有索引的向量引擎/模型与当前设置不一致"
                                  f"（索引后端 {built_backend}，当前后端 {current_backend}）。"
                                  "已停止检索，请在设置中清空并重建索引。")
                log(STATE["error"])
                return

    if not tbl_exists and not meta_ready:
        STATE["mode"] = None; STATE["ready"] = False
        log("未建库（无表、无 L 档）——等首启向导 POST /index/light")
        return

    if not tbl_exists and meta_ready:
        _load_light_catalog()
        _load_wiki_index()
        STATE["mode"] = "light"; STATE["ready"] = True
        log(f"L档目录就绪：{len(M['papers'])} 篇；词法索引将在首次检索时加载，用时 {time.time()-t0:.1f}s")
        return

    # full 模式启动只开轻量表句柄、读题录；ONNX/API 客户端与 BM25 首次检索才加载。
    M["tbl"] = db.open_table(C.TABLE_NAME)
    # ★ 绝不再 tbl.to_arrow().to_pylist() 全表物化。向量留在 LanceDB；每次检索只取
    # RRF 后的几十/百余条候选，且候选详情明确不读取 vector 列。
    M["row_count"] = M["tbl"].count_rows()
    # full 模式也载入题录字典：① 顶栏正确篇数（否则显示 0） ② 非深索篇的 meta 兜底展示
    if C.PAPERS_JSONL.exists():
        pp = {}
        with open(C.PAPERS_JSONL, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    _p = DF.normalize_record(json.loads(line)); pp[_p["key"]] = _p
        M["papers"] = pp
    _build_statute_map()   # EN-L5：full 模式同样要有 key→statute_status（输出徽标+已废止降权）
    _load_wiki_index()
    STATE["mode"] = "full"; STATE["ready"] = True
    log(f"full 目录就绪（检索组件按需加载）：{M['row_count']} 块 / {len(M.get('papers', {}))} 篇"
        f" / {len(M.get('wiki', {}))} 综合页，用时 {time.time()-t0:.1f}s")

def _load_light_catalog():
    papers = {}
    if C.PAPERS_JSONL.exists():
        with open(C.PAPERS_JSONL, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    p = DF.normalize_record(json.loads(line))
                    papers[p["key"]] = p
    M["papers"] = papers
    _build_statute_map()


def _drop_retrieval_locked():
    """在 _RETRIEVAL_CV 内移走重组件，返回旧对象以便锁外析构。LanceDB 表句柄刻意保留。"""
    victims = [M.pop(k) for k in _RETRIEVAL_KEYS if k in M]
    STATE["retrieval_loaded"] = False
    STATE["retrieval_loading"] = False
    return victims


def _load_retrieval_locked():
    """首次使用时加载当前模式所需组件。调用者必须持有 _RETRIEVAL_CV。"""
    if STATE.get("retrieval_loaded"):
        return
    if not STATE.get("ready") or STATE.get("mode") not in ("light", "full"):
        raise RuntimeError("检索索引尚未就绪")
    STATE["retrieval_loading"] = True
    t0 = time.time()
    new = {}
    try:
        if STATE.get("mode") == "light":
            new["meta_bm25"] = bm25s.BM25.load(str(C.BM25_META_DIR), load_corpus=False)
            new["meta_ids"] = json.loads(
                (C.BM25_META_DIR / "bm25_meta_ids.json").read_text(encoding="utf-8"))
        else:
            from embedder import get_embedder
            from reranker import get_reranker
            import settings as S
            api = S.is_api()
            log("按需加载嵌入器（" + ("API" if api else "本地 ONNX-INT8") + "）...")
            new["embed"] = get_embedder()
            log("按需加载重排器（" + ("API" if api else "本地 ONNX") + "）...")
            new["rerank"] = get_reranker()
            new["bm25"] = bm25s.BM25.load(str(C.BM25_DIR), load_corpus=False)
            new["bm25_ids"] = json.loads(
                (C.BM25_DIR / "bm25_ids.json").read_text(encoding="utf-8"))
        M.update(new)
        STATE["retrieval_loaded"] = True
        STATE["last_active"] = time.time()
        log(f"检索组件已按需加载（{STATE.get('mode')}），用时 {time.time()-t0:.1f}s")
        # 冷启动时缺失的 wiki 检索行在组件真正可用后补嵌；失败不影响本次检索。
        if STATE.get("mode") == "full":
            try:
                import wiki_store as W
                W.reindex_missing_pages()
            except Exception as e:
                log("wiki 检索行按需回灌跳过：", e)
    except Exception:
        for k in _RETRIEVAL_KEYS:
            M.pop(k, None)
        STATE["retrieval_loaded"] = False
        raise
    finally:
        STATE["retrieval_loading"] = False
        _RETRIEVAL_CV.notify_all()


def _begin_retrieval(load_if_cold=True):
    """登记一次检索使用；活动计数保证空闲线程不会在请求中途释放组件。"""
    with _RETRIEVAL_CV:
        if not STATE.get("retrieval_loaded"):
            if not load_if_cold:
                return False
            _load_retrieval_locked()
        STATE["active_retrievals"] = int(STATE.get("active_retrievals", 0)) + 1
        STATE["last_active"] = time.time()
        return True


def _end_retrieval():
    with _RETRIEVAL_CV:
        STATE["active_retrievals"] = max(0, int(STATE.get("active_retrievals", 0)) - 1)
        STATE["last_active"] = time.time()  # 从最后一次检索完成开始计空闲时间
        _RETRIEVAL_CV.notify_all()


def release_retrieval_if_idle(timeout_s, force=False):
    """达到空闲阈值后释放 ONNX/API 客户端与 BM25；活动检索期间绝不释放。"""
    victims = []
    with _RETRIEVAL_CV:
        if not STATE.get("retrieval_loaded") or STATE.get("active_retrievals", 0) > 0:
            return False
        idle_s = max(0.0, time.time() - float(STATE.get("last_active", time.time())))
        if not force and (float(timeout_s or 0) <= 0 or idle_s < float(timeout_s)):
            return False
        victims = _drop_retrieval_locked()
        _RETRIEVAL_CV.notify_all()
    victims.clear()
    try:
        import gc; gc.collect()
    except Exception:
        pass
    log("检索组件已释放：下次检索会自动重新加载")
    return True


def retrieval_status():
    def _snapshot():
        return {
            "loaded": bool(STATE.get("retrieval_loaded")),
            "loading": bool(STATE.get("retrieval_loading")),
            "active": int(STATE.get("active_retrievals", 0)),
            "idle_s": max(0, round(time.time() - float(STATE.get("last_active", time.time())))),
        }

    # 首次加载模型或执行向量库压缩时会持有生命周期锁，避免别的请求看到半套组件。
    # 状态查询只读几个原子标量；若已明确处于 loading/optimizing，就直接快照返回，
    # 设置页才能及时显示状态而不被阻塞。
    if STATE.get("retrieval_loading") or STATE.get("optimizing"):
        return _snapshot()
    with _RETRIEVAL_CV:
        return _snapshot()

def _build_statute_map():
    """EN-L5：从已载入的题录建 key→statute_status 映射（契约11）。只存非空值——
       法条只占库的小头，内存可忽略；LanceDB 表 schema 不加列，检索输出侧按此现算。"""
    M["statute_status"] = {k: p.get("statute_status") for k, p in (M.get("papers") or {}).items()
                           if p.get("statute_status")}

def _statute_status_of(key):
    """EN-L5：取一篇的时效标识（""｜"已修订"｜"已废止"），无映射/非法条 → ""。"""
    return (M.get("statute_status") or {}).get(key or "", "")


# 检索输出/重排实际需要的列。故意不含 vector：1024 维向量只有 dense 检索和“找相似”的
# 查询向量需要，候选详情若把它一并 to_list()，仍会制造大量 Python float。
_RESULT_COLUMNS = (
    "chunk_id", "key", "page", "heading", "text", "parent_text", "title", "author",
    "year", "journal", "issn", "doi", "langid", "journal_tier", "row_type", "itemtype",
    "official_pages", "has_pdf", "ingested_at",
)


def _existing_columns(columns):
    """按真实表 schema 裁列，兼容没有 row_type/issn 等字段的历史表。"""
    names = set(M["tbl"].schema.names)
    return [c for c in columns if c in names]


def _sql_str(value):
    """Lance SQL 字符串字面量；chunk_id/key 虽由程序生成，仍完整转义单引号。"""
    return "'" + str(value).replace("'", "''") + "'"


def _scan_where(predicate, columns, limit=None):
    """LanceDB 纯过滤查询；只读取指定列，绝不隐式带回 vector。"""
    if "tbl" not in M:
        return []
    cols = _existing_columns(columns)
    if not cols:
        return []
    def _run():
        q = M["tbl"].search(None).where(predicate)
        q = q.select(cols)
        if limit is not None:
            q = q.limit(max(1, int(limit)))
        return q.to_list()
    try:
        return _run()
    except Exception as exc:
        if _is_stale_lance_error(exc) and _try_refresh_tbl_inplace():
            return _run()
        raise


def fetch_records(chunk_ids):
    """按 chunk_id 批量取候选详情，返回 id→row；向量始终留在 LanceDB。"""
    ids = list(dict.fromkeys(str(x) for x in (chunk_ids or []) if x))
    if not ids or "tbl" not in M:
        return {}
    pred = "chunk_id IN (" + ",".join(_sql_str(x) for x in ids) + ")"
    rows = _scan_where(pred, _RESULT_COLUMNS, limit=len(ids))
    return {r.get("chunk_id"): r for r in rows if r.get("chunk_id")}


def existing_chunk_ids(chunk_ids):
    """返回确实存在于表内的 chunk_id 集合（wiki 回灌/删除使用）。"""
    ids = list(dict.fromkeys(str(x) for x in (chunk_ids or []) if x))
    if not ids or "tbl" not in M:
        return set()
    pred = "chunk_id IN (" + ",".join(_sql_str(x) for x in ids) + ")"
    return {r.get("chunk_id") for r in _scan_where(pred, ("chunk_id",), limit=len(ids))
            if r.get("chunk_id")}


def _rows_for_key(key, columns, row_type=None, limit=64, page=None):
    if not key or "tbl" not in M:
        return []
    from dbutil import key_predicate
    use_type = row_type if row_type and "row_type" in M["tbl"].schema.names else None
    pred = key_predicate([key], row_type=use_type)
    if page is not None and "page" in M["tbl"].schema.names:
        try:
            # page 是 LanceDB 的整数列；把过滤下推，避免一部长法典超过 512 块时漏掉后面的条文。
            pred = f"({pred}) AND page = {int(page)}"
        except (TypeError, ValueError):
            pass
    return _scan_where(pred, columns, limit=limit) if pred else []


def find_statute_heading(key, page):
    """按 (key,page) 查法条 heading；代替遍历全表内存字典。"""
    if not key or page is None:
        return ""
    rows = _rows_for_key(key, ("page", "heading"), row_type="chunk", limit=8, page=page)
    for r in rows:
        if r.get("page") == page and "条" in (r.get("heading") or ""):
            return r.get("heading") or ""
    return ""

def _load_wiki_index():
    """载入综合层页元数据 index.json → M["wiki"]（id→meta），供检索期标注/降权/展示。
       顺带存量自愈：把降级页（未配 key / LLM 失败 / 无命中 → 正文其实是原文片段清单）
       移出检索表。新写入已由 wiki_store._persist_page 拦下；这里清历史遗留。只删表行，不删 .md。
       注意：本函数在 STATE["mode"] 被置为 full **之前**调用，故按 M["tbl"] 判断而非 mode。"""
    try:
        import wiki_store as W
        M["wiki"] = W.index_map()
    except Exception as e:
        M["wiki"] = {}
        log("wiki index 载入失败（视为空）：", e)
        return
    if "tbl" not in M:
        return
    present = existing_chunk_ids([f"{pid}::wiki" for pid in M["wiki"]])
    stale_rows = [pid for pid, meta in M["wiki"].items()
                  if W.is_degraded(meta.get("generated_by", "")) and f"{pid}::wiki" in present]
    for pid in stale_rows:
        try:
            delete_wiki_page(pid)      # 删表行 + 内存登记（幂等）；页面仍可在综述库阅读
            log(f"降级综合页 {pid} 已移出检索表（仍可在综述库阅读）")
        except Exception as e:
            log(f"清理降级页 {pid} 失败：", e)
    if stale_rows:
        M["wiki"] = W.index_map()      # delete_wiki_page 会 pop 掉条目，重载回其余页的 meta
    # 存量回灌需要嵌入器。冷启动故意不加载检索组件，等首次检索的
    # _load_retrieval_locked() 再补；重载发生在组件已加载态时仍可立即补。
    if STATE.get("retrieval_loaded"):
        try:
            W.reindex_missing_pages()
        except Exception as e:
            log("综合页回灌失败（不影响其余检索）：", e)

# ═══ 检索：full 模式 ════════════════════════════════════════════
def _cap_per_key(chunk_ids, k, per_key):
    """按 key 限流：每篇文献最多取 per_key 个块，凑够 k 个为止。

    召回是按**块**排名的，而一篇深索长文有几十上百块、彼此又高度相似——
    命中一块往往意味着命中一片。不限流时它们会把召回名额整个吃光，
    候选池里只剩两三篇文献，后面的融合、重排、加权全都无从发挥。
    chunk_id 的 `::` 前缀即 key，不用回表就能分组。"""
    if per_key <= 0:
        return chunk_ids[:k]
    seen, out = {}, []
    for cid in chunk_ids:
        key = str(cid).split("::", 1)[0]
        n = seen.get(key, 0)
        if n >= per_key:
            continue
        seen[key] = n + 1
        out.append(cid)
        if len(out) >= k:
            break
    return out


# 限流会丢弃大量同篇块，所以要超取。8 倍是量出来的：per_key=2 时 38 条金标
# 查询全部能凑满 k，再大只是白读 IO。
_RECALL_OVERFETCH = 8


def _bm25_retrieve(bm25_obj, toks, k, weight_mask=None, fallback_k=None):
    """统一调用 bm25s.retrieve：强制关闭 tqdm 进度条，按需透传 weight_mask，并兼容精简测试替身。

    返回 (res, scores, used_mask)。若不支持 weight_mask 或维度不匹配，单次退回 fallback_k 召回。
    """
    if weight_mask is not None:
        scores_meta = getattr(bm25_obj, "scores", None)
        mask_ok = not (
            isinstance(scores_meta, dict)
            and scores_meta.get("num_docs") is not None
            and int(scores_meta["num_docs"]) != len(weight_mask)
        )
        if mask_ok:
            try:
                res, scs = bm25_obj.retrieve([toks], k=k, show_progress=False, weight_mask=weight_mask)
                return res, scs, True
            except (TypeError, ValueError):
                pass
    eff_k = k if fallback_k is None else fallback_k
    try:
        res, scs = bm25_obj.retrieve([toks], k=eff_k, show_progress=False)
        return res, scs, False
    except TypeError:
        res, scs = bm25_obj.retrieve([toks], k=eff_k)
        return res, scs, False


def _get_bm25_key_index():
    """惰性构建 bm25_ids 的 key -> 文档下标映射，加速白名单检索（随 bm25_ids 更换自动失效）。"""
    bm25_ids = M.get("bm25_ids")
    if not bm25_ids:
        return {}
    tag = (id(bm25_ids), len(bm25_ids), bm25_ids[0], bm25_ids[-1])
    cached = M.get("bm25_key_index")
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == tag:
        return cached[1]
    with _BM25_KEY_IDX_LOCK:
        cached = M.get("bm25_key_index")
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == tag:
            return cached[1]
        idx = {}
        for i, cid in enumerate(bm25_ids):
            k = str(cid).split("::", 1)[0]
            idx.setdefault(k, []).append(i)
        M["bm25_key_index"] = (tag, idx)
        return idx


def dense_search(q, k, per_key=None, keys=None):
    per_key = getattr(C, "DENSE_PER_KEY", 0) if per_key is None else per_key
    key_list = None
    key_set = None
    if keys is not None:
        key_list = list(dict.fromkeys(str(x) for x in keys if x))
        if not key_list:
            return []
        key_set = set(key_list)
    qv = M["embed"].encode([q], max_length=256)[0]
    want = k * _RECALL_OVERFETCH if per_key > 0 else k
    use_prefilter = key_list is not None and len(key_list) <= _PREFILTER_MAX_KEYS
    where = ("key IN (" + ",".join(_sql_str(x) for x in key_list) + ")") if use_prefilter else None
    select_cols = ("chunk_id",) if (key_set is None or use_prefilter) else ("chunk_id", "key")

    def _run():
        qb = (M["tbl"].search(qv.tolist()).metric("cosine")
              .select(_existing_columns(select_cols) + ["_distance"]))
        if where:
            try:
                qb = qb.where(where, prefilter=True)
            except TypeError:
                qb = qb.where(where)
        return qb.limit(want).to_list()

    try:
        hits = _run()
    except Exception as exc:
        if _is_stale_lance_error(exc) and _try_refresh_tbl_inplace():
            hits = _run()
        else:
            raise
    if key_set is not None and not use_prefilter:
        # 超过 SQL IN 下推上限的大范围白名单：在 _cap_per_key 之前先过滤，
        # 防止范围外文献占满 k 名额，同时保证 dense_search(..., keys=...) 严格遵守白名单语义。
        chunk_ids = [
            h["chunk_id"] for h in hits
            if str(h.get("key") or str(h["chunk_id"]).split("::", 1)[0]) in key_set
        ]
    else:
        chunk_ids = [h["chunk_id"] for h in hits]
    return _cap_per_key(chunk_ids, k, per_key)

# EN-L3：同义词命中判定里的"含中文"检查（英文缩写组员如 ai/dpa 只走 token 全等通道，
# 不走 substring 通道——"ai" 是 "chain"/"detail" 的子串，substring 会大面积误命中）
_CJK_RE = re.compile(r'[一-鿿]')

def _expand_tokens(query, toks):
    """EN-L3：查询侧同义词 OR 扩展（契约12）。**只扩 bm25 的查询词袋**——索引侧一个字节不动，
       所以零重建成本；dense 不参与（语义向量本身能泛化同义词，再扩是画蛇添足）。
       命中判定双通道：① 分词后 token 恰等于组员（组员已由 build_dict 进 jieba 词典，
       正常能整词切出）；② 中文组员兜底用原始查询串包含判断（词典未重建的旧库里组员会被
       切碎，token 全等失配，substring 仍能接住）。命中后把组内**其它**词 tokenize 并入
       词袋——bm25 词袋天然 OR 语义，加词只增召回不丢原词。C.SYN_EXPAND=False 一键关闭。"""
    if not getattr(C, "SYN_EXPAND", True) or not toks:
        return toks
    try:
        groups = load_legal_synonyms()
    except Exception:
        return toks
    if not groups:
        return toks
    ql = (query or "").lower()
    tset = set(toks)
    extra = []
    for g in groups:
        # substring 兜底通道要求组员 ≥3 字：2 字简称（未检/法援/家暴…）跨词边界误命中率高
        # （如「尚未检验」含「未检」）；它们已进 jieba 词典，走 token 全等通道即可命中
        hit = {w for w in g if w in tset or (len(w) >= 3 and _CJK_RE.search(w) and w in ql)}
        if not hit:
            continue
        for w in g - hit:
            for t in tokenize(w):
                if t not in tset:
                    tset.add(t)
                    extra.append(t)
    return toks + extra

def bm25_search(q, k, per_key=None, keys=None):
    per_key = getattr(C, "BM25_PER_KEY", 0) if per_key is None else per_key
    toks = _expand_tokens(q, tokenize(q))   # EN-L3：查询侧同义扩展（索引侧不动）
    if not toks:
        return []
    bm25_ids = M.get("bm25_ids") or []
    n_docs = len(bm25_ids)
    if n_docs == 0:
        return []
    want = k * _RECALL_OVERFETCH if per_key > 0 else k    # 同 dense：限流前先超取
    if keys is not None:
        key_set = {str(x) for x in keys if x}
        if not key_set:
            return []
        # weight_mask 是定长布尔数组，开销与 key_set 规模无关，因此对任意规模白名单均可直接下推。
        key_idx = _get_bm25_key_index()
        allowed = []
        for kk in key_set:
            allowed.extend(key_idx.get(kk, ()))
        if not allowed:
            return []
        import numpy as np
        mask = np.zeros(n_docs, dtype=np.bool_)
        mask[allowed] = True
        req_k = min(want, len(allowed), n_docs)
        res, scs, used_mask = _bm25_retrieve(
            M["bm25"], toks, k=req_k, weight_mask=mask, fallback_k=min(want, n_docs)
        )
        if used_mask:
            hits = [
                bm25_ids[int(i)]
                for i, sc in zip(res[0], scs[0])
                if float(sc) > 0.0 and str(bm25_ids[int(i)]).split("::", 1)[0] in key_set
            ]
        else:
            hits = [
                bm25_ids[int(i)]
                for i in res[0]
                if str(bm25_ids[int(i)]).split("::", 1)[0] in key_set
            ]
        return _cap_per_key(hits, k, per_key)
    res, _, _ = _bm25_retrieve(M["bm25"], toks, k=min(want, n_docs))
    return _cap_per_key([bm25_ids[int(i)] for i in res[0]], k, per_key)

def rrf(dense_ids, bm25_ids, k=C.RRF_K):
    score = {}
    for rank, cid in enumerate(dense_ids):
        score[cid] = score.get(cid, 0) + 1.0 / (k + rank + 1)
    for rank, cid in enumerate(bm25_ids):
        score[cid] = score.get(cid, 0) + 1.0 / (k + rank + 1)
    return [cid for cid, _ in sorted(score.items(), key=lambda x: -x[1])]

def _tier_of(r):
    t = r.get("journal_tier")
    return t if t else JT.tier_of(r.get("journal", ""))

def _active_discipline():
    """整库锁定学科（journal_grading）。从 settings 实时读——改设置即时生效、不用重启/重建。"""
    try:
        import settings as S
        return S.discipline()
    except Exception:
        return "law"

_WEIGHT_MEMO = {}   # (discipline, journal, issn) -> weight_result；load_all 时清空（改档/换库后不串旧值）

def _weight_res(r):
    """从全类型统一事实源取得评价；优先叠加 papers.jsonl 最新题录，避免旧表行掩盖新刊名/ISSN。"""
    if _is_wiki(r):
        return None
    try:
        import grading_svc as GS
        base = {k: v for k, v in r.items() if v not in (None, "", [])}
        paper = (M.get("papers") or {}).get(r.get("key", "")) or {}
        if paper:
            base.update({k: v for k, v in paper.items() if v not in (None, "", [])})
        return GS.evaluate_paper(base, compute=True)
    except Exception:
        return None

def _attach_weight(d, wr):
    """把统一评价挂到检索结果；优先补全 objective_label/band/band_name，并同步保留 journal_tier 消除打架。"""
    d["journal_weight"] = wr.get("weight") if wr else None
    _t = wr.get("tier") if wr else None
    d["weight_tier"] = wr.get("band_name") if wr else None
    d["weight_tier_code"] = _t                                    # 原始 T? 码（调试/兼容用）
    d["weight_needs_review"] = bool(wr.get("needs_review") or wr.get("needsReview")) if wr else False
    d["weight_src"] = wr.get("src") if wr else None               # manual=手动改档 / rule=法源报告规则（前端标记）
    for key in ("source_type", "source_type_name", "objective_label", "objective_label_display",
                "underlying_objective_label", "underlying_catalogs", "band", "band_name",
                "standard_band_name", "auto_band", "auto_band_name", "auto_standard_band_name",
                "band_rank", "internal_tier", "manual", "hit_catalogs", "explain"):
        d[key] = wr.get(key) if wr else None
    if wr:
        unified_tier = wr.get("objective_label") or wr.get("band_name")
        if unified_tier:
            d["journal_tier"] = unified_tier
        if wr.get("rank") is not None:
            d["tier_rank"] = wr.get("rank")
    return d

def _is_wiki(r):
    """综合层 wiki 行：row_type=="wiki" 或 chunk_id 以 "::wiki" 结尾
       （后者兼容旧表无 row_type 列的情形，见 index_wiki_page 的按需列适配）。"""
    return r.get("row_type") == "wiki" or str(r.get("chunk_id", "")).endswith("::wiki")

def _wiki_meta(r):
    """取该 wiki 行的页元数据（generated_at/stale/sources…），来自 M["wiki"]（index.json 载入）。"""
    wid = r.get("key") or str(r.get("chunk_id", "")).replace("::wiki", "")
    return (M.get("wiki") or {}).get(wid, {})

def _page_cite(r):
    """全文块引用：PDF 用页码；其他格式用章节/段落定位，绝不伪造页码。"""
    if _is_wiki(r):
        wm = _wiki_meta(r)
        n = len(wm.get("sources", []))
        gen = (wm.get("generated_at", "") or "")[:10]
        s = f"本地综合《{r.get('title', '')}》"
        if n:
            s += f" · 基于 {n} 篇"
        if gen:
            s += f" · 生成于 {gen}"
        return s + "（来自既有综合，可能已过时）"
    paper = (M.get("papers") or {}).get(r.get("key"), {})
    # 题录展示优先使用 papers.jsonl 的当前值。这样补充 creator 角色后只需轻量增量更新，
    # 不必为了替换 LanceDB 旧行里的展示字段而重嵌入全文。
    meta = dict(r)
    meta.update(paper)
    meta["page"] = r.get("page")
    meta["heading"] = r.get("heading", "")
    meta["has_pdf"] = r.get("has_pdf", paper.get("has_pdf", False))
    try:
        import cite_format as CF
        return CF.compact(meta).strip("[]")
    except Exception:
        pass
    parts = []
    if meta.get("author"):
        parts.append(meta["author"].split(";")[0].strip()
                     + ("等" if ";" in meta["author"] else ""))
    if meta.get("year"):
        parts.append(f"({meta['year']})")
    s = " ".join(parts) + f"《{meta.get('title','')}》"
    if meta.get("journal"):
        s += f"，{meta['journal']}"
    fmt = paper.get("fulltext_format") or ("pdf" if r.get("has_pdf") else "")
    if fmt and fmt != "pdf":
        locator = DF.locator_label(fmt, r.get("page"), r.get("heading"))
        if locator:
            s += f"，{locator}"
        return s.strip()
    # PDF 全文块优先用期刊印刷页码，退回 PDF 顺序页/整篇范围。
    pg = ""
    if r.get("page") is not None and r.get("key"):
        try:
            import page_map as PM
            pg = PM.printed(r["key"], r.get("page")).get("display") or ""
        except Exception:
            pg = ""
    if not pg:
        pg = r.get("official_pages") or (str(r.get("page")) if r.get("page") is not None else "")
    if pg: s += f"，第{pg}页"
    return s.strip()

def search_full(query, topk, sort, keys=None, max_per_key=None, include_wiki=True, trace=None):
    """trace：传入一个 dict 就把各阶段候选数与排名变动填进去（⛔ 竞赛版的检索管线可视化用）。

    为什么做成可选参数、而不是另写一个 debug 版：检索管线只能有**一份**实现。
    复制一份出来画图，两边迟早漂移，画出来的就不是真实发生的事了。
    默认 None 时不做任何额外工作，对正常检索零开销。
    """
    # BF6：白名单场景源头召回放大到 150（见 config.FILTER_SRC_TOPK）——限定分类后
    # 50 条粗召回被过滤剩不下几条，池子先天不足；常规检索维持 50 不拖慢。
    key_set = None
    if keys is not None:
        key_set = {str(x) for x in keys if x}
        if not key_set:
            if trace is not None:
                trace.update({"dense": 0, "bm25": 0, "fused": 0, "pool_limit": 0, "cand": 0, "fused_rank": {}})
            return []
    src_k = C.FILTER_SRC_TOPK if key_set is not None else 0
    per_key_limit = max(1, int(max_per_key or C.MAX_PER_KEY))

    def _call_dense():
        if key_set is None:
            return dense_search(query, C.DENSE_TOPK)
        base_pk = getattr(C, "DENSE_PER_KEY", 0)
        d_pk = max(base_pk, per_key_limit, 4 if len(key_set) <= 10 else 0) if base_pk > 0 else 0
        try:
            return dense_search(query, src_k, per_key=d_pk, keys=key_set)
        except TypeError:
            return dense_search(query, src_k)

    def _call_bm25():
        if key_set is None:
            return bm25_search(query, C.BM25_TOPK)
        base_pk = getattr(C, "BM25_PER_KEY", 0)
        b_pk = max(base_pk, per_key_limit, 4 if len(key_set) <= 10 else 0) if base_pk > 0 else 0
        try:
            return bm25_search(query, src_k, per_key=b_pk, keys=key_set)
        except TypeError:
            return bm25_search(query, src_k)

    # 并行执行 dense 与 bm25 召回；wait 确保两条工作线程全部退出后再读结果/抛异常，
    # 避免异常提前返回后后台线程继续访问已被释放的 M。
    pool_exec = _get_search_pool()
    f_dense = pool_exec.submit(_call_dense)
    f_bm25 = pool_exec.submit(_call_bm25)
    _futures_wait((f_dense, f_bm25))
    di = f_dense.result()
    bi = f_bm25.result()
    # 重排池与最终 topk 解耦：重排(cross-encoder)是最贵的一步，topk 调大(无限滚动)时不让候选爆炸。
    # 无 keys：dense/bm25 各取 50 → RRF 去重后约 ~100，池上限 64 足够；避免 topk=40 时重排几百条拖到十几秒。
    # 有 keys（BF6）：候选已按白名单过滤过、rerank 每条都花在有效候选上，池放宽到 128 提召回。
    pool = (min(max(100, topk * 4), 128) if key_set is not None
            else min(max(50, topk * 2), 64))
    # BF6：F11 的白名单过滤必须在截池**之前**——先截 64 再过滤，限定的小分类可能一条都不剩；
    # 对 RRF 全量融合结果先过滤再截池，keys=None 时行为与旧版一致。
    fused = rrf(di, bi)
    records = fetch_records(fused)
    # include_wiki=False 必须在这里过滤，理由与上面的 keys 同源：① 截池之后再滤，结果会凭空少于
    # topk（被丢掉的 wiki 行已经占掉名额）；② rerank 是最贵的一步，不该花在注定要丢的行上。
    # 判据用 _is_wiki（row_type / ::wiki 后缀）而非 key 白名单——source_scope 排除 wiki 靠的是
    # 「页 id 恰好不在 papers.jsonl 里」这个巧合，keys=None 时那条路根本不跑。
    cand = [cid for cid in fused
            if cid in records
            and (key_set is None or str(records[cid].get("key") or "") in key_set)
            and (include_wiki or not _is_wiki(records[cid]))][:pool]
    if trace is not None:
        trace.update({"dense": len(di), "bm25": len(bi), "fused": len(fused),
                      "pool_limit": pool, "cand": len(cand),
                      "fused_rank": {cid: i + 1 for i, cid in enumerate(fused)}})
    if not cand:
        return []
    scores = M["rerank"].scores(query, [records[cid].get("text") or "" for cid in cand])
    ranked = sorted(zip(cand, scores), key=lambda x: -x[1])
    if trace is not None:
        # 重排后的名次与分数：与 fused_rank 一比，就能看出「重排把谁提上来、把谁压下去」。
        trace["rerank_rank"] = {cid: i + 1 for i, (cid, _) in enumerate(ranked)}
        trace["rerank_score"] = {cid: round(float(sc), 4) for cid, sc in ranked}
    # 发现型检索默认每篇最多 C.MAX_PER_KEY 段；不拿同一篇的溢出段硬凑 topk。
    # 只有定向多段取证场景才会传入更高的 max_per_key。
    per_key_limit = max(1, int(max_per_key or C.MAX_PER_KEY))
    per_key, picked = {}, []
    meta_idx = {}   # key -> 已入选 meta 行在 picked 中的下标，供随后到达的同篇 chunk 顶替
    for cid, sc in ranked:
        r = records[cid]
        k = r.get("key", cid)
        rtype = r.get("row_type")
        # 若该 key 已有 chunk 行入选，跳过它的 meta 行（避免同篇既出摘要又出正文、前端深索徽章自相矛盾）
        if rtype == "meta" and any(records[c].get("key") == k and records[c].get("row_type") == "chunk"
                                   for c, _ in picked):
            continue
        # meta 先入选、随后到了同篇更具体的 chunk：用 chunk 顶替那条 meta（名额不变，不新造共存）
        if rtype == "chunk" and k in meta_idx:
            picked[meta_idx.pop(k)] = (cid, sc)
            continue
        if per_key.get(k, 0) >= per_key_limit:
            continue
        per_key[k] = per_key.get(k, 0) + 1
        picked.append((cid, sc))
        if rtype == "meta":
            meta_idx[k] = len(picked) - 1
        if len(picked) >= topk:
            break
    top = [(records[cid], float(sc), _tier_of(records[cid]), _weight_res(records[cid]))
           for cid, sc in picked]
    _apply_sort(top, sort)
    out = []
    for r, sc, tier, wr in top:
        cid = r.get("chunk_id", "")
        deep = (r.get("row_type") != "meta")
        paper = (M.get("papers") or {}).get(r.get("key", ""), {})
        fmt = paper.get("fulltext_format") or ("pdf" if r.get("has_pdf") else "")
        current = lambda field, default="": (
            paper[field] if field in paper else r.get(field, default)
        )
        d = {
            "chunk_id": cid, "score": round(sc, 4),
            "journal_tier": tier, "tier_rank": JT.rank_of(tier),
            "title": current("title"), "author": current("author"),
            "authors": current("authors", current("author")),
            "editors": current("editors"), "translators": current("translators"),
            "creators": current("creators", []),
            "year": current("year"), "journal": current("journal"),
            "doi": current("doi"), "page": r.get("page"), "key": r.get("key", ""),
            "official_pages": current("official_pages"),
            "row_type": r.get("row_type", "chunk"),
            "depth": "full" if deep else "abstract",
            "has_pdf": r.get("has_pdf", True),
            "has_fulltext": bool(paper.get("has_fulltext", r.get("has_pdf", True))),
            "fulltext_format": fmt,
            "locator": DF.locator_label(fmt, r.get("page"), r.get("heading")) if deep else "",
            "heading": r.get("heading", ""),
            # EN-L2/L5：itemtype 供引注模板分派（statute/report），statute_status 是
            # 法条时效徽标（契约11：""｜"已修订"｜"已废止"；按 papers.jsonl 现算，不动表 schema）
            "itemtype": current("itemtype"),
            "statute_status": _statute_status_of(r.get("key", "")),
            "text": r.get("text", ""), "context": r.get("parent_text", ""),
            "citation": _page_cite(r),
        }
        if _is_wiki(r):
            wm = _wiki_meta(r)
            d["row_type"] = "wiki"
            d["is_wiki"] = True
            d["depth"] = "synthesis"           # 综合页非 PDF 全文块
            d["has_pdf"] = False
            d["has_fulltext"] = False
            d["fulltext_format"] = ""
            d["generated_at"] = wm.get("generated_at", "")
            d["generated_by"] = wm.get("generated_by", "")
            d["stale"] = bool(wm.get("stale"))
            d["by_agent"] = bool(wm.get("by_agent"))     # 🤖 agent 写回（供前端标记/剔除）
            d["verified_at"] = wm.get("verified_at", "") or ""   # 人工核验章：供 agent 侧文本标"未核实"、供降权豁免
            d["wiki_sources"] = wm.get("sources", [])
        else:
            d["is_wiki"] = False
        _attach_weight(d, wr)
        out.append(d)
    return out

# ═══ C4/F6：向量「找相似」——用文档代表向量取近邻 ═══════════════════
def _l2_normalize(vec):
    import numpy as np
    if vec is None:
        return None
    arr = np.asarray(vec, dtype=np.float32)
    if arr.ndim != 1 or arr.size == 0 or not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12:
        return None
    return arr / norm


def _mean_normalized_vector(rows):
    import numpy as np
    vecs = []
    for r in rows or ():
        v = _l2_normalize(r.get("vector"))
        if v is not None and (not vecs or v.shape == vecs[0].shape):
            vecs.append(v)
    if not vecs:
        return None
    return _l2_normalize(np.mean(vecs, axis=0))


def _build_doc_vector(key):
    """构造单篇文献的代表向量：汇总最多 64 个 chunk 向量的 L2 归一化均值，
    并按 0.7/0.3 与 meta 向量融合重归一；退化时依次回退至 meta、旧表裸 key 或标题现场编码。"""
    source_cols = ("vector", "title", "row_type")
    schema_names = set(getattr(getattr(M.get("tbl"), "schema", None), "names", None) or [])
    has_row_type = "row_type" in schema_names
    title = ""
    chunk_vec = None
    meta_vec = None

    if has_row_type:
        chunk_rows = _rows_for_key(key, source_cols, row_type="chunk", limit=_NEIGHBORS_MAX_CHUNKS)
        meta_rows = _rows_for_key(key, source_cols, row_type="meta", limit=1)
        if chunk_rows:
            title = chunk_rows[0].get("title", "") or ""
            chunk_vec = _mean_normalized_vector(chunk_rows)
        if meta_rows:
            if not title:
                title = meta_rows[0].get("title", "") or ""
            meta_vec = _mean_normalized_vector(meta_rows)

    qv = None
    if chunk_vec is not None and meta_vec is not None and chunk_vec.shape == meta_vec.shape:
        qv = _l2_normalize(0.7 * chunk_vec + 0.3 * meta_vec)
        if qv is None:
            qv = chunk_vec
    elif chunk_vec is not None:
        qv = chunk_vec
    elif meta_vec is not None:
        qv = meta_vec
    else:
        # 旧表无 row_type 列或存在非标准 row_type 值时裸 key 兜底
        fallback_rows = _rows_for_key(key, ("vector", "title"), limit=_NEIGHBORS_MAX_CHUNKS)
        if fallback_rows:
            if not title:
                title = fallback_rows[0].get("title", "") or ""
            qv = _mean_normalized_vector(fallback_rows)

    if qv is not None:
        return [float(x) for x in qv]

    if not title:
        p = (M.get("papers") or {}).get(key)
        title = (p or {}).get("title", "") if p else ""
    if not title or "embed" not in M:
        return None
    try:
        enc = _l2_normalize(M["embed"].encode([title], max_length=256)[0])
        return [float(x) for x in enc] if enc is not None else None
    except Exception:
        return None


def _neighbors_loaded(key, topk=8):
    """给一篇 key 返回向量近邻（cosine），排除自身、剔除 wiki 行、按 key 聚合去重。
       用全篇多块均值 + meta 融合后的文档代表向量检索近邻（避免仅取第 1 块撞上封面/目录页）。
       返回 list（每条结构与 search_full 输出一致，前端复用 resultCard）；
       light 模式 / 无表 / 取不到向量 / 无标题 → None（上层回 {ok:false}，前端回退抽词法）。"""
    if STATE.get("mode") != "full" or "tbl" not in M:
        return None
    qv = _build_doc_vector(key)
    if qv is None:
        return None
    # 自身的块必须在向量搜索**之前**排除，搜完再滤等于没滤：一篇深索文献动辄
    # 几十上百块，且每一块都和自己最像，近邻榜会被它自己整个占满。
    # 实测（2026-08-29，《附条件不起诉制度实施状况研究》90 行）：取 70 条近邻，
    # 69 条是它自己，滤完只剩 1 条 —— 深索越充分的文献越是返回空，
    # 而那恰恰是最该找近邻的文献。
    where = "key != '%s'" % str(key).replace("'", "''")

    def _run():
        q = (M["tbl"].search(list(qv)).metric("cosine")
             .select(_existing_columns(_RESULT_COLUMNS) + ["_distance"]))
        try:
            q = q.where(where, prefilter=True)
        except TypeError:                              # 旧版 lancedb 无 prefilter 形参
            q = q.where(where)
        return q.limit(max(topk * 5, 40)).to_list()

    try:
        hits = _run()
    except Exception as exc:
        if _is_stale_lance_error(exc) and _try_refresh_tbl_inplace():
            try:
                hits = _run()
            except Exception:
                return None
        else:
            return None
    seen, out = set(), []
    for h in hits:
        k = h.get("key", "")
        if not k or k == key or k in seen or _is_wiki(h):
            continue
        seen.add(k)
        r = h
        sim = round(1.0 - float(h.get("_distance", 0.0)), 4)   # cosine 距离→相似度
        tier = _tier_of(r)
        deep = (r.get("row_type") != "meta")
        paper = (M.get("papers") or {}).get(k, {})
        fmt = paper.get("fulltext_format") or ("pdf" if r.get("has_pdf") else "")
        current = lambda field, default="": (
            paper[field] if field in paper else r.get(field, default)
        )
        d = {
            "chunk_id": h.get("chunk_id"), "score": sim,
            "journal_tier": tier, "tier_rank": JT.rank_of(tier),
            "title": current("title"), "author": current("author"),
            "authors": current("authors", current("author")),
            "editors": current("editors"), "translators": current("translators"),
            "creators": current("creators", []),
            "year": current("year"), "journal": current("journal"),
            "doi": current("doi"), "page": r.get("page"), "key": k,
            "official_pages": current("official_pages"),
            "row_type": r.get("row_type", "chunk"),
            "depth": "full" if deep else "abstract",
            "has_pdf": r.get("has_pdf", True),
            "has_fulltext": bool(paper.get("has_fulltext", r.get("has_pdf", True))),
            "fulltext_format": fmt,
            "locator": DF.locator_label(fmt, r.get("page"), r.get("heading")) if deep else "",
            "heading": r.get("heading", ""),
            # EN-L2/L5：与 search_full 输出保持同构（前端复用 resultCard）
            "itemtype": current("itemtype"),
            "statute_status": _statute_status_of(k),
            "text": r.get("text", ""), "context": r.get("parent_text", ""),
            "citation": _page_cite(r), "is_wiki": False,
        }
        _attach_weight(d, _weight_res(r))
        out.append(d)
        if len(out) >= topk:
            break
    return out


def neighbors(key, topk=8):
    """公开的相似文献入口；与普通检索共用按需加载和活动计数。"""
    if STATE.get("mode") != "full" or "tbl" not in M:
        return None
    _begin_retrieval(load_if_cold=True)
    try:
        return _neighbors_loaded(key, topk)
    finally:
        _end_retrieval()


# ═══ 综合层：wiki 页嵌入入表（组件热态即时；冷态下次检索回灌）══════
_WIKI_EMBED_SEGMENT_CHARS = 1200
_WIKI_EMBED_MAX_SEGMENTS = 24


def _wiki_embedding_segments(title, body):
    """把长综合页按段落切成可安全嵌入的代表片段，并让片段覆盖全文。"""
    title = str(title or "").strip()
    body = str(body or "").strip()
    prefix = title + "\n" if title else ""
    capacity = max(200, _WIKI_EMBED_SEGMENT_CHARS - len(prefix))
    units = []
    for paragraph in re.split(r"\n\s*\n", body):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        first_line = paragraph.split("\n", 1)[0].strip()
        context = first_line if re.match(r"^#{1,6}\s+\S", first_line) and len(first_line) <= 160 else ""
        first_chunk = True
        while len(paragraph) > capacity:
            lead = "" if first_chunk or not context else context + "\n"
            take = max(100, capacity - len(lead))
            cut = paragraph.rfind("\n", 0, take + 1)
            if cut < take // 2:
                cut = take
            units.append((lead + paragraph[:cut]).strip())
            paragraph = paragraph[cut:].strip()
            first_chunk = False
        if paragraph:
            lead = "" if first_chunk or not context else context + "\n"
            units.append((lead + paragraph).strip())

    packed = []
    current = ""
    for unit in units:
        candidate = unit if not current else current + "\n\n" + unit
        if current and len(candidate) > capacity:
            packed.append(prefix + current)
            current = unit
        else:
            current = candidate
    if current:
        packed.append(prefix + current)
    if not packed:
        packed = [prefix.rstrip() or " "]

    if len(packed) > _WIKI_EMBED_MAX_SEGMENTS:
        last = len(packed) - 1
        indices = [
            round(i * last / (_WIKI_EMBED_MAX_SEGMENTS - 1))
            for i in range(_WIKI_EMBED_MAX_SEGMENTS)
        ]
        packed = [packed[i] for i in indices]
    return packed


def _aggregate_wiki_vectors(vectors, segments):
    """按片段文本量加权汇总并重新 L2 归一，得到一页一个稳定向量。"""
    import numpy as np
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[0] != len(segments) or matrix.shape[0] == 0:
        raise ValueError("wiki 嵌入返回形状不正确")
    weights = np.asarray([max(1, len(x)) for x in segments], dtype=np.float32)
    vector = np.average(matrix, axis=0, weights=weights)
    norm = float(np.linalg.norm(vector))
    if not norm:
        raise ValueError("wiki 嵌入返回零向量")
    return (vector / norm).astype(np.float32)


def _fit_row_to_schema(full, vec):
    """按当前表 schema 逐列取值：旧表无 row_type/ingested_at 等列时自动省略，
       表有而 full 无的列填安全默认。复用 embed_index.py:54 的"按现表 schema 决定列"思路，
       保证向文献库那张真实表插 wiki 行时不会 schema 不匹配。"""
    import pyarrow as pa
    row = {}
    for f in M["tbl"].schema:
        name = f.name
        if name in full:
            row[name] = full[name]
        elif pa.types.is_boolean(f.type):
            row[name] = False
        elif pa.types.is_integer(f.type) or pa.types.is_floating(f.type):
            row[name] = None
        elif pa.types.is_list(f.type) or pa.types.is_fixed_size_list(f.type):
            row[name] = vec           # 唯一的向量列
        else:
            row[name] = ""            # string/其它 → 空串（覆盖 not-null 的 journal_tier）
    return row

def _maybe_optimize_wiki_table():
    """仅当表历史版本越过高阈值且已过冷却期时触发压缩清理，避免 wiki 频繁更新触发压缩风暴。

    保留 5 分钟窗口以免影响正在执行中的并发检索；同时设置 5 分钟冷却期，避免近 5 分钟内新生的
    版本无法立即删掉时导致每次写入反复触发全表压缩。
    """
    global _LAST_WIKI_OPTIMIZE_TS
    tbl = M.get("tbl")
    if tbl is None or not hasattr(tbl, "optimize"):
        return False
    now = time.monotonic()
    with _WIKI_OPT_LOCK:
        if _LAST_WIKI_OPTIMIZE_TS and (now - _LAST_WIKI_OPTIMIZE_TS) < _WIKI_OPTIMIZE_COOLDOWN_S:
            return False
        try:
            import embed_index as EI
            vcount = EI._version_count_fast(tbl)
            if vcount >= _WIKI_OPTIMIZE_VERSION_THRESHOLD:
                _LAST_WIKI_OPTIMIZE_TS = now
                EI.optimize_lancedb_table(tbl, cleanup_older_than_minutes=5)
                return True
        except Exception as e:
            log("wiki 写入后向量库自动压缩跳过：", e)
    return False


def _run_tbl_mutation(fn):
    """执行 LanceDB 写操作（delete/add）；若句柄因外部压缩过期则自动刷新重试一次。"""
    try:
        return fn()
    except Exception as exc:
        if _is_stale_lance_error(exc) and _try_refresh_tbl_inplace():
            return fn()
        raise


def _build_wiki_row(page_id, title, body):
    """嵌入单个 wiki 页并返回待写入的规范化表行字典；失败返回 None。"""
    try:
        segments = _wiki_embedding_segments(title, body)
        vectors = M["embed"].encode(segments, max_length=512)
        vec = [float(x) for x in _aggregate_wiki_vectors(vectors, segments)]
    except Exception as e:
        log("wiki 嵌入失败：", e)
        return None
    cid = f"{page_id}::wiki"
    full = {
        "chunk_id": cid, "key": page_id, "page": None, "heading": title,
        "text": body, "parent_text": body, "title": title,
        "author": "", "year": "", "journal": "", "doi": "", "langid": "zh",
        "vector": vec, "journal_tier": "",
        "row_type": "wiki", "itemtype": "wiki", "official_pages": "",
        "has_pdf": False, "ingested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    return cid, _fit_row_to_schema(full, vec)


def _index_wiki_page_loaded(page_id, title, body, meta):
    """把一个 wiki 页嵌入并写进同一张 LanceDB 表（chunk_id="{id}::wiki"），
       并即时登记进 M["wiki"]，使**本进程内立刻可检索**。正文行无需常驻内存，
       下一次 dense/候选查询会直接从 LanceDB 读到。
       仅 full 模式且检索组件热态时调用；冷态由公开包装器推迟到下一次检索回灌。

       已知限制（C5，minor·自愈）：这里只即时进【稠密向量】通道，不更新进程内 BM25 倒排
       （M["bm25"]/M["bm25_ids"] 是建库期从表整体构建的，增量维护要重算 IDF/文档长度，
       在最热的检索路径上动刀风险大）。因此新写回的 wiki 页在【下一次索引重建】前，纯词法/专名/
       法条号查询可能召不回它（answer 页因标题≈原问、稠密通道天然高分不受影响；concept/entity 靠
       生僻专名命中才暴露）。每天的自动更新会重建索引、把 wiki 行纳入 BM25——即自愈，无需手动干预。"""
    M.setdefault("wiki", {})[page_id] = meta   # 无论能否入表，先登记页元数据（供列表/标注/降权）
    if STATE.get("mode") != "full" or "tbl" not in M or "embed" not in M:
        return False
    built = _build_wiki_row(page_id, title, body)
    if built is None:
        return False
    cid, fitted = built
    try:
        existed = cid in existing_chunk_ids([cid])
        if existed:
            from dbutil import sql_quote
            _run_tbl_mutation(lambda: M["tbl"].delete(f"chunk_id = '{sql_quote(cid)}'"))
        _run_tbl_mutation(lambda: M["tbl"].add([fitted]))
        if not existed:
            M["row_count"] = int(M.get("row_count", 0)) + 1
        _maybe_optimize_wiki_table()
        return True
    except Exception as e:
        log("wiki 入表失败：", e); return False


def _index_wiki_pages_batch_loaded(pages):
    """批量把多个 wiki 页合并为单次 delete + 单次 add 写入 LanceDB，抑制版本碎片膨胀。

    pages: iterable of (page_id, title, body, meta) 或含对应键的 dict。
    同批含重复 page_id 时保留最后一条，避免写入重复 chunk_id。返回成功入表页数。
    """
    dedup = {}
    wiki_map = M.setdefault("wiki", {})
    for it in (pages or ()):
        if isinstance(it, dict):
            pid = it.get("page_id") or it.get("id")
            title = it.get("title", "")
            body = it.get("body", "")
            meta = it.get("meta") or {}
        else:
            pid, title, body, meta = it
        if not pid:
            continue
        wiki_map[pid] = meta
        dedup[pid] = (pid, title, body, meta)
    items = list(dedup.values())
    if not items or STATE.get("mode") != "full" or "tbl" not in M or "embed" not in M:
        return 0
    built_rows = []
    cids = []
    for pid, title, body, _meta in items:
        built = _build_wiki_row(pid, title, body)
        if built is None:
            continue
        cid, fitted = built
        cids.append(cid)
        built_rows.append(fitted)
    if not built_rows:
        return 0
    try:
        existing = existing_chunk_ids(cids)
        if existing:
            pred = "chunk_id IN (" + ",".join(_sql_str(x) for x in existing) + ")"
            _run_tbl_mutation(lambda: M["tbl"].delete(pred))
        _run_tbl_mutation(lambda: M["tbl"].add(built_rows))
        added_new = len(built_rows) - len(existing)
        if added_new:
            M["row_count"] = max(0, int(M.get("row_count", 0)) + added_new)
        _maybe_optimize_wiki_table()
        return len(built_rows)
    except Exception as e:
        log("wiki 批量入表失败：", e)
        return 0


def index_wiki_page(page_id, title, body, meta):
    """保存 wiki 元数据；检索组件已驻留时即时嵌入，冷态则留待下一次检索自动回灌。"""
    M.setdefault("wiki", {})[page_id] = meta
    if STATE.get("mode") != "full" or "tbl" not in M:
        return False
    if not _begin_retrieval(load_if_cold=False):
        return False
    try:
        return _index_wiki_page_loaded(page_id, title, body, meta)
    finally:
        _end_retrieval()


def index_wiki_pages_batch(pages):
    """批量保存并写入多个 wiki 页；冷态时仅登记元数据并返回 0（供回灌批量写入使用）。"""
    pages_list = list(pages or ())
    wiki_map = M.setdefault("wiki", {})
    for it in pages_list:
        if isinstance(it, dict):
            pid, meta = it.get("page_id") or it.get("id"), it.get("meta") or {}
        else:
            pid, _t, _b, meta = it
        if pid:
            wiki_map[pid] = meta
    if not pages_list or STATE.get("mode") != "full" or "tbl" not in M:
        return 0
    if not _begin_retrieval(load_if_cold=False):
        return 0
    try:
        return _index_wiki_pages_batch_loaded(pages_list)
    finally:
        _end_retrieval()


def delete_wiki_page(page_id):
    """一键"不保存"的表侧：删该 wiki 页的表行 + 内存登记（幂等）。仅 full 模式有表。
       wiki 行 key==page_id，复用 dbutil.key_predicate 精确幂等删（0 行无副作用）。
       返回该页此前是否存在（用于上层判定 deleted，保证重复删不误报）。

       按 M["tbl"] 而非 STATE["mode"] 判断有无表：_load_wiki_index 的存量清理在
    STATE["mode"] 被置为 "full" **之前**就调本函数，用 mode 判断会静默跳过删表行
    —— 内存清了、表行残留，日志却报成功。"""
    cid = f"{page_id}::wiki"
    row_existed = cid in existing_chunk_ids([cid])
    existed = (page_id in (M.get("wiki") or {})) or row_existed
    (M.get("wiki") or {}).pop(page_id, None)
    if "tbl" not in M:
        return existed
    try:
        from dbutil import key_predicate
        pred = key_predicate([page_id])
        if pred:
            _run_tbl_mutation(lambda: M["tbl"].delete(pred))
            if row_existed:
                M["row_count"] = max(0, int(M.get("row_count", 0)) - 1)
        return existed
    except Exception as e:
        log("wiki 删表行失败：", e); return False

# ═══ 检索：L-only 词法模式 ══════════════════════════════════════
def search_light(query, topk, sort, keys=None):
    toks = _expand_tokens(query, tokenize(query))   # EN-L3：L 档同为 bm25，同义扩展一并生效
    if not toks:
        return []
    meta_ids = M.get("meta_ids") or []
    if not meta_ids:
        return []
    key_set = None
    weight_mask = None
    base_k = min(max(50, topk * 4), len(meta_ids))
    if keys is not None:
        key_set = {str(x) for x in keys if x}
        if not key_set:
            return []
        allowed = [idx for idx, kk in enumerate(meta_ids) if kk in key_set]
        if not allowed:
            return []
        import numpy as np
        weight_mask = np.zeros(len(meta_ids), dtype=np.bool_)
        weight_mask[allowed] = True
        k = min(base_k, len(allowed))
    else:
        k = base_k
    res, scs, used_mask = _bm25_retrieve(
        M["meta_bm25"], toks, k=k, weight_mask=weight_mask, fallback_k=base_k
    )
    items = []
    for i, s in zip(res[0], scs[0]):
        if used_mask and float(s) <= 0.0:
            continue
        kk = meta_ids[int(i)]
        if key_set is not None and kk not in key_set:      # F11：分类白名单过滤
            continue
        p = M["papers"].get(kk)
        if p:
            items.append((p, float(s), p.get("journal_tier", "未知"), _weight_res(p)))
    _apply_sort(items, sort, lex=True)
    out = []
    for p, sc, tier, wr in items[:topk]:
        d = {
            "chunk_id": f"{p['key']}::meta", "score": round(sc, 4),
            "journal_tier": tier, "tier_rank": JT.rank_of(tier),
            "title": p.get("title", ""), "author": p.get("author", ""),
            "authors": p.get("authors", p.get("author", "")),
            "editors": p.get("editors", ""),
            "translators": p.get("translators", ""),
            "creators": p.get("creators", []),
            "year": p.get("year", ""), "journal": p.get("journal", ""),
            "doi": p.get("doi", ""), "page": None, "key": p.get("key", ""),
            "official_pages": p.get("official_pages", ""),
            "row_type": "meta", "depth": "abstract", "has_pdf": p.get("has_pdf", False),
            "has_fulltext": p.get("has_fulltext", False),
            "fulltext_format": p.get("fulltext_format", ""), "locator": "",
            "heading": "",
            # EN-L2/L5：itemtype/时效徽标（light 行直接来自 papers.jsonl，字段现成）
            "itemtype": p.get("itemtype", ""),
            "statute_status": _statute_status_of(p.get("key", "")),
            "text": (p.get("abstract") or p.get("title") or ""),
            "context": p.get("abstract", ""),
            "citation": _page_cite(p),
            "is_wiki": False,
        }
        _attach_weight(d, wr)
        out.append(d)
    return out


# ═══ 纯综述库检索通道（不受论文切块挤占、不施加反综述降权）═══════════════
def _wiki_index_snapshot():
    wm = M.get("wiki")
    if isinstance(wm, dict) and wm:
        return wm
    try:
        import wiki_store as W
        return W.index_map()
    except Exception:
        return {}


def _wiki_where_predicate(wiki_map):
    if "tbl" not in M:
        return None
    schema = getattr(M["tbl"], "schema", None)
    names = set(getattr(schema, "names", None) or [])
    if "row_type" in names:
        return "row_type = 'wiki'"
    ids = [f"{pid}::wiki" for pid in (wiki_map or {}) if pid]
    if ids:
        return "chunk_id IN (" + ",".join(_sql_str(x) for x in ids) + ")"
    return "row_type = 'wiki'" if not names else None


def _is_degraded_wiki(meta):
    gb = str((meta or {}).get("generated_by") or "").strip()
    return gb.startswith("fallback(") or gb in ("no-hits", "no-key")


def _search_wiki_lexical(query, topk, wiki_map, table_rows=None):
    """纯综述库词法召回：仅在综述页内按标题与正文重合度打分，不受论文切块挤占。"""
    toks = _expand_tokens(query, tokenize(query))
    q_set = {t for t in toks if t and len(t.strip()) >= 1}
    q_compact = re.sub(r"\s+", "", query).lower()
    if not q_set and not q_compact:
        return []

    rows_by_pid = {}
    for r in (table_rows or []):
        if not _is_wiki(r):
            continue
        pid = str(r.get("key") or str(r.get("chunk_id", "")).replace("::wiki", "")).strip()
        if pid:
            rows_by_pid[pid] = r

    all_pids = list(dict.fromkeys(list(rows_by_pid.keys()) + list((wiki_map or {}).keys())))
    if not all_pids:
        return []

    scored = []
    for pid in all_pids:
        wm = (wiki_map or {}).get(pid) or {}
        if _is_degraded_wiki(wm):
            continue
        row = rows_by_pid.get(pid) or {}
        title = str(wm.get("title") or row.get("title") or "").strip()
        subject = str(wm.get("subject") or "").strip()
        kind = str(wm.get("kind") or "").strip()
        theme = str(wm.get("theme") or "").strip()
        text = str(row.get("text") or "").strip()
        if not text:
            try:
                import wiki_store as W
                p = W.page_path(pid, kind or "answer")
                if p.exists():
                    raw_md = p.read_text(encoding="utf-8")
                    text = re.sub(r"^---[\s\S]*?\n---\n?", "", raw_md)[:1500]
            except Exception:
                text = ""
        title_str = f"{title} {subject}".strip()
        title_toks = set(tokenize(title_str)) if title_str else set()
        body_toks = set(tokenize(text[:1500])) if text else set()
        if not title_toks and not body_toks:
            continue
        denom = max(1, len(q_set))
        title_cov = len(q_set & title_toks) / denom if q_set else 0.0
        body_cov = len(q_set & body_toks) / denom if q_set else 0.0
        score = 0.65 * title_cov + 0.35 * body_cov
        t_compact = re.sub(r"\s+", "", title).lower()
        if len(q_compact) >= 2 and len(t_compact) >= 2 and (q_compact in t_compact or t_compact in q_compact):
            score = min(1.0, score + 0.25)
        if score <= 0:
            continue
        scored.append({
            "page_id": pid,
            "title": title,
            "kind": kind,
            "score": round(float(score), 4),
            "theme": theme,
            "score_type": "lexical",
            "_text": text[:1500],
        })
    scored.sort(key=lambda x: (-x["score"], x["page_id"]))
    return scored[:topk]


def _search_wiki_only_loaded(query, topk):
    """full 模式纯综述通道：LanceDB 仅查 wiki 行 + 综述内词法补召 + 原始相关性精排（不施加反综述降权）。"""
    wiki_map = _wiki_index_snapshot()
    where = _wiki_where_predicate(wiki_map)
    if not where and not wiki_map:
        return []

    table_rows = []
    if where and "tbl" in M:
        try:
            table_rows = _scan_where(where, ("chunk_id", "key", "title", "text", "row_type"), limit=500)
        except Exception:
            table_rows = []

    cand = {}  # pid -> {page_id, title, kind, theme, text, dense_score, lexical_score}

    def _merge(pid, title="", kind="", theme="", text="", dense_score=None, lexical_score=None):
        wm = wiki_map.get(pid) or {}
        if _is_degraded_wiki(wm):
            return
        ent = cand.get(pid)
        if ent is None:
            ent = {
                "page_id": pid,
                "title": str(wm.get("title") or title or "").strip(),
                "kind": str(wm.get("kind") or kind or "").strip(),
                "theme": str(wm.get("theme") or theme or "").strip(),
                "text": str(text or "").strip(),
                "dense_score": None,
                "lexical_score": None,
            }
            cand[pid] = ent
        else:
            if not ent["title"] and title:
                ent["title"] = str(title).strip()
            if not ent["text"] and text:
                ent["text"] = str(text).strip()
        if dense_score is not None:
            ent["dense_score"] = max(ent["dense_score"], dense_score) if ent["dense_score"] is not None else dense_score
        if lexical_score is not None:
            ent["lexical_score"] = max(ent["lexical_score"], lexical_score) if ent["lexical_score"] is not None else lexical_score

    # 1) 纯 wiki 稠密召回（prefilter 先筛 wiki 行，彻底不受几十万论文切块挤占）
    if where and "tbl" in M and "embed" in M:
        try:
            qv = M["embed"].encode([query], max_length=256)[0]

            def _run_wiki_dense():
                q = (M["tbl"].search(list(qv)).metric("cosine")
                     .select(_existing_columns(("chunk_id", "key", "title", "text", "row_type")) + ["_distance"]))
                try:
                    q = q.where(where, prefilter=True)
                except TypeError:
                    q = q.where(where)
                return q.limit(max(topk * 4, 32)).to_list()

            try:
                dense_hits = _run_wiki_dense()
            except Exception as exc:
                if _is_stale_lance_error(exc) and _try_refresh_tbl_inplace():
                    dense_hits = _run_wiki_dense()
                else:
                    raise
            for h in dense_hits:
                if not _is_wiki(h):
                    continue
                pid = str(h.get("key") or str(h.get("chunk_id", "")).replace("::wiki", "")).strip()
                if not pid:
                    continue
                sim = max(0.0, 1.0 - float(h.get("_distance", 1.0)))
                _merge(pid, title=h.get("title", ""), text=h.get("text", ""), dense_score=sim)
        except Exception as e:
            log("search_wiki_only dense 召回失败（退词法）：", e)

    # 2) 纯 wiki 词法补召（覆盖刚写回尚未进全库 BM25 的页与专名查询）
    lex_hits = _search_wiki_lexical(query, max(topk * 3, 24), wiki_map, table_rows=table_rows)
    for h in lex_hits:
        _merge(h["page_id"], title=h.get("title", ""), kind=h.get("kind", ""),
               theme=h.get("theme", ""), text=h.get("_text", ""), lexical_score=h.get("score"))

    if not cand:
        return []

    # 合池截断：同时有 dense/lexical 的优先，随后按最高单通道分排序
    pool_limit = max(topk * 3, 24)
    pool = sorted(
        cand.values(),
        key=lambda x: (
            -((x["dense_score"] or 0.0) * 0.7 + (x["lexical_score"] or 0.0) * 0.3),
            x["page_id"],
        ),
    )[:pool_limit]

    # 3) 精排：直接用原始相关性分数，绝不调用 _wiki_effective 反综述降权
    if "rerank" in M:
        try:
            texts = [f"{it['title']}\n{it['text'][:1500]}".strip() or it["title"] for it in pool]
            scores = M["rerank"].scores(query, texts)
            try:
                import settings as S
                stype = "rerank_api" if S.is_api() else "rerank_local"
            except Exception:
                stype = "rerank_local"
            ranked = sorted(zip(pool, scores), key=lambda kv: (-float(kv[1]), kv[0]["page_id"]))
            return [{
                "page_id": it["page_id"],
                "title": it["title"],
                "kind": it["kind"],
                "score": round(float(sc), 4),
                "theme": it["theme"],
                "score_type": stype,
            } for it, sc in ranked[:topk]]
        except Exception as e:
            log("search_wiki_only 精排失败（退回召回分）：", e)

    out = []
    for it in pool:
        if it["dense_score"] is not None:
            sc, stype = it["dense_score"], "cosine"
        else:
            sc, stype = float(it["lexical_score"] or 0.0), "lexical"
        out.append({
            "page_id": it["page_id"],
            "title": it["title"],
            "kind": it["kind"],
            "score": round(float(sc), 4),
            "theme": it["theme"],
            "score_type": stype,
        })
    out.sort(key=lambda x: (-x["score"], x["page_id"]))
    return out[:topk]


def search_wiki_only(query, topk=8):
    """纯综述库检索：仅召回 wiki 行，不受论文切块挤占、不施加反综述降权。空库安全返回 []。"""
    query = str(query or "").strip()
    if not query:
        return []
    topk = max(1, int(topk or 8))
    if STATE.get("mode") == "full" and STATE.get("ready") and "tbl" in M:
        _begin_retrieval(load_if_cold=True)
        try:
            return _search_wiki_only_loaded(query, topk)
        finally:
            _end_retrieval()
    wiki_map = _wiki_index_snapshot()
    if not wiki_map:
        return []
    rows = _search_wiki_lexical(query, topk, wiki_map)
    return [{
        "page_id": r["page_id"],
        "title": r["title"],
        "kind": r["kind"],
        "score": r["score"],
        "theme": r["theme"],
        "score_type": r["score_type"],
    } for r in rows]

def _wiki_effective(score, obj):
    """wiki 行的**有效排序分**（full 模式 obj 为候选行 dict）。

    - 新鲜综合页：减一个小常数，只在同分时让位于原始文献（provenance 居中）。
    - 过时(stale)综合页：**乘性**重罚。必须是乘法：reranker 分尺度 0~10+，而 answer 页的标题
      就是用户原问题，reranker 拿 query 对 query 打分，分数天然虚高（实测 7.99，同题最相关的
      真论文才 4.34）。减 0.5 拉不动它——被新文献推翻的旧综合会继续霸占第一，
      agent 下次又把它当事实引用。这是幻觉复利的引擎，只有乘法能真正把它压到真论文之下。

    light 模式 obj 也是题录 dict，但不会满足 _is_wiki，故原分返回。"""
    r = obj if isinstance(obj, dict) else None
    if not r or not _is_wiki(r):
        return score
    wm = _wiki_meta(r)
    if wm.get("stale"):
        # BF5：乘法只在正分域是"降权"——reranker 分可为负（不相关时 -5 上下），
        # 负分 ×0.3 反而离 0 更近 = 反向提权（config.py:135-142 只量了正分尺度，漏了负分域）。
        # 负分改除以 factor：更负 = 更靠后，正负两域都是货真价实的重罚。
        # stale 最重、独占一档。
        return score * C.WIKI_STALE_FACTOR if score > 0 else score / C.WIKI_STALE_FACTOR
    # 可信度分层：answer 折减 与 未核验折减 可叠乘。
    # - answer 页：标题≈原查询、reranker 分虚高 3 分+，乘 WIKI_ANSWER_FACTOR 压回真论文之下。
    # - agent 写回且未经人工核验(by_agent 且 verified_at 空)：乘 WIKI_UNVERIFIED_FACTOR，
    #   把"自己上次没核过的草稿"压到人工页/真论文之后；人工核验过的页(verified_at 有值)豁免此刀。
    mult = 1.0
    if wm.get("kind") == "answer":
        mult *= C.WIKI_ANSWER_FACTOR
    if wm.get("by_agent") and not wm.get("verified_at"):
        mult *= getattr(C, "WIKI_UNVERIFIED_FACTOR", 0.6)
    if mult >= 1.0:
        # 新鲜、非 answer、且人工写/已核验的页：只减一个小常数，同分让位于原始文献。
        return score - C.WIKI_BASE_PENALTY
    # 乘法折减；负分域同 stale 用除法，避免"负分×factor 反而提权"的老坑。
    return score * mult if score > 0 else score / mult

def _statute_eff(score, obj):
    """EN-L5：已废止法条的排序降权（已修订不降权、只出徽标）。
       写法沿用 BF5 的负分安全式：正分乘 factor、负分**除** factor——reranker 分可为负，
       负分×0.5 反而更靠近 0 = 反向提权（wiki 降权踩过的同一个坑，别再踩）。
       obj：full/light 模式都直接传候选行 dict，不依赖全表内存字典。"""
    key = ""
    if isinstance(obj, dict):
        key = obj.get("key", "")
    if key and _statute_status_of(key) == "已废止":
        f = getattr(C, "STATUTE_REPEALED_FACTOR", 0.5)
        return score * f if score > 0 else score / f
    return score

def _effective(score, obj):
    """排序用的有效分 = wiki 降权（BF5）∘ 已废止法条降权（EN-L5），两者独立叠加。"""
    return _statute_eff(_wiki_effective(score, obj), obj)

def _blend_bonus(x, lex):
    """blend 排序加成：优先用 journal_weight∈[0,1]（连续、按学科），回退旧离散 TIER_BONUS。
       x = (obj, score, tier[, weight_res])。wiki 降权不在这里，见 _wiki_effective。"""
    scale = 3 if lex else 1
    wr = x[3] if len(x) > 3 else None
    if wr and wr.get("weight") is not None:
        # API reranker 是 0~1，本地 ONNX 是原始 logit；两种尺度共用 0.50 会让 API 来源档次
        # 压过正文相关性。API 的 0.30 由 25+13 条真实查询校准/盲测，本地保留旧值。
        try:
            import settings as S
            bonus_scale = (getattr(C, "WEIGHT_BONUS_SCALE_API", 0.30) if S.is_api()
                           else getattr(C, "WEIGHT_BONUS_SCALE_LOCAL", C.WEIGHT_BONUS_SCALE))
        except Exception:
            bonus_scale = C.WEIGHT_BONUS_SCALE
        b = wr["weight"] * bonus_scale * scale
    else:
        b = C.TIER_BONUS.get(x[2], 0.0) * scale
    return b

def _apply_sort(items, sort, lex=False):
    """items: list of (obj, score, tier[, weight_res])。lex=True 时词法分尺度不同，加成放大。

    wiki 降权在**三种排序下都必须生效**：sort 是 MCP search_localkb 开放给 agent 的参数，
    若只有 blend 降权，agent 传 sort=relevance 即可让自己写回的未核验综合页与真论文平起平坐
    （幻觉复利的直通车）。light 模式 obj 是题录 dict，_wiki_effective 原样返回，不受影响。
    EN-L5：已废止法条降权同理走 _effective，三种排序统一生效。"""
    if sort == "relevance":
        items.sort(key=lambda x: -_effective(x[1], x[0]))
    elif sort == "tier":
        # 手动改档/法源规则的结果带 rank（0~5，与旧离散 rank 同尺度）——tier 排序也要跟着走；
        # 期刊分级引擎结果不带 rank，维持旧离散档主键（行为不变）。
        def _rk(x):
            wr = x[3] if len(x) > 3 else None
            if wr and wr.get("rank") is not None:
                return wr["rank"]
            return JT.rank_of(x[2])
        items.sort(key=lambda x: (_rk(x), -_effective(x[1], x[0])))
    else:  # blend
        items.sort(key=lambda x: -(_effective(x[1], x[0]) + _blend_bonus(x, lex)))

# ═══ 统一入口 ════════════════════════════════════════════════════
def _search_loaded(query, topk, sort=None, min_weight=0.0, keys=None, max_per_key=None,
                   include_wiki=True, trace=None):
    sort = sort if sort in ("relevance", "tier", "blend") else C.DEFAULT_SORT
    topk = max(1, int(topk))
    try:
        min_weight = float(min_weight or 0.0)
    except Exception:
        min_weight = 0.0
    # 有权重下限时多取些候选再过滤，尽量凑够 topk；无权重/待确认的条目保留、不误杀。
    # C6：基础档也多取一小截缓冲——被降权的 wiki 行（stale/未核验/answer）此前在 picked 阶段按【原始分】
    #     占掉一个 topk 名额，_apply_sort 只把它排到末尾却踢不出去，等于挤掉一篇真论文。多取缓冲后，
    #     _apply_sort 把降权行沉底、最后 out[:topk] 时它才真正让位给真论文。无降权行时结果不变。
    fetch = (topk + 12) if min_weight <= 0 else min(topk * 5, 200)
    # F11：限定分类时候选易被 topk 截断后所剩无几 → 放大 fetch，尽量凑够 topk。
    if keys is not None:
        fetch = max(fetch, min(topk * 10, 300))
    if STATE.get("mode") == "light":
        # light 模式只遍历 papers.jsonl 派生的 meta_ids，天然不含 wiki 行——include_wiki 在这里
        # 是死参数，不传。⚠ 反过来说：在 light 模式下测 include_wiki=false「有效」是假验证。
        out = search_light(query, fetch, sort, keys=keys)
    else:
        out = search_full(query, fetch, sort, keys=keys, max_per_key=max_per_key,
                          include_wiki=include_wiki, trace=trace)
    if min_weight > 0:
        out = [d for d in out
               if d.get("journal_weight") is None or d.get("journal_weight", 0) >= min_weight]
    return out[:topk]


def search(query, topk, sort=None, min_weight=0.0, keys=None, max_per_key=None,
           include_wiki=True, trace=None):
    """统一公开入口。

    默认每篇最多返回 C.MAX_PER_KEY 段，保证发现型检索的文献覆盖面；定向核验可显式提高
    ``max_per_key``，在已经选中的文献内寻找更多相互印证的段落。

    ``include_wiki=False`` 把综合层(wiki)页挡在结果之外，供「只从原始文献出发」的起草类
    检索使用。⚠ 新参数一律**追加在参数表末尾且只用关键字传**：本函数有 5 个调用方
    （server 的 /search 与 /chat、wiki_store ×2、research_assistant），
    位置参数与关键字混用，插在中间会静默错位。
    """
    _begin_retrieval(load_if_cold=True)
    try:
        return _search_loaded(query, topk, sort, min_weight, keys, max_per_key,
                              include_wiki=include_wiki, trace=trace)
    finally:
        _end_retrieval()

# ═══ standalone（备用）═══════════════════════════════════════════
app = FastAPI()

class Q(BaseModel):
    query: str
    topk: int = C.RERANK_TOPK
    sort: Optional[str] = None

@app.get("/health")
def health():
    n = int(M.get("row_count", 0)) if STATE.get("mode") == "full" else len(M.get("papers", {}))
    return {"ready": STATE["ready"], "mode": STATE.get("mode"), "n": n,
            "idle_s": round(time.time() - STATE["last_active"])}

@app.post("/search")
def do_search(q: Q):
    STATE["last_active"] = time.time()
    t0 = time.time()
    res = search(q.query, q.topk, q.sort)
    eff = q.sort if q.sort in ("relevance", "tier", "blend") else C.DEFAULT_SORT
    return {"query": q.query, "sort": eff, "took_ms": round((time.time()-t0)*1000), "results": res}

@app.post("/shutdown")
def shutdown():
    threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
    return {"ok": True}

if __name__ == "__main__":
    load_all()
    uvicorn.run(app, host=C.DAEMON_HOST, port=C.DAEMON_PORT, log_level="warning")
