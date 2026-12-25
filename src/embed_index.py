# -*- coding: utf-8 -*-
"""
步骤3：bge-m3 稠密向量 -> LanceDB；jieba 分词 -> bm25s 词法索引。
- 断点续跑：已嵌入的 key 记录在 data/state/embedded_keys.txt，重跑只补新增（支持库更新后的增量入库）。
- bm25 索引每次基于全表重建（很快）。
用法: python 03_embed_index.py [--limit N] [--batch 32]
"""
import os, sys, json, argparse, time, datetime, shutil
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C          # 先导入以设置 HF_HOME
import atomic_io
import deep_extract_status as DES
import numpy as np
import lancedb
from textutil import tokenize
import journal_tiers as JT
from dbutil import key_predicate

KEYS_FILE = C.STATE / "embedded_keys.txt"
NO_TEXT_FILE = C.STATE / "deep_no_text.txt"   # C1/A2: 扫描件/无可抽文本的 stem（需 OCR，非真深索）

SCALAR_INDEX_COLUMNS = ("chunk_id", "key")
LANCEDB_BLOAT_VERSIONS = 200
LANCEDB_BLOAT_VERSIONS_MB = 200.0
LANCEDB_BLOAT_FRAGMENTS = 200
LANCEDB_AUTO_OPTIMIZE_VERSIONS = 50
EMBED_FLUSH_PAPERS = 25
EMBED_FLUSH_ROWS = 500


def _db_has_table(db, table_name):
    """兼容 lancedb 0.34+ list_tables() 与旧版/测试替身 table_names()。"""
    if hasattr(db, "list_tables"):
        try:
            resp = db.list_tables()
            names = getattr(resp, "tables", resp)
            if names is not None:
                return table_name in list(names)
        except Exception:
            pass
    return table_name in db.table_names()


def _scan_dir_stats(path):
    """只读统计目录下所有文件的总字节数与文件数（使用 os.scandir，适合数万文件）。"""
    total_bytes = 0
    total_files = 0
    if not path or not os.path.isdir(path):
        return 0, 0
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total_files += 1
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total_bytes, total_files


def _scan_versions_stats(versions_dir):
    """只读统计 _versions 目录的总字节数、文件数与 .manifest 版本数。"""
    total_bytes = 0
    total_files = 0
    manifest_count = 0
    if not versions_dir or not os.path.isdir(versions_dir):
        return 0, 0, 0
    try:
        with os.scandir(versions_dir) as it:
            for entry in it:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total_files += 1
                        total_bytes += entry.stat(follow_symlinks=False).st_size
                        if entry.name.endswith(".manifest"):
                            manifest_count += 1
                except OSError:
                    pass
    except OSError:
        pass
    return total_bytes, total_files, manifest_count


def _table_uri_and_name(tbl):
    """尽可能从 LanceTable 句柄解析自身所在库目录与表名（测试替身缺失属性时返回 None）。"""
    uri = getattr(getattr(tbl, "_conn", None), "uri", None) if tbl is not None else None
    tname = getattr(tbl, "name", None) if tbl is not None else None
    return (str(uri) if uri else None), (str(tname) if tname else None)


def _version_count_fast(tbl, db_dir=None, table_name=None):
    """优先用 _versions/*.manifest 计数避免反序列化上万个清单；失败则回退 list_versions()。"""
    if db_dir is None and tbl is not None:
        uri, inferred_name = _table_uri_and_name(tbl)
        if uri:
            db_dir = uri
        if not table_name and inferred_name:
            table_name = inferred_name
    if db_dir is not None:
        vdir = Path(db_dir) / f"{table_name or C.TABLE_NAME}.lance" / "_versions"
        if vdir.is_dir():
            _, _, mcnt = _scan_versions_stats(vdir)
            if mcnt > 0:
                return mcnt
    if tbl is not None and hasattr(tbl, "list_versions"):
        try:
            return len(tbl.list_versions())
        except Exception:
            pass
    return 0


def _classify_indices(tbl):
    """只读读取表上的索引清单，拆分为标量索引与向量索引。"""
    index_names = []
    scalar_indexes = []
    vector_indexes = []
    scalar_columns = set()
    if tbl is None or not hasattr(tbl, "list_indices"):
        return index_names, scalar_indexes, vector_indexes, scalar_columns
    try:
        raw_indices = list(tbl.list_indices())
    except Exception:
        return index_names, scalar_indexes, vector_indexes, scalar_columns
    for idx in raw_indices:
        name = str(getattr(idx, "name", "") or "")
        itype = str(getattr(idx, "index_type", "") or "")
        cols = [str(c) for c in (getattr(idx, "columns", None) or [])]
        if name:
            index_names.append(name)
        itype_up = itype.upper()
        is_vec = any(tag in itype_up for tag in ("IVF", "HNSW")) or cols == ["vector"]
        if is_vec:
            vector_indexes.append(name or ",".join(cols))
        else:
            scalar_indexes.append(name or ",".join(cols))
            scalar_columns.update(cols)
    return index_names, scalar_indexes, vector_indexes, scalar_columns


def ensure_scalar_indexes(tbl, columns=SCALAR_INDEX_COLUMNS, *, force=False):
    """幂等确保 LanceDB 表在 chunk_id 与 key 列上存在 BTREE 标量索引。

    空表或旧版 lancedb 缺失接口时安全降级、只记录不阻断主流程。
    """
    result = {"created": [], "existing": [], "skipped": [], "errors": []}
    if tbl is None:
        result["skipped"].append("no_table")
        return result
    try:
        if tbl.count_rows() <= 0:
            result["skipped"].append("empty_table")
            return result
    except Exception as e:
        result["errors"].append(f"count_rows: {e}")
        return result

    schema_names = set(getattr(getattr(tbl, "schema", None), "names", None) or [])
    _, _, _, existing_cols = _classify_indices(tbl)

    for col in columns:
        if schema_names and col not in schema_names:
            result["skipped"].append(col)
            continue
        if col in existing_cols and not force:
            result["existing"].append(col)
            continue
        try:
            try:
                from lancedb.index import BTree
                tbl.create_index(col, config=BTree(), replace=True)
            except (ImportError, TypeError, AttributeError):
                if hasattr(tbl, "create_scalar_index"):
                    tbl.create_scalar_index(col, replace=True)
                else:
                    raise
            result["created"].append(col)
        except Exception as e:
            result["errors"].append(f"{col}: {e}")
            print(f"[embed] 创建标量索引 {col} 失败（已跳过）：{e}", file=sys.stderr, flush=True)
    return result


def optimize_lancedb_table(tbl, *, cleanup_older_than_minutes=0):
    """压缩 LanceDB 碎片、清理历史版本清单并确保关键标量索引存在。"""
    if tbl is None:
        return {"ok": False, "skipped": True, "reason": "no_table"}
    t0 = time.perf_counter()
    # 若调用方持有的是旧版本表句柄（例如长驻检索进程在外部写入后调用压缩），
    # 必须先切到最新版本，否则 LanceDB 的 optimize() 不会清理新产生的历史版本。
    if hasattr(tbl, "checkout_latest"):
        try:
            tbl.checkout_latest()
        except Exception:
            pass
    cleanup_td = datetime.timedelta(minutes=max(0.0, float(cleanup_older_than_minutes)))

    def _safe_stats():
        try:
            st = tbl.stats()
            fstats = st.get("fragment_stats") or {}
            return int(st.get("num_rows", 0)), int(fstats.get("num_fragments", 0))
        except Exception:
            try:
                return int(tbl.count_rows()), 0
            except Exception:
                return 0, 0

    rows_before, frags_before = _safe_stats()
    versions_before = _version_count_fast(tbl)

    def _run_optimize():
        if not hasattr(tbl, "optimize"):
            return
        try:
            tbl.optimize(cleanup_older_than=cleanup_td)
        except TypeError:
            tbl.optimize()

    _run_optimize()
    idx_res = ensure_scalar_indexes(tbl)
    # 首次补建标量索引会新增版本清单，再清理一次旧版本保持目录洁净。
    if idx_res.get("created"):
        _run_optimize()

    rows_after, frags_after = _safe_stats()
    versions_after = _version_count_fast(tbl)
    index_names, scalar_indexes, vector_indexes, _ = _classify_indices(tbl)
    return {
        "ok": True,
        "skipped": False,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "rows_before": rows_before,
        "rows_after": rows_after,
        "fragments_before": frags_before,
        "fragments_after": frags_after,
        "versions_before": versions_before,
        "versions_after": versions_after,
        "indexes_created": list(idx_res.get("created") or []),
        "indexes_existing": list(idx_res.get("existing") or []),
        "index_errors": list(idx_res.get("errors") or []),
        "index_names": index_names,
        "scalar_indexes": scalar_indexes,
        "vector_indexes": vector_indexes,
    }


def inspect_lancedb_health(db_dir=None, table_name=None):
    """严格只读盘点 LanceDB 体积、版本清单、碎片数与标量索引状态，绝不修改任何文件。"""
    root = Path(db_dir) if db_dir is not None else C.LANCEDB_DIR
    tname = table_name or C.TABLE_NAME
    empty = {
        "path": str(root),
        "table_name": tname,
        "exists": False,
        "table_exists": False,
        "row_count": 0,
        "total_bytes": 0,
        "total_mb": 0.0,
        "total_files": 0,
        "versions_bytes": 0,
        "versions_mb": 0.0,
        "versions_file_count": 0,
        "version_count": 0,
        "transactions_file_count": 0,
        "data_bytes": 0,
        "data_mb": 0.0,
        "data_file_count": 0,
        "active_fragment_count": 0,
        "index_names": [],
        "scalar_indexes": [],
        "vector_indexes": [],
        "missing_scalar_indexes": [],
        "needs_optimize": False,
        "reasons": [],
    }
    if not root.is_dir():
        return empty

    total_bytes, total_files = _scan_dir_stats(root)
    lance_dir = root / f"{tname}.lance"
    versions_bytes, versions_files, manifest_count = _scan_versions_stats(lance_dir / "_versions")
    _, tx_files = _scan_dir_stats(lance_dir / "_transactions")
    data_bytes, data_files = _scan_dir_stats(lance_dir / "data")

    out = dict(empty)
    out.update({
        "exists": True,
        "table_exists": lance_dir.is_dir(),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "total_files": total_files,
        "versions_bytes": versions_bytes,
        "versions_mb": round(versions_bytes / (1024 * 1024), 2),
        "versions_file_count": versions_files,
        "version_count": manifest_count,
        "transactions_file_count": tx_files,
        "data_bytes": data_bytes,
        "data_mb": round(data_bytes / (1024 * 1024), 2),
        "data_file_count": data_files,
    })
    if not lance_dir.is_dir():
        return out

    row_count = 0
    active_frags = 0
    index_names = []
    scalar_indexes = []
    vector_indexes = []
    scalar_cols = set()
    schema_names = set()
    try:
        db = lancedb.connect(str(root))
        if _db_has_table(db, tname):
            tbl = db.open_table(tname)
            schema_names = set(getattr(getattr(tbl, "schema", None), "names", None) or [])
            try:
                st = tbl.stats()
                row_count = int(st.get("num_rows", 0))
                active_frags = int((st.get("fragment_stats") or {}).get("num_fragments", 0))
            except Exception:
                row_count = int(tbl.count_rows())
            if out["version_count"] == 0:
                out["version_count"] = _version_count_fast(tbl)
            index_names, scalar_indexes, vector_indexes, scalar_cols = _classify_indices(tbl)
    except Exception as e:
        out["inspect_error"] = str(e)

    missing_scalar = [
        col for col in SCALAR_INDEX_COLUMNS
        if row_count > 0 and (not schema_names or col in schema_names) and col not in scalar_cols
    ]

    reasons = []
    if out["version_count"] > LANCEDB_BLOAT_VERSIONS or out["versions_mb"] > LANCEDB_BLOAT_VERSIONS_MB:
        reasons.append(f"历史版本清单过多（{out['version_count']} 个，占用 {out['versions_mb']} MB）")
    if data_files > LANCEDB_BLOAT_FRAGMENTS or active_frags > LANCEDB_BLOAT_FRAGMENTS:
        reasons.append(f"数据碎片文件过多（磁盘 {data_files} 个，活跃分片 {active_frags} 个）")
    if missing_scalar:
        reasons.append(f"缺少关键标量索引（{'、'.join(missing_scalar)}）")

    out.update({
        "row_count": row_count,
        "active_fragment_count": active_frags,
        "index_names": index_names,
        "scalar_indexes": scalar_indexes,
        "vector_indexes": vector_indexes,
        "missing_scalar_indexes": missing_scalar,
        "needs_optimize": bool(reasons),
        "reasons": reasons,
    })
    return out


def save_bm25_atomic(retriever_obj, ids, bm25_dir=None):
    """将新建的 bm25s 索引与 bm25_ids.json 先完整落盘到唯一临时目录，再原子替换目标目录。"""
    target_dir = Path(bm25_dir) if bm25_dir is not None else C.BM25_DIR
    tmp_dir = atomic_io.unique_temp_path(target_dir, tag="tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        retriever_obj.save(str(tmp_dir))
        atomic_io.atomic_write_json(tmp_dir / "bm25_ids.json", ids, ensure_ascii=False, indent=None)
        atomic_io.atomic_replace_dir(tmp_dir, target_dir)
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)

def load_summaries():
    """M2 文档摘要前缀。异常摘要不参与嵌入，退化为纯正文。"""
    try:
        import sac
        return sac.load_valid()
    except Exception as e:
        import sys
        print(f"[embed] 警告：检索摘要读取/校验失败，本轮按纯文本嵌入(无 SAC 前缀)："
              f"{e}", file=sys.stderr, flush=True)
        return {}

def load_done():
    if KEYS_FILE.exists():
        return set(KEYS_FILE.read_text(encoding="utf-8").split())
    return set()

def mark_done(key):
    # BF27：历史上曾出现两个构建进程并发双跑，同 stem 被追加两遍、深索计数虚高——
    # 追加前先读现有集合防重（文件只有几千行，每次全读的代价可忽略）。
    KEYS_FILE.parent.mkdir(parents=True, exist_ok=True)
    if KEYS_FILE.exists() and key in set(KEYS_FILE.read_text(encoding="utf-8").split()):
        return
    with open(KEYS_FILE, "a", encoding="utf-8") as f:
        f.write(key + "\n")

def mark_done_batch(keys):
    """批量去重追加已嵌入 stem，减少整文件重复读与系统调用次数。"""
    uniq = list(dict.fromkeys(k for k in (keys or ()) if k))
    if not uniq:
        return
    KEYS_FILE.parent.mkdir(parents=True, exist_ok=True)
    existing = set(KEYS_FILE.read_text(encoding="utf-8").split()) if KEYS_FILE.exists() else set()
    to_add = [k for k in uniq if k not in existing]
    if not to_add:
        return
    with open(KEYS_FILE, "a", encoding="utf-8") as f:
        f.write("\n".join(to_add) + "\n")

def load_no_text():
    """兼容旧 UI：仅保留 OCR 已尝试但仍失败的 stem。"""
    if NO_TEXT_FILE.exists():
        return set(NO_TEXT_FILE.read_text(encoding="utf-8").split())
    return set()

def mark_no_text(key):
    """兼容旧 UI：把 OCR 已失败的 stem 写进 deep_no_text.txt。"""
    # BF27 同款去重：并发/孤儿双跑会把同 stem 追加多遍、扫描件计数虚高——追加前先读现有集合防重。
    NO_TEXT_FILE.parent.mkdir(parents=True, exist_ok=True)
    if NO_TEXT_FILE.exists() and key in set(NO_TEXT_FILE.read_text(encoding="utf-8").split()):
        return
    with open(NO_TEXT_FILE, "a", encoding="utf-8") as f:
        f.write(key + "\n")

_BM25_REQUIRED_FILES = (
    "bm25_ids.json",
    "params.index.json",
    "vocab.index.json",
    "data.csc.index.npy",
    "indices.csc.index.npy",
    "indptr.csc.index.npy",
)


def bm25_covers_table(tbl, bm25_dir=None, written_chunk_ids=None):
    """严格检查现有 BM25 索引目录是否完整且 chunk_id 集合与当前 LanceDB 表完全一致。

    同时校验核心 bm25s 索引文件存在性与 chunk_id 集合一致性，杜绝“仅有 bm25_ids.json 但缺失
    vocab/npy 文件”或“行数碰巧相等但 ID 已漂移”时误跳过重建。
    """
    if tbl is None:
        return False, 0
    bdir = Path(bm25_dir) if bm25_dir is not None else C.BM25_DIR
    if not all((bdir / fname).is_file() for fname in _BM25_REQUIRED_FILES):
        return False, 0
    ids_path = bdir / "bm25_ids.json"
    try:
        bm25_ids = json.loads(ids_path.read_text(encoding="utf-8"))
        if not isinstance(bm25_ids, list) or not bm25_ids:
            return False, 0
        n_rows = tbl.count_rows()
        if len(bm25_ids) != n_rows:
            return False, len(bm25_ids)
        bm25_set = set(bm25_ids)
        if len(bm25_set) != len(bm25_ids):
            return False, len(bm25_ids)
        if written_chunk_ids and not set(written_chunk_ids).issubset(bm25_set):
            return False, len(bm25_ids)
        tbl_ids = tbl.search(None).select(["chunk_id"]).to_arrow().to_pydict().get("chunk_id") or []
        if len(tbl_ids) != len(bm25_ids) or set(tbl_ids) != bm25_set:
            return False, len(bm25_ids)
        return True, len(bm25_ids)
    except Exception:
        return False, 0


def can_skip_bm25(tbl, bm25_dir=None, written_chunk_ids=None):
    """检查在 --skip-bm25 模式下，现有 BM25 索引是否已完整覆盖当前 LanceDB 表的全部切块。

    用于纯补写 SAC 摘要重嵌入：摘要只拼入向量文本、不改 chunk_id 与正文 text；
    只要现有 BM25 索引完整且覆盖当前全表所有 chunk_id，就可跳过耗时 200+ 秒的全表 BM25 重建。
    若存在新增未覆盖切块或索引文件缺失，返回 False 强制完整重建。
    """
    return bm25_covers_table(tbl, bm25_dir=bm25_dir, written_chunk_ids=written_chunk_ids)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--batch", type=int, default=32)
    ap.add_argument("--skip-bm25", action="store_true",
                    help="纯补写 SAC 摘要且现有 BM25 已覆盖当前全部切块时，跳过全表 BM25 重建")
    ap.add_argument("--defer-bm25", action="store_true",
                    help="由调用方延后异步刷新 BM25 时，本次向量入表后直接跳过同步全表 BM25 重建")
    ap.add_argument("--force-bm25", action="store_true",
                    help="强制从当前表完整重建 BM25（用于延后异步刷新，即使行数碰巧相等也不跳过）")
    ap.add_argument("--only-stem", action="append", default=[],
                    help="只嵌入指定 stem；可重复传入，用于摘要维护的精确重嵌入")
    ap.add_argument("--skip-sac", action="store_true",
                    help="跳过自动检索摘要；用于法规等不应触发生成式摘要的来源")
    args = ap.parse_args(argv)

    db = lancedb.connect(str(C.LANCEDB_DIR))
    tbl = db.open_table(C.TABLE_NAME) if _db_has_table(db, C.TABLE_NAME) else None
    import upgrade_health as UH
    manifest_before = (json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8"))
                       if C.INDEX_MANIFEST.exists() else {})
    has_semantic_rows = bool(tbl is not None and tbl.count_rows() > 0)
    has_deep_chunks = next(C.CHUNKS.glob("*.json"), None) is not None
    for group, has_artifacts in (("semantic", has_semantic_rows), ("deep", has_deep_chunks)):
        if not UH.group_contract_is_compatible(
                manifest_before, group, has_artifacts=has_artifacts):
            print(f"[embed] 现有{UH.INDEX_CONTRACT_DETAILS[group]}的生成契约无法确认或与当前版本不同；"
                  "为避免混用两套索引，已停止增量写入。请按应用提示备份后重建索引。",
                  flush=True)
            sys.exit(3)

    # 是否写 journal_tier：新建表 或 现表已含该列时才写（避免增量 add 与旧表 schema 不匹配）。
    # 旧表加列由 migrate_journal_tier.py 完成；加列后此处自动开始写。
    want_tier = (tbl is None) or ("journal_tier" in tbl.schema.names)

    # 幂等迁移旧 deep_no_text：真扫描件变 ocr_pending 并解除旧排除，附件丢失/坏 PDF
    # 转入结构化状态；server 启动也可调用同一函数，让 UI 在深索前就拿到真实分类。
    DES.reconcile_legacy()
    done = load_done()
    extract_status = DES.load_items()
    # 新结构化状态是事实源；旧文件只镜像 ocr_failed，供尚未升级的前端读取。
    for stem, rec in extract_status.items():
        if rec.get("status") == "ocr_failed":
            mark_no_text(stem)
    no_text = load_no_text()

    # ★ 自愈「僵尸扫描件标记」（2026-07-15 PDFium 线程不安全事故的后遗症）：
    #   当初并发崩溃导致大批 PDF 假失败 → 空 chunks → 被误标 no_text；后来 extract 修好、
    #   已重新提取并切出真实块，但这个 no_text 标记是**粘性**的、从不复查，害得 embed 永远
    #   跳过它们、浏览永远显示「扫描件」。这里对账：凡在 no_text 里、chunk 文件却有真实内容的，
    #   一律清掉标记、放它们进深索。("[]" 是 2 字节；有真实块必远大于此，用文件大小判即可、免解析。)
    if no_text:
        still = set()
        for stem in no_text:
            cf = C.CHUNKS / f"{stem}.json"
            try:
                if cf.exists() and cf.stat().st_size > 10:
                    continue                    # 有真实块 → 不是扫描件，清标记
            except Exception:
                pass
            still.add(stem)
        if len(still) != len(no_text):
            healed = len(no_text) - len(still)
            atomic_io.atomic_write_text(
                NO_TEXT_FILE,
                ("\n".join(sorted(still)) + "\n") if still else "",
                encoding="utf-8",
            )
            no_text = still
            print(f"[embed] 自愈：清除 {healed} 个僵尸『扫描件』标记"
                  f"（这些篇已重新提取切块成功，将补入深索）", flush=True)

    files = sorted(C.CHUNKS.glob("*.json"))
    if args.only_stem:
        wanted = set(args.only_stem)
        files = [f for f in files if f.stem in wanted]
    if args.limit:
        files = files[:args.limit]
    # missing/invalid 是附件问题而非扫描件；ocr_failed 已真实跑过 OCR，等用户显式重试。
    terminal_extract_fail = {stem for stem, rec in extract_status.items()
                             if rec.get("status") in ("missing_pdf", "invalid_pdf",
                                                      "missing_file", "invalid_file", "ocr_failed")}
    todo = [f for f in files if f.stem not in done and f.stem not in no_text
            and f.stem not in terminal_extract_fail]
    bm25_exists = (C.BM25_DIR / "bm25_ids.json").exists()
    # bm25 是否覆盖全表：严格比对 bm25s 完整文件与 chunk_id 集合。若进程曾在「新行已入表、
    # bm25 未重建」的窗口被杀，或索引文件不完整，此时**不能**走快退。
    bm25_covers, _ = bm25_covers_table(tbl, C.BM25_DIR) if tbl is not None else (False, 0)
    # BF7b：本文件所有阶段性 print 统一 flush——孤儿进程靠写 stdout 触发 OSError 自灭，缓冲会拖慢这一步
    print(f"[embed] chunk文件 {len(files)}，待嵌入 {len(todo)}（已嵌 {len(done)}）", flush=True)

    # 无新增、且 bm25 已覆盖全表且未强制重建 -> 秒退（不加载模型、不重建 bm25）；
    # 若向量库历史版本已超阈值，先原地压缩清理再退出。
    if not todo and bm25_covers and not args.force_bm25:
        if tbl is not None:
            try:
                vcount = _version_count_fast(tbl, C.LANCEDB_DIR, C.TABLE_NAME)
                if vcount >= LANCEDB_AUTO_OPTIMIZE_VERSIONS:
                    opt = optimize_lancedb_table(tbl, cleanup_older_than_minutes=0)
                    if opt.get("ok"):
                        print(
                            f"[embed] 无新增但版本堆积，已压缩优化：版本 {opt.get('versions_before')}→{opt.get('versions_after')}，"
                            f"分片 {opt.get('fragments_before')}→{opt.get('fragments_after')}，"
                            f"用时 {opt.get('elapsed_ms')}ms",
                            flush=True,
                        )
            except Exception as e:
                print(f"[embed] 向量库优化跳过（不影响现状）：{e}", flush=True)
        print("[embed] 无新增文献，索引已最新，跳过。", flush=True)
        print(f"[done] 表总行数 ≈ {tbl.count_rows()}", flush=True)
        return
    if not todo and bm25_exists and not bm25_covers:
        print("[embed] 无新增文献，但 bm25 索引不完整或与表内容不符（疑似上次重建前被中断），将重建 bm25。", flush=True)

    summaries = load_summaries()
    # 自动 SAC（M2）：若在设置里开启，先给待办篇里"缺摘要"的用 LLM(SiliconFlow免费) 生成，再嵌入时自动拼前缀。
    try:
        import sac as _sac
        if todo and _sac.enabled() and not args.skip_sac:
            print("[sac] 自动摘要已开启，检查待办篇 …", flush=True)
            def _sac_items():
                for f in todo:
                    if summaries.get(f.stem, "").strip():
                        continue
                    try:
                        cs = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    if not cs:
                        continue
                    title = cs[0].get("title", "") or f.stem
                    body = "\n".join(c.get("text", "") for c in cs[:6])
                    yield (f.stem, title, "", body)
            if _sac.ensure_for(_sac_items(), log=print):
                summaries = load_summaries()   # 重新加载含新生成的摘要
    except Exception as e:
        print(f"[embed] 自动 SAC 跳过（{e}）", flush=True)
    n_sum = 0
    n_chunks = 0
    n_papers_written = 0
    written_chunk_ids = set()
    aborted = None       # 非 None=致命中止原因；末尾据此非0退出（★铁律：rc=0 ⟺ 全部 todo 已嵌）
    n_fail = 0           # 因限流/网络被跳过（未嵌）的篇数；>0 即末尾非0退出，杜绝「半个库报完成」
    consec = 0           # 连续传输失败计数（连续 3 篇判死，避免整库每篇重撞同一堵墙、疯狂打 API）
    if todo:
        from embedder import get_embedder
        from siliconflow_embedder import EmbedClientError, EmbedTransientError
        import settings as S
        print("[model] 加载嵌入器（" + ("API" if S.is_api() else "本地 bge-m3 ONNX-INT8") + "）...", flush=True)
        print(f"[model] 文档摘要前缀(SAC): 已加载 {len(summaries)} 篇摘要" if summaries
              else "[model] 未发现 summaries.json，按纯文本嵌入（无 SAC 前缀）", flush=True)
        tm = time.time()
        model = get_embedder(batch_size=args.batch)
        print(f"[model] 就绪 {time.time()-tm:.0f}s", flush=True)
        t0 = time.time()
        _now = time.strftime("%Y-%m-%d %H:%M:%S")
        pending_rows = []
        pending_keys = []
        pending_stems = []

        def _flush_pending():
            nonlocal tbl, n_chunks, n_papers_written
            if not pending_rows:
                return
            if tbl is None:
                import pyarrow as pa
                t = pa.Table.from_pylist(pending_rows)
                if "page" in t.schema.names and pa.types.is_null(t.schema.field("page").type):
                    ns = t.schema.set(t.schema.get_field_index("page"), pa.field("page", pa.int64()))
                    t = t.cast(ns)
                tbl = db.create_table(C.TABLE_NAME, data=t, mode="overwrite")
            else:
                # 幂等：批量 add 前先按原始 key 删可能残留的旧 chunk 行（防上次在 add 后、mark_done 前
                # 被杀导致同篇重复入库）。合并多篇为单次 delete+add，显著抑制 LanceDB 版本与碎片膨胀。
                # BF4：只删 chunk 行——meta 行与 chunk 行同 key 共存（见 import_fulltext.py:6），
                # 裸 key 谓词会把语义层的 meta 行连带删掉；旧表无 row_type 列时退回裸谓词。
                pred = key_predicate(list(dict.fromkeys(pending_keys)),
                                     row_type="chunk" if "row_type" in tbl.schema.names else None)
                if pred:
                    tbl.delete(pred)
                # BF：chunk.py 现在恒发 journal_tier，但旧表可能没有该列，直接 add 会
                # 抛 ValueError: field 'journal_tier' does not exist in table schema。
                # add 前把每行裁到表真实列集，多出的键丢弃，确保 add 永不因列不匹配失败。
                cols = set(tbl.schema.names)
                tbl.add([{k: v for k, v in r.items() if k in cols} for r in pending_rows])
            mark_done_batch(pending_stems)
            done.update(pending_stems)
            n_papers_written += len(pending_stems)
            n_chunks += len(pending_rows)
            for r in pending_rows:
                cid = r.get("chunk_id")
                if cid:
                    written_chunk_ids.add(cid)
            pending_rows.clear()
            pending_keys.clear()
            pending_stems.clear()

        for i, f in enumerate(todo, 1):
            chunks = json.loads(f.read_text(encoding="utf-8"))
            if not chunks:
                # 空 chunks 不再等同于扫描件：它可能是附件丢失、坏 PDF、OCR 排队/失败，
                # 真实原因由 deep_extract_status.json 决定。仅 ocr_failed 留旧标记兼容旧前端；
                # 未知旧产物先标 ocr_pending，让下一轮 extract 有机会本地 OCR。
                rec = extract_status.get(f.stem) or {}
                if rec.get("status") == "ocr_failed":
                    mark_no_text(f.stem); no_text.add(f.stem)
                elif not rec.get("status"):
                    DES.set_status(f.stem, "ocr_pending", error="旧空切块，等待 OCR",
                                   total_pages=0, native_pages=0, ocr_pages=0,
                                   empty_pages=0, ocr_confidence=None)
                continue
            # M2：摘要只拼进"嵌入文本"，存表的 text 仍是原文（展示/重排/BM25 用）。
            summ = summaries.get(f.stem, "")
            if summ:
                n_sum += 1
                embed_texts = [f"{summ}\n\n{c['text']}" for c in chunks]
            else:
                embed_texts = [c["text"] for c in chunks]
            try:
                vecs = model.encode(embed_texts, batch_size=args.batch, max_length=512)
                consec = 0
            except EmbedClientError as e:
                # 4xx：密钥/余额/模型名——重试无用，先把已编码的缓冲落盘，再立即整批中止
                _flush_pending()
                aborted = f"嵌入中止（密钥/余额/模型名问题，重试无用）：{e}"; break
            except EmbedTransientError as e:
                # 限流/网络/服务端——跳过本篇（不 mark_done，下次续跑）；连续 3 篇则判死中止
                n_fail += 1; consec += 1
                print(f"[embed] 第 {i}/{len(todo)} 篇嵌入失败（{e}），已跳过；连续失败 {consec}/3", flush=True)
                if consec >= 3:
                    _flush_pending()
                    aborted = f"嵌入连续 3 篇失败，判定 API 不可用，中止：{e}"; break
                continue
            # 其它异常（本地模型故障 / 真 bug）不吞：让子进程带 traceback 退出，前端仍 rc≠0，日志有栈可查
            rows = []
            for c, v in zip(chunks, vecs):
                r = dict(c)
                r["vector"] = [float(x) for x in v]
                # 与 meta 行同 schema（F 档 chunk 行）
                r.setdefault("row_type", "chunk")
                r.setdefault("official_pages", "")
                r.setdefault("itemtype", "")
                r.setdefault("has_pdf", True)
                r.setdefault("ingested_at", _now)
                if want_tier and not r.get("journal_tier"):
                    r["journal_tier"] = JT.tier_of(r.get("journal", ""))
                rows.append(r)
            pending_rows.extend(rows)
            for r in rows:
                if r.get("key"):
                    pending_keys.append(r.get("key"))
            pending_stems.append(f.stem)
            if len(pending_stems) >= EMBED_FLUSH_PAPERS or len(pending_rows) >= EMBED_FLUSH_ROWS:
                _flush_pending()
            if i % 50 == 0 or i == len(todo):
                _flush_pending()
                el = time.time() - t0
                rate = n_chunks / el if el else 0
                # BF7b：循环内进度必须 flush——父进程（server）被杀后管道断裂，带缓冲的 print
                # 要攒满 8KB 才触发 OSError，孤儿进程能多跑几十分钟；flush 让它尽快自灭。
                print(f"  {i}/{len(todo)}  块 {n_chunks}  {el:.0f}s  ({rate:.0f} 块/s)", flush=True)
        _flush_pending()
        print(f"[embed] 完成，新增 {n_chunks} 块（含 SAC 摘要前缀的文献 {n_sum} 篇），用时 {time.time()-t0:.0f}s", flush=True)

    # ---- LanceDB 压缩与标量索引治理：批量写入或历史版本过多时自动压缩，单篇增量仅确保标量索引 ----
    if tbl is not None:
        try:
            vcount = _version_count_fast(tbl, C.LANCEDB_DIR, C.TABLE_NAME)
            if n_papers_written >= 5 or n_chunks >= 200 or vcount >= LANCEDB_AUTO_OPTIMIZE_VERSIONS:
                opt = optimize_lancedb_table(tbl, cleanup_older_than_minutes=0)
                if opt.get("ok"):
                    print(
                        f"[embed] 向量库已压缩优化：版本 {opt.get('versions_before')}→{opt.get('versions_after')}，"
                        f"分片 {opt.get('fragments_before')}→{opt.get('fragments_after')}，"
                        f"用时 {opt.get('elapsed_ms')}ms",
                        flush=True,
                    )
            elif n_chunks > 0:
                ensure_scalar_indexes(tbl)
        except Exception as e:
            print(f"[embed] 向量库优化跳过（不影响入库结果）：{e}", flush=True)

    # ---- bm25s 重建：仅当有新增、强制重建或索引缺失；--defer-bm25 由调用方异步刷新；--skip-bm25 且现 BM25 已覆盖全表切块时安全跳过 ----
    need_bm25 = bool(tbl is not None and (args.force_bm25 or n_chunks > 0 or not bm25_covers))
    if need_bm25 and args.defer_bm25:
        print("[embed] --defer-bm25：本次先完成向量入表，由后台异步任务刷新全表 BM25。", flush=True)
        need_bm25 = False
    elif need_bm25 and args.skip_bm25 and not args.force_bm25:
        covered, n_bm25 = can_skip_bm25(tbl, C.BM25_DIR, written_chunk_ids)
        if covered:
            print(f"[embed] --skip-bm25：现有 BM25 索引已覆盖当前全部 {n_bm25} 个切块，跳过全表重建。", flush=True)
            need_bm25 = False
        else:
            print("[embed] --skip-bm25 请求跳过，但现有 BM25 未覆盖当前全部切块，将执行完整重建以保证词法检索完整。", flush=True)
    if need_bm25:
        import bm25s
        print("[bm25] 读取 id+正文列 ...", flush=True)
        # BM25 不需要 vector。旧写法 to_arrow() 读取全部列，再 to_pydict() 把 20 万×1024
        # 个向量值变成 Python float，建库收尾也会瞬间吃掉数 GB。
        d = tbl.search(None).select(["chunk_id", "text"]).to_arrow().to_pydict()
        ids, texts = d["chunk_id"], d["text"]
        print(f"[bm25] 分词 {len(texts)} 块 ...", flush=True)
        t1 = time.time()
        corpus_tokens = [tokenize(t) for t in texts]
        print(f"[bm25] 分词用时 {time.time()-t1:.0f}s，建索引 ...", flush=True)
        retriever = bm25s.BM25()
        try:
            retriever.index(corpus_tokens, show_progress=False)
        except TypeError:
            retriever.index(corpus_tokens)
        save_bm25_atomic(retriever, ids, C.BM25_DIR)
        print(f"[bm25] 完成，{len(ids)} 文档 -> {C.BM25_DIR}", flush=True)

    print(f"[done] 表总行数 ≈ {tbl.count_rows() if tbl is not None else 0}", flush=True)
    if tbl is not None and C.INDEX_MANIFEST.exists():
        try:
            import settings as S
            man = json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8"))
            man["backend"] = S.backend()
            man["embedding_identity"] = S.embedding_identity()
            # embed 只生成向量，不能替 chunk 阶段证明既有切块已按当前契约重建。
            UH.record_built_contract(man, "semantic")
            UH.write_index_manifest(man)
        except Exception as e:
            print(f"[embed] 写索引契约失败：{e}", flush=True)
    # ★ 铁律：只要有一篇没嵌成功，就非0退出。rc=0 必须严格等价于「全部 todo 已嵌」——
    #   否则 build_all 当成功、前端误报「深索完成」，而半个库其实没入。已嵌的篇/bm25 已落盘，可续跑。
    if aborted:
        print(f"[embed] {aborted}", flush=True); sys.exit(2)
    if n_fail:
        print(f"[embed] {n_fail} 篇因限流/网络未嵌（其余已保存）；稍后重跑「深索」即可续。", flush=True)
        sys.exit(2)

if __name__ == "__main__":
    main()
