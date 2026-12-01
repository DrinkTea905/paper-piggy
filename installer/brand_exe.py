# -*- coding: utf-8 -*-
"""
为分发版生成带「论文小猪」身份标识的专用启动程序（PaperPiggy.exe）。

原理：
- 以 python/pythonw.exe（90KB 官方无控制台薄壳）为母本复制为同目录 PaperPiggy.exe，
  不改一行可执行代码、不引入 PyInstaller 或新运行时依赖，保证与 python312.dll 及
  site-packages 100% 行为一致。
- 仅通过 Windows 原生 kernel32 BeginUpdateResourceW / UpdateResourceW 替换 PE 中的
  RT_VERSION（FileDescription / ProductName = 「论文小猪」）与 RT_ICON / RT_GROUP_ICON
  （内嵌 16–256px 多尺寸 PaperPiggy.ico）。
- 保留原 python.exe / pythonw.exe 不动，所有既有 MCP 接入命令与外部工具完全兼容。
"""
import ctypes
import hashlib
import shutil
import struct
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

BRAND_EXE_NAME = "PaperPiggy.exe"
BRAND_DISPLAY_NAME = "论文小猪"
BRAND_COMPANY = "DrinkTea905"
BRAND_INTERNAL_NAME = "PaperPiggy"

_RT_ICON = 3
_RT_GROUP_ICON = 14
_RT_VERSION = 16
_LOAD_LIBRARY_AS_DATAFILE = 0x00000002
_LOAD_LIBRARY_AS_IMAGE_RESOURCE = 0x00000020


def _pad4(data: bytes) -> bytes:
    rem = len(data) % 4
    return data if rem == 0 else data + b"\x00" * (4 - rem)


def _parse_version_quad(version: str) -> tuple[int, int, int, int]:
    parts = []
    for seg in str(version or "0.0.0").split("-")[0].split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 4:
        parts.append(0)
    return tuple(min(max(x, 0), 65535) for x in parts[:4])


def _ver_node(key: str, value: bytes = b"", wtype: int = 1, children=(), value_len=None) -> bytes:
    key_b = key.encode("utf-16-le") + b"\x00\x00"
    vlen = value_len if value_len is not None else len(value)
    head = struct.pack("<HHH", 0, vlen, wtype) + key_b
    buf = _pad4(head)
    if value:
        buf += value
    for child in children:
        buf = _pad4(buf) + child
    return struct.pack("<H", len(buf)) + buf[2:]


def _string_node(key: str, text: str) -> bytes:
    val = text.encode("utf-16-le") + b"\x00\x00"
    # Win32 String 结构要求 wValueLength 按 UTF-16 WORD 数计（含结尾 NUL）
    return _ver_node(key, value=val, wtype=1, value_len=len(val) // 2)


def build_version_info_bytes(
    version: str,
    *,
    file_description: str = BRAND_DISPLAY_NAME,
    product_name: str = BRAND_DISPLAY_NAME,
    company_name: str = BRAND_COMPANY,
    internal_name: str = BRAND_INTERNAL_NAME,
    original_filename: str = BRAND_EXE_NAME,
) -> bytes:
    maj, mn, pat, rev = _parse_version_quad(version)
    ver_quad_str = f"{maj}.{mn}.{pat}.{rev}"
    fixed = struct.pack(
        "<13I",
        0xFEEF04BD,                     # dwSignature
        0x00010000,                     # dwStrucVersion
        (maj << 16) | mn,               # dwFileVersionMS
        (pat << 16) | rev,              # dwFileVersionLS
        (maj << 16) | mn,               # dwProductVersionMS
        (pat << 16) | rev,              # dwProductVersionLS
        0x0000003F,                     # dwFileFlagsMask
        0x00000000,                     # dwFileFlags
        0x00040004,                     # dwFileOS (VOS_NT_WINDOWS32)
        0x00000001,                     # dwFileType (VFT_APP)
        0x00000000,                     # dwFileSubtype
        0x00000000,                     # dwFileDateMS
        0x00000000,                     # dwFileDateLS
    )
    entries = [
        ("CompanyName", company_name),
        ("FileDescription", file_description),
        ("FileVersion", ver_quad_str),
        ("InternalName", internal_name),
        ("LegalCopyright", "Apache-2.0 License"),
        ("OriginalFilename", original_filename),
        ("ProductName", product_name),
        ("ProductVersion", str(version)),
    ]
    # 同时写入简体中文 (0804) 与英文 (0409) Unicode 字符串表，确保各语言 Windows 任务管理器稳定读取
    tables = [
        _ver_node(lang_code, wtype=1, value_len=0, children=[_string_node(k, v) for k, v in entries])
        for lang_code in ("080404B0", "040904B0")
    ]
    string_file_info = _ver_node("StringFileInfo", wtype=1, value_len=0, children=tables)
    trans_val = struct.pack("<HHHH", 0x0804, 0x04B0, 0x0409, 0x04B0)
    var_node = _ver_node("Translation", value=trans_val, wtype=0, value_len=len(trans_val))
    var_file_info = _ver_node("VarFileInfo", wtype=1, value_len=0, children=[var_node])
    return _ver_node(
        "VS_VERSION_INFO",
        value=fixed,
        wtype=0,
        value_len=len(fixed),
        children=[string_file_info, var_file_info],
    )


def parse_ico_resources(ico_path: Path) -> tuple[bytes, list[tuple[int, bytes]]]:
    data = Path(ico_path).read_bytes()
    if len(data) < 6:
        raise ValueError(f"ICO 文件过小：{ico_path}")
    reserved, ico_type, count = struct.unpack_from("<HHH", data, 0)
    if reserved != 0 or ico_type != 1 or count <= 0:
        raise ValueError(f"无效 ICO 文件头：{ico_path}")
    if len(data) < 6 + count * 16:
        raise ValueError(f"ICO 目录表截断：{ico_path}")
    grp_entries = []
    icon_frames = []
    for i in range(count):
        off = 6 + i * 16
        w, h, colors, res, planes, bpp, size, img_off = struct.unpack_from("<BBBBHHII", data, off)
        if size <= 0 or img_off + size > len(data):
            raise ValueError(f"ICO 第 {i + 1} 帧无效或越界：{ico_path}")
        frame = data[img_off:img_off + size]
        icon_id = i + 1
        icon_frames.append((icon_id, frame))
        grp_entries.append(
            struct.pack("<BBBBHHIH", w, h, colors, res, planes or 1, bpp or 32, size, icon_id)
        )
    grp_bytes = struct.pack("<HHH", 0, 1, count) + b"".join(grp_entries)
    return grp_bytes, icon_frames


def _enum_existing_resources(exe_path: Path, res_types: tuple[int, ...]) -> list[tuple[int, object, int]]:
    """枚举 EXE 中现有的指定资源类型，返回 [(res_type, name_or_int, lang_id), ...]。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    k32.LoadLibraryExW.restype = wintypes.HMODULE
    k32.FreeLibrary.argtypes = [wintypes.HMODULE]
    k32.FreeLibrary.restype = wintypes.BOOL

    ENUM_NAME_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t)
    ENUM_LANG_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, wintypes.WORD, ctypes.c_ssize_t)

    k32.EnumResourceNamesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ENUM_NAME_PROC, ctypes.c_ssize_t]
    k32.EnumResourceNamesW.restype = wintypes.BOOL
    k32.EnumResourceLanguagesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, ENUM_LANG_PROC, ctypes.c_ssize_t]
    k32.EnumResourceLanguagesW.restype = wintypes.BOOL

    found = []
    hmod = k32.LoadLibraryExW(str(exe_path), None, _LOAD_LIBRARY_AS_DATAFILE | _LOAD_LIBRARY_AS_IMAGE_RESOURCE)
    if not hmod:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for rtype in res_types:
            names = []

            def _on_name(_h, _t, name_ptr, _lp):
                if name_ptr is None:
                    return True
                ival = int(name_ptr)
                if ival <= 0xFFFF:
                    names.append(ival)
                else:
                    names.append(ctypes.wstring_at(ival))
                return True

            k32.EnumResourceNamesW(hmod, ctypes.c_void_p(rtype), ENUM_NAME_PROC(_on_name), 0)
            for name in names:
                langs = []

                def _on_lang(_h, _t, _n, lang_id, _lp):
                    langs.append(int(lang_id))
                    return True

                name_arg = ctypes.c_void_p(name) if isinstance(name, int) else ctypes.c_wchar_p(name)
                k32.EnumResourceLanguagesW(
                    hmod, ctypes.c_void_p(rtype), name_arg, ENUM_LANG_PROC(_on_lang), 0
                )
                for lang in langs:
                    found.append((rtype, name, lang))
    finally:
        k32.FreeLibrary(hmod)
    return found


def read_file_description(exe_path: Path) -> str:
    """用 Windows 原生 GetFileVersionInfoW 读取 EXE 的 FileDescription（任务管理器展示名）。"""
    if sys.platform != "win32":
        return ""
    ver = ctypes.WinDLL("version", use_last_error=True)
    ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    ver.GetFileVersionInfoW.restype = wintypes.BOOL
    ver.VerQueryValueW.argtypes = [
        ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
    ]
    ver.VerQueryValueW.restype = wintypes.BOOL

    dummy = wintypes.DWORD(0)
    size = ver.GetFileVersionInfoSizeW(str(exe_path), ctypes.byref(dummy))
    if not size:
        return ""
    buf = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(str(exe_path), 0, size, buf):
        return ""
    ptr = ctypes.c_void_p()
    length = wintypes.UINT(0)
    candidates = []
    if ver.VerQueryValueW(buf, r"\VarFileInfo\Translation", ctypes.byref(ptr), ctypes.byref(length)) and length.value >= 4:
        count = length.value // 4
        pairs = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint16 * (count * 2))).contents
        for i in range(count):
            candidates.append(f"{pairs[i * 2]:04X}{pairs[i * 2 + 1]:04X}")
    for fallback in ("080404B0", "040904B0"):
        if fallback not in candidates:
            candidates.append(fallback)
    for code in candidates:
        p2 = ctypes.c_void_p()
        l2 = wintypes.UINT(0)
        if ver.VerQueryValueW(buf, rf"\StringFileInfo\{code}\FileDescription", ctypes.byref(p2), ctypes.byref(l2)) and l2.value:
            return ctypes.wstring_at(p2.value).strip()
    return ""


def read_file_version_tuple(exe_path: Path):
    if sys.platform != "win32":
        return None
    ver = ctypes.WinDLL("version", use_last_error=True)
    ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    ver.GetFileVersionInfoW.restype = wintypes.BOOL
    ver.VerQueryValueW.argtypes = [
        ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
    ]
    ver.VerQueryValueW.restype = wintypes.BOOL

    dummy = wintypes.DWORD(0)
    size = ver.GetFileVersionInfoSizeW(str(exe_path), ctypes.byref(dummy))
    if not size:
        return None
    buf = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(str(exe_path), 0, size, buf):
        return None
    ptr = ctypes.c_void_p()
    length = wintypes.UINT(0)
    if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)) or length.value < 52:
        return None
    ffi = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint32 * 13)).contents
    if ffi[0] != 0xFEEF04BD:
        return None
    ms, ls = ffi[2], ffi[3]
    return (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)


def has_embedded_icon(exe_path: Path) -> bool:
    if sys.platform != "win32":
        return True
    try:
        sh32 = ctypes.WinDLL("shell32", use_last_error=True)
        sh32.ExtractIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, ctypes.c_int]
        sh32.ExtractIconW.restype = ctypes.c_ssize_t
        return int(sh32.ExtractIconW(None, str(exe_path), -1)) >= 1
    except Exception:
        return False


def build_branded_exe(
    src_pythonw: Path,
    dst_exe: Path,
    ico_path: Path,
    version: str,
    *,
    display_name: str = BRAND_DISPLAY_NAME,
    verify_exec: bool = True,
) -> Path:
    """从 pythonw.exe 生成带中文描述与图标的 PaperPiggy.exe，并做回读与可运行自检。"""
    if sys.platform != "win32":
        raise RuntimeError("PaperPiggy.exe 仅在 Windows 平台构建")
    src_pythonw = Path(src_pythonw)
    dst_exe = Path(dst_exe)
    ico_path = Path(ico_path)
    if not src_pythonw.is_file():
        raise FileNotFoundError(f"找不到母本解释器：{src_pythonw}")
    if not ico_path.is_file():
        raise FileNotFoundError(f"找不到图标文件：{ico_path}")

    grp_bytes, icon_frames = parse_ico_resources(ico_path)
    ver_bytes = build_version_info_bytes(
        version,
        file_description=display_name,
        product_name=display_name,
        original_filename=dst_exe.name,
    )

    tmp_exe = dst_exe.with_name(dst_exe.name + ".tmp")
    shutil.copy2(src_pythonw, tmp_exe)

    try:
        existing = _enum_existing_resources(tmp_exe, (_RT_VERSION, _RT_ICON, _RT_GROUP_ICON))

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.BeginUpdateResourceW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL]
        k32.BeginUpdateResourceW.restype = wintypes.HANDLE
        k32.UpdateResourceW.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, wintypes.WORD, ctypes.c_void_p, wintypes.DWORD,
        ]
        k32.UpdateResourceW.restype = wintypes.BOOL
        k32.EndUpdateResourceW.argtypes = [wintypes.HANDLE, wintypes.BOOL]
        k32.EndUpdateResourceW.restype = wintypes.BOOL

        hupd = k32.BeginUpdateResourceW(str(tmp_exe), False)
        if not hupd:
            raise ctypes.WinError(ctypes.get_last_error())
        committed = False
        try:
            # 1) 清除母本自带的 Python 版本与图标资源，避免任务管理器读到旧语言槽位
            for rtype, name, lang in existing:
                name_arg = ctypes.c_void_p(name) if isinstance(name, int) else ctypes.c_wchar_p(name)
                if not k32.UpdateResourceW(hupd, ctypes.c_void_p(rtype), name_arg, lang, None, 0):
                    raise ctypes.WinError(ctypes.get_last_error())

            # 2) 写入「论文小猪」版本信息（简体中文 + 英文表，主资源槽用 0x0804）
            ver_buf = ctypes.create_string_buffer(ver_bytes, len(ver_bytes))
            if not k32.UpdateResourceW(
                hupd, ctypes.c_void_p(_RT_VERSION), ctypes.c_void_p(1), 0x0804, ver_buf, len(ver_bytes)
            ):
                raise ctypes.WinError(ctypes.get_last_error())

            # 3) 写入多尺寸应用图标
            for icon_id, frame in icon_frames:
                fbuf = ctypes.create_string_buffer(frame, len(frame))
                if not k32.UpdateResourceW(
                    hupd, ctypes.c_void_p(_RT_ICON), ctypes.c_void_p(icon_id), 0x0409, fbuf, len(frame)
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
            gbuf = ctypes.create_string_buffer(grp_bytes, len(grp_bytes))
            if not k32.UpdateResourceW(
                hupd, ctypes.c_void_p(_RT_GROUP_ICON), ctypes.c_void_p(1), 0x0409, gbuf, len(grp_bytes)
            ):
                raise ctypes.WinError(ctypes.get_last_error())

            if not k32.EndUpdateResourceW(hupd, False):
                raise ctypes.WinError(ctypes.get_last_error())
            committed = True
        finally:
            if not committed:
                k32.EndUpdateResourceW(hupd, True)

        # 回读核验：Windows 必须能正确解析出「论文小猪」与目标版本
        got_desc = read_file_description(tmp_exe)
        got_ver = read_file_version_tuple(tmp_exe)
        want_ver = _parse_version_quad(version)
        if got_desc != display_name:
            raise RuntimeError(f"EXE 版本描述回读不符：期望 {display_name!r}，实际 {got_desc!r}")
        if got_ver != want_ver:
            raise RuntimeError(f"EXE 版本号回读不符：期望 {want_ver}，实际 {got_ver}")
        if not has_embedded_icon(tmp_exe):
            raise RuntimeError("EXE 内嵌图标资源回读失败")

        tmp_exe.replace(dst_exe)
    except Exception:
        tmp_exe.unlink(missing_ok=True)
        raise

    if verify_exec:
        try:
            r = subprocess.run(
                [str(dst_exe), "-c", "import sys; print(sys.executable)"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                creationflags=0x08000000,
            )
            if r.returncode != 0 or dst_exe.name.lower() not in (r.stdout or "").lower():
                raise RuntimeError(f"PaperPiggy.exe 启动自检失败（rc={r.returncode}）：{r.stdout} {r.stderr}")
        except Exception:
            dst_exe.unlink(missing_ok=True)
            raise

    return dst_exe


def exe_brand_signature(src_pythonw: Path, ico_path: Path, version: str) -> str:
    h = hashlib.sha256()
    h.update(Path(src_pythonw).read_bytes())
    h.update(Path(ico_path).read_bytes())
    h.update(f"{BRAND_DISPLAY_NAME}|{BRAND_COMPANY}|{BRAND_EXE_NAME}|{version}".encode("utf-8"))
    return h.hexdigest()
