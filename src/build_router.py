# -*- coding: utf-8 -*-
"""编译 Windows 原生无黑框链接分流器 piggy_router.exe（DEV_ONLY，不进分发包）。

使用 Windows 10/11 系统自带的 .NET Framework 4.x x64 csc.exe 编译为 GUI 子系统（/target:winexe），
仅引用 mscorlib.dll（零第三方依赖、无需安装 Go/Rust/VS），体积 ~20 KB，启动 ~20 ms，
内嵌 PaperPiggy 图标与版本信息（版本号唯一源：config.APP_VERSION）。

用法：
    python src/build_router.py
    python src/build_router.py --force
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import config as C
from icon_utils import ensure_multi_size_ico

SOURCE_CS = SRC / "router_src" / "piggy_router.cs"
OUTPUT_DIR = SRC / "bin"
OUTPUT_EXE = OUTPUT_DIR / "piggy_router.exe"
SIG_FILE = OUTPUT_DIR / ".piggy_router.sha256"
ICON_PNG = SRC / "web" / "PaperPiggy.png"
ICON_ICO = SRC.parent / "installer" / "PaperPiggy.ico"

CSC_CANDIDATES = (
    Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"),
    Path(r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"),
)


def _find_csc() -> Path:
    for cand in CSC_CANDIDATES:
        if cand.is_file():
            return cand
    raise RuntimeError(
        "未找到 Windows 内置 C# 编译器 csc.exe（C:\\Windows\\Microsoft.NET\\Framework64\\v4.0.30319\\csc.exe）。"
    )


def _version_quad(version_str: str) -> str:
    nums = [int(x) for x in re.findall(r"\d+", str(version_str or "0"))[:4]]
    while len(nums) < 4:
        nums.append(0)
    return ".".join(str(n) for n in nums)


def build_signature(source_cs: Path = SOURCE_CS, icon_png: Path = ICON_PNG, version: str = C.APP_VERSION) -> str:
    h = hashlib.sha256()
    h.update(source_cs.read_bytes())
    if icon_png.is_file():
        h.update(icon_png.read_bytes())
    h.update(str(version).encode("utf-8"))
    h.update(b"piggy_router_v1_mscorlib_only")
    return h.hexdigest()


def build_router(force: bool = False, output_exe: Path = OUTPUT_EXE) -> Path:
    if sys.platform != "win32":
        raise RuntimeError("piggy_router.exe 仅支持在 Windows 上编译。")
    if not SOURCE_CS.is_file():
        raise FileNotFoundError(f"找不到分流器源码：{SOURCE_CS}")

    output_exe = Path(output_exe)
    output_exe.parent.mkdir(parents=True, exist_ok=True)
    sig_file = output_exe.with_name(".piggy_router.sha256")
    wanted_sig = build_signature()
    current_sig = sig_file.read_text(encoding="ascii").strip() if sig_file.is_file() else ""

    if not force and output_exe.is_file() and current_sig == wanted_sig:
        return output_exe

    csc = _find_csc()
    ver_quad = _version_quad(C.APP_VERSION)
    asm_info = (
        "using System.Reflection;\n"
        '[assembly: AssemblyTitle("PaperPiggy 链接分流器")]\n'
        '[assembly: AssemblyDescription("PaperPiggy Windows 本地链接分流器（无黑框原生转发）")]\n'
        '[assembly: AssemblyProduct("PaperPiggy")]\n'
        '[assembly: AssemblyCompany("DrinkTea905")]\n'
        f'[assembly: AssemblyVersion("{ver_quad}")]\n'
        f'[assembly: AssemblyFileVersion("{ver_quad}")]\n'
    )

    ico_path = None
    if ICON_PNG.is_file():
        ico_target = ICON_ICO if ICON_ICO.parent.is_dir() else (output_exe.parent / "PaperPiggy.ico")
        try:
            ensure_multi_size_ico(ICON_PNG, ico_target, force=False)
            if ico_target.is_file():
                ico_path = ico_target
        except Exception:
            if ICON_ICO.is_file():
                ico_path = ICON_ICO

    with tempfile.TemporaryDirectory(prefix="paperpiggy_router_build_") as tmp:
        tmp_dir = Path(tmp)
        asm_file = tmp_dir / "AssemblyInfo.cs"
        asm_file.write_text(asm_info, encoding="utf-8")
        tmp_exe = tmp_dir / "piggy_router.exe"

        cmd = [
            str(csc),
            "/nologo",
            "/noconfig",
            "/target:winexe",
            "/optimize+",
            "/platform:x64",
            "/utf8output",
            "/r:mscorlib.dll",
            f"/out:{tmp_exe}",
        ]
        if ico_path is not None:
            cmd.append(f"/win32icon:{ico_path}")
        cmd.extend([str(SOURCE_CS), str(asm_file)])

        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=C.SUBPROC_NO_WINDOW,
        )
        if res.returncode != 0 or not tmp_exe.is_file():
            detail = (res.stdout + "\n" + res.stderr).strip()
            raise RuntimeError(f"编译 piggy_router.exe 失败（exit={res.returncode}）：\n{detail}")

        # Verify PE subsystem == 2 (IMAGE_SUBSYSTEM_WINDOWS_GUI, no console black box)
        raw = tmp_exe.read_bytes()
        if len(raw) < 0x100 or raw[:2] != b"MZ":
            raise RuntimeError("编译产物不是有效的 Windows PE 文件。")
        pe_off = int.from_bytes(raw[0x3C:0x40], "little")
        subsystem = int.from_bytes(raw[pe_off + 24 + 68:pe_off + 24 + 70], "little")
        if subsystem != 2:
            raise RuntimeError(f"piggy_router.exe 子系统异常（{subsystem} != 2 GUI），已拒绝写入。")

        staged = output_exe.with_suffix(".exe.new")
        staged.write_bytes(raw)
        os.replace(staged, output_exe)
        sig_file.write_text(wanted_sig + "\n", encoding="ascii")

    return output_exe


def main(argv=None):
    ap = argparse.ArgumentParser(description="编译 PaperPiggy 链接分流器 piggy_router.exe")
    ap.add_argument("--force", action="store_true", help="忽略签名缓存强制重新编译")
    args = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    out = build_router(force=args.force)
    size_kb = out.stat().st_size / 1024.0
    print(f"[router] 编译完成：{out}（{size_kb:.1f} KB，GUI 无黑框子系统，v{C.APP_VERSION}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
