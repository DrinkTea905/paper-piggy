# -*- coding: utf-8 -*-
"""build_categories 单元测试：Zotero SQLite 收藏夹树、层级计数、已删条目过滤、WAL 并发读取、错误与临时文件清理。"""
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import build_categories as BC  # noqa: E402


def _create_zotero_db(
    db_path: Path,
    collections=(),
    items=(),
    collection_items=(),
    deleted_ids=(),
    wal_mode=False,
):
    """在临时目录构造最小真实 Zotero SQLite 表结构。"""
    con = sqlite3.connect(str(db_path))
    try:
        if wal_mode:
            con.execute("PRAGMA journal_mode=WAL")
        con.executescript(
            """
            CREATE TABLE collections (
                collectionID INTEGER PRIMARY KEY,
                collectionName TEXT NOT NULL,
                parentCollectionID INTEGER,
                libraryID INTEGER NOT NULL
            );
            CREATE TABLE items (
                itemID INTEGER PRIMARY KEY,
                key TEXT NOT NULL,
                libraryID INTEGER NOT NULL
            );
            CREATE TABLE collectionItems (
                collectionID INTEGER NOT NULL,
                itemID INTEGER NOT NULL
            );
            CREATE TABLE deletedItems (
                itemID INTEGER PRIMARY KEY
            );
            """
        )
        con.executemany(
            "INSERT INTO collections(collectionID, collectionName, parentCollectionID, libraryID) VALUES (?,?,?,?)",
            collections,
        )
        con.executemany(
            "INSERT INTO items(itemID, key, libraryID) VALUES (?,?,?)",
            items,
        )
        con.executemany(
            "INSERT INTO collectionItems(collectionID, itemID) VALUES (?,?)",
            collection_items,
        )
        con.executemany(
            "INSERT INTO deletedItems(itemID) VALUES (?)",
            [(i,) for i in deleted_ids],
        )
        con.commit()
    finally:
        con.close()


def _list_cat_temp_files():
    td = Path(tempfile.gettempdir())
    return {p.name for p in td.glob("localkb_zotero_cat_*")}


class BuildCategoriesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.zotero_dir = self.root / "zotero"
        self.zotero_dir.mkdir(parents=True, exist_ok=True)
        self.categories_dir = self.root / "categories"

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(BC.C, "CATEGORIES_DIR", self.categories_dir))

    def _run(self, source="zotero", detected_dir="DEFAULT"):
        if detected_dir == "DEFAULT":
            detected_dir = self.zotero_dir
        buf = io.StringIO()
        with mock.patch("settings.source", return_value=source), \
                mock.patch.object(BC.Z, "detect_data_dir", return_value=detected_dir), \
                mock.patch.object(sys, "stdout", buf):
            BC.main()
        return buf.getvalue()

    def test_nested_chinese_tree_counts_deleted_and_library_isolation(self):
        _create_zotero_db(
            self.zotero_dir / "zotero.sqlite",
            collections=[
                (10, "少年司法", None, 1),
                (11, "附条件不起诉", 10, 1),
                (12, "观护帮教", 11, 1),
                (20, "刑事诉讼法", None, 1),
                (30, "空收藏夹", None, 1),
                (40, "孤儿收藏夹", 9999, 1),     # 父节点不存在 -> 归入顶层
                (99, "群组文库收藏夹", None, 2),  # libraryID != 1 -> 忽略
            ],
            items=[
                (1, "KEY_B", 1),
                (2, "KEY_A", 1),
                (3, "KEY_C", 1),
                (4, "KEY_D", 1),
                (5, "KEY_ORPHAN", 1),
                (6, "KEY_DELETED", 1),
                (7, "KEY_GROUP", 2),
            ],
            collection_items=[
                (10, 1),
                (10, 2),
                (10, 2),  # 重复关联应去重
                (10, 6),  # 已删除条目应过滤
                (10, 7),  # 跨文库(libraryID=2)条目挂在本库收藏夹下也应过滤
                (10, 999),  # 悬空外键(items 中不存在)应被 JOIN 排除
                (11, 2),
                (11, 3),
                (12, 4),
                (20, 3),  # KEY_C 同时属于两个收藏夹
                (40, 5),
                (99, 7),
            ],
            deleted_ids=[6],
        )

        before_tmp = _list_cat_temp_files()
        out_log = self._run()
        after_tmp = _list_cat_temp_files()
        self.assertEqual(after_tmp - before_tmp, set())

        outf = self.categories_dir / "zotero_collections.json"
        self.assertTrue(outf.exists())
        raw_text = outf.read_text(encoding="utf-8")
        # 确认中文原文落盘（ensure_ascii=False）
        self.assertIn("附条件不起诉", raw_text)
        data = json.loads(raw_text)

        self.assertEqual(set(data.keys()), {"tree", "by_collection", "by_key", "n_collections", "updated_at"})
        self.assertEqual(data["n_collections"], 6)
        self.assertRegex(data["updated_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        # 顶层按名称排序
        root_names = [r["name"] for r in data["tree"]]
        self.assertEqual(root_names, sorted(["少年司法", "刑事诉讼法", "空收藏夹", "孤儿收藏夹"]))

        roots_by_name = {r["name"]: r for r in data["tree"]}
        jj = roots_by_name["少年司法"]
        self.assertEqual(jj["path"], "少年司法")
        self.assertEqual(jj["count"], 2)
        # 2(直属) + 2(子: 附条件不起诉) + 1(孙: 观护帮教) = 5
        self.assertEqual(jj["count_deep"], 5)
        self.assertEqual(len(jj["children"]), 1)
        child = jj["children"][0]
        self.assertEqual(child["path"], "少年司法 / 附条件不起诉")
        self.assertEqual(child["count"], 2)
        self.assertEqual(child["count_deep"], 3)
        grand = child["children"][0]
        self.assertEqual(grand["path"], "少年司法 / 附条件不起诉 / 观护帮教")
        self.assertEqual(grand["count"], 1)
        self.assertEqual(grand["count_deep"], 1)

        self.assertEqual(roots_by_name["空收藏夹"]["count"], 0)
        self.assertEqual(roots_by_name["空收藏夹"]["count_deep"], 0)
        self.assertEqual(roots_by_name["孤儿收藏夹"]["count"], 1)

        # by_collection 已排序且去重
        self.assertEqual(data["by_collection"]["少年司法"], ["KEY_A", "KEY_B"])
        self.assertEqual(data["by_collection"]["少年司法 / 附条件不起诉"], ["KEY_A", "KEY_C"])
        self.assertEqual(data["by_collection"]["空收藏夹"], [])
        self.assertNotIn("群组文库收藏夹", data["by_collection"])

        # by_key 准确记录多归属并排除已删除及非本库条目
        self.assertEqual(set(data["by_key"]["KEY_C"]), {"少年司法 / 附条件不起诉", "刑事诉讼法"})
        self.assertNotIn("KEY_DELETED", data["by_key"])
        self.assertNotIn("KEY_GROUP", data["by_key"])
        self.assertIn("收藏夹 6 个", out_log)

    def test_wal_mode_active_writer_snapshot_and_temp_cleanup(self):
        db_path = self.zotero_dir / "zotero.sqlite"
        _create_zotero_db(
            db_path,
            collections=[(1, "基础夹", None, 1)],
            items=[(1, "K_BASE", 1)],
            collection_items=[(1, 1)],
            wal_mode=True,
        )

        # 保持一个活跃 WAL 写连接（未 checkpoint），使新增已提交数据留在 -wal 中
        writer = sqlite3.connect(str(db_path))
        self.addCleanup(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO collections VALUES (2, 'WAL新增夹', NULL, 1)")
        writer.execute("INSERT INTO items VALUES (2, 'K_WAL', 1)")
        writer.execute("INSERT INTO collectionItems VALUES (2, 2)")
        writer.commit()

        # 再开启一个未提交的写事务持锁，验证 build_categories 不报 database is locked 且不读到脏数据
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO collections VALUES (3, '未提交夹', NULL, 1)")
        self.addCleanup(writer.rollback)

        wal_path = self.zotero_dir / "zotero.sqlite-wal"
        self.assertTrue(wal_path.exists())
        self.assertGreater(wal_path.stat().st_size, 0)
        orig_bytes = db_path.read_bytes()

        before_tmp = _list_cat_temp_files()
        self._run()
        after_tmp = _list_cat_temp_files()
        self.assertEqual(after_tmp - before_tmp, set())
        # 只读复制不得改动源库
        self.assertEqual(db_path.read_bytes(), orig_bytes)

        data = json.loads((self.categories_dir / "zotero_collections.json").read_text(encoding="utf-8"))
        self.assertEqual(data["n_collections"], 2)
        self.assertEqual(data["by_collection"]["WAL新增夹"], ["K_WAL"])
        self.assertNotIn("未提交夹", data["by_collection"])

    def test_wal_sidecar_copy_failure_does_not_abort_main_copy(self):
        db_path = self.zotero_dir / "zotero.sqlite"
        _create_zotero_db(
            db_path,
            collections=[(1, "主库夹", None, 1)],
            items=[(1, "K1", 1)],
            collection_items=[(1, 1)],
        )
        # 构造伪造 -wal/-shm 文件，让复制 sidecar 时抛 PermissionError，验证主库仍成功构建
        (self.zotero_dir / "zotero.sqlite-wal").write_bytes(b"locked")
        (self.zotero_dir / "zotero.sqlite-shm").write_bytes(b"locked")

        real_copy2 = BC.shutil.copy2

        def _selective_copy(src, dst, *a, **kw):
            if str(src).endswith(("-wal", "-shm")):
                raise PermissionError("sidecar locked")
            return real_copy2(src, dst, *a, **kw)

        before_tmp = _list_cat_temp_files()
        with mock.patch.object(BC.shutil, "copy2", side_effect=_selective_copy):
            self._run()
        after_tmp = _list_cat_temp_files()
        self.assertEqual(after_tmp - before_tmp, set())

        data = json.loads((self.categories_dir / "zotero_collections.json").read_text(encoding="utf-8"))
        self.assertEqual(data["by_collection"], {"主库夹": ["K1"]})

    def test_non_zotero_source_skips_early(self):
        with mock.patch("settings.source", return_value="folder"), \
                mock.patch.object(BC.Z, "detect_data_dir") as detect_mock, \
                mock.patch.object(sys, "stdout", io.StringIO()) as buf:
            BC.main()
        detect_mock.assert_not_called()
        self.assertIn("非 Zotero 模式", buf.getvalue())
        self.assertFalse((self.categories_dir / "zotero_collections.json").exists())

    def test_missing_zotero_dir_skips_cleanly(self):
        out = self._run(source="zotero", detected_dir=None)
        self.assertIn("未探测到 zotero.sqlite", out)
        self.assertFalse((self.categories_dir / "zotero_collections.json").exists())

    def test_copy_failure_returns_cleanly_and_cleans_temp_file(self):
        # zotero_dir 存在但内部没有 zotero.sqlite -> shutil.copy2 失败
        before_tmp = _list_cat_temp_files()
        out = self._run(source="zotero", detected_dir=self.zotero_dir)
        after_tmp = _list_cat_temp_files()

        self.assertIn("复制 zotero.sqlite 到临时目录失败", out)
        self.assertEqual(after_tmp - before_tmp, set())
        self.assertFalse((self.categories_dir / "zotero_collections.json").exists())

    def test_empty_zotero_db_writes_empty_structure(self):
        _create_zotero_db(self.zotero_dir / "zotero.sqlite")
        self._run()
        data = json.loads((self.categories_dir / "zotero_collections.json").read_text(encoding="utf-8"))
        self.assertEqual(data["tree"], [])
        self.assertEqual(data["by_collection"], {})
        self.assertEqual(data["by_key"], {})
        self.assertEqual(data["n_collections"], 0)

    def test_corrupted_sqlite_raises_and_cleans_up_temp_files(self):
        (self.zotero_dir / "zotero.sqlite").write_bytes(b"not a valid sqlite database payload")
        before_tmp = _list_cat_temp_files()
        with self.assertRaises(sqlite3.DatabaseError):
            self._run()
        after_tmp = _list_cat_temp_files()
        self.assertEqual(after_tmp - before_tmp, set())
        self.assertFalse((self.categories_dir / "zotero_collections.json").exists())

    def test_valid_sqlite_missing_zotero_schema_closes_connection_and_cleans_temp_files(self):
        # 合法 SQLite 但缺 Zotero 表：sqlite3.connect 已打开连接后查询抛 OperationalError，
        # 验证 finally 必先关闭连接再删除临时文件（Windows 上连接未关无法 unlink）。
        db_path = self.zotero_dir / "zotero.sqlite"
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            con.commit()
        finally:
            con.close()

        before_tmp = _list_cat_temp_files()
        with self.assertRaises(sqlite3.OperationalError):
            self._run()
        after_tmp = _list_cat_temp_files()
        self.assertEqual(after_tmp - before_tmp, set())
        self.assertFalse((self.categories_dir / "zotero_collections.json").exists())

    def test_settings_error_does_not_block_zotero_scan(self):
        _create_zotero_db(
            self.zotero_dir / "zotero.sqlite",
            collections=[(1, "法理学", None, 1)],
            items=[(1, "K1", 1)],
            collection_items=[(1, 1)],
        )
        with mock.patch("settings.source", side_effect=RuntimeError("broken settings")), \
                mock.patch.object(BC.Z, "detect_data_dir", return_value=self.zotero_dir), \
                mock.patch.object(sys, "stdout", io.StringIO()):
            BC.main()
        data = json.loads((self.categories_dir / "zotero_collections.json").read_text(encoding="utf-8"))
        self.assertEqual(data["by_collection"], {"法理学": ["K1"]})


if __name__ == "__main__":
    unittest.main()
