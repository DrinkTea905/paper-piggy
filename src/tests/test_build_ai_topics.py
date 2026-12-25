# -*- coding: utf-8 -*-
"""build_ai_topics 单元测试：代表向量均值汇聚、wiki 排除、KMeans 聚类边界、停用词/中文加权、人工命名保留与落盘格式。"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import lancedb
import numpy as np
import pyarrow as pa

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import build_ai_topics as BA  # noqa: E402
import textutil as TU  # noqa: E402


def _create_vector_table(lancedb_dir: Path, table_name: str, rows, dim: int):
    """在临时 LanceDB 目录写入带固定维度 float32 向量列的表。"""
    schema = pa.schema([
        pa.field("chunk_id", pa.string()),
        pa.field("key", pa.string()),
        pa.field("vector", pa.list_(pa.float32(), dim)),
    ])
    cids = [r["chunk_id"] for r in rows]
    keys = [r["key"] for r in rows]
    vecs = [[float(x) for x in r["vector"]] for r in rows]
    tbl_data = pa.table({
        "chunk_id": pa.array(cids, type=pa.string()),
        "key": pa.array(keys, type=pa.string()),
        "vector": pa.array(vecs, type=pa.list_(pa.float32(), dim)),
    }, schema=schema)
    db = lancedb.connect(str(lancedb_dir))
    return db.create_table(table_name, data=tbl_data, mode="overwrite")


class BuildAiTopicsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.lancedb_dir = self.root / "lancedb"
        self.categories_dir = self.root / "categories"
        self.papers_jsonl = self.root / "papers.jsonl"
        self.lancedb_dir.mkdir(parents=True, exist_ok=True)

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        # 避免本测试在未初始化 jieba 的进程里把 textutil._inited 永久置 True，污染后续测试
        self._prev_jieba_inited = TU._inited
        self.addCleanup(self._restore_jieba_state)
        self.stack.enter_context(mock.patch.object(BA.C, "LANCEDB_DIR", self.lancedb_dir))
        self.stack.enter_context(mock.patch.object(BA.C, "CATEGORIES_DIR", self.categories_dir))
        self.stack.enter_context(mock.patch.object(BA.C, "PAPERS_JSONL", self.papers_jsonl))
        self.stack.enter_context(mock.patch.object(BA.C, "TABLE_NAME", "chunks"))
        self.stack.enter_context(mock.patch.object(BA.C, "LEGAL_DICT", self.root / "no_dict.txt"))

    def _restore_jieba_state(self):
        if not self._prev_jieba_inited:
            TU._inited = False

    def _write_papers(self, items):
        text = "\n".join(json.dumps(it, ensure_ascii=False) for it in items)
        self.papers_jsonl.write_text(text + ("\n" if text else ""), encoding="utf-8")

    def _run(self, argv=(), dim=8):
        buf = io.StringIO()
        with mock.patch.object(BA.C, "EMBED_DIM", dim), \
                mock.patch.object(sys, "argv", ["build_ai_topics.py"] + list(argv)), \
                mock.patch.object(sys, "stdout", buf):
            BA.main()
        return buf.getvalue()

    def test_mean_pooling_excludes_wiki_and_persists_schema(self):
        dim = 8
        # 刻意设计两组中心 [1, 0, ...] 与 [3.5, 0, ...]：
        # P1 有 3 块向量（[1.5,0], [0.9,0], [0.6,0]），均值=[1.0, 0] 属于 A 簇，
        # 若代码漏除以块数，求和=[3.0, 0] 会落入 B 簇；再附带极端 ::wiki 干扰行验证必须被排除。
        cluster_a = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        cluster_b = [3.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        rows = [
            {"chunk_id": "P1::c1", "key": "P1", "vector": [1.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "P1::c2", "key": "P1", "vector": [0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "P1::c3", "key": "P1", "vector": [0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "P1::wiki", "key": "P1", "vector": [500.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "P2::meta", "key": "P2", "vector": cluster_a},
            {"chunk_id": "P3::meta", "key": "P3", "vector": [1.05, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "P4::meta", "key": "P4", "vector": cluster_b},
            {"chunk_id": "P5::meta", "key": "P5", "vector": [3.45, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
            # 仅存在 wiki 行的页面不得进入主题聚类
            {"chunk_id": "WIKI_ONLY::wiki", "key": "WIKI_ONLY", "vector": cluster_b},
        ]
        _create_vector_table(self.lancedb_dir, "chunks", rows, dim=dim)
        self._write_papers([
            {"key": "P1", "title": "少年司法分流考察", "keywords": "附条件不起诉 社会调查"},
            {"key": "P2", "title": "少年司法观护体系", "keywords": "附条件不起诉 帮教"},
            {"key": "P3", "title": "附条件不起诉实证", "keywords": "少年司法 检察机关"},
            {"key": "P4", "title": "数字平台垄断规制", "keywords": "反垄断 算法共谋"},
            {"key": "P5", "title": "平台经济反垄断审查", "keywords": "反垄断 数据合规"},
        ])

        from sklearn.cluster import KMeans as RealKMeans
        captured_X = []

        class _SpyKMeans(RealKMeans):
            def fit(self, X, *a, **kw):
                captured_X.append(X.copy())
                return super().fit(X, *a, **kw)

        with mock.patch("sklearn.cluster.KMeans", _SpyKMeans):
            self._run(["--k", "2"], dim=dim)

        # 验证传入 KMeans 的代表向量矩阵精确做过均值汇聚（float32，共 5 篇，P1 均值=[1,0,...]）
        self.assertEqual(len(captured_X), 1)
        X = captured_X[0]
        self.assertEqual(X.shape, (5, dim))
        self.assertEqual(X.dtype, np.float32)
        self.assertTrue(np.allclose(X[0], cluster_a, atol=1e-6))

        outf = self.categories_dir / "ai_topics.json"
        self.assertTrue(outf.exists())
        raw_text = outf.read_text(encoding="utf-8")
        # 确认中文原文落盘（ensure_ascii=False，无 \uXXXX 转义）
        self.assertNotIn("\\u", raw_text)
        self.assertIn("反垄断", raw_text)
        data = json.loads(raw_text)

        self.assertEqual(set(data.keys()), {"topics", "manual_names", "by_key", "k", "updated_at"})
        self.assertEqual(data["k"], 2)
        self.assertEqual(data["manual_names"], {})
        self.assertRegex(data["updated_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        # WIKI_ONLY 必须被排除，且 P1 与 P2/P3 同簇
        self.assertNotIn("WIKI_ONLY", data["by_key"])
        self.assertEqual(set(data["by_key"].keys()), {"P1", "P2", "P3", "P4", "P5"})
        self.assertEqual(data["by_key"]["P1"], data["by_key"]["P2"])
        self.assertEqual(data["by_key"]["P2"], data["by_key"]["P3"])
        self.assertEqual(data["by_key"]["P4"], data["by_key"]["P5"])
        self.assertNotEqual(data["by_key"]["P1"], data["by_key"]["P4"])

        # 按簇大小降序排列，且 size/keys/by_key 完全一致
        topics = data["topics"]
        self.assertEqual([t["size"] for t in topics], [3, 2])
        for t in topics:
            self.assertEqual(t["size"], len(t["keys"]))
            for k in t["keys"]:
                self.assertEqual(data["by_key"][k], t["id"])

    def test_multi_batch_accumulation_across_2048_boundary(self):
        # 构造超过 2048 行的表，使 P_SPLIT 的两块跨越多个 Arrow batch，验证跨批均值汇聚
        dim = 2
        rows = [{"chunk_id": "P_SPLIT::c1", "key": "P_SPLIT", "vector": [2.0, 0.0]}]
        for i in range(2100):
            rows.append({"chunk_id": f"FILL_{i % 3}::c{i}", "key": f"FILL_{i % 3}", "vector": [0.0, float(i % 3 + 1)]})
        rows.append({"chunk_id": "P_SPLIT::c2", "key": "P_SPLIT", "vector": [0.0, 4.0]})
        rows.append({"chunk_id": "P_SPLIT::wiki", "key": "P_SPLIT", "vector": [999.0, 999.0]})

        _create_vector_table(self.lancedb_dir, "chunks", rows, dim=dim)
        self._write_papers([
            {"key": "P_SPLIT", "title": "跨批次文献", "keywords": "聚类"},
            {"key": "FILL_0", "title": "填充文献零", "keywords": ""},
            {"key": "FILL_1", "title": "填充文献一", "keywords": ""},
            {"key": "FILL_2", "title": "填充文献二", "keywords": ""},
        ])

        captured_X = []

        class _CaptureKMeans:
            def __init__(self, n_clusters, n_init=8, random_state=42):
                self.n_clusters = n_clusters

            def fit(self, X):
                captured_X.append(X.copy())
                self.labels_ = np.arange(len(X)) % self.n_clusters
                return self

        with mock.patch("sklearn.cluster.KMeans", _CaptureKMeans):
            self._run(["--k", "2"], dim=dim)

        self.assertEqual(len(captured_X), 1)
        X = captured_X[0]
        self.assertEqual(X.shape, (4, dim))
        # P_SPLIT 是首个出现的 key，跨批均值 = ([2,0] + [0,4]) / 2 = [1.0, 2.0]
        self.assertTrue(np.allclose(X[0], [1.0, 2.0], atol=1e-6))

    def test_stopwords_chinese_priority_top3_cap_and_fallback_topic_name(self):
        dim = 4
        rows = [
            {"chunk_id": "A1::meta", "key": "A1", "vector": [1.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "A2::meta", "key": "A2", "vector": [0.99, 0.01, 0.0, 0.0]},
            {"chunk_id": "A3::meta", "key": "A3", "vector": [0.98, 0.02, 0.0, 0.0]},
            {"chunk_id": "B1::meta", "key": "B1", "vector": [0.0, 1.0, 0.0, 0.0]},
        ]
        _create_vector_table(self.lancedb_dir, "chunks", rows, dim=dim)
        # B1 故意不在 papers.jsonl 中；包含空行、keywords=None、大量中英文停用词与 5+ 有效词（测 top-3 截断）
        lines = [
            "",
            json.dumps({
                "key": "A1",
                "title": "中国 我国 研究 制度 问题 分析 构建 完善 法 study legal analysis the",
                "keywords": "未成年人 diversion diversion 矫治 监护",
            }, ensure_ascii=False),
            "   ",
            json.dumps({
                "key": "A2",
                "title": "实证 考察 路径 机制 基于 影响 关系 review research law social public",
                "keywords": "未成年人 diversion probation 检察机关",
            }, ensure_ascii=False),
            json.dumps({
                "key": "A3",
                "keywords": None,  # 缺失 title 且 keywords 为 None，不应崩
            }, ensure_ascii=False),
        ]
        self.papers_jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")

        self._run(["--k", "2"], dim=dim)
        data = json.loads((self.categories_dir / "ai_topics.json").read_text(encoding="utf-8"))
        by_id = {t["id"]: t for t in data["topics"]}

        cluster_a = by_id[data["by_key"]["A1"]]
        cluster_b = by_id[data["by_key"]["B1"]]

        # 中文词权重加倍：未成年人 出现 2 次得 4 分，高于出现 3 次但权重 1x 的 diversion(3 分)；且最多取前 3 词
        parts = cluster_a["name"].split(" · ")
        self.assertLessEqual(len(parts), 3)
        self.assertEqual(parts[0], "未成年人")
        self.assertIn("diversion", parts)
        for stop in ("研究", "制度", "问题", "中国", "我国", "study", "legal", "analysis", "law"):
            self.assertNotIn(stop, parts)
        self.assertTrue(all(len(p) >= 2 for p in parts))

        # 缺失题录的簇应退回 "主题{id+1}"
        self.assertEqual(cluster_b["name"], f"主题{cluster_b['id'] + 1}")

    def test_adaptive_k_and_clamping_boundaries(self):
        dim = 4
        # 1) 仅 1 篇文献：自适应 k 被夹紧到 1
        _create_vector_table(
            self.lancedb_dir, "chunks",
            [{"chunk_id": "ONLY::meta", "key": "ONLY", "vector": [1.0, 0.0, 0.0, 0.0]}],
            dim=dim,
        )
        self._write_papers([{"key": "ONLY", "title": "未成年人保护法评注", "keywords": "监护"}])
        self._run([], dim=dim)
        data1 = json.loads((self.categories_dir / "ai_topics.json").read_text(encoding="utf-8"))
        self.assertEqual(data1["k"], 1)
        self.assertEqual(len(data1["topics"]), 1)
        self.assertEqual(data1["topics"][0]["keys"], ["ONLY"])

        # 1b) 2 篇文献且默认 --k 0：2 // 15 == 0 -> or 2 -> k=2
        rows2 = [
            {"chunk_id": "TWO0::meta", "key": "TWO0", "vector": [1.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "TWO1::meta", "key": "TWO1", "vector": [0.0, 1.0, 0.0, 0.0]},
        ]
        _create_vector_table(self.lancedb_dir, "chunks", rows2, dim=dim)
        self._write_papers([{"key": "TWO0", "title": "甲篇", "keywords": ""}, {"key": "TWO1", "title": "乙篇", "keywords": ""}])
        self._run([], dim=dim)
        data2 = json.loads((self.categories_dir / "ai_topics.json").read_text(encoding="utf-8"))
        self.assertEqual(data2["k"], 2)

        # 1c) 20 篇文献且默认 --k 0：20 // 15 == 1 -> max(2, 1) == 2（命中下限夹紧分支）
        rows20 = [
            {"chunk_id": f"M{i}::meta", "key": f"M{i}",
             "vector": [float(i % 2 == 0), float(i % 2 == 1), 0.01 * i, 0.0]}
            for i in range(20)
        ]
        _create_vector_table(self.lancedb_dir, "chunks", rows20, dim=dim)
        self._write_papers([{"key": f"M{i}", "title": f"文献{i}", "keywords": ""} for i in range(20)])
        self._run([], dim=dim)
        data20 = json.loads((self.categories_dir / "ai_topics.json").read_text(encoding="utf-8"))
        self.assertEqual(data20["k"], 2)

        # 2) 3 篇文献但 --k 10（大于篇数）：夹紧到 3
        rows3 = [
            {"chunk_id": f"K{i}::meta", "key": f"K{i}", "vector": [float(i == j) for j in range(dim)]}
            for i in range(3)
        ]
        _create_vector_table(self.lancedb_dir, "chunks", rows3, dim=dim)
        self._write_papers([{"key": f"K{i}", "title": f"专题{i}", "keywords": ""} for i in range(3)])
        self._run(["--k", "10"], dim=dim)
        data3 = json.loads((self.categories_dir / "ai_topics.json").read_text(encoding="utf-8"))
        self.assertEqual(data3["k"], 3)

        # 3) 45 篇文献且默认 --k 0：45 // 15 == 3
        rows45 = [
            {"chunk_id": f"D{i}::meta", "key": f"D{i}",
             "vector": [float(i % 3 == 0), float(i % 3 == 1), float(i % 3 == 2), 0.01 * i]}
            for i in range(45)
        ]
        _create_vector_table(self.lancedb_dir, "chunks", rows45, dim=dim)
        self._write_papers([{"key": f"D{i}", "title": f"判例研究{i}", "keywords": "法学"} for i in range(45)])
        self._run([], dim=dim)
        data45 = json.loads((self.categories_dir / "ai_topics.json").read_text(encoding="utf-8"))
        self.assertEqual(data45["k"], 3)

        # 4) 负 --k 回退到自适应逻辑（45 篇 -> 3）
        self._run(["--k", "-5"], dim=dim)
        data_neg = json.loads((self.categories_dir / "ai_topics.json").read_text(encoding="utf-8"))
        self.assertEqual(data_neg["k"], 3)

    def test_adaptive_k_caps_at_24_for_large_corpus(self):
        dim = 4
        n = 400
        rows = [
            {"chunk_id": f"L{i}::meta", "key": f"L{i}", "vector": [float(i % 4 == j) for j in range(dim)]}
            for i in range(n)
        ]
        _create_vector_table(self.lancedb_dir, "chunks", rows, dim=dim)
        self._write_papers([{"key": f"L{i}", "title": "刑法总论", "keywords": ""} for i in range(n)])

        seen_k = []

        class _StubKMeans:
            def __init__(self, n_clusters, n_init=8, random_state=42):
                seen_k.append(n_clusters)
                self.n_clusters = n_clusters

            def fit(self, X):
                self.labels_ = np.arange(len(X)) % self.n_clusters
                return self

        with mock.patch("sklearn.cluster.KMeans", _StubKMeans):
            self._run([], dim=dim)

        self.assertEqual(seen_k, [24])
        data = json.loads((self.categories_dir / "ai_topics.json").read_text(encoding="utf-8"))
        self.assertEqual(data["k"], 24)

    def test_manual_names_preserved_and_corrupted_existing_file_recovers(self):
        dim = 4
        rows = [
            {"chunk_id": "P1::meta", "key": "P1", "vector": [1.0, 0.0, 0.0, 0.0]},
            {"chunk_id": "P2::meta", "key": "P2", "vector": [0.0, 1.0, 0.0, 0.0]},
        ]
        _create_vector_table(self.lancedb_dir, "chunks", rows, dim=dim)
        self._write_papers([
            {"key": "P1", "title": "未成年人司法保护", "keywords": ""},
            {"key": "P2", "title": "行政许可审查标准", "keywords": ""},
        ])

        self.categories_dir.mkdir(parents=True, exist_ok=True)
        outf = self.categories_dir / "ai_topics.json"
        manual = {
            "0": {"name": "人工命名·核心专题", "desc": "由研究者手动归类"},
            "1": {"name": "", "desc": "只补描述不改名"},
        }
        outf.write_text(json.dumps({"manual_names": manual}, ensure_ascii=False), encoding="utf-8")

        self._run(["--k", "2"], dim=dim)
        data = json.loads(outf.read_text(encoding="utf-8"))
        by_id = {t["id"]: t for t in data["topics"]}
        self.assertEqual(by_id[0]["name"], "人工命名·核心专题")
        self.assertEqual(by_id[0]["desc"], "由研究者手动归类")
        self.assertNotEqual(by_id[1]["name"], "")
        self.assertEqual(by_id[1]["desc"], "只补描述不改名")
        self.assertEqual(data["manual_names"], manual)

        # 原 ai_topics.json 含 manual_names=null 或单条为 null 时也能安全兜底
        outf.write_text(json.dumps({"manual_names": None}, ensure_ascii=False), encoding="utf-8")
        self._run(["--k", "2"], dim=dim)
        self.assertEqual(json.loads(outf.read_text(encoding="utf-8"))["manual_names"], {})

        outf.write_text(json.dumps({"manual_names": {"0": None}}, ensure_ascii=False), encoding="utf-8")
        self._run(["--k", "2"], dim=dim)
        self.assertEqual(json.loads(outf.read_text(encoding="utf-8"))["k"], 2)

        # 原 ai_topics.json 损坏时应忽略旧手工表并成功重写
        outf.write_text("{corrupt json", encoding="utf-8")
        self._run(["--k", "2"], dim=dim)
        recovered = json.loads(outf.read_text(encoding="utf-8"))
        self.assertEqual(recovered["manual_names"], {})
        self.assertEqual(recovered["k"], 2)

    def test_empty_or_wiki_only_table_raises_value_error(self):
        dim = 4
        self._write_papers([])

        # 空表
        _create_vector_table(self.lancedb_dir, "chunks", [], dim=dim)
        with self.assertRaises(ValueError):
            self._run([], dim=dim)

        # 全是 ::wiki 行
        _create_vector_table(
            self.lancedb_dir, "chunks",
            [{"chunk_id": "W1::wiki", "key": "W1", "vector": [1.0, 0.0, 0.0, 0.0]}],
            dim=dim,
        )
        with self.assertRaises(ValueError):
            self._run([], dim=dim)

    def test_missing_papers_jsonl_raises_file_not_found(self):
        dim = 4
        _create_vector_table(
            self.lancedb_dir, "chunks",
            [{"chunk_id": "P1::meta", "key": "P1", "vector": [1.0, 0.0, 0.0, 0.0]}],
            dim=dim,
        )
        # 故意不创建 papers.jsonl
        with self.assertRaises(FileNotFoundError):
            self._run(["--k", "1"], dim=dim)
        self.assertFalse((self.categories_dir / "ai_topics.json").exists())

    def test_missing_lancedb_table_raises_and_writes_no_output(self):
        self._write_papers([{"key": "P1", "title": "测试", "keywords": ""}])
        with self.assertRaises(Exception):
            self._run(["--k", "1"], dim=4)
        self.assertFalse((self.categories_dir / "ai_topics.json").exists())


if __name__ == "__main__":
    unittest.main()
