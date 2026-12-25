# -*- coding: utf-8 -*-
"""index_semantic 单元测试：无新增时跳过 BM25 重建、原子目录切换、--force-bm25、压缩治理与删除清理。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import embed_index as EI  # noqa: E402
import index_semantic as IS  # noqa: E402
import upgrade_health as UH  # noqa: E402


class _FakeEmbedder:
    def __init__(self, val=0.25):
        self.val = val
        self.calls = 0

    def encode(self, texts, batch_size=64, max_length=512):
        self.calls += 1
        return np.full((len(texts), 8), self.val, dtype=np.float32)


class IndexSemanticTests(unittest.TestCase):
    def _make_env(self, root: Path):
        lancedb_dir = root / "lancedb"
        bm25_dir = root / "bm25"
        state_dir = root / "state"
        meta_dir = root / "meta"
        for d in (lancedb_dir, bm25_dir, state_dir, meta_dir):
            d.mkdir(parents=True, exist_ok=True)
        papers_jsonl = meta_dir / "papers.jsonl"
        meta_embedded = state_dir / "meta_embedded.txt"
        manifest = root / "index_manifest.json"
        manifest.write_text(json.dumps({
            "index_contract_schema": UH.INDEX_CONTRACT_SCHEMA,
            "index_contracts": dict(UH.CURRENT_INDEX_CONTRACTS),
        }), encoding="utf-8")
        return {
            "lancedb_dir": lancedb_dir,
            "bm25_dir": bm25_dir,
            "state_dir": state_dir,
            "papers_jsonl": papers_jsonl,
            "meta_embedded": meta_embedded,
            "manifest": manifest,
        }

    def _write_papers(self, path: Path, items):
        lines = [json.dumps(it, ensure_ascii=False) for it in items]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _patch_env(self, env):
        return [
            mock.patch.object(IS.C, "LANCEDB_DIR", env["lancedb_dir"]),
            mock.patch.object(IS.C, "BM25_DIR", env["bm25_dir"]),
            mock.patch.object(IS.C, "STATE", env["state_dir"]),
            mock.patch.object(IS.C, "PAPERS_JSONL", env["papers_jsonl"]),
            mock.patch.object(IS.C, "META_EMBEDDED", env["meta_embedded"]),
            mock.patch.object(IS.C, "INDEX_MANIFEST", env["manifest"]),
            mock.patch("settings.is_api", return_value=False),
            mock.patch("settings.backend", return_value="local"),
            mock.patch("settings.embedding_identity", return_value="local:bge-m3"),
        ]

    def test_noop_skips_bm25_and_force_or_missing_rebuilds_atomically(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            papers = [
                {"key": "K1", "stem": "K1", "title": "少年司法分流研究",
                 "text": "少年司法分流研究 附条件不起诉 实证分析", "abstract": "摘要一", "year": "2024"},
                {"key": "K2", "stem": "K2", "title": "未成年人观护制度",
                 "text": "未成年人观护制度 社会调查 帮教", "abstract": "摘要二", "year": "2025"},
            ]
            self._write_papers(env["papers_jsonl"], papers)

            patches = self._patch_env(env)
            for p in patches:
                p.start()
            try:
                fake = _FakeEmbedder(0.25)
                with mock.patch("embedder.get_embedder", return_value=fake):
                    IS.main(batch=2)

                self.assertEqual(fake.calls, 1)
                ids_path = env["bm25_dir"] / "bm25_ids.json"
                self.assertTrue(ids_path.exists())
                self.assertEqual(set(json.loads(ids_path.read_text(encoding="utf-8"))), {"K1::meta", "K2::meta"})

                # 验证标量索引已建立且无残留临时目录
                health = EI.inspect_lancedb_health(env["lancedb_dir"])
                self.assertEqual(health["row_count"], 2)
                self.assertEqual(health["missing_scalar_indexes"], [])
                tmp_leftovers = [p.name for p in root.iterdir() if ".tmp." in p.name or ".old." in p.name]
                self.assertEqual(tmp_leftovers, [])

                # 2) 无新增且 BM25 已覆盖全表：严禁重建 BM25，也不加载嵌入器
                sentinel = env["bm25_dir"] / "keep_sentinel.txt"
                sentinel.write_text("stay", encoding="utf-8")
                with mock.patch("embedder.get_embedder") as get_emb, \
                        mock.patch("bm25s.BM25") as mock_bm25:
                    IS.main(batch=2)
                get_emb.assert_not_called()
                mock_bm25.assert_not_called()
                self.assertTrue(sentinel.exists())

                # 3) 显式 --force-bm25：即使无新增也强制原子重建 BM25（哨兵文件被新目录替换掉）
                IS.main(batch=2, force_bm25=True)
                self.assertFalse(sentinel.exists())
                self.assertEqual(set(json.loads(ids_path.read_text(encoding="utf-8"))), {"K1::meta", "K2::meta"})

                # 4) bm25_ids.json 缺失时即使无新增也会自动补建
                ids_path.unlink()
                IS.main(batch=2)
                self.assertTrue(ids_path.exists())
                self.assertEqual(set(json.loads(ids_path.read_text(encoding="utf-8"))), {"K1::meta", "K2::meta"})
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_atomic_bm25_failure_preserves_existing_bm25_and_cleans_temp_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            papers = [
                {"key": "K1", "stem": "K1", "title": "测试一", "text": "测试一 正文", "year": "2024"},
            ]
            self._write_papers(env["papers_jsonl"], papers)

            patches = self._patch_env(env)
            for p in patches:
                p.start()
            try:
                with mock.patch("embedder.get_embedder", return_value=_FakeEmbedder(0.2)):
                    IS.main(batch=2)
                ids_path = env["bm25_dir"] / "bm25_ids.json"
                original_ids = ids_path.read_text(encoding="utf-8")

                # 强制重建期间模拟 bm25s.save 崩溃：原 BM25 目录必须完好且无 .tmp 残留
                with mock.patch("bm25s.BM25.save", side_effect=RuntimeError("simulated disk full")):
                    with self.assertRaises(RuntimeError):
                        IS.main(batch=2, force_bm25=True)

                self.assertEqual(ids_path.read_text(encoding="utf-8"), original_ids)
                leftovers = [p.name for p in root.iterdir() if ".tmp." in p.name or ".old." in p.name]
                self.assertEqual(leftovers, [])
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_noop_compacts_when_lancedb_versions_high_without_rebuilding_bm25(self):
        import lancedb

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            papers = [
                {"key": f"K{i}", "stem": f"K{i}", "title": f"论文{i}", "text": f"正文 {i}", "year": "2024"}
                for i in range(60)
            ]
            self._write_papers(env["papers_jsonl"], papers)

            patches = self._patch_env(env)
            for p in patches:
                p.start()
            try:
                # 构造 60 个历史版本，且全部已标记 meta_embedded 且 BM25 已覆盖全表
                db = lancedb.connect(str(env["lancedb_dir"]))
                import pyarrow as pa
                first_row = IS.meta_row(papers[0], [0.1] * 8)
                t = pa.Table.from_pylist([first_row])
                ns = t.schema.set(t.schema.get_field_index("page"), pa.field("page", pa.int64()))
                tbl = db.create_table(IS.C.TABLE_NAME, data=t.cast(ns), mode="overwrite")
                for p in papers[1:]:
                    tbl.add([IS.meta_row(p, [0.1] * 8)])
                env["meta_embedded"].write_text("\n".join(p["stem"] for p in papers) + "\n", encoding="utf-8")
                import bm25s
                bm = bm25s.BM25()
                bm.index([["论文", str(i)] for i in range(60)], show_progress=False)
                EI.save_bm25_atomic(bm, [f"K{i}::meta" for i in range(60)], env["bm25_dir"])
                before = EI.inspect_lancedb_health(env["lancedb_dir"])
                self.assertGreaterEqual(before["version_count"], 50)

                with mock.patch("bm25s.BM25") as mock_bm25:
                    IS.main(batch=32)

                mock_bm25.assert_not_called()
                after = EI.inspect_lancedb_health(env["lancedb_dir"])
                self.assertLessEqual(after["version_count"], 3)
                self.assertEqual(after["missing_scalar_indexes"], [])
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_corrupt_or_mismatched_bm25_triggers_rebuild_even_on_noop(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            papers = [
                {"key": "K1", "stem": "K1", "title": "少年司法", "text": "少年司法 保护", "year": "2024"},
                {"key": "K2", "stem": "K2", "title": "程序正义", "text": "程序正义 审查", "year": "2025"},
            ]
            self._write_papers(env["papers_jsonl"], papers)

            patches = self._patch_env(env)
            for p in patches:
                p.start()
            try:
                with mock.patch("embedder.get_embedder", return_value=_FakeEmbedder(0.25)):
                    IS.main(batch=2)
                ids_path = env["bm25_dir"] / "bm25_ids.json"
                vocab_path = env["bm25_dir"] / "vocab.index.json"
                self.assertTrue(vocab_path.exists())

                # 1) 仅删除 vocab.index.json（bm25_ids.json 仍在且行数一致）：必须检测出缺失并重建
                vocab_path.unlink()
                IS.main(batch=2)
                self.assertTrue(vocab_path.exists())

                # 2) bm25_ids.json 行数碰巧与表相等但 ID 已漂移：必须检测出不一致并重建
                ids_path.write_text(json.dumps(["WRONG1::meta", "WRONG2::meta"]), encoding="utf-8")
                IS.main(batch=2)
                self.assertEqual(
                    set(json.loads(ids_path.read_text(encoding="utf-8"))),
                    {"K1::meta", "K2::meta"},
                )
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_purge_deleted_rebuilds_bm25_even_with_no_new_papers(self):
        import lancedb

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = self._make_env(root)
            papers = [
                {"key": f"K{i}", "stem": f"K{i}", "title": f"论文{i}", "text": f"正文 {i}", "year": "2024"}
                for i in range(4)
            ]
            self._write_papers(env["papers_jsonl"], papers)

            patches = self._patch_env(env)
            for p in patches:
                p.start()
            try:
                with mock.patch("embedder.get_embedder", return_value=_FakeEmbedder(0.25)):
                    IS.main(batch=4)
                ids_path = env["bm25_dir"] / "bm25_ids.json"
                self.assertEqual(len(json.loads(ids_path.read_text(encoding="utf-8"))), 4)

                # 从 papers.jsonl 中移除 1 篇（未超过半数安全阈值）
                self._write_papers(env["papers_jsonl"], papers[:3])
                # 模拟 folder_ingest._purge_db_rows 删除 K3
                def fake_purge_db(gone):
                    db = lancedb.connect(str(env["lancedb_dir"]))
                    t = db.open_table(IS.C.TABLE_NAME)
                    t.delete(IS.key_predicate(gone))

                with mock.patch("folder_ingest._purge_db_rows", side_effect=fake_purge_db), \
                        mock.patch("folder_ingest._purge_key_artifacts"):
                    IS.main(batch=4)

                remaining = set(json.loads(ids_path.read_text(encoding="utf-8")))
                self.assertEqual(remaining, {"K0::meta", "K1::meta", "K2::meta"})
            finally:
                for p in reversed(patches):
                    p.stop()


if __name__ == "__main__":
    unittest.main()
