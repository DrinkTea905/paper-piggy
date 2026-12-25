# -*- coding: utf-8 -*-
"""小猪链接分流器（Browser Router）单元测试与编译产物契约测试。

覆盖：
1. piggy_router.exe PE 子系统为 GUI（无黑框）；
2. 防死循环：Python 保存校验 + piggy_router.exe 运行时拒绝递归启动 + 已是自身时不覆盖旧 fallback；
3. 全四分支路由（/browser/jump、/jump、自定义域名/来源进程规则、日常兜底、停用透传）；
4. HKCU 注册/停用保护（当前系统默认仍是分流器时先提示切回）；
5. /browser/jump 与 dedicated_browser.open_url / _show_window 强化兜底。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import browser_router as BR
import dedicated_browser as DB


class BrowserRouterUnitTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="pp_br_test_")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.cfg_file = self.data / "browser_router.json"
        self.db_file = self.data / "dedicated_browser.json"
        for target, attr, val in (
            (BR, "CONFIG_FILE", self.cfg_file),
            (DB, "CONFIG_FILE", self.db_file),
        ):
            p = mock.patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_validate_fallback_rejects_self_loop_variants(self):
        exe = BR.router_exe_path()
        bad_cases = [
            f'"{exe}" "%1"',
            f'"{exe}" --config "{self.cfg_file}" "%1"',
            r'"D:\AnyFolder\piggy_router.exe" "%1"',
            r'"D:\AnyFolder\PIGGY_ROUTER.EXE" %1',
            r'"C:\Program Files\Edge\msedge.exe" PaperPiggyRouterURL %1',
            r'relative\msedge.exe "%1"',
            r'"C:\Windows\System32\cmd.bat" "%1"',
            "\"C:\\Edge\\msedge.exe\"\n\"%1\"",
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(BR.RouterError):
                    BR.validate_fallback_command(bad)

        ok_edge = r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --single-argument %1'
        self.assertEqual(ok_edge, BR.validate_fallback_command(ok_edge))

    def test_rules_normalization_and_validation(self):
        got = BR.normalize_rules([
            "CNKI.NET",
            {"type": "domain", "value": "https://www.scholar.example.org/item?id=1", "enabled": True},
            {"type": "domain", "value": "*.cnki.net", "enabled": True},  # 去重
            {"type": "process", "value": "WeChat", "enabled": True},
        ])
        self.assertEqual(
            [
                {"type": "domain", "value": "cnki.net", "enabled": True},
                {"type": "domain", "value": "www.scholar.example.org", "enabled": True},
                {"type": "process", "value": "wechat.exe", "enabled": True},
            ],
            got,
        )
        with self.assertRaises(BR.RouterError):
            BR.normalize_rules([{"type": "domain", "value": "127.0.0.1"}])
        with self.assertRaises(BR.RouterError):
            BR.normalize_rules([{"type": "process", "value": "piggy_router.exe"}])

    def test_no_personal_domain_examples_and_chromium_flags_aligned(self):
        br_src = (SRC / "browser_router.py").read_text(encoding="utf-8")
        html_src = (SRC / "web" / "index.html").read_text(encoding="utf-8")
        cs_src = (SRC / "router_src" / "piggy_router.cs").read_text(encoding="utf-8")
        self.assertNotIn("goofish.com", br_src.lower())
        self.assertNotIn("goofish.com", html_src.lower())
        for flag in (
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
        ):
            self.assertIn(flag, cs_src)

    def test_register_preserves_old_fallback_when_system_default_is_already_self(self):
        old_edge = r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --single-argument %1'
        BR.save_config({
            "enabled": True,
            "server_port": 8770,
            "fallback_command": old_edge,
            "dedicated_browser_config": str(self.db_file),
            "rules": [{"type": "domain", "value": "cnki.net", "enabled": True}],
        }, require_fallback=True)

        self_detected = {
            "https_prog_id": BR.PROG_ID,
            "http_prog_id": BR.PROG_ID,
            "prog_id": BR.PROG_ID,
            "command": f'"{BR.router_exe_path()}" "%1"',
            "executable": str(BR.router_exe_path()),
            "display_name": BR.APP_DISPLAY_NAME,
            "is_self": True,
            "is_https_self": True,
            "is_http_self": True,
        }
        writes = []

        def fake_set(root, subkey, name, value):
            writes.append((subkey, name, value))

        with mock.patch.object(BR, "detect_system_default_browser", return_value=self_detected), \
                mock.patch.object(BR, "_reg_set_str", side_effect=fake_set), \
                mock.patch.object(BR, "_notify_assoc_changed"), \
                mock.patch.object(BR, "registration_info", return_value={
                    "registered": True,
                    "registered_command": f'"{BR.router_exe_path()}" --config "{self.cfg_file}" "%1"',
                    "registered_path_matches": True,
                }):
            res = BR.register_router(open_settings=False)

        self.assertTrue(res["ok"])
        saved = json.loads(self.cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(old_edge, saved["fallback_command"])
        self.assertTrue(saved["enabled"])
        self.assertTrue(any(sk.endswith(rf"Classes\{BR.PROG_ID}\shell\open\command") for sk, _, _ in writes))
        self.assertTrue(any(sk.endswith(r"RegisteredApplications") and n == BR.CLIENT_NAME for sk, n, _ in writes))

    def test_unregister_blocks_when_system_default_is_still_self_unless_forced(self):
        self_detected = {
            "https_prog_id": BR.PROG_ID,
            "http_prog_id": BR.PROG_ID,
            "prog_id": BR.PROG_ID,
            "command": f'"{BR.router_exe_path()}" "%1"',
            "executable": str(BR.router_exe_path()),
            "display_name": BR.APP_DISPLAY_NAME,
            "is_self": True,
            "is_https_self": True,
            "is_http_self": True,
        }
        with mock.patch.object(BR, "detect_system_default_browser", return_value=self_detected), \
                mock.patch.object(BR, "_reg_delete_tree") as del_tree, \
                mock.patch.object(BR, "_reg_delete_value") as del_val:
            res = BR.unregister_router(force=False)
        self.assertFalse(res["ok"])
        self.assertTrue(res["need_switch_first"])
        del_tree.assert_not_called()
        del_val.assert_not_called()

        # 切回 Edge 后可顺利清理注册表
        edge_detected = {**self_detected, "https_prog_id": "MSEdgeHTM", "http_prog_id": "MSEdgeHTM",
                         "prog_id": "MSEdgeHTM", "is_self": False, "is_https_self": False, "is_http_self": False}
        with mock.patch.object(BR, "detect_system_default_browser", return_value=edge_detected), \
                mock.patch.object(BR, "_reg_delete_tree") as del_tree, \
                mock.patch.object(BR, "_reg_delete_value") as del_val, \
                mock.patch.object(BR, "_notify_assoc_changed"):
            res2 = BR.unregister_router(force=False)
        self.assertTrue(res2["ok"])
        self.assertEqual(2, del_tree.call_count)
        del_val.assert_called_once()


@unittest.skipUnless(sys.platform == "win32", "piggy_router.exe 仅在 Windows 上运行")
class NativeRouterExeTests(unittest.TestCase):
    def setUp(self):
        self.exe = BR.router_exe_path()
        self.assertTrue(self.exe.is_file(), f"缺少编译产物：{self.exe}")
        td = tempfile.TemporaryDirectory(prefix="pp_native_router_")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.cfg_path = self.root / "browser_router.json"
        self.out_path = self.root / "dryrun.json"

    def _run_dry(self, cfg_dict, url, parent=None):
        self.cfg_path.write_text(json.dumps(cfg_dict, ensure_ascii=False), encoding="utf-8")
        if self.out_path.exists():
            self.out_path.unlink()
        cmd = [
            str(self.exe),
            "--config", str(self.cfg_path),
            "--dry-run",
            "--dry-run-out", str(self.out_path),
        ]
        if parent:
            cmd.extend(["--parent", parent])
        cmd.append(url)
        rc = subprocess.call(cmd)
        data = json.loads(self.out_path.read_text(encoding="utf-8")) if self.out_path.is_file() else {}
        return rc, data

    def test_pe_subsystem_is_windows_gui_no_console(self):
        raw = self.exe.read_bytes()
        self.assertEqual(b"MZ", raw[:2])
        pe_off = int.from_bytes(raw[0x3C:0x40], "little")
        subsystem = int.from_bytes(raw[pe_off + 24 + 68:pe_off + 24 + 70], "little")
        self.assertEqual(2, subsystem, "piggy_router.exe 必须是 GUI 子系统（2），绝不弹控制台黑窗")

    def test_anti_self_loop_runtime_blocks_recursion(self):
        # 1. fallback 直接指向 piggy_router.exe 自身绝对路径
        rc1, d1 = self._run_dry({
            "enabled": True,
            "server_port": 8770,
            "fallback_command": f'"{self.exe}" "%1"',
            "rules": [],
        }, "https://www.baidu.com")
        self.assertEqual(2, rc1)
        self.assertEqual("blocked_self_loop", d1.get("action"))

        # 2. fallback 指向另一路径下的同名 piggy_router.exe
        rc2, d2 = self._run_dry({
            "enabled": True,
            "server_port": 8770,
            "fallback_command": r'"C:\Temp\piggy_router.exe" "%1"',
            "rules": [],
        }, "https://www.baidu.com")
        self.assertEqual(2, rc2)
        self.assertEqual("blocked_self_loop", d2.get("action"))

    def test_four_routing_branches_and_disabled_passthrough(self):
        edge_cmd = r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --single-argument %1'
        base_cfg = {
            "enabled": True,
            "server_port": 8770,
            "fallback_command": edge_cmd,
            "dedicated_browser_config": str(self.root / "dedicated_browser.json"),
            "rules": [
                {"type": "domain", "value": "cnki.net", "enabled": True},
                {"type": "process", "value": "wechat.exe", "enabled": True},
            ],
        }

        # Branch D: 普通日常链接走 Edge（--single-argument 保持无多余引号）
        rc, d = self._run_dry(base_cfg, "https://www.baidu.com/s?wd=hello")
        self.assertEqual(0, rc)
        self.assertEqual("fallback", d["action"])
        self.assertEqual(
            r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --single-argument https://www.baidu.com/s?wd=hello',
            d["command"],
        )

        # Branch A: /browser/jump（含 URL 编码参数）
        rc, d = self._run_dry(
            base_cfg,
            "http://127.0.0.1:8770/browser/jump?url=https%3A%2F%2Fwww.example.com%2Fp%3Fa%3D1%26b%3D2",
        )
        self.assertEqual(0, rc)
        self.assertEqual("branch_a_browser_jump", d["action"])
        self.assertIn("&json=1", d["command"])
        self.assertEqual("target=https://www.example.com/p?a=1&b=2", d["detail"])

        # Branch B: /jump（Zotero 静默触发 + 离线降级 URI 提取）
        rc, d = self._run_dry(base_cfg, "http://localhost:8770/jump?key=ABCD1234&page=9")
        self.assertEqual(0, rc)
        self.assertEqual("branch_b_zotero_jump", d["action"])
        self.assertEqual("http://127.0.0.1:8770/jump?key=ABCD1234&page=9&json=1", d["command"])
        self.assertIn("zotero://select/library/items/ABCD1234", d.get("detail", ""))

        # Branch B 非 Zotero 键不构造 zotero://select 兜底
        rc, d = self._run_dry(base_cfg, "http://localhost:8770/jump?key=STAT-2024")
        self.assertEqual(0, rc)
        self.assertEqual("branch_b_zotero_jump", d["action"])
        self.assertNotIn("zotero://", d.get("detail", ""))

        # Branch C1: 自定义域名规则
        rc, d = self._run_dry(base_cfg, "https://kns.cnki.net/kcms/detail.aspx")
        self.assertEqual(0, rc)
        self.assertEqual("branch_c_rule_dedicated", d["action"])
        self.assertEqual("domain:cnki.net", d["detail"])

        # Branch C2: 自定义来源进程规则
        rc, d = self._run_dry(base_cfg, "https://www.example.org/doc", parent="WeChat.exe")
        self.assertEqual(0, rc)
        self.assertEqual("branch_c_rule_dedicated", d["action"])
        self.assertEqual("process:wechat.exe", d["detail"])

        # Disabled: 停用后全部透传给原默认浏览器
        disabled_cfg = {**base_cfg, "enabled": False}
        rc, d = self._run_dry(disabled_cfg, "https://kns.cnki.net/kcms/detail.aspx")
        self.assertEqual(0, rc)
        self.assertEqual("disabled_fallback", d["action"])

    def test_zotero_jump_offline_does_not_fail_silently_with_zero(self):
        """当 PaperPiggy 本地服务未运行且无法通过 zotero:// 降级时，/jump 不得静默返回 0。"""
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            unused_port = s.getsockname()[1]

        cfg = {
            "enabled": True,
            "server_port": unused_port,
            "fallback_command": r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --single-argument %1',
            "rules": [],
        }
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        # 非 8 位 Zotero 键且端口未监听：必须返回非 0 退出码
        rc = subprocess.call(
            [
                str(self.exe),
                "--config", str(self.cfg_path),
                f"http://127.0.0.1:{unused_port}/jump?key=STAT-OFFLINE-TEST",
            ],
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        self.assertEqual(1, rc)

    def test_zotero_jump_requires_json_ok_true(self):
        """只有本地服务返回 HTTP 200 且 JSON ok=true 才算成功；HTML 200 或缺 ok 的响应必须按失败降级。"""
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        cases = [
            (b"<html>not paperpiggy</html>", "text/html", 1),
            (b"{}", "application/json", 1),
            (b'{"ok": false, "msg": "not found"}', "application/json", 1),
            (b'{"ok": true, "key": "STAT-OK"}', "application/json", 0),
        ]
        for body_bytes, ctype, expected_rc in cases:
            with self.subTest(body=body_bytes):
                class _Handler(BaseHTTPRequestHandler):
                    def do_GET(self):
                        self.send_response(200)
                        self.send_header("Content-Type", ctype)
                        self.end_headers()
                        self.wfile.write(body_bytes)

                    def log_message(self, *args):
                        pass

                srv = HTTPServer(("127.0.0.1", 0), _Handler)
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    cfg = {
                        "enabled": True,
                        "server_port": port,
                        "fallback_command": r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --single-argument %1',
                        "rules": [],
                    }
                    self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
                    rc = subprocess.call(
                        [
                            str(self.exe),
                            "--config", str(self.cfg_path),
                            f"http://127.0.0.1:{port}/jump?key=STAT-CHECK",
                        ],
                        creationflags=0x08000000 if os.name == "nt" else 0,
                    )
                    self.assertEqual(expected_rc, rc)
                finally:
                    srv.shutdown()
                    srv.server_close()


class ServerRouterApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        import server as SRV
        self.client = TestClient(SRV.app)

    def test_browser_jump_validates_self_loop_and_extracts_unescaped_url(self):
        with mock.patch.object(DB, "open_url", side_effect=lambda u, **_kw: DB._validate_jump_url(u)):
            r_loop = self.client.get(
                "/browser/jump",
                params={"url": "http://127.0.0.1:8770/browser/jump?url=https://example.com", "json": 1},
            )
            self.assertEqual(409, r_loop.status_code)
            self.assertFalse(r_loop.json()["ok"])

        captured = {}

        def fake_open_url(url, activate=True, reuse=True):
            captured["url"] = url
            captured["activate"] = activate
            captured["reuse"] = reuse
            return {"ok": True, "url": url, "activated": True, "reused": False, "pid": 4321}

        with mock.patch.object(DB, "open_url", side_effect=fake_open_url):
            r = self.client.get("/browser/jump?url=https://example.com/a?x=1&y=2&reuse=1&json=1")
            self.assertEqual(200, r.status_code)
            self.assertTrue(r.json()["ok"])
            self.assertEqual("https://example.com/a?x=1&y=2", captured["url"])

    def test_router_api_rejects_self_loop_and_cross_site(self):
        r_status = self.client.get("/browser/router/status")
        self.assertEqual(200, r_status.status_code)
        self.assertIn("system_default", r_status.json())

        r_bad = self.client.post(
            "/browser/router/config",
            json={"fallback_command": r'"D:\PaperPiggy\app\bin\piggy_router.exe" "%1"'},
        )
        self.assertEqual(400, r_bad.status_code)
        self.assertIn("死循环", r_bad.json()["detail"])

        r_csrf = self.client.post(
            "/browser/router/register",
            json={"open_settings": False},
            headers={"sec-fetch-site": "cross-site"},
        )
        self.assertEqual(403, r_csrf.status_code)


if __name__ == "__main__":
    unittest.main()
