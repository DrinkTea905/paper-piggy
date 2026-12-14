# -*- coding: utf-8 -*-
"""专用外部浏览器：配置为唯一连接依据，核对本机进程后才复用或保存。

不会终止浏览器、清理资料、迁移密码或在冲突时更换已保存的端口。
浏览器登录资料属于浏览器自身；此模块不读取其 Cookie 或密码文件。
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import unquote, urlsplit
from urllib.request import ProxyHandler, build_opener, url2pathname

import config as C

CONFIG_FILE = C.DATA / "dedicated_browser.json"
PROFILE_DIR = C.DATA / "browser_profile"
LOCK_FILE = C.DATA / "dedicated_browser.lock"
_LOCK = threading.RLock()
_HTTP = build_opener(ProxyHandler({}))
_UNSET = object()


class BrowserError(RuntimeError):
    """可直接向用户显示的浏览器启动或归属错误。"""


def _windows_only():
    if sys.platform != "win32":
        raise BrowserError("打开专用浏览器目前支持 Windows；其他系统请手动使用浏览器。")


def _normal_path(value):
    return os.path.normcase(os.path.realpath(os.path.abspath(str(value))))


def _validate_startup_page(value):
    """校验启动主页配置：只接受本地 .html 绝对路径或 http(s) 网址，拒绝不安全协议。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BrowserError("启动主页配置必须是字符串。")
    val = value.strip()
    if not val:
        return ""
    if any(ord(ch) < 32 for ch in val):
        raise BrowserError("启动主页包含非法控制字符，已拒绝保存。")
    parsed = urlsplit(val)
    # 单字母 scheme 属于 Windows 盘符（如 D:\...），按本地路径处理。
    if parsed.scheme and len(parsed.scheme) > 1:
        scheme = parsed.scheme.lower()
        if scheme in ("http", "https"):
            if not parsed.hostname:
                raise BrowserError("启动主页网址缺少有效域名，请填写完整的 http:// 或 https:// 地址。")
            return val
        if scheme == "file":
            if parsed.netloc not in ("", "localhost"):
                raise BrowserError("启动主页不接受远程 file:// 地址，仅支持本机 .html 绝对路径或 http(s) 网址。")
            raw_local = url2pathname(unquote(parsed.path))
            local_path = Path(raw_local)
            if (raw_local.startswith(("\\\\", "//"))
                    or str(local_path).startswith(("\\\\", "//"))
                    or str(local_path.drive).startswith("\\\\")
                    or not local_path.is_absolute()
                    or local_path.suffix.lower() != ".html"
                    or ".." in local_path.parts):
                raise BrowserError("启动主页仅支持本地 .html 文件，已拒绝远程或非 .html 的 file: 地址。")
            return str(local_path)
        raise BrowserError(f"启动主页不支持不安全协议 {parsed.scheme}:，仅支持本地 .html 绝对路径或 http(s) 网址。")
    if val.startswith(("\\\\", "//")):
        raise BrowserError("启动主页不接受网络共享(UNC)路径，仅支持本机 .html 绝对路径或 http(s) 网址。")
    page = Path(val)
    if (str(page).startswith(("\\\\", "//"))
            or str(page.drive).startswith("\\\\")
            or not page.is_absolute()
            or page.suffix.lower() != ".html"
            or ".." in page.parts):
        raise BrowserError("启动主页只支持本地 .html 绝对路径或 http(s) 网址。")
    return val


def _configuration(raw):
    if not isinstance(raw, dict):
        raise BrowserError("专用浏览器配置格式不正确，请保留原文件并联系支持。")
    executable = str(raw.get("executable") or "")
    profile = str(raw.get("user_data_dir") or "")
    port = raw.get("port")
    if (not Path(executable).is_absolute() or not Path(profile).is_absolute()
            or isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
        raise BrowserError("专用浏览器配置缺少有效的程序、资料目录或调试端口；未更换原关联。")
    if Path(executable).name.lower() not in ("chrome.exe", "msedge.exe"):
        raise BrowserError("关联的程序必须是 Chrome 或 Edge；未启动其他程序。")
    # 留下未来版本或用户添加的元数据；实际连接地址始终由校验后的本机端口派生。
    out = {**raw, "schema": 1, "executable": executable, "user_data_dir": profile, "port": port}
    out.pop("endpoint", None)
    if raw.get("source") in ("created", "adopted"):
        out["source"] = raw["source"]
    if "startup_page" in raw:
        cleaned_page = _validate_startup_page(raw.get("startup_page"))
        if cleaned_page:
            out["startup_page"] = cleaned_page
        else:
            out.pop("startup_page", None)
    if "allow_agent_launch" in raw:
        allow = raw.get("allow_agent_launch")
        if not isinstance(allow, bool):
            raise BrowserError("allow_agent_launch 必须是布尔值。")
        out["allow_agent_launch"] = allow
    return out


def _load():
    if not CONFIG_FILE.exists():
        return None
    try:
        return _configuration(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    except BrowserError:
        raise
    except (OSError, ValueError) as exc:
        raise BrowserError(f"无法读取专用浏览器关联，已保留原配置：{exc}") from exc


def _save(cfg):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = CONFIG_FILE.with_name(CONFIG_FILE.name + "." + secrets.token_hex(6) + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(_configuration(cfg), stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, CONFIG_FILE)
    finally:
        if temp.exists():
            temp.unlink()


@contextmanager
def _exclusive():
    """锁文件不删除，避免另一进程持有旧文件句柄时发生并发启动。"""
    _windows_only()
    import msvcrt
    with _LOCK:
        LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOCK_FILE.open("a+b") as stream:
            if stream.seek(0, 2) == 0:
                stream.write(b"\0")
                stream.flush()
            deadline = time.monotonic() + 25
            while True:
                try:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise BrowserError("另一个专用浏览器打开操作尚未结束，请稍后再试。")
                    time.sleep(0.1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def _winlibs():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    return kernel


def _process(pid):
    """用有限查询权限读取实际程序与命令行，不依赖 WMI 或外部命令。"""
    kernel = _winlibs()
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        image = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
            return None
        ntdll = ctypes.WinDLL("ntdll")
        query = ntdll.NtQueryInformationProcess
        query.argtypes = (wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                          wintypes.ULONG, ctypes.POINTER(wintypes.ULONG))
        query.restype = ctypes.c_long
        needed = wintypes.ULONG()
        query(handle, 60, None, 0, ctypes.byref(needed))
        if not needed.value or needed.value > 1048576:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if query(handle, 60, buf, len(buf), ctypes.byref(needed)) < 0:
            return None

        class UNICODE_STRING(ctypes.Structure):
            _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT),
                        ("Buffer", ctypes.c_void_p)]

        value = UNICODE_STRING.from_buffer(buf)
        # 系统把 UNICODE_STRING.Buffer 指向调用者提供的缓冲区，先核验范围。
        start = ctypes.addressof(buf)
        if not value.Buffer or not start <= value.Buffer <= start + len(buf) - value.Length:
            return None
        command = ctypes.wstring_at(value.Buffer, value.Length // 2)
        shell = ctypes.WinDLL("shell32")
        shell.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
        shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        count = ctypes.c_int()
        argv = shell.CommandLineToArgvW(command, ctypes.byref(count))
        if not argv:
            return None
        try:
            args = [argv[i] for i in range(count.value)]
        finally:
            kernel.LocalFree.argtypes = (ctypes.c_void_p,)
            kernel.LocalFree(argv)
        return {"pid": int(pid), "executable": image.value, "args": args}
    finally:
        kernel.CloseHandle(handle)


def _processes():
    kernel = _winlibs()

    class ENTRY(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ENTRY))
    kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ENTRY))
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise BrowserError("无法核对本机浏览器进程，未尝试重复启动。")
    try:
        item = ENTRY()
        item.dwSize = ctypes.sizeof(item)
        ok = kernel.Process32FirstW(snapshot, ctypes.byref(item))
        rows = []
        while ok:
            if item.szExeFile.lower() in ("chrome.exe", "msedge.exe"):
                process = _process(item.th32ProcessID)
                if process:
                    rows.append(process)
                else:
                    rows.append({"pid": int(item.th32ProcessID), "name": item.szExeFile,
                                 "args": [], "unreadable": True})
            ok = kernel.Process32NextW(snapshot, ctypes.byref(item))
        return rows
    finally:
        kernel.CloseHandle(snapshot)


def _flag(args, name):
    for index, value in enumerate(args):
        if value.startswith(name + "="):
            return value[len(name) + 1:]
        if value == name and index + 1 < len(args):
            return args[index + 1]
    return None


def _listener_pids(port):
    library = ctypes.WinDLL("iphlpapi")
    function = library.GetExtendedTcpTable
    function.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG), wintypes.BOOL,
                         wintypes.ULONG, wintypes.ULONG, wintypes.ULONG)
    function.restype = wintypes.DWORD
    size = wintypes.ULONG()
    code = function(None, ctypes.byref(size), False, socket.AF_INET, 5, 0)
    if code not in (0, 122):
        raise BrowserError("无法核对本机调试端口归属，未连接或启动浏览器。")
    buffer = ctypes.create_string_buffer(size.value)
    if function(buffer, ctypes.byref(size), False, socket.AF_INET, 5, 0):
        raise BrowserError("无法核对本机调试端口归属，未连接或启动浏览器。")
    count = struct.unpack_from("=I", buffer, 0)[0]
    owners = set()
    for index in range(count):
        state, address, local_port, _, _, pid = struct.unpack_from("=6I", buffer, 4 + index * 24)
        # 只关心 IPv4 localhost 可到达的监听者；公网专用绑定不阻止 localhost 启动。
        if state == 2 and socket.ntohs(local_port & 0xFFFF) == port:
            ip = socket.inet_ntoa(struct.pack("=I", address))
            if ip in ("127.0.0.1", "0.0.0.0"):
                owners.add(pid)
    return owners


def _profile_processes(cfg, rows=None):
    wanted = _normal_path(cfg["user_data_dir"])
    rows = _processes() if rows is None else rows
    if any(row.get("unreadable") and row.get("name", "").lower()
           == Path(cfg["executable"]).name.lower() for row in rows):
        raise BrowserError("有浏览器进程的资料目录无法读取，不能确认原资料是否已在使用。请检查浏览器权限后重试；未重复启动。")
    return [row for row in rows
            if (profile := _flag(row["args"], "--user-data-dir"))
            and _normal_path(profile) == wanted
            and not _flag(row["args"], "--type")]


def _matches(row, cfg):
    return bool(row and _normal_path(row["executable"]) == _normal_path(cfg["executable"])
                and _flag(row["args"], "--remote-debugging-port") == str(cfg["port"])
                and (profile := _flag(row["args"], "--user-data-dir"))
                and _normal_path(profile) == _normal_path(cfg["user_data_dir"])
                and not any(arg.startswith("--headless") for arg in row["args"]))


def _version(cfg):
    endpoint = f"http://127.0.0.1:{cfg['port']}"
    with _HTTP.open(endpoint + "/json/version", timeout=2) as response:
        result = json.loads(response.read(131072))
    ws = urlsplit(str(result.get("webSocketDebuggerUrl") or ""))
    if (ws.scheme != "ws" or ws.hostname not in ("localhost", "127.0.0.1")
            or ws.port != cfg["port"] or not ws.path.startswith("/devtools/browser/")):
        raise BrowserError("调试端口未返回预期的本机浏览器地址，未连接。")
    return result


def _verify(cfg):
    owners = _listener_pids(cfg["port"])
    if not owners:
        return None
    if len(owners) != 1:
        raise BrowserError(f"端口 {cfg['port']} 的归属不明确，未连接或更换端口。")
    pid = next(iter(owners))
    if not _matches(_process(pid), cfg):
        raise BrowserError(f"已保存的调试端口 {cfg['port']} 被其他程序或其他资料目录占用。请先自行处理占用；应用不会关闭程序或更换端口。")
    try:
        _version(cfg)
    except BrowserError:
        raise
    except Exception as exc:
        raise BrowserError(f"端口 {cfg['port']} 属于已关联浏览器，但调试服务尚不可用；未重复启动。") from exc
    # 避免 HTTP 响应期间监听者退出并被其他进程接替。
    if _listener_pids(cfg["port"]) != {pid} or not _matches(_process(pid), cfg):
        raise BrowserError("核对期间浏览器进程发生变化，请重试；未接管其他程序。")
    return pid


def _result(cfg, pid=None, **extra):
    base = {
        **(cfg or {}),
        "configured": bool(cfg),
        "config_file": str(CONFIG_FILE),
        "endpoint": f"http://127.0.0.1:{cfg['port']}" if cfg else "",
        "running": bool(pid),
        "pid": pid,
        "startup_page": (cfg or {}).get("startup_page", ""),
        "allow_agent_launch": bool((cfg or {}).get("allow_agent_launch", False)),
    }
    base.update(extra)
    return base


def get_config():
    """只读读取已保存的专用浏览器配置（不检查本机进程、不启动浏览器）。"""
    cfg = _load()
    if not cfg:
        return {
            "configured": False,
            "config_file": str(CONFIG_FILE),
            "executable": "",
            "user_data_dir": "",
            "port": None,
            "endpoint": "",
            "startup_page": "",
            "allow_agent_launch": False,
        }
    return {
        **cfg,
        "configured": True,
        "config_file": str(CONFIG_FILE),
        "endpoint": f"http://127.0.0.1:{cfg['port']}",
        "startup_page": cfg.get("startup_page", ""),
        "allow_agent_launch": bool(cfg.get("allow_agent_launch", False)),
    }


def set_options(startup_page=_UNSET, allow_agent_launch=_UNSET):
    """更新已绑定专用浏览器的可选选项（startup_page / allow_agent_launch），跨升级与恢复默认保留。"""
    lock_ctx = _exclusive() if sys.platform == "win32" else _LOCK
    with lock_ctx:
        cfg = _load()
        if not cfg:
            raise BrowserError("尚未关联专用浏览器，请先手动点击一次“打开专用浏览器”完成首次绑定后再保存选项。")
        updated = dict(cfg)
        if startup_page is not _UNSET:
            cleaned = _validate_startup_page(startup_page)
            if cleaned:
                updated["startup_page"] = cleaned
            else:
                updated.pop("startup_page", None)
        if allow_agent_launch is not _UNSET:
            if not isinstance(allow_agent_launch, bool):
                raise BrowserError("allow_agent_launch 必须是布尔值。")
            updated["allow_agent_launch"] = allow_agent_launch
        _save(updated)
        return {"ok": True, **get_config()}


def discovery():
    """只读发现连接信息；冲突时不返回可供工具误连的 endpoint。"""
    cfg = _load()
    if not cfg:
        return _result(None)
    try:
        _windows_only()
        _validate_profile(cfg, required=True)
        pid = _verify(cfg)
        return _result(cfg, pid)
    except BrowserError as exc:
        return _result(cfg, error=str(exc), endpoint="")


def _find_browser():
    paths = {"chrome.exe": [], "msedge.exe": []}
    try:
        import winreg
        for name in paths:
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for flags in (winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
                              winreg.KEY_READ | winreg.KEY_WOW64_32KEY):
                    try:
                        key = "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\" + name
                        with winreg.OpenKey(hive, key, 0, flags) as handle:
                            paths[name].append(winreg.QueryValueEx(handle, None)[0])
                    except OSError:
                        pass
    except ImportError:
        pass
    for name, relative in (("chrome.exe", "Google/Chrome/Application/chrome.exe"),
                           ("msedge.exe", "Microsoft/Edge/Application/msedge.exe")):
        for env in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
            if root := os.environ.get(env):
                paths[name].append(str(Path(root) / relative))
        if path := shutil.which(name):
            paths[name].append(path)
    for name in ("chrome.exe", "msedge.exe"):
        for value in paths[name]:
            candidate = Path(str(value).strip('"'))
            if candidate.is_file() and candidate.name.lower() == name:
                return str(candidate.resolve())
    raise BrowserError("未找到 Chrome 或 Edge。请先自行安装其中一个浏览器，再点击打开。")


def _new_configuration():
    executable = _find_browser()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return _configuration({"executable": executable, "user_data_dir": str(PROFILE_DIR.resolve()),
                           "port": port, "source": "created"})


def _window_handles(pid):
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.IsWindowVisible.argtypes = (wintypes.HWND,)
    user.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    windows = []

    @callback_type
    def collect(hwnd, _):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        name = ctypes.create_unicode_buffer(256)
        user.GetClassNameW(hwnd, name, len(name))
        if owner.value == pid and name.value.startswith("Chrome_WidgetWin_") and user.IsWindowVisible(hwnd):
            windows.append(hwnd)
        return True

    user.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
    user.EnumWindows(collect, 0)
    return windows


def _read_exact(stream, length):
    output = bytearray()
    while len(output) < length:
        data = stream.recv(length - len(output))
        if not data:
            raise BrowserError("浏览器调试连接已断开。")
        output.extend(data)
    return bytes(output)


def _cdp(cfg, method, params=None):
    """最小标准库 WebSocket 客户端，仅对已核验的本机 browser endpoint 发命令。"""
    address = urlsplit(_version(cfg)["webSocketDebuggerUrl"])
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    with socket.create_connection(("127.0.0.1", cfg["port"]), timeout=4) as connection:
        request = (f"GET {address.path} HTTP/1.1\r\nHost: 127.0.0.1:{cfg['port']}\r\n"
                   f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                   "Sec-WebSocket-Version: 13\r\n\r\n")
        connection.sendall(request.encode("ascii"))
        headers = bytearray()
        while not headers.endswith(b"\r\n\r\n"):
            if len(headers) > 16384:
                raise BrowserError("浏览器调试握手响应过长。")
            headers.extend(_read_exact(connection, 1))
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        fields = dict(line.split(b":", 1) for line in bytes(headers).split(b"\r\n")[1:] if b":" in line)
        accepted = next((value.strip() for name, value in fields.items()
                         if name.lower() == b"sec-websocket-accept"), None)
        if not headers.startswith(b"HTTP/1.1 101 ") or accepted != expected:
            raise BrowserError("浏览器未接受调试连接。")
        payload = json.dumps({"id": 1, "method": method, "params": params or {}}).encode("utf-8")
        mask = secrets.token_bytes(4)
        length = len(payload)
        frame = bytes([0x81, 0x80 | length]) if length < 126 else bytes([0x81, 0xFE]) + struct.pack("!H", length)
        connection.sendall(frame + mask + bytes(value ^ mask[i % 4] for i, value in enumerate(payload)))
        for _ in range(100):
            a, b = _read_exact(connection, 2)
            size = b & 0x7F
            if size == 126:
                size = struct.unpack("!H", _read_exact(connection, 2))[0]
            elif size == 127:
                size = struct.unpack("!Q", _read_exact(connection, 8))[0]
            if size > 1048576:
                raise BrowserError("浏览器调试响应过大。")
            masking = _read_exact(connection, 4) if b & 0x80 else None
            data = _read_exact(connection, size)
            if masking:
                data = bytes(value ^ masking[i % 4] for i, value in enumerate(data))
            if a & 0x0F == 8:
                raise BrowserError("浏览器已关闭调试连接。")
            if a & 0x0F != 1:
                continue
            result = json.loads(data)
            if result.get("id") == 1:
                if "error" in result:
                    raise BrowserError(f"浏览器无法执行窗口操作：{result['error'].get('message', '未知错误')}")
                return result.get("result", {})
        raise BrowserError("浏览器未返回窗口操作结果。")


def _same_page_url(a, b):
    """按忽略 #hash 后的规范 URL 比较两个标签地址是否指向同一启动主页。"""
    sa = str(a or "").split("#", 1)[0].strip()
    sb = str(b or "").split("#", 1)[0].strip()
    if not sa or not sb:
        return False
    pa, pb = urlsplit(sa), urlsplit(sb)
    if pa.scheme.lower() != pb.scheme.lower():
        return False
    if pa.scheme.lower() == "file":
        return os.path.normcase(unquote(sa)) == os.path.normcase(unquote(sb))
    if pa.scheme.lower() in ("http", "https"):
        default_port = 443 if pa.scheme.lower() == "https" else 80
        port_a = pa.port or default_port
        port_b = pb.port or default_port
        path_a = unquote(pa.path or "/")
        path_b = unquote(pb.path or "/")
        return ((pa.hostname or "").lower() == (pb.hostname or "").lower()
                and port_a == port_b
                and path_a == path_b
                and pa.query == pb.query)
    return unquote(sa) == unquote(sb)


def _resolve_startup_page_url(value):
    cleaned = _validate_startup_page(value)
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() in ("http", "https"):
        return cleaned
    page = Path(cleaned)
    if not page.is_file():
        raise BrowserError(f"启动主页文件不存在：{page}。请检查文件路径或重新生成主页。")
    return page.resolve().as_uri()


def _open_start_page(cfg, pid, activate=False, wait_for_restore=False):
    """打开用户配置的启动主页（本地 .html 或 http(s)）；忽略 #hash 去重复用已有标签。"""
    value = cfg.get("startup_page")
    if not value:
        return None
    url = _resolve_startup_page_url(value)
    if not url:
        return None
    if _verify(cfg) != pid:
        raise BrowserError("打开启动主页前浏览器归属已发生变化，未操作。")
    targets = None
    if wait_for_restore:
        # 冷启动时最多等待 2 秒让 Chrome 完成原会话恢复（忽略初始空白/新标签页），避免与恢复出的首页重叠开双首页。
        _blank_urls = {"", "about:blank", "about:newtab", "chrome://newtab/", "chrome://newtab",
                       "edge://newtab/", "edge://newtab"}
        for _ in range(20):
            cand = _cdp(cfg, "Target.getTargets").get("targetInfos", [])
            if any(t.get("type") == "page" and (t.get("url") or "").strip().lower() not in _blank_urls
                   for t in cand):
                targets = cand
                break
            time.sleep(0.1)
    if targets is None:
        targets = _cdp(cfg, "Target.getTargets").get("targetInfos", [])
    existing = next((t for t in targets if t.get("type") == "page"
                     and _same_page_url(t.get("url", ""), url)), None)
    target = existing.get("targetId") if existing else _cdp(cfg, "Target.createTarget", {
        "url": url, "background": not activate})["targetId"]
    if activate:
        _cdp(cfg, "Target.activateTarget", {"targetId": target})
    return {"url": url, "target_id": target, "reused": bool(existing)}


def _show_window(cfg, pid):
    windows = _window_handles(pid)
    if not windows:
        # 浏览器可能仅剩后台进程。新建普通空白窗口，不访问任何导航页或改变既有标签。
        if _verify(cfg) != pid:
            raise BrowserError("浏览器已退出，请重新打开。")
        _cdp(cfg, "Target.createTarget", {"url": "about:blank", "newWindow": True})
        deadline = time.monotonic() + 5
        while not windows and time.monotonic() < deadline:
            time.sleep(0.1)
            windows = _window_handles(pid)
    if not windows:
        raise BrowserError("浏览器已运行，但未找到可显示的普通窗口。")
    hwnd = windows[0]
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user.IsIconic.argtypes = (wintypes.HWND,)
    user.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user.SetForegroundWindow.restype = wintypes.BOOL
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.GetWindowThreadProcessId.restype = wintypes.DWORD
    user.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
    user.AttachThreadInput.restype = wintypes.BOOL
    user.BringWindowToTop.argtypes = (wintypes.HWND,)
    user.BringWindowToTop.restype = wintypes.BOOL
    user.SetWindowPos.argtypes = (
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    )
    user.SetWindowPos.restype = wintypes.BOOL
    kernel.GetCurrentThreadId.restype = wintypes.DWORD
    # 已最大化的窗口保留原尺寸；只有最小化窗口需要 SW_RESTORE。
    user.ShowWindow(hwnd, 9 if user.IsIconic(hwnd) else 5)
    if user.SetForegroundWindow(hwnd) and user.GetForegroundWindow() == hwnd:
        return True
    # 后台进程（如 /browser/jump 响应期间）受 Windows 前台锁限制，临时挂载前台线程与目标线程切前台。
    fg = user.GetForegroundWindow()
    cur_tid = kernel.GetCurrentThreadId()
    fg_tid = user.GetWindowThreadProcessId(fg, None) if fg else 0
    target_tid = user.GetWindowThreadProcessId(hwnd, None)
    attached_fg = bool(fg_tid and fg_tid != cur_tid and user.AttachThreadInput(fg_tid, cur_tid, True))
    attached_target = bool(
        target_tid and target_tid != cur_tid and target_tid != fg_tid
        and user.AttachThreadInput(target_tid, cur_tid, True)
    )
    try:
        # HWND_TOPMOST(-1) -> HWND_NOTOPMOST(-2), SWP_NOMOVE|SWP_NOSIZE|SWP_SHOWWINDOW(0x0043)
        user.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0043)
        user.SetWindowPos(hwnd, wintypes.HWND(-2), 0, 0, 0, 0, 0x0043)
        user.BringWindowToTop(hwnd)
        ok = bool(user.SetForegroundWindow(hwnd))
    finally:
        if attached_target:
            user.AttachThreadInput(target_tid, cur_tid, False)
        if attached_fg:
            user.AttachThreadInput(fg_tid, cur_tid, False)
    return ok or user.GetForegroundWindow() == hwnd


def adopt_configuration(executable, user_data_dir, port):
    """采用用户明确指定的旧关联；必须已运行并完成程序/目录/端口核验才保存。"""
    cfg = _configuration({"executable": executable, "user_data_dir": user_data_dir,
                          "port": port, "source": "adopted"})
    with _exclusive():
        saved = _load()
        if saved and (saved["port"] != cfg["port"] or any(
                _normal_path(saved[key]) != _normal_path(cfg[key]) for key in ("executable", "user_data_dir"))):
            raise BrowserError("已有专用浏览器关联，未覆盖。请先核对现有配置。")
        _validate_profile(cfg, required=True)
        pid = _verify(cfg)
        if not pid:
            raise BrowserError("旧专用浏览器尚未运行，无法核对关联；未保存或重建资料。")
        _save(cfg)
        return _result(cfg, pid, ok=True, reused=True)


def _is_development():
    root = C.APP.parent
    return not ((root / "run_localkb.py").exists()
                or (root / "python" / "python.exe").exists()
                or (root / "portable.txt").exists())


def _legacy_cdp_endpoint():
    """旧版外部工具的明确连接配置；不读取令牌、账号或自动化正文。"""
    import tomllib
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            content = tomllib.load(stream)
        server = (content.get("mcp_servers") or {}).get("chrome-devtools") or {}
        args = server.get("args") or []
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError("browser connector args must be a string list")
        value = _flag(args, "--browserUrl") or _flag(args, "--browser-url")
    except (OSError, ValueError, TypeError) as exc:
        raise BrowserError("无法核对既有浏览器工具配置；未另建浏览器资料。请检查 Codex 配置后重试。") from exc
    if not value:
        return None
    try:
        address = urlsplit(value)
        valid = (address.scheme == "http" and address.hostname in ("127.0.0.1", "localhost")
                 and address.port and not address.username and not address.password
                 and address.path in ("", "/") and not address.query and not address.fragment)
        if not valid:
            raise ValueError("not a local browser endpoint")
        return f"http://127.0.0.1:{address.port}"
    except ValueError as exc:
        raise BrowserError("既有浏览器工具配置不是明确的本机调试地址；未采用或另建浏览器资料。") from exc


def _default_profiles():
    root = os.environ.get("LOCALAPPDATA")
    return {_normal_path(Path(root) / relative) for relative in
            ("Google/Chrome/User Data", "Microsoft/Edge/User Data")} if root else set()


def _validate_profile(cfg, required=False):
    """旧关联的资料丢失时不能让 Chromium 静默重建；重解析点也不能冒充原目录。"""
    profile = Path(cfg["user_data_dir"])
    try:
        normalized = Path(_normal_path(profile))
        if any(normalized == Path(daily) or normalized.is_relative_to(Path(daily))
               for daily in _default_profiles()):
            raise BrowserError("专用资料目录指向日常 Chrome 或 Edge 资料，未启动或接管日常浏览器。")
        try:
            info = profile.lstat()
        except FileNotFoundError:
            if required:
                raise BrowserError(f"原专用浏览器资料目录不存在：{profile}。请恢复原目录后重试；未重建登录资料或更换关联。")
            return
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise BrowserError("专用浏览器资料目录是符号链接、联接或其他重解析点，无法确认原资料归属；未启动或重建资料。")
        if not stat.S_ISDIR(info.st_mode):
            raise BrowserError(f"专用浏览器资料路径不是目录：{profile}。未覆盖文件或重建登录资料。")
    except BrowserError:
        raise
    except OSError as exc:
        raise BrowserError(f"无法读取专用浏览器资料目录：{exc}；未启动或重建登录资料。") from exc


def legacy_configuration():
    """沿用明确历史关联；开发态绝不导入正式浏览器或其固定端口。"""
    if _is_development():
        return None
    import settings
    state = settings.load()
    for key in ("dedicated_browser", "browser"):
        raw = state.get(key)
        if raw:
            cfg = _configuration(raw)
            cfg["source"] = "adopted"
            _validate_profile(cfg, required=True)
            return cfg
    endpoint = _legacy_cdp_endpoint()
    if endpoint:
        port = urlsplit(endpoint).port
        owners = _listener_pids(port)
        if len(owners) != 1:
            raise BrowserError(f"发现原专用浏览器连接端口 {port}，但尚不能确认其运行状态。请先打开原专用浏览器，再点击本按钮；未更换端口或建立新资料。")
        row = _process(next(iter(owners)))
        profile = _flag(row["args"], "--user-data-dir") if row else None
        if (not row or not profile or _normal_path(profile) in _default_profiles()
                or Path(row["executable"]).name.lower() not in ("chrome.exe", "msedge.exe")):
            raise BrowserError(f"原调试端口 {port} 的程序或独立资料目录无法确认；未接管该程序。请先打开原专用浏览器后重试。")
        cfg = _configuration({"executable": row["executable"], "user_data_dir": profile,
                              "port": port, "source": "adopted"})
        _validate_profile(cfg, required=True)
        if not _verify(cfg):
            raise BrowserError("原专用浏览器已退出，未保存关联；请先打开原浏览器再试。")
        return cfg
    return None


def discover_legacy_candidate():
    """只读展示旧关联供核对；不启动进程、不创建资料目录、不保存配置。"""
    cfg = legacy_configuration()
    return _result(cfg, _verify(cfg) if cfg else None, candidate=bool(cfg))


def open_browser(foreground=True, candidate=None, by_agent=False):
    """手动打开普通窗口；后台默认仅复用现成会话，仅在用户显式开启 allow_agent_launch 时允许静默拉起已绑定实例。

    candidate 仅用于调用者从用户已有配置发现的明确旧关联，不能由远程请求任意指定。
    已保存配置永远优先，无任何端口冲突自动换号分支。
    """
    with _exclusive():
        cfg = _load()
        saved = cfg is not None
        if cfg is None:
            if by_agent and not foreground:
                raise BrowserError("尚未关联专用浏览器；后台任务不会新建浏览器资料。请先手动点击“打开专用浏览器”完成绑定。")
            cfg = _configuration(candidate) if candidate else legacy_configuration()
            if cfg is not None:
                cfg["source"] = "adopted"
        if cfg is None:
            cfg = _new_configuration()
        _validate_profile(cfg, required=saved or cfg.get("source") == "adopted")
        if not Path(cfg["executable"]).is_file():
            raise BrowserError(f"关联的浏览器程序不存在：{cfg['executable']}。未更换浏览器或资料目录。")
        pid = _verify(cfg)
        reused = bool(pid)
        if pid is None:
            existing = _profile_processes(cfg)
            if existing:
                raise BrowserError("关联的资料目录已被浏览器使用，但调试端口未按原配置开放。请自行关闭该资料目录的浏览器后重试；应用不会结束进程或重复启动。")
            if not foreground:
                can_bg_launch = bool(by_agent and saved and cfg.get("allow_agent_launch", False))
                if not can_bg_launch:
                    raise BrowserError("专用浏览器尚未运行；后台任务不会弹窗抢焦点。请手动点击“打开专用浏览器”后重试。")
            command = [cfg["executable"], f"--user-data-dir={cfg['user_data_dir']}",
                       f"--remote-debugging-port={cfg['port']}", "--remote-debugging-address=127.0.0.1",
                       "--no-first-run", "--no-default-browser-check", "--restore-last-session",
                       "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                       "--disable-backgrounding-occluded-windows"]
            _validate_profile(cfg, required=saved or cfg.get("source") == "adopted")
            popen_kwargs = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "creationflags": C.SUBPROC_NO_WINDOW,
                "close_fds": True,
            }
            if not foreground and sys.platform == "win32":
                # 后台静默拉起时请求最小化且不激活，尽量不抢占用户当前前台焦点。
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
                popen_kwargs["startupinfo"] = si
            try:
                subprocess.Popen(command, **popen_kwargs)
            except OSError as exc:
                raise BrowserError(f"浏览器启动失败：{exc}；未保存新关联。") from exc
            deadline = time.monotonic() + 20
            last_error = None
            while time.monotonic() < deadline:
                try:
                    pid = _verify(cfg)
                    if pid:
                        break
                except BrowserError as exc:
                    last_error = exc
                time.sleep(0.15)
            if not pid:
                raise BrowserError(str(last_error) if last_error else "浏览器未在预期端口启动成功；未保存新关联。请检查浏览器提示后重试。")
        _validate_profile(cfg, required=True)
        start_page = None
        startup_page_warning = ""
        if foreground and cfg.get("startup_page"):
            try:
                start_page = _open_start_page(cfg, pid, activate=True, wait_for_restore=(not reused))
            except BrowserError as exc:
                # 曾配置的本地 .html 启动主页被移动/删除时，不应阻断用户聚焦已运行的专用浏览器。
                startup_page_warning = str(exc)
        if foreground:
            activated = _show_window(cfg, pid)
        else:
            activated = False
        # 只有成功运行、归属确认且窗口可显示后，首次关联才持久化。
        if not saved:
            _save(cfg)
        extra = {"start_page": start_page, "background_launched": bool(not foreground and not reused)}
        if startup_page_warning:
            extra["startup_page_warning"] = startup_page_warning
        return _result(cfg, pid, ok=True, reused=reused, activated=activated, **extra)


def _validate_jump_url(value):
    """校验待定向打开的网页地址：仅允许 http/https，拒绝控制字符与自我循环跳转。"""
    if not isinstance(value, str):
        raise BrowserError("跳转地址必须是字符串。")
    val = value.strip()
    if not val:
        raise BrowserError("缺少跳转地址参数 url。")
    if len(val) > 8192 or any(ord(ch) < 32 for ch in val):
        raise BrowserError("跳转地址过长或包含非法控制字符，已拒绝打开。")
    parsed = urlsplit(val)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise BrowserError("仅支持通过小猪浏览器打开完整的 http:// 或 https:// 网址。")
    if parsed.hostname.lower() in ("127.0.0.1", "localhost"):
        p = (parsed.path or "").lower()
        if p.startswith("/browser/jump") or p == "/jump" or p.startswith("/jump/"):
            raise BrowserError("拒绝循环跳转到 PaperPiggy 本地跳转接口。")
    return val


def open_url(url, activate=True, reuse=True):
    """在小猪已绑定的专用浏览器中打开指定 http(s) 网址；未运行时按既有绑定启动可见窗口。"""
    _windows_only()
    target_url = _validate_jump_url(url)
    cfg = _load()
    if cfg is None:
        raise BrowserError("尚未关联专用浏览器，请先点击 PaperPiggy 顶栏「打开专用浏览器」完成绑定。")
    pid = _verify(cfg)
    launched = False
    if pid is None:
        open_res = open_browser(foreground=True)
        pid = open_res.get("pid")
        launched = not bool(open_res.get("reused"))
    with _exclusive():
        cfg = _load()
        if cfg is None:
            raise BrowserError("专用浏览器配置不可用，请重新检查绑定。")
        pid = _verify(cfg)
        if not pid:
            raise BrowserError("专用浏览器未在预期端口就绪，无法打开网页。")
        targets = _cdp(cfg, "Target.getTargets").get("targetInfos", [])
        existing = None
        if reuse:
            existing = next(
                (t for t in targets if t.get("type") == "page"
                 and _same_page_url(t.get("url", ""), target_url)),
                None,
            )
        if existing:
            target_id = existing.get("targetId")
        else:
            target_id = _cdp(cfg, "Target.createTarget", {
                "url": target_url, "background": not activate,
            })["targetId"]
        if activate:
            _cdp(cfg, "Target.activateTarget", {"targetId": target_id})
            activated = _show_window(cfg, pid)
        else:
            activated = False
        return {
            "ok": True,
            "url": target_url,
            "target_id": target_id,
            "reused": bool(existing),
            "launched": launched,
            "activated": bool(activated),
            "pid": pid,
            "endpoint": f"http://127.0.0.1:{cfg['port']}",
        }


def main(argv=None):
    """只读命令行发现；不会启动、激活、迁移浏览器或写配置。"""
    import argparse
    parser = argparse.ArgumentParser(description="读取 PaperPiggy 专用浏览器的实际本机连接配置")
    parser.add_argument("--config", action="store_true", required=True, help="标准输出只读发现 JSON")
    parser.parse_args(argv)
    try:
        result = discovery()
    except BrowserError as exc:
        result = {"configured": CONFIG_FILE.exists(), "config_file": str(CONFIG_FILE),
                  "endpoint": "", "running": False, "error": str(exc)}
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
