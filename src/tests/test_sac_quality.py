# -*- coding: utf-8 -*-
"""检索摘要质量闸门回归测试：不调用 LLM、不接触真实摘要库。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

import embed_index as E  # noqa: E402
import sac as SAC  # noqa: E402
import server  # noqa: E402
import settings as S  # noqa: E402


GOOD = ("本文研究程序正义如何影响当事人对裁判的接受，采用案例比较与访谈材料，"
        "发现参与机会、被尊重感和理由说明共同提升制度信任，并讨论了不同程序场景下的适用边界。")


class SacQualityTests(unittest.TestCase):
    def test_old_independent_summary_key_migrates_to_custom_source(self):
        old = {"sac": {"generator": "server", "enabled": True,
                       "base": "https://api.deepseek.com/v1", "key": "sk-old", "model": "deepseek-chat"}}
        with mock.patch.object(S, "load", return_value=old):
            conf = S.sac_conf()
        self.assertEqual(conf["source"], "custom")
        self.assertEqual(conf["key"], "sk-old")

    def test_summary_without_independent_key_defaults_to_reuse(self):
        old = {"sac": {"generator": "server", "enabled": True, "key": ""}}
        with mock.patch.object(S, "load", return_value=old):
            conf = S.sac_conf()
        self.assertEqual(conf["source"], "reuse")

    def test_reuse_summary_uses_only_siliconflow_retrieval_key(self):
        with mock.patch.object(S, "sac_conf", return_value={"generator": "server", "source": "reuse"}), \
                mock.patch.object(S, "api_conf", return_value={
                    "base": "https://api.siliconflow.cn/v1", "key": "sf-key",
                    "embed_model": "BAAI/bge-m3", "rerank_model": "BAAI/bge-reranker-v2-m3",
                }):
            conf = SAC._conf()
        self.assertEqual(conf["key"], "sf-key")
        self.assertEqual(conf["model"], "Qwen/Qwen2.5-7B-Instruct")

        with mock.patch.object(S, "sac_conf", return_value={"generator": "server", "source": "reuse"}), \
                mock.patch.object(S, "api_conf", return_value={
                    "base": "https://api.deepseek.com/v1", "key": "deepseek-key",
                }):
            conf = SAC._conf()
        self.assertEqual(conf["key"], "")

    def test_custom_summary_keeps_selected_vendor_model(self):
        custom = {"generator": "server", "source": "custom", "provider": "deepseek",
                  "base": "https://api.deepseek.com/v1", "key": "ds-key", "model": "deepseek-chat"}
        with mock.patch.object(S, "sac_conf", return_value=custom), \
                mock.patch.object(S, "api_conf") as api_conf:
            conf = SAC._conf()
        self.assertEqual(conf, custom)
        api_conf.assert_not_called()

    def test_summary_ui_exposes_two_direct_auto_generation_sources(self):
        html = (SRC / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("复用检索引擎的 SiliconFlow Key", html)
        self.assertIn("使用其他 AI 厂商", html)
        self.assertNotIn("高级：单独指定摘要", html)
        self.assertNotIn("复用检索引擎的 SiliconFlow Key</b>（推荐）", html)
        self.assertLess(html.index('value="server"'), html.index('id="sac-server-options"'))
        self.assertLess(html.index('id="sac-server-options"'), html.index('value="off"'))

    def test_home_guide_uses_agent_as_the_mainline(self):
        html = (SRC / "web" / "index.html").read_text(encoding="utf-8")
        guide = html[html.index('id="home-guide"'):html.index('id="panel-browse"')]
        headings = ["主线 · PaperPiggy + Agent", "连接 Agent", "布置第一项研究任务",
                    "让 Agent 安排深索与检索摘要", "让成果进入交付物和综述库",
                    "让 Agent 维护知识库"]
        for heading in headings:
            self.assertIn(heading, guide)
        self.assertEqual(sorted(guide.index(heading) for heading in headings),
                         [guide.index(heading) for heading in headings])
        self.assertNotIn("内置「对话」 vs", guide)

    def test_gate_accepts_concise_useful_summary_and_rejects_known_corruption_shapes(self):
        self.assertTrue(SAC.validate_summary(GOOD)[0])
        bad = [
            "?" * 180,
            "on " * 300,
            "该文仅有标题与期刊信息，无摘要和正文，因此无法概括研究方法与结论。" * 2,
            GOOD * 10,
            "太短",
        ]
        for text in bad:
            with self.subTest(text=text[:20]):
                self.assertFalse(SAC.validate_summary(text)[0])

    def test_gate_rejects_adjacent_chinese_repetition_and_broken_punctuation(self):
        bad = [
            GOOD + "研究同时说明程序参与的重要性重要性重要性，并提出后续改革方向。",
            GOOD + "该文比较了不同不同不同代际的制度态度与守法行为。",
            GOOD + "作者说明测量方法，测量方法主要采用量表与访谈。",
            GOOD + "研究设计，设计，设计了两轮调查以验证相关假设。",
            GOOD + "结论显示程序体验会影响制度信任，，，。并改变守法意愿。",
        ]
        for text in bad:
            with self.subTest(text=text[-30:]):
                ok, reason = SAC.validate_summary(text)
                self.assertFalse(ok)
                self.assertIn("片段：", reason)

    def test_gate_keeps_normal_repeated_technical_word_in_separate_phrases(self):
        normal = ("本文比较问卷设计、访谈设计与实验设计的差异，并考察程序正义、实体正义和结果评价。"
                  "研究使用多组样本检验制度信任的形成机制，结论说明不同方法各有适用边界。")
        self.assertTrue(SAC.validate_summary(normal)[0])
        # 2-3 字法学常用词相邻复现两次（如逗号隔开）不应误伤
        legal_normal = ("本文系统考察我国少年司法，司法实践中的分级干预机制与未成年人保护，"
                        "保护措施的实证运行效果，并围绕未成年，未成年人罪错行为治理提出制度完善路径。")
        self.assertTrue(SAC.validate_summary(legal_normal)[0])

    def test_agent_batch_is_atomic_when_one_summary_is_invalid(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "summaries.json"
            with mock.patch.object(SAC, "SUM_FILE", target):
                result = SAC.write_summaries([
                    {"key": "GOOD", "summary": GOOD},
                    {"key": "BAD", "summary": "?" * 180},
                ])
                self.assertEqual(result["written"], 0)
                self.assertEqual(result["errors"][0]["key"], "BAD")
                self.assertFalse(target.exists())

    def test_deep_agent_does_not_embed_a_rejected_summary_batch(self):
        q = server.DeepAgentQ(summaries=[
            server.DeepAgentSummary(key="BAD", summary="?" * 180)
        ])
        with mock.patch.object(server, "_run_stage_blocking") as run:
            result = server._deep_agent_run(q)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "summary_validation")
        self.assertEqual(result["summary_errors"][0]["key"], "BAD")
        run.assert_not_called()

    def test_only_valid_summaries_are_counted_and_loaded_for_embedding(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "summaries.json"
            target.write_text(json.dumps({"GOOD": GOOD, "BAD": "on " * 300}, ensure_ascii=False),
                              encoding="utf-8")
            with mock.patch.object(SAC, "SUM_FILE", target):
                self.assertEqual(SAC.summary_keys(), {"GOOD"})
                self.assertIn("BAD", SAC.summary_issues())
                self.assertEqual(set(E.load_summaries()), {"GOOD"})

    def test_paper_detail_separates_bibliographic_abstract_from_retrieval_summary(self):
        paper = {"key": "KEY", "stem": "KEY", "title": "标题", "abstract": "这是 Zotero 题录摘要。"}
        with mock.patch.object(server, "_load_papers", return_value={"KEY": paper}), \
                mock.patch.object(server, "is_deep", return_value=True), \
                mock.patch.object(server, "_extract_record", return_value={}), \
                mock.patch.object(server, "_deep_no_text_keys", return_value=set()), \
                mock.patch.object(server.W, "backlinks", return_value={"cited_by": []}), \
                mock.patch("grading_svc.evaluate_paper", return_value=None), \
                mock.patch.object(SAC, "inspect", return_value={"summary": GOOD, "valid": True, "reason": ""}):
            result = server.paper_detail("KEY")
        self.assertEqual(result["bibliographic_abstract"], "这是 Zotero 题录摘要。")
        self.assertEqual(result["retrieval_summary"], GOOD)
        self.assertTrue(result["retrieval_summary_valid"])

    def test_summary_snapshot_can_restore_replaced_and_new_items(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "summaries.json"
            target.write_text(json.dumps({"OLD": GOOD}, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(SAC, "SUM_FILE", target):
                snap = SAC.snapshot(["OLD", "NEW"])
                SAC.write_summaries([{"key": "OLD", "summary": GOOD + "补充"},
                                     {"key": "NEW", "summary": GOOD}])
                SAC.restore(snap)
                restored = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(restored, {"OLD": GOOD})

    def test_agent_maintenance_repair_writes_and_verifies_selected_summary(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "summaries.json"
            q = server.AgentSummaryRepairQ(summaries=[server.AgentSummaryItem(key="KEY", summary=GOOD)])
            with mock.patch.object(SAC, "SUM_FILE", target), \
                    mock.patch.object(S, "sac_conf", return_value={"generator": "agent"}), \
                    mock.patch.object(server, "_run_stage_blocking", return_value=0) as run_stage, \
                    mock.patch.object(server, "_unmark_deep"), \
                    mock.patch.object(server, "_deep_keys", return_value={"KEY"}), \
                    mock.patch.object(server.R, "load_all"), \
                    mock.patch.object(server, "_wiki_suggest_async"), \
                    mock.patch.object(server, "_drain_deep_queue"):
                result = server.maintenance_agent_summaries(q)
            self.assertTrue(result["ok"])
            self.assertEqual(result["written"], 1)
            self.assertIn("KEY", json.loads(target.read_text(encoding="utf-8")))
            run_stage.assert_called_once_with("deep_embed", ["--only-stem", "KEY"])


if __name__ == "__main__":
    unittest.main()
