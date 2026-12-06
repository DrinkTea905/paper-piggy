# -*- coding: utf-8 -*-
"""波次 2A 综合回归单测：工作区模板治理、记忆搬迁、维护审计、备份登记、直读桥与一致校验。"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agent_ws as AW  # noqa: E402
import backup as BK  # noqa: E402
import check_guides as CG  # noqa: E402
import kb as KB  # noqa: E402
import maintenance as MT  # noqa: E402
import sac as SAC  # noqa: E402
import settings as S  # noqa: E402
import upgrade_health as UH  # noqa: E402
import wiki_store as W  # noqa: E402


class WorkspaceTemplatesAndFrontmatterTests(unittest.TestCase):
    def test_scaffold_deploys_11_core_4_optional_tools_and_blank_docx(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()

            self.assertEqual(len(AW.CORE_WORKFLOW_FILES), 11)
            self.assertEqual(len(AW.OPTIONAL_WORKFLOW_FILES), 4)
            for fn in AW.CORE_WORKFLOW_FILES + AW.OPTIONAL_WORKFLOW_FILES:
                self.assertTrue((AW.skills_dir() / fn).is_file(), fn)

            # 配套模板与工具脚本落盘
            self.assertTrue((AW.rely_dir() / "接入去AI味写作技能（可选）.md").is_file())
            self.assertTrue((AW.templates_dir() / "N维度检索汇总模板.md").is_file())
            self.assertTrue((AW.memory_dir() / "写作与体例偏好.md").is_file())
            self.assertTrue((AW.formats_dir() / "zotero-create-items-template.js").is_file())
            self.assertTrue((AW.tools_dir() / "draft_gate.py").is_file())
            self.assertTrue((AW.tools_dir() / "kb.py").is_file())

            # 3 套脱敏空白范本铺入 参考格式/官方空白范本/，且不覆盖用户改过的副本
            blank_dir = AW.formats_dir() / "官方空白范本"
            blanks = sorted(p.name for p in blank_dir.glob("blank_*.docx"))
            self.assertEqual(
                blanks,
                ["blank_cn_endnote.docx", "blank_cn_law_footnote.docx", "blank_review_response.docx"],
            )
            custom_blank = blank_dir / "blank_cn_law_footnote.docx"
            custom_blank.write_bytes(b"USER-CUSTOM-DOCX-BYTES")
            AW.ensure_scaffold()
            self.assertEqual(custom_blank.read_bytes(), b"USER-CUSTOM-DOCX-BYTES")

    def test_frontmatter_parsing_and_list_workflows_meta_ordering(self):
        fm_inline = AW.parse_workflow_frontmatter(
            "---\nkind: optional\nactivation: explicit_only\n"
            "summary: 专项审稿\ntriggers: [审稿意见, 外审]\n---\n# 标题\n\n正文\n"
        )
        self.assertTrue(fm_inline["has_frontmatter"])
        self.assertEqual(fm_inline["kind"], "optional")
        self.assertEqual(fm_inline["activation"], "explicit_only")
        self.assertEqual(fm_inline["summary"], "专项审稿")
        self.assertEqual(fm_inline["triggers"], ["审稿意见", "外审"])
        self.assertEqual(fm_inline["error"], "")

        fm_multiline = AW.parse_workflow_frontmatter(
            "---\nkind: custom\nactivation: auto_match\nsummary: \"多行触发词\"\n"
            "triggers:\n  - 判例梳理\n  - 周报\n---\n# 标题\n"
        )
        self.assertEqual(fm_multiline["triggers"], ["判例梳理", "周报"])

        fm_fallback = AW.parse_workflow_frontmatter("# 自定义流程\n\n> 这是首段摘要说明。\n\n第二段。\n")
        self.assertFalse(fm_fallback["has_frontmatter"])
        self.assertEqual(fm_fallback["summary"], "这是首段摘要说明。")

        fm_broken = AW.parse_workflow_frontmatter("---\nkind: custom\n未闭合\n")
        self.assertTrue(fm_broken["error"])

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            (AW.skills_dir() / "我的周报流程.md").write_text(
                "# 工作流：我的周报\n\n> 每周一自动整理判例动态。\n", encoding="utf-8"
            )
            meta = AW.list_workflows_meta()

        self.assertEqual([x["filename"] for x in meta["builtin"]], list(AW.CORE_WORKFLOW_FILES))
        self.assertEqual([x["filename"] for x in meta["optional"]], list(AW.OPTIONAL_WORKFLOW_FILES))
        self.assertTrue(all(x["activation"] == "explicit_only" and x["is_optional"] for x in meta["optional"]))
        self.assertEqual([x["filename"] for x in meta["custom"]], ["我的周报流程.md"])
        self.assertEqual(meta["custom"][0]["summary"], "每周一自动整理判例动态。")
        self.assertTrue(meta["custom"][0]["is_custom"])
        # 顺序：11 核心 → 4 扩展 → 用户自建
        fnames = [x["filename"] for x in meta["workflows"]]
        self.assertEqual(fnames[:11], list(AW.CORE_WORKFLOW_FILES))
        self.assertEqual(fnames[11:15], list(AW.OPTIONAL_WORKFLOW_FILES))
        self.assertEqual(fnames[15], "我的周报流程.md")

    def test_user_prefs_seed_is_never_overwritten_or_forked(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            prefs = AW.memory_dir() / "写作与体例偏好.md"
            user_text = "# 我的写作与体例偏好\n- 注码放标点前\n- 禁用破折号\n"
            prefs.write_text(user_text, encoding="utf-8")

            # 即使未来出厂种子文本升级，也绝不覆盖用户内容，也不生成待合并旁本
            with mock.patch.object(AW._WT, "USER_PREFS_SEED", "# 新版出厂种子\n新增选项\n"):
                acts = AW.ensure_scaffold()
                status = AW.upgrade_status(include_ignored=True)

            self.assertEqual(acts["rely/记忆/写作与体例偏好.md"], "kept")
            self.assertEqual(prefs.read_text(encoding="utf-8"), user_text)
            self.assertFalse(any(p.name.startswith("写作与体例偏好") for p in AW.pending_dir().rglob("*")))
            self.assertFalse(any(x["key"] == "rely/记忆/写作与体例偏好.md" for x in status["items"]))

    def test_five_tooldom_seeds_never_overwrite_existing_user_files(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.tooldoms_dir().mkdir(parents=True, exist_ok=True)
            existing = AW.tooldoms_dir() / "页码与引注核验.md"
            old_user_notes = "# 页码与引注核验\n\n何时该读: 写脚注时读\n\n老用户自积经验：切记核对期刊偏移。\n"
            existing.write_text(old_user_notes, encoding="utf-8")

            acts = AW.ensure_scaffold()

            # 老文件原封不动，不产生待合并
            self.assertEqual(acts["rely/记忆/工具经验/页码与引注核验.md"], "kept")
            self.assertEqual(existing.read_text(encoding="utf-8"), old_user_notes)
            self.assertFalse(any("页码与引注核验" in p.name for p in AW.pending_dir().rglob("*")))
            # 其余 4 份种子正常生成
            for dom_name in AW._WT.TOOLDOM_SEEDS:
                self.assertTrue((AW.tooldoms_dir() / f"{dom_name}.md").is_file())


class PendingArchiveAndThreeWayDiffTests(unittest.TestCase):
    def test_merge_archives_factory_sidecars_keeps_user_notes_preserves_newline_and_diff_summary(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            key, path, current, _mask, _seed = next(
                x for x in AW._template_specs() if x[0] == "rely/参考格式/说明.md"
            )
            path.write_text("# 我的参考格式说明\n保留我的定制规则。\n", encoding="utf-8")
            AW.ensure_scaffold()

            # 在待合并区同时放一个用户手写笔记旁本
            cands = AW._pending_candidates(key, path)
            self.assertTrue(cands[0].is_file())
            user_note = cands[1]
            user_note.write_text("# 我在旁本里写的草稿笔记\n千万别删\n", encoding="utf-8")

            item = next(x for x in AW.upgrade_status()["items"] if x["key"] == key)
            # 故意漏掉尾换行，验证自动补齐 \n
            merged_no_nl = "# 我的参考格式说明\n保留我的定制规则。\n补充新版规范。"
            res = AW.merge_template(key, item["current_hash"], item["main_hash"], merged_no_nl)

            self.assertIsInstance(res, dict)
            self.assertTrue(path.read_text(encoding="utf-8").endswith("\n"))
            self.assertIn("合并前原件", res["backup"])
            self.assertTrue(Path(res).is_file())
            self.assertIn("+补充新版规范。", res["diff_summary"])
            # 纯出厂副本已原子归档到 已处理出厂副本/，不再留在 待合并/
            self.assertFalse(cands[0].exists())
            self.assertEqual(len(res["archived_pending"]), 1)
            self.assertIn("已处理出厂副本", res["archived_pending"][0])
            self.assertTrue(Path(res["archived_pending"][0]).is_file())
            # 用户手写笔记旁本原样保留并记录
            self.assertTrue(user_note.is_file())
            self.assertEqual(res["kept_user_sidecars"], [str(user_note)])

    def test_ensure_scaffold_self_heals_resolved_factory_sidecars_without_touching_pending_or_notes(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            # 1) 已是最新的 key（rely/交付模板/交付说明书模板.md）下残留一份纯出厂旧旁本 + 一份手写笔记旁本
            k_res, p_res, t_res, _, _ = next(
                x for x in AW._template_specs() if x[0] == "rely/交付模板/交付说明书模板.md"
            )
            res_cands = AW._pending_candidates(k_res, p_res)
            res_cands[0].parent.mkdir(parents=True, exist_ok=True)
            res_cands[0].write_text(t_res, encoding="utf-8")
            res_cands[1].write_text("用户在旁本里的个人备注", encoding="utf-8")

            # 2) 仍处待合并状态的 key（rely/参考格式/说明.md）
            k_pend, p_pend, _, _, _ = next(
                x for x in AW._template_specs() if x[0] == "rely/参考格式/说明.md"
            )
            p_pend.write_text("# 用户定制未处理\n", encoding="utf-8")

            acts = AW.ensure_scaffold()

            self.assertGreaterEqual(acts["migration/已结案待合并归档"]["archived"], 1)
            self.assertFalse(res_cands[0].exists())          # 已结案纯出厂旁本被归档
            self.assertTrue(res_cands[1].is_file())          # 用户手写旁本保留
            self.assertTrue(AW._pending_candidates(k_pend, p_pend)[0].is_file())  # 未决项旁本不动

    def test_three_way_factory_delta_diff_from_archived_previous_factory(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            key, path, v2_text, mask, _seed = next(
                x for x in AW._template_specs() if x[0] == "rely/参考格式/说明.md"
            )
            # 用户定制后，对 v2 结案（归档 v2 出厂副本并写入状态）
            path.write_text("# 用户定制格式说明\n保留原习惯。\n", encoding="utf-8")
            AW.ensure_scaffold()
            item_v2 = next(x for x in AW.upgrade_status()["items"] if x["key"] == key)
            ack_res = AW.acknowledge_update(key, item_v2["current_hash"])
            self.assertEqual(len(ack_res["archived_pending"]), 1)

            # 模拟 v3 出厂版到来
            v3_text = v2_text.rstrip() + "\n\n## v3 新增条文\n新增三线表对齐规则。\n"
            real_specs = AW._template_specs()
            patched_specs = [
                (k, p, v3_text if k == key else t, m, s)
                for k, p, t, m, s in real_specs
            ]
            with mock.patch.object(AW, "_template_specs", return_value=patched_specs):
                diff_res = AW.template_diff(key)

            self.assertIsInstance(diff_res, dict)
            self.assertIn("用户定制格式说明", diff_res)          # 兼容 str in diff 用法
            self.assertIn("新增三线表对齐规则", diff_res["diff"])
            self.assertIn("新增三线表对齐规则", diff_res["factory_delta_diff"])
            self.assertNotIn("用户定制格式说明", diff_res["factory_delta_diff"])

    def test_resolved_customized_template_does_not_refork_or_rearchive_on_repeated_ensure_scaffold(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            k_merge, p_merge, t_merge, _m1, _s1 = next(
                x for x in AW._template_specs() if x[0] == "rely/参考格式/说明.md"
            )
            k_ack, p_ack, t_ack, _m2, _s2 = next(
                x for x in AW._template_specs() if x[0] == "rely/技能/综述.md"
            )
            p_merge.write_text("# 我的参考格式定制\n保留定制。\n", encoding="utf-8")
            p_ack.write_text("# 我的综述定制\n保留定制。\n", encoding="utf-8")

            # 首次检测到未决定制：应各生成 1 份待合并副本
            AW.ensure_scaffold()
            st = AW.upgrade_status()
            item_m = next(x for x in st["items"] if x["key"] == k_merge)
            item_a = next(x for x in st["items"] if x["key"] == k_ack)

            # 分别以 merge_template 与 acknowledge_update 结案
            AW.merge_template(
                k_merge, item_m["current_hash"], item_m["main_hash"],
                "# 我的参考格式定制\n保留定制并并入新版。\n",
            )
            AW.acknowledge_update(k_ack, item_a["current_hash"])

            arch_dir = AW.history_dir() / "已处理出厂副本"
            archived_before = sorted(p.name for p in arch_dir.iterdir())
            self.assertEqual(len(archived_before), 2)

            # 反复调用 ensure_scaffold 与 upgrade_status，绝不重抄、绝不新增归档目录、绝不刷日志
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                for _ in range(5):
                    acts = AW.ensure_scaffold()
                    self.assertEqual(acts[k_merge], "kept")
                    self.assertEqual(acts[k_ack], "kept")
                    self.assertEqual(acts["migration/已结案待合并归档"]["archived"], 0)
                    up = AW.upgrade_status()
                    self.assertEqual(up["pending_count"], 0)

            archived_after = sorted(p.name for p in arch_dir.iterdir())
            self.assertEqual(archived_after, archived_before)
            self.assertFalse(any(p.is_file() for p in AW.pending_dir().rglob("*")))
            self.assertEqual(stderr_buf.getvalue(), "")

            # 当未来出现更新的出厂版本（哈希变化）时，仍能正常进入待合并并保留三方增量对比
            next_factory = t_merge.rstrip() + "\n\n## vNext 新增段落\n新规范要求。\n"
            patched_specs = [
                (k, p, next_factory if k == k_merge else t, m, s)
                for k, p, t, m, s in AW._template_specs()
            ]
            with mock.patch.object(AW, "_template_specs", return_value=patched_specs):
                acts_next = AW.ensure_scaffold()
                self.assertEqual(acts_next[k_merge], "forked")
                up_next = AW.upgrade_status()
                self.assertEqual(up_next["pending_count"], 1)
                self.assertEqual(up_next["items"][0]["key"], k_merge)
                diff_next = AW.template_diff(k_merge)
                self.assertIn("vNext 新增段落", diff_next["factory_delta_diff"])


class MemoryCompactionAndBudgetTests(unittest.TestCase):
    def test_core_budget_compatibility_and_200_line_soft_warning(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            lines_text = "# 项目记忆\n" + "\n".join(f"- 规则 {i}" for i in range(210)) + "\n"
            AW.memory_file().write_text(lines_text, encoding="utf-8")

            chars, full, warn = AW.check_core_budget()
            self.assertEqual(chars, len(lines_text))
            self.assertFalse(full)
            self.assertFalse(warn)

            detail = AW.check_core_budget_detail()
            self.assertEqual(detail["soft_max_lines"], 200)
            self.assertGreater(detail["lines"], 200)
            self.assertTrue(detail["line_warn"])

    def test_tooldom_append_warns_above_35k_chars(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            dom = AW.tooldoms_dir() / "页码与引注核验.md"
            dom.write_text(dom.read_text(encoding="utf-8") + "\n" + ("字" * 35500) + "\n", encoding="utf-8")
            ok, msg = AW.append_memory("tools:页码与引注核验", "新增一条小经验。")
            self.assertTrue(ok)
            self.assertIn("3.5 万字", msg)

    def test_compact_memory_entries_backup_conservation_zero_dup_and_rollback(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(AW, "base_dir", return_value=Path(td)):
            AW.ensure_scaffold()
            AW.append_memory("core", "长期规则：中文引注不写同前注。")
            AW.append_memory("core", "已完成旧条目：2026年8月完成甲专题初稿并交付。")

            # dry_run 不改盘、不建备份
            dry = AW.compact_memory_entries(
                source="core",
                target="log",
                entry_snippets=["2026年8月完成甲专题初稿并交付"],
                summary_pointer="- 甲专题：已完成（详情见 变更日志.md）",
                dry_run=True,
            )
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["moved_count"], 1)
            self.assertIn("2026年8月完成甲专题初稿并交付", AW.memory_file().read_text(encoding="utf-8"))

            # 正式搬迁：整目录备份 + 字符守恒 + 零重复 + 原位写入指针
            res = AW.compact_memory_entries(
                source="core",
                target="log",
                entry_snippets=["2026年8月完成甲专题初稿并交付"],
                summary_pointer="- 甲专题：已完成（详情见 变更日志.md）",
                dry_run=False,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["conserved"])
            self.assertTrue(res["zero_duplicate"])
            self.assertTrue(Path(res["backup_dir"]).is_dir())
            self.assertTrue((Path(res["backup_dir"]) / "项目记忆.md").is_file())
            core_after = AW.memory_file().read_text(encoding="utf-8")
            log_after = AW.changelog_file().read_text(encoding="utf-8")
            self.assertNotIn("2026年8月完成甲专题初稿并交付", core_after)
            self.assertIn("- 甲专题：已完成（详情见 变更日志.md）", core_after)
            self.assertIn("中文引注不写同前注", core_after)
            self.assertIn("2026年8月完成甲专题初稿并交付", log_after)

            # 模糊/缺失片段拒绝
            with self.assertRaises(ValueError):
                AW.compact_memory_entries(source="core", target="log", entry_snippets=["根本不存在的条目"])

            # 校验失败触发完整回滚（含删除本次新建的目标文件）
            AW.append_memory("core", "待回滚测试条目：必须完整恢复回源文。")
            src_before_fail = AW.memory_file().read_text(encoding="utf-8")
            new_topic_path = AW.topics_dir() / "回滚测试主题.md"
            self.assertFalse(new_topic_path.exists())

            real_verify = AW._verify_compaction_integrity
            calls = {"n": 0}

            def fail_on_post_verify(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("模拟落盘后字符守恒校验失败")
                return real_verify(*args, **kwargs)

            with mock.patch.object(AW, "_verify_compaction_integrity", side_effect=fail_on_post_verify):
                with self.assertRaisesRegex(RuntimeError, "模拟落盘后字符守恒校验失败"):
                    AW.compact_memory_entries(
                        source="core",
                        target="topic:回滚测试主题",
                        entry_snippets=["待回滚测试条目"],
                    )

            self.assertEqual(AW.memory_file().read_text(encoding="utf-8"), src_before_fail)
            self.assertFalse(new_topic_path.exists())


class UpgradeHealthMaintenanceAndBackupTests(unittest.TestCase):
    def test_model_health_returns_not_required_in_api_mode(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(UH.C, "MODELS", Path(td)), \
                mock.patch.object(S, "is_api", return_value=True):
            res = UH.model_health()
        self.assertEqual(res["state"], "not_required")
        self.assertEqual(res["missing"], [])
        self.assertEqual(res["action"], "")

    def test_unaudited_implementation_changes_is_empty_and_pagemap_overrides_registered(self):
        self.assertEqual(UH.unaudited_implementation_changes(), {})
        self.assertIn("pagemap_overrides.json", BK.CORE_IN_DATA)

    def test_maintenance_audit_defaults_actionable_lint_unthemed_undeep_missing_keys_and_dups(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            papers = root / "papers.jsonl"
            papers.write_text(
                "\n".join([
                    json.dumps({"key": "K1", "title": "未成年人附条件不起诉研究", "author": "张三", "has_fulltext": True}, ensure_ascii=False),
                    json.dumps({"key": "K2", "title": "未成年人附条件不起诉研究！", "author": "李四", "has_fulltext": True}, ensure_ascii=False),
                    json.dumps({"key": "K3", "title": "少年法庭分流机制探析", "author": "王五", "has_fulltext": True}, ensure_ascii=False),
                    json.dumps({"key": "K4", "title": "损坏附件文献样本测试", "author": "赵六", "has_fulltext": True}, ensure_ascii=False),
                ]) + "\n",
                encoding="utf-8",
            )
            (state / "embedded_keys.txt").write_text("K1\n", encoding="utf-8")
            (state / "deep_extract_status.json").write_text(
                json.dumps({"version": 1, "items": {"K4": {"status": "invalid_pdf"}}}),
                encoding="utf-8",
            )
            (state / "wiki_suggestions.json").write_text(
                json.dumps({"items": [
                    {"key": "K1", "status": "updated"},
                    {"key": "K2", "status": "not_needed"},
                ]}),
                encoding="utf-8",
            )

            lint_payload = {
                "n_pages": 2,
                "n_issues": 2,
                "actionable_issues": 0,   # 全部已在待审稿修复，不应阻断 complete
                "issues": {"orphan": [{"id": "p1", "fix_pending_review": True}]},
                "unthemed_pages": ["p2"],
                "pending_reviews": [{"id": "p1", "title": "核验页", "age_days": 5}],
            }

            ws_dir = root / "ws"
            with mock.patch.object(AW, "base_dir", return_value=ws_dir), \
                    mock.patch.object(MT.C, "STATE", state), \
                    mock.patch.object(MT.C, "PAPERS_JSONL", papers), \
                    mock.patch.object(SAC, "summary_issues", return_value={}), \
                    mock.patch.object(SAC, "summary_keys", return_value=set()), \
                    mock.patch.object(S, "sac_conf", return_value={"generator": "agent"}), \
                    mock.patch.object(UH, "health", return_value={"template_items": [], "index": {"state": "current"}}), \
                    mock.patch.object(W, "lint", return_value=lint_payload):
                AW.ensure_scaffold()
                # 让 项目记忆.md 超过 200 行软警戒（字符数远低于 24k）
                AW.memory_file().write_text(
                    "# 项目记忆\n" + "\n".join(f"- 行{i}" for i in range(205)) + "\n",
                    encoding="utf-8",
                )
                # 破坏一份自定义工作流 Frontmatter 与 修改 说明.md
                (AW.skills_dir() / "坏头工作流.md").write_text("---\nkind: custom\n未闭合", encoding="utf-8")
                (AW.skills_dir() / "说明.md").write_text("# 被改过的说明\n", encoding="utf-8")

                res = MT.audit_all({"queue_keys": ["K3"]})
                res_all = MT.audit_all({"queue_keys": ["K3"]}, include_all_suggestions=True)

        # 1. 默认不含 all_items；include_all_suggestions=True 时返回
        self.assertNotIn("all_items", res["wiki"])
        self.assertEqual(res["wiki"]["total_items"], 2)
        self.assertEqual(res["wiki"]["resolved_counts"], {"updated": 1, "not_needed": 1})
        self.assertIn("all_items", res_all["wiki"])
        self.assertEqual(len(res_all["wiki"]["all_items"]), 2)

        # 2. actionable_issues==0 不进 wiki_lint；unthemed_pages 进 wiki_unthemed；memory_core_long / workspace_health / pending_reviews 进 reminders
        auto_kinds = {x["kind"] for x in res["auto"]}
        self.assertNotIn("wiki_lint", auto_kinds)
        self.assertIn("wiki_unthemed", auto_kinds)
        self.assertNotIn("memory_core_long", auto_kinds)
        rem_kinds = {x["kind"] for x in res["reminders"]}
        self.assertIn("memory_core_long", rem_kinds)
        self.assertIn("workspace_health", rem_kinds)
        self.assertIn("wiki_pending_reviews", rem_kinds)
        pr_rem = next(x for x in res["reminders"] if x["kind"] == "wiki_pending_reviews")
        self.assertEqual(pr_rem["max_age_days"], 5)

        # 3. undeep_keys 排除已深索(K1)、队列中(K3)、阻塞终态(K4) → 仅剩 K2
        self.assertEqual(res["undeep_count"], 1)
        self.assertEqual(res["undeep_keys"], ["K2"])

        # 4. summaries.missing_keys 含已深索但缺有效摘要的 K1
        self.assertEqual(res["summaries"]["missing_keys"], ["K1"])

        # 5. memory 200 行软警戒
        self.assertTrue(res["memory"]["core"]["line_warn"])
        self.assertEqual(res["memory"]["core"]["soft_max_lines"], 200)

        # 6. workspace_health 检出 Frontmatter 异常与 说明.md 篡改
        self.assertFalse(res["workspace_health"]["ok"])
        self.assertTrue(res["workspace_health"]["skills_readme_modified"])
        self.assertTrue(any(x["filename"] == "坏头工作流.md" for x in res["workspace_health"]["workflow_frontmatter_issues"]))

        # 7. duplicate_candidates 检出标准化标题重合的 K1/K2
        self.assertEqual(len(res["duplicate_candidates"]), 1)
        dup_keys = {x["key"] for x in res["duplicate_candidates"][0]["items"]}
        self.assertEqual(dup_keys, {"K1", "K2"})


class KbBridgeArticleAndProxyTests(unittest.TestCase):
    def test_article_label_supports_traditional_branch_japanese_and_foreign_statutes(self):
        self.assertEqual(KB.article_label("第26條之2"), "第26条之2")
        self.assertEqual(KB.article_label("第26-2条"), "第26条之2")
        self.assertEqual(KB.article_label("第26条-2"), "第26条之2")
        self.assertEqual(KB.article_label("第六條の五"), "第六条の五")
        self.assertEqual(KB.article_label("§1a"), "§ 1a")
        self.assertEqual(KB.article_label("Article 12"), "Art. 12")
        self.assertEqual(KB.article_label("Section 12"), "Section 12")
        self.assertEqual(KB.article_label("随便乱写的参数"), "")

    def test_do_read_invalid_article_exits_nonzero_instead_of_dumping_fulltext(self):
        fake_papers = {"STAT1": {"key": "STAT1", "title": "测试刑法", "has_fulltext": True, "stem": "STAT1"}}
        args = SimpleNamespace(key="STAT1", from_page=1, to_page=0, max_chars=20000, article="非法条号XYZ")
        with mock.patch.object(KB, "papers", return_value=fake_papers):
            with self.assertRaises(SystemExit) as ctx:
                KB.do_read(args)
        msg = str(ctx.exception)
        self.assertIn("无法解析条号参数", msg)
        self.assertIn("不会静默输出整部法全文", msg)
        self.assertIn("§ 1a", msg)

    def test_api_rerank_distinguishes_proxy_403_from_siliconflow_key_403(self):
        conf = {"base": "https://api.siliconflow.cn/v1", "key": "sk-fake", "rerank_model": "BAAI/bge-reranker-v2-m3"}

        # 情况 1：Tunnel connection failed: 403 Forbidden（出口代理拦截）
        tunnel_err = urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden"))
        with mock.patch.object(KB, "_post_json", side_effect=tunnel_err):
            with self.assertRaises(RuntimeError) as ctx1:
                KB.api_rerank("测试", ["正文一"], conf)
        self.assertIn("运行环境出口代理受限", str(ctx1.exception))
        self.assertIn("--no-rerank", str(ctx1.exception))

        # 情况 2：HTTP 403 + proxy/allowlist body
        with mock.patch.object(KB, "_post_json", return_value=(403, "host_not_allowed by egress proxy")):
            with self.assertRaises(RuntimeError) as ctx2:
                KB.api_rerank("测试", ["正文一"], conf)
        self.assertIn("运行环境出口代理受限", str(ctx2.exception))

        # 情况 3：真正的硅基流动 403（非代理）→ 仍报密钥/余额提示
        with mock.patch.object(KB, "_post_json", return_value=(403, '{"message":"Insufficient balance"}')):
            with self.assertRaises(RuntimeError) as ctx3:
                KB.api_rerank("测试", ["正文一"], conf)
        self.assertNotIn("出口代理受限", str(ctx3.exception))


class CheckGuidesSubsetTests(unittest.TestCase):
    def test_wave2a_check_guides_guards_all_pass(self):
        CG.FAILED.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            CG.check_template_factory_hashes()
            CG.check_backup_coverage()
            CG.check_index_contract_audit()
            CG.check_kb_memory_ssot()
        self.assertEqual(CG.FAILED, [], buf.getvalue())
        self.assertEqual(CG._CN_NUM["十一"], 11)
        self.assertEqual(CG._CN_NUM["十五"], 15)


if __name__ == "__main__":
    unittest.main()
