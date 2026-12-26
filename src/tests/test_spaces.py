# -*- coding: utf-8 -*-
"""PaperPiggy v1.6.0 多工作空间分区、维护三层自整理、凭据/隐私扫描与防膨胀单元测试。"""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config as C
import agent_ws as AW
import space_store as SS
import maintenance as MNT
import mcp_server as MCP
import backup as BK
import backup_sources as BS
import backup_service as BSVC
import updater as UPD
import folder_source as FS
import table_store as TS


def _make_isolated_env(test_case: unittest.TestCase) -> tuple[Path, Path]:
    """创建完全隔离的 <home>/data 与 <home>/0_Agent* 测试环境。"""
    td = tempfile.TemporaryDirectory()
    test_case.addCleanup(td.cleanup)
    home = Path(td.name)
    data = home / "data"
    state = data / "state"
    logs = data / "logs"
    wiki = data / "wiki"
    for d in (data, state, logs, wiki):
        d.mkdir(parents=True, exist_ok=True)
    for attr, val in (
        ("DATA", data),
        ("STATE", state),
        ("LOGS", logs),
        ("WIKI_DIR", wiki),
        ("WIKI_SCHEMA_MD", wiki / "WIKI.md"),
    ):
        p = mock.patch.object(C, attr, val)
        p.start()
        test_case.addCleanup(p.stop)
    p_base = mock.patch.object(AW, "base_dir", return_value=home)
    p_base.start()
    test_case.addCleanup(p_base.stop)
    AW.ensure_scaffold()
    return home, data


def _rpc(requests, tool_result=None):
    stdin = io.StringIO("\n".join(json.dumps(x, ensure_ascii=False) for x in requests) + "\n")
    stdout = io.StringIO()
    original = MCP.do_tool

    def dispatch(name, args):
        if tool_result is not None and name not in (
            "read_project_memory", "list_spaces", "create_space", "switch_space",
            "sync_memory_topic_index", "migrate_space_assets",
        ):
            return tool_result
        return original(name, args)

    MCP._SESSION["active_space"] = "default"
    MCP._SESSION["read_spaces"] = set()
    try:
        with mock.patch.object(sys, "stdin", stdin), \
             mock.patch.object(sys, "stdout", stdout), \
             mock.patch.object(MCP.threading, "Thread"), \
             mock.patch.object(MCP, "do_tool", side_effect=dispatch):
            MCP.main()
    finally:
        MCP._SESSION["active_space"] = "default"
        MCP._SESSION["read_spaces"] = set()
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]


class MultiSpaceFoundationTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_env(self)

    def test_out_of_the_box_only_default_no_empty_shells(self):
        """开箱与升级默认仅含 default，不预建任何 spaces/ 空壳。"""
        spaces = SS.list_spaces()
        self.assertEqual([s["id"] for s in spaces], ["default"])
        self.assertEqual(spaces[0]["kb_policy"], "academic_rag")
        self.assertFalse((self.home / "spaces").exists())
        self.assertFalse(SS.registry_path().exists())

    def test_create_space_all_four_templates_and_self_heal_registry(self):
        """四套模板建在 spaces/<slug>/，存相对路径，删 registry.json 可自愈重建。"""
        for tpl, sid, label in (
            ("tech", "tech", "技术与工程"),
            ("life", "life", "个人生活与财务"),
            ("topic", "collab_topic", "独立协作课题"),
            ("blank", "misc", "空白区"),
        ):
            ent = SS.create_space(sid, label, template=tpl)
            self.assertEqual(ent["id"], sid)
            self.assertEqual(ent["kb_policy"], "memory_only")
            self.assertEqual(ent["rel_root"], f"spaces/{sid}")
            if tpl == "topic":
                self.assertTrue(ent["strict_isolation"])
            sdir = self.home / "spaces" / sid
            self.assertTrue((sdir / "space.json").is_file())
            self.assertTrue((sdir / "0_Agent资料库" / "SPACE.md").is_file())
            self.assertTrue((sdir / "0_Agent资料库" / "记忆" / "项目记忆.md").is_file())
            self.assertTrue((sdir / "0_Agent交付物").is_dir())

        # 删除 registry.json 验证自愈重建
        SS.registry_path().unlink()
        healed = {s["id"]: s for s in SS.list_spaces()}
        self.assertEqual(set(healed.keys()), {"default", "tech", "life", "collab_topic", "misc"})
        self.assertTrue(SS.registry_path().is_file())

    def test_shared_browser_workflow_visible_in_non_default_space(self):
        """使用小猪浏览器.md 跨所有空间共享可见；自定义工作流索引.md 被自动忽略。"""
        SS.create_space("life", "个人生活", template="life")
        (AW.skills_dir("default") / "自定义工作流索引.md").write_text("# 索引\n", encoding="utf-8")
        default_meta = AW.list_workflows_meta("default")
        default_names = [w["filename"] for w in default_meta["workflows"]]
        self.assertIn("使用小猪浏览器.md", default_names)
        self.assertNotIn("自定义工作流索引.md", default_names)

        life_meta = AW.list_workflows_meta("life")
        life_names = [w["filename"] for w in life_meta["workflows"]]
        self.assertIn("使用小猪浏览器.md", life_names)
        shared_entry = next(w for w in life_meta["workflows"] if w["filename"] == "使用小猪浏览器.md")
        self.assertEqual(shared_entry["space_id"], "shared")
        self.assertEqual(shared_entry["activation"], "explicit_only")

    def test_folder_source_skips_spaces_directory(self):
        """folder_source 扫描受管文件夹时必须跳过 spaces/ 目录。"""
        SS.create_space("life", "生活", template="life")
        (self.home / "spaces" / "life" / "0_Agent交付物" / "note.md").write_text("生活记录", encoding="utf-8")
        (self.home / "paper.md").write_text("# 正经论文\n正文内容", encoding="utf-8")
        scanned = FS.scan(str(self.home))
        paths = [str(it) for it in scanned]
        self.assertTrue(any("paper.md" in p for p in paths))
        self.assertFalse(any("spaces" in p for p in paths))

    def test_table_store_allows_registered_space_paths(self):
        """table_store 允许在已注册非默认空间下的 0_Agent交付物/ 创建研究表格。"""
        SS.create_space("tech", "技术", template="tech")
        tbl_path = self.home / "spaces" / "tech" / "0_Agent交付物" / "bench.table.json"
        res = TS.create_or_evolve_table(
            str(tbl_path),
            title="基准表",
            columns=[{"name": "item", "label": "项目"}, {"name": "ms", "label": "耗时"}],
        )
        self.assertTrue(res["ok"])
        self.assertTrue(tbl_path.is_file())


class McpSpaceGateAndWriteFenceTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_env(self)
        SS.create_space("life", "个人生活", template="life")
        AW.append_memory("core", "生活空间长期偏好：按月复盘账单。", space_id="life")

    def test_pre_gate_whitelist_and_atomic_space_switch_without_deadlock(self):
        """新会话可直接调 list_spaces / switch_space / read_project_memory(space=life)，无死锁，且注入 SPACE.md。"""
        resps = _rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_spaces", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "switch_space", "arguments": {"space": "life"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_project_memory", "arguments": {"space": "life"}}},
        ])
        self.assertEqual(len(resps), 3)
        self.assertFalse(resps[0]["result"].get("isError"))
        self.assertFalse(resps[1]["result"].get("isError"))
        txt = resps[2]["result"]["content"][0]["text"]
        self.assertIn("SPACE.md", txt)
        self.assertIn("按月复盘账单", txt)

    def test_academic_write_fence_blocks_all_16_tools_on_memory_only_space(self):
        """红线②：memory_only 空间硬拦截全部 16 个学术写工具（含 build_digest 与 research_outline），同时允许只读查询。"""
        self.assertEqual(len(SS.ACADEMIC_WRITE_MCP_TOOLS), 16)
        self.assertIn("build_digest", SS.ACADEMIC_WRITE_MCP_TOOLS)
        self.assertIn("research_outline", SS.ACADEMIC_WRITE_MCP_TOOLS)
        sample_args = {
            "save_synthesis": {"content": "测试内容"},
            "update_wiki_page": {"page_id": "p1", "content": "测试内容"},
            "build_digest": {"query": "少年司法"},
            "research_outline": {"topic": "附条件不起诉"},
            "mark_stale": {"page_id": "p1"},
            "set_wiki_theme": {"page_id": "p1", "theme": "主题"},
            "set_wiki_links": {"page_id": "p1", "links": ["p2"]},
            "resolve_wiki_suggestion": {"key": "K1", "status": "not_needed", "reason": "test"},
            "propose_wiki_updates": {"key": "K1"},
            "add_source": {"path": "C:/dummy.pdf"},
            "add_statute": {
                "title": "测试法", "issuing_authority": "人大", "source_url": "https://flk.npc.gov.cn/1",
                "body_markdown": "第一条 测试",
            },
            "localkb_build": {"stage": "light"},
            "deep_index": {},
            "submit_agent_summaries": {"summaries": [{"key": "K1", "summary": "测试摘要"}]},
            "set_page_override": {"action": "get", "key": "K1"},
            "merge_template_upgrade": {
                "key": "rely/技能/综述.md", "current_hash": "a", "main_hash": "b", "merged_text": "c",
            },
        }
        self.assertEqual(set(sample_args.keys()), set(SS.ACADEMIC_WRITE_MCP_TOOLS))
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_project_memory", "arguments": {"space": "life"}}},
        ]
        rid = 2
        for tool_name in sorted(SS.ACADEMIC_WRITE_MCP_TOOLS):
            reqs.append({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": tool_name, "arguments": sample_args[tool_name]}})
            rid += 1
        # 只读工具仍放行
        reqs.append({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "localkb_status", "arguments": {}}})

        resps = _rpc(reqs, tool_result="readonly_ok")
        # id=2..17 全部应被拦
        for resp in resps[1:-1]:
            self.assertIn("result", resp, f"期望返回 isError 拦截而非协议错误: {resp}")
            self.assertTrue(resp["result"].get("isError"), f"期望拦截但放行了: {resp}")
            self.assertIn("memory_only", resp["result"]["content"][0]["text"])
        # 最后一条只读工具应放行
        self.assertFalse(resps[-1]["result"].get("isError"))
        self.assertIn("readonly_ok", resps[-1]["result"]["content"][0]["text"])

    def test_mcp_resources_spaces_and_space_memory_template(self):
        """localkb://spaces 与 localkb://space/{space_id}/memory 资源可正常读取。"""
        resps = _rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "localkb://spaces"}},
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "localkb://space/life/memory"}},
        ])
        spaces_json = json.loads(resps[0]["result"]["contents"][0]["text"])
        self.assertIn("life", [s["id"] for s in spaces_json["spaces"]])
        mem_txt = resps[1]["result"]["contents"][0]["text"]
        self.assertIn("按月复盘账单", mem_txt)


class MaintenanceThreeTierAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_env(self)

    def test_tier1a_sync_topic_index_both_headings_idempotent_no_delete(self):
        """Tier 1A：兼容「各主题状态」与「各主题档案」两种标题，幂等补登，绝不删既有行。"""
        AW.append_memory("topic:测试课题甲", "核心发现一")
        # 改写标题为「各主题档案」并放一条孤儿引用
        mfile = AW.memory_file()
        txt = mfile.read_text(encoding="utf-8").replace("## 各主题状态", "## 各主题档案")
        txt += "\n- 【进行中】历史孤儿：见 `主题档案/不存在的档.md`\n"
        mfile.write_text(txt, encoding="utf-8")

        diff1 = AW.topic_index_diff()
        self.assertEqual([t["name"] for t in diff1["missing_in_core"]], ["测试课题甲"])
        self.assertIn("不存在的档.md", diff1["orphan_in_core"])

        res = AW.sync_topic_index()
        self.assertEqual(res["added_count"], 1)
        self.assertTrue(Path(res["backup_path"]).is_file())
        after = mfile.read_text(encoding="utf-8")
        self.assertIn("测试课题甲", after)
        # 绝不删除既有孤儿行
        self.assertIn("不存在的档.md", after)
        # 幂等再跑一次应为 0 新增
        res2 = AW.sync_topic_index()
        self.assertEqual(res2["added_count"], 0)

    def test_tier1d_secret_and_pii_scan_masked_and_readonly(self):
        """Tier 1D：全范围扫描记忆与变更日志，高危凭证脱敏标红，支持 allow-pii 豁免，绝不改文件。"""
        fake_sk = "sk-" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
        fake_pat = "ghp_" + "1234567890abcdefghijklmnopqrstuvwx"
        AW.append_memory("core", f"临时记了令牌 Bearer {fake_sk}")
        AW.append_memory("log", f"历史流水含 {fake_pat}\n联系电话 13812345678\n豁免电话 13987654321 <!-- allow-pii -->")
        core_before = AW.memory_file().read_text(encoding="utf-8")
        log_before = AW.changelog_file().read_text(encoding="utf-8")

        scan = MNT._memory_secret_scan("default")
        self.assertGreaterEqual(scan["secret_high_total"], 2)
        self.assertEqual(scan["pii_notice_total"], 1)
        # 确认绝不泄露完整明文
        dump = json.dumps(scan, ensure_ascii=False)
        self.assertNotIn(fake_sk, dump)
        self.assertNotIn(fake_pat, dump)
        self.assertNotIn("13987654321", dump)
        # 严格只读，文件内容分毫不差
        self.assertEqual(AW.memory_file().read_text(encoding="utf-8"), core_before)
        self.assertEqual(AW.changelog_file().read_text(encoding="utf-8"), log_before)

    def test_tier2_strategy_a_shared_tool_and_active_task_lock_plus_rollback(self):
        """Tier 2 策略 A：共享工具留共享层、活跃定时任务锁原地出对照表；搬迁双边守恒且异常双边回滚。"""
        SS.create_space("life", "个人生活", template="life")
        # 1. 构造学术与生活共同引用的共享脚本 + 生活启用中定时任务
        tools_d = AW.tools_dir("default")
        shared_script = tools_d / "shared_notify.py"
        shared_script.write_text("# shared notifier\n", encoding="utf-8")
        life_script = tools_d / "fund_watch.py"
        life_script.write_text("# fund watcher\n", encoding="utf-8")
        life_skill = AW.skills_dir("default") / "理财复盘.md"
        life_skill.write_text("# 理财复盘\n基金定投复盘流程\n", encoding="utf-8")

        t_acad = AW.tasks_dir("default") / "少年司法周报"
        t_acad.mkdir(parents=True, exist_ok=True)
        (t_acad / "任务.md").write_text(
            "---\n名称: 少年司法周报\n启用: true\n调度器: claude-code\n---\n调用 shared_notify.py 推送学术周报\n",
            encoding="utf-8",
        )
        t_life = AW.tasks_dir("default") / "基金定投周报"
        t_life.mkdir(parents=True, exist_ok=True)
        (t_life / "任务.md").write_text(
            "---\n名称: 基金定投周报\n启用: true\n调度器: win-task\n---\n调用 fund_watch.py 与 shared_notify.py，写 0_Agent交付物/理财定投/周报.md\n",
            encoding="utf-8",
        )
        life_out = AW.output_dir("default") / "理财定投"
        life_out.mkdir(parents=True, exist_ok=True)
        (life_out / "周报.md").write_text("基金持仓记录\n", encoding="utf-8")

        AW.append_memory("core", "个人基金定投观察仓策略：每月定投一次。")

        # 预演建议单（dry_run=True）
        plan = SS.migrate_assets(
            src_space="default",
            dst_space="life",
            memory_snippets=["个人基金定投观察仓策略：每月定投一次。"],
            skills=["理财复盘.md"],
            tools=["shared_notify.py", "fund_watch.py"],
            tasks=["基金定投周报"],
            outputs=["理财定投"],
            dry_run=True,
        )
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["dry_run"])
        # 共享脚本留共享层，活跃任务与脚本/输出默认锁原地并进对照表
        self.assertTrue(any("shared_notify.py" in str(x) for x in plan["shared_skipped"]))
        self.assertTrue(any("fund_watch.py" in str(x) for x in plan["locked_skipped"]))
        self.assertTrue(len(plan["external_scheduler_checklist"]) >= 1)

        # 未 confirm 执行应拒绝
        with self.assertRaises(ValueError):
            SS.migrate_assets(
                src_space="default",
                dst_space="life",
                memory_snippets=["个人基金定投观察仓策略：每月定投一次。"],
                dry_run=False,
                confirm=False,
            )

        # 强制故障注入验证跨空间双边原子回滚
        orig_src_core = AW.memory_file("default").read_text(encoding="utf-8")
        orig_dst_core = AW.memory_file("life").read_text(encoding="utf-8")
        with mock.patch.object(AW, "_verify_compaction_integrity", side_effect=RuntimeError("模拟落盘故障")):
            with self.assertRaises(RuntimeError):
                AW.compact_memory_entries(
                    source="core",
                    target="core",
                    entry_snippets=["个人基金定投观察仓策略：每月定投一次。"],
                    src_space="default",
                    dst_space="life",
                )
        self.assertEqual(AW.memory_file("default").read_text(encoding="utf-8"), orig_src_core)
        self.assertEqual(AW.memory_file("life").read_text(encoding="utf-8"), orig_dst_core)

        # 正式执行迁移（dry_run=False, confirm=True）
        res = SS.migrate_assets(
            src_space="default",
            dst_space="life",
            memory_snippets=["个人基金定投观察仓策略：每月定投一次。"],
            skills=["理财复盘.md"],
            tools=["shared_notify.py", "fund_watch.py"],
            tasks=["基金定投周报"],
            outputs=["理财定投"],
            dry_run=False,
            confirm=True,
        )
        self.assertTrue(res["ok"])
        # 记忆搬迁双边守恒：源不再含该条，目标含该条
        self.assertNotIn("个人基金定投观察仓策略", AW.memory_file("default").read_text(encoding="utf-8"))
        self.assertIn("个人基金定投观察仓策略", AW.memory_file("life").read_text(encoding="utf-8"))
        # 技能文件 SHA-256 核对迁入目标，且源件安全归档而非裸删
        self.assertTrue((AW.skills_dir("life") / "理财复盘.md").is_file())
        self.assertTrue(shared_script.is_file())
        self.assertTrue(life_script.is_file())


class BackupAndUpdaterBloatGuardTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_env(self)

    def test_backup_covers_spaces_prunes_external_skill_cache_and_keeps_modules_intact(self):
        """backup 包含 spaces 与 spaces_core，剪枝外部技能备份，且不破坏 backup_service.MODULES。"""
        self.assertIn("spaces_core", BK.CORE_IN_DATA)
        self.assertIn("spaces_index", BK.INDEX_IN_DATA)
        self.assertIn("skill_work", BK.NEVER_IN_DATA)
        self.assertIn("spaces", BK.CORE_IN_HOME)
        self.assertEqual(len(BSVC.MODULES), 16)
        self.assertNotIn("space_store.py", BSVC.MODULES)

        SS.create_space("tech", "技术", template="tech")
        # 构造待剪枝的外部技能备份目录
        bloat_dir = self.home / "0_Agent资料库" / "升级与备份" / "外部技能备份" / "huge_dump"
        bloat_dir.mkdir(parents=True, exist_ok=True)
        (bloat_dir / "junk.bin").write_bytes(b"0" * 1024)
        good_file = self.home / "spaces" / "tech" / "0_Agent交付物" / "ok.md"
        good_file.write_text("重要交付", encoding="utf-8")

        items = []
        for entry in BK.CORE_IN_HOME:
            p = self.home / entry
            if p.exists():
                items.extend(BK._iter_files(p, entry, exclude_patterns=BK.EXCLUDE_IN_HOME))
        rels = {str(p.relative_to(self.home)).replace("\\", "/") for p in items}
        self.assertTrue(any("spaces/tech/0_Agent交付物/ok.md" in r for r in rels))
        self.assertFalse(any("外部技能备份" in r for r in rels))

    def test_updater_preserve_user_app_copies_only_modified_and_added(self):
        """updater._preserve_user_app 仅复制用户实际新增/修改的文件，不拷贝整套源码或 pycache。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app_dir = root / "app"
            app_dir.mkdir()
            (app_dir / "clean.py").write_text("clean = 1\n", encoding="utf-8")
            (app_dir / "edited.py").write_text("edited = 2\n", encoding="utf-8")
            (app_dir / "custom.py").write_text("custom = 3\n", encoding="utf-8")
            pyc_dir = app_dir / "__pycache__"
            pyc_dir.mkdir()
            (pyc_dir / "edited.cpython-312.pyc").write_bytes(b"\x00\x01")

            diff = {
                "manifest_ok": True,
                "modified": ["edited.py"],
                "added": ["custom.py"],
                "removed": [],
            }
            with mock.patch.object(UPD, "BUNDLE_DIR", root), \
                 mock.patch.object(UPD, "APP_DIR", app_dir):
                dst = UPD._preserve_user_app(diff, "1.5.4")
            self.assertIsNotNone(dst)
            self.assertTrue((dst / "edited.py").is_file())
            self.assertTrue((dst / "custom.py").is_file())
            self.assertTrue((dst / "用户改动清单.json").is_file())
            self.assertFalse((dst / "clean.py").exists())
            self.assertFalse((dst / "__pycache__").exists())


class SpacesHttpApiTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_env(self)
        import server as SRV
        from fastapi.testclient import TestClient
        self.client = TestClient(SRV.app)

    def test_spaces_crud_workflows_tasks_and_audit_http(self):
        # 初始仅 default
        r = self.client.get("/spaces")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual([s["id"] for s in body["spaces"]], ["default"])
        self.assertEqual(len(body["templates"]), 4)

        # POST /spaces 新建 tech
        r2 = self.client.post("/spaces", json={"space_id": "tech", "name": "技术工程", "template": "tech"})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertTrue(r2.json()["ok"])

        # PATCH /spaces/tech 改名
        r3 = self.client.patch("/spaces/tech", json={"name": "技术与工程"})
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.json()["space"]["name"], "技术与工程")

        # GET /agent/workflows?space=tech 含共享小猪浏览器工作流
        rw = self.client.get("/agent/workflows?space=tech")
        self.assertEqual(rw.status_code, 200)
        wfiles = [w["filename"] for w in rw.json()["workflows"]]
        self.assertIn("使用小猪浏览器.md", wfiles)

        # GET /agent/outputs?space=tech
        ro = self.client.get("/agent/outputs?limit=0&space=tech")
        self.assertEqual(ro.status_code, 200)
        self.assertEqual(ro.json()["space"], "tech")

        # GET /agent/tasks?all_spaces=true 能汇总非默认空间的定时任务
        t_tech = AW.tasks_dir("tech") / "技术巡检"
        t_tech.mkdir(parents=True, exist_ok=True)
        (t_tech / "任务.md").write_text("---\n名称: 技术巡检\n启用: true\n---\n巡检工具状态\n", encoding="utf-8")
        rt = self.client.get("/agent/tasks?all_spaces=true")
        self.assertEqual(rt.status_code, 200)
        tasks_data = rt.json()["tasks"]
        self.assertTrue(any(t["name"] == "技术巡检" and t.get("space") == "tech" for t in tasks_data))

        # POST /spaces/tech/sync_topic_index
        rs = self.client.post("/spaces/tech/sync_topic_index", json={"dry_run": True})
        self.assertEqual(rs.status_code, 200)
        self.assertTrue(rs.json()["ok"])

        # GET /spaces/default/drift
        rd = self.client.get("/spaces/default/drift")
        self.assertEqual(rd.status_code, 200)
        self.assertIn("space_id", rd.json())


class V161RegressionTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_env(self)

    def test_topic_index_diff_ignores_template_placeholders_and_comments(self):
        SS.create_space("tech", "技术与工程", template="tech")
        # 刚建好的 default 与 tech 均含模板注释与 <主题名>.md 示例，不应误报孤儿主题
        self.assertEqual(AW.topic_index_diff("default")["orphan_in_core"], [])
        self.assertEqual(AW.topic_index_diff("tech")["orphan_in_core"], [])

        # 正文中出现真实已删除的主题引用仍须检出；HTML 注释内的引用则忽略
        mfile = AW.memory_file("tech")
        txt = mfile.read_text(encoding="utf-8")
        mfile.write_text(
            txt
            + "\n<!-- 注释里提到的 主题档案/注释假主题.md 不应告警 -->\n"
            + "- 【已完成】真实已删主题（见 `主题档案/真实已删主题.md`）\n"
            + "- 模板占位：`主题档案/<某主题>.md`、`主题档案/主题名.md`\n",
            encoding="utf-8",
        )
        diff = AW.topic_index_diff("tech")
        self.assertEqual(diff["orphan_in_core"], ["真实已删主题.md"])

    def test_drift_ignores_migration_pointers_academic_files_and_synced_strategy_a(self):
        SS.create_space("tech", "技术与工程", template="tech")
        SS.create_space("life", "个人生活与财务", template="life")

        # 1. 纯学术技能正文顺口提到"协作课题"不应误划 topic
        (AW.skills_dir("default") / "文献顺藤摸瓜.md").write_text(
            "# 文献顺藤摸瓜\n面向论文、综述、Zotero、引注、脚注与知网文献检索；若属协作课题则入独立目录。\n",
            encoding="utf-8",
        )
        # 2. 仅被学术任务调用的工具脚本含"简历"一词不应误划 life
        (AW.tools_dir("default") / "personal_profile.py").write_text(
            '"""学术论文、少年司法与知网更新检查用的个人档案与简历生成辅助。"""\n',
            encoding="utf-8",
        )
        t_acad = AW.tasks_dir("default") / "少年司法周报"
        t_acad.mkdir(parents=True, exist_ok=True)
        (t_acad / "任务.md").write_text(
            "启用: true\n调度器: cron-scheduler\n调用 personal_profile.py 检查知网论文更新与少年司法综述。\n",
            encoding="utf-8",
        )
        # 3. 策略 A 锁定且已在目标空间同步同内容副本的技能，不应继续重复列为待迁移候选
        skill_body = "# 自动部署脚本\n使用 deploy_helper.py 执行服务器部署与自动化排障。\n"
        (AW.skills_dir("default") / "自动部署脚本.md").write_text(skill_body, encoding="utf-8")
        (AW.skills_dir("tech") / "自动部署脚本.md").write_text(skill_body, encoding="utf-8")
        t_life = AW.tasks_dir("default") / "日常理财助手"
        t_life.mkdir(parents=True, exist_ok=True)
        (t_life / "任务.md").write_text(
            "启用: true\n调度器: cron-scheduler\n调用 自动部署脚本.md 与 0_Agent交付物/日常理财助手/持仓台账.json 巡检个人基金定投。\n",
            encoding="utf-8",
        )
        out_lct = AW.output_dir("default") / "日常理财助手"
        out_lct.mkdir(parents=True, exist_ok=True)

        # 4. 记忆中的迁移指针、精简指针、含邮箱的学术作者信息、强学术长段与学术调度段均不应误报
        mfile = AW.memory_file("default")
        mfile.write_text(
            mfile.read_text(encoding="utf-8")
            + "\n\n<!-- 2026-08-08 由 AI 助手追加 -->\n"
            + "用户身份信息（投稿常用）：ORCID 0000-0000-0000-0000；通讯邮箱 a@example.edu（另有 a@example.com）。\n"
            + "\n2026-11-26 定时任务现由 **cron-scheduler** 调度：少年司法周报下载 PDF 推入 Zotero。\n"
            + "\n<!-- 2026-12-22 维护精简指针（已全载入对应工作流） -->\n"
            + "【已全载入工作流规则索引】论文初稿与协作课题隔离边界均已写入对应工作流。\n"
            + "\n【外文文献入库与投稿实务】面向论文、综述、Zotero、知网与投稿管理，同时备注协作课题和基金格式。\n"
            + "\n<!-- 2026-12-22 空间分区迁移指针（已搬迁至 spaces/tech/0_Agent资料库/记忆/项目记忆.md） -->\n"
            + "【技术与工程空间（tech）指针】自动部署脚本与服务器运维巡检已归口 `spaces/tech/`。\n"
            + "\n【2026-12-22 新增】每月定投宽基指数基金，记录家庭理财与预算复盘提醒。\n",
            encoding="utf-8",
        )

        drift = SS.analyze_space_drift("default")
        cands = drift["candidates"]
        skill_names = [x["name"] for x in cands["skills"]]
        tool_names = [x["name"] for x in cands["tools"]]
        mem_snips = [x["snippet"] for x in cands["memory_blocks"]]

        self.assertNotIn("文献顺藤摸瓜.md", skill_names)
        self.assertNotIn("自动部署脚本.md", skill_names)
        self.assertNotIn("personal_profile.py", tool_names)
        # 策略 A 已同步技能仍保留在 active_task_locks 中并标明已同步空间
        synced_lock = [x for x in drift["active_task_locks"] if x["name"] == "自动部署脚本.md"]
        self.assertEqual(len(synced_lock), 1)
        self.assertEqual(synced_lock[0].get("already_synced_to_space"), "tech")
        # 尾斜杠归一化后，0_Agent交付物/日常理财助手 应正确识别为活跃任务锁定
        out_lct_cands = [x for x in cands["outputs"] if x["name"] == "日常理财助手"]
        self.assertEqual(len(out_lct_cands), 1)
        self.assertTrue(out_lct_cands[0]["locked_by_active_task"])
        # 记忆中只应检出真正的非学术定投块
        self.assertEqual(len(mem_snips), 1, mem_snips)
        self.assertIn("定投", mem_snips[0])

    def test_ensure_scaffold_high_water_version_blocks_stale_process_downgrade(self):
        AW.ensure_scaffold()
        st = AW._load_update_state()
        self.assertEqual(st.get(AW._HIGHEST_APP_VERSION_KEY), C.APP_VERSION)

        # 模拟用户已升级工作区到高版本（如 9.9.0），并自定义了 AGENTS.md
        st[AW._HIGHEST_APP_VERSION_KEY] = "9.9.0"
        AW._save_update_state(st)
        agents_p = self.home / "AGENTS.md"
        agents_p.write_text("# 新版已定制 AGENTS\n", encoding="utf-8")

        # 模拟旧版本残余进程（如 1.5.4）误调 ensure_scaffold，应直接跳过且不产出待合并副本
        with mock.patch.object(C, "APP_VERSION", "1.5.4"):
            AW._STALE_VERSION_WARNED.clear()
            acts = AW.ensure_scaffold()
        self.assertIn("_skipped_stale_version", acts)
        pending_files = list(AW.pending_dir().rglob("*.新版待合并*"))
        self.assertEqual(pending_files, [])
        self.assertEqual(agents_p.read_text(encoding="utf-8"), "# 新版已定制 AGENTS\n")


class SpaceSecurityAndCustomDriftTests(unittest.TestCase):
    def setUp(self):
        self.home, self.data = _make_isolated_env(self)

    def test_path_traversal_rejected_in_resolve_and_space_home_dir(self):
        bad_ids = [
            "../../target",
            "../escape",
            "a/b",
            "a\\b",
            "/etc/passwd",
            r"C:\Windows\System32",
            "spaces",
            "all",
            "../spaces/tech",
            "foo\x00bar",
        ]
        for bad in bad_ids:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    SS.resolve_space_id(bad, require_exists=False)
                with self.assertRaises(ValueError):
                    SS.space_home_dir(bad)
                with self.assertRaises(ValueError):
                    SS.space_paths(bad)

        # 合法 slug 在未创建时允许 resolve(require_exists=False)，且严格落在 spaces/<slug>
        self.assertEqual(SS.resolve_space_id("new_space", require_exists=False), "new_space")
        resolved_home = SS.space_home_dir("new_space").resolve()
        resolved_home.relative_to((self.home / "spaces").resolve())

        # 若 registry.json 被恶意篡改 rel_root，space_home_dir 必须拒绝越界
        SS.create_space("tech", "技术与工程", template="tech")
        reg = SS.load_registry()
        reg["spaces"]["tech"]["rel_root"] = "../../outside"
        SS.save_registry(reg)
        with self.assertRaises(ValueError):
            SS.space_home_dir("tech")

    def test_migrate_assets_rejects_path_traversal_and_bad_dst_space(self):
        SS.create_space("tech", "技术与工程", template="tech")
        with self.assertRaises(ValueError):
            SS.migrate_assets(src_space="default", dst_space="../../outside", skills=["a.md"], dry_run=True)

        bad_paths = [
            "../escape.md",
            "sub/../../escape.md",
            r"sub\..\escape.md",
            "sub/.. /escape.md",
            "sub/trailing.",
            "sub/ leadspace.md",
            r"C:\Windows\win.ini",
            "C:relative.md",
            "/abs/path.md",
            r"\\server\share\a.md",
            ".",
            "a/./b.md",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    SS.migrate_assets(src_space="default", dst_space="tech", skills=[bad], dry_run=True)
                with self.assertRaises(ValueError):
                    SS.migrate_assets(src_space="default", dst_space="tech", tools=[bad], dry_run=True)
                with self.assertRaises(ValueError):
                    SS.migrate_assets(src_space="default", dst_space="tech", tasks=[bad], dry_run=True)
                with self.assertRaises(ValueError):
                    SS.migrate_assets(src_space="default", dst_space="tech", outputs=[bad], dry_run=True)

    def test_space_store_privacy_sanitized_and_custom_drift_rules_optional(self):
        src_text = (Path(__file__).resolve().parents[1] / "space_store.py").read_text(encoding="utf-8")
        forbidden = (
            "我哥课题", "掌上腾云", "闲鱼", "理财通", "盈米", "手机adb", "mumu",
            "linuxsearch", "linux.do", "l站", "ai羊毛", "羊毛监控", "uu远程",
            "画质帧率", "小米电视", "iptv", "直播源", "opencode", "clash", "adb_phone.py",
        )
        low_src = src_text.casefold()
        for word in forbidden:
            self.assertNotIn(word.casefold(), low_src, f"space_store.py 仍含个人敏感关键词：{word}")

        # 未建 drift_rules.json 时：绝不自动创建文件，且自定义专词不命中
        self.assertFalse(SS.drift_rules_path().exists())
        (AW.skills_dir("default") / "自定义私域词典测试.md").write_text(
            "# 自定义私域词典测试\n记录独有的 xyz_private_marker_99 事项。\n",
            encoding="utf-8",
        )
        d0 = SS.analyze_space_drift("default")
        self.assertFalse(SS.drift_rules_path().exists())
        self.assertEqual([x["name"] for x in d0["candidates"]["skills"]], [])

        # 用户自行写入 data/spaces_core/drift_rules.json 后生效（含 domains.academic 嵌套结构）
        SS.drift_rules_path().parent.mkdir(parents=True, exist_ok=True)
        SS.drift_rules_path().write_text(
            json.dumps({
                "domains": {
                    "life": ["xyz_private_marker_99"],
                    "academic": ["custom_acad_kw_1", "custom_acad_kw_2"],
                }
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        d1 = SS.analyze_space_drift("default")
        self.assertEqual([x["name"] for x in d1["candidates"]["skills"]], ["自定义私域词典测试.md"])
        self.assertEqual(d1["candidates"]["skills"][0]["target_template"], "life")
        self.assertTrue(SS._is_academic_text("这里有 custom_acad_kw_1 和 custom_acad_kw_2"))

        # 损坏的 drift_rules.json 不会导致巡检崩溃
        SS.drift_rules_path().write_text("{not valid json", encoding="utf-8")
        d2 = SS.analyze_space_drift("default")
        self.assertEqual([x["name"] for x in d2["candidates"]["skills"]], [])

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction test")
    def test_migrate_assets_and_space_home_reject_windows_ntfs_junctions(self):
        import subprocess
        SS.create_space("tech", "技术与工程", template="tech")
        outside = self.home.parent / f"outside_junc_{self.home.name}"
        outside.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: outside.exists() and __import__("shutil").rmtree(outside, ignore_errors=True))
        (outside / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

        out_dir = Path(SS.space_paths("default")["output_dir"])
        pkg = out_dir / "pkg_with_junc"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "normal.md").write_text("ok", encoding="utf-8")
        junc = pkg / "nested_junc"
        subprocess.check_call(
            ["cmd", "/c", "mklink", "/J", str(junc), str(outside)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
        # 无论 dry_run=True 还是正式执行，均必须拦截目录内 NTFS junction，绝不把外部文件拷入目标空间
        with self.assertRaises(ValueError):
            SS.migrate_assets(src_space="default", dst_space="tech", outputs=["pkg_with_junc"], dry_run=True)
        with self.assertRaises(ValueError):
            SS.migrate_assets(src_space="default", dst_space="tech", outputs=["pkg_with_junc"], dry_run=False, confirm=True)
        self.assertFalse((Path(SS.space_paths("tech")["output_dir"]) / "pkg_with_junc" / "nested_junc" / "secret.txt").exists())

        # rel_root 以斜杠开头或指向 junction 时，space_home_dir 必须拒绝
        reg = SS.load_registry()
        reg["spaces"]["tech"]["rel_root"] = "/spaces/tech"
        SS.save_registry(reg)
        with self.assertRaises(ValueError):
            SS.space_home_dir("tech")

        # 若 spaces/juncspace 本身是一个指向同级空间目录的 NTFS junction，space_home_dir 也必须拒绝
        junc_space = self.home / "spaces" / "juncspace"
        subprocess.check_call(
            ["cmd", "/c", "mklink", "/J", str(junc_space), str(self.home / "spaces" / "tech")],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
        with self.assertRaises(ValueError):
            SS.space_home_dir("juncspace")

    def test_drift_ignore_markers_and_academic_false_positive_reduction(self):
        p = SS.space_paths("default")
        # 1) 纯学术工具经验与研究工作流记忆含“脚本/自动化”等词不应被误判为 tech
        td_dir = Path(p["memory_tooldoms_dir"])
        td_dir.mkdir(parents=True, exist_ok=True)
        (td_dir / "修订痕迹与批注.md").write_text(
            "# 修订痕迹与批注\n处理带修订痕迹的 docx，用脚本生成修订与批注并核验原稿。\n",
            encoding="utf-8",
        )
        (td_dir / "子代理与任务调度.md").write_text(
            "# 子代理与任务调度\n研究工作流派子代理精读与自动化核验。\n",
            encoding="utf-8",
        )
        (td_dir / "学术PPT制作.md").write_text(
            "# 学术PPT制作\n把论文大纲转成学术汇报 pptx 的脚本与模板。\n",
            encoding="utf-8",
        )
        AW.append_memory(
            "core",
            "【工作流规则】四条研究工作流默认派子代理做批量精读与核验，成稿各章不派；脚本自动检查仅作辅助。",
            space_id="default",
        )
        # 2) 带 <!-- allow-drift --> 行内标记的技能与 # allow-drift 的脚本不再被提示
        sdir = Path(p["skills_dir"])
        (sdir / "特例独立工作区.md").write_text(
            "<!-- allow-drift -->\n# 特例独立工作区\n按需使用，明确保留在默认空间。\n",
            encoding="utf-8",
        )
        tdir = Path(p["tools_dir"])
        (tdir / "helper_debug.py").write_text(
            "# allow-drift\n# 服务器调试脚本\nprint('ok')\n",
            encoding="utf-8",
        )
        # 3) 通过 drift_rules.json 的 ignore 列表免提示（无需修改原文件）
        (sdir / "保留协作课题.md").write_text(
            "# 保留协作课题\n他人课题的独立工作区说明。\n",
            encoding="utf-8",
        )
        SS.drift_rules_path().parent.mkdir(parents=True, exist_ok=True)
        SS.drift_rules_path().write_text(
            json.dumps({"ignore": ["保留协作课题.md"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        d = SS.analyze_space_drift("default")
        self.assertEqual([x["name"] for x in d["candidates"]["tooldoms"]], [])
        self.assertEqual([x["name"] for x in d["candidates"]["skills"]], [])
        self.assertEqual([x["name"] for x in d["candidates"]["tools"]], [])
        self.assertEqual(d["candidates"]["memory_blocks"], [])


if __name__ == "__main__":
    unittest.main()
