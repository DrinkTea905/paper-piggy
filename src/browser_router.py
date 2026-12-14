# -*- coding: utf-8 -*-
"""PaperPiggy 小猪链接分流器（Browser Router）后端配置与 Windows HKCU 注册管理。

设计原则：
1. 全部注册表操作仅落在 HKCU（无需管理员权限、不弹 UAC）。
2. 绝不强写或破解 Windows 10/11 受保护的 UserChoice 哈希，由系统「默认应用」设置由用户自主选择。
3. 严防死循环：fallback_command 任何时候都不得指向 piggy_router.exe 自身或 PaperPiggyRouterURL；
   若探测到系统当前默认浏览器已经是自己，则保留旧的 fallback_command，绝不覆盖。
4. 配置与端口不写死：server_port 跟随 config.DAEMON_PORT，dedicated_browser_config 跟随
   dedicated_browser.CONFIG_FILE。
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import threading

import config as C
import dedicated_browser as DB

CONFIG_FILE = C.DATA / "browser_router.json"
PROG_ID = "PaperPiggyRouterURL"
CLIENT_NAME = "PaperPiggyRouter"
APP_DISPLAY_NAME = "PaperPiggy 链接分流器"
APP_DESCRIPTION = (
    "PaperPiggy 本地链接分流器：仅拦截 PaperPiggy 跳转链与自定规则送入专用浏览器或 Zotero，"
    "其余日常链接直接转发原默认浏览器。"
)
ROUTER_EXE_NAME = "piggy_router.exe"

_LOCK = threading.RLock()
_UNSET = object()

_KNOWN_BROWSER_NAMES = {
    "msedge.exe": "Microsoft Edge",
    "chrome.exe": "Google Chrome",
    "firefox.exe": "Mozilla Firefox",
    "brave.exe": "Brave",
    "vivaldi.exe": "Vivaldi",
    "opera.exe": "Opera",
    "360chrome.exe": "360 极速浏览器",
    "360se.exe": "360 安全浏览器",
    "qqbrowser.exe": "QQ 浏览器",
    "sogouexplorer.exe": "搜狗浏览器",
    "arc.exe": "Arc",
    "doubao.exe": "豆包浏览器",
    "piggy_router.exe": APP_DISPLAY_NAME,
}

_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_PROC_RE = re.compile(r"^[a-z0-9._ -]{1,120}$")


class RouterError(RuntimeError):
    """可直接向用户展示的链接分流器配置或注册错误。"""


def _windows_only():
    if sys.platform != "win32":
        raise RouterError("小猪链接分流器目前仅支持 Windows 10/11。")


def _norm_path(value) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(str(value))))


def router_exe_path() -> Path:
    """原生无黑框转发器路径：开发态 src/bin/piggy_router.exe，分发版 app/bin/piggy_router.exe。"""
    return C.APP / "bin" / ROUTER_EXE_NAME


def extract_command_executable(command: str) -> str:
    """从 Windows shell/open/command 模板中提取首段可执行文件路径。"""
    raw = str(command or "").strip()
    if not raw:
        return ""
    if raw.startswith('"'):
        end = raw.find('"', 1)
        if end > 1:
            return raw[1:end].strip()
        return raw.strip('"').strip()
    # 无引号时：若路径中含 .exe（如 C:\Program Files\...\msedge.exe --flag），截取到 .exe 末尾
    m = re.search(r"(?i)^(.+?\.exe)(?:\s|$)", raw)
    if m:
        return m.group(1).strip()
    return raw.split()[0].strip()


def is_self_command(command: str, exe_path: Path | None = None) -> bool:
    """判断给定启动命令是否指向 piggy_router.exe 自身（防死循环核心校验）。"""
    raw = str(command or "").strip()
    if not raw:
        return False
    if PROG_ID.lower() in raw.lower():
        return True
    exe = extract_command_executable(raw)
    if not exe:
        return False
    if Path(exe).name.lower() == ROUTER_EXE_NAME.lower():
        return True
    target = exe_path or router_exe_path()
    try:
        if _norm_path(exe) == _norm_path(target):
            return True
    except OSError:
        pass
    return False


def validate_fallback_command(command: str, allow_empty: bool = False) -> str:
    """校验兜底默认浏览器命令：必须是合法的外部浏览器可执行命令，严禁指向分流器自身。"""
    if command is None:
        if allow_empty:
            return ""
        raise RouterError("缺少兜底浏览器命令。")
    if not isinstance(command, str):
        raise RouterError("兜底浏览器命令必须是字符串。")
    val = command.strip()
    if not val:
        if allow_empty:
            return ""
        raise RouterError("兜底浏览器命令不能为空。")
    if len(val) > 4096 or any(ord(ch) < 32 for ch in val):
        raise RouterError("兜底浏览器命令包含非法控制字符或过长，已拒绝保存。")
    if is_self_command(val):
        raise RouterError("兜底浏览器命令不能指向小猪链接分流器（piggy_router.exe）自身，已拒绝保存以防止死循环。")
    exe = extract_command_executable(val)
    if not exe or not Path(exe).is_absolute():
        raise RouterError("兜底浏览器命令必须包含完整的绝对程序路径。")
    if Path(exe).suffix.lower() != ".exe":
        raise RouterError("兜底浏览器命令必须指向 .exe 浏览器程序。")
    return val


def _friendly_browser_name(executable: str = "", prog_id: str = "", fallback_label: str = "") -> str:
    if str(prog_id or "").strip().lower() == PROG_ID.lower():
        return APP_DISPLAY_NAME
    if executable:
        base = Path(executable).name.lower()
        if base in _KNOWN_BROWSER_NAMES:
            return _KNOWN_BROWSER_NAMES[base]
    if fallback_label:
        return str(fallback_label).strip()
    if executable:
        return Path(executable).stem
    return str(prog_id or "").strip() or "未检测到"


def normalize_rules(rules) -> list[dict]:
    """校验并规范化可选扩展分流规则：支持 domain（域名后缀）与 process（来源进程名）。"""
    if rules is None:
        return []
    if not isinstance(rules, list):
        raise RouterError("扩展分流规则必须是数组。")
    out = []
    seen = set()
    for item in rules:
        if isinstance(item, str):
            r_type = "domain"
            r_val = item.strip().lower()
            r_enabled = True
        elif isinstance(item, dict):
            r_type = str(item.get("type") or "domain").strip().lower()
            r_val = str(item.get("value") or "").strip().lower()
            r_enabled = bool(item.get("enabled", True))
        else:
            raise RouterError("扩展规则项格式不正确。")
        if not r_val:
            continue
        if any(ord(ch) < 32 for ch in r_val):
            raise RouterError("扩展规则包含非法控制字符。")
        if r_type == "domain":
            # 允许用户粘贴完整网址或 *.example.com，自动提取纯域名
            if "://" in r_val:
                from urllib.parse import urlsplit
                r_val = (urlsplit(r_val).hostname or "").strip().lower()
            r_val = r_val.lstrip("*.").rstrip("./")
            if r_val in ("localhost", "127.0.0.1"):
                raise RouterError("不能把 localhost 或 127.0.0.1 加入自定义域名规则。")
            if not _DOMAIN_RE.fullmatch(r_val):
                raise RouterError(f"无效的域名规则：{r_val}（请填写如 cnki.net 或 goofish.com）。")
        elif r_type == "process":
            r_val = Path(r_val).name.lower()
            if not _PROC_RE.fullmatch(r_val):
                raise RouterError(f"无效的来源进程名：{r_val}（请填写如 wechat.exe）。")
            if not r_val.endswith(".exe"):
                r_val += ".exe"
            if r_val == ROUTER_EXE_NAME.lower():
                raise RouterError("不能把 piggy_router.exe 自身加入来源进程规则。")
        else:
            raise RouterError(f"不支持的规则类型：{r_type}（仅支持 domain 或 process）。")
        dedup_key = (r_type, r_val)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        out.append({"type": r_type, "value": r_val, "enabled": r_enabled})
    return out


def _reg_read_str(hive, subkey: str, value_name: str | None = None) -> str:
    if sys.platform != "win32":
        return ""
    import winreg
    try:
        with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, value_name)
            return str(val or "").strip()
    except OSError:
        return ""


def _read_user_choice_prog_id(scheme: str) -> str:
    """兼容 Win10 / Win11 23H2（UserChoice）与 Win11 24H2+（UserChoiceLatest\\ProgId）。"""
    if sys.platform != "win32":
        return ""
    import winreg
    base = rf"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\{scheme}"
    # Windows 11 24H2/25H2 优先读 UserChoiceLatest\ProgId
    for sub in (rf"{base}\UserChoiceLatest\ProgId", rf"{base}\UserChoice"):
        prog_id = _reg_read_str(winreg.HKEY_CURRENT_USER, sub, "ProgId")
        if prog_id:
            return prog_id
    return ""


def _resolve_prog_id_command(prog_id: str) -> tuple[str, str]:
    """根据 ProgId 解析 (open_command, friendly_name)。"""
    if sys.platform != "win32" or not prog_id:
        return "", ""
    import winreg
    cmd = ""
    label = ""
    for hive, prefix in (
        (winreg.HKEY_CURRENT_USER, r"Software\Classes"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Classes"),
        (winreg.HKEY_CLASSES_ROOT, ""),
    ):
        base = f"{prefix}\\{prog_id}" if prefix else prog_id
        if not cmd:
            cmd = _reg_read_str(hive, f"{base}\\shell\\open\\command", None)
        if not label:
            label = (
                _reg_read_str(hive, f"{base}\\Application", "ApplicationName")
                or _reg_read_str(hive, base, None)
            )
        if cmd:
            break
    return cmd, label


def _discover_installed_fallback_browser() -> str:
    """当系统当前默认已是自己且无历史 fallback_command 时，只读探测本机已安装的常规浏览器。"""
    if sys.platform != "win32":
        return ""
    import winreg
    # 1. 优先查系统标准 MSEdgeHTM / ChromeHTML / FirefoxURL
    for prog_id in ("MSEdgeHTM", "ChromeHTML", "FirefoxURL-308046B0AF4A39CB"):
        cmd, _ = _resolve_prog_id_command(prog_id)
        if cmd and not is_self_command(cmd):
            exe = extract_command_executable(cmd)
            if exe and Path(exe).is_file():
                return cmd
    # 2. 查常见安装路径
    candidates = [
        (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "--single-argument %1"),
        (r"C:\Program Files\Microsoft\Edge\Application\msedge.exe", "--single-argument %1"),
        (r"C:\Program Files\Google\Chrome\Application\chrome.exe", "--single-argument %1"),
        (r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe", "--single-argument %1"),
    ]
    for env in ("LOCALAPPDATA",):
        root = os.environ.get(env)
        if root:
            candidates.append((str(Path(root) / "Google/Chrome/Application/chrome.exe"), "--single-argument %1"))
    for exe, args in candidates:
        if Path(exe).is_file() and not is_self_command(exe):
            return f'"{exe}" {args}'
    for name in ("msedge.exe", "chrome.exe", "firefox.exe"):
        found = shutil.which(name)
        if found and not is_self_command(found):
            return f'"{found}" "%1"'
    return ""


def detect_system_default_browser() -> dict:
    """只读探测当前 Windows 用户的默认 HTTP/HTTPS 浏览器。"""
    if sys.platform != "win32":
        return {
            "https_prog_id": "",
            "http_prog_id": "",
            "prog_id": "",
            "command": "",
            "executable": "",
            "display_name": "非 Windows 环境",
            "is_self": False,
            "is_https_self": False,
            "is_http_self": False,
        }
    https_pid = _read_user_choice_prog_id("https")
    http_pid = _read_user_choice_prog_id("http")
    prog_id = https_pid or http_pid
    cmd, label = _resolve_prog_id_command(prog_id) if prog_id else ("", "")
    exe = extract_command_executable(cmd)
    is_https_self = https_pid.lower() == PROG_ID.lower()
    is_http_self = http_pid.lower() == PROG_ID.lower()
    is_self = bool(is_https_self or is_http_self or is_self_command(cmd))
    return {
        "https_prog_id": https_pid,
        "http_prog_id": http_pid,
        "prog_id": prog_id,
        "command": cmd,
        "executable": exe,
        "display_name": _friendly_browser_name(exe, prog_id, label),
        "is_self": is_self,
        "is_https_self": is_https_self,
        "is_http_self": is_http_self,
    }


def _default_config_dict() -> dict:
    return {
        "schema": 1,
        "enabled": False,
        "server_port": int(C.DAEMON_PORT),
        "fallback_command": "",
        "dedicated_browser_config": str(DB.CONFIG_FILE.resolve()),
        "rules": [],
    }


def _normalize_config(raw: dict, require_fallback: bool = False) -> dict:
    if not isinstance(raw, dict):
        raise RouterError("链接分流器配置格式不正确。")
    enabled = bool(raw.get("enabled", False))
    port = raw.get("server_port", C.DAEMON_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        port = int(C.DAEMON_PORT)
    fb = validate_fallback_command(raw.get("fallback_command", ""), allow_empty=not require_fallback)
    db_cfg = str(raw.get("dedicated_browser_config") or DB.CONFIG_FILE.resolve()).strip()
    rules = normalize_rules(raw.get("rules", []))
    return {
        "schema": 1,
        "enabled": enabled,
        "server_port": port,
        "fallback_command": fb,
        "dedicated_browser_config": db_cfg,
        "rules": rules,
    }


def load_config() -> dict:
    """只读读取 data/browser_router.json（不存在时返回默认配置，不落盘）。"""
    if not CONFIG_FILE.is_file():
        return _default_config_dict()
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return _normalize_config(raw, require_fallback=False)
    except RouterError:
        raise
    except (OSError, ValueError) as exc:
        raise RouterError(f"无法读取链接分流器配置：{exc}") from exc


def save_config(cfg: dict, require_fallback: bool = False) -> dict:
    """原子校验并持久化 data/browser_router.json。"""
    normalized = _normalize_config(cfg, require_fallback=require_fallback)
    with _LOCK:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + "." + secrets.token_hex(6) + ".tmp")
        try:
            with tmp.open("x", encoding="utf-8") as fh:
                json.dump(normalized, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, CONFIG_FILE)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    return normalized


def _notify_assoc_changed():
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        # SHCNE_ASSOCCHANGED = 0x08000000, SHCNF_IDLIST = 0x0000
        shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except Exception:
        pass


def _reg_set_str(root, subkey: str, name: str | None, value: str):
    import winreg
    with winreg.CreateKeyEx(root, subkey, 0, winreg.KEY_WRITE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, str(value))


def _reg_delete_tree(root, subkey: str):
    import winreg
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            children = []
            idx = 0
            while True:
                try:
                    children.append(winreg.EnumKey(k, idx))
                    idx += 1
                except OSError:
                    break
        for child in children:
            _reg_delete_tree(root, f"{subkey}\\{child}")
        winreg.DeleteKey(root, subkey)
    except FileNotFoundError:
        return
    except OSError:
        try:
            winreg.DeleteKey(root, subkey)
        except OSError:
            pass


def _reg_delete_value(root, subkey: str, name: str):
    import winreg
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except OSError:
        pass


def registration_info() -> dict:
    """检查当前 HKCU 注册状态及命令路径是否指向本实例 piggy_router.exe。"""
    exe = router_exe_path()
    if sys.platform != "win32":
        return {
            "registered": False,
            "registered_command": "",
            "registered_path_matches": False,
        }
    import winreg
    cmd = _reg_read_str(
        winreg.HKEY_CURRENT_USER,
        rf"Software\Classes\{PROG_ID}\shell\open\command",
        None,
    )
    cap_http = _reg_read_str(
        winreg.HKEY_CURRENT_USER,
        rf"Software\Clients\StartMenuInternet\{CLIENT_NAME}\Capabilities\URLAssociations",
        "http",
    )
    cap_https = _reg_read_str(
        winreg.HKEY_CURRENT_USER,
        rf"Software\Clients\StartMenuInternet\{CLIENT_NAME}\Capabilities\URLAssociations",
        "https",
    )
    reg_app = _reg_read_str(
        winreg.HKEY_CURRENT_USER,
        r"Software\RegisteredApplications",
        CLIENT_NAME,
    )
    registered = bool(
        cmd
        and cap_http.lower() == PROG_ID.lower()
        and cap_https.lower() == PROG_ID.lower()
        and reg_app
    )
    reg_exe = extract_command_executable(cmd)
    path_matches = False
    if registered and reg_exe:
        try:
            path_matches = _norm_path(reg_exe) == _norm_path(exe)
        except OSError:
            path_matches = False
    return {
        "registered": registered,
        "registered_command": cmd,
        "registered_path_matches": path_matches,
    }


def open_default_apps_settings() -> dict:
    """打开 Windows 系统「默认应用」设置页（无黑窗）。"""
    _windows_only()
    try:
        os.startfile("ms-settings:defaultapps")  # noqa
    except OSError as exc:
        raise RouterError(f"无法打开系统默认应用设置：{exc}") from exc
    return {"ok": True}


def register_router(open_settings: bool = False) -> dict:
    """将小猪链接分流器写入当前用户 HKCU 注册表，并自动探测保存原默认浏览器。"""
    _windows_only()
    exe = router_exe_path().resolve()
    if not exe.is_file():
        raise RouterError(
            f"未找到链接分流器程序：{exe}。请先运行 build_router.py 编译或通过完整安装包安装。"
        )

    with _LOCK:
        detected = detect_system_default_browser()
        existing = load_config() if CONFIG_FILE.is_file() else _default_config_dict()

        fallback_cmd = existing.get("fallback_command") or ""
        if not detected["is_self"] and detected.get("command") and not is_self_command(detected["command"]):
            fallback_cmd = detected["command"]
        elif fallback_cmd and is_self_command(fallback_cmd):
            fallback_cmd = ""

        if not fallback_cmd:
            fallback_cmd = _discover_installed_fallback_browser()
        if not fallback_cmd:
            raise RouterError("未能自动探测到原默认浏览器（如 Edge/Chrome），请先在系统中设置一个常规浏览器后再重试。")

        cfg = save_config(
            {
                **existing,
                "enabled": True,
                "server_port": int(C.DAEMON_PORT),
                "fallback_command": fallback_cmd,
                "dedicated_browser_config": str(DB.CONFIG_FILE.resolve()),
            },
            require_fallback=True,
        )

        import winreg
        hkcu = winreg.HKEY_CURRENT_USER
        exe_str = str(exe)
        cfg_str = str(CONFIG_FILE.resolve())
        icon_str = f"{exe_str},0"
        open_cmd = f'"{exe_str}" --config "{cfg_str}" "%1"'

        # 1. HKCU\Software\Classes\PaperPiggyRouterURL
        cls_base = rf"Software\Classes\{PROG_ID}"
        _reg_set_str(hkcu, cls_base, None, APP_DISPLAY_NAME)
        _reg_set_str(hkcu, cls_base, "URL Protocol", "")
        _reg_set_str(hkcu, rf"{cls_base}\DefaultIcon", None, icon_str)
        _reg_set_str(hkcu, rf"{cls_base}\Application", "ApplicationName", APP_DISPLAY_NAME)
        _reg_set_str(hkcu, rf"{cls_base}\Application", "ApplicationDescription", APP_DESCRIPTION)
        _reg_set_str(hkcu, rf"{cls_base}\Application", "ApplicationIcon", icon_str)
        _reg_set_str(hkcu, rf"{cls_base}\shell\open\command", None, open_cmd)

        # 2. HKCU\Software\Clients\StartMenuInternet\PaperPiggyRouter
        smi_base = rf"Software\Clients\StartMenuInternet\{CLIENT_NAME}"
        cap_base = rf"{smi_base}\Capabilities"
        _reg_set_str(hkcu, smi_base, None, APP_DISPLAY_NAME)
        _reg_set_str(hkcu, smi_base, "ConfigPath", cfg_str)
        _reg_set_str(hkcu, rf"{smi_base}\DefaultIcon", None, icon_str)
        _reg_set_str(hkcu, rf"{smi_base}\shell\open\command", None, f'"{exe_str}" --config "{cfg_str}"')
        _reg_set_str(hkcu, cap_base, "ApplicationName", APP_DISPLAY_NAME)
        _reg_set_str(hkcu, cap_base, "ApplicationDescription", APP_DESCRIPTION)
        _reg_set_str(hkcu, cap_base, "ApplicationIcon", icon_str)
        _reg_set_str(hkcu, rf"{cap_base}\Startmenu", "StartMenuInternet", CLIENT_NAME)
        _reg_set_str(hkcu, rf"{cap_base}\URLAssociations", "http", PROG_ID)
        _reg_set_str(hkcu, rf"{cap_base}\URLAssociations", "https", PROG_ID)

        # 3. HKCU\Software\RegisteredApplications
        _reg_set_str(hkcu, r"Software\RegisteredApplications", CLIENT_NAME, cap_base)

        _notify_assoc_changed()

    opened_settings = False
    if open_settings:
        open_default_apps_settings()
        opened_settings = True

    res = status()
    res["ok"] = True
    res["opened_settings"] = opened_settings
    res["config"] = cfg
    return res


def unregister_router(force: bool = False) -> dict:
    """停用链接分流器并清理全部 HKCU 注册表项。

    若 Windows 系统当前默认浏览器仍是 PaperPiggyRouterURL 且未传 force=True，
    会拒绝直接删除注册表并提示先切回原默认浏览器，避免点击链接时弹出系统无关联报错。
    """
    _windows_only()
    with _LOCK:
        detected = detect_system_default_browser()
        if (detected["is_https_self"] or detected["is_http_self"]) and not force:
            fb_name = _friendly_browser_name(
                extract_command_executable(load_config().get("fallback_command", ""))
            )
            return {
                **status(),
                "ok": False,
                "need_switch_first": True,
                "detail": (
                    f"Windows 当前默认浏览器仍是「{APP_DISPLAY_NAME}」。"
                    f"请先点「打开系统默认应用设置」，将默认浏览器切回原浏览器（如 {fb_name}），"
                    "再点击「停用并清理注册表」。"
                ),
            }

        import winreg
        hkcu = winreg.HKEY_CURRENT_USER
        _reg_delete_value(hkcu, r"Software\RegisteredApplications", CLIENT_NAME)
        _reg_delete_tree(hkcu, rf"Software\Clients\StartMenuInternet\{CLIENT_NAME}")
        _reg_delete_tree(hkcu, rf"Software\Classes\{PROG_ID}")
        _notify_assoc_changed()

        existing = load_config() if CONFIG_FILE.is_file() else _default_config_dict()
        existing["enabled"] = False
        existing["server_port"] = int(C.DAEMON_PORT)
        existing["dedicated_browser_config"] = str(DB.CONFIG_FILE.resolve())
        save_config(existing, require_fallback=False)

    res = status()
    res["ok"] = True
    return res


def update_config(enabled=_UNSET, rules=_UNSET, fallback_command=_UNSET) -> dict:
    """更新 data/browser_router.json 中的开关、规则或兜底命令（严格防死循环校验）。"""
    with _LOCK:
        cfg = load_config() if CONFIG_FILE.is_file() else _default_config_dict()
        if enabled is not _UNSET:
            if not isinstance(enabled, bool):
                raise RouterError("enabled 必须是布尔值。")
            cfg["enabled"] = enabled
        if rules is not _UNSET:
            cfg["rules"] = normalize_rules(rules)
        if fallback_command is not _UNSET:
            cfg["fallback_command"] = validate_fallback_command(fallback_command, allow_empty=False)
        elif not cfg.get("fallback_command"):
            detected = detect_system_default_browser()
            if not detected["is_self"] and detected.get("command") and not is_self_command(detected["command"]):
                cfg["fallback_command"] = detected["command"]
        cfg["server_port"] = int(C.DAEMON_PORT)
        cfg["dedicated_browser_config"] = str(DB.CONFIG_FILE.resolve())
        saved = save_config(cfg, require_fallback=bool(cfg.get("enabled")))
    res = status()
    res["ok"] = True
    res["config"] = saved
    return res


def status() -> dict:
    """只读返回小猪链接分流器的完整运行状态（不改注册表、不启动进程）。"""
    exe = router_exe_path()
    try:
        cfg = load_config()
        cfg_err = ""
    except RouterError as exc:
        cfg = _default_config_dict()
        cfg_err = str(exc)

    detected = detect_system_default_browser()
    reg = registration_info()
    fb_cmd = cfg.get("fallback_command") or ""
    if not fb_cmd and not detected["is_self"] and detected.get("command") and not is_self_command(detected["command"]):
        fb_display = f"{detected['display_name']}（启用时自动保存）"
        fb_preview = detected["command"]
    else:
        fb_exe = extract_command_executable(fb_cmd)
        fb_display = _friendly_browser_name(fb_exe) if fb_cmd else "尚未记录"
        fb_preview = fb_cmd

    db_cfg = DB.get_config()
    is_sys_self = bool(detected["is_https_self"] or detected["is_http_self"])
    active = bool(sys.platform == "win32" and reg["registered"] and is_sys_self and cfg.get("enabled"))

    return {
        "ok": True,
        "supported": sys.platform == "win32",
        "exe_path": str(exe),
        "exe_exists": exe.is_file(),
        "config_file": str(CONFIG_FILE),
        "config_exists": CONFIG_FILE.is_file(),
        "config_error": cfg_err,
        "enabled": bool(cfg.get("enabled", False)),
        "server_port": int(cfg.get("server_port") or C.DAEMON_PORT),
        "current_server_port": int(C.DAEMON_PORT),
        "fallback_command": fb_cmd,
        "fallback_preview": fb_preview,
        "fallback_display_name": fb_display,
        "dedicated_browser_config": str(cfg.get("dedicated_browser_config") or DB.CONFIG_FILE.resolve()),
        "dedicated_browser_configured": bool(db_cfg.get("configured")),
        "rules": cfg.get("rules") or [],
        "registered": reg["registered"],
        "registered_command": reg["registered_command"],
        "registered_path_matches": reg["registered_path_matches"],
        "system_default": detected,
        "active": active,
    }
