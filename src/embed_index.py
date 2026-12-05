# -*- coding: utf-8 -*-
"""
步骤3：bge-m3 稠密向量 -> LanceDB；jieba 分词 -> bm25s 词法索引。
- 断点续跑：已嵌入的 key 记录在 data/state/embedded_keys.txt，重跑只补新增（支持库更新后的增量入库）。
- bm25 索引每次基于全表重建（很快）。
用法: python 03_embed_index.py [--limit N] [--batch 32]
"""
import os, sys, json, argparse, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C          # 先导入以设置 HF_HOME
import deep_extract_status as DES
import numpy as np
import lancedb
from textutil import tokenize
import journal_tiers as JT
from dbutil import key_predicate

KEYS_FILE = C.STATE / "embedded_keys.txt"
NO_TEXT_FILE = C.STATE / "deep_no_text.txt"   # C1/A2: 扫描件/无可抽文本的 stem（需 OCR，非真深索）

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
    if KEYS_FILE.exists() and key in set(KEYS_FILE.read_text(encoding="utf-8").split()):
        return
    with open(KEYS_FILE, "a", encoding="utf-8") as f:
        f.write(key + "\n")

def load_no_text():
    """兼容旧 UI：仅保留 OCR 已尝试但仍失败的 stem。"""
    if NO_TEXT_FILE.exists():
        return set(NO_TEXT_FILE.read_text(encoding="utf-8").split())
    return set()

def mark_no_text(key):
    """兼容旧 UI：把 OCR 已失败的 stem 写进 deep_no_text.txt。"""
    # BF27 同款去重：并发/孤儿双跑会把同 stem 追加多遍、扫描件计数虚高——追加前先读现有集合防重。
    if NO_TEXT_FILE.exists() and key in set(NO_TEXT_FILE.read_text(encoding="utf-8").split()):
        return
    with open(NO_TEXT_FILE, "a", encoding="utf-8") as f:
        f.write(key + "\n")

def can_skip_bm25(tbl, bm25_dir=None, written_chunk_ids=None):
    """检查在 --skip-bm25 模式下，现有 BM25 索引是否已完整覆盖当前 LanceDB 表的全部切块。

    用于纯补写 SAC 摘要重嵌入：摘要只拼入向量文本、不改 chunk_id 与正文 text；
    只要现有 bm25_ids.json 已覆盖当前全表所有 chunk_id，就可跳过耗时 200+ 秒的全表 BM25 重建。
    若存在新增未覆盖切块或索引缺失，返回 False 强制完整重建。
    """
    if tbl is None:
        return False, 0
    bdir = Path(bm25_dir) if bm25_dir is not None else C.BM25_DIR
    ids_path = bdir / "bm25_ids.json"
    if not ids_path.exists():
        return False, 0
    try:
        bm25_ids = json.loads(ids_path.read_text(encoding="utf-8"))
        if not isinstance(bm25_ids, list) or not bm25_ids:
            return False, 0
        n_rows = tbl.count_rows()
        if len(bm25_ids) != n_rows:
            return False, len(bm25_ids)
        bm25_set = set(bm25_ids)
        if written_chunk_ids and not set(written_chunk_ids).issubset(bm25_set):
            return False, len(bm25_ids)
        tbl_ids = tbl.search(None).select(["chunk_id"]).to_arrow().to_pydict().get("chunk_id") or []
        if len(tbl_ids) != len(bm25_ids) or set(tbl_ids) != bm25_set:
            return False, len(bm25_ids)
        return True, len(bm25_ids)
    except Exception:
        return False, 0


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
    tbl = db.open_table(C.TABLE_NAME) if C.TABLE_NAME in db.table_names() else None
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
            NO_TEXT_FILE.write_text(("\n".join(sorted(still)) + "\n") if still else "", encoding="utf-8")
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
    # bm25 是否覆盖全表：比对 bm25_ids 数量与表行数。若进程曾在「新行已入表、bm25 未重建」
    # 的窗口被杀（本机休眠会杀进程树），bm25 会陈旧且行数不符，此时**不能**走快退。
    bm25_covers = False
    if bm25_exists and tbl is not None:
        try:
            n_bm25 = len(json.loads((C.BM25_DIR / "bm25_ids.json").read_text(encoding="utf-8")))
            bm25_covers = (n_bm25 == tbl.count_rows())
        except Exception:
            bm25_covers = False
    # BF7b：本文件所有阶段性 print 统一 flush——孤儿进程靠写 stdout 触发 OSError 自灭，缓冲会拖慢这一步
    print(f"[embed] chunk文件 {len(files)}，待嵌入 {len(todo)}（已嵌 {len(done)}）", flush=True)

    # 无新增、且 bm25 已覆盖全表且未强制重建 -> 秒退（不加载模型、不重建 bm25）。每日自动任务的常态。
    if not todo and bm25_covers and not args.force_bm25:
        print("[embed] 无新增文献，索引已最新，跳过。", flush=True)
        print(f"[done] 表总行数 ≈ {tbl.count_rows()}", flush=True)
        return
    if not todo and bm25_exists and not bm25_covers:
        print("[embed] 无新增文献，但 bm25 与表行数不符（疑似上次重建前被中断），将重建 bm25。", flush=True)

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
                # 4xx：密钥/余额/模型名——重试无用，立即整批中止（别再往下逐篇打 API）
                aborted = f"嵌入中止（密钥/余额/模型名问题，重试无用）：{e}"; break
            except EmbedTransientError as e:
                # 限流/网络/服务端——跳过本篇（不 mark_done，下次续跑）；连续 3 篇则判死中止
                n_fail += 1; consec += 1
                print(f"[embed] 第 {i}/{len(todo)} 篇嵌入失败（{e}），已跳过；连续失败 {consec}/3", flush=True)
                if consec >= 3:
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
            if tbl is None:
                tbl = db.create_table(C.TABLE_NAME, data=rows, mode="overwrite")
            else:
                # 幂等：add 前先按原始 key 删可能残留的旧行（防上次在 add 后、mark_done 前
                # 被杀导致同篇重复入库）。正常增量时该 key 不在表，删 0 行无副作用。
                # BF4：只删 chunk 行——meta 行与 chunk 行同 key 共存（见 import_fulltext.py:6），
                # 裸 key 谓词会把语义层的 meta 行连带删掉；旧表无 row_type 列时退回裸谓词。
                pred = key_predicate([rows[0].get("key")],
                                     row_type="chunk" if "row_type" in tbl.schema.names else None)
                if pred:
                    tbl.delete(pred)
                # BF：chunk.py 现在恒发 journal_tier，但旧表可能没有该列，直接 add 会
                # 抛 ValueError: field 'journal_tier' does not exist in table schema。
                # add 前把每行裁到表真实列集，多出的键丢弃，确保 add 永不因列不匹配失败。
                cols = set(tbl.schema.names)
                tbl.add([{k: v for k, v in r.items() if k in cols} for r in rows])
            mark_done(f.stem); done.add(f.stem); n_chunks += len(rows)
            for r in rows:
                cid = r.get("chunk_id")
                if cid:
                    written_chunk_ids.add(cid)
            if i % 50 == 0 or i == len(todo):
                el = time.time() - t0
                rate = n_chunks / el if el else 0
                # BF7b：循环内进度必须 flush——父进程（server）被杀后管道断裂，带缓冲的 print
                # 要攒满 8KB 才触发 OSError，孤儿进程能多跑几十分钟；flush 让它尽快自灭。
                print(f"  {i}/{len(todo)}  块 {n_chunks}  {el:.0f}s  ({rate:.0f} 块/s)", flush=True)
        print(f"[embed] 完成，新增 {n_chunks} 块（含 SAC 摘要前缀的文献 {n_sum} 篇），用时 {time.time()-t0:.0f}s", flush=True)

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
        import shutil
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
        retriever.index(corpus_tokens)
        # 原子替换：先写完整的新 BM25 到临时目录，再切换，避免在线检索读到半写入的 vocab/bm25_ids.json
        tmp_dir = C.BM25_DIR.parent / f".{C.BM25_DIR.name}.tmp.{os.getpid()}"
        old_dir = C.BM25_DIR.parent / f".{C.BM25_DIR.name}.old.{os.getpid()}"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            retriever.save(str(tmp_dir))
            (tmp_dir / "bm25_ids.json").write_text(json.dumps(ids, ensure_ascii=False), encoding="utf-8")
            if old_dir.exists():
                shutil.rmtree(old_dir, ignore_errors=True)
            if C.BM25_DIR.exists():
                try:
                    os.replace(C.BM25_DIR, old_dir)
                    os.replace(tmp_dir, C.BM25_DIR)
                    shutil.rmtree(old_dir, ignore_errors=True)
                except OSError:
                    # Windows 目录句柄被并发读占用时退回逐文件原子替换
                    if not C.BM25_DIR.exists() and old_dir.exists():
                        os.replace(old_dir, C.BM25_DIR)
                    C.BM25_DIR.mkdir(parents=True, exist_ok=True)
                    for item in tmp_dir.iterdir():
                        dst_item = C.BM25_DIR / item.name
                        if item.is_file():
                            os.replace(item, dst_item)
                    shutil.rmtree(tmp_dir, ignore_errors=True)
            else:
                os.replace(tmp_dir, C.BM25_DIR)
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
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
