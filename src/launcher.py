# -*- coding: utf-8 -*-
"""
PaperPiggy 启动器 —— pywebview 原生应用窗口（真应用，非浏览器标签、非 Edge）。
后台起 server → 等就绪 → 原生窗口打开 UI；关窗口即停本次服务、退出。
双击 启动.bat（pythonw，无黑窗）调用本文件。
pywebview 不可用（如缺 WebView2 运行时）时自动回退系统浏览器，并给出可见提示。
"""
import subprocess, sys, time, socket, os, threading
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C
import requests
from icon_utils import ensure_multi_size_ico


def _ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _logline(msg):
    """写 launcher.log（pythonw 无控制台，日志是唯一诊断途径）。"""
    try:
        C.LOGS.mkdir(parents=True, exist_ok=True)
        with open(C.LOGS / "launcher.log", "a", encoding="utf-8", errors="replace") as f:
            f.write(f"[{_ts()}] {msg}\n")
    except Exception:
        pass


def _notify(title, msg):
    """给用户一个可见提示（pythonw 无黑窗，出错/回退必须用弹窗而非 print，否则用户对着空屏干等）。"""
    if sys.platform == "win32":
        try:
            import ctypes
            # 0x40=信息图标；0x40000=置顶，确保能看到
            ctypes.windll.user32.MessageBoxW(0, str(msg), str(title), 0x40 | 0x40000)
            return
        except Exception:
            pass
    _logline(f"{title}：{msg}")


def _is_localkb_health(j):
    """校验 /health 响应确实来自本应用，避免把占用 8770 的别的服务误判成本应用（P2）。"""
    return (isinstance(j, dict)
            and j.get("app") == "paperpiggy"
            and j.get("service") == "paperpiggy-local-api")


def _health():
    try:
        j = requests.get(C.DAEMON_URL + "/health", timeout=2).json()
    except Exception:
        return None
    return j if _is_localkb_health(j) else None


def server_running():
    return _health() is not None


def _pythonw_executable():
    """桌面主窗口与后端优先走带「论文小猪」标识的 PaperPiggy.exe；源码态或旧安装回退 pythonw.exe。"""
    current = Path(sys.executable)
    if current.name.lower() == "paperpiggy.exe":
        return str(current)
    for cand in (
        current.with_name("PaperPiggy.exe"),
        C.APP.parent / "python" / "PaperPiggy.exe",
    ):
        if cand.exists():
            return str(cand)
    pyw = current if current.name.lower() == "pythonw.exe" else current.with_name("pythonw.exe")
    return str(pyw if pyw.exists() else current)


class _WindowsProcessHandle:
    """已打开的 Windows 进程对象句柄；终止始终命中原对象，不受 PID 复用影响。"""
    _PROCESS_TERMINATE = 0x0001
    _SYNCHRONIZE = 0x00100000
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _WAIT_TIMEOUT = 0x00000102

    def __init__(self, pid):
        import ctypes
        from ctypes import wintypes
        self.pid = int(pid)
        self._ctypes = ctypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
        self._kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self._kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self._kernel32.TerminateProcess.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL
        access = (self._PROCESS_TERMINATE | self._SYNCHRONIZE
                  | self._PROCESS_QUERY_LIMITED_INFORMATION)
        self._handle = self._kernel32.OpenProcess(access, False, self.pid)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def is_running(self):
        return bool(self._handle) and self._kernel32.WaitForSingleObject(
            self._handle, 0) == self._WAIT_TIMEOUT

    def terminate(self, exit_code=0):
        if not self._handle or not self.is_running():
            return
        if not self._kernel32.TerminateProcess(self._handle, int(exit_code)):
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        self._kernel32.WaitForSingleObject(self._handle, 8000)

    def close(self):
        handle, self._handle = self._handle, None
        if handle:
            self._kernel32.CloseHandle(handle)


def _open_existing_server(health):
    """只为身份明确、PID 合法的既有后端打开一次稳定进程句柄。"""
    if sys.platform != "win32" or not _is_localkb_health(health):
        return None
    try:
        pid = int(health.get("pid") or 0)
        if pid <= 0:
            return None
        return _WindowsProcessHandle(pid)
    except Exception as e:
        _logline(f"打开既有后端进程句柄失败：{repr(e)}")
        return None


def _focus_existing_window():
    """单实例：把已经在跑的那个 PaperPiggy 窗口拉到前台。找到并唤起 → True。

    窗口标题是 `C.APP_TITLE`（`webview.create_window` 的第一个参数，默认 "PaperPiggy"；
    竞赛包/演示包用 LOCALKB_TITLE 换个名字，两份才不会互相认错窗口），
    与 `_tint_titlebar_async()` 用的是同一套 FindWindowW 查找。
    ⚠️ 必须先 ShowWindow(SW_SHOW)，不能只 SetForegroundWindow：
       窗口有可能正处于**隐藏**状态（见 CLAUDE.md §6「启动器的 SW_HIDE」），
       而 SetForegroundWindow 对隐藏窗口是无效的 —— 用户仍然什么都看不到。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u32.FindWindowW.restype = wintypes.HWND
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL
        hwnd = u32.FindWindowW(None, C.APP_TITLE)
        if not hwnd:
            return False
        SW_SHOW, SW_RESTORE = 5, 9
        u32.ShowWindow(hwnd, SW_RESTORE if u32.IsIconic(hwnd) else SW_SHOW)
        u32.SetForegroundWindow(hwnd)     # 前台锁下可能失败，但窗口已经 SW_SHOW 出来了
        return True
    except Exception as e:
        _logline(f"唤起已有窗口失败：{repr(e)}")
        return False


def _port_in_use(host, port):
    """端口探测：仅判断 TCP 是否可连（区分「端口空闲」与「被别的程序占用」）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.6)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def _rotate_and_open_server_log():
    """server 子进程 stdout/stderr 落 logs/server.log（换机排障命脉，替代原来的 DEVNULL 静默）。
    超 2MB 先轮转一份 server.log.1，避免无限增长。返回可传给 Popen 的二进制句柄。"""
    try:
        C.LOGS.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    p = C.LOGS / "server.log"
    try:
        if p.exists() and p.stat().st_size > 2 * 1024 * 1024:
            bak = C.LOGS / "server.log.1"
            try:
                bak.unlink()
            except Exception:
                pass
            p.rename(bak)
    except Exception:
        pass
    f = open(p, "ab")
    try:
        f.write((f"\n===== [{_ts()}] 启动 server.py =====\n").encode("utf-8", "replace"))
        f.flush()
    except Exception:
        pass
    return f


def _tail(path, n=15):
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-n:]) if lines else "(日志为空)"
    except Exception:
        return "(无法读取 server.log)"


def _check_path_ascii():
    """首启轻量检测（P10）：数据/模型目录含非 ASCII 或空格时写日志提示
    （onnxruntime/lancedb/HF 在此类路径下有加载失败风险，便于事后首查）。"""
    for label, p in (("数据目录", C.DATA), ("模型目录", C.MODELS)):
        s = str(p)
        if any(ord(ch) > 127 for ch in s) or " " in s:
            _logline(f"⚠ {label}含非 ASCII 字符或空格：{s} —— 若本地模型加载失败，"
                     f"请优先排查此路径（可设环境变量 LOCALKB_DATA / LOCALKB_MODELS 指向纯英文无空格目录）。")


def _system_light():
    """系统是否浅色主题（HKCU AppsUseLightTheme）。读不到默认浅色。"""
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        return bool(winreg.QueryValueEx(k, "AppsUseLightTheme")[0])
    except Exception:
        return True


def _ensure_icon():
    """从图标真源生成标准多尺寸 ICO，并同步分发包根图标。"""
    try:
        png = C.APP / "web" / "PaperPiggy.png"
        ico = C.DATA / "PaperPiggy.ico"
        if not png.exists():
            return None
        _, rebuilt = ensure_multi_size_ico(png, ico)

        # 应用内更新只替换 app/，不会动安装目录根的 PaperPiggy.ico。
        root = C.APP.parent
        # 安装器版的根目录带 run_localkb.py，也带桌面/开始菜单快捷方式和卸载项——
        # 那些外壳引用的正是根图标，所以要跟着新版一起换。
        # 绿色包（竞赛包/演示包）把 run_localkb.py 收进了「其他\」，根目录是刻意清爽的，
        # 快捷方式与卸载项一个也没有，再往根上生成一份 100KB 的 .ico 只是添乱。
        # 图标真源始终是 data/PaperPiggy.ico，这里同步的只是给外壳看的那份副本。
        sync_root_icon = (root / "run_localkb.py").exists()
        root_rebuilt = False
        if sync_root_icon:
            try:
                _, root_rebuilt = ensure_multi_size_ico(png, root / "PaperPiggy.ico")
            except Exception as e:
                _logline(f"安装目录图标同步跳过：{repr(e)}")
        if rebuilt or root_rebuilt:
            _refresh_shell_icons()
        return str(ico)
    except Exception as e:
        _logline(f"应用图标生成失败：{repr(e)}")
        return None


def _refresh_shell_icons():
    """通知 Windows Explorer 图标资源已变化；失败不影响启动。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except Exception:
        pass


def _set_app_user_model_id():
    """给任务栏分组稳定身份，避免继续沿用 pythonw 的默认图标。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "PaperPiggy.PaperPiggy"
        )
    except Exception:
        pass


def _tint_titlebar_async():
    """#1：把原生窗口的标题栏从系统默认黑色改成跟随系统浅/深色，与应用内容协调。
    用 FindWindowW 按标题找到窗口再 DWM 着色（跨 pywebview 后端稳），纯外观、失败静默。
    #1b：顺手把窗口图标从 pythonw 默认的 Python 图标换成 PaperPiggy。"""
    if sys.platform != "win32":
        return
    def work():
        try:
            import ctypes
            from ctypes import wintypes
            light = _system_light()
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
            user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
            user32.FindWindowW.restype = wintypes.HWND
            dwm.DwmSetWindowAttribute.argtypes = [
                wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ]
            dwm.DwmSetWindowAttribute.restype = ctypes.c_long
            for _ in range(50):                       # 最多等 ~10s 直到窗口出现
                hwnd = user32.FindWindowW(None, C.APP_TITLE)
                if hwnd:
                    # DWMWA_USE_IMMERSIVE_DARK_MODE=20：0=浅色标题栏，1=深色（Win10 2004+）
                    val = ctypes.c_int(0 if light else 1)
                    dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
                    # DWMWA_CAPTION_COLOR=35：直接给标题栏底色，与内容近似（Win11 22000+；老系统忽略）
                    cap = ctypes.c_int(0x00F7F7F7 if light else 0x001C1C1E)   # 浅≈#F7F7F7 / 深≈#1E1C1C
                    dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap), ctypes.sizeof(cap))
                    # 分别按当前窗口 DPI 加载大小图标（仅在无边框框架回退到原生标题栏时走此路径）。
                    try:
                        ico = _ensure_icon()
                        if ico:
                            load_image = user32.LoadImageW
                            load_image.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                                   wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                                   wintypes.UINT]
                            load_image.restype = wintypes.HANDLE
                            send_message = user32.SendMessageW
                            send_message.argtypes = [wintypes.HWND, wintypes.UINT,
                                                     ctypes.c_size_t, ctypes.c_ssize_t]
                            send_message.restype = ctypes.c_ssize_t

                            dpi = 96
                            try:
                                if hasattr(user32, "GetDpiForWindow"):
                                    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
                                    user32.GetDpiForWindow.restype = wintypes.UINT
                                    dpi = int(user32.GetDpiForWindow(hwnd)) or 96
                            except Exception:
                                pass

                            def icon_metric(index):
                                try:
                                    if hasattr(user32, "GetSystemMetricsForDpi"):
                                        user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
                                        user32.GetSystemMetricsForDpi.restype = ctypes.c_int
                                        return int(user32.GetSystemMetricsForDpi(index, dpi))
                                except Exception:
                                    pass
                                user32.GetSystemMetrics.argtypes = [ctypes.c_int]
                                user32.GetSystemMetrics.restype = ctypes.c_int
                                return int(user32.GetSystemMetrics(index))

                            small = load_image(None, ico, 1,
                                               icon_metric(49), icon_metric(50),
                                               0x00000010)  # IMAGE_ICON, LR_LOADFROMFILE
                            large = load_image(None, ico, 1,
                                               icon_metric(11), icon_metric(12),
                                               0x00000010)
                            if small:
                                send_message(hwnd, 0x0080, 0, int(small))  # WM_SETICON, ICON_SMALL
                            if large:
                                send_message(hwnd, 0x0080, 1, int(large))  # WM_SETICON, ICON_BIG
                    except Exception:
                        pass
                    return
                time.sleep(0.2)
        except Exception as e:
            _logline(f"标题栏着色跳过（纯外观，不影响使用）：{repr(e)}")
    threading.Thread(target=work, daemon=True).start()


class _JsApi:
    """暴露给前端的原生桥（window.pywebview.api）。必须住在 launcher 进程——原生窗口在这里，
       server 是独立子进程、其 webview.windows 恒空，之前的 /setup/pick_folder 在 server 里
       调 create_file_dialog 永远失败（死按钮）。"""
    def __init__(self):
        self._theme_synced_by_ui = False

    @staticmethod
    def _backup_window():
        """原生窗口桥只接受本应用本机页面，不接受远端导航后的桥调用。"""
        import webview
        from urllib.parse import urlsplit
        windows = getattr(webview, "windows", None)
        window = windows[0] if windows else None
        if window is None:
            raise ValueError("请在小猪原生窗口中操作。")
        actual = urlsplit(window.get_current_url() or "")
        expected = urlsplit(C.DAEMON_URL)
        if (actual.scheme, actual.hostname, actual.port) != (expected.scheme, expected.hostname, expected.port):
            raise ValueError("请返回小猪的本机页面。")
        return window

    def desktop_frame_info(self):
        """返回桌面无边框内嵌标题栏是否已启用及当前最大化状态。"""
        try:
            import win_frame
            window = self._backup_window()
            if sys.platform == "win32" and not win_frame.is_attached(window):
                win_frame.attach(window)
            return {
                "ok": True,
                "enabled": win_frame.is_attached(window),
                "maximized": win_frame.is_maximized(window),
                "platform": sys.platform,
            }
        except Exception as exc:
            return {"ok": False, "enabled": False, "maximized": False, "error": str(exc)}

    def win_minimize(self):
        try:
            import win_frame
            window = self._backup_window()
            return {"ok": bool(win_frame.minimize(window))}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def win_toggle_maximize(self):
        try:
            import win_frame
            window = self._backup_window()
            return {"ok": bool(win_frame.toggle_maximize(window))}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def win_close(self):
        try:
            import win_frame
            window = self._backup_window()
            return {"ok": bool(win_frame.close_window(window))}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def win_start_drag(self):
        try:
            import win_frame
            window = self._backup_window()
            return {"ok": bool(win_frame.start_drag(window))}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def win_start_resize(self, edge=""):
        try:
            import win_frame
            window = self._backup_window()
            return {"ok": bool(win_frame.start_hit_action(window, edge))}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def win_set_theme(self, theme="light", bg_hex=""):
        try:
            import win_frame
            window = self._backup_window()
            ok = bool(win_frame.set_theme(window, theme, bg_hex or None))
            if ok:
                self._theme_synced_by_ui = True
            return {"ok": ok}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def install_backup_service(self):
        """明确点击后准备固定载荷，再交由 Windows 请求管理员授权。"""
        try:
            self._backup_window()
            import backup_service as service
            payload = service.install_payload(C.DATA, [C.APP / name for name in sorted(service.MODULES)],
                                              runtime_dir=Path(sys.executable).parent)
            return service.request_install(payload)
        except Exception as exc:
            _logline(f"后台备份组件安装失败：{exc!r}")
            return {"ok": False, "error": str(exc)}

    def close_for_backup_restore(self):
        """只关闭已确认原位恢复对应的小猪窗口；launcher 收尾停止本次后端。"""
        try:
            window = self._backup_window()
            import backup_runner
            if not backup_runner.active_paperpiggy_restore(C.DATA):
                raise ValueError("没有等待退出的原位恢复任务。")
            def close():
                time.sleep(0.4)
                window.destroy()
            threading.Thread(target=close, daemon=True).start()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_folder(self):
        """弹原生目录选择器，返回选中的绝对路径（取消/失败返回空串）。"""
        try:
            import webview
            w = webview.windows[0] if getattr(webview, "windows", None) else None
            if not w:
                return ""
            r = w.create_file_dialog(webview.FOLDER_DIALOG)
            if not r:
                return ""
            return (r[0] if isinstance(r, (list, tuple)) else str(r)) or ""
        except Exception as e:
            _logline(f"pick_folder 失败：{repr(e)}")
            return ""

    def apply_update(self, zip_path=""):
        r"""执行版本升级：拉起**独立的** updater 进程（它会等本应用退出→换 app\→重启），
        然后关掉窗口让本应用退出。必须在 launcher 进程里做——只有这里能关原生窗口、
        也只有本应用退出后 app\ 里的 .py 才解锁、才能被替换。
        为什么另起进程：updater 自己就在 app\ 里，不能一边替换 app\ 一边还在运行它。

        返回 {ok, error?}。ok=True 后窗口即将关闭、应用会自动重启到新版。
        """
        try:
            import config as C
            up_dir = C.DATA.parent / "update"
            zp = Path(zip_path) if zip_path else None
            if not (zp and zp.exists()):
                cands = sorted(up_dir.glob("app-*.zip"), key=lambda p: p.stat().st_mtime)
                if not cands:
                    return {"ok": False, "error": "没找到已下载的更新包，请先下载"}
                zp = cands[-1]

            updater = C.APP / "updater.py"
            # 分发包必须用 pythonw；源码态测试时也优先找当前解释器旁的 pythonw。
            pyw = C.APP.parent / "python" / "pythonw.exe"
            sibling_pyw = Path(sys.executable).with_name("pythonw.exe")
            exe = str(pyw if pyw.exists() else sibling_pyw if sibling_pyw.exists() else Path(sys.executable))
            # CREATE_NO_WINDOW 不会把子进程绑死在父进程上；close_fds=True 后 launcher 退出，
            # updater 仍可继续等待 PID、替换 app 并重启。不要再用 DETACHED_PROCESS：它会让
            # CREATE_NO_WINDOW 失效，也违背项目「所有子进程统一无窗」的硬约束。
            up_dir.mkdir(parents=True, exist_ok=True)
            update_log = up_dir / "update.log"
            logf = open(update_log, "ab", buffering=0)
            try:
                child = subprocess.Popen(
                    [exe, str(updater), "--apply", str(zp), "--pid", str(os.getpid())],
                    cwd=str(C.APP.parent), creationflags=C.SUBPROC_NO_WINDOW, close_fds=True,
                    stdin=subprocess.DEVNULL,
                    stdout=logf, stderr=subprocess.STDOUT)
            finally:
                logf.close()
            _logline(f"已拉起 updater（子进程 {child.pid}，launcher {os.getpid()} 退出后替换）；"
                     f"诊断日志：{update_log}")

            # 稍等一下让 updater 起来并进入「等本进程退出」的循环，再关窗口
            def _close():
                time.sleep(1.0)
                try:
                    import webview
                    if getattr(webview, "windows", None):
                        webview.windows[0].destroy()   # → webview.start() 返回 → 应用退出
                except Exception as e:
                    _logline(f"关窗失败（updater 仍会在超时后继续）：{repr(e)}")
            threading.Thread(target=_close, daemon=True).start()
            return {"ok": True}
        except Exception as e:
            _logline(f"apply_update 失败：{repr(e)}")
            return {"ok": False, "error": str(e)}


def _stop_server(proc=None, attached=None):
    """停止窗口对应的后端，不用裸 PID 寻址。

    本次创建的后端用 Popen 自带的原进程句柄；连上的既有后端只在关窗前再次核对明确身份与
    同一 PID 后，用启动时已经打开的 Windows HANDLE 终止。server 自己的 Job Object 负责清理 build 子孙。
    """
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        except Exception as e:
            _logline(f"关窗停止本次创建的后端失败：{repr(e)}")
        return
    if attached is None:
        return
    try:
        current = _health()
        same_server = (_is_localkb_health(current)
                       and int((current or {}).get("pid") or 0) == attached.pid)
        if same_server and attached.is_running():
            attached.terminate(0)
        elif attached.is_running():
            _logline("关窗未停止既有后端：身份或 PID 复核不一致，避免误杀。")
    except Exception as e:
        _logline(f"关窗停止既有后端失败：{repr(e)}")
    finally:
        try:
            attached.close()
        except Exception:
            pass


def main():
    import backup_runner
    if backup_runner.active_paperpiggy_restore(C.DATA):
        _notify("正在恢复数据", "后台正在处理小猪原位恢复，请完成后再打开。")
        return
    _set_app_user_model_id()
    _ensure_icon()
    _check_path_ascii()
    proc = None
    attached = None
    logf = None

    running_health = _health()
    running = running_health is not None

    # ── 单实例 ──────────────────────────────────────────────────────────────
    # 已经有一个 PaperPiggy 在跑 → 唤起它的窗口，自己退出，绝不再开第二个。
    # 老行为：server 在跑就跳过起 server、直接再 create_window 一个 —— 于是**每双击一次
    # 就多一个 launcher 进程**（都连同一个 server）。用户实机点了 6 次，攒了 6 个进程。
    # 而当时窗口还因为 VBS 的 SW_HIDE 是隐藏的（见 CLAUDE.md §6），他看不见、以为没启动，
    # 就继续点 —— 两个 bug 一叠加，就是「点了没反应，进程越攒越多」。
    if running and _focus_existing_window():
        _logline("已有实例在运行 → 已把它的窗口拉到前台，本次启动退出。")
        return
    # 找不到窗口（上一个实例的窗口已关、只剩 server 还活着）→ 往下走，开一个窗口连上它。
    if running:
        attached = _open_existing_server(running_health)

    if not running:
        # 端口已被别的（非 LocalKB）程序占用 → 我们的 server 起不来，先给人话而非静默崩溃
        if _port_in_use(C.DAEMON_HOST, C.DAEMON_PORT):
            _logline(f"端口 {C.DAEMON_PORT} 被其它程序占用，无法启动。")
            _notify("端口被占用",
                    f"端口 {C.DAEMON_PORT} 已被其它程序占用，PaperPiggy 无法启动。\n"
                    f"请关闭占用该端口的程序后重试。")
            return
        logf = _rotate_and_open_server_log()
        proc = subprocess.Popen([_pythonw_executable(), str(C.APP / "server.py")],
                                stdout=logf, stderr=logf,
                                stdin=subprocess.DEVNULL, creationflags=C.SUBPROC_NO_WINDOW,
                                close_fds=True)

    up = False
    for _ in range(60):
        if server_running():
            up = True
            break
        # 子进程已崩溃退出 → 不必再空等满 60 秒
        if proc is not None and proc.poll() is not None:
            break
        time.sleep(1)

    if not up:
        # 启动失败：读日志末尾给人话，而不是打开一个连不上的死链让用户干等
        tail = _tail(C.LOGS / "server.log")
        _logline("服务启动失败（轮询超时或子进程退出）。server.log 末尾：\n" + tail)
        _notify("服务启动失败",
                f"PaperPiggy 后台服务未能启动，已停止等待。\n\n"
                f"详见日志：{C.LOGS / 'server.log'}\n\n最后几行：\n{tail}")
        try:
            if proc is not None:
                proc.terminate()
        except Exception:
            pass
        if attached is not None:
            try:
                attached.close()
            except Exception:
                pass
        if logf:
            try:
                logf.close()
            except Exception:
                pass
        return

    try:
        import webview
        # text_select=True：允许在原生窗口里选中/复制文本（pywebview 默认整窗禁选，
        # 导致「检索结果不可复制」——根因在此，非 CSS）。改后须重启原生窗口实测。
        import win_frame
        js_api = _JsApi()
        win = webview.create_window(C.APP_TITLE, C.DAEMON_URL,
                                    width=1300, height=880, min_size=(960, 640),
                                    text_select=True, js_api=js_api)   # 原生桥（目录选择器 / 窗口控制）

        def _sync_max_state(flag):
            try:
                js_flag = "true" if flag else "false"
                win.evaluate_js(f"window.__ppSetWinMaximized && window.__ppSetWinMaximized({js_flag});")
            except Exception:
                pass

        def _on_shown():
            if sys.platform == "win32":
                ico = _ensure_icon()
                if ico:
                    win_frame.apply_window_icon(win, ico)
                ok = win_frame.attach(win)
                if not ok:
                    _logline("无边框内嵌标题栏未启用，保留系统原生标题栏。")
                    _tint_titlebar_async()
                else:
                    # 仅在前端尚未同步用户手动外观偏好时按系统明暗落兜底边框色，避免覆写竞态。
                    if not js_api._theme_synced_by_ui:
                        win_frame.set_theme(win, "light" if _system_light() else "dark")
                    _sync_max_state(win_frame.is_maximized(win))

        win.events.shown += _on_shown
        win.events.maximized += lambda: _sync_max_state(True)
        win.events.restored += lambda: _sync_max_state(False)

        webview.start()   # 阻塞直到窗口关闭
        _stop_server(proc, attached)
        if logf:
            try:
                logf.close()
            except Exception:
                pass
    except Exception as e:
        # pywebview 打不开（如缺 WebView2 运行时）：记日志、给可见提示，回退系统浏览器（server 常驻供其访问）
        _logline(f"pywebview 启动失败，回退浏览器：{repr(e)}")
        try:
            import traceback
            _logline(traceback.format_exc())
        except Exception:
            pass
        _notify("已用系统浏览器打开",
                "未检测到 WebView2 运行时，PaperPiggy 已改用系统浏览器打开。\n\n"
                "注意：关闭浏览器标签不会退出后台服务；如需完全退出 PaperPiggy，"
                "请在任务管理器结束「论文小猪」（或旧版 pythonw）进程。")
        import webbrowser
        webbrowser.open(C.DAEMON_URL)
        if attached is not None:
            try:
                attached.close()
            except Exception:
                pass
        # 回退分支收尾：server 需常驻供浏览器访问，故不 terminate proc；本进程随即退出，
        # logf 句柄由进程退出自动释放（子进程持有各自的 fd 副本，仍能继续写 server.log）。


if __name__ == "__main__":
    main()
