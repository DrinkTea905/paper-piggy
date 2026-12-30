# -*- coding: utf-8 -*-
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

import agent_ws as AW  # noqa: E402
import config as C  # noqa: E402
import mcp_server as MCP  # noqa: E402
import server  # noqa: E402


class T3GlobalMcpAndCrossDirTests(unittest.TestCase):
    def test_agent_mcp_config_includes_t3_prompt_for_default_and_custom_port(self):
        cfg = server.agent_mcp_config()
        self.assertIn("t3_prompt", cfg)
        prompt = cfg["t3_prompt"]
        self.assertIn("t3_mcp_server_update", prompt)
        self.assertIn("不要传 projectId", prompt)
        self.assertIn(cfg["mcp_name"], prompt)
        self.assertIn(json.dumps(str(C.APP / "mcp_server.py"), ensure_ascii=False), prompt)

        with mock.patch.object(C, "DAEMON_PORT", 8771), \
             mock.patch.object(C, "DEFAULT_DAEMON_PORT", 8770), \
             mock.patch.object(C, "MCP_NAME", "localkb-8771"):
            cfg_alt = server.agent_mcp_config()
        self.assertIn("localkb-8771", cfg_alt["t3_prompt"])
        self.assertIn("LOCALKB_PORT", cfg_alt["t3_prompt"])
        self.assertIn("8771", cfg_alt["t3_prompt"])

    def test_frontend_wires_t3_code_tab_and_copy_target(self):
        html = (SRC / "web" / "index.html").read_text(encoding="utf-8")
        js = (SRC / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('data-agtab="t3"', html)
        self.assertIn('data-agpane="t3"', html)
        self.assertIn('id="ag-t3"', html)
        self.assertIn('data-copy="ag-t3"', html)
        self.assertIn('d.t3_prompt', js)

    def _run_self_check_with_t3(self, t3_settings_obj, daemon_port=8770, mcp_name="localkb"):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            t3_cfg = home / ".t3" / "userdata" / "settings.json"
            t3_cfg.parent.mkdir(parents=True, exist_ok=True)
            t3_cfg.write_text(json.dumps(t3_settings_obj, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(server.Path, "home", return_value=home), \
                 mock.patch.object(C, "DAEMON_PORT", daemon_port), \
                 mock.patch.object(C, "DEFAULT_DAEMON_PORT", 8770), \
                 mock.patch.object(C, "MCP_NAME", mcp_name):
                res = server.agent_doctor()
        return next(c for c in res["checks"] if c["id"] == "mcp_clients")

    def test_self_check_recognizes_t3_global_nested_transport_states(self):
        expected_mcp = str((C.APP / "mcp_server.py").resolve())

        # 1. 正常对齐（嵌套 transport + enabled=true）
        ok_chk = self._run_self_check_with_t3({
            "mcpServers": {
                "localkb": {
                    "enabled": True,
                    "transport": {
                        "type": "stdio",
                        "command": "D:\\PaperPiggy\\python\\pythonw.exe",
                        "args": [expected_mcp],
                        "env": [],
                    },
                }
            }
        })
        self.assertEqual(ok_chk["status"], "ok")
        self.assertIn("T3 Code 全局配置已对齐当前实例", ok_chk["detail"])

        # 2. 已停用
        disabled_chk = self._run_self_check_with_t3({
            "mcpServers": {
                "localkb": {
                    "enabled": False,
                    "transport": {"type": "stdio", "args": [expected_mcp], "env": []},
                }
            }
        })
        self.assertEqual(disabled_chk["status"], "warn")
        self.assertIn("停用", disabled_chk["detail"])

        # 3. 路径指向旧实例
        stale_chk = self._run_self_check_with_t3({
            "mcpServers": {
                "localkb": {
                    "enabled": True,
                    "transport": {"type": "stdio", "args": ["C:\\OldPaperPiggy\\app\\mcp_server.py"], "env": []},
                }
            }
        })
        self.assertEqual(stale_chk["status"], "warn")
        self.assertIn("指向了另一个目录或旧实例", stale_chk["detail"])

        # 4. 非默认端口：env 列表匹配与不匹配
        port_bad = self._run_self_check_with_t3({
            "mcpServers": {
                "localkb-8771": {
                    "enabled": True,
                    "transport": {
                        "type": "stdio",
                        "args": [expected_mcp],
                        "env": [{"name": "LOCALKB_PORT", "value": "8770"}],
                    },
                }
            }
        }, daemon_port=8771, mcp_name="localkb-8771")
        self.assertEqual(port_bad["status"], "warn")
        self.assertIn("端口与当前实例不一致", port_bad["detail"])

        port_ok = self._run_self_check_with_t3({
            "mcpServers": {
                "localkb-8771": {
                    "enabled": True,
                    "transport": {
                        "type": "stdio",
                        "args": [expected_mcp],
                        "env": [{"name": "LOCALKB_PORT", "value": "8771"}],
                    },
                }
            }
        }, daemon_port=8771, mcp_name="localkb-8771")
        self.assertEqual(port_ok["status"], "ok")
        self.assertIn("T3 Code 全局配置已对齐当前实例", port_ok["detail"])

    def test_mcp_instructions_include_synced_generic_rules_and_custom_agents_detection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (root / "run_localkb.py").write_text("# stub", encoding="utf-8")
            with mock.patch.object(C, "DATA", data_dir), \
                 mock.patch.object(AW, "base_dir", return_value=root):
                AW.ensure_scaffold()
                # 出厂 AGENTS.md 不应触发“已自定义”警告
                info_factory = AW.custom_root_entry_info()
                self.assertTrue(info_factory["exists"])
                self.assertFalse(info_factory["customized"])
                ins_factory = MCP.instructions()
                self.assertNotIn("检测到用户已自定义根入口规则文件", ins_factory)
                # 验证出厂高优先级通用规则已同步到 MCP instructions
                for phrase in (
                    "写作总则（不自我设限与去叠甲）",
                    "删句过滤器",
                    "收稿先确认任务",
                    "查法条三步顺序",
                    "允许 AI 助手后台静默拉起专用浏览器",
                ):
                    self.assertIn(phrase, ins_factory)

                # 用户定制 AGENTS.md 后，instructions 与 read_project_memory(core) 均应提示跨目录读取
                agents_p = root / "AGENTS.md"
                agents_p.write_text(
                    agents_p.read_text(encoding="utf-8") + "\n\n## 我的个人最高优先级规则\n- 自定义测试条款\n",
                    encoding="utf-8",
                )
                info_custom = AW.custom_root_entry_info()
                self.assertTrue(info_custom["customized"])
                ins_custom = MCP.instructions()
                self.assertIn("检测到用户已自定义根入口规则文件", ins_custom)
                self.assertIn(str(agents_p), ins_custom)

                head, _body = MCP._memory_view_text(AW, full=False, space_id="default")
                self.assertIn("用户已自定义根入口规则文件", head)
                self.assertIn(str(agents_p), head)

    def test_mcp_stdio_none_and_stderr_none_log_gracefully(self):
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            with mock.patch.object(C, "LOGS", logs_dir), \
                 mock.patch.object(sys, "stdin", None), \
                 mock.patch.object(sys, "stdout", None), \
                 mock.patch.object(sys, "stderr", None):
                MCP.main()
            log_file = logs_dir / "mcp_server.log"
            self.assertTrue(log_file.is_file())
            txt = log_file.read_text(encoding="utf-8")
            self.assertIn("sys.stdin 或 sys.stdout 为 None", txt)

    def test_mcp_doc_uses_pythonw_and_documents_t3_and_log(self):
        doc = (SRC / "MCP接入说明.md").read_text(encoding="utf-8")
        self.assertNotIn(r"\python\python.exe", doc)
        self.assertNotIn(r"\\python\\python.exe", doc)
        self.assertIn("pythonw.exe", doc)
        self.assertIn("T3 Code", doc)
        self.assertIn("mcp_server.log", doc)


if __name__ == "__main__":
    unittest.main()
