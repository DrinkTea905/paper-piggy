# -*- coding: utf-8 -*-
r"""
自动更新器 —— 只换 app\，绝不碰 python\ 与用户数据。

本模块已由设置页「应用更新」接线：server 下载增量包，launcher 用独立的无窗进程执行本文件，
主应用退出后再替换 app\。更新结果写到数据家下的 update\update.log；失败时会尝试重启旧版并
给出可见提示，不能把失败静默吞掉。

【为什么只换 app\】
  · python\ 是 800M 的运行时，换它等于重装，且失败风险高（DLL 被占用）。
  · 用户数据在安装目录的 data\（数据与程序同目录）或 %LOCALAPPDATA%\PaperPiggy\data，
    **任何情况下都不能动**。
  · app\ 是纯 .py + web\，几 MB，替换快、回滚易。

【开源明文 .py 的特有坑 —— 用户可能改过包里的代码】
  本项目刻意以明文 .py 分发（不编译不混淆），所以用户完全可能自己改了 app\ 里的文件。
  无脑覆盖 = 把人家的修改抹掉。所以更新前会拿 app\version.json 里的 sha256 清单
  逐文件比对：改过的文件会复制到「你改过的旧代码-<旧版本>\」，不会静默丢失。
  ⚠️ Inno 覆盖安装仍会以 `Flags: ignoreversion` 覆盖 app\；这项保护只适用于应用内更新。

【流程】
  check()     查 GitHub Release latest → 比版本
  download()  下 app 包 → sha256 校验（不过就删掉重来，绝不用坏包）
  apply()     ← 由**独立进程**执行：等主进程退出 → 备份 app\ → 替换 → 校验 → 失败回滚

用法：
    python updater.py --check              # 只查，输出 JSON
    python updater.py --download           # 查 + 下载 + 校验（不应用）
    python updater.py --apply --pid <PID>  # 等 PID 退出后应用更新（由应用自己拉起）
"""
import sys, os, json, time, shutil, hashlib, zipfile, argparse, tempfile, subprocess, traceback, stat
import importlib.util
import re
import tokenize
from pathlib import Path, PurePosixPath
import html as html_mod
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener,
    urlopen,
    urlopen as _urllib_urlopen,
)
from urllib.error import URLError, HTTPError

sys.path.insert(0, str(Path(__file__).parent))
import config as C

GH_OWNER = "DrinkTea905"
GH_REPO  = "paper-piggy"
API_LATEST = f"https://api.github.com/repos/{GH_OWNER}/{GH_REPO}/releases/latest"
WEB_LATEST = f"https://github.com/{GH_OWNER}/{GH_REPO}/releases/latest"
ATOM_FEED  = f"https://github.com/{GH_OWNER}/{GH_REPO}/releases.atom"
UA = {"User-Agent": f"PaperPiggy/{getattr(C, 'APP_VERSION', '0')} (+https://github.com/{GH_OWNER}/{GH_REPO})"}

APP_DIR    = C.APP                       # 分发包里 = <bundle>\app
BUNDLE_DIR = APP_DIR.parent              # <bundle>
UPDATE_DIR = C.DATA.parent / "update"    # 数据家下的 update\（可写，且不在 app\ 里）
UPDATE_LOG = UPDATE_DIR / "update.log"


def _log(event, detail=None):
    """独立 updater 没有控制台；把每次开始、结果和未捕获异常写进持久日志。"""
    try:
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        payload = detail if isinstance(detail, str) else json.dumps(detail or {}, ensure_ascii=False)
        with open(UPDATE_LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {event}: {payload}\n")
    except Exception:
        pass


def _notify(title, message):
    """应用已经关闭时用系统消息框提示结果；非 Windows 至少保留日志。"""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, str(message), str(title), 0x10 | 0x40000)
            return
        except Exception:
            pass
    _log(title, message)


# ───────────────────────── 版本比较 ─────────────────────────

def _ver_tuple(v):
    """语义化版本 → 可比较的元组。

    末位是「预发布标记」：正式版 1，预发布（-rc1/-beta 等）0 —— 这样 1.0.0 > 1.0.0-rc1，
    符合 semver。少了这一位的话，发了 rc1 的用户永远收不到正式版更新
    （因为 1.0.0-rc1 会被解析成 (1,0,0)，与正式版 (1,0,0) 相等）。

    >>> _ver_tuple("1.0.0")       # (1, 0, 0, 1)
    >>> _ver_tuple("1.0.0-rc1")   # (1, 0, 0, 0)
    """
    s = str(v).strip().lstrip("vV")
    core, _, pre = s.partition("-")          # "1.0.0-rc1" → core="1.0.0", pre="rc1"
    nums = []
    for part in core.split("."):
        try:
            nums.append(int(part))
        except ValueError:
            break
    while len(nums) < 3:                      # "1.2" → (1,2,0)，保证位数一致才好比较
        nums.append(0)
    nums.append(0 if pre else 1)              # 有预发布后缀 → 排在正式版之前
    return tuple(nums)


def is_newer(remote, local):
    return _ver_tuple(remote) > _ver_tuple(local)


def missing_runtime_components():
    """应用增量包补不了 python/ 下的依赖或专用启动程序；返回当前运行时缺失的必需组件。"""
    required = (("rapidocr", "本地 OCR"), ("cv2", "OpenCV"))
    missing = []
    for module, label in required:
        try:
            if importlib.util.find_spec(module) is None:
                missing.append(label)
        except Exception:
            missing.append(label)
    if (sys.platform == "win32"
            and (BUNDLE_DIR / "run_localkb.py").is_file()
            and (BUNDLE_DIR / "python" / "pythonw.exe").is_file()
            and not (BUNDLE_DIR / "python" / "PaperPiggy.exe").is_file()):
        missing.append("「论文小猪」专用启动程序")
    return missing


# ───────────────────────── 查新版 ─────────────────────────

class _StopRedirect(HTTPRedirectHandler):
    """拦截 3xx 重定向以直接读取 Location，免去拉取整页 HTML。"""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _resolve_latest_tag_via_web(timeout=12):
    """通过 GitHub 网页版 /releases/latest 重定向解析最新 tag（不走 api.github.com，不受匿名每小时 60 次限流）。"""
    req = Request(WEB_LATEST, headers=UA)
    target_url = None
    if urlopen is not _urllib_urlopen:
        with urlopen(req, timeout=timeout) as r:
            target_url = r.geturl()
    else:
        opener = build_opener(_StopRedirect())
        try:
            with opener.open(req, timeout=timeout) as r:
                target_url = r.geturl()
        except HTTPError as e:
            try:
                if e.code in (301, 302, 303, 307, 308):
                    loc = e.headers.get("Location") if e.headers else ""
                    if loc:
                        target_url = urljoin(WEB_LATEST, loc)
                if not target_url:
                    raise
            finally:
                try:
                    e.close()
                except Exception:
                    pass
    u = urlparse(str(target_url or ""))
    if u.scheme != "https" or u.netloc.lower() != "github.com":
        raise ValueError(f"不受信任的重定向目标：{u.netloc or target_url}")
    m = re.fullmatch(
        rf"/{re.escape(GH_OWNER)}/{re.escape(GH_REPO)}/releases/tag/(v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)",
        u.path.rstrip("/"),
    )
    if not m:
        raise ValueError(f"无法从 GitHub 页面解析最新版本号：{u.path}")
    tag_raw = m.group(1)
    return tag_raw, tag_raw.lstrip("vV")


def _fetch_atom_notes(tag_raw, timeout=8):
    """从官方 releases.atom 读取更新说明（失败返回空串，不影响主流程）。"""
    try:
        req = Request(ATOM_FEED, headers=UA)
        with urlopen(req, timeout=timeout) as r:
            xml_text = r.read().decode("utf-8", errors="replace")
        root = ET.fromstring(xml_text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        want_suffix = f"/releases/tag/{tag_raw}"
        for entry in root.findall("a:entry", ns):
            link = entry.find("a:link", ns)
            href = (link.attrib.get("href") or "") if link is not None else ""
            if href.endswith(want_suffix):
                raw_c = entry.findtext("a:content", default="", namespaces=ns)
                plain = re.sub(r"<(?:/?(?:p|div|li|br|h[1-6])[^>]*)>", "\n", raw_c, flags=re.I)
                plain = html_mod.unescape(re.sub(r"<[^>]+>", "", plain))
                plain = re.sub(r"\n{3,}", "\n\n", plain).strip()
                return plain[:2000]
    except Exception:
        pass
    return ""


def _check_via_web_fallback(cur, timeout=12):
    tag_raw, latest = _resolve_latest_tag_via_web(timeout=timeout)
    base = f"https://github.com/{GH_OWNER}/{GH_REPO}/releases/download/{tag_raw}"
    zip_name = f"paper-piggy-app-{latest}.zip"
    sha_name = zip_name + ".sha256"
    exe_name = f"PaperPiggy-{latest}-win64.exe"
    asset_url = f"{base}/{zip_name}"
    sha_url = f"{base}/{sha_name}"
    installer_url = f"{base}/{exe_name}"
    asset = sha = None
    if is_newer(latest, cur):
        sha_txt = _fetch_text(sha_url, timeout=timeout, tries=1)
        want = (sha_txt.split()[0].strip().lower() if sha_txt else "")
        if re.fullmatch(r"[0-9a-f]{64}", want):
            asset, sha = asset_url, sha_url
    notes = _fetch_atom_notes(tag_raw, timeout=min(8, timeout))
    missing_runtime = missing_runtime_components()
    return {
        "current": cur,
        "latest": latest,
        "has_update": is_newer(latest, cur) and bool(asset),
        "url": asset,
        "sha256_url": sha,
        "needs_full_installer": bool(missing_runtime),
        "missing_runtime": missing_runtime,
        "installer_url": installer_url,
        "notes": notes,
        "source": "web-fallback",
    }


def check(timeout=12, tries=3):
    """返回 {'current','latest','has_update','url','sha256','notes'}；网络失败返回 error 字段。
    API 限流（403/429）或超时失败时自动切换 GitHub Release 网页重定向兜底，仍保持官方直链与 sha256 校验。"""
    cur = getattr(C, "APP_VERSION", "0.0.0")
    rel = None
    last = None
    for i in range(tries):
        try:
            req = Request(API_LATEST, headers=UA)
            with urlopen(req, timeout=timeout) as r:
                rel = json.loads(r.read().decode("utf-8"))
            break
        except HTTPError as e:
            last = e
            if e.code in (403, 429):
                break
            if i < tries - 1:
                time.sleep(1.5 * (i + 1))
        except (URLError, TimeoutError, OSError) as e:
            last = e
            if i < tries - 1:
                time.sleep(1.5 * (i + 1))
    if rel is None:
        try:
            return _check_via_web_fallback(cur, timeout=timeout)
        except Exception:
            return {"current": cur, "has_update": False, "error": f"{type(last).__name__}: {last}"}

    latest = (rel.get("tag_name") or "").lstrip("vV")
    if not latest:
        return {"current": cur, "has_update": False, "error": "Release 没有 tag_name"}

    # 约定：app 更新包的资产名形如 paper-piggy-app-<version>.zip，同名 .sha256 放校验和
    asset = sha = installer = None
    for a in rel.get("assets") or []:
        n = a.get("name") or ""
        if n.startswith("paper-piggy-app-") and n.endswith(".zip"):
            asset = a.get("browser_download_url")
        elif n.startswith("paper-piggy-app-") and n.endswith(".zip.sha256"):
            sha = a.get("browser_download_url")
        elif n.startswith("PaperPiggy-") and n.endswith("-win64.exe"):
            installer = a.get("browser_download_url")

    missing_runtime = missing_runtime_components()

    return {
        "current":    cur,
        "latest":     latest,
        "has_update": is_newer(latest, cur) and bool(asset),
        "url":        asset,
        "sha256_url": sha,
        # 旧运行时即使先装了 app 增量包，也拿不到新增 wheel。新版启动后会据此
        # 明确引导用户运行完整安装器；覆盖安装不删除任何用户数据。
        "needs_full_installer": bool(missing_runtime),
        "missing_runtime": missing_runtime,
        "installer_url": installer,
        "notes":      (rel.get("body") or "")[:2000],
    }


# ───────────────────────── 下载 + 校验 ─────────────────────────

def _sha256(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _mirror_base():
    """国内镜像目录前缀（settings.update.mirror_base）。空则不启用。"""
    try:
        import settings as S
        b = (S.load().get("update") or {}).get("mirror_base") or ""
        return b.rstrip("/") + "/" if b else ""
    except Exception:
        return ""


def _candidate_urls(primary_url, filename):
    """下载源，按序尝试：GitHub 直链优先，再镜像。镜像 URL = mirror_base + 文件名。"""
    urls = [primary_url] if primary_url else []
    mb = _mirror_base()
    if mb and filename:
        murl = mb + filename
        if murl not in urls:
            urls.append(murl)
    return urls


def _official_release_asset(url, filename):
    """只信 GitHub 官方 Release 里、文件名完全匹配的资产直链。"""
    if not url or not filename:
        return False
    try:
        u = urlparse(str(url))
        prefix = f"/{GH_OWNER}/{GH_REPO}/releases/download/"
        return (u.scheme == "https" and u.netloc.lower() == "github.com"
                and u.path.startswith(prefix) and u.path.endswith("/" + filename))
    except Exception:
        return False


def _fetch_to(url, dst, progress=None, timeout=60):
    """把 url 下到 dst。任一步失败抛异常（调用方负责删残包、试下一个源）。"""
    with urlopen(Request(url, headers=UA), timeout=timeout) as r:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        with open(dst, "wb") as f:
            while True:
                b = r.read(1 << 16)
                if not b:
                    break
                f.write(b)
                done += len(b)
                if progress:
                    progress(done, total)


def _fetch_text(url, timeout=15, tries=2):
    for i in range(tries):
        try:
            with urlopen(Request(url, headers=UA), timeout=timeout) as r:
                return r.read().decode("utf-8")
        except Exception:
            if i < tries - 1:
                time.sleep(1.0)
    return None


def download(info=None, progress=None, tries=3):
    """下 app 包并校验 sha256。校验不过 → 删掉，返回 error（绝不把坏包留在盘上）。
    多源 + 重试：每个源（GitHub 直链、国内镜像）各试几次；国内连 GitHub 易超时，镜像兜底。"""
    info = info or check()
    if not info.get("has_update"):
        return {"ok": False, "error": "没有可用更新"}

    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    dst = UPDATE_DIR / f"app-{info['latest']}.zip"
    filename = f"paper-piggy-app-{info['latest']}.zip"

    # 校验和必须来自 GitHub 官方 Release；镜像只能承载包，不能成为信任根。
    sha_url = info.get("sha256_url")
    if not _official_release_asset(sha_url, filename + ".sha256"):
        return {"ok": False, "error": "Release 缺少官方 sha256 校验文件，已拒绝未验证更新"}
    txt = _fetch_text(sha_url)
    want = (txt.split()[0].strip().lower() if txt else "")
    if not re.fullmatch(r"[0-9a-f]{64}", want):
        return {"ok": False, "error": "官方 sha256 校验文件缺失或格式无效，已拒绝更新"}

    urls = _candidate_urls(info.get("url"), filename)
    if not urls:
        return {"ok": False, "error": "Release 里没有可下载的 app 包资产"}

    last_err = None
    for url in urls:
        src = "镜像" if url != info.get("url") else "GitHub"
        for i in range(tries):
            try:
                _fetch_to(url, dst, progress=progress, timeout=90)
                got = _sha256(dst)
                if got != want:
                    dst.unlink(missing_ok=True)
                    last_err = f"{src} sha256 不符（期望 {want[:12]}…，实际 {got[:12]}…）"
                    break                      # 校验失败换下一个源，别在同一坏源上重试
                return {"ok": True, "zip": str(dst), "version": info["latest"],
                        "sha256": got, "verified": True, "source": src}
            except Exception as e:
                dst.unlink(missing_ok=True)
                last_err = f"{src}: {type(e).__name__}: {e}"
                if i < tries - 1:
                    time.sleep(2.0 * (i + 1))

    hint = "" if _mirror_base() else "（可在设置里填「国内镜像」兜底，见 README）"
    return {"ok": False, "error": f"下载失败{hint}：{last_err}"}


# ───────────────────────── 用户改动检测 ─────────────────────────

def _safe_manifest_rel(rel):
    p = PurePosixPath(str(rel).replace("\\", "/"))
    return (bool(rel) and not p.is_absolute() and ".." not in p.parts
            and not any(":" in part for part in p.parts))


def _is_link_or_reparse(path):
    try:
        st = Path(path).lstat()
        return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def _app_files(app_dir):
    """列出 app 内真实文件；缓存与版本清单本身不算用户源码改动。"""
    result = {}
    app_dir = Path(app_dir)
    if not app_dir.exists():
        return result
    if _is_link_or_reparse(app_dir):
        raise RuntimeError(f"app 目录是链接或重解析点：{app_dir}")
    for root, dirs, files in os.walk(app_dir, topdown=True, followlinks=False):
        root = Path(root)
        kept_dirs = []
        for name in dirs:
            p = root / name
            if _is_link_or_reparse(p):
                raise RuntimeError(f"app 内含链接或重解析点：{p.relative_to(app_dir)}")
            if name != "__pycache__":
                kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in files:
            p = root / name
            if _is_link_or_reparse(p):
                raise RuntimeError(f"app 内含链接或重解析点：{p.relative_to(app_dir)}")
            if name == "version.json" or p.suffix.lower() in {".pyc", ".pyo"}:
                continue
            result[p.relative_to(app_dir).as_posix()] = p
    return result


def _read_app_manifest(app_dir, verify_hashes=False):
    vj = Path(app_dir) / "version.json"
    if not vj.is_file():
        raise RuntimeError("缺少 version.json")
    try:
        man = json.loads(vj.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError(f"version.json 无法解析：{e}") from e
    if not isinstance(man, dict) or not str(man.get("version") or "").strip():
        raise RuntimeError("version.json 缺少有效 version")
    files = man.get("files")
    if not isinstance(files, dict) or not files:
        raise RuntimeError("version.json 缺少文件哈希清单")
    actual = _app_files(app_dir) if verify_hashes else None
    if verify_hashes:
        missing = sorted(set(files) - set(actual))
        extras = sorted(set(actual) - set(files))
        if missing:
            raise RuntimeError(f"更新包缺少清单文件：{missing[0]}")
        if extras:
            raise RuntimeError(f"更新包含未列入哈希清单的文件：{extras[0]}")
    for rel, want in files.items():
        if not _safe_manifest_rel(rel) or not re.fullmatch(r"[0-9a-fA-F]{64}", str(want)):
            raise RuntimeError(f"version.json 含无效文件条目：{rel!r}")
        if verify_hashes:
            p = actual[rel]
            got = _sha256(p)
            if got.lower() != str(want).lower():
                raise RuntimeError(f"更新包文件哈希不符：{rel}")
    return man


def local_modification_report(app_dir=None):
    """完整识别新增、修改、删除；清单不可用时把整个旧 app 视为待保全。"""
    app_dir = Path(app_dir or APP_DIR)
    actual = _app_files(app_dir)
    report = {"manifest_ok": False, "manifest_error": None,
              "added": [], "modified": [], "deleted": []}
    try:
        man = _read_app_manifest(app_dir)
    except Exception as e:
        report["manifest_error"] = str(e)
        report["added"] = sorted(actual)
        return report

    report["manifest_ok"] = True
    expected = man["files"]
    expected_keys = set(expected)
    actual_keys = set(actual)
    report["added"] = sorted(actual_keys - expected_keys)
    report["deleted"] = sorted(expected_keys - actual_keys)
    report["modified"] = sorted(
        rel for rel in (actual_keys & expected_keys)
        if _sha256(actual[rel]).lower() != str(expected[rel]).lower())
    return report


def local_modifications():
    """兼容旧调用方：返回所有新增、修改、删除的相对路径。"""
    r = local_modification_report()
    return sorted(set(r["added"] + r["modified"] + r["deleted"]))


def _unique_sibling(parent, name):
    candidate = Path(parent) / name
    if not candidate.exists():
        return candidate
    for i in range(2, 1000):
        candidate = Path(parent) / f"{name}-{i}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"无法为 {name} 分配保全目录")


def _preserve_user_app(report, old_ver):
    """保全用户本地改动：清单有效时仅复制实际新增/修改的文件与清单（跳过 __pycache__ 与未改二进制），
    大幅减少升级磁盘占用；仅当旧清单缺失或损坏时才兜底整目录保全。"""
    kept = _unique_sibling(BUNDLE_DIR, f"你改过的旧代码-{old_ver}")
    if report.get("manifest_ok"):
        kept.mkdir(parents=True, exist_ok=True)
        changed = sorted(set((report.get("added") or []) + (report.get("modified") or [])))
        for rel in changed:
            rel_norm = str(rel).replace("\\", "/").strip("/")
            if not rel_norm or "__pycache__" in rel_norm.split("/") or rel_norm.lower().endswith((".pyc", ".pyo")):
                continue
            src = APP_DIR / Path(rel_norm)
            if not src.is_file():
                continue
            dst = kept / Path(rel_norm)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    else:
        shutil.copytree(
            APP_DIR, kept,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    (kept / "用户改动清单.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return kept


# ───────────────────────── 应用更新（独立进程执行）─────────────────────────
#
# ★★ 数据安全的全部保证都在这一节 ★★
# apply() **只操作 app\ 和它的临时兄弟目录**（.app.new / .app.old / 你改过的旧代码-<ver>）。
# 从头到尾**不引用** DATA、0_Agent交付物、0_Agent资料库、models\、python\、git\ ——
# 数据与程序同目录后，这条边界就是「升级不丢数据」的命根子，改这一节前先想清楚这句话。
#
# 与旧版的关键区别（旧版有「假回滚」bug）：
#   旧：备份 app\ → 就地 extractall 覆盖 live app\ → 失败时 rmtree(live)+move(backup)。
#       rmtree 删不干净（文件被占用）时，move 会把备份塞进残缺目录里，app\ 留在半坏状态。
#   新：新版**先解压到暂存目录并验证能启动**，全程不碰 live app\；确认没问题后才做
#       **两次改名**交换（同卷 rename，快且原子）。回滚 = 一次改名，最稳。

def _pid_alive(pid):
    r"""进程还活着吗 —— **非破坏性**探测。
    ⚠️ 绝不能用 os.kill(pid, 0)：在 Windows 上 Python 的 os.kill 对非 CTRL 信号一律
       调 TerminateProcess **强杀**目标（signal 0 也不例外）—— 那会在升级时把 launcher
       打死，而不是"等它自己退"。所以用 OpenProcess + GetExitCodeProcess 只读地查。"""
    if sys.platform == "win32":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return False                       # 打不开句柄 → 当作已退出
            code = ctypes.c_ulong()
            k32.GetExitCodeProcess(h, ctypes.byref(code))
            k32.CloseHandle(h)
            return code.value == 259               # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _wait_pid_exit(pid, timeout=60):
    r"""等主进程退出。app\ 里的 .py 被占用时改名会失败。"""
    if not pid:
        return True
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not _pid_alive(pid):
            return True
        time.sleep(0.5)
    return False


def _writable(d):
    try:
        d.mkdir(parents=True, exist_ok=True)
        t = d / ".w"
        t.write_text("x", encoding="utf-8"); t.unlink()
        return True
    except Exception:
        return False


def _rename_retry(src, dst, tries=20, wait=0.5):
    r"""改名，带重试。杀软/OneDrive/刚退出的进程可能还攥着 app\ 里的文件句柄，
    第一下 rename 会 PermissionError；等一会儿句柄释放就成了。20×0.5s = 最多等 10s。"""
    last = None
    for _ in range(tries):
        try:
            os.rename(src, dst)
            return
        except OSError as e:
            last = e
            time.sleep(wait)
    raise last


# ★ 无窗铁律（CLAUDE.md §0.5）：更新链路里的每个子进程都必须无控制台窗口，
#   否则升级时会闪黑窗。用包内 pythonw.exe（GUI 子系统、无控制台）+ CREATE_NO_WINDOW 双保险。
_NO_WINDOW = C.SUBPROC_NO_WINDOW   # CREATE_NO_WINDOW；与其它子进程共用 config 单一事实源


def _pyw():
    """无窗解释器：优先包内 pythonw.exe，回退当前解释器（源码态可能是 python.exe，但那不发布）。"""
    p = BUNDLE_DIR / "python" / "pythonw.exe"
    return str(p) if p.exists() else sys.executable


def _importable(app_dir):
    """在给定 app 目录里能不能 import config 并读出版本 —— 换代码前后都用它把关。"""
    r = subprocess.run(
        [_pyw(), "-c",
         "import sys; sys.path.insert(0, r'%s'); import config; print(config.APP_VERSION)" % app_dir],
        capture_output=True, text=True, timeout=60,
        creationflags=_NO_WINDOW,        # ★ 不闪黑窗
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "")[-500:])
    return (r.stdout or "").strip()


def _compile_python_tree(app_dir):
    """只做语法编译，不落 pyc；任一 .py 损坏都在交换 live app 前挡住。"""
    files = sorted(Path(app_dir).rglob("*.py"))
    if not files:
        raise RuntimeError("更新包里没有 Python 源码")
    for p in files:
        try:
            with tokenize.open(p) as f:
                source = f.read()
            compile(source, str(p), "exec", dont_inherit=True)
        except Exception as e:
            raise RuntimeError(f"Python 语法预检失败：{p.relative_to(app_dir)}：{e}") from e


def _preflight_app(app_dir, expected_version=None, require_manifest=True):
    """完整预检源码语法、清单哈希、可导入性与版本一致性。"""
    app_dir = Path(app_dir)
    _compile_python_tree(app_dir)
    meta = _read_app_manifest(app_dir, verify_hashes=True) if require_manifest else None
    manifest_version = str(meta["version"]).strip() if meta else None
    imported_version = _importable(app_dir)
    wanted = str(expected_version).strip() if expected_version is not None else manifest_version
    if manifest_version and imported_version != manifest_version:
        raise RuntimeError(
            f"config.APP_VERSION={imported_version} 与 version.json={manifest_version} 不一致")
    if wanted and imported_version != wanted:
        raise RuntimeError(f"应用版本不符：期望 {wanted}，实际 {imported_version}")
    return imported_version, meta


def _validate_zip_members(zf):
    """拒绝目录穿越、绝对路径和链接；更新包只允许普通文件/目录。"""
    for info in zf.infolist():
        rel = PurePosixPath(info.filename.replace("\\", "/"))
        mode = (info.external_attr >> 16) & 0xFFFF
        file_type = stat.S_IFMT(mode)
        if (not info.filename or rel.is_absolute() or ".." in rel.parts
                or any(":" in part for part in rel.parts)):
            raise RuntimeError(f"更新包含不安全路径：{info.filename!r}")
        if stat.S_ISLNK(mode) or file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise RuntimeError(f"更新包含不允许的链接或特殊文件：{info.filename!r}")


def _confirmed_rollback(old_keep, old_ver, failed_source=None):
    """恢复旧 app 并确认可导入；未确认时绝不清理任何故障现场。"""
    failed_dir = None
    try:
        if failed_source and Path(failed_source).exists():
            failed_dir = _unique_sibling(BUNDLE_DIR, ".app.failed")
            _rename_retry(Path(failed_source), failed_dir)
        if not Path(old_keep).exists():
            raise RuntimeError(f"旧版暂存目录不存在：{old_keep}")
        if APP_DIR.exists():
            raise RuntimeError(f"回滚目标仍被占用：{APP_DIR}")
        _rename_retry(Path(old_keep), APP_DIR)
        restored = _importable(APP_DIR)
        if restored != str(old_ver):
            raise RuntimeError(f"旧版恢复后版本异常：期望 {old_ver}，实际 {restored}")
    except Exception as e:
        kept = [str(p) for p in (failed_dir, Path(old_keep)) if p and p.exists()]
        if APP_DIR.exists():
            kept.append(str(APP_DIR))
        return False, f"回滚未确认成功：{e}。故障目录已保留：{', '.join(kept) or '请检查安装目录'}"

    # 只有旧 APP 已恢复且可导入，才允许清掉失败的新版本。
    if failed_dir and failed_dir.exists():
        try:
            shutil.rmtree(failed_dir)
        except Exception as e:
            return True, f"旧版已恢复，但失败目录未能清理：{failed_dir}（{e}）"
    return True, f"已确认回滚到 {old_ver}"


def _desktop_launcher():
    """重启桌面应用时优先走「论文小猪」专用启动程序 PaperPiggy.exe，旧安装回退 pythonw.exe。"""
    branded = BUNDLE_DIR / "python" / "PaperPiggy.exe"
    if branded.is_file():
        return str(branded)
    return _pyw()


def _relaunch():
    r"""换完代码后把应用重新拉起来（分发包里优先 PaperPiggy.exe，旧安装回退 pythonw.exe，无黑窗）。"""
    try:
        run = BUNDLE_DIR / "run_localkb.py"
        child = subprocess.Popen([_desktop_launcher(), str(run)], cwd=str(BUNDLE_DIR),
                                 creationflags=_NO_WINDOW, close_fds=True,
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)   # ★ 不闪黑窗
        _log("已拉起应用", {"pid": child.pid, "run": str(run)})
        return True
    except Exception as e:
        _log("自动重启失败", {"error": repr(e), "run": str(BUNDLE_DIR / "run_localkb.py")})
        return False


def apply(zip_path, pid=None, relaunch=True):
    r"""把新版 app\ 换上去。**只碰 app\**，数据一律不动。失败必回滚，且回滚是真的。

    流程：等主进程退出 → 解压新版到暂存区并验证能启动（不碰 live）→ 保留用户改过的代码
    → 两次改名交换 app\ → 落地再验一次 → 成功清理并重启 / 失败一次改名回滚。
    """
    zip_path = Path(zip_path)
    if not zip_path.exists():
        return {"ok": False, "error": f"更新包不存在：{zip_path}"}
    if not _wait_pid_exit(pid):
        return {"ok": False, "error": f"主进程（PID {pid}）60 秒内没退出，放弃更新（未做任何改动）"}

    old_ver = getattr(C, "APP_VERSION", "0")
    parent = BUNDLE_DIR
    if not _writable(parent):
        return {"ok": False, "error": f"安装目录不可写（{parent}），无法更新（未做任何改动）"}

    staging = _unique_sibling(parent, ".app.new")
    old_keep = _unique_sibling(parent, f".app.old-{old_ver}")

    # ① 解压新版到暂存区（全新目录）——失败/坏包都不碰 live app\
    try:
        with zipfile.ZipFile(zip_path) as z:
            bad = z.testzip()
            if bad:
                raise RuntimeError(f"更新包损坏（首个坏文件：{bad}）")
            _validate_zip_members(z)
            z.extractall(staging)
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False, "error": f"更新包解压失败，未改动应用：{e}"}

    # app 增量包不会更新同级 python/。新版若需要不同运行环境，必须在碰 live app 前挡住，
    # 否则会出现「代码更新成功、启动才发现缺依赖」的半升级状态。
    try:
        target_meta = json.loads((staging / "version.json").read_text(encoding="utf-8"))
        if not isinstance(target_meta, dict):
            raise RuntimeError("version.json 不是对象")
        expected_runtime = str(target_meta.get("runtime_fingerprint") or "").strip()
        if not expected_runtime:
            raise RuntimeError("更新包缺少运行时指纹")
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False, "error": f"更新包清单无效，已拒绝更新、未改动应用：{e}"}
    runtime_file = parent / "python" / ".paperpiggy-runtime.sha256"
    try:
        actual_runtime = runtime_file.read_text(encoding="utf-8").strip()
    except Exception:
        actual_runtime = ""
    if expected_runtime and expected_runtime != actual_runtime:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False,
                "error": "新版需要同步更新运行环境，应用内增量更新已安全停止、未改动应用。"
                         "请下载最新版完整安装器覆盖安装（你的数据和 Agent 资料库不会被删除）。"}

    try:
        target_meta = _read_app_manifest(staging, verify_hashes=True)
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False, "error": f"更新包文件清单无效，已拒绝更新、未改动应用：{e}"}

    # ② 在暂存区就把关：新版能不能 import 起来。**这一步在碰 live app\ 之前**，
    #    所以「新版需要装新依赖 / 代码有语法错」都会在这里被挡下、应用毫发无伤。
    try:
        new_ver, _ = _preflight_app(staging)
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False,
                "error": f"新版无法在本机启动（可能需要新依赖），已放弃、未改动应用。"
                         f"请到 GitHub 下载完整安装器升级。详情：{e}"}

    # ③ 用户改动：清单坏/缺时保全整个旧 app；新增、修改、删除都写入记录。
    try:
        report = local_modification_report()
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False,
                "error": f"检查旧 app 用户改动失败，已停止更新、旧 app 未移动：{e}"}
    kept_dir = None
    if (not report["manifest_ok"]
            or report["added"] or report["modified"] or report["deleted"]):
        try:
            kept_dir = _preserve_user_app(report, old_ver)
        except Exception as e:
            return {"ok": False,
                    "error": f"保全用户修改失败，已停止更新、旧 app 未移动：{e}"}

    # ④ 交换：两次改名（同卷、瞬间）。这是唯一真正动 live app\ 的窗口，只有毫秒级。
    try:
        _rename_retry(APP_DIR, old_keep)          # app\ → .app.old（旧版让位）
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False,
                "error": f"移走旧 app\\ 失败（可能有进程仍占用），已放弃、未改动应用：{e}"}
    try:
        _rename_retry(staging, APP_DIR)           # .app.new → app\（新版就位）
    except Exception as e:
        rolled_back, detail = _confirmed_rollback(old_keep, old_ver)
        if rolled_back:
            try:
                shutil.rmtree(staging)
            except Exception:
                pass
        return {"ok": False, "safe_to_relaunch": rolled_back,
                "rollback_failed": not rolled_back,
                "error": f"放置新版失败：{e}；{detail}"}

    # ⑤ 落地再验一次（暂存验过了，这是双保险，防跨目录后路径/权限异常）
    try:
        new_ver, _ = _preflight_app(APP_DIR)
    except Exception as e:
        rolled_back, detail = _confirmed_rollback(old_keep, old_ver, APP_DIR)
        return {"ok": False, "safe_to_relaunch": rolled_back,
                "rollback_failed": not rolled_back,
                "error": f"新版落地后预检失败：{e}；{detail}"}

    # ⑥ 成功：旧版可删（用户改过的代码已另存在「你改过的旧代码-<ver>\」），删更新包
    shutil.rmtree(old_keep, ignore_errors=True)
    zip_path.unlink(missing_ok=True)

    result = {"ok": True, "from": old_ver, "to": new_ver}
    if kept_dir:
        result["user_modified_kept"] = str(kept_dir)
    if relaunch:
        result["relaunched"] = _relaunch()
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--download", action="store_true")
    ap.add_argument("--apply", metavar="ZIP", nargs="?", const="")
    ap.add_argument("--pid", type=int, default=0, help="等这个进程退出后再替换 app\\")
    ap.add_argument("--no-relaunch", action="store_true", help="换完不自动重启应用（测试用）")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if a.check:
        print(json.dumps(check(), ensure_ascii=False, indent=2))
    elif a.download:
        print(json.dumps(download(), ensure_ascii=False, indent=2))
    elif a.apply is not None:
        z = a.apply
        if not z:                                        # 没给路径就找 update/ 里最新的
            cands = sorted(UPDATE_DIR.glob("app-*.zip"), key=lambda p: p.stat().st_mtime)
            if not cands:
                result = {"ok": False, "error": "update/ 里没有待应用的包"}
            else:
                z = cands[-1]
                result = None
        else:
            result = None

        if result is None:
            _log("开始应用更新", {"zip": str(z), "wait_pid": a.pid})
            try:
                result = apply(z, a.pid, relaunch=not a.no_relaunch)
            except Exception as e:
                result = {"ok": False, "error": f"更新器异常：{e}", "traceback": traceback.format_exc()[-4000:]}

        if not result.get("ok"):
            # apply 的所有正常失败路径都承诺未改动或已回滚；主应用已经退出，必须把旧版重新拉起。
            if not a.no_relaunch and result.get("safe_to_relaunch", True):
                result["old_relaunched"] = _relaunch()
            _log("应用更新失败", result)
            if result.get("rollback_failed"):
                restart = "回滚状态未确认，已保留故障目录；请不要反复启动，按上方路径检查或覆盖安装。"
            else:
                restart = ("旧版已重新打开。" if result.get("old_relaunched")
                           else "旧版自动重启失败，请手动重新打开 PaperPiggy。")
            _notify("PaperPiggy 升级失败",
                    f"{result.get('error') or '未知错误'}\n\n{restart}\n\n诊断日志：{UPDATE_LOG}")
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 1

        _log("应用更新完成", result)
        if not a.no_relaunch and not result.get("relaunched"):
            _notify("PaperPiggy 已升级，但未能自动重启",
                    f"新版已经安装完成，请手动重新打开 PaperPiggy。\n\n诊断日志：{UPDATE_LOG}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
