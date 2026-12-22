# -*- coding: utf-8 -*-
"""PaperPiggy v1.6.0 第二阶段代码工具升级测试（docx_kit / zotero_fields / draft_gate）。"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import docx_kit as DK
import zotero_fields as ZF
import draft_gate as DG


def _build_sample_docx(td: Path, md_text: str, name: str = "sample.docx") -> Path:
    md_p = td / (Path(name).stem + ".md")
    md_p.write_text(md_text, encoding="utf-8")
    out_p = td / name
    DK.build_manuscript_docx(md_p, out_p, title="测试论文")
    return out_p


class Phase2DocxKitTests(unittest.TestCase):
    def test_ascii_tempdir_is_pure_ascii(self):
        tmpdir, _short = DK._make_ascii_tempdir(prefix="pp_test_")
        try:
            self.assertTrue(os.path.isdir(tmpdir))
            self.assertTrue(tmpdir.isascii(), f"非纯 ASCII 路径: {tmpdir}")
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_normalize_corner_quotes_preserves_japanese_kana(self):
        cn = "本文认为「最小干预」包含『教育优先』原则。"
        self.assertEqual(DK.normalize_corner_quotes(cn), "本文认为“最小干预”包含‘教育优先’原则。")
        jp = "日本の少年法は「保護処分」を定める。"
        self.assertEqual(DK.normalize_corner_quotes(jp), jp)

    def test_anti_overwrite_guard_detects_hash_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "target.docx"
            p.write_bytes(b"original-content")
            good_sha = hashlib.sha256(b"original-content").hexdigest()
            DK._check_anti_overwrite(p, good_sha)
            with self.assertRaises(ValueError):
                DK._check_anti_overwrite(p, "0" * 64)

    def test_strip_comments_removes_all_four_parts_and_keeps_people_xml(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            base = _build_sample_docx(tdp, "# 标题\n\n这是一段带批注的正文。\n")
            with_comments = tdp / "with_comments.docx"
            # 注入批注部件 + 正文 commentRangeStart/End/Reference + people.xml
            with zipfile.ZipFile(base, "r") as zin, zipfile.ZipFile(with_comments, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    raw = zin.read(item.filename)
                    if item.filename == "word/document.xml":
                        s = raw.decode("utf-8").replace(
                            "</w:p>",
                            '<w:commentRangeStart w:id="1"/><w:commentRangeEnd w:id="1"/>'
                            '<w:r><w:commentReference w:id="1"/></w:r></w:p>',
                            1,
                        )
                        raw = s.encode("utf-8")
                    elif item.filename == "word/_rels/document.xml.rels":
                        s = raw.decode("utf-8").replace(
                            "</Relationships>",
                            '<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="comments.xml"/>'
                            '<Relationship Id="rId100" Type="http://schemas.microsoft.com/office/2011/relationships/commentsExtended" Target="commentsExtended.xml"/>'
                            "</Relationships>",
                        )
                        raw = s.encode("utf-8")
                    elif item.filename == "[Content_Types].xml":
                        s = raw.decode("utf-8").replace(
                            "</Types>",
                            '<Override PartName="/word/comments.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>'
                            '<Override PartName="/word/commentsExtended.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtended+xml"/>'
                            "</Types>",
                        )
                        raw = s.encode("utf-8")
                    zout.writestr(item, raw)
                zout.writestr("word/comments.xml", b"<w:comments xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'/>")
                zout.writestr("word/commentsExtended.xml", b"<w15:commentsEx xmlns:w15='http://schemas.microsoft.com/office/word/2012/wordml'/>")
                zout.writestr("word/people.xml", b"<w15:people xmlns:w15='http://schemas.microsoft.com/office/word/2012/wordml'/>")

            cleaned = tdp / "cleaned.docx"
            res = DK.strip_comments(with_comments, cleaned)
            self.assertTrue(res["ok"])
            self.assertEqual(res["removed_refs"], 3)
            self.assertIn("word/comments.xml", res["removed_parts"])
            self.assertIn("word/commentsExtended.xml", res["removed_parts"])
            with zipfile.ZipFile(cleaned, "r") as z:
                names = set(z.namelist())
                self.assertNotIn("word/comments.xml", names)
                self.assertNotIn("word/commentsExtended.xml", names)
                self.assertIn("word/people.xml", names)
                doc_xml = z.read("word/document.xml").decode("utf-8")
                self.assertNotIn("commentReference", doc_xml)

    def test_apply_track_changes_and_verify_original_reconstruct(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            orig = _build_sample_docx(tdp, "# 标题\n\n未成年人司法制度应当坚持教育为主原则。\n")
            tracked = tdp / "tracked.docx"
            res = DK.apply_track_changes(
                orig,
                tracked,
                [{"old": "教育为主原则", "new": "最有利于未成年人原则"}],
                author="审校者",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["applied_count"], 1)
            self.assertTrue(res["original_reconstruct_verify"]["ok"])

            # 独立调用 verify_track_changes_original 确认匹配
            chk = DK.verify_track_changes_original(orig, tracked)
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["mismatch_count"], 0)

            # 篡改原稿后应检出不匹配
            tampered = _build_sample_docx(tdp, "# 标题\n\n完全不同的另一句话。\n", name="tampered.docx")
            bad = DK.verify_track_changes_original(tampered, tracked)
            self.assertFalse(bad["ok"])
            self.assertGreater(bad["mismatch_count"], 0)

    def test_move_note_refs_before_punct(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            # 故意把注码放在句号之后
            src = _build_sample_docx(tdp, "# 标题\n\n这是一句测试。[^1]\n\n[^1]: 测试脚注内容。\n")
            fixed = tdp / "fixed.docx"
            res = DK.move_note_refs_before_punct(src, fixed)
            self.assertTrue(res["ok"])
            self.assertEqual(res["moved_count"], 1)
            # 经 draft_gate cn-law-strict 确认不再报注码在标点后
            gate = DG.audit_file(fixed, mode="draft", profile="cn-law-strict")
            self.assertEqual(gate["hard_fails"].get("note_after_punct", []), [])


class Phase2ZoteroAndDraftGateTests(unittest.TestCase):
    def test_unstick_zotero_dialog_runs_safely(self):
        res = ZF.unstick_zotero_dialog()
        self.assertTrue(res["ok"])
        self.assertIn("closed_count", res)
        self.assertIsInstance(res["office_windows"], list)

    def test_draft_gate_hangul_hedge_and_custom_rules(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "draft.md"
            p.write_text(
                "# 一、这是一个刻意超过常规长度并且非常非常长的测试标题名称\n\n"
                "该指标反映的是未成年人分流效果，谨此说明。此处引用了有论述称人民法院的观点，另混入韩文 테스트。\n",
                encoding="utf-8",
            )
            # 默认 general 放行（不因学科偏好判失败）
            r_gen = DG.audit_file(p, mode="draft", profile="general")
            self.assertTrue(r_gen["ok"])

            # cn-law 下韩文与对冲词作为温和提醒出现，永不判失败
            r_law = DG.audit_file(p, mode="draft", profile="cn-law")
            self.assertTrue(r_law["ok"])
            self.assertIn("hangul_leak", r_law["advisories"])
            self.assertIn("hedge_tone", r_law["advisories"])

            # opt-in custom_rules 开启硬禁项（forbid_hangul + 通用 forbid_phrases + skip_title_len）
            r_custom = DG.audit_file(
                p,
                mode="draft",
                profile="cn-law",
                custom_rules={
                    "forbid_hangul": True,
                    "forbid_phrases": ["有论述"],
                    "skip_title_len": True,
                },
            )
            self.assertFalse(r_custom["ok"])
            self.assertTrue(r_custom["hard_fails"].get("hangul_leak"))
            self.assertTrue(r_custom["hard_fails"].get("custom_forbidden_phrases"))
            self.assertNotIn("heading_length_outside_8_15", r_custom["advisories"])

    def test_draft_gate_cli_default_profile_remains_general(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cli.md"
            p.write_text("# 标题\n\n普通中文段落，测试——破折号。\n", encoding="utf-8")
            out = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parents[1] / "draft_gate.py"), str(p), "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            payload = json.loads(out.stdout)
            self.assertEqual(payload["profile"], "general")


if __name__ == "__main__":
    unittest.main()
