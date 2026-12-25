# -*- coding: utf-8 -*-
"""dbutil 单元测试：LanceDB SQL 字符串转义、原始文献 key 谓词构造及真实 LanceDB 临时表删除集成验证。"""
import sys
import tempfile
import unittest
from pathlib import Path

import lancedb
import pyarrow as pa

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import dbutil  # noqa: E402


class SqlQuoteTests(unittest.TestCase):
    def test_plain_and_unicode_strings(self):
        self.assertEqual(dbutil.sql_quote("ABC123"), "ABC123")
        self.assertEqual(dbutil.sql_quote("少年司法_2024"), "少年司法_2024")
        self.assertEqual(dbutil.sql_quote(""), "")

    def test_escapes_single_quotes_and_injection_strings(self):
        self.assertEqual(dbutil.sql_quote("O'Brien"), "O''Brien")
        self.assertEqual(dbutil.sql_quote("'''"), "''''''")
        self.assertEqual(dbutil.sql_quote("' OR '1'='1"), "'' OR ''1''=''1")

    def test_preserves_windows_illegal_chars_and_coerces_non_strings(self):
        raw = 'k<1>|2:3*4?5"6/7\\8%9_0\t\n'
        self.assertEqual(dbutil.sql_quote(raw), raw)
        self.assertEqual(dbutil.sql_quote(r"a\'b"), r"a\''b")
        self.assertEqual(dbutil.sql_quote(42), "42")
        self.assertEqual(dbutil.sql_quote(None), "None")


class KeyPredicateTests(unittest.TestCase):
    def test_empty_or_falsy_inputs_return_none(self):
        self.assertIsNone(dbutil.key_predicate([]))
        self.assertIsNone(dbutil.key_predicate(()))
        self.assertIsNone(dbutil.key_predicate(set()))
        self.assertIsNone(dbutil.key_predicate([None, "", False]))
        self.assertIsNone(dbutil.key_predicate(k for k in ["", None]))
        # 带 row_type 时空 key 仍必须返回 None，避免误删整类行
        self.assertIsNone(dbutil.key_predicate([], row_type="meta"))
        self.assertIsNone(dbutil.key_predicate([""], row_type="chunk"))

    def test_single_and_multiple_keys_without_row_type(self):
        self.assertEqual(dbutil.key_predicate(["K1"]), "key = 'K1'")
        self.assertEqual(
            dbutil.key_predicate(["K1", "K2", "K3"]),
            "key = 'K1' OR key = 'K2' OR key = 'K3'",
        )
        # 过滤混合假值并支持生成器输入；重复 key 按输入顺序保留
        self.assertEqual(
            dbutil.key_predicate(k for k in ["", "K1", None, "K2"]),
            "key = 'K1' OR key = 'K2'",
        )
        self.assertEqual(
            dbutil.key_predicate(["K1", "K1"]),
            "key = 'K1' OR key = 'K1'",
        )

    def test_escapes_quotes_and_preserves_raw_special_key_chars(self):
        pred = dbutil.key_predicate(["O'Brien:2024<1>|v2", "刑法'修正案"])
        self.assertEqual(
            pred,
            "key = 'O''Brien:2024<1>|v2' OR key = '刑法''修正案'",
        )

    def test_row_type_scoping_parenthesizes_or_and_escapes_quotes(self):
        self.assertEqual(
            dbutil.key_predicate(["K1"], row_type="meta"),
            "(key = 'K1') AND row_type = 'meta'",
        )
        self.assertEqual(
            dbutil.key_predicate(["K1", "K2"], row_type="chunk"),
            "(key = 'K1' OR key = 'K2') AND row_type = 'chunk'",
        )
        # 空串或 None 的 row_type 视为未指定
        self.assertEqual(dbutil.key_predicate(["K1"], row_type=""), "key = 'K1'")
        self.assertEqual(dbutil.key_predicate(["K1"], row_type=None), "key = 'K1'")
        self.assertEqual(
            dbutil.key_predicate(["K1"], row_type="wiki"),
            "(key = 'K1') AND row_type = 'wiki'",
        )
        # row_type 含单引号时同样安全转义
        self.assertEqual(
            dbutil.key_predicate(["K1"], row_type="a'b"),
            "(key = 'K1') AND row_type = 'a''b'",
        )


class LanceDBPredicateIntegrationTests(unittest.TestCase):
    """用真实临时 LanceDB 表验证 dbutil.key_predicate 不会误删其它行型或受 SQL 注入影响。"""

    def _make_table(self, root: Path, rows):
        schema = pa.schema([
            pa.field("chunk_id", pa.string()),
            pa.field("key", pa.string()),
            pa.field("row_type", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), 4)),
        ])
        tbl_data = pa.table({
            "chunk_id": pa.array([r[0] for r in rows], type=pa.string()),
            "key": pa.array([r[1] for r in rows], type=pa.string()),
            "row_type": pa.array([r[2] for r in rows], type=pa.string()),
            "vector": pa.array([[0.1, 0.2, 0.3, 0.4] for _ in rows], type=pa.list_(pa.float32(), 4)),
        }, schema=schema)
        db = lancedb.connect(str(root / "lancedb"))
        return db.create_table("chunks", data=tbl_data, mode="overwrite")

    def _remaining_ids(self, tbl):
        return set(tbl.to_arrow().column("chunk_id").to_pylist())

    def test_delete_special_char_keys_scoped_by_row_type(self):
        special_key = "O'Brien:2024<1>|v2"
        cn_quote_key = "刑法'修正案(十一)"
        with tempfile.TemporaryDirectory() as td:
            tbl = self._make_table(Path(td), [
                ("c_sp_meta", special_key, "meta"),
                ("c_sp_chunk", special_key, "chunk"),
                ("c_sp_wiki", special_key, "wiki"),
                ("c_cn_meta", cn_quote_key, "meta"),
                ("c_cn_chunk", cn_quote_key, "chunk"),
                ("c_keep_meta", "K_KEEP", "meta"),
                ("c_keep_chunk", "K_KEEP", "chunk"),
            ])

            # 1) 按 row_type="meta" 删除两个特殊字符 key：chunk / wiki / K_KEEP 必须完好
            pred_meta = dbutil.key_predicate([special_key, cn_quote_key], row_type="meta")
            tbl.delete(pred_meta)
            self.assertEqual(
                self._remaining_ids(tbl),
                {"c_sp_chunk", "c_sp_wiki", "c_cn_chunk", "c_keep_meta", "c_keep_chunk"},
            )

            # 2) 不指定 row_type 删除 special_key：其剩余 chunk 与 wiki 一并清除，其余保留
            pred_all = dbutil.key_predicate([special_key])
            tbl.delete(pred_all)
            self.assertEqual(
                self._remaining_ids(tbl),
                {"c_cn_chunk", "c_keep_meta", "c_keep_chunk"},
            )

    def test_delete_treats_sql_injection_payload_as_literal_key(self):
        with tempfile.TemporaryDirectory() as td:
            tbl = self._make_table(Path(td), [
                ("c1", "K_SAFE_1", "meta"),
                ("c2", "K_SAFE_2", "chunk"),
            ])

            inj_pred = dbutil.key_predicate([
                "' OR '1'='1",
                "K_SAFE_1' OR row_type = 'chunk",
            ])
            tbl.delete(inj_pred)
            self.assertEqual(self._remaining_ids(tbl), {"c1", "c2"})

    def test_delete_backslash_quote_wildcards_legacy_table_and_large_batch(self):
        # 1) 验证反斜杠+单引号、双引号、LIKE 通配符(%/_)按 ANSI SQL 精确字面匹配且无临时目录残留
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bs_quote_key = r"path\to\'quoted"
            dq_wild_key = 'quote"100%_raw'
            tbl = self._make_table(td_path, [
                ("c_bs", bs_quote_key, "meta"),
                ("c_bs_other", r"path\to\other", "meta"),
                ("c_wild", dq_wild_key, "chunk"),
                ("c_wild_sim", 'quote"1000Xraw', "chunk"),
            ])
            tbl.delete(dbutil.key_predicate([bs_quote_key, dq_wild_key]))
            self.assertEqual(self._remaining_ids(tbl), {"c_bs_other", "c_wild_sim"})
        self.assertFalse(td_path.exists())

        # 2) 旧表无 row_type 列时，不传 row_type 的谓词仍可正常执行
        with tempfile.TemporaryDirectory() as td:
            schema = pa.schema([
                pa.field("chunk_id", pa.string()),
                pa.field("key", pa.string()),
                pa.field("vector", pa.list_(pa.float32(), 4)),
            ])
            tbl_data = pa.table({
                "chunk_id": pa.array(["l1", "l2"], type=pa.string()),
                "key": pa.array(["OLD'KEY", "KEEP_KEY"], type=pa.string()),
                "vector": pa.array([[0.1, 0.2, 0.3, 0.4]] * 2, type=pa.list_(pa.float32(), 4)),
            }, schema=schema)
            db = lancedb.connect(str(Path(td) / "legacy_db"))
            legacy_tbl = db.create_table("chunks", data=tbl_data, mode="overwrite")
            legacy_tbl.delete(dbutil.key_predicate(["OLD'KEY"]))
            self.assertEqual(self._remaining_ids(legacy_tbl), {"l2"})

        # 3) 大批量 key（100 个）组合 OR + row_type 删除
        with tempfile.TemporaryDirectory() as td:
            rows = []
            for i in range(120):
                rows.append((f"m{i}", f"K_{i}", "meta"))
                rows.append((f"c{i}", f"K_{i}", "chunk"))
            tbl = self._make_table(Path(td), rows)
            pred = dbutil.key_predicate([f"K_{i}" for i in range(100)], row_type="meta")
            tbl.delete(pred)
            remaining = self._remaining_ids(tbl)
            expected_remaining = {f"m{i}" for i in range(100, 120)} | {f"c{i}" for i in range(120)}
            self.assertEqual(remaining, expected_remaining)


if __name__ == "__main__":
    unittest.main()
