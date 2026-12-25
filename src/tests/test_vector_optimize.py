# -*- coding: utf-8 -*-
"""LanceDB 膨胀治理、标量索引、maintenance 盘点/压缩与 retriever 加速/找相似/白名单下推测试。"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import bm25s
import lancedb
import numpy as np
import pyarrow as pa

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import embed_index as EI  # noqa: E402
import maintenance as MT  # noqa: E402
import retriever as R  # noqa: E402
import sac as SAC  # noqa: E402
import settings as S  # noqa: E402
import upgrade_health as UH  # noqa: E402
import wiki_store as W  # noqa: E402


def _make_row(chunk_id, key, text, vec, *, row_type="chunk", title="测试标题", page=1):
    return {
        "chunk_id": chunk_id,
        "key": key,
        "page": page,
        "heading": "",
        "text": text,
        "parent_text": text,
        "title": title,
        "author": "张三",
        "year": "2024",
        "journal": "法学研究",
        "doi": "",
        "langid": "zh",
        "vector": [float(x) for x in vec],
        "journal_tier": "CLSCI",
        "row_type": row_type,
        "itemtype": "journalArticle",
        "official_pages": "1-10",
        "has_pdf": row_type == "chunk",
        "ingested_at": "2026-08-01 00:00:00",
    }


def _snapshot_tree(root: Path):
    snap = {}
    for dp, _, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            st = os.stat(p)
            snap[p] = (st.st_size, st.st_mtime_ns)
    return snap


class LanceDBGovernanceTests(unittest.TestCase):
    def test_ensure_scalar_indexes_idempotent_and_handles_empty_table(self):
        with tempfile.TemporaryDirectory() as td:
            db = lancedb.connect(td)
            schema = pa.schema([
                ("chunk_id", pa.string()),
                ("key", pa.string()),
                ("text", pa.string()),
                ("vector", pa.list_(pa.float32(), 4)),
            ])
            etbl = db.create_table("empty_chunks", schema=schema)
            empty_res = EI.ensure_scalar_indexes(etbl)
            self.assertEqual(empty_res["created"], [])
            self.assertIn("empty_table", empty_res["skipped"])

            tbl = db.create_table("chunks", data=[_make_row("K1::0", "K1", "正文", [1, 0, 0, 0])])
            first = EI.ensure_scalar_indexes(tbl)
            self.assertEqual(set(first["created"]), {"chunk_id", "key"})
            v_after_first = len(tbl.list_versions())

            # 第二次调用必须幂等，不再重建索引也不新增版本
            second = EI.ensure_scalar_indexes(tbl)
            self.assertEqual(second["created"], [])
            self.assertEqual(set(second["existing"]), {"chunk_id", "key"})
            self.assertEqual(len(tbl.list_versions()), v_after_first)

    def test_optimize_lancedb_table_and_readonly_inspect(self):
        with tempfile.TemporaryDirectory() as td:
            db_dir = Path(td) / "lancedb"
            db = lancedb.connect(str(db_dir))
            tbl = db.create_table("chunks", data=[_make_row("K0::0", "K0", "正文0", [1, 0, 0, 0])])
            for i in range(1, 65):
                tbl.add([_make_row(f"K{i}::0", f"K{i}", f"正文{i}", [1, 0, 0, 0])])

            # inspect_lancedb_health 严格只读，不得改动磁盘任何文件或 mtime
            snap_before = _snapshot_tree(db_dir)
            health_before = EI.inspect_lancedb_health(db_dir)
            snap_after = _snapshot_tree(db_dir)
            self.assertEqual(snap_before, snap_after)
            self.assertTrue(health_before["exists"])
            self.assertTrue(health_before["table_exists"])
            self.assertEqual(health_before["row_count"], 65)
            self.assertEqual(health_before["version_count"], 65)
            self.assertEqual(health_before["data_file_count"], 65)
            self.assertEqual(set(health_before["missing_scalar_indexes"]), {"chunk_id", "key"})
            self.assertTrue(health_before["needs_optimize"])

            opt = EI.optimize_lancedb_table(tbl, cleanup_older_than_minutes=0)
            self.assertTrue(opt["ok"])
            self.assertEqual(opt["rows_after"], 65)
            self.assertLessEqual(opt["versions_after"], 2)
            self.assertLessEqual(opt["fragments_after"], 2)
            self.assertEqual(set(opt["indexes_created"]), {"chunk_id", "key"})

            health_after = EI.inspect_lancedb_health(db_dir)
            self.assertFalse(health_after["needs_optimize"])
            self.assertEqual(health_after["missing_scalar_indexes"], [])
            self.assertLessEqual(health_after["version_count"], 2)
            self.assertLessEqual(health_after["data_file_count"], 2)

    def test_maintenance_audit_reports_bloat_readonly_and_optimize_vector_store_fixes_it(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_dir = root / "lancedb"
            state = root / "state"
            state.mkdir()
            papers = root / "papers.jsonl"
            papers.write_text("", encoding="utf-8")

            db = lancedb.connect(str(db_dir))
            tbl = db.create_table("chunks", data=[_make_row("K0::0", "K0", "正文", [1, 0, 0, 0])])
            for i in range(1, 210):
                tbl.add([_make_row(f"K{i}::0", f"K{i}", f"正文{i}", [1, 0, 0, 0])])
            del tbl, db

            snap_before = _snapshot_tree(db_dir)
            with mock.patch.object(MT.C, "LANCEDB_DIR", db_dir), \
                    mock.patch.object(MT.C, "STATE", state), \
                    mock.patch.object(MT.C, "PAPERS_JSONL", papers), \
                    mock.patch.object(SAC, "summary_issues", return_value={}), \
                    mock.patch.object(S, "sac_conf", return_value={"generator": "off"}), \
                    mock.patch.object(UH, "health", return_value={"template_items": [], "index": {"state": "current"}}), \
                    mock.patch.object(W, "lint", return_value={"n_issues": 0, "issues": {}}):
                audit = MT.audit_all()
            # audit_all 严禁改盘
            self.assertEqual(snap_before, _snapshot_tree(db_dir))
            self.assertTrue(audit["vector_store"]["needs_optimize"])
            rem_kinds = [r["kind"] for r in audit["reminders"]]
            self.assertIn("lancedb_bloat", rem_kinds)
            self.assertNotIn("lancedb_bloat", [a["kind"] for a in audit["auto"]])

            # 锁冲突时安全返回 busy
            self.assertTrue(MT._VECTOR_OPT_LOCK.acquire(blocking=False))
            try:
                busy = MT.optimize_vector_store(db_dir=db_dir)
                self.assertFalse(busy["ok"])
                self.assertTrue(busy["busy"])
            finally:
                MT._VECTOR_OPT_LOCK.release()

            # 执行受保护压缩优化
            res = MT.optimize_vector_store(db_dir=db_dir)
            self.assertTrue(res["ok"])
            self.assertFalse(res["skipped"])
            self.assertGreater(res["versions_before"], 200)
            self.assertLessEqual(res["versions_after"], 2)
            self.assertLessEqual(res["fragments_after"], 2)
            self.assertEqual(set(res["indexes_created"]), {"chunk_id", "key"})
            self.assertFalse(res["after"]["needs_optimize"])

    def test_embed_index_buffers_bulk_writes_and_compacts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chunks_dir = root / "chunks"
            lancedb_dir = root / "lancedb"
            bm25_dir = root / "bm25"
            state_dir = root / "state"
            summaries_dir = root / "summaries"
            for d in (chunks_dir, lancedb_dir, bm25_dir, state_dir, summaries_dir):
                d.mkdir(parents=True, exist_ok=True)
            manifest = root / "index_manifest.json"
            manifest.write_text(json.dumps({
                "index_contract_schema": UH.INDEX_CONTRACT_SCHEMA,
                "index_contracts": dict(UH.CURRENT_INDEX_CONTRACTS),
            }), encoding="utf-8")

            for i in range(6):
                cs = [
                    {
                        "chunk_id": f"P{i}::p1::c{j}", "key": f"P{i}", "page": 1, "heading": "",
                        "text": f"论文{i}第{j}块关于未成年人司法保护的正文。",
                        "parent_text": f"论文{i}第{j}块正文。", "title": f"论文{i}",
                        "author": "作者", "year": "2024", "journal": "法学研究", "doi": "",
                        "langid": "zh", "journal_tier": "CLSCI", "official_pages": "1-10",
                        "itemtype": "journalArticle", "has_pdf": True, "row_type": "chunk",
                    }
                    for j in range(2)
                ]
                (chunks_dir / f"P{i}.json").write_text(json.dumps(cs, ensure_ascii=False), encoding="utf-8")

            class _Emb:
                def encode(self, texts, batch_size=32, max_length=512):
                    return np.full((len(texts), 8), 0.3, dtype=np.float32)

            patches = [
                mock.patch.object(EI.C, "CHUNKS", chunks_dir),
                mock.patch.object(EI.C, "LANCEDB_DIR", lancedb_dir),
                mock.patch.object(EI.C, "BM25_DIR", bm25_dir),
                mock.patch.object(EI.C, "STATE", state_dir),
                mock.patch.object(EI.C, "INDEX_MANIFEST", manifest),
                mock.patch.object(EI, "KEYS_FILE", state_dir / "embedded_keys.txt"),
                mock.patch.object(EI, "NO_TEXT_FILE", state_dir / "deep_no_text.txt"),
                mock.patch.object(EI.DES, "STATUS_FILE", state_dir / "deep_extract_status.json"),
                mock.patch.object(SAC, "SUM_FILE", summaries_dir / "summaries.json"),
                mock.patch("embedder.get_embedder", return_value=_Emb()),
                mock.patch("settings.is_api", return_value=False),
                mock.patch("settings.backend", return_value="local"),
                mock.patch("settings.embedding_identity", return_value="local:bge-m3"),
            ]
            for p in patches:
                p.start()
            try:
                EI.main(["--skip-sac"])
                health = EI.inspect_lancedb_health(lancedb_dir)
                self.assertEqual(health["row_count"], 12)
                self.assertLessEqual(health["version_count"], 2)
                self.assertEqual(health["missing_scalar_indexes"], [])
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_embed_index_noop_compacts_bloated_versions_without_rebuilding_bm25(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chunks_dir = root / "chunks"
            lancedb_dir = root / "lancedb"
            bm25_dir = root / "bm25"
            state_dir = root / "state"
            for d in (chunks_dir, lancedb_dir, bm25_dir, state_dir):
                d.mkdir(parents=True, exist_ok=True)
            manifest = root / "index_manifest.json"
            manifest.write_text(json.dumps({
                "index_contract_schema": UH.INDEX_CONTRACT_SCHEMA,
                "index_contracts": dict(UH.CURRENT_INDEX_CONTRACTS),
            }), encoding="utf-8")

            db = lancedb.connect(str(lancedb_dir))
            tbl = db.create_table("chunks", data=[_make_row("K0::0", "K0", "正文0", [1, 0, 0, 0])])
            for i in range(1, 55):
                tbl.add([_make_row(f"K{i}::0", f"K{i}", f"正文{i}", [1, 0, 0, 0])])
            bm = bm25s.BM25()
            bm.index([["正文", str(i)] for i in range(55)], show_progress=False)
            EI.save_bm25_atomic(bm, [f"K{i}::0" for i in range(55)], bm25_dir)
            self.assertGreaterEqual(EI.inspect_lancedb_health(lancedb_dir)["version_count"], 50)

            with mock.patch.object(EI.C, "CHUNKS", chunks_dir), \
                    mock.patch.object(EI.C, "LANCEDB_DIR", lancedb_dir), \
                    mock.patch.object(EI.C, "BM25_DIR", bm25_dir), \
                    mock.patch.object(EI.C, "STATE", state_dir), \
                    mock.patch.object(EI.C, "INDEX_MANIFEST", manifest), \
                    mock.patch.object(EI, "KEYS_FILE", state_dir / "embedded_keys.txt"), \
                    mock.patch.object(EI, "NO_TEXT_FILE", state_dir / "deep_no_text.txt"), \
                    mock.patch.object(EI.DES, "STATUS_FILE", state_dir / "deep_extract_status.json"), \
                    mock.patch("embedder.get_embedder") as get_emb, \
                    mock.patch("bm25s.BM25") as mock_bm25:
                EI.main(["--skip-sac"])

            get_emb.assert_not_called()
            mock_bm25.assert_not_called()
            after = EI.inspect_lancedb_health(lancedb_dir)
            self.assertLessEqual(after["version_count"], 2)
            self.assertEqual(after["missing_scalar_indexes"], [])

    def test_optimize_vector_store_handles_stale_live_handle_and_custom_table_name(self):
        old_m = dict(R.M)
        old_state = dict(R.STATE)
        try:
            with tempfile.TemporaryDirectory() as td:
                db_dir = Path(td) / "lancedb"
                db1 = lancedb.connect(str(db_dir))
                tbl_live = db1.create_table("chunks", data=[_make_row("K0::0", "K0", "正文0", [1, 0, 0, 0])])
                EI.ensure_scalar_indexes(tbl_live)
                tbl_other = db1.create_table("other_tbl", data=[_make_row("O0::0", "O0", "其它0", [1, 0, 0, 0])])
                for i in range(1, 15):
                    tbl_other.add([_make_row(f"O{i}::0", f"O{i}", f"其它{i}", [1, 0, 0, 0])])

                # 外部连接向 chunks 追加 20 个版本，使 live 句柄停在旧版本（且标量索引已存在）
                db2 = lancedb.connect(str(db_dir))
                tbl_ext = db2.open_table("chunks")
                for i in range(1, 21):
                    tbl_ext.add([_make_row(f"K{i}::0", f"K{i}", f"正文{i}", [1, 0, 0, 0])])

                R.M.clear()
                R.STATE.update({"ready": True, "mode": "full", "active_retrievals": 0, "optimizing": False})
                R.M["tbl"] = tbl_live

                with mock.patch.object(MT.C, "LANCEDB_DIR", db_dir):
                    # 1) 指定 other_tbl 时绝不能误压缩 live chunks 表
                    res_other = MT.optimize_vector_store(db_dir=db_dir, table_name="other_tbl")
                    self.assertTrue(res_other["ok"])
                    self.assertLessEqual(res_other["versions_after"], 2)
                    self.assertGreaterEqual(EI.inspect_lancedb_health(db_dir, "chunks")["version_count"], 20)

                    # 2) 对 stale live chunks 句柄执行压缩：必须先 checkout_latest 再压缩到 <=2 版本
                    res_live = MT.optimize_vector_store(db_dir=db_dir)
                    self.assertTrue(res_live["ok"])
                    self.assertLessEqual(res_live["versions_after"], 2)
                    self.assertEqual(res_live["after"]["row_count"], 21)
                    self.assertEqual(R.M["row_count"], 21)
                    self.assertFalse(R.STATE.get("optimizing"))
        finally:
            R.M.clear()
            R.M.update(old_m)
            R.STATE.clear()
            R.STATE.update(old_state)


class RetrieverOptimizationTests(unittest.TestCase):
    def setUp(self):
        self._old_m = dict(R.M)
        self._old_state = dict(R.STATE)
        self._old_wiki_opt_ts = R._LAST_WIKI_OPTIMIZE_TS
        R._LAST_WIKI_OPTIMIZE_TS = 0.0
        R.M.clear()
        R.STATE.clear()
        R.STATE.update({
            "ready": True, "mode": "full", "last_active": time.time(),
            "retrieval_loaded": True, "retrieval_loading": False, "active_retrievals": 0,
            "optimizing": False,
        })

    def tearDown(self):
        R._LAST_WIKI_OPTIMIZE_TS = self._old_wiki_opt_ts
        R.M.clear()
        R.M.update(self._old_m)
        R.STATE.clear()
        R.STATE.update(self._old_state)

    def test_bm25_retrieve_suppresses_progress_in_full_and_light_modes(self):
        seen_kwargs = []

        class _SpyBM25:
            def retrieve(self, _toks, **kwargs):
                seen_kwargs.append(dict(kwargs))
                return np.array([[0]]), np.array([[1.5]])

        R.M.update({
            "bm25": _SpyBM25(),
            "bm25_ids": ["K1::p1"],
            "meta_bm25": _SpyBM25(),
            "meta_ids": ["K1"],
            "papers": {"K1": {"key": "K1", "title": "测试法学", "abstract": "正文"}},
            "wiki": {},
            "statute_status": {},
        })
        R.bm25_search("法学测试", 5)
        with mock.patch.object(R, "_weight_res", return_value=None):
            R.search_light("法学测试", 5, "relevance")

        self.assertEqual(len(seen_kwargs), 2)
        for kw in seen_kwargs:
            self.assertIs(kw.get("show_progress"), False)

    def test_search_full_runs_dense_and_bm25_concurrently_and_waits_on_error(self):
        barrier = threading.Barrier(2, timeout=3.0)
        rows = {
            "K1::0": _make_row("K1::0", "K1", "alpha", [1, 0, 0, 0]),
            "K2::0": _make_row("K2::0", "K2", "beta", [0, 1, 0, 0]),
        }
        R.M.update({
            "rerank": SimpleNamespace(scores=lambda _q, ts: [2.0 if t == "alpha" else 1.0 for t in ts]),
            "wiki": {},
            "statute_status": {},
        })

        def dense_concurrent(_q, _k):
            barrier.wait()
            return ["K1::0"]

        def bm25_concurrent(_q, _k):
            barrier.wait()
            return ["K2::0", "K1::0"]

        with mock.patch.object(R, "dense_search", side_effect=dense_concurrent), \
                mock.patch.object(R, "bm25_search", side_effect=bm25_concurrent), \
                mock.patch.object(R, "fetch_records", return_value=rows), \
                mock.patch.object(R, "_weight_res", return_value=None):
            out = R.search_full("并行检索", 2, "relevance")

        self.assertEqual([x["chunk_id"] for x in out], ["K1::0", "K2::0"])

        # 一路报错时必须等另一路线程退出后再向上抛异常（避免后台线程悬空读 M）
        bm25_finished = threading.Event()

        def failing_dense(_q, _k):
            raise RuntimeError("dense exploded")

        def slow_bm25(_q, _k):
            time.sleep(0.08)
            bm25_finished.set()
            return ["K2::0"]

        with mock.patch.object(R, "dense_search", side_effect=failing_dense), \
                mock.patch.object(R, "bm25_search", side_effect=slow_bm25):
            with self.assertRaisesRegex(RuntimeError, "dense exploded"):
                R.search_full("错误传播", 2, "relevance")
        self.assertTrue(bm25_finished.is_set(), "另一路后台线程必须在异常抛出前已安全结束")

    def test_neighbors_uses_mean_chunks_plus_meta_representative_vector_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as td:
            db = lancedb.connect(td)
            rows = [
                # TARGET 第 0 块是杂志封面/目录噪声 [0, 1, 0, 0]，其余 5 块是真实正文 [1, 0, 0, 0]，meta 是 [0.95, 0.312, 0, 0]
                _make_row("TARGET::p0", "TARGET", "封面目录", [0.0, 1.0, 0.0, 0.0], row_type="chunk", title="目标文", page=1),
                _make_row("TARGET::p1", "TARGET", "正文1", [1.0, 0.0, 0.0, 0.0], row_type="chunk", title="目标文", page=2),
                _make_row("TARGET::p2", "TARGET", "正文2", [1.0, 0.0, 0.0, 0.0], row_type="chunk", title="目标文", page=3),
                _make_row("TARGET::p3", "TARGET", "正文3", [1.0, 0.0, 0.0, 0.0], row_type="chunk", title="目标文", page=4),
                _make_row("TARGET::p4", "TARGET", "正文4", [1.0, 0.0, 0.0, 0.0], row_type="chunk", title="目标文", page=5),
                _make_row("TARGET::p5", "TARGET", "正文5", [1.0, 0.0, 0.0, 0.0], row_type="chunk", title="目标文", page=6),
                _make_row("TARGET::meta", "TARGET", "目标摘要", [0.95, 0.31225, 0.0, 0.0], row_type="meta", title="目标文", page=None),
                # COVER_TWIN 与第 0 块完全相同（旧 limit=1 实现会把它排第一！）
                _make_row("COVER_TWIN::p0", "COVER_TWIN", "另一本封面", [0.0, 1.0, 0.0, 0.0], row_type="chunk", title="封面噪音"),
                # TRUE_SIM 与正文均值 + meta 高度接近
                _make_row("TRUE_SIM::p1", "TRUE_SIM", "同题正文", [0.99, 0.141, 0.0, 0.0], row_type="chunk", title="真正相似文"),
                # wiki 行必须剔除
                _make_row("W1::wiki", "W1", "综合页", [1.0, 0.0, 0.0, 0.0], row_type="wiki", title="综述", page=None),
                # META_ONLY 仅有 meta 行
                _make_row("META_ONLY::meta", "META_ONLY", "仅摘要", [0.0, 0.0, 1.0, 0.0], row_type="meta", title="仅题录", page=None),
                _make_row("META_NEIGHBOR::p1", "META_NEIGHBOR", "匹配仅题录", [0.0, 0.0, 0.99, 0.14], row_type="chunk", title="匹配文"),
            ]
            tbl = db.create_table("chunks", data=rows)
            EI.ensure_scalar_indexes(tbl)
            R.M.update({
                "tbl": tbl,
                "papers": {"TITLE_ONLY": {"key": "TITLE_ONLY", "title": "无向量仅标题"}},
                "wiki": {},
                "statute_status": {},
                "embed": SimpleNamespace(encode=lambda _ts, max_length=256: np.array([[0.0, 0.0, 1.0, 0.0]], dtype=np.float32)),
            })

            with mock.patch.object(R, "_weight_res", return_value=None):
                # 1) 真实文档代表向量应把 TRUE_SIM 排第一，且排除 TARGET 自身与 wiki
                res = R.neighbors("TARGET", topk=3)
                self.assertTrue(res)
                self.assertEqual(res[0]["key"], "TRUE_SIM")
                self.assertNotIn("TARGET", [x["key"] for x in res])
                self.assertNotIn("W1", [x["key"] for x in res])

                # 2) 仅 meta 向量回退
                res_meta = R.neighbors("META_ONLY", topk=2)
                self.assertEqual(res_meta[0]["key"], "META_NEIGHBOR")

                # 3) 表中完全无向量时回退到现场 encode 标题
                res_title = R.neighbors("TITLE_ONLY", topk=2)
                self.assertIn("META_ONLY", [x["key"] for x in res_title])

            # 4) 兼容无 row_type 列的旧表
            legacy_tbl = db.create_table("legacy", data=[
                {"chunk_id": "L1::0", "key": "L1", "text": "a", "title": "旧1", "vector": [0.0, 1.0, 0.0, 0.0]},
                {"chunk_id": "L1::1", "key": "L1", "text": "b", "title": "旧1", "vector": [1.0, 0.0, 0.0, 0.0]},
                {"chunk_id": "L1::2", "key": "L1", "text": "c", "title": "旧1", "vector": [1.0, 0.0, 0.0, 0.0]},
                {"chunk_id": "L2::0", "key": "L2", "text": "d", "title": "旧2", "vector": [0.95, 0.31, 0.0, 0.0]},
            ])
            R.M["tbl"] = legacy_tbl
            with mock.patch.object(R, "_weight_res", return_value=None):
                res_legacy = R.neighbors("L1", topk=2)
                self.assertEqual([x["key"] for x in res_legacy], ["L2"])

    def test_keys_prefilter_prevents_small_scope_crowdout_and_respects_include_wiki(self):
        with tempfile.TemporaryDirectory() as td:
            db = lancedb.connect(td)
            rows = []
            bm25_docs = []
            bm25_ids = []
            # 220 篇高相关干扰文献（会彻底挤爆全局 top-50/150）
            for i in range(220):
                cid = f"DIST_{i}::p1"
                rows.append(_make_row(cid, f"DIST_{i}", "juvenile law diversion juvenile law diversion", [1.0, 0.0, 0.0, 0.0], title=f"干扰{i}"))
                bm25_docs.append(["juvenile", "law", "diversion", "juvenile", "law"])
                bm25_ids.append(cid)
            # 目标小范围文献 SCOPED_1：全局排第 221 位，不靠下推必被挤成 0 条
            rows.append(_make_row("SCOPED_1::p1", "SCOPED_1", "juvenile study notes", [0.4, 0.9165, 0.0, 0.0], title="目标文献"))
            bm25_docs.append(["juvenile", "study", "notes", "extra1", "extra2", "extra3", "extra4"])
            bm25_ids.append("SCOPED_1::p1")
            # 一条 wiki 行
            rows.append(_make_row("WIKI_1::wiki", "WIKI_1", "juvenile law wiki synthesis", [0.99, 0.14, 0.0, 0.0], row_type="wiki", title="综述页", page=None))
            bm25_docs.append(["juvenile", "law", "wiki"])
            bm25_ids.append("WIKI_1::wiki")

            tbl = db.create_table("chunks", data=rows)
            EI.ensure_scalar_indexes(tbl)
            bm = bm25s.BM25()
            bm.index(bm25_docs, show_progress=False)

            R.M.update({
                "tbl": tbl,
                "bm25": bm,
                "bm25_ids": bm25_ids,
                "embed": SimpleNamespace(encode=lambda _ts, max_length=256: np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)),
                "rerank": SimpleNamespace(scores=lambda _q, ts: [1.0] * len(ts)),
                "wiki": {"WIKI_1": {"kind": "concept", "stale": False}},
                "statute_status": {},
                "papers": {},
            })

            # 未限定 keys 时 SCOPED_1 会被 220 篇高分干扰项挤出 top-5
            self.assertNotIn("SCOPED_1::p1", R.dense_search("juvenile law", 5))

            # 限定 keys={"SCOPED_1"} 时 dense 与 bm25 下推均必须准确命中 SCOPED_1
            d_hits = R.dense_search("juvenile law", 5, keys={"SCOPED_1"})
            b_hits = R.bm25_search("juvenile law", 5, keys={"SCOPED_1"})
            self.assertEqual(d_hits, ["SCOPED_1::p1"])
            self.assertEqual(b_hits, ["SCOPED_1::p1"])

            with mock.patch.object(R, "_weight_res", return_value=None):
                scoped = R.search_full("juvenile law", 5, "relevance", keys={"SCOPED_1"})
                self.assertEqual([x["key"] for x in scoped], ["SCOPED_1"])

                # 空 keys 快速返回 []
                self.assertEqual(R.search_full("juvenile law", 5, "relevance", keys=set()), [])

                # keys 含 wiki 时：include_wiki=True 保留，include_wiki=False 剔除
                with_wiki = R.search_full("juvenile law", 5, "relevance", keys={"SCOPED_1", "WIKI_1"}, include_wiki=True)
                self.assertEqual({x["key"] for x in with_wiki}, {"SCOPED_1", "WIKI_1"})
                no_wiki = R.search_full("juvenile law", 5, "relevance", keys={"SCOPED_1", "WIKI_1"}, include_wiki=False)
                self.assertEqual([x["key"] for x in no_wiki], ["SCOPED_1"])

    def test_wiki_batch_upsert_minimizes_versions_and_stale_handle_recovers(self):
        with tempfile.TemporaryDirectory() as td:
            db_dir = Path(td) / "lancedb"
            db = lancedb.connect(str(db_dir))
            tbl = db.create_table("chunks", data=[_make_row("K1::0", "K1", "正文1", [1, 0, 0, 0])])
            for i in range(2, 12):
                tbl.add([_make_row(f"K{i}::0", f"K{i}", f"正文{i}", [1, 0, 0, 0])])

            R.M.update({
                "tbl": tbl,
                "row_count": 11,
                "wiki": {},
                "embed": SimpleNamespace(encode=lambda ts, max_length=512: np.tile(np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32), (len(ts), 1))),
            })

            # 1) 批量写入 5 个新 wiki 页：仅增加 1 个版本（无冗余 delete，合并单次 add）
            v_before = len(tbl.list_versions())
            pages = [(f"wp{i}", f"综述{i}", f"内容{i}", {"title": f"综述{i}", "stale": False}) for i in range(5)]
            with mock.patch.object(R.C, "LANCEDB_DIR", db_dir):
                written = R.index_wiki_pages_batch(pages)
            self.assertEqual(written, 5)
            self.assertEqual(len(tbl.list_versions()), v_before + 1)
            self.assertEqual(R.M["row_count"], 16)

            # 覆盖更新同批 5 页：单次 delete + 单次 add（共 2 个版本，而非 10 个）
            v_before_upd = len(tbl.list_versions())
            with mock.patch.object(R.C, "LANCEDB_DIR", db_dir):
                written2 = R.index_wiki_pages_batch(pages)
            self.assertEqual(written2, 5)
            self.assertEqual(len(tbl.list_versions()), v_before_upd + 2)
            self.assertEqual(R.M["row_count"], 16)

            # 2) 外部连接压缩并删除旧分片后，内存旧句柄查询必须自动 checkout_latest 恢复而不报 os error 2
            db_ext = lancedb.connect(str(db_dir))
            tbl_ext = db_ext.open_table("chunks")
            EI.optimize_lancedb_table(tbl_ext, cleanup_older_than_minutes=0)

            with mock.patch.object(R.C, "LANCEDB_DIR", db_dir):
                recs = R.fetch_records(["K1::0", "wp0::wiki"])
                self.assertEqual(set(recs.keys()), {"K1::0", "wp0::wiki"})
                dhits = R.dense_search("测试", 3, keys={"K1"})
                self.assertEqual(dhits, ["K1::0"])

    def test_large_key_scope_over_200_and_sql_quotes_stay_strictly_scoped(self):
        with tempfile.TemporaryDirectory() as td:
            db = lancedb.connect(td)
            rows = []
            bm25_docs = []
            bm25_ids = []
            for i in range(300):
                cid = f"DIST_{i}::p1"
                rows.append(_make_row(cid, f"DIST_{i}", "juvenile law diversion", [1.0, 0.0, 0.0, 0.0], title=f"干扰{i}"))
                bm25_docs.append(["juvenile", "law", "diversion"])
                bm25_ids.append(cid)
            scoped_keys = {f"SC_{i}" for i in range(215)}
            rows.append(_make_row("SC_0::p1", "SC_0", "juvenile note", [0.6, 0.8, 0.0, 0.0], title="范围内文献"))
            bm25_docs.append(["juvenile", "note", "x", "y", "z"])
            bm25_ids.append("SC_0::p1")
            quote_key = "O'Brien_2024"
            rows.append(_make_row(f"{quote_key}::p1", quote_key, "juvenile quote", [0.95, 0.31, 0.0, 0.0], title="含引号文献"))
            bm25_docs.append(["juvenile", "quote"])
            bm25_ids.append(f"{quote_key}::p1")

            tbl = db.create_table("chunks", data=rows)
            EI.ensure_scalar_indexes(tbl)
            bm = bm25s.BM25()
            bm.index(bm25_docs, show_progress=False)

            meta_bm = bm25s.BM25()
            meta_bm.index(bm25_docs, show_progress=False)
            meta_ids = [r["key"] for r in rows]
            papers = {r["key"]: {"key": r["key"], "title": r["title"], "abstract": r["text"]} for r in rows}

            R.M.update({
                "tbl": tbl,
                "bm25": bm,
                "bm25_ids": bm25_ids,
                "meta_bm25": meta_bm,
                "meta_ids": meta_ids,
                "papers": papers,
                "embed": SimpleNamespace(encode=lambda _ts, max_length=256: np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)),
                "rerank": SimpleNamespace(scores=lambda _q, ts: [1.0] * len(ts)),
                "wiki": {},
                "statute_status": {},
            })

            # >200 keys：bm25_search 与 search_light 仍通过 weight_mask 精准命中 SC_0，绝不返回范围外干扰项
            b_hits = R.bm25_search("juvenile", 5, keys=scoped_keys)
            self.assertEqual(b_hits, ["SC_0::p1"])
            with mock.patch.object(R, "_weight_res", return_value=None):
                l_hits = R.search_light("juvenile", 5, "relevance", keys=scoped_keys)
                self.assertEqual([x["key"] for x in l_hits], ["SC_0"])

            # >200 keys：dense_search 绝不返回范围外文献（且在 overfetch 内应命中 SC_0）
            d_hits = R.dense_search("juvenile", 50, keys=scoped_keys)
            self.assertEqual(d_hits, ["SC_0::p1"])

            # 含 SQL 单引号的 key 必须安全转义
            self.assertEqual(R.dense_search("juvenile", 5, keys={quote_key}), [f"{quote_key}::p1"])
            with mock.patch.object(R, "_weight_res", return_value=None):
                nb = R.neighbors(quote_key, topk=3)
                self.assertTrue(nb)
                self.assertNotIn(quote_key, [x["key"] for x in nb])

    def test_wiki_batch_dedup_cooldown_and_wiki_only_stale_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            db_dir = Path(td) / "lancedb"
            db = lancedb.connect(str(db_dir))
            base = _make_row("K0::0", "K0", "正文", [1, 0, 0, 0])
            tbl = db.create_table("chunks", data=[base])
            R.M.update({
                "tbl": tbl,
                "row_count": 1,
                "wiki": {},
                "embed": SimpleNamespace(encode=lambda ts, max_length=512: np.tile(np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32), (len(ts), 1))),
            })

            # 1) 同批重复 page_id 必须去重保留最后一条，绝不写双行
            written = R.index_wiki_pages_batch([
                ("wp_dup", "旧标题", "旧正文", {"title": "旧标题", "kind": "concept"}),
                ("wp_dup", "新标题", "新正文", {"title": "新标题", "kind": "concept"}),
            ])
            self.assertEqual(written, 1)
            dup_rows = tbl.search(None).where("chunk_id = 'wp_dup::wiki'").select(["chunk_id", "title"]).to_list()
            self.assertEqual(len(dup_rows), 1)
            self.assertEqual(dup_rows[0]["title"], "新标题")
            self.assertEqual(R.M["row_count"], 2)

            # 2) _maybe_optimize_wiki_table 必须读 tbl 自身路径并受冷却期保护（防 5 分钟窗口压缩风暴）
            for i in range(1, 205):
                tbl.add([_make_row(f"B{i}::0", f"B{i}", f"块{i}", [0, 1, 0, 0])])
            self.assertTrue(R._maybe_optimize_wiki_table())
            self.assertFalse(R._maybe_optimize_wiki_table())

            # 3) _search_wiki_only_loaded 稠密召回在外部压缩删除旧分片后自动刷新恢复
            db_ext = lancedb.connect(str(db_dir))
            tbl_ext = db_ext.open_table("chunks")
            tbl_ext.add([_make_row("wp_extra::wiki", "wp_extra", "额外综述", [0, 1, 0, 0], row_type="wiki", title="额外综述", page=None)])
            EI.optimize_lancedb_table(tbl_ext, cleanup_older_than_minutes=0)
            with mock.patch.object(R, "_scan_where", return_value=[]):
                # 跳过 _scan_where 预先刷新，直接迫使 _search_wiki_only_loaded 内的稠密召回撞上过期句柄
                hits = R._search_wiki_only_loaded("completely_unrelated_english_tokens", 3)
            self.assertIn("wp_dup", [h["page_id"] for h in hits])

    def test_concurrent_live_readers_survive_external_compaction(self):
        with tempfile.TemporaryDirectory() as td:
            db_dir = Path(td) / "lancedb"
            db = lancedb.connect(str(db_dir))
            rows, docs, ids = [], [], []
            for i in range(30):
                cid = f"K{i}::p1"
                rows.append(_make_row(cid, f"K{i}", f"juvenile law doc {i}", [1.0, 0.05 * (i % 4), 0.0, 0.0], title=f"文{i}"))
                docs.append(["juvenile", "law", "doc", str(i)])
                ids.append(cid)
            tbl = db.create_table("chunks", data=rows)
            EI.ensure_scalar_indexes(tbl)
            bm = bm25s.BM25()
            bm.index(docs, show_progress=False)

            R.M.update({
                "tbl": tbl,
                "bm25": bm,
                "bm25_ids": ids,
                "papers": {},
                "wiki": {},
                "statute_status": {},
                "embed": SimpleNamespace(encode=lambda _ts, max_length=256: np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)),
                "rerank": SimpleNamespace(scores=lambda _q, ts: [1.0] * len(ts)),
            })

            errors = []
            stop = threading.Event()
            done_reads = {"n": 0}

            def reader():
                while not stop.is_set():
                    try:
                        res = R.search_full("juvenile law", 3, "relevance", keys={"K1", "K2", "K3"})
                        if not res:
                            errors.append(AssertionError("scoped search returned empty"))
                            break
                        nb = R._neighbors_loaded("K1", topk=2)
                        if not nb:
                            errors.append(AssertionError("neighbors returned empty"))
                            break
                        done_reads["n"] += 1
                    except Exception as exc:
                        errors.append(exc)
                        break

            def compactor():
                db_ext = lancedb.connect(str(db_dir))
                t_ext = db_ext.open_table("chunks")
                for rnd in range(5):
                    try:
                        for j in range(4):
                            t_ext.add([_make_row(f"E{rnd}_{j}::p1", f"E{rnd}_{j}", "extra", [0.0, 1.0, 0.0, 0.0])])
                        EI.optimize_lancedb_table(t_ext, cleanup_older_than_minutes=0)
                        time.sleep(0.015)
                    except Exception as exc:
                        errors.append(exc)
                        break

            with mock.patch.object(R, "_weight_res", return_value=None):
                threads = [threading.Thread(target=reader) for _ in range(3)]
                ct = threading.Thread(target=compactor)
                for t in threads:
                    t.start()
                ct.start()
                ct.join()
                stop.set()
                for t in threads:
                    t.join()

            self.assertEqual(errors, [])
            self.assertGreater(done_reads["n"], 0)


if __name__ == "__main__":
    unittest.main()
