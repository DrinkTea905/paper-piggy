from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
INSTALLER = ROOT / "installer"
WEB = SRC / "web"

if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _load_brand_exe():
    spec = importlib.util.spec_from_file_location("paperpiggy_brand_exe_test", INSTALLER / "brand_exe.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DesktopFrameContractTests(unittest.TestCase):
    def test_win_frame_module_safe_handles_empty_window(self) -> None:
        import win_frame

        self.assertEqual(win_frame.get_hwnd(None), 0)
        self.assertFalse(win_frame.is_attached(None))
        self.assertFalse(win_frame.is_maximized(None))
        self.assertFalse(win_frame.attach(None))
        self.assertFalse(win_frame.minimize(None))
        self.assertFalse(win_frame.toggle_maximize(None))
        self.assertFalse(win_frame.close_window(None))
        self.assertFalse(win_frame.start_drag(None))
        self.assertFalse(win_frame.start_hit_action(None, "n"))
        self.assertFalse(win_frame.start_hit_action(None, "invalid-edge"))
        self.assertFalse(win_frame.set_theme(None, "dark", "#121110"))
        for edge in ("caption", "n", "nw", "ne", "w", "e", "s", "sw", "se"):
            self.assertIn(edge, win_frame._HIT_CODES)

    def test_launcher_jsapi_exposes_window_controls(self) -> None:
        import launcher

        for method in (
            "desktop_frame_info",
            "win_minimize",
            "win_toggle_maximize",
            "win_close",
            "win_start_drag",
            "win_start_resize",
            "win_set_theme",
        ):
            self.assertTrue(callable(getattr(launcher._JsApi, method, None)), method)

    def test_frontend_window_controls_markup_and_icons(self) -> None:
        html = (WEB / "index.html").read_text(encoding="utf-8")
        css = (WEB / "style.css").read_text(encoding="utf-8")
        icons = (WEB / "icons.js").read_text(encoding="utf-8")
        app_js = (WEB / "app.js").read_text(encoding="utf-8")

        self.assertIn('id="win-controls"', html)
        self.assertIn('aria-label="窗口控制" hidden', html)
        for bid in ('id="win-min"', 'id="win-max"', 'id="win-close"', 'id="win-resize-strip"'):
            self.assertIn(bid, html)
        for ic_name in ('"win-min":', '"win-max":', '"win-restore":', '"win-close":'):
            self.assertIn(ic_name, icons)
        self.assertIn('data-desktop-frame="1"', css)
        self.assertIn('data-win-maximized="1"', css)
        self.assertIn("background: transparent;", css)
        self.assertIn(".modal:not([hidden])", css)
        self.assertIn("desktop_frame_info", app_js)
        self.assertIn("win_start_drag", app_js)
        self.assertIn("win_start_resize", app_js)
        self.assertIn("__ppSetWinMaximized", app_js)


class BrandedLauncherTests(unittest.TestCase):
    def test_updater_prefers_branded_launcher_and_detects_missing_in_bundle(self) -> None:
        import updater

        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            py = bundle / "python"
            py.mkdir(parents=True)
            (bundle / "run_localkb.py").write_text("# stub\n", encoding="utf-8")
            (py / "pythonw.exe").write_bytes(b"")

            with mock.patch.object(updater, "BUNDLE_DIR", bundle):
                self.assertEqual(Path(updater._desktop_launcher()), py / "pythonw.exe")
                if sys.platform == "win32":
                    self.assertIn("「论文小猪」专用启动程序", updater.missing_runtime_components())
                (py / "PaperPiggy.exe").write_bytes(b"")
                self.assertEqual(Path(updater._desktop_launcher()), py / "PaperPiggy.exe")
                if sys.platform == "win32":
                    self.assertNotIn("「论文小猪」专用启动程序", updater.missing_runtime_components())

    @unittest.skipUnless(sys.platform == "win32", "PE 资源写入仅在 Windows 运行")
    def test_brand_exe_embeds_chinese_description_version_and_icon(self) -> None:
        import ctypes
        import icon_utils

        brand_exe = _load_brand_exe()
        src_pyw = Path(sys.executable).with_name("pythonw.exe")
        if not src_pyw.is_file():
            self.skipTest("当前环境无 pythonw.exe")

        with tempfile.TemporaryDirectory() as td:
            ico = Path(td) / "PaperPiggy.ico"
            icon_utils.ensure_multi_size_ico(WEB / "PaperPiggy.png", ico, force=True)
            # 复制到临时目录测试 PE 资源写入（不执行，因 python312.dll 在原目录；实机执行由 build_bundle 验证）
            dst = Path(td) / "PaperPiggy.exe"
            brand_exe.build_branded_exe(src_pyw, dst, ico, "9.8.7", verify_exec=False)
            self.assertEqual(brand_exe.read_file_description(dst), "论文小猪")
            self.assertEqual(brand_exe.read_file_version_tuple(dst), (9, 8, 7, 0))
            self.assertTrue(brand_exe.has_embedded_icon(dst))
            icon_count = ctypes.windll.shell32.ExtractIconW(0, str(dst), -1)
            self.assertGreaterEqual(icon_count, 1)

    def test_pythonw_executable_prefers_branded_exe_and_falls_back(self) -> None:
        import launcher
        import localkb
        import mcp_server

        for mod in (launcher, mcp_server, localkb):
            with tempfile.TemporaryDirectory() as td:
                bundle = Path(td)
                py = bundle / "python"
                app = bundle / "app"
                py.mkdir(parents=True)
                app.mkdir(parents=True)
                py_exe = py / "python.exe"
                pyw_exe = py / "pythonw.exe"
                branded = py / "PaperPiggy.exe"
                py_exe.write_bytes(b"")
                pyw_exe.write_bytes(b"")

                with mock.patch.object(mod.sys, "executable", str(py_exe)), \
                        mock.patch.object(mod.C, "APP", app):
                    self.assertEqual(Path(mod._pythonw_executable()), pyw_exe, mod.__name__)
                    branded.write_bytes(b"")
                    self.assertEqual(Path(mod._pythonw_executable()), branded, mod.__name__)

    def test_mcp_config_keeps_pythonw_when_server_runs_under_branded_exe(self) -> None:
        import server

        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td)
            py = bundle / "python"
            app = bundle / "app"
            py.mkdir(parents=True)
            app.mkdir(parents=True)
            py_exe = py / "python.exe"
            pyw_exe = py / "pythonw.exe"
            branded = py / "PaperPiggy.exe"
            for p in (py_exe, pyw_exe, branded):
                p.write_bytes(b"")

            with mock.patch.object(server.sys, "executable", str(branded)), \
                    mock.patch.object(server.C, "APP", app):
                cfg = server.agent_mcp_config()
            if sys.platform == "win32":
                self.assertEqual(Path(cfg["python"]), pyw_exe)
            else:
                self.assertEqual(Path(cfg["python"]), py_exe)
            self.assertNotIn("PaperPiggy.exe", cfg["python"])
            self.assertNotIn("PaperPiggy.exe", cfg["claude_cmd"])
            self.assertNotIn("PaperPiggy.exe", cfg["codex_toml"])
            self.assertNotIn("PaperPiggy.exe", cfg["mcp_json"])
            self.assertNotIn("PaperPiggy.exe", cfg.get("browser_mcp_json", ""))


if __name__ == "__main__":
    unittest.main()
