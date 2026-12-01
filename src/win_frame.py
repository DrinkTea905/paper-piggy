# -*- coding: utf-8 -*-
"""
Windows 无边框内嵌标题栏控制器（T3 Code 风格）。

设计原理：
- 保持原生 WS_THICKFRAME | WS_CAPTION | WS_MAXIMIZEBOX | WS_MINIMIZEBOX 窗口样式，
  通过 comctl32.SetWindowSubclass 拦截 WM_NCCALCSIZE（wParam 为 0 与非 0 均一致处理）
  移除顶部系统标题栏，同时保留左/右/底三侧原生隐形缩放区与最大化工作区边界。
- 最大化时自动检测当前显示器是否开启自动隐藏任务栏（SHAppBarMessage），仅对任务栏所在
  那一条边留出 2px 唤出缝隙，绝不遮挡或锁死任务栏。
- 借助 GetWindowPlacement().rcNormalPosition 记住真实常规尺寸，并在 WM_WINDOWPOSCHANGING
  中消除 WinForms 还原（含双击还原、按钮还原、拖离最大化、分屏后最大化再还原）时多补的
  约 31px 旧标题栏高度。
- 所有 Win32 调用均使用模块私有 WinDLL 并显式声明 64 位 argtypes/restype，绝不污染全局
  ctypes.windll；非 Windows 平台全部为安全空操作（不影响 macOS 源码运行）。
"""
import sys
import time

_IS_WIN = sys.platform == "win32"

# 保持对活跃子类回调的强引用，防止被 Python GC 回收导致 Win32 崩溃。
_ACTIVE_SUBCLASSES = {}
# 仅追踪本模块经 LoadImageW(LR_LOADFROMFILE) 分配的 HICON，在替换或 WM_NCDESTROY 时回收。
_OWNED_ICONS = {}
_SUBCLASS_ID = 0x50504652  # "PPFR"

_HIT_CODES = {
    "caption": 2,   # HTCAPTION
    "w": 10,        # HTLEFT
    "e": 11,        # HTRIGHT
    "n": 12,        # HTTOP
    "nw": 13,       # HTTOPLEFT
    "ne": 14,       # HTTOPRIGHT
    "s": 15,        # HTBOTTOM
    "sw": 16,       # HTBOTTOMLEFT
    "se": 17,       # HTBOTTOMRIGHT
}


if _IS_WIN:
    import ctypes
    from ctypes import wintypes

    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    UINT_PTR = ctypes.c_size_t
    DWORD_PTR = ctypes.c_size_t

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class _NCCALCSIZE_PARAMS(ctypes.Structure):
        _fields_ = [("rgrc", _RECT * 3), ("lppos", ctypes.c_void_p)]

    class _WINDOWPOS(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("hwndInsertAfter", wintypes.HWND),
            ("x", ctypes.c_int),
            ("y", ctypes.c_int),
            ("cx", ctypes.c_int),
            ("cy", ctypes.c_int),
            ("flags", wintypes.UINT),
        ]

    class _WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.UINT),
            ("flags", wintypes.UINT),
            ("showCmd", wintypes.UINT),
            ("ptMinPosition", _POINT),
            ("ptMaxPosition", _POINT),
            ("rcNormalPosition", _RECT),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    class _APPBARDATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uCallbackMessage", wintypes.UINT),
            ("uEdge", wintypes.UINT),
            ("rc", _RECT),
            ("lParam", LPARAM),
        ]

    class _MARGINS(ctypes.Structure):
        _fields_ = [
            ("cxLeftWidth", ctypes.c_int),
            ("cxRightWidth", ctypes.c_int),
            ("cyTopHeight", ctypes.c_int),
            ("cyBottomHeight", ctypes.c_int),
        ]

    _SUBCLASSPROC = ctypes.WINFUNCTYPE(
        LRESULT,
        wintypes.HWND,
        wintypes.UINT,
        WPARAM,
        LPARAM,
        UINT_PTR,
        DWORD_PTR,
    )

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    _comctl32.SetWindowSubclass.argtypes = [wintypes.HWND, _SUBCLASSPROC, UINT_PTR, DWORD_PTR]
    _comctl32.SetWindowSubclass.restype = wintypes.BOOL
    _comctl32.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    _comctl32.DefSubclassProc.restype = LRESULT
    _comctl32.RemoveWindowSubclass.argtypes = [wintypes.HWND, _SUBCLASSPROC, UINT_PTR]
    _comctl32.RemoveWindowSubclass.restype = wintypes.BOOL

    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.IsZoomed.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(_WINDOWPLACEMENT)]
    _user32.GetWindowPlacement.restype = wintypes.BOOL
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HANDLE
    _user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.ReleaseCapture.argtypes = []
    _user32.ReleaseCapture.restype = wintypes.BOOL
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    _user32.SendMessageW.restype = LRESULT
    _user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _user32.LoadImageW.restype = wintypes.HANDLE
    _user32.DestroyIcon.argtypes = [wintypes.HICON]
    _user32.DestroyIcon.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    if hasattr(_user32, "GetDpiForWindow"):
        _user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        _user32.GetDpiForWindow.restype = wintypes.UINT
    if hasattr(_user32, "GetSystemMetricsForDpi"):
        _user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
        _user32.GetSystemMetricsForDpi.restype = ctypes.c_int

    _dwmapi.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, ctypes.POINTER(_MARGINS)]
    _dwmapi.DwmExtendFrameIntoClientArea.restype = ctypes.c_long
    _dwmapi.DwmSetWindowAttribute.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ]
    _dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

    _shell32.SHAppBarMessage.argtypes = [wintypes.DWORD, ctypes.POINTER(_APPBARDATA)]
    _shell32.SHAppBarMessage.restype = UINT_PTR

    _WM_SIZE = 0x0005
    _WM_ACTIVATE = 0x0006
    _WM_CLOSE = 0x0010
    _WM_WINDOWPOSCHANGING = 0x0046
    _WM_SETICON = 0x0080
    _WM_NCDESTROY = 0x0082
    _WM_NCCALCSIZE = 0x0083
    _WM_NCLBUTTONDOWN = 0x00A1
    _WM_SYSCOMMAND = 0x0112
    _WM_ENTERSIZEMOVE = 0x0231
    _WM_EXITSIZEMOVE = 0x0232

    _SIZE_RESTORED = 0
    _SIZE_MINIMIZED = 1
    _SIZE_MAXIMIZED = 2

    _SC_SIZE = 0xF000
    _SC_MINIMIZE = 0xF020
    _SC_MAXIMIZE = 0xF030
    _SC_RESTORE = 0xF120

    _SWP_NOSIZE = 0x0001
    _SWP_NOMOVE = 0x0002
    _SWP_NOZORDER = 0x0004
    _SWP_NOACTIVATE = 0x0010
    _SWP_FRAMECHANGED = 0x0020

    _DWMWA_USE_IMMERSIVE_DARK_MODE = 20
    _DWMWA_WINDOW_CORNER_PREFERENCE = 33
    _DWMWCP_ROUND = 2

    _ABM_GETSTATE = 0x00000004
    _ABM_GETAUTOHIDEBAREX = 0x0000000B
    _ABS_AUTOHIDE = 0x00000001
    _ABE_LEFT = 0
    _ABE_TOP = 1
    _ABE_RIGHT = 2
    _ABE_BOTTOM = 3


def _window_dpi(hwnd):
    if not _IS_WIN:
        return 96
    try:
        if hasattr(_user32, "GetDpiForWindow"):
            dpi = int(_user32.GetDpiForWindow(hwnd))
            if dpi > 0:
                return dpi
    except Exception:
        pass
    return 96


def _metric_for_dpi(index, dpi):
    if not _IS_WIN:
        return 0
    try:
        if hasattr(_user32, "GetSystemMetricsForDpi"):
            return int(_user32.GetSystemMetricsForDpi(index, dpi))
    except Exception:
        pass
    return int(_user32.GetSystemMetrics(index))


def _frame_thickness(hwnd):
    """返回当前窗口 DPI 下的原生水平/垂直缩放边框像素厚度（含 padded border）。"""
    dpi = _window_dpi(hwnd)
    pad = _metric_for_dpi(92, dpi)          # SM_CXPADDEDBORDER
    fx = _metric_for_dpi(32, dpi) + pad     # SM_CXSIZEFRAME
    fy = _metric_for_dpi(33, dpi) + pad     # SM_CYSIZEFRAME
    return fx, fy


def _caption_drift_limit(hwnd):
    """按当前 DPI 动态计算 WinForms 还原时可能多加的系统标题栏上限像素。"""
    dpi = _window_dpi(hwnd)
    cy_caption = _metric_for_dpi(4, dpi)    # SM_CYCAPTION
    _, fy = _frame_thickness(hwnd)
    return max(cy_caption + fy + 24, 64)


def _autohide_taskbar_edge(hwnd):
    """检测当前窗口所在显示器是否开启自动隐藏任务栏；返回任务栏贴边方向或 None。"""
    if not _IS_WIN or not hwnd:
        return None
    try:
        abd = _APPBARDATA()
        abd.cbSize = ctypes.sizeof(_APPBARDATA)
        state = int(_shell32.SHAppBarMessage(_ABM_GETSTATE, ctypes.byref(abd)))
        if not (state & _ABS_AUTOHIDE):
            return None
        hmon = _user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not hmon:
            return None
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return None
        for edge in (_ABE_BOTTOM, _ABE_TOP, _ABE_LEFT, _ABE_RIGHT):
            q = _APPBARDATA()
            q.cbSize = ctypes.sizeof(_APPBARDATA)
            q.uEdge = edge
            q.rc = mi.rcMonitor
            if _shell32.SHAppBarMessage(_ABM_GETAUTOHIDEBAREX, ctypes.byref(q)):
                return edge
    except Exception:
        pass
    return None


def _extend_dwm_frame(hwnd):
    """顶部延展 1px 玻璃帧：保留 Win11 原生圆角、阴影与 1px 精致外框，且不模糊顶栏。"""
    if not _IS_WIN or not hwnd:
        return
    try:
        margins = _MARGINS(0, 0, 1, 0)
        _dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))
    except Exception:
        pass
    try:
        pref = ctypes.c_int(_DWMWCP_ROUND)
        _dwmapi.DwmSetWindowAttribute(
            hwnd, _DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref),
        )
    except Exception:
        pass


def get_hwnd(window):
    """从 pywebview Window 取得原生 Win32 HWND；不可用返回 0。"""
    if not _IS_WIN or window is None:
        return 0
    try:
        native = getattr(window, "native", None)
        if native is None:
            return 0
        handle = getattr(native, "Handle", None)
        if handle is None:
            return 0
        return int(handle.ToInt64())
    except Exception:
        return 0


def _invoke_on_ui(window, fn):
    """在 WinForms UI 线程同步执行 fn；若已在 UI 线程或无 Invoke 则直接调用。"""
    native = getattr(window, "native", None)
    if native is None:
        return fn()
    if not getattr(native, "InvokeRequired", False):
        return fn()
    from System import Func, Object
    result_box = []

    def _run():
        result_box.append(fn())
        return None

    native.Invoke(Func[Object](_run))
    return result_box[0] if result_box else None


def is_attached(window):
    hwnd = get_hwnd(window)
    return bool(hwnd and hwnd in _ACTIVE_SUBCLASSES)


def is_maximized(window):
    if not _IS_WIN:
        return False
    hwnd = get_hwnd(window)
    if not hwnd:
        return False
    try:
        return bool(_user32.IsZoomed(hwnd))
    except Exception:
        return False


def _destroy_owned_icons(hwnd):
    if not _IS_WIN or not hwnd:
        return
    old = _OWNED_ICONS.pop(hwnd, None) or []
    for hicon in old:
        try:
            _user32.DestroyIcon(hicon)
        except Exception:
            pass


def apply_window_icon(window, ico_path):
    """按当前窗口 DPI 精准设置 ICON_SMALL 与 ICON_BIG（不依赖 FindWindowW 模糊查窗）。"""
    if not _IS_WIN or window is None or not ico_path:
        return False
    hwnd = get_hwnd(window)
    if not hwnd:
        return False

    def _set():
        dpi = _window_dpi(hwnd)
        small = _user32.LoadImageW(
            None, str(ico_path), 1, _metric_for_dpi(49, dpi), _metric_for_dpi(50, dpi), 0x00000010,
        )
        large = _user32.LoadImageW(
            None, str(ico_path), 1, _metric_for_dpi(11, dpi), _metric_for_dpi(12, dpi), 0x00000010,
        )
        if not small and not large:
            return False
        prev = _OWNED_ICONS.pop(hwnd, None) or []
        new_handles = []
        if small:
            _user32.SendMessageW(hwnd, _WM_SETICON, 0, int(small))
            new_handles.append(int(small))
        if large:
            _user32.SendMessageW(hwnd, _WM_SETICON, 1, int(large))
            new_handles.append(int(large))
        _OWNED_ICONS[hwnd] = new_handles
        for hicon in prev:
            try:
                _user32.DestroyIcon(hicon)
            except Exception:
                pass
        return True

    try:
        return bool(_invoke_on_ui(window, _set))
    except Exception:
        return False


def attach(window):
    """为 pywebview WinForms 窗口安装无标题栏原生边框子类（UI 线程内防重）。成功返回 True。"""
    if not _IS_WIN or window is None:
        return False
    hwnd = get_hwnd(window)
    if not hwnd:
        return False
    if hwnd in _ACTIVE_SUBCLASSES:
        return True

    def _install():
        # UI 线程内二次判重：彻底杜绝并发调用叠加两层子类导致旧回调被 GC 引发 UAF。
        if hwnd in _ACTIVE_SUBCLASSES:
            return True

        state = {
            "normal_size": None,
            "was_non_normal": False,
            "resizing_edge": False,
            "restore_until": 0.0,
        }

        def _capture_normal_size(h):
            """优先读 WINDOWPLACEMENT.rcNormalPosition（不受 Aero Snap 半屏尺寸干扰）。"""
            wp = _WINDOWPLACEMENT()
            wp.length = ctypes.sizeof(_WINDOWPLACEMENT)
            if _user32.GetWindowPlacement(h, ctypes.byref(wp)):
                r = wp.rcNormalPosition
                w, hh = r.right - r.left, r.bottom - r.top
                if w > 100 and hh > 100:
                    state["normal_size"] = (w, hh)
                    return
            if _user32.IsZoomed(h) or _user32.IsIconic(h):
                return
            r = _RECT()
            if _user32.GetWindowRect(h, ctypes.byref(r)):
                w, hh = r.right - r.left, r.bottom - r.top
                if w > 100 and hh > 100:
                    state["normal_size"] = (w, hh)

        def _apply_nccalc_rect(h, rect):
            fx, fy = _frame_thickness(h)
            if _user32.IsZoomed(h):
                # 最大化时 Windows 会把窗口四边外扩一个缩放边框厚度；内收回来即精准贴合工作区。
                rect.left += fx
                rect.right -= fx
                rect.top += fy
                rect.bottom -= fy
                # 若当前显示器开启自动隐藏任务栏，对任务栏所在单边留 2px 唤出缝隙。
                ah_edge = _autohide_taskbar_edge(h)
                if ah_edge == _ABE_BOTTOM:
                    rect.bottom -= 2
                elif ah_edge == _ABE_TOP:
                    rect.top += 2
                elif ah_edge == _ABE_LEFT:
                    rect.left += 2
                elif ah_edge == _ABE_RIGHT:
                    rect.right -= 2
            else:
                # 常规态保留左/右/底原生缩放区，只去掉顶部系统标题栏。
                rect.left += fx
                rect.right -= fx
                rect.bottom -= fy

        def _wndproc(h, msg, wparam, lparam, uid, ref):
            try:
                if msg == _WM_NCCALCSIZE and lparam:
                    if wparam:
                        params = ctypes.cast(lparam, ctypes.POINTER(_NCCALCSIZE_PARAMS)).contents
                        _apply_nccalc_rect(h, params.rgrc[0])
                    else:
                        rect = ctypes.cast(lparam, ctypes.POINTER(_RECT)).contents
                        _apply_nccalc_rect(h, rect)
                    return 0
                if msg == _WM_WINDOWPOSCHANGING and lparam and not state["resizing_edge"]:
                    if (state["was_non_normal"] or time.monotonic() < state["restore_until"]) and state["normal_size"] is not None:
                        if not _user32.IsZoomed(h) and not _user32.IsIconic(h):
                            wp = ctypes.cast(lparam, ctypes.POINTER(_WINDOWPOS)).contents
                            if not (wp.flags & _SWP_NOSIZE):
                                sav_w, sav_h = state["normal_size"]
                                max_drift = _caption_drift_limit(h)
                                # 无论是点还原按钮还是拖离最大化，WinForms 都可能补回旧标题栏高度；在此零闪烁扣回。
                                if wp.cx == sav_w and 0 < (wp.cy - sav_h) <= max_drift:
                                    wp.cy = sav_h
                elif msg == _WM_SYSCOMMAND:
                    cmd = int(wparam) & 0xFFF0
                    if cmd in (_SC_MAXIMIZE, _SC_MINIMIZE):
                        state["resizing_edge"] = False
                        _capture_normal_size(h)
                        state["was_non_normal"] = True
                    elif cmd == _SC_RESTORE:
                        state["resizing_edge"] = False
                        state["restore_until"] = time.monotonic() + 0.6
                    elif cmd == _SC_SIZE:
                        state["resizing_edge"] = True
                        state["restore_until"] = 0.0
                elif msg == _WM_NCLBUTTONDOWN:
                    if int(wparam) in (10, 11, 12, 13, 14, 15, 16, 17):
                        state["resizing_edge"] = True
                        state["restore_until"] = 0.0
                elif msg == _WM_EXITSIZEMOVE:
                    state["resizing_edge"] = False
                    if time.monotonic() >= state["restore_until"]:
                        _capture_normal_size(h)
                elif msg == _WM_ACTIVATE:
                    _extend_dwm_frame(h)
                elif msg == _WM_NCDESTROY:
                    _destroy_owned_icons(h)
                    proc = _ACTIVE_SUBCLASSES.pop(h, None)
                    if proc is not None:
                        _comctl32.RemoveWindowSubclass(h, proc, _SUBCLASS_ID)
            except Exception:
                pass
            res = _comctl32.DefSubclassProc(h, msg, wparam, lparam)
            try:
                if msg == _WM_SIZE:
                    if wparam in (_SIZE_MAXIMIZED, _SIZE_MINIMIZED):
                        state["resizing_edge"] = False
                        state["was_non_normal"] = True
                    elif wparam == _SIZE_RESTORED:
                        if state["was_non_normal"]:
                            state["was_non_normal"] = False
                            state["restore_until"] = time.monotonic() + 0.6
                        elif time.monotonic() >= state["restore_until"] and not state["resizing_edge"]:
                            _capture_normal_size(h)
            except Exception:
                pass
            return res

        cb = _SUBCLASSPROC(_wndproc)
        ok = bool(_comctl32.SetWindowSubclass(hwnd, cb, _SUBCLASS_ID, 0))
        if not ok:
            return False
        _ACTIVE_SUBCLASSES[hwnd] = cb
        _capture_normal_size(hwnd)
        _extend_dwm_frame(hwnd)
        # 触发一次 WM_NCCALCSIZE，立即收掉原生标题栏
        _user32.SetWindowPos(
            hwnd, 0, 0, 0, 0, 0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
        )
        return True

    try:
        return bool(_invoke_on_ui(window, _install))
    except Exception:
        return False


def minimize(window):
    if not _IS_WIN:
        return False
    hwnd = get_hwnd(window)
    if not hwnd:
        return False
    return bool(_user32.PostMessageW(hwnd, _WM_SYSCOMMAND, _SC_MINIMIZE, 0))


def toggle_maximize(window):
    if not _IS_WIN:
        return False
    hwnd = get_hwnd(window)
    if not hwnd:
        return False
    cmd = _SC_RESTORE if _user32.IsZoomed(hwnd) else _SC_MAXIMIZE
    return bool(_user32.PostMessageW(hwnd, _WM_SYSCOMMAND, cmd, 0))


def close_window(window):
    if not _IS_WIN:
        return False
    hwnd = get_hwnd(window)
    if not hwnd:
        return False
    return bool(_user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0))


def _cursor_lparam():
    pt = _POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        return 0
    return ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)


def start_drag(window):
    """移交 Windows 原生标题栏拖拽循环（支持拖边分屏与最大化拖拽还原）。"""
    return start_hit_action(window, "caption")


def start_hit_action(window, edge):
    if not _IS_WIN:
        return False
    hit = _HIT_CODES.get(str(edge or "").lower())
    if not hit:
        return False
    hwnd = get_hwnd(window)
    if not hwnd:
        return False
    # 最大化状态下不允许触发缩放，避免出现异常边框拖拽
    if hit != _HIT_CODES["caption"] and _user32.IsZoomed(hwnd):
        return False

    def _begin():
        _user32.ReleaseCapture()
        return bool(_user32.PostMessageW(hwnd, _WM_NCLBUTTONDOWN, hit, _cursor_lparam()))

    try:
        return bool(_invoke_on_ui(window, _begin))
    except Exception:
        return False


def set_theme(window, theme, bg_hex=None):
    """同步 Windows 11 窗口外框深浅色与宿主底色（减少缩放瞬间露白）。"""
    if not _IS_WIN or window is None:
        return False
    hwnd = get_hwnd(window)
    if not hwnd:
        return False
    is_dark = str(theme or "").lower() == "dark"

    def _apply():
        try:
            val = ctypes.c_int(1 if is_dark else 0)
            _dwmapi.DwmSetWindowAttribute(
                hwnd, _DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(val), ctypes.sizeof(val),
            )
        except Exception:
            pass
        if bg_hex and isinstance(bg_hex, str) and bg_hex.startswith("#") and len(bg_hex) == 7:
            try:
                from System.Drawing import Color, ColorTranslator
                native = getattr(window, "native", None)
                if native is not None:
                    native.BackColor = ColorTranslator.FromHtml(bg_hex)
                    wv = getattr(native, "webview", None)
                    if wv is not None:
                        r = int(bg_hex[1:3], 16)
                        g = int(bg_hex[3:5], 16)
                        b = int(bg_hex[5:7], 16)
                        wv.DefaultBackgroundColor = Color.FromArgb(255, r, g, b)
            except Exception:
                pass
        return True

    try:
        return bool(_invoke_on_ui(window, _apply))
    except Exception:
        return False
