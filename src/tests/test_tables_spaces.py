# -*- coding: utf-8 -*-
"""table_store 多空间传播与隔离单元测试。"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agent_ws as AW
import config as C
import space_store as SS
import table_store as TS


class TableStoreMultiSpaceTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="pp_tbl_space_")
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)
        self.data = self.home / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        for attr, val in (
            ("DATA", self.data),
            ("STATE", self.data / "state"),
            ("LOGS", self.data / "logs"),
            ("WIKI_DIR", self.data / "wiki"),
        ):
            p = mock.patch.object(C, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p_base = mock.patch.object(AW, "base_dir", return_value=self.home)
        p_base.start()
        self.addCleanup(p_base.stop)
        AW.ensure_scaffold()
        SS.create_space("tech", "技术与工程", template="tech")
        SS.create_space("life", "个人生活与财务", template="life")

    def test_tables_are_isolated_across_default_tech_and_life(self):
        # 在 default、tech、life 分别用相同相对路径创建同名表，验证各自落盘到对应空间
        r_def = TS.create_or_evolve_table(
            "研究表格/matrix.table.json",
            title="默认学术矩阵",
            columns=[{"id": "k", "name": "项", "type": "text"}, {"id": "v", "name": "值", "type": "number"}],
        )
        r_tech = TS.create_or_evolve_table(
            "研究表格/matrix.table.json",
            title="技术基准矩阵",
            columns=[{"id": "k", "name": "项", "type": "text"}, {"id": "v", "name": "值", "type": "number"}],
            space_id="tech",
        )
        r_life = TS.create_or_evolve_table(
            "账本/budget.table.json",
            title="生活预算表",
            columns=[{"id": "cat", "name": "类别", "type": "text"}, {"id": "amt", "name": "金额", "type": "number"}],
            space_id="life",
        )

        p_def = Path(r_def["path"]).resolve()
        p_tech = Path(r_tech["path"]).resolve()
        p_life = Path(r_life["path"]).resolve()

        p_def.relative_to((self.home / "0_Agent资料库" / "研究表格").resolve())
        p_tech.relative_to((self.home / "spaces" / "tech" / "0_Agent资料库" / "研究表格").resolve())
        p_life.relative_to((self.home / "spaces" / "life" / "0_Agent交付物").resolve())

        # list_tables 与 query_table(path=None) 严格按空间隔离，不跨空间泄露
        def_titles = [t["title"] for t in TS.list_tables()]
        tech_titles = [t["title"] for t in TS.list_tables(space_id="tech")]
        life_titles = [t["title"] for t in TS.query_table(path=None, space_id="life")["tables"]]
        self.assertEqual(def_titles, ["默认学术矩阵"])
        self.assertEqual(tech_titles, ["技术基准矩阵"])
        self.assertEqual(life_titles, ["生活预算表"])

        # upsert_rows / patch_cells / query_table / export_table 全部在各自空间内生效
        u_tech = TS.upsert_rows(
            "研究表格/matrix.table.json",
            rows=[{"k": "latency_ms", "v": 18}],
            key_column="k",
            space_id="tech",
        )
        self.assertEqual(u_tech["inserted"], 1)
        rid = u_tech["row_ids"][0]
        p_res = TS.patch_cells(
            "研究表格/matrix.table.json",
            patches=[{"row_id": rid, "cells": {"v": 12}}],
            space_id="tech",
        )
        self.assertEqual(p_res["patched_rows"], 1)

        q_tech = TS.query_table("研究表格/matrix.table.json", space_id="tech")
        q_def = TS.query_table("研究表格/matrix.table.json")
        self.assertEqual(q_tech["total_rows"], 1)
        self.assertEqual(q_tech["rows"][0]["cells"]["v"], 12)
        self.assertEqual(q_def["total_rows"], 0)

        exp_csv = TS.export_table("研究表格/matrix.table.json", fmt="csv", space_id="tech")
        exp_md = TS.export_table(
            "研究表格/matrix.table.json",
            fmt="md",
            out_path="导出/tech_report.md",
            space_id="tech",
        )
        Path(exp_csv["path"]).resolve().relative_to((self.home / "spaces" / "tech").resolve())
        Path(exp_md["path"]).resolve().relative_to((self.home / "spaces" / "tech" / "0_Agent交付物").resolve())
        self.assertIn("latency_ms", Path(exp_md["path"]).read_text(encoding="utf-8"))

    def test_explicit_space_id_blocks_cross_space_absolute_path_and_invalid_spaces(self):
        r_tech = TS.create_or_evolve_table(
            "研究表格/secret.table.json",
            title="技术私有表",
            columns=[{"id": "k", "name": "项", "type": "text"}],
            space_id="tech",
        )
        tech_abs = r_tech["path"]

        # 显式传入 space_id="life" 时，禁止越权读写 tech 空间的绝对路径
        with self.assertRaises(TS.TableError):
            TS.query_table(tech_abs, space_id="life")
        with self.assertRaises(TS.TableError):
            TS.upsert_rows(tech_abs, rows=[{"k": "leak"}], space_id="life")

        # 省略 space_id（None）时保持向后兼容，允许通过绝对路径访问已注册空间表格
        q_compat = TS.query_table(tech_abs)
        self.assertTrue(q_compat["ok"])
        self.assertEqual(q_compat["title"], "技术私有表")

        # 非法或越界 space_id 必须抛 TableError
        for bad_space in ("../../evil", "../tech", "not_created_yet", "C:/Windows"):
            with self.subTest(bad_space=bad_space):
                with self.assertRaises(TS.TableError):
                    TS.list_tables(space_id=bad_space)
                with self.assertRaises(TS.TableError):
                    TS.create_or_evolve_table(
                        "a.table.json",
                        title="X",
                        columns=[{"id": "a", "name": "A"}],
                        space_id=bad_space,
                    )

        # 盘符相对路径、缺盘符根相对路径与 .. 穿越必须拒绝
        with self.assertRaises(TS.TableError):
            TS.resolve_table_path("C:evil.table.json", space_id="tech")
        with self.assertRaises(TS.TableError):
            TS.resolve_table_path("/root_relative.table.json", space_id="tech")
        with self.assertRaises(TS.TableError):
            TS.resolve_table_path("../../outside.table.json", space_id="tech")

    def test_windows_ntfs_junctions_never_leak_or_bypass_table_store(self):
        import json
        import os
        import shutil
        import subprocess

        if os.name != "nt":
            self.skipTest("Windows NTFS junction test")

        outside = self.home.parent / f"outside_tbl_{self.home.name}"
        outside.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: outside.exists() and shutil.rmtree(outside, ignore_errors=True))
        (outside / "leaked.table.json").write_text(
            json.dumps({
                "format": TS.TABLE_FORMAT,
                "title": "外部泄露表",
                "revision": 1,
                "columns": [],
                "rows": [],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        tech_out = Path(SS.space_paths("tech")["output_dir"])
        # 1. 指向外部目录的 junction：list_tables 不得遍历或泄露外部表格
        ext_junc = tech_out / "ext_junc"
        subprocess.check_call(
            ["cmd", "/c", "mklink", "/J", str(ext_junc), str(outside)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
        self.assertEqual(TS.list_tables(space_id="tech"), [])

        # 2. 指向同一根目录内部的 junction：resolve_table_path 与 export_table 均必须拒绝
        real_dir = tech_out / "real_sub"
        real_dir.mkdir(parents=True, exist_ok=True)
        same_junc = tech_out / "alias_junc"
        subprocess.check_call(
            ["cmd", "/c", "mklink", "/J", str(same_junc), str(real_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
        with self.assertRaises(TS.TableError):
            TS.resolve_table_path("alias_junc/inside.table.json", space_id="tech")

        TS.create_or_evolve_table(
            "demo.table.json",
            title="正常表",
            columns=[{"id": "a", "name": "A"}],
            space_id="tech",
        )
        with self.assertRaises(TS.TableError):
            TS.export_table("demo.table.json", fmt="csv", out_path="alias_junc/out", space_id="tech")
        self.assertFalse((real_dir / "out.csv").exists())


if __name__ == "__main__":
    unittest.main()
