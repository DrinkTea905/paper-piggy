# -*- coding: utf-8 -*-
"""
本地知识库 web 服务（检索 + RAG对话 + 三档索引，一个进程全包）。
数据源：直接读 zotero.sqlite（绕过 Better BibTeX）。
两种用法：① 内置 chat（用户自备 LLM key）② 检索 API（任何 agent 调 /search，不需 key）。
错误日志：后端异常 + 前端上报都写 logs/errors.log，GET /errors 可导出（方便反馈问题）。
"""
import sys, os, json, time, threading, subprocess, traceback, re, atexit, inspect, struct, tempfile, ipaddress
from pathlib import Path
from urllib.parse import urlsplit
sys.path.insert(0, str(Path(__file__).parent))
import config as C
import document_formats as DF
import task_log as TL          # 结构化运行日志：检索/核验的耗时与模型调用统计
import retriever as R
import llm as L
import wiki_store as W
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import Optional, List, Union, Dict, Any
import html as html_mod
import uvicorn

app = FastAPI(title="本地知识库")


# ── 结构化运行日志（HTTP 侧）─────────────────────────────────────────────
# 为什么必须记在这一侧：嵌入与重排**在本进程执行**，而 MCP 进程只是通过 HTTP 转发。
# task_log 的模型调用计数器是进程内全局变量，只在 MCP 侧记的话，model_calls 恒为 0
# （实测踩过）。这里对检索与核验端点统一包一层，耗时、成败与模型调用数一并落盘。
# 只覆盖这两类读路径：写操作与静态资源不记，避免日志被噪声淹没。
@app.middleware("http")
async def _task_log_mw(request: Request, call_next):
    path = request.url.path
    if not (path.startswith("/search") or path.startswith("/research/")):
        return await call_next(request)
    with TL.step("http", path) as _s:
        resp = await call_next(request)
        _s.note(status=resp.status_code)
    return resp


def _is_loopback_hostname(hostname: str) -> bool:
    h = (hostname or "").strip().lower()
    if h in ("localhost", "testserver"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _is_allowed_local_host(host_hdr: str) -> bool:
    raw = (host_hdr or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False
    try:
        parsed = urlsplit(f"http://{raw}")
        _ = parsed.port
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path or parsed.query or parsed.fragment:
        return False
    return _is_loopback_hostname(parsed.hostname or "")


def _is_allowed_local_origin(origin_hdr: str, request: Request) -> bool:
    raw = (origin_hdr or "").strip()
    if not raw or raw.lower() == "null":
        return False
    if raw.rstrip("/") == str(request.base_url).rstrip("/"):
        return True
    try:
        parsed = urlsplit(raw)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    return _is_loopback_hostname(parsed.hostname or "")


_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@app.middleware("http")
async def _local_security_mw(request: Request, call_next):
    """全局本地安全护栏：拦截非本机 Host（防 DNS 重绑定）及跨站写操作请求。"""
    host_raw = request.headers.get("host")
    if host_raw is not None and not _is_allowed_local_host(host_raw):
        return JSONResponse(
            {"ok": False, "detail": "拒绝非本机 Host 请求（防 DNS 重绑定保护）。"},
            status_code=403,
        )
    if request.method.upper() in _MUTATING_METHODS:
        sec_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        origin = request.headers.get("origin")
        if sec_site == "cross-site" or (
            origin is not None and not _is_allowed_local_origin(origin, request)
        ):
            return JSONResponse(
                {"ok": False, "detail": "拒绝跨站写操作请求，请仅在 PaperPiggy 本地界面或受信任客户端内操作。"},
                status_code=403,
            )
    return await call_next(request)
#  proc/cancelled：整库深索(scope=all)跑在 subprocess 里，此前不留句柄 → 一旦开始无法停，
#  可能空跑数小时并烧掉 API 额度。存下 Popen 供 POST /build/cancel 终止。
class _BuildState(dict):
    """维护写管线与独立备份共用数据家的进程锁，进程退出自动释放。"""
    def __init__(self, *args, **kwargs):
        self._data_guard = None
        super().__init__(*args, **kwargs)

    def __setitem__(self, key, value):
        if key == "running":
            if value and self._data_guard is None:
                from backup_jobs import paperpiggy_maintenance_lock, BackupBusy
                guard = paperpiggy_maintenance_lock(C.DATA)
                try:
                    guard.__enter__()
                except BackupBusy as exc:
                    raise BackupBusy("独立后台备份正在读取小猪资料，请完成后再维护索引。") from exc
                self._data_guard = guard
            elif not value and self._data_guard is not None:
                guard, self._data_guard = self._data_guard, None
                guard.__exit__(None, None, None)
        super().__setitem__(key, value)

    def update(self, *args, **kwargs):
        for key, value in dict(*args, **kwargs).items():
            self[key] = value


BUILD = _BuildState({"running": False, "stage": None, "log": [], "started": None, "rc": None,
         "proc": None, "job": None, "cancelled": False,
         "bulk": False})   # BF35：当前 deep 构建是否整库深索(scope=all)，队列批次为 False
# B1：build 守卫锁——把「判 running + 置 True」做成原子并在调用线程内同步置位，
# 杜绝多路触发并发起两个 build_all 子进程写坏同一 LanceDB/bm25/papers.jsonl。
_BUILD_LOCK = threading.Lock()
# 连续 add_statute 遇构建锁忙碌时排队，避免静默丢失轻量刷新与条文索引
_STATUTE_REFRESH_PENDING = False
_STATUTE_PENDING_KEYS = []
# deep_agent 新增切块后去重合并的后台 BM25 刷新状态（受 _BUILD_LOCK 保护，不与其它建库撞锁）
_BM25_REFRESH_LOCK = threading.Lock()
_BM25_REFRESH_PENDING = False
_BM25_REFRESH_RUNNING = False
_BM25_REFRESH_TIMER = None
_BM25_DEBOUNCE_DONE = 0.5
_BM25_DEBOUNCE_MORE = 60.0


def _backup_running():
    """BACKUP 在模块后部定义；通过 globals 安全查询，统一阻止维护任务互踩。"""
    if (globals().get("BACKUP") or {}).get("running"):
        return True
    from backup_jobs import JobStore
    try:
        current = JobStore(C.DATA / "backup_jobs")
        return any(current.status(job["job_id"]).get("running")
                   for job in current.list() if job["kind"] == "paperpiggy"
                   and job.get("machine_id") == current.machine_id)
    except Exception:
        return True  # 归属或状态损坏时不在未知资料上启动维护。


def _maintenance_busy_detail_locked():
    """调用方必须持有 _BUILD_LOCK；返回可直接展示给用户的忙碌原因。"""
    if BUILD["running"]:
        stage = BUILD.get("stage") or ""
        messages = {
            "deep_agent": "Agent 正在运行深索任务。请等本批查询与索引写入结束后再更新知识库。",
            "agent_summary_repair": "Agent 正在修复并写入检索摘要。请等任务结束后再更新知识库。",
            "deep": "正在进行全文深索。请等深索结束后再更新知识库。",
            "deep_prepare": "正在准备全文深索数据。请等任务结束后再更新知识库。",
            "deep_embed": "正在写入全文与摘要索引。请等任务结束后再更新知识库。",
            "bm25_refresh": "正在后台刷新词法检索索引（BM25）。请等刷新结束后再更新知识库。",
            "sac_backfill": "正在生成并写入检索摘要。请等任务结束后再更新知识库。",
            "all": "知识库正在更新题录与检索索引。请等本次更新结束后再试。",
            "folder": "知识库正在导入全文并更新索引。请等本次更新结束后再试。",
            "light": "知识库正在更新轻量索引。请等本次更新结束后再试。",
            "semantic": "知识库正在更新语义索引。请等本次更新结束后再试。",
            "topics": "正在整理主题与分类。请等任务结束后再更新知识库。",
            "reset": "正在清空并重建索引。请等任务结束后再试。",
            "backend_switch": "正在切换检索后端并维护索引。请等任务结束后再试。",
            "settings_reset": "正在重置设置并维护索引。请等任务结束后再试。",
            "optimize_vectors": "正在压缩并优化向量库索引。请等优化结束后再更新知识库。",
        }
        return {
            "busy": True,
            "reason": "maintenance_task",
            "stage": stage,
            "msg": messages.get(
                stage,
                "已有建库、深索或索引维护任务在运行，请等它结束后再试。",
            ),
        }
    heal_backup = globals().get("_heal_stale_backup_locked")
    if heal_backup:
        heal_backup()
    if _backup_running():
        backup = globals().get("BACKUP") or {}
        kind = backup.get("kind") or ""
        stage = backup.get("stage") or ""
        if kind == "auto":
            msg = "自动备份正在后台运行。可等它完成，或到「设置 → 数据与维护 → 备份与恢复」停止后再更新知识库。"
        elif kind == "restore":
            msg = "正在恢复数据；恢复不能中途停止，请等它完成后再更新知识库。"
        else:
            msg = f"{stage or '备份'}正在运行，请等它完成后再更新知识库。"
        return {
            "busy": True,
            "reason": "backup",
            "stage": kind or "backup",
            "msg": msg,
        }
    from backup_jobs import paperpiggy_maintenance_lock, BackupBusy
    try:
        with paperpiggy_maintenance_lock(C.DATA):
            pass
    except BackupBusy:
        return {"busy": True, "reason": "backup", "stage": "snapshot",
                "msg": "独立后台备份正在读取小猪资料，请完成后再维护索引。"}
    return None


def _maintenance_busy_locked():
    """兼容只需要提示文字的旧调用方。调用方必须持有 _BUILD_LOCK。"""
    detail = _maintenance_busy_detail_locked()
    return detail["msg"] if detail else None


class _WindowsJob:
    """把一个 build 子进程及其后代绑进可终止的 Windows Job Object。

    Job 句柄始终指向原对象，不依赖可能被系统复用的 PID。server 被正常或强制终止时，
    句柄都会由系统关闭；KILL_ON_JOB_CLOSE 随即清理仍存活的 build_all 子进程树。
    """
    _KILL_ON_CLOSE = 0x00002000
    _EXTENDED_LIMIT_INFO = 9

    def __init__(self):
        if sys.platform != "win32":
            raise RuntimeError("Windows Job Object 只能在 Windows 使用")
        import ctypes
        from ctypes import wintypes

        class _BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = self._KILL_ON_CLOSE
        if not kernel32.SetInformationJobObject(
                handle, self._EXTENDED_LIMIT_INFO, ctypes.byref(info), ctypes.sizeof(info)):
            err = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise ctypes.WinError(err)
        self._ctypes = ctypes
        self._wintypes = wintypes
        self._kernel32 = kernel32
        self._handle = handle
        self._lock = threading.Lock()

    def assign(self, proc):
        with self._lock:
            if not self._handle:
                raise RuntimeError("Job Object 已关闭")
            ph = self._wintypes.HANDLE(int(proc._handle))
            if not self._kernel32.AssignProcessToJobObject(self._handle, ph):
                raise self._ctypes.WinError(self._ctypes.get_last_error())

    def terminate(self, exit_code=1):
        with self._lock:
            if not self._handle:
                return
            if not self._kernel32.TerminateJobObject(self._handle, int(exit_code)):
                raise self._ctypes.WinError(self._ctypes.get_last_error())

    def close(self):
        with self._lock:
            handle, self._handle = self._handle, None
            if handle:
                self._kernel32.CloseHandle(handle)


_ACTIVE_BUILD_JOBS = set()
_ACTIVE_BUILD_JOBS_LOCK = threading.Lock()


def _new_build_job():
    if sys.platform != "win32":
        return None
    job = _WindowsJob()
    with _ACTIVE_BUILD_JOBS_LOCK:
        _ACTIVE_BUILD_JOBS.add(job)
    return job


def _close_build_job(job):
    if job is None:
        return
    with _ACTIVE_BUILD_JOBS_LOCK:
        _ACTIVE_BUILD_JOBS.discard(job)
    job.close()


def _close_all_build_jobs():
    with _ACTIVE_BUILD_JOBS_LOCK:
        jobs = list(_ACTIVE_BUILD_JOBS)
        _ACTIVE_BUILD_JOBS.clear()
    for job in jobs:
        try:
            job.close()  # KILL_ON_JOB_CLOSE：server 退出时不遗留 build 子孙进程
        except Exception:
            pass


atexit.register(_close_all_build_jobs)
# 补生成摘要（SAC backfill）后台任务状态：给「已深索但缺检索摘要」的篇补摘要 + 重嵌入。
# running 期间禁止重复触发；phase=生成中/重嵌入中；前端经 /index/status 的 sac_backfill 读它。
BACKFILL = {"running": False, "phase": "", "done": 0, "total": 0, "fail": 0, "msg": "", "at": 0.0}
_BACKFILL_LOCK = threading.Lock()

@app.middleware("http")
async def _no_cache(request, call_next):
    """前端频繁迭代阶段禁用浏览器缓存，避免 HTML/JS 版本不匹配。"""
    resp = await call_next(request)
    p = request.url.path
    if p == "/" or p.startswith("/static"):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        # 任务六：给文本类响应补 charset=utf-8，避免 WebView2 按系统 GBK 解码整页出现乱码
        # （StaticFiles 在 Windows 上常返回不带 charset 的 text/html、text/css）。
        ct = resp.headers.get("content-type", "")
        if ct and "charset" not in ct.lower() and (
                ct.startswith("text/") or "javascript" in ct or "json" in ct):
            resp.headers["content-type"] = ct + "; charset=utf-8"
    return resp
ERRLOG = C.LOGS / "errors.log"

def _last4(s):
    """K3：返回 key 的末4位（用于掩码显示「已填」状态）；不足4位或空则返回 ""。绝不回完整明文。"""
    s = (s or "").strip()
    return s[-4:] if len(s) >= 4 else ""

# ── 错误日志 ──────────────────────────────────────────────
def log_error(where, err, tb=""):
    try:
        ERRLOG.parent.mkdir(parents=True, exist_ok=True)
        with open(ERRLOG, "a", encoding="utf-8") as f:
            f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} · {where} =====\n{err}\n")
            if tb:
                f.write(tb + "\n")
    except Exception:
        pass

@app.exception_handler(Exception)
async def _all_exc(request: Request, exc: Exception):
    log_error(f"{request.method} {request.url.path}", repr(exc), traceback.format_exc())
    return JSONResponse({"error": "服务器内部错误（已记入错误日志，可在设置里导出）", "detail": str(exc)}, status_code=500)

class LogQ(BaseModel):
    level: str = "error"
    msg: str = ""
    ctx: str = ""

@app.post("/log")
def client_log(q: LogQ):
    log_error(f"前端[{q.level}] {q.ctx}", q.msg)
    return {"ok": True}

@app.get("/errors")
def get_errors(n: int = 200):
    if not ERRLOG.exists():
        return {"errors": "（暂无错误记录）", "lines": 0}
    lines = ERRLOG.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"errors": "\n".join(lines[-n:]), "lines": len(lines)}

@app.post("/errors/clear")
def clear_errors():
    try:
        if ERRLOG.exists():
            ERRLOG.unlink()
    except Exception:
        pass
    return {"ok": True}

# ── 自动更新：源变化（Zotero 新条目/文件夹新全文文件）时后台【按天+指定时刻】增量更新 ──
AUTO = {"sig": None, "last": 0, "last_check": 0.0, "last_build": 0.0, "last_result": ""}
_AUTO_STATE_FILE = C.STATE / "auto_update_state.json"

def _auto_days(conf):
    """按天间隔，clamp 到 1..30。"""
    try:
        return min(30, max(1, int(conf.get("interval_days", 1))))
    except Exception:
        return 1

def _parse_hhmm(s):
    try:
        h, m = str(s).split(":")
        h = min(23, max(0, int(h))); m = min(59, max(0, int(m)))
        return h, m
    except Exception:
        return 7, 0

def _auto_next_after(last_ts, interval_days, at_time):
    """下次应跑的 epoch 秒：从 last_ts 那天起隔 interval_days 天、当天 at_time 时刻；
       从没跑过(last_ts<=0)则取今天 at_time。"""
    import datetime as _dt
    h, m = _parse_hhmm(at_time)
    try:
        if last_ts and last_ts > 0:
            base = _dt.datetime.fromtimestamp(last_ts).date() + _dt.timedelta(days=max(1, int(interval_days)))
        else:
            base = _dt.date.today()
        return _dt.datetime.combine(base, _dt.time(h, m)).timestamp()
    except Exception:
        return 0.0

def _auto_state_load():
    try:
        if _AUTO_STATE_FILE.exists():
            d = json.loads(_AUTO_STATE_FILE.read_text(encoding="utf-8"))
            return float(d.get("last_check", 0) or 0), float(d.get("last_build", 0) or 0)
    except Exception:
        pass
    return 0.0, 0.0

def _auto_state_save():
    try:
        _atomic_json_write(_AUTO_STATE_FILE, {
            "last_check": AUTO.get("last_check", 0), "last_build": AUTO.get("last_build", 0),
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception as e:
        log_error("auto state save", repr(e))
def _source_signature():
    """返回当前数据源的"内容指纹"，变化即代表有新增/改动。"""
    try:
        import settings as S
        statute_sig = "statutes:0:0"
        try:
            import statute_store as SS
            statutes = SS.load_metadata()
            mt = max(((C.STATUTES_DIR / x["key"] / "metadata.json").stat().st_mtime
                      for x in statutes), default=0)
            statute_sig = f"statutes:{len(statutes)}:{int(mt)}"
        except Exception:
            pass
        if S.source() == "folder":
            import folder_source as FS
            files = FS.scan(S.folder_dir())
            mt = max((Path(p).stat().st_mtime for p in files), default=0)
            return f"folder:{len(files)}:{int(mt)}:{statute_sig}"
        import zotero_source as Z
        dd = Z.detect_data_dir()
        sq = (Path(dd) / "zotero.sqlite") if dd else None
        if not (sq and sq.exists()):
            return f"zotero:none:{statute_sig}"
        # R7：WAL 模式下新增条目常只落 -wal、主库 mtime 暂不动 → 自动更新检测不到。
        # 把 zotero.sqlite-wal 的 mtime/size 一并纳入指纹，新增即可被捕获。
        sig = f"zotero:{int(sq.stat().st_mtime)}"
        wal = sq.with_name("zotero.sqlite-wal")
        if wal.exists():
            try:
                ws = wal.stat()
                sig += f":wal{int(ws.st_mtime)}:{ws.st_size}"
            except Exception:
                pass
        return f"{sig}:{statute_sig}"
    except Exception:
        return None

# ── EN-W1：wiki lint 挂上自动更新定时器——gist 点名 drift（wiki 与文献库渐行渐远）是头号
#    失败模式，体检必须自动跑，不能指望用户想起来点按钮。lint 纯读、零 LLM、毫秒级，
#    顺搭在自动更新循环里即可，不必单开线程。
_WIKI_LINT_TTL = 24 * 3600      # 距上次体检超过 24h（或从没体检过）才重跑

def _wiki_lint_refresh():
    """距 data/state/wiki_lint.json 的 checked_at 超过 24h（或文件不存在/损坏）→ 重跑 W.lint()，
       把 {"issues":总数, "by_type":{...}, "checked_at":now} 原子写回。/stats 读它（契约3）。
       wiki 尚无任何页（index.json 由首次写页产生）时优雅跳过——别为了体检去初始化空库。"""
    f = C.STATE / "wiki_lint.json"
    try:
        if f.exists():
            d = json.loads(f.read_text(encoding="utf-8"))
            ts = time.mktime(time.strptime(d.get("checked_at", ""), "%Y-%m-%d %H:%M:%S"))
            if time.time() - ts < _WIKI_LINT_TTL:
                return
    except Exception:
        pass                                # 文件损坏/时间戳不合法 → 视为过期，重算一份盖掉
    if not C.WIKI_INDEX.exists():
        return                              # wiki 目录为空/未初始化：跳过
    res = W.lint()
    _atomic_json_write(f, {
        "issues": int(res.get("n_issues", 0)),
        "by_type": {k: len(v) for k, v in (res.get("issues") or {}).items()},
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")})

def _auto_update_loop():
    import settings as S
    time.sleep(20)                         # 等首次加载完
    AUTO["sig"] = _source_signature()      # 建基线：启动时不误触发
    lc, lb = _auto_state_load()            # 跨重启：上次检查/构建时间（catch-up 命脉）
    AUTO["last_check"] = lc; AUTO["last_build"] = lb
    # 关了「补跑」而当前已到点(关机期间错过)：把 last_check 提到现在，跳过错过的档、等下一个 at_time。
    try:
        conf0 = S.load().get("auto_update", {}) or {}
        if not conf0.get("catch_up_on_launch", True):
            if time.time() >= _auto_next_after(AUTO["last_check"], _auto_days(conf0),
                                               conf0.get("at_time", "07:00")):
                AUTO["last_check"] = time.time(); _auto_state_save()
    except Exception as e:
        log_error("auto catch-up init", repr(e))
    while True:
        try:
            conf = S.load().get("auto_update", {}) or {}
            days = _auto_days(conf)
            at = conf.get("at_time", S.DEFAULT["auto_update"]["at_time"])
            time.sleep(60)
            # EN-W1：每轮顺带保鲜 wiki 体检（刻意放在 enabled 判断之前——体检零成本，
            # 不该随「自动更新」开关一起被关掉）；异常只记日志，绝不阻断自动更新主流程。
            try:
                _wiki_lint_refresh()
            except Exception as e:
                log_error("wiki lint refresh", repr(e))
            # 自动备份：同样刻意放在「自动更新 enabled」判断之前 —— 备份有自己的开关
            # （settings.backup.auto），不该被「自动更新知识库」这个无关的开关一起关掉。
            try:
                _auto_backup_tick()
            except Exception as e:
                log_error("auto backup", repr(e))
            if not conf.get("enabled", True):
                continue
            # 按天+时刻调度：未到下次计划时刻就跳过（catch-up 靠持久化的 last_check 自然生效）。
            if time.time() < _auto_next_after(AUTO["last_check"], days, at):
                continue
            AUTO["last_check"] = time.time(); _auto_state_save()
            sig = _source_signature()
            if sig and sig != AUTO["sig"] and not BUILD["running"]:
                stage = "folder" if S.source() == "folder" else "all"   # 只轻量层+语义，深索永远手动
                # A4：只有 build 真正成功(rc==0)才推进 sig，失败留待下轮重试（与 A3 returncode 贯通）。
                def _auto_done(rc, _sig=sig):
                    # append 到尾部（与其余日志一致；insert(0) 会插在窗口外、且下次构建即被重置，用户永远看不到）；
                    # 另存 AUTO["last_result"] 供 /index/status 直接返回，前端可展示上次自动更新结果。
                    if rc == 0:
                        AUTO["sig"] = _sig
                        AUTO["last_build"] = time.time(); _auto_state_save()
                        AUTO["last_result"] = "检测到新增文献，已自动增量更新。"
                        BUILD["log"].append("[auto] 检测到新增文献，已自动增量更新。")
                    else:
                        AUTO["last_result"] = f"自动增量更新未成功(rc={rc})，下轮将重试。"
                        BUILD["log"].append(f"[auto] 自动增量更新未成功(rc={rc})，下轮将重试。")
                    try:
                        _drain_deep_queue()   # 沿用旧默认行为：build 后推进自动深索队列
                    except Exception as e:
                        log_error("auto build drain", repr(e))
                _run_build(stage, on_done=_auto_done)
        except Exception as e:
            log_error("auto_update loop", repr(e))
            time.sleep(60)


def _retrieval_idle_loop():
    """按用户设置释放检索组件；R 内部的活动计数保证不会打断正在进行的 Agent/界面检索。"""
    import settings as S
    while True:
        time.sleep(5)
        try:
            mins = int(S.retrieval_conf().get("idle_unload_min", 10))
            if mins > 0:
                R.release_retrieval_if_idle(mins * 60)
        except Exception as e:
            log_error("retrieval idle unload", repr(e))
            time.sleep(10)


class AutoUpdateQ(BaseModel):
    enabled: Optional[bool] = None
    interval_days: Optional[int] = None
    at_time: Optional[str] = None
    catch_up_on_launch: Optional[bool] = None
    delete_sync: Optional[bool] = None       # C3：folder 模式是否同步删除（默认关）
    confirm_delete_sync: bool = False        # 首次从关→开必须由调用方显式确认，不能只靠前端弹窗
    interval_min: Optional[int] = None       # 兼容旧前端字段（不再用于调度）

def _auto_update_view():
    """自动更新配置的对外视图（兜底统一走 settings.DEFAULT）。"""
    import settings as S
    c = S.load().get("auto_update", {}) or {}
    D = S.DEFAULT["auto_update"]
    return {"enabled": bool(c.get("enabled", True)),
            "interval_days": min(30, max(1, int(c.get("interval_days", D["interval_days"])))),
            "at_time": str(c.get("at_time", D["at_time"])),
            "catch_up_on_launch": bool(c.get("catch_up_on_launch", D["catch_up_on_launch"])),
            "delete_sync": bool(c.get("delete_sync", D.get("delete_sync", False))),
            "interval_min": int(c.get("interval_min", D["interval_min"])),
            "source": S.source(),
            "last_build": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(AUTO["last_build"])) if AUTO.get("last_build") else ""}

@app.get("/setup/auto_update")
def get_auto_update():
    return _auto_update_view()

@app.post("/setup/auto_update")
def set_auto_update(q: AutoUpdateQ):
    import settings as S
    patch = {}
    if q.enabled is not None: patch["enabled"] = bool(q.enabled)
    if q.interval_days is not None: patch["interval_days"] = min(30, max(1, int(q.interval_days)))
    if q.at_time is not None:
        h, m = _parse_hhmm(q.at_time)
        patch["at_time"] = f"{h:02d}:{m:02d}"
    if q.catch_up_on_launch is not None: patch["catch_up_on_launch"] = bool(q.catch_up_on_launch)
    if q.delete_sync is not None:
        current = bool((S.load().get("auto_update") or {}).get("delete_sync", False))
        if q.delete_sync and not current and not q.confirm_delete_sync:
            raise HTTPException(status_code=400, detail="开启删除同步需要明确确认")
        patch["delete_sync"] = bool(q.delete_sync)
    if q.interval_min is not None: patch["interval_min"] = max(5, int(q.interval_min))
    S.save({"auto_update": patch})
    return {"ok": True, **_auto_update_view()}


class RetrievalMemoryQ(BaseModel):
    idle_unload_min: int


def _retrieval_memory_view():
    import settings as S
    mins = int(S.retrieval_conf().get("idle_unload_min", 10))
    st = R.retrieval_status()
    remaining = None
    if mins > 0 and st["loaded"] and not st["loading"]:
        remaining = max(0, mins * 60 - int(st["idle_s"]))
    return {"idle_unload_min": mins, "remaining_s": remaining, **st}


@app.get("/setup/retrieval_memory")
def get_retrieval_memory():
    return _retrieval_memory_view()


@app.post("/setup/retrieval_memory")
def set_retrieval_memory(q: RetrievalMemoryQ):
    import settings as S
    mins = int(q.idle_unload_min)
    if mins != 0 and not 1 <= mins <= 1440:
        raise HTTPException(status_code=400, detail="空闲释放时间请设为 1–1440 分钟；0 表示不自动释放")
    S.save({"retrieval": {"idle_unload_min": mins}})
    if mins > 0:
        R.release_retrieval_if_idle(mins * 60)
    return {"ok": True, **_retrieval_memory_view()}


@app.post("/setup/retrieval_memory/release")
def release_retrieval_memory():
    """手动释放检索模型和倒排索引；有查询时由 retriever 原子拒绝，不中断任何查询。"""
    st = R.retrieval_status()
    if st["loading"]:
        return {
            "ok": False,
            "busy": True,
            "reason": "loading",
            "msg": "检索组件正在加载，暂不能释放。请稍后再试。",
            **st,
        }
    if st["active"] > 0:
        active = int(st["active"])
        return {
            "ok": False,
            "busy": True,
            "reason": "active_retrievals",
            "msg": f"当前有 {active} 个检索请求正在进行（可能来自界面或 Agent），本次没有释放。",
            **st,
        }
    if not st["loaded"]:
        return {
            "ok": True,
            "released": False,
            "already_released": True,
            "msg": "检索内存当前未加载，无需重复释放。",
            **_retrieval_memory_view(),
        }
    if R.release_retrieval_if_idle(0, force=True):
        return {
            "ok": True,
            "released": True,
            "msg": "已释放检索内存；文献和索引没有被删除，下次检索时会自动重新加载。",
            **_retrieval_memory_view(),
        }
    # 状态读取与真正释放之间可能刚好开始了一次查询；重新读取并说明真实原因。
    st = R.retrieval_status()
    active = int(st["active"])
    return {
        "ok": False,
        "busy": True,
        "reason": "active_retrievals" if active else "state_changed",
        "msg": (
            f"当前有 {active} 个检索请求正在进行（可能来自界面或 Agent），本次没有释放。"
            if active
            else "检索状态刚刚发生变化，本次没有释放。请稍后再试。"
        ),
        **st,
    }

class PurgeDeletedQ(BaseModel):
    preview: bool = False
    confirm: bool = False


@app.post("/setup/purge_deleted")
def purge_deleted(q: PurgeDeletedQ = None):
    """删除同步：把「源里已删、库里还留着」的文献清出索引。
       folder 模式——删除同步在 stage=folder 增量构建里已内建，这里直接触发一次增量。
       zotero 模式——算差集手动清理（带安全阈值：读不到活库/一次要删过半则中止，防误抹整库）。"""
    import settings as S
    q = q or PurgeDeletedQ()
    src = S.source()
    if src == "folder":
        if not q.confirm:
            return {"ok": False, "need_confirm": True, "mode": "folder", "would_remove": None,
                    "msg": "将扫描受管文件夹，并从索引清理源文件已不存在的条目。确认后才会执行。"}
        ok = _run_build("folder")
        return {"ok": ok, "mode": "folder",
                "msg": "已触发文件夹增量更新——删除的全文文件会在本次更新中自动清出。" if ok else "有任务在跑，稍后再试。"}
    # zotero 模式
    try:
        import zotero_source as Z
        live = {p.get("key") for p in Z.load_papers() if p.get("key")}
    except Exception as e:
        return JSONResponse({"ok": False, "msg": f"读取 Zotero 失败，已中止：{e}"}, status_code=400)
    if not live:
        return JSONResponse({"ok": False, "msg": "未从 Zotero 读到任何文献，已中止（避免误删整库）。"}, status_code=400)
    indexed = set(_load_papers().keys())
    gone = [k for k in indexed if k not in live]
    if not gone:
        return {"ok": True, "mode": "zotero", "removed": 0, "would_remove": 0,
                "msg": "没有需要清理的已删除文献。"}
    # 两条安全阈值独立生效：超过 20 篇，或超过现有库一半，任一命中都拒绝自动清理。
    if len(gone) > 20 or len(gone) > len(indexed) // 2:
        return JSONResponse({"ok": False, "removed": 0,
            "would_remove": len(gone),
            "msg": f"检测到 {len(gone)} 篇需清理（超过 20 篇或库的一半），已中止以防误删。请确认 Zotero 库完整后重试。"},
            status_code=400)
    if q.preview or not q.confirm:
        return {"ok": False, "need_confirm": True, "mode": "zotero",
                "would_remove": len(gone), "count": len(gone),
                "msg": f"将从索引清理 {len(gone)} 篇 Zotero 中已删除的文献。确认后才会执行。"}
    if BUILD["running"] or _backup_running():
        return JSONResponse({"ok": False, "msg": "有构建任务在跑，稍后再清理。"}, status_code=400)
    try:
        import folder_ingest as FI
        FI._purge_db_rows(gone)
        FI._purge_key_artifacts(gone)
    except Exception as e:
        log_error("purge_deleted zotero", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "msg": f"清理失败：{e}"}, status_code=400)
    try:
        R.STATE["ready"] = False; R.load_all()
    except Exception as e:
        log_error("purge_deleted reload", repr(e))
    return {"ok": True, "mode": "zotero", "removed": len(gone),
            "msg": f"已清理 {len(gone)} 篇 Zotero 中已删除的文献。建议随后点一次「手动更新知识库」刷新题录层。"}

# ── 启动加载 ──────────────────────────────────────────────
_LOADING = True   # 冷启动读取库目录与轻量句柄期间为 True；/health 暴露给前端显示启动遮罩，完成后置 False。
def _relocate_folder_paths():
    """folder 模式：题录里的绝对路径失效时，按 stable_key 重新映射到当前受管目录。

    为什么必须有：papers.jsonl 存的是**建库那台机器上的绝对路径**，而 open_source
    直接拿 fulltext_path 去 os.startfile，路径不在就回「未找到主全文附件」。
    于是交付包换个位置解压、或顶层目录被改个名，164 篇原文就一篇都打不开——
    2026-08-28 实测踩到：包名改了之后全部失效，重启也不会自愈，因为只有重建题录
    才会重写这些字段，而拿到包的人根本不会去重建。

    stable_key = 'f_' + sha1(相对受管目录的路径)[:10]，只要文件没被改名，
    扫一遍当前目录就能把 key 映射回新的绝对路径，无需重建索引、不碰向量库。

    只在**多数条目都失效**时才动手（阈值 30%）：个别文件被用户删掉是正常状态，
    不该因此触发全量重写。
    """
    try:
        import folder_source as FS
        import settings as S
        folder = S.folder_dir()
        if not folder or not Path(folder).is_dir():
            return
        pj = C.PAPERS_JSONL
        if not pj.exists():
            return
        rows = [json.loads(l) for l in pj.read_text(encoding="utf-8").splitlines() if l.strip()]
        withft = [r for r in rows if (r.get("fulltext_path") or "").strip()]
        if not withft:
            return
        missing = [r for r in withft if not Path(r["fulltext_path"]).exists()]
        if len(missing) < max(1, int(len(withft) * 0.3)):
            return

        by_key = {}
        for f in FS.scan(folder):
            by_key[FS.stable_key(folder, Path(f))] = str(Path(f))
        fixed = 0
        for r in rows:
            np = by_key.get(r.get("key"))
            if not np:
                continue
            old = r.get("fulltext_path") or ""
            if old and Path(old).exists():
                continue
            if old:
                r["fulltext_path"] = np
            if r.get("pdf_path"):
                r["pdf_path"] = np
            atts = r.get("fulltext_attachments")
            if isinstance(atts, list):
                for a in atts:
                    if isinstance(a, dict) and a.get("path") and not Path(a["path"]).exists():
                        a["path"] = np
            fixed += 1
        if not fixed:
            return
        import atomic_io as AIO
        AIO.atomic_write_text(pj, "".join(json.dumps(r, ensure_ascii=False) + chr(10) for r in rows))
        print(f"[relocate] 受管目录变了：已把 {fixed} 条题录的全文路径重新指向 {folder}", flush=True)
    except Exception as e:
        log_error("relocate folder paths", repr(e))


@app.on_event("startup")
@app.on_event("startup")
def _startup():
    try:
        # 建 wiki 目录 + 把 WIKI.md 升到当前 schema 版本。它会被 MCP 整篇下发给 agent，
        # 过期的话 agent 就照着旧规约干活（不知道 entity 页、不知道该 mark_stale 而非覆盖）。
        W.ensure_scaffold()
    except Exception as e:
        log_error("startup ensure_scaffold", repr(e))
    try:
        # BF34：深索标记文件（追加写）在重试/并发下会积累重复行，计数与判断随之虚高——启动自愈去重
        _dedup_deep_marks()
    except Exception as e:
        log_error("startup dedup deep marks", repr(e))
    try:
        # 旧版把附件缺失、坏 PDF、真扫描件混在 deep_no_text.txt。启动即迁移，
        # 用户不必先手动跑一次深索，浏览页也能看到真实原因。
        import deep_extract_status as DES
        DES.reconcile_legacy()
    except Exception as e:
        log_error("startup reconcile deep extract status", repr(e))
    try:
        # Agent 专属文件夹（0_Agent交付物 / 0_Agent资料库）幂等脚手架，人类可读、换 agent 可续。
        import agent_ws as AW
        AW.ensure_scaffold()
    except Exception as e:
        log_error("startup agent workspace scaffold", repr(e))
        # 题录里的绝对路径是建库那台机器上的。包换位置解压或改名后全部失效，
        # 「打开原文」会一篇都开不了——启动时按 stable_key 重新映射回来。
        _relocate_folder_paths()
    except Exception as e:
        log_error("startup relocate folder paths", repr(e))
    threading.Thread(target=_safe_load, daemon=True).start()
    threading.Thread(target=_auto_update_loop, daemon=True).start()
    threading.Thread(target=_retrieval_idle_loop, daemon=True).start()

def _safe_load():
    global _LOADING
    try:
        from backup_jobs import paperpiggy_maintenance_lock, BackupBusy
        while True:
            try:
                with paperpiggy_maintenance_lock(C.DATA):
                    R.load_all()
                break
            except BackupBusy:
                # 后台快照/打包不阻塞 /health；等待后再加载可能需要修复的索引。
                time.sleep(1)
    except Exception as e:
        log_error("startup load_all", repr(e), traceback.format_exc())
        print("[server] 索引加载失败：", e, flush=True)
    _LOADING = False   # 准备阶段结束（成败都撤）——失败时露出空/错误态，而不是永久遮罩。
    # F38-B：启动后台预热当前学科的期刊分级缓存（首次冷算 20+s，异步不阻塞；之后落盘永久快）
    try:
        import grading_svc as GS
        GS.warm_async(_load_papers())
    except Exception as e:
        log_error("startup grading warm", repr(e))
    # F10：回灌上次崩溃残留的自动深索队列，续跑
    try:
        _q_boot()
    except Exception as e:
        log_error("startup deep queue boot", repr(e))

# ── 状态 ──────────────────────────────────────────────────
def _lib_rev():
    """便宜的「库修订号」（分域），供前端 4s 轮询感知、外部/后台改动后自动刷新当前可见页而无需手点或重开。
       只 stat 少数几个「一改就重写 / 一增就变」的规范落点，不读内容、不递归 —— 每次 /health 调用即算，<1ms。
       ★ 有意不含 index_manifest.json：深索时它每批都被重写，含进来会让前端每 4s 过刷。深索进度另有专门扳机。
       分域（lib/wiki/agent）是为了让前端只刷「真变了的那一域对应的可见页」，避免跨域误刷（如浏览页看列表时
       agent 写了综述，不该把浏览列表也刷得跳一下）。"""
    def _mt(p):
        try:
            return int(p.stat().st_mtime_ns // 1_000_000)
        except Exception:
            return 0
    lib = _mt(C.PAPERS_JSONL)                       # 题录（入库/去重后重写）
    wiki = _mt(C.DATA / "wiki" / "index.json")      # 综述层权威事实源（save/update/mark_stale 都重写）
    agent = 0
    try:
        import agent_ws as AW
        agent = (
            _mt(AW.output_dir())
            + _mt(AW.tasks_dir())
            + _mt(AW.skills_dir())
            + _mt(C.DATA / "spaces_core" / "registry.json")
        )
        spaces_root = AW.base_dir() / "spaces"
        if spaces_root.is_dir():
            agent += _mt(spaces_root)
            for child in spaces_root.iterdir():
                try:
                    if child.is_symlink() or not child.is_dir():
                        continue
                except OSError:
                    continue
                agent += _mt(child)
                agent += _mt(child / "space.json")
                agent += _mt(child / C.AGENT_OUTPUT_NAME)
                rely = child / C.AGENT_RELY_NAME
                agent += _mt(rely / "定时任务")
                agent += _mt(rely / "技能")
    except Exception:
        pass
    return {"lib": lib, "wiki": wiki, "agent": agent}

@app.get("/health")
def health():
    mode = R.STATE.get("mode")
    papers = len(R.M.get("papers", {}))          # 去重篇数（题录数，L/F 档都在内存）
    blocks = int(R.M.get("row_count", 0)) if mode == "full" else 0  # LanceDB 总行数；正文/向量不常驻 Python
    n = blocks if mode == "full" else papers     # 兼容旧字段
    return {"app": "paperpiggy", "service": "paperpiggy-local-api",
            "ready": R.STATE.get("ready", False), "mode": mode,
            "error": R.STATE.get("error"),
            "n": n, "papers": papers, "blocks": blocks, "building": BUILD["running"],
            "deep": len(_deep_keys()),          # F10：「全部文献」显示 已深索/总数
            "rev": _lib_rev(),                  # 库修订号（分域）：前端据此在库/综述/交付物变动后自动刷可见页
            "loading": _LOADING,                # 冷启动读取库目录期间为 True → 前端显示遮罩，完成后淡出
            "retrieval": R.retrieval_status(),  # 检索组件冷/热态；设置页据此解释内存策略
            "backup": _backup_status_view(),    # 后台备份是否真在运行；顶栏和设置页共用同一事实源
            "data_dir": str(C.DATA.resolve()),  # 供 mcp_server 多实例身份强核验，防止静默串库
            "pid": os.getpid()}                 # launcher 只在明确身份复核后，用已打开的进程句柄终止

# ── Agent / MCP 接入信息（给应用内 Agent 页，吐出本机真实可用的接入命令）──
@app.get("/agent/mcp-config")
def agent_mcp_config():
    py = sys.executable                        # 正在跑本服务的解释器＝mcp_server 拉起 server 用的同一个
    # 桌面端使用「论文小猪」专用启动程序 PaperPiggy.exe 运行主窗口与后端；
    # MCP 接入命令保持使用原版 pythonw.exe / python.exe，确保与既有接入配置口径一致且不闪黑窗。
    try:
        cur_p = Path(py) if py else None
        if not cur_p or not cur_p.exists() or cur_p.name.lower() not in ("python.exe", "pythonw.exe", "python", "python3"):
            cands = []
            if sys.platform == "win32":
                if cur_p:
                    cands.append(cur_p.with_name("pythonw.exe"))
                cands.append(C.APP.parent / "python" / "pythonw.exe")
            if cur_p:
                cands.append(cur_p.with_name("python.exe"))
            cands.append(C.APP.parent / "python" / "python.exe")
            for cand in cands:
                if cand.is_file():
                    py = str(cand)
                    break
    except Exception:
        pass
    mcp = str(C.APP / "mcp_server.py")
    def q(s): return '"' + s + '"'             # 路径带空格/中文，命令行统一加引号
    name = C.MCP_NAME                          # 换过端口的实例叫 localkb-<端口>，见 config「实例标识」段
    # 非默认端口的实例，接入命令必须把端口一起带上：mcp_server 是**瘦客户端**，自己 import config
    # 决定连哪个后端——不带 env 就会连到 8770 上的那一份库。用户从这里复制的命令看不出异样，
    # agent 却在另一个库里读写，结论也写回了那一份。
    envs = "" if C.DAEMON_PORT == C.DEFAULT_DAEMON_PORT else f"--env LOCALKB_PORT={C.DAEMON_PORT} "
    add_core = f'claude mcp add {name} {envs}-- {q(py)} {q(mcp)}'
    entry = {"command": py, "args": [mcp]}
    if envs:
        entry["env"] = {"LOCALKB_PORT": str(C.DAEMON_PORT)}
    mcp_json = json.dumps(
        {"mcpServers": {name: entry}},
        ensure_ascii=False, indent=2)
    browser_py = Path(py).with_name("pythonw.exe") if sys.platform == "win32" else Path(py)
    browser_entry = {
        "command": str(browser_py if browser_py.is_file() else Path(py)),
        "args": [],
        "env": {"LOCALKB_DATA": str(C.DATA.resolve())},
    }
    browser_tool_error = ""
    try:
        import browser_devtools_mcp as BDM
        browser_entry["args"] = [str(C.APP / "browser_devtools_mcp.py"), "--", *BDM.default_command()]
        browser_mcp_json = json.dumps({"mcpServers": {"paperpiggy-browser": browser_entry}}, ensure_ascii=False, indent=2)
    except Exception as e:
        browser_mcp_json = ""
        browser_tool_error = str(e)
    # ensure_ascii=False：路径含中文时，默认会转义成一串 uXXXX 码点。TOML 认这种
    # 转义，但用户读不出那是哪个目录，手改必错。上面的 mcp_json 一直是 False，
    # 这里漏了——两处本该同一口径。
    codex_toml = (f'[mcp_servers.{name}]\n'
                  f'command = {json.dumps(py, ensure_ascii=False)}\n'
                  f'args = [{json.dumps(mcp, ensure_ascii=False)}]'
                  + (f'\nenv = {{ LOCALKB_PORT = "{C.DAEMON_PORT}" }}' if envs else ''))
    t3_server_obj = {"enabled": True, "command": py, "args": [mcp]}
    if envs:
        t3_server_obj["env"] = {"LOCALKB_PORT": str(C.DAEMON_PORT)}
    t3_server_json = json.dumps(t3_server_obj, ensure_ascii=False)
    t3_prompt = (
        f"请帮我把本机的「论文小猪（PaperPiggy / {name}）」配置为 T3 Code 的全局（Environment 级）MCP server，"
        "让所有项目、无项目会话以及 Claude / Codex / Antigravity 等所有模型和账号都能直接使用：\n"
        "1. 严禁手动编辑 ~/.t3/userdata/settings.json；请先通过 tool_search 找到 t3_mcp_servers_read 与 t3_mcp_server_update"
        "（如当前模式无权写入，请停下提醒我切换至默认或完全权限模式）。\n"
        "2. 调用 t3_mcp_server_update（不要传 projectId，确保全局生效），传入：\n"
        f"   - name: {json.dumps(name, ensure_ascii=False)}\n"
        f"   - server: {t3_server_json}\n"
        "3. 只读排查 ~/.t3/userdata/providers/antigravity/*/config/mcp_config.json 与 ~/.gemini/config/mcp_config.json "
        f"中是否已有同名 {name} 重复项（不动我在 T3 外部独立使用的 ~/.claude.json 或 ~/.codex/config.toml）；"
        "如有重复请列出路径，经我确认后再清理 T3 侧重复项。\n"
        f"4. 再次调用 t3_mcp_servers_read() 确认 {name} 已出现在全局列表且 enabled 为 true，并提醒我新开一个线程生效。"
    )
    try:                                       # 真实 MCP 工具数（前端"看到 N 个工具"用它，别写死）
        import mcp_server as MCP
        tool_count = len(MCP.TOOLS)
    except Exception:
        tool_count = 0
    # Agent 专属文件夹路径（Agent 页展示「打开交付物/资料库/技能」用）
    ag = {}
    try:
        import agent_ws as AW
        AW.ensure_scaffold()
        ag = AW.paths_info()
    except Exception as e:
        log_error("agent mcp-config paths", repr(e))
    try:
        import upgrade_health as UH
        upgrade = UH.health()
    except Exception as e:
        log_error("agent upgrade health", repr(e))
        upgrade = {"pending_count": 0, "template_items": [], "error": str(e)}
    return {
        "python": py, "mcp_server": mcp,
        "daemon_url": C.DAEMON_URL, "server_running": True,
        "wiki_schema_md": str(C.WIKI_SCHEMA_MD), "tool_count": tool_count,
        "mcp_name": name,
        "claude_cmd": add_core,
        "claude_cmd_user": add_core.replace(f"claude mcp add {name} ",
                                            f"claude mcp add {name} --scope user "),
        "mcp_json": mcp_json, "codex_toml": codex_toml,
        "t3_prompt": t3_prompt,
        "browser_mcp_json": browser_mcp_json,
        "browser_tool_error": browser_tool_error,
        # 0_Agent交付物 / 0_Agent资料库 落点（前端「打开文件夹」用）
        # 注：曾有个 skill_src_dir 字段指向 app/skills/localkb-paper，是历史遗留——
        # 技能/工作流现在由 agent_ws 统一写到「0_Agent资料库/技能」，不再有独立技能包，前端也从不读它。
        "agent_output_dir": ag.get("output_dir", ""),
        "agent_rely_dir": ag.get("rely_dir", ""),
        "agent_memory_file": ag.get("memory_file", ""),
        "upgrade_health": upgrade,
    }


@app.get("/upgrade/health")
def upgrade_health_status(include_ignored: bool = False):
    import upgrade_health as UH
    return UH.health(include_ignored=include_ignored)


@app.get("/upgrade/diff")
def upgrade_diff(kind: str, key: str):
    import upgrade_health as UH
    try:
        res = UH.diff(kind, key)
        if isinstance(res, dict):
            return {"ok": True, **res}
        return {"ok": True, "diff": res}
    except (KeyError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


class UpgradeActionQ(BaseModel):
    kind: str
    key: str
    current_hash: str
    confirm: str = ""


class UpgradeMergeQ(BaseModel):
    kind: str
    key: str
    current_hash: str
    main_hash: str
    merged_text: str


@app.post("/upgrade/ack")
def upgrade_ack(q: UpgradeActionQ):
    import upgrade_health as UH
    try:
        res = UH.acknowledge(q.kind, q.key, q.current_hash)
        if isinstance(res, dict):
            return {"ok": True, **res}
        return {"ok": True}
    except (KeyError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/upgrade/replace")
def upgrade_replace(q: UpgradeActionQ):
    if q.confirm != "replace_with_factory":
        raise HTTPException(status_code=400, detail="需要明确确认采用新版")
    import upgrade_health as UH
    try:
        res = UH.replace(q.kind, q.key, q.current_hash)
        if isinstance(res, dict):
            return {"ok": True, **res}
        return {"ok": True, "backup": res}
    except (KeyError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/upgrade/merge")
def upgrade_merge(q: UpgradeMergeQ):
    """Agent 对照新版完成语义合并；保留用户备份并防止并发覆盖。"""
    import upgrade_health as UH
    try:
        res = UH.merge(q.kind, q.key, q.current_hash, q.main_hash, q.merged_text)
        if isinstance(res, dict):
            return {"ok": True, **res}
        return {"ok": True, "backup": res}
    except (KeyError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/setup/detect")
@app.get("/setup/status")
def setup_detect():
    zdir = None
    try:
        import zotero_source as Z
        d = Z.detect_data_dir()
        zdir = str(d) if d else None
    except Exception as e:
        log_error("setup/detect zotero", repr(e))
    manifest = json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8")) if C.INDEX_MANIFEST.exists() else {}
    import settings as S
    st = S.load()
    backend = st.get("backend", "local")
    api_conf = st.get("api") or {}
    api_key_set = bool(api_conf.get("key"))
    models_local = (C.MODELS / "bge-m3-onnx" / "model_quantized.onnx").exists()
    reranker_local = (C.MODELS / "bge-reranker-v2-m3-onnx" / "model_quantized.onnx").exists()
    # 数据源：优先 settings.source（用户/向导已选），否则据 manifest / 探到 zotero 推断
    src = st.get("source")
    if src not in ("zotero", "folder"):
        man_src = str(manifest.get("source") or "")
        src = "folder" if man_src.startswith("folder") else ("zotero" if zdir else None)
    try:
        import folder_meta as FM
        meta_ready = FM.available()
    except Exception:
        meta_ready = api_key_set or bool((st.get("sac") or {}).get("key"))
    return {
        "zotero_dir": zdir,
        "source": src,                             # zotero | folder | None
        "folder_dir": st.get("folder_dir", ""),
        "import_only_pdf": bool(st.get("import_only_pdf")),
        "zotero_detected": bool(zdir),             # 与 source 解耦：探到 zotero≠一定用它
        "meta_ready": bool(meta_ready),            # 抽题录 LLM key 是否就绪（folder 模式用）
        "folder_meta_ready": bool(meta_ready),
        "backend": backend,                        # local | api
        "api_key_set": api_key_set,
        "api_base": api_conf.get("base") or "https://api.siliconflow.cn/v1",
        "api_embed_model": api_conf.get("embed_model") or "BAAI/bge-m3",
        "api_rerank_model": api_conf.get("rerank_model") or "BAAI/bge-reranker-v2-m3",
        # K3：各 key 末4位掩码（只回末4位、绝不回明文），供前端展示「已填 ••••1234」
        "api_key_last4": _last4(api_conf.get("key")),
        "sac_key_last4": _last4((st.get("sac") or {}).get("key")),
        # 引擎就绪：本地模式看模型文件；API 模式看 key 是否已填
        "models_ready": models_local if backend == "local" else api_key_set,
        "reranker_ready": reranker_local if backend == "local" else api_key_set,
        "models_local": models_local, "reranker_local": reranker_local,
        "indexed": C.INDEX_MANIFEST.exists(),
        "mode": R.STATE.get("mode"),
        "ui": S.ui_conf(),
    }


class UiPrefsQ(BaseModel):
    brand_guide_tip_seen: Optional[bool] = None
    hidden_workflows: Optional[Any] = None
    workflow_groups: Optional[Any] = None


@app.get("/setup/ui_prefs")
def setup_ui_prefs_get():
    """读取 UI 持久偏好（如品牌新手指引气泡已读、已隐藏工作流列表、自定义工作流分组）。"""
    import settings as S
    return S.ui_conf()


@app.post("/setup/ui_prefs")
def setup_ui_prefs_set(q: UiPrefsQ):
    """保存 UI 持久偏好；strict=True 校验非法工作流文件名、分组结构与类型。"""
    import settings as S
    patch = {}
    if q.brand_guide_tip_seen is not None:
        patch["brand_guide_tip_seen"] = bool(q.brand_guide_tip_seen)
    if q.hidden_workflows is not None:
        patch["hidden_workflows"] = q.hidden_workflows
    if q.workflow_groups is not None:
        patch["workflow_groups"] = q.workflow_groups
    try:
        ui = S.save_ui(patch, strict=True)
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    return {"ok": True, "ui": ui}

class ConnectQ(BaseModel):
    zotero_dir: Optional[str] = None
    source: Optional[str] = None                  # "folder" 时走文件夹分支
    folder_dir: Optional[str] = None

@app.post("/setup/connect")
def setup_connect(q: ConnectQ):
    """校验数据源并返回条目数。source=folder → 计可读全文文件；否则读 zotero.sqlite。"""
    import settings as S
    # BF17b：建库子进程正在读源（zotero 临时副本/受管文件夹），此时切换数据源会与之互踩
    if BUILD["running"]:
        return JSONResponse({"ok": False, "msg": "正在建库，稍后再试"}, status_code=400)
    if q.source == "folder":
        try:
            import folder_source as FS
            p = Path(q.folder_dir or "")
            if not str(p).strip():
                return JSONResponse({"ok": False, "msg": "请指定一个文件夹路径"}, status_code=400)
            p.mkdir(parents=True, exist_ok=True)      # 支持"新建空文件夹"
            n = len(FS.scan(str(p)))
            S.save({"source": "folder", "folder_dir": str(p.resolve())})
            try:
                import folder_meta as FM
                mr = FM.available()
            except Exception:
                mr = False
            return {"ok": True, "source": "folder", "entries": n,
                    "dir": str(p.resolve()), "folder_meta_ready": mr}
        except Exception as e:
            log_error("setup/connect folder", repr(e))
            return JSONResponse({"ok": False, "msg": f"无法创建/访问该文件夹：{e}"}, status_code=400)
    try:
        import zotero_source as Z
        if Z.available(q.zotero_dir):
            papers = Z.load_papers(q.zotero_dir)
            n = len(papers)
            with_fulltext = sum(1 for p in papers if p.get("has_fulltext"))
            by_format = {fmt: sum(1 for p in papers if p.get("fulltext_format") == fmt)
                         for fmt in DF.FORMAT_PRIORITY}
            # BF2：用户手选的 zotero 数据目录此前校验完即丢，重启后 zotero_source 又退回自动探测；
            # 空串=没手选（沿用自动探测），键名 zotero_dir 与 settings.DEFAULT / zotero_source 约定一致。
            S.save({"source": "zotero", "zotero_dir": q.zotero_dir or ""})
            return {"ok": True, "source": "zotero.sqlite", "entries": n,
                    "with_fulltext": with_fulltext, "no_fulltext": n - with_fulltext,
                    "with_pdf": sum(1 for p in papers if p.get("has_pdf")),
                    "by_fulltext_format": by_format,
                    "dir": q.zotero_dir or str(Z.detect_data_dir())}
    except Exception as e:
        log_error("setup/connect zotero", repr(e))
        return JSONResponse({"ok": False, "msg": f"读取 zotero.sqlite 失败：{e}"}, status_code=400)
    return JSONResponse({"ok": False, "msg": "未探测到 zotero.sqlite（请确认已安装 Zotero 且库中有文献）"}, status_code=400)

class FolderQ(BaseModel):
    folder_dir: str

@app.post("/setup/folder")
def setup_folder(q: FolderQ):
    """保存文件夹模式选择（选/建文件夹）。"""
    import settings as S
    try:
        import folder_source as FS
        p = Path(q.folder_dir)
        p.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return JSONResponse({"ok": False, "msg": f"无法创建/访问该文件夹：{e}"}, status_code=400)
    n = len(FS.scan(str(p)))
    S.save({"source": "folder", "folder_dir": str(p.resolve())})
    try:
        # 选定受管文件夹后，在其内建 Agent 专属文件夹脚手架（0_Agent* 已排除出文献扫描）。
        import agent_ws as AW
        AW.ensure_scaffold()
    except Exception as e:
        log_error("setup/folder agent scaffold", repr(e))
    try:
        import folder_meta as FM
        mr = FM.available()
    except Exception:
        mr = False
    return {"ok": True, "folder_dir": str(p.resolve()), "file_count": n,
            "pdf_count": n, "folder_meta_ready": mr}

def _default_papers_dir():
    """文件夹模式的建议默认目录：应用自己的数据目录旁 <HOME>/papers（DATA=HOME/data）。"""
    try:
        return str((C.DATA.parent / "papers"))
    except Exception:
        return ""

@app.get("/setup/folder_default")
def setup_folder_default():
    return {"default_dir": _default_papers_dir()}

class ImportOptQ(BaseModel):
    only_pdf: bool = False

@app.post("/setup/import_only_pdf")
def setup_import_only_pdf(q: ImportOptQ):
    """兼容旧路由名：是否只导入有可读取全文附件的题录。"""
    import settings as S
    S.save({"import_only_pdf": bool(q.only_pdf)})
    return {"ok": True, "only_pdf": bool(q.only_pdf)}

@app.post("/setup/open_folder")
def setup_open_folder():
    """在系统文件管理器里打开受管文件夹。"""
    import settings as S
    d = S.folder_dir() or _default_papers_dir()
    try:
        Path(d).mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(d)  # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", d])
        else:
            subprocess.Popen(["xdg-open", d])
        return {"ok": True, "dir": d}
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e), "dir": d}, status_code=400)

class AgentOpenQ(BaseModel):
    which: str = "rely"                          # output | rely | skills | tasks
    space: str = "default"


def _open_system_dir(d: Path):
    """用系统文件管理器打开既有目录；调用方负责限定目录范围。"""
    target = str(d)
    if sys.platform == "win32":
        os.startfile(target)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target])


@app.post("/agent/open_folder")
def agent_open_folder(q: AgentOpenQ):
    """在系统文件管理器里打开 Agent 专属文件夹（交付物 / 资料库 / 技能 / 定时任务，支持指定空间）。"""
    import agent_ws as AW
    import space_store as SS
    try:
        sid = SS.resolve_space_id(q.space, require_exists=True)
        if sid == "default":
            AW.ensure_scaffold()
        roots = {"output": AW.output_dir, "rely": AW.rely_dir,
                 "skills": AW.skills_dir, "tasks": AW.tasks_dir}
        if q.which not in roots:
            raise HTTPException(status_code=400, detail="不支持的 Agent 文件夹")
        d = Path(roots[q.which](sid))
        d.mkdir(parents=True, exist_ok=True)
        _open_system_dir(d)
        return {"ok": True, "dir": str(d), "space": sid}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)}, status_code=400)


class AgentOpenOutputQ(BaseModel):
    name: str
    space: str = "default"


def _is_link_or_junction(p: Path) -> bool:
    """目录扫描/打开时不跟随软链接或 Windows junction。探测失败也按不安全处理。"""
    try:
        if p.is_symlink():
            return True
        isjunction = getattr(os.path, "isjunction", None)
        return bool(isjunction and isjunction(p))
    except OSError:
        return True


@app.post("/agent/open_output")
def agent_open_output(q: AgentOpenOutputQ):
    """打开一个既有交付物主题。只接受指定空间交付物根目录下的真实一级目录，不创建目录、不跟随链接。"""
    import agent_ws as AW
    import space_store as SS
    try:
        sid = SS.resolve_space_id(q.space, require_exists=True)
        if sid == "default":
            AW.ensure_scaffold()
        base = Path(AW.output_dir(sid)).resolve(strict=True)
        target = next((p for p in base.iterdir() if p.name == q.name), None)
        if target is None:
            raise HTTPException(status_code=404, detail="交付物主题不存在")
        if _is_link_or_junction(target) or not target.is_dir():
            raise HTTPException(status_code=400, detail="只能打开交付物内的真实主题目录")
        resolved = target.resolve(strict=True)
        if resolved.parent != base:
            raise HTTPException(status_code=400, detail="交付物主题不在允许范围内")
        _open_system_dir(resolved)
        return {"ok": True, "dir": str(resolved), "space": sid}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)}, status_code=400)

def _parse_frontmatter(txt):
    """极简 YAML front-matter 解析：首个 --- 到下一个 --- 之间的 key: value（中英文冒号皆可）。
       返回 (meta_dict, body)。值里含冒号(如时间 08:30)不受影响（只按首个冒号切）。"""
    meta = {}
    body = txt
    t = txt.lstrip("﻿").lstrip()
    if t.startswith("---"):
        rest = t[3:]
        idx = rest.find("\n---")
        if idx != -1:
            fm = rest[:idx]; body = rest[idx + 4:]
            for line in fm.splitlines():
                s = line.replace("：", ":")
                if ":" in s:
                    k, v = s.split(":", 1)
                    # 剥行内注释。不剥的话「启用: true  # 说明」会被判成未启用，
                    # 界面显示「已暂停」而任务实际每周在跑（实测踩过）。
                    # 要求 # 前有空白，免得误伤「第 #3 期」这类合法值。
                    v = re.split(r"\s+#", v, 1)[0]
                    meta[k.strip()] = v.strip()
    return meta, body

def _normalize_task_exec_status(raw: str) -> str:
    """将任务 frontmatter 的「执行状态」归并为三态 done | partial | failed | ""。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    # 先剥除否定短语（如「无缺口」「0 失败」「无异常」「没有错误」），防止把「已完成（无缺口）」误判为 partial/failed
    cleaned = re.sub(
        r"(?:无|零|没有|未发现|未见|0\s*)(?:检索)?(?:失败|错误|报错|异常|中断|缺口|警告|问题)",
        "",
        s.lower(),
    )
    if any(tok in cleaned for tok in ("失败", "错误", "报错", "异常", "中断", "未成功", "failed", "fail", "error")):
        return "failed"
    if any(tok in cleaned for tok in ("有缺口", "部分完成", "部分成功", "缺口", "部分", "警告", "待补", "partial", "incomplete", "warn")):
        return "partial"
    if any(tok in cleaned for tok in ("已完成", "完成", "成功", "正常", "通过", "done", "ok", "success", "completed", "passed")):
        return "done"
    return ""


def _parse_task_manual_only(meta: dict) -> bool:
    """识别「仅手动触发」任务，绝不与草稿（未写启用）或已暂停混淆。"""
    auto_trigger = str(meta.get("自动触发") or meta.get("auto_trigger") or "").strip().lower()
    trigger_mode = str(meta.get("触发方式") or meta.get("trigger_mode") or "").strip().lower()
    if auto_trigger in ("永不", "否", "不", "关闭", "关", "无", "false", "0", "no", "off", "never") or "永不" in auto_trigger:
        return True
    if trigger_mode in ("仅手动", "手动", "人工", "仅人工", "manual", "manual_only", "manual-only") or "仅手动" in trigger_mode:
        return True
    return False


def _clean_task_md_text(text: str) -> str:
    """将定时任务摘要/说明中的常见 Markdown 语法清理为可读纯文本，保留文件名中的下划线等正常符号。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(r"^\s*(?:>+\s*)+", "", s)
    s = re.sub(r"^\s*#{1,6}\s+", "", s)
    s = re.sub(r"^\s*[-*+]\s+", "", s)
    s = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = s.replace("`", "")
    # 循环剥离嵌套或成对强调标记（避免误伤文件名里的单下划线如 日报_2026-12-12.md）
    for _ in range(3):
        nxt = re.sub(r"\*\*([^*\n]+?)\*\*", r"\1", s)
        nxt = re.sub(r"~~([^~\n]+?)~~", r"\1", nxt)
        nxt = re.sub(r"(?<!\w)__([^_\n]+?)__(?!\w)", r"\1", nxt)
        nxt = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"\1", nxt)
        if nxt == s:
            break
        s = nxt
    # 清理未闭合或截断残留的成对星号
    s = re.sub(r"\*{2,}", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_task_desc(bodytext: str, max_len: int = 160) -> str:
    """提取定时任务正文首条实质说明：跳过空行、分隔线与纯标题行，并清理 Markdown 符号。"""
    fallback_heading = ""
    picked = ""
    for raw in (bodytext or "").splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if re.match(r"^(?:[-*_]\s*){3,}$", ln) or re.match(r"^<!--.*-->$", ln):
            continue
        if re.match(r"^#{1,6}\s+", ln):
            if not fallback_heading:
                fallback_heading = _clean_task_md_text(ln)
            continue
        cleaned = _clean_task_md_text(ln)
        if not cleaned:
            continue
        m_prefix = re.match(r"^(?:搜什么|内容)\s*[：:]\s*(.+)$", cleaned)
        if m_prefix:
            cleaned = m_prefix.group(1).strip()
        if cleaned:
            picked = cleaned
            break
    desc = picked or fallback_heading
    if len(desc) > max_len:
        desc = desc[:max_len - 1].rstrip("，。；;,.、 ") + "…"
    return desc


@app.get("/agent/tasks")
def agent_tasks(space: str = "default", all_spaces: bool = False):
    """扫「资料库/定时任务/*/任务.md」，解析 front-matter 展示定时任务列表（支持单空间与跨空间汇总）。"""
    import agent_ws as AW
    import space_store as SS
    out, unrecognized = [], []
    try:
        if all_spaces:
            target_spaces = [(sp["id"], sp["name"]) for sp in SS.list_spaces(include_archived=False)]
        else:
            sid = SS.resolve_space_id(space, require_exists=True)
            sp = SS.get_space(sid)
            target_spaces = [(sid, sp["name"])]
        for sid, sname in target_spaces:
            if sid == "default":
                AW.ensure_scaffold()
            tdir = Path(AW.tasks_dir(sid))
            if not tdir.is_dir():
                continue
            for sub in sorted(tdir.iterdir()):
                if _is_link_or_junction(sub) or not sub.is_dir():
                    continue
                f = sub / "任务.md"
                if not f.exists():
                    unrecognized.append({"name": sub.name, "space": sid, "reason": "missing_task_file"})
                    continue
                try:
                    meta, bodytext = _parse_frontmatter(f.read_text(encoding="utf-8"))
                except Exception as e:
                    unrecognized.append({"name": sub.name, "space": sid, "reason": "read_error", "detail": str(e)})
                    continue
                name = meta.get("名称") or meta.get("name") or sub.name
                freq = meta.get("频率") or meta.get("freq") or meta.get("frequency") or ""
                has_en = ("启用" in meta) or ("enabled" in meta)
                en = str(meta.get("启用", meta.get("enabled", ""))).strip().lower()
                enabled = en in ("true", "1", "yes", "on", "是", "启用")
                last_run = meta.get("上次执行") or meta.get("last_run") or ""
                scheduler = meta.get("调度器") or meta.get("scheduler") or ""
                exec_status_raw = str(meta.get("执行状态") or meta.get("exec_status") or "").strip()
                exec_status = _normalize_task_exec_status(exec_status_raw)
                exec_note = _clean_task_md_text(meta.get("执行说明") or meta.get("exec_note") or "")
                actual_run_at = str(meta.get("实际运行时间") or meta.get("actual_run_at") or "").strip()
                manual_only = _parse_task_manual_only(meta)
                desc = _extract_task_desc(bodytext, max_len=160)
                out.append({"name": name, "freq": freq, "enabled": enabled, "has_enabled": has_en,
                            "last_run": last_run, "scheduler": scheduler,
                            "exec_status": exec_status, "exec_status_raw": exec_status_raw,
                            "exec_note": exec_note, "actual_run_at": actual_run_at,
                            "manual_only": manual_only,
                            "space": sid, "space_name": sname,
                            "desc": desc, "dir": str(sub)})
    except Exception as e:
        return {"tasks": out, "unrecognized": unrecognized,
                "unrecognized_count": len(unrecognized), "error": str(e)}
    return {"tasks": out, "unrecognized": unrecognized,
            "unrecognized_count": len(unrecognized)}


def _scan_agent_output_tree(root: Path):
    """递归统计真实目录中的文件/子目录与最新 mtime；逐目录容错且绝不跟随链接。"""
    file_count = subdir_count = scan_errors = 0
    try:
        latest_mtime = root.stat().st_mtime
    except OSError:
        latest_mtime = 0.0
        scan_errors += 1
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            scan_errors += 1
            continue
        for entry in entries:
            try:
                if _is_link_or_junction(entry):
                    continue
                stat = entry.stat(follow_symlinks=False)
                latest_mtime = max(latest_mtime, stat.st_mtime)
                if entry.is_dir():
                    subdir_count += 1
                    pending.append(entry)
                elif entry.is_file():
                    file_count += 1
            except OSError:
                scan_errors += 1
    return {"file_count": file_count, "subdir_count": subdir_count,
            "latest_mtime": latest_mtime, "scan_errors": scan_errors}

@app.get("/agent/outputs")
def agent_outputs(limit: int = 8, space: str = "default"):
    """C4：列指定空间 0_Agent交付物/ 下的主题子文件夹（最近修改在前），供 Agent 页展示交付物主题。"""
    import agent_ws as AW
    import space_store as SS
    out = []
    try:
        sid = SS.resolve_space_id(space, require_exists=True)
        if sid == "default":
            AW.ensure_scaffold()
        odir = Path(AW.output_dir(sid))
        rows = []
        if odir.is_dir():
            for d in odir.iterdir():
                try:
                    if _is_link_or_junction(d) or not d.is_dir():
                        continue
                    stats = _scan_agent_output_tree(d)
                    rows.append((d, stats))
                except OSError:
                    continue
        rows.sort(key=lambda row: row[1]["latest_mtime"], reverse=True)
        selected = rows if limit == 0 else rows[:max(1, min(50, limit))]
        for d, stats in selected:
            latest = stats["latest_mtime"]
            mt = time.strftime("%Y-%m-%d", time.localtime(latest)) if latest else ""
            out.append({"name": d.name, "mtime": mt,
                        "latest_mtime": latest,
                        "file_count": stats["file_count"],
                        "subdir_count": stats["subdir_count"],
                        "scan_errors": stats["scan_errors"],
                        "n_files": stats["file_count"],
                        "has_readme": (d / "README.md").is_file(),
                        "space": sid,
                        "dir": str(d)})
    except Exception as e:
        return {"outputs": out, "total": len(out), "error": str(e)}
    return {"outputs": out, "total": len(rows), "space": sid}


def _workflow_card_summary(txt: str) -> str:
    """提取工作流正文首段核心说明（跳过 H1 标题），作 Agent 页一行摘要。"""
    lines = txt.splitlines()
    picked = []
    started = False
    for raw in lines:
        s = raw.strip()
        if not s:
            if picked:
                break
            continue
        if s.startswith("# ") and not started:
            started = True
            continue
        if s.startswith("## "):
            break
        if s.startswith(">"):
            body = s.lstrip(">").strip()
            if body:
                picked.append(body)
                if len("".join(picked)) >= 95:
                    break
            continue
        if not picked and not s.startswith(("-", "*", "|", "---")):
            picked.append(s)
            break
    summary = re.sub(r"[`*]", "", " ".join(picked)).strip()
    if len(summary) > 110:
        summary = summary[:108].rstrip("，。；;,. ") + "…"
    return summary


@app.get("/agent/workflows")
def agent_workflows(space: str = "default"):
    """扫描指定空间 0_Agent资料库/技能/ 下的工作流（非默认空间并附加全局共享工作流）。"""
    import agent_ws as AW
    import settings as S
    import space_store as SS
    out = []
    hidden_workflows = []
    workflow_groups = []
    sid = "default"
    try:
        sid = SS.resolve_space_id(space, require_exists=True)
        ui_cfg = S.ui_conf()
        if sid == "default":
            hidden_workflows = list(ui_cfg.get("hidden_workflows") or [])
            workflow_groups = list(ui_cfg.get("workflow_groups") or [])
    except Exception:
        hidden_workflows = []
        workflow_groups = []
    try:
        if sid == "default":
            AW.ensure_scaffold()
        sdir = Path(AW.skills_dir(sid))

        def _file_enrich(p: Path, tkey: Optional[str], role: str, *,
                         kind: str, activation: str, triggers: Any,
                         is_builtin: bool, is_optional: bool, is_custom: bool,
                         name_override: str = "", summary_override: str = "",
                         item_space: str = "default"):
            txt = p.read_text(encoding="utf-8", errors="replace")
            st = p.stat()
            m_h1 = re.search(r"(?m)^#\s+(?:工作流[：:]\s*)?(.+?)\s*$", txt)
            title = (str(name_override).strip() if name_override else (m_h1.group(1).strip() if m_h1 else p.stem))
            customized = True
            if tkey:
                try:
                    customized = AW._template_hash(tkey, txt) not in AW._factory_hashes_for(tkey)
                except Exception:
                    customized = False
            companions = [Path(spec[1]).name for spec in AW.workflow_companion_specs(p.name)] if sid == "default" else []
            summary = str(summary_override).strip() if summary_override else _workflow_card_summary(txt)
            return {
                "filename": p.name,
                "stem": p.stem,
                "name": title,
                "builtin": bool(is_builtin or is_optional),
                "role": role,
                "customized": bool(customized),
                "companions": companions,
                "summary": summary,
                "kind": kind,
                "activation": activation,
                "triggers": triggers if triggers is not None else "",
                "is_builtin": bool(is_builtin),
                "is_optional": bool(is_optional),
                "is_custom": bool(is_custom),
                "space_id": item_space,
                "mtime": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)),
                "latest_mtime": st.st_mtime,
                "size_kb": max(1, round(st.st_size / 1024)),
            }

        if callable(getattr(AW, "list_workflows_meta", None)):
            meta = AW.list_workflows_meta(space_id=sid) or {}
            raw_items = list(meta.get("workflows") or [])
            if not raw_items:
                raw_items = (list(meta.get("builtin") or [])
                             + list(meta.get("optional") or [])
                             + list(meta.get("custom") or []))
            seen = set()
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                raw_path = item.get("path")
                fn = str(item.get("filename") or (Path(raw_path).name if raw_path else "")).strip()
                if not fn or fn in getattr(AW, "NON_WORKFLOW_SKILL_FILES", ("说明.md",)) or fn in seen:
                    continue
                p = Path(raw_path) if raw_path else (sdir / fn)
                if not p.exists() or _is_link_or_junction(p) or not p.is_file():
                    continue
                kind = str(item.get("kind") or "").strip().lower()
                is_builtin = bool(item.get("is_builtin", kind == "builtin"))
                is_optional = bool(item.get("is_optional", kind == "optional"))
                is_aux = (kind in ("auxiliary", "aux"))
                is_custom = bool(item.get("is_custom", (not is_builtin and not is_optional and not is_aux) or kind == "custom"))
                if not kind:
                    kind = "builtin" if is_builtin else ("optional" if is_optional else "custom")
                activation = str(item.get("activation") or ("explicit_only" if is_optional else ("fallback" if is_aux else "auto_match")))
                triggers = item.get("triggers")
                if triggers is None:
                    triggers = item.get("trigger") or item.get("when") or ""
                item_sp = str(item.get("space_id") or sid)
                role = str(item.get("role") or (
                    "共享" if item_sp == "shared" else ("内置" if is_builtin else ("按需" if is_optional else ("辅助" if is_aux else "自建")))
                ))
                tkey = item.get("template_key") or (f"rely/技能/{fn}" if (is_builtin or is_optional or is_aux) else None)
                try:
                    entry = _file_enrich(
                        p, tkey, role,
                        kind=kind, activation=activation, triggers=triggers,
                        is_builtin=is_builtin, is_optional=is_optional, is_custom=is_custom,
                        name_override=str(item.get("name") or ""),
                        summary_override=str(item.get("summary") or ""),
                        item_space=item_sp,
                    )
                    if is_aux:
                        entry["builtin"] = True
                    out.append(entry)
                    seen.add(fn)
                except OSError:
                    continue
            return {
                "ok": True,
                "space": sid,
                "workflows": out,
                "total": len(out),
                "dir": str(sdir),
                "hidden_workflows": hidden_workflows,
                "workflow_groups": workflow_groups,
            }

        builtins_main = [
            ("论文初稿（少年司法版）.md", "rely/技能/论文初稿（少年司法版）.md", "内置"),
            ("综述（少年司法版）.md",     "rely/技能/综述（少年司法版）.md",     "内置"),
            ("论文初稿（通用暂用版）.md", "rely/技能/论文初稿（通用暂用版）.md", "内置"),
            ("综述.md",                   "rely/技能/综述.md",                   "内置"),
            ("维护综述库.md",             "rely/技能/维护综述库.md",             "内置"),
            ("跨学科发散与补文献.md",     "rely/技能/跨学科发散与补文献.md",     "内置"),
        ]
        builtins_aux = [
            ("远程会话直读桥（无MCP时）.md", "rely/技能/远程会话直读桥（无MCP时）.md", "辅助"),
        ]
        builtin_map = {fn: (tkey, role) for fn, tkey, role in builtins_main + builtins_aux}

        seen = set()
        for fn, tkey, role in builtins_main:
            p = sdir / fn
            if p.exists() and not _is_link_or_junction(p) and p.is_file():
                try:
                    out.append(_file_enrich(
                        p, tkey, role,
                        kind="builtin", activation="auto", triggers="",
                        is_builtin=True, is_optional=False, is_custom=False,
                    ))
                    seen.add(fn)
                except OSError:
                    continue

        custom_files = []
        if sdir.exists():
            for p in sdir.iterdir():
                try:
                    if p.name in seen or p.name in builtin_map or p.name == "说明.md":
                        continue
                    if _is_link_or_junction(p) or not p.is_file() or p.suffix.lower() != ".md":
                        continue
                    custom_files.append(p)
                except OSError:
                    continue
        custom_files.sort(key=lambda fp: fp.stat().st_mtime, reverse=True)
        for p in custom_files:
            try:
                out.append(_file_enrich(
                    p, None, "自建",
                    kind="custom", activation="auto", triggers="",
                    is_builtin=False, is_optional=False, is_custom=True,
                ))
                seen.add(p.name)
            except OSError:
                continue

        for fn, tkey, role in builtins_aux:
            p = sdir / fn
            if p.exists() and not _is_link_or_junction(p) and p.is_file():
                try:
                    out.append(_file_enrich(
                        p, tkey, role,
                        kind="optional", activation="explicit_only", triggers="",
                        is_builtin=False, is_optional=True, is_custom=False,
                    ))
                    seen.add(fn)
                except OSError:
                    continue
        return {
            "ok": True,
            "workflows": out,
            "total": len(out),
            "dir": str(sdir),
            "hidden_workflows": hidden_workflows,
            "workflow_groups": workflow_groups,
        }
    except Exception as e:
        return {
            "ok": False,
            "workflows": out,
            "total": len(out),
            "hidden_workflows": hidden_workflows,
            "workflow_groups": workflow_groups,
            "error": str(e),
        }


class AgentOpenWorkflowQ(BaseModel):
    filename: str
    space: str = "default"


def _open_system_file(f: Path):
    """用系统默认程序打开既有文件；调用方负责限定路径范围。"""
    target = str(f)
    if sys.platform == "win32":
        os.startfile(target)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target])


@app.post("/agent/open_workflow")
def agent_open_workflow(q: AgentOpenWorkflowQ):
    """用系统默认程序打开一个工作流 .md 文件；严格限定于目标空间或共享技能根目录直属文件。"""
    import agent_ws as AW
    import space_store as SS
    fn = str(q.filename or "").strip()
    if not fn or "/" in fn or "\\" in fn or not fn.lower().endswith(".md"):
        raise HTTPException(status_code=400, detail="无效的工作流文件名")
    try:
        sid = SS.resolve_space_id(q.space, require_exists=True)
        if sid == "default":
            AW.ensure_scaffold()
        bases = [Path(AW.skills_dir(sid)).resolve(strict=False)]
        if sid != "default" and fn in getattr(AW, "SHARED_OPTIONAL_WORKFLOW_FILES", ()):
            bases.append(Path(AW.skills_dir("default")).resolve(strict=False))
        target = None
        matched_base = None
        for b in bases:
            if not b.is_dir():
                continue
            cand = next((p for p in b.iterdir() if p.name == fn), None)
            if cand is not None:
                target = cand
                matched_base = b.resolve(strict=True)
                break
        if target is None or matched_base is None:
            raise HTTPException(status_code=404, detail="工作流文件不存在")
        if _is_link_or_junction(target) or not target.is_file():
            raise HTTPException(status_code=400, detail="只能打开技能文件夹中的真实工作流文件")
        resolved = target.resolve(strict=True)
        if resolved.parent != matched_base:
            raise HTTPException(status_code=400, detail="工作流路径不在允许范围内")
        _open_system_file(resolved)
        return {"ok": True, "path": str(resolved), "space": sid}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.get("/agent/doctor")
def agent_doctor():
    """只读环境自检：不写盘、不改配置，汇总后端状态、模型/API、文献源、MCP 客户端对齐与综述健康。"""
    import settings as S
    checks = []
    # 1. 检索服务与已载入索引
    try:
        mode = R.STATE.get("mode") or ("full" if "tbl" in R.M else ("light" if "papers" in R.M else "init"))
        n_papers = len(R.M.get("papers") or {})
        n_blocks = int(R.M.get("row_count") or 0) if mode == "full" else 0
        n_deep = len(_deep_keys())
        mode_zh = {"full": "全文语义 + 词法完整模式", "light": "题录词法轻量模式", "init": "初始化中"}.get(mode, mode)
        deep_part = (
            f"（已深索 {n_deep} 篇，共 {n_blocks} 个检索片段）" if n_blocks > 0
            else (f"（已深索 {n_deep} 篇）" if n_deep > 0 else "（尚未深索正文）")
        )
        checks.append({
            "id": "service",
            "label": "本地服务与索引载入",
            "status": "ok" if n_papers > 0 else "warn",
            "detail": f"{mode_zh}；当前已载入 {n_papers} 篇文献{deep_part}",
        })
    except Exception as e:
        checks.append({"id": "service", "label": "本地服务与索引载入", "status": "error", "detail": str(e)})

    # 2. 检索模型 / 云端凭据
    try:
        if S.is_api():
            ac = S.api_conf() or {}
            has_key = bool(str(ac.get("key") or ac.get("api_key") or "").strip())
            checks.append({
                "id": "models",
                "label": "检索引擎与模型",
                "status": "ok" if has_key else "error",
                "detail": "SiliconFlow 云端检索已配置 Key" if has_key else "已设为云端检索模式，但尚未填写 SiliconFlow API Key",
            })
        else:
            emb_ok = (C.MODELS / "bge-m3-onnx" / "model_quantized.onnx").is_file()
            rr_ok = (C.MODELS / "bge-reranker-v2-m3-onnx" / "model_quantized.onnx").is_file()
            checks.append({
                "id": "models",
                "label": "检索引擎与模型",
                "status": "ok" if (emb_ok and rr_ok) else "warn",
                "detail": f"本地 ONNX 模型（嵌入：{'就绪' if emb_ok else '缺失'}，重排：{'就绪' if rr_ok else '缺失'}）",
            })
    except Exception as e:
        checks.append({"id": "models", "label": "检索引擎与模型", "status": "warn", "detail": str(e)})

    # 3. 文献数据源可读性
    try:
        src = S.source()
        if src == "folder":
            fd = S.folder_dir()
            ok_dir = bool(fd) and Path(fd).is_dir()
            checks.append({
                "id": "source",
                "label": "文献数据源",
                "status": "ok" if ok_dir else "error",
                "detail": f"文件夹模式：{fd}" if ok_dir else f"文件夹路径不可读或不存在：{fd or '（未设置）'}",
            })
        else:
            import zotero_source as ZS
            cfg = S.load()
            zdir_raw = str(cfg.get("zotero_dir") or ZS.detect_data_dir() or "").strip()
            zdb = Path(zdir_raw) / "zotero.sqlite" if zdir_raw else None
            ok_z = bool(zdb and zdb.is_file())
            checks.append({
                "id": "source",
                "label": "文献数据源",
                "status": "ok" if ok_z else "error",
                "detail": f"Zotero 数据目录可读：{zdir_raw}" if ok_z else "未检测到可读的 zotero.sqlite，请在设置确认 Zotero 数据目录",
            })
    except Exception as e:
        checks.append({"id": "source", "label": "文献数据源", "status": "warn", "detail": str(e)})

    # 4. AI 助手接入路径对照（只读）
    try:
        expected_mcp = str((C.APP / "mcp_server.py").resolve()).lower()
        found_clients = []
        mismatch_clients = []
        home = Path.home()
        claude_cfg = home / ".claude.json"
        if claude_cfg.is_file():
            try:
                cd = json.loads(claude_cfg.read_text(encoding="utf-8", errors="replace"))
                srvs = cd.get("mcpServers") or {}
                ent = srvs.get(C.MCP_NAME) or srvs.get("localkb")
                if isinstance(ent, dict):
                    args_str = " ".join(str(x) for x in (ent.get("args") or [])).lower()
                    if expected_mcp in args_str:
                        found_clients.append("Claude Code 已对齐当前实例")
                    else:
                        mismatch_clients.append("Claude Code 中的 localkb 指向了另一个目录或旧实例")
            except Exception:
                pass
        codex_cfg = home / ".codex" / "config.toml"
        if codex_cfg.is_file():
            try:
                txt = codex_cfg.read_text(encoding="utf-8", errors="replace")
                if f"[mcp_servers.{C.MCP_NAME}]" in txt or "[mcp_servers.localkb]" in txt:
                    if expected_mcp in txt.lower() or str((C.APP / "mcp_server.py")).replace("\\", "\\\\").lower() in txt.lower():
                        found_clients.append("Codex 已对齐当前实例")
                    else:
                        mismatch_clients.append("Codex 中的 localkb 配置指向了另一个目录或旧实例")
            except Exception:
                pass
        t3_cfg = home / ".t3" / "userdata" / "settings.json"
        if t3_cfg.is_file():
            try:
                td = json.loads(t3_cfg.read_text(encoding="utf-8", errors="replace"))
                t3_srvs = td.get("mcpServers") or {}
                if isinstance(t3_srvs, dict):
                    t3_ent = t3_srvs.get(C.MCP_NAME) or t3_srvs.get("localkb")
                    if isinstance(t3_ent, dict):
                        if t3_ent.get("enabled") is False:
                            mismatch_clients.append("T3 Code 全局配置中的 localkb 当前处于停用状态")
                        else:
                            t3_trans = t3_ent.get("transport") if isinstance(t3_ent.get("transport"), dict) else t3_ent
                            t3_args = t3_trans.get("args") if isinstance(t3_trans.get("args"), list) else (t3_ent.get("args") or [])
                            t3_args_norm = []
                            for x in t3_args:
                                s = str(x or "").strip()
                                t3_args_norm.append(s.lower())
                                try:
                                    t3_args_norm.append(str(Path(s).resolve()).lower())
                                except Exception:
                                    pass
                            t3_env_raw = t3_trans.get("env") if "env" in t3_trans else t3_ent.get("env")
                            t3_port = ""
                            if isinstance(t3_env_raw, dict):
                                t3_port = str(t3_env_raw.get("LOCALKB_PORT") or "").strip()
                            elif isinstance(t3_env_raw, list):
                                for item in t3_env_raw:
                                    if isinstance(item, dict) and str(item.get("name") or "").strip() == "LOCALKB_PORT":
                                        t3_port = str(item.get("value") or "").strip()
                                        break
                            path_ok = any(expected_mcp in s for s in t3_args_norm)
                            port_ok = (C.DAEMON_PORT == C.DEFAULT_DAEMON_PORT) or (t3_port == str(C.DAEMON_PORT))
                            if path_ok and port_ok:
                                found_clients.append("T3 Code 全局配置已对齐当前实例")
                            elif not path_ok:
                                mismatch_clients.append("T3 Code 全局配置中的 localkb 指向了另一个目录或旧实例")
                            else:
                                mismatch_clients.append("T3 Code 全局配置中的 localkb 端口与当前实例不一致")
            except Exception:
                pass
        if mismatch_clients:
            checks.append({"id": "mcp_clients", "label": "AI 助手接入路径", "status": "warn",
                           "detail": "；".join(mismatch_clients)})
        elif found_clients:
            checks.append({"id": "mcp_clients", "label": "AI 助手接入路径", "status": "ok",
                           "detail": "；".join(found_clients)})
        else:
            checks.append({"id": "mcp_clients", "label": "AI 助手接入路径", "status": "warn",
                           "detail": "本机未检测到已登记的 Claude Code / Codex / T3 Code localkb 配置（如使用其他客户端请按下方命令接入）"})
    except Exception as e:
        checks.append({"id": "mcp_clients", "label": "AI 助手接入路径", "status": "warn", "detail": str(e)})

    # 5. 模板升级与综述健康（纯读）
    try:
        import agent_ws as AW
        a_up = AW.upgrade_status()
        w_up = W.upgrade_status()
        pending_tpl = sum(1 for x in (a_up.get("items") or []) + (w_up.get("items") or []) if x.get("status") == "pending")
        lint_n = W.lint().get("n_issues", 0) if C.WIKI_INDEX.exists() else 0
        checks.append({
            "id": "workspace_and_wiki",
            "label": "模板待合并与综述体检",
            "status": "ok" if (pending_tpl == 0 and lint_n == 0) else "warn",
            "detail": f"模板待合并 {pending_tpl} 项 · 综述库待清理问题 {lint_n} 项",
        })
    except Exception as e:
        checks.append({"id": "workspace_and_wiki", "label": "模板待合并与综述体检", "status": "warn", "detail": str(e)})

    overall = "error" if any(c["status"] == "error" for c in checks) else ("warn" if any(c["status"] == "warn" for c in checks) else "ok")
    return {"ok": True, "status": overall, "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"), "checks": checks}


# ── 轻量结构化研究矩阵表（*.table.json）────────────────────────────────────
class TableCreateQ(BaseModel):
    path: str
    title: str = ""
    description: str = ""
    columns: List[Dict[str, Any]] = []
    if_revision: Optional[int] = None
    request_id: str = ""
    space: Optional[str] = None


class TableQueryQ(BaseModel):
    path: Optional[str] = None
    filters: Optional[List[Dict[str, Any]]] = None
    sort_by: Optional[str] = None
    desc: bool = False
    offset: int = 0
    limit: int = 100
    space: Optional[str] = None


class TableUpsertQ(BaseModel):
    path: str
    rows: List[Dict[str, Any]] = []
    key_column: Optional[str] = None
    if_revision: Optional[int] = None
    allow_external_keys: bool = False
    request_id: str = ""
    space: Optional[str] = None


class TablePatchQ(BaseModel):
    path: str
    patches: List[Dict[str, Any]] = []
    if_revision: Optional[int] = None
    allow_external_keys: bool = False
    request_id: str = ""
    space: Optional[str] = None


class TableExportQ(BaseModel):
    path: str
    format: str = "csv"
    out_path: Optional[str] = None
    space: Optional[str] = None


@app.post("/table/create")
def table_create(q: TableCreateQ):
    import table_store as TS
    try:
        return TS.create_or_evolve_table(
            q.path, title=q.title, columns=q.columns, description=q.description,
            if_revision=q.if_revision, request_id=q.request_id, space_id=q.space,
        )
    except TS.RevisionConflictError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except TS.TableError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("table/create", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/table/query")
def table_query(q: TableQueryQ):
    import table_store as TS
    try:
        return TS.query_table(
            path=q.path, filters=q.filters, sort_by=q.sort_by, desc=q.desc,
            offset=q.offset, limit=q.limit, space_id=q.space,
        )
    except TS.TableError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("table/query", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/table/upsert")
def table_upsert(q: TableUpsertQ):
    import table_store as TS
    try:
        return TS.upsert_rows(
            q.path, q.rows, key_column=q.key_column, if_revision=q.if_revision,
            actor="agent", request_id=q.request_id, allow_external_keys=q.allow_external_keys,
            space_id=q.space,
        )
    except TS.RevisionConflictError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except TS.TableError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("table/upsert", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/table/patch")
def table_patch(q: TablePatchQ):
    import table_store as TS
    try:
        return TS.patch_cells(
            q.path, q.patches, if_revision=q.if_revision,
            actor="agent", request_id=q.request_id, allow_external_keys=q.allow_external_keys,
            space_id=q.space,
        )
    except TS.RevisionConflictError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except TS.TableError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("table/patch", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/table/export")
def table_export(q: TableExportQ):
    import table_store as TS
    try:
        return TS.export_table(q.path, fmt=q.format, out_path=q.out_path, space_id=q.space)
    except TS.TableError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("table/export", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.post("/setup/pick_folder")
def setup_pick_folder():
    """pywebview 原生文件夹选择对话框。无 pywebview（浏览器回退）时返回 ok=False，前端隐藏「浏览…」。"""
    try:
        import webview
        w = webview.windows[0] if getattr(webview, "windows", None) else None
        if not w:
            return {"ok": False, "msg": "无原生窗口"}
        res = w.create_file_dialog(webview.FOLDER_DIALOG)
        d = (res[0] if isinstance(res, (list, tuple)) and res else res) or ""
        return {"ok": bool(d), "dir": str(d)}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

class BackendQ(BaseModel):
    backend: str = "local"                       # local | api
    base: Optional[str] = None
    key: Optional[str] = None
    embed_model: Optional[str] = None
    rerank_model: Optional[str] = None

def _reset_vectors_for_reembed():
    """换引擎：删掉旧引擎建的全部向量与嵌入进度，让下次 build 用新引擎【全量】重嵌。
       保留 extracted/chunks 产物（深索只需重嵌、不必重抽）。wiki 行会在 load_all 时由
       reindex_missing_pages 自动回灌。返回 True=已重置。"""
    import shutil
    progress_files = (C.META_EMBEDDED, C.STATE / "embedded_keys.txt")
    staged = []
    try:
        # 先把进度文件可逆地挪走。若 drop_table 失败，原样放回；绝不留下
        # “旧表仍在但进度已删”的半切换状态。
        stamp = f"{os.getpid()}-{int(time.time() * 1000)}"
        for f in progress_files:
            if f.exists():
                tmp = f.with_name(f.name + f".backend-switch-{stamp}")
                shutil.move(str(f), str(tmp))
                staged.append((f, tmp))
        import lancedb
        db = lancedb.connect(str(C.LANCEDB_DIR))
        if C.TABLE_NAME in db.table_names():
            db.drop_table(C.TABLE_NAME)   # meta+chunk+wiki 行全删，下次 index_semantic 以 overwrite 重建
        R.STATE["ready"] = False          # 表已删，检索先返回未就绪，别拿到半截结果
        try:                              # 清 manifest.backend（旧值已失效，等 index_semantic 写新值）
            if C.INDEX_MANIFEST.exists():
                import atomic_io as AIO
                man = json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8"))
                man.pop("backend", None)
                man.pop("embedding_identity", None)
                AIO.atomic_write_json(C.INDEX_MANIFEST, man, indent=2)
        except Exception as e:
            log_error("reset vectors manifest", repr(e))
        for _, tmp in staged:
            try:
                tmp.unlink(missing_ok=True)
            except Exception as e:
                log_error("reset vectors cleanup", repr(e))
        return True
    except Exception as e:
        log_error("reset vectors for reembed", repr(e), traceback.format_exc())
        for original, tmp in reversed(staged):
            try:
                if tmp.exists() and not original.exists():
                    shutil.move(str(tmp), str(original))
            except Exception as restore_error:
                log_error("reset vectors rollback", repr(restore_error), traceback.format_exc())
        return False


def _reset_index_full():
    """『清空并重建』：把全部索引产物移到一个可恢复的 stash + drop 向量表，让下次「更新知识库」
       从头重建。重建时题录会重新**去重**（合并「已深索、在现有库上删不掉」的重复副本）、并按
       「只导入有全文附件」严格重新导入。
       **只清索引产物**，明确**保留**：综述 wiki / 收藏夹分类 / 期刊分级 / 检索摘要 SAC /
       页码映射 pagemap / 设置 / 0_Agent 工作区（人写的、花过 API 钱的、或重解析 PDF 很贵的）。
       stash 里放的是纯文件产物（chunks/extracted/bm25/state/manifest），重建确认无误后用户可删；
       向量表是 drop（不入 stash，本就要弃）——所以调用前 UI 会强烈建议先备份。
       返回 {ok, stash, moved, dropped_table, failed}。调用方须先确认没有在建索引（占 running 锁）。"""
    import shutil
    home = C.DATA.parent
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stash = home / f"_reset_index_backup_{stamp}"
    # 先置未就绪 + 释放内存里的索引句柄，免得 Windows 下移动/删除被占用（bm25 可能 mmap、表句柄占 lancedb）
    R.STATE["ready"] = False
    for k in ("tbl", "row_count", "records", "bm25", "bm25_ids", "meta_bm25", "meta_ids"):
        R.M.pop(k, None)
    try:
        import gc; gc.collect()
    except Exception:
        pass
    # ① 把纯文件索引产物移到 stash（可恢复）。只移这些——绝不碰 wiki/categories/summaries/pagemap/meta/settings
    moved, failed = [], []
    for src, name in [(C.CHUNKS, "chunks"), (C.EXTRACTED, "extracted"),
                      (C.BM25_DIR, "bm25"), (C.BM25_META_DIR, "bm25_meta"),
                      (C.STATE, "state"), (C.INDEX_MANIFEST, "index_manifest.json")]:
        if not src.exists():
            continue
        try:
            dst = stash / "data" / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append(name)
        except Exception as e:
            failed.append(f"{name}: {e}")
            log_error("reset move", f"{name}: {e!r}", traceback.format_exc())
    # ② drop 向量表（LanceDB API 自己处理句柄；表在重建的 semantic 阶段以 mode=overwrite 重造，
    #    wiki 行由 load_all→reindex_missing_pages 从磁盘 markdown 回灌）
    dropped = False
    try:
        import lancedb
        db = lancedb.connect(str(C.LANCEDB_DIR))
        if C.TABLE_NAME in db.table_names():
            db.drop_table(C.TABLE_NAME)
            dropped = True
    except Exception as e:
        failed.append(f"drop_table: {e}")
        log_error("reset drop_table", repr(e), traceback.format_exc())
    # ③ 重建空目录（server 进程不会再跑 config 的 mkdir；留空目录免得后续写入撞到缺目录）
    for d in (C.EXTRACTED, C.CHUNKS, C.BM25_DIR, C.BM25_META_DIR, C.STATE, C.LANCEDB_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    # ④ 刷新内存索引状态 → 未建库/待重建（表没了、bm25_meta 没了 → load_all 落到「未建库」）
    try:
        R.load_all()
    except Exception as e:
        log_error("reset reload", repr(e), traceback.format_exc())
    return {"ok": not failed, "stash": str(stash), "moved": moved,
            "dropped_table": dropped, "failed": failed}


class ResetIndexQ(BaseModel):
    confirm: bool = False

@app.post("/index/reset")
def index_reset(q: ResetIndexQ = None):
    """『清空并重建』索引：清索引产物（保留 wiki/分类/SAC/分级/设置/Agent 工作区），供从头重建。
       destructive——须 confirm=true。忙时拒绝。见 _reset_index_full。"""
    if not (q and q.confirm):
        return {"ok": False, "need_confirm": True}
    with _BUILD_LOCK:
        busy = _maintenance_busy_locked()
        if busy:
            return {"ok": False, "busy": True, "msg": busy}
        BUILD["running"] = True; BUILD["stage"] = "reset"   # 占位防清空途中有 build 抢锁
    try:
        r = _reset_index_full()
    finally:
        with _BUILD_LOCK:
            BUILD["running"] = False; BUILD["stage"] = ""
    if r.get("ok"):
        r["msg"] = ("索引已清空（旧的提取/切块/向量已移到 " + r["stash"] + "，确认重建无误后可自行删除）。"
                    "下一步：① 点顶栏『⟳ 更新知识库』重建题录+语义层（会自动去重、按只导入有全文附件重新导入）；"
                    "② 完成后到首页或『浏览』点『深索全部』重新深索。")
    else:
        r["msg"] = "清空未完全成功（详见 failed）。可重启应用后重试；已移走的产物在 " + r.get("stash", "") + "。"
    return r

@app.post("/setup/backend")
def setup_backend(q: BackendQ):
    """保存检索引擎后端选择（本地/SiliconFlow API）。高级设置仍兼容同时提供嵌入与重排的服务。
       引擎（后端 或 嵌入模型）变化且已有向量时：清进度+删表，让随后的重建用新引擎【全量】重嵌，
       避免新旧两套向量在同一张表里混用、dense 召回静默劣化（此前只发一句 warn、实际增量根本不重嵌）。"""
    import settings as S
    old = S.load()
    old_backend = old.get("backend")
    target_backend = "api" if q.backend == "api" else "local"
    patch = {"backend": target_backend}
    api = {}
    if q.base: api["base"] = q.base
    if q.key is not None: api["key"] = q.key
    if q.embed_model: api["embed_model"] = q.embed_model
    if q.rerank_model: api["rerank_model"] = q.rerank_model
    if api: patch["api"] = api
    old_api = old.get("api") or {}
    candidate = json.loads(json.dumps(old))
    candidate["backend"] = target_backend
    candidate_api = candidate.setdefault("api", {})
    candidate_api.update(api)
    # 引擎变化 = 后端切换，或 API 模式下换了嵌入模型（维度可能不同，查询向量与表维度不符会直接报错）
    engine_changed = S.embedding_identity(old) != S.embedding_identity(candidate)
    has_vectors = C.META_EMBEDDED.exists() or R.STATE.get("mode") == "full"
    reembed, had_deep, warn = False, 0, None
    with _BUILD_LOCK:
        busy = _maintenance_busy_locked()
        if busy:
            return {"ok": False, "busy": True, "msg": busy}
        BUILD["running"] = True; BUILD["stage"] = "backend_switch"
    try:
        if engine_changed and has_vectors:
            try:
                had_deep = len(_deep_keys())
            except Exception:
                had_deep = 0
            reembed = _reset_vectors_for_reembed()
            if not reembed:
                return {"ok": False, "backend": old_backend, "reembed": False,
                        "msg": "旧向量未能安全清理，检索引擎设置未更改。请重启后重试。"}
            warn = "检索引擎已切换：旧向量已清除，请重建索引以用新引擎全量重嵌。"
        st = S.save(patch)
    finally:
        with _BUILD_LOCK:
            BUILD["running"] = False; BUILD["stage"] = ""
    return {"ok": True, "backend": st.get("backend"), "reembed": reembed, "had_deep": had_deep,
            "api_key_set": bool((st.get("api") or {}).get("key")), "warn": warn}

@app.post("/setup/test_api")
def setup_test_api(q: BackendQ):
    """用一小段文本测试 API：嵌入 + 重排是否可用，返回向量维度/延迟。"""
    import time as _t
    from embedder import APIEmbedder
    from reranker import APIReranker
    import settings as S
    a = S.api_conf()
    base = q.base or a.get("base"); key = q.key if q.key is not None else a.get("key", "")
    em = q.embed_model or a.get("embed_model", "BAAI/bge-m3")
    rm = q.rerank_model or a.get("rerank_model", "BAAI/bge-reranker-v2-m3")
    if not key:
        # 诊断接口：测试“失败”不是 HTTP 错误，返回 200 + ok:false，让前端 jpost 能读到 msg
        # （否则前端只会显示无意义的“/setup/test_api 400”，真实原因被吞）。
        return JSONResponse({"ok": False, "msg": "未填 API key"}, status_code=200)
    try:
        t0 = _t.time()
        v = APIEmbedder(base, key, em).encode(["测试：涉罪未成年人分流转处"])
        sc = APIReranker(base, key, rm).scores("未成年人分流", ["涉罪未成年人分流转处", "无关文本"])
        return {"ok": True, "dim": int(v.shape[1]), "rerank_ok": len(sc) == 2,
                "latency_ms": int((_t.time() - t0) * 1000)}
    except Exception as e:
        return JSONResponse({"ok": False, "msg": f"API 测试失败：{e}"}, status_code=200)

class SacQ(BaseModel):
    enabled: Optional[bool] = None
    generator: Optional[str] = None       # K2：server（服务端用API Key）| agent（交给Agent）| off（不生成）
    source: Optional[str] = None          # reuse（复用 SiliconFlow 检索 Key）| custom（另选文本生成厂商）
    provider: Optional[str] = None
    base: Optional[str] = None
    key: Optional[str] = None
    model: Optional[str] = None

@app.get("/setup/sac")
def get_sac():
    import settings as S, sac as SAC
    sc = S.sac_conf()
    api = S.api_conf()
    reuse_ready = bool(api.get("key") and "siliconflow" in (api.get("base") or "").lower())
    return {"enabled": bool(sc.get("enabled")), "generator": sc.get("generator"),
            "source": sc.get("source"), "provider": sc.get("provider"),
            "base": sc.get("base"), "model": sc.get("model"),
            "key_set": bool(sc.get("key")), "key_last4": _last4(sc.get("key")),   # K3 掩码
            "reuse_ready": reuse_ready, "reuse_key_last4": _last4(api.get("key")),
            "reuse_model": S.DEFAULT["sac"]["model"],
            "effective_ready": SAC.enabled()}

@app.post("/setup/sac")
def setup_sac(q: SacQ):
    """配置检索摘要生成方，以及 PaperPiggy 自动生成所用的明确凭据来源。"""
    import settings as S, sac as SAC
    patch = {}
    if q.generator in ("server", "agent", "off"):
        patch["generator"] = q.generator
        patch["enabled"] = (q.generator == "server")     # 与旧 enabled 同步（向后兼容读 enabled 的代码）
    elif q.enabled is not None:                           # 老前端只传 enabled 时的兼容路径
        patch["enabled"] = bool(q.enabled)
        patch["generator"] = "server" if q.enabled else "off"
    if q.source in ("reuse", "custom"):
        patch["source"] = q.source
    if q.provider is not None:
        patch["provider"] = q.provider
    # BF契约3：判空一律用 is not None——空字符串=用户清空该项要落盘；
    # 旧的 if q.base 会把"清空 base/model"静默吞掉（前端 base/model 每次都发，key 仅 dirty 才发）。
    if q.base is not None: patch["base"] = q.base
    if q.key is not None: patch["key"] = q.key
    if q.model is not None: patch["model"] = q.model
    S.save({"sac": patch})
    return {"ok": True, **get_sac()}


@app.post("/setup/test_sac")
def test_sac():
    """显式测试“其他 AI 厂商”摘要配置；只发起一次很短的文本生成调用。"""
    import settings as S, sac as SAC
    sc = S.sac_conf()
    if sc.get("source") != "custom":
        return JSONResponse({"ok": False, "msg": "当前选择的是复用 SiliconFlow，无需单独测试摘要模型。"}, status_code=200)
    conf = SAC._conf()
    if not conf.get("key"):
        return JSONResponse({"ok": False, "msg": "请先填写所选 AI 厂商的 API Key。"}, status_code=200)
    if not conf.get("base") or not conf.get("model"):
        return JSONResponse({"ok": False, "msg": "请检查服务商、Base URL 和模型名。"}, status_code=200)
    try:
        t0 = time.time()
        sample = L.chat_once(
            [{"role": "system", "content": "你是学术摘要测试器。只输出一段约80字中文摘要。"},
             {"role": "user", "content": "样本文献研究程序正义与制度信任，采用访谈和案例比较，结论强调参与、尊重与理由说明。"}],
            conf.get("base"), conf.get("key"), conf.get("model"), max_tokens=180, temperature=0.1, timeout=45,
        )
        if not str(sample or "").strip():
            return JSONResponse({"ok": False, "msg": "模型返回了空内容，请检查模型名。"}, status_code=200)
        return {"ok": True, "latency_ms": int((time.time() - t0) * 1000), "preview": str(sample).strip()[:180]}
    except Exception as e:
        return JSONResponse({"ok": False, "msg": f"摘要模型测试失败：{e}"}, status_code=200)

# ── 期刊分级学科（整库锁定单学科；journal_grading 期刊权重引擎用）──
class DiscQ(BaseModel):
    discipline: Optional[str] = None

@app.get("/setup/discipline")
def get_discipline():
    """当前锁定学科 + 可选学科清单。娱乐命名只做显示别名，不复制规则配置。"""
    import settings as S
    import grading_svc as GS
    cur = S.discipline()
    items = []
    try:
        import journal_grading as JG
        for did, meta in JG.load_data().disciplines().items():
            items.append({"id": did, "name": meta.get("name", did),
                          "personal": did.endswith("_personal"),
                          "band_names": {b: GS.band_name(b, did) for b in GS.BAND_RANK}})
        if any(x["id"] == "law_personal" for x in items):
            items.append({
                "id": "law_personal_fun", "name": "法学（开发者增强：夯到拉）",
                "personal": True,
                "band_names": {b: GS.band_name(b, "law_personal_fun") for b in GS.BAND_RANK},
                "notice": "仅供娱乐：与“法学（开发者增强）”使用完全相同的目录、权重、排序、缓存和手动改档规则，只改变四档显示名。",
                "alias_of": "law_personal",
            })
    except Exception:
        items = [{"id": cur, "name": cur, "personal": cur.endswith("_personal"),
                  "band_names": {b: GS.band_name(b, cur) for b in GS.BAND_RANK}}]
    current_meta = next((x for x in items if x["id"] == cur), items[0] if items else {})
    return {"current": cur, "disciplines": items,
            "band_names": current_meta.get("band_names", {}),
            "notice": current_meta.get("notice", "")}

@app.post("/setup/discipline")
def setup_discipline(q: DiscQ):
    """切换整库锁定学科。检索期动态读设置——保存后下次检索即生效，无需重建索引。
       并后台预热新学科的分级分布缓存，让库总览/浏览稍后刷新即见新口径（不阻塞本请求）。"""
    import settings as S
    if q.discipline:
        allowed = {x.get("id") for x in get_discipline().get("disciplines", [])}
        if q.discipline not in allowed:
            return JSONResponse({"detail": f"未知学科：{q.discipline}"}, status_code=400)
        S.save({"journal_discipline": q.discipline})
        try:
            import grading_svc as GS
            GS.warm_async(_load_papers())
        except Exception as e:
            log_error("discipline warm", repr(e))
    return {"ok": True, "current": S.discipline()}


class GradingMappingQ(BaseModel):
    mapping_id: str
    band: Optional[str] = None


@app.post("/grading/mapping")
def set_grading_mapping(q: GradingMappingQ):
    """调整当前学科的一项目录/性质映射；空 band 恢复自动，客观目录与客观标签不变。"""
    try:
        import grading_svc as GS
        result = GS.set_mapping_override(q.mapping_id.strip(), (q.band or "").strip() or None)
        GS.warm_async(_load_papers())
        return {"ok": True, **result}
    except ValueError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("grading mapping", repr(e), traceback.format_exc())
        return JSONResponse({"detail": f"保存映射失败：{e}"}, status_code=500)


@app.post("/grading/mapping/reset")
def reset_grading_mappings():
    """恢复当前学科的全部出厂映射；不改索引、客观标签或单篇手动改档。"""
    try:
        import grading_svc as GS
        result = GS.clear_mapping_overrides()
        GS.warm_async(_load_papers())
        return {"ok": True, **result}
    except Exception as e:
        log_error("grading mapping reset", repr(e), traceback.format_exc())
        return JSONResponse({"detail": f"恢复默认失败：{e}"}, status_code=500)


@app.get("/grading/catalogs")
def grading_catalogs(discipline: Optional[str] = None):
    """查询各客观期刊目录的届期版本、官方来源、检查日期与当前学科启用状态。"""
    try:
        import grading_svc as GS
        summary = GS.catalog_registry_summary(discipline)
        return {"ok": True, **summary}
    except Exception as e:
        log_error("grading catalogs", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.post("/setup/reset")
def setup_reset():
    """设置页「恢复默认」：settings.json 覆盖为默认（清 API/SAC key、学科回标准法学、后端回本地、
       检索组件空闲释放回到 10 分钟）。
       浏览器里的对话 LLM key 存 localStorage，由前端另清。"""
    import settings as S
    old = S.load()
    has_vectors = C.META_EMBEDDED.exists() or R.STATE.get("mode") == "full"
    with _BUILD_LOCK:
        busy = _maintenance_busy_locked()
        if busy:
            return {"ok": False, "busy": True, "msg": busy}
        BUILD["running"] = True; BUILD["stage"] = "settings_reset"
    try:
        if old.get("backend", "local") != "local" and has_vectors:
            if not _reset_vectors_for_reembed():
                return {"ok": False, "msg": "旧向量未能安全清理，设置没有恢复默认。请重启后重试。"}
        st = S.reset()
    finally:
        with _BUILD_LOCK:
            BUILD["running"] = False; BUILD["stage"] = ""
    R.release_retrieval_if_idle(0, force=True)
    return {"ok": True, "backend": st.get("backend"), "discipline": st.get("journal_discipline")}

@app.get("/setup/models_status")
def setup_models_status():
    """本地模型是否齐全（供本地模式的下载步骤判断）。"""
    try:
        import models_bootstrap as MB
        miss = MB.missing_models()
        return {"present": not miss, "missing": miss}
    except Exception as e:
        log_error("setup/models_status", repr(e))
        return {"present": False, "missing": ["bge-m3-onnx", "bge-reranker-v2-m3-onnx"], "err": str(e)}

@app.post("/setup/download_models")
def setup_download_models():
    """本地模式：从云端下载缺失模型，SSE 汇报进度。"""
    import models_bootstrap as MB
    def gen():
        q = []
        def cb(name, done, total, phase):
            q.append({"name": name, "done": done, "total": total, "phase": phase})
        import threading
        state = {"done": False, "ok": False, "msg": ""}
        def work():
            try:
                ok, msg = MB.ensure_models(progress_cb=cb, log=lambda *a: None)
                state["ok"], state["msg"] = ok, msg
            except Exception as e:
                state["ok"], state["msg"] = False, str(e)
                log_error("download_models", repr(e))
            state["done"] = True
        th = threading.Thread(target=work, daemon=True); th.start()
        while not state["done"] or q:
            if q:
                yield "data: " + json.dumps(q.pop(0), ensure_ascii=False) + "\n\n"
            else:
                time.sleep(0.15)
                yield ": keepalive\n\n"
        yield "data: " + json.dumps({"final": True, "ok": state["ok"], "msg": state["msg"]}, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")

@app.get("/index/status")
def index_status():
    manifest = json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8")) if C.INDEX_MANIFEST.exists() else {}
    # BF33：去重计数——标记文件出现重复行时 len(split()) 虚高，与 /health 的 _deep_keys()（set）口径不一
    ek = C.STATE / "embedded_keys.txt"
    deep_set = set(ek.read_text(encoding="utf-8").split()) if ek.exists() else set()
    deep = len(deep_set)
    # 深索摘要（SAC）覆盖：已深索里多少篇有检索摘要（同 safe_name(stem) 口径）
    summary_coverage = _summary_coverage(deep_set)
    sac_done = summary_coverage["done"]
    sac_invalid = summary_coverage["invalid"]
    sac_missing = summary_coverage["missing"]
    # 去重计数（与 deep/_deep_keys() 同口径）：标记文件出现重复行时 len(split()) 会虚高，
    # 前端据 meta_done<papers 判断语义层是否待完成，虚高到 ≥papers 会误隐藏「正在提升检索质量」提示。
    meta_done = len(set(C.META_EMBEDDED.read_text(encoding="utf-8").split())) if C.META_EMBEDDED.exists() else 0
    extract_counts = _deep_extract_counts()
    # 旧字段保留给旧前端：语义改为“当前无法进入深索的终态”，不再谎称全是扫描件。
    deep_no_text = sum(extract_counts.get(s, 0)
                       for s in ("missing_pdf", "invalid_pdf", "missing_file",
                                 "invalid_file", "ocr_failed"))
    with _Q_LOCK:
        q_pending_keys = list(QUEUE["pending"])
        q_inflight_keys = list(QUEUE["in_flight"])
        q_pending = len(q_pending_keys); q_inflight = len(q_inflight_keys)
    return {
        "mode": R.STATE.get("mode"), "ready": R.STATE.get("ready", False),
        "light_done": manifest.get("light_done", False), "source": manifest.get("source"),
        "papers": manifest.get("papers", 0),
        "with_fulltext": manifest.get("with_fulltext", manifest.get("with_pdf", 0)),
        "with_pdf": manifest.get("with_pdf", 0),
        "by_fulltext_format": manifest.get("by_fulltext_format", {}),
        "meta_done": meta_done, "deep_done": deep, "deep_no_text": deep_no_text,
        "extract_status_counts": extract_counts,
        "ocr_pending": extract_counts.get("ocr_pending", 0),
        "ocr_failed": extract_counts.get("ocr_failed", 0),
        "missing_pdf": extract_counts.get("missing_pdf", 0),
        "invalid_pdf": extract_counts.get("invalid_pdf", 0),
        "missing_file": extract_counts.get("missing_file", 0),
        "invalid_file": extract_counts.get("invalid_file", 0),
        "ok_text": extract_counts.get("ok_text", 0),
        # 深索摘要（SAC）：sac_done=已深索且有摘要的篇数；sac_generator=生成方(off/agent/server)；
        # sac_backfill=补生成摘要后台任务的实时进度（前端据此显示进度/禁用重复触发）。
        "sac_done": sac_done, "sac_invalid": sac_invalid, "sac_missing": sac_missing,
        "sac_missing_statutes": summary_coverage["missing_statutes"],
        "sac_generator": _sac_generator(), "sac_backfill": dict(BACKFILL),
        "building": BUILD["running"], "stage": BUILD["stage"], "log": BUILD["log"][-40:],
        "queue_pending": q_pending, "queue_in_flight": q_inflight,
        "pending_keys": q_pending_keys, "in_flight_keys": q_inflight_keys,
        # BF14：cancelled=本次构建是否被 /build/cancel 取消；rc=上次构建子进程退出码（未结束为 null）。
        # 前端据此把「取消后仍显示构建中/误报完成」纠正为真实终态。
        "cancelled": bool(BUILD.get("cancelled")), "rc": BUILD.get("rc"),
        "auto_last": AUTO.get("last_result"),   # 上次自动增量更新的结果（成功/失败/无），前端可展示
    }


@app.get("/maintenance/audit")
def maintenance_audit(include_all_suggestions: bool = False, space: str = "default"):
    """Agent 全量维护的统一只读入口（支持多空间自整理与安全扫描）。"""
    import maintenance as MT
    idx = index_status()
    try:
        sig = inspect.signature(MT.audit_all)
        kwargs = {}
        if "include_all_suggestions" in sig.parameters:
            kwargs["include_all_suggestions"] = bool(include_all_suggestions)
        if "space_id" in sig.parameters:
            kwargs["space_id"] = str(space or "default")
        return MT.audit_all(idx, **kwargs)
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception:
        pass
    return MT.audit_all(idx)


class OptimizeVectorsQ(BaseModel):
    cleanup_older_than_minutes: int = 0


@app.post("/maintenance/optimize_vectors")
def maintenance_optimize_vectors(q: Optional[OptimizeVectorsQ] = None):
    """受 _BUILD_LOCK 与备份状态保护的向量库压缩与标量索引治理入口。"""
    if not _BUILD_LOCK.acquire(blocking=False):
        return JSONResponse(
            {"ok": False, "busy": True, "detail": "已有建库或索引维护任务在运行，请等它结束后再试。"},
            status_code=409,
        )
    try:
        busy = _maintenance_busy_locked()
        if busy:
            return JSONResponse({"ok": False, "busy": True, "detail": busy}, status_code=409)
        try:
            BUILD["running"] = True
            BUILD["stage"] = "optimize_vectors"
            BUILD["started"] = time.time()
            BUILD["rc"] = None
            BUILD["cancelled"] = False
        except Exception as e:
            return JSONResponse({"ok": False, "busy": True, "detail": str(e)}, status_code=409)
    finally:
        _BUILD_LOCK.release()

    cleanup_mins = max(0, int((q.cleanup_older_than_minutes if q is not None else 0) or 0))
    try:
        import maintenance as MT
        res = MT.optimize_vector_store(cleanup_older_than_minutes=cleanup_mins)
        if isinstance(res, dict) and res.get("busy"):
            return JSONResponse(res, status_code=409)
        if isinstance(res, dict) and not res.get("ok", True):
            return JSONResponse(res, status_code=500)
        return res
    except Exception as e:
        log_error("maintenance/optimize_vectors", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=500)
    finally:
        with _BUILD_LOCK:
            BUILD["running"] = False
            BUILD["stage"] = ""
        try:
            _drain_post_build_tasks()
        except Exception as e:
            log_error("optimize_vectors drain", repr(e))

@app.get("/stats")
def stats_ep():
    if not C.STATS_CACHE.exists():
        return JSONResponse({"error": "尚未建立索引"}, status_code=404)
    s = json.loads(C.STATS_CACHE.read_text(encoding="utf-8"))
    # 深索数以实时 embedded_keys.txt 为准：stats_cache 在建 L 档时算，深索后不重算→会偏旧
    ek = C.STATE / "embedded_keys.txt"
    if ek.exists() and isinstance(s.get("coverage"), dict):
        # BF33：去重计数——重复行会让「已深索 N 篇」虚高甚至超过总篇数
        dk = _deep_keys()
        s["coverage"]["deep_indexed"] = len(dk)
        s["coverage"]["sac_indexed"] = len(dk & _summary_keys())   # 已深索里有检索摘要的篇数
    # 最近入库补全文状态（供前端三态深索按钮）
    try:
        pap = _load_papers(); deepk = _deep_keys()
        for r in s.get("recent", []):
            p = pap.get(r.get("key"))
            r["has_pdf"] = bool(p.get("has_pdf")) if p else False
            r["has_fulltext"] = bool(p.get("has_fulltext")) if p else False
            r["fulltext_format"] = p.get("fulltext_format", "") if p else ""
            r["deep"] = is_deep(r.get("key"), deepk)
    except Exception as e:
        # BF18：静默 pass 会把 papers.jsonl 损坏等真故障吞成「最近入库按钮不对」，至少记一笔
        log_error("stats recent enrich", repr(e))
    # F38-B：期刊分级分布按当前锁定学科现算（命中缓存则替换 by_tier/by_journal；
    # 未命中则后台预热、本次先返回建库时的旧分布并标 grading_pending，前端稍后刷新）。
    try:
        import grading_svc as GS
        import settings as _S
        s["grading_discipline"] = _S.discipline()
        try:                                          # F3：概览显示中文学科名
            import journal_grading as JG
            s["grading_discipline_name"] = (
                "法学（开发者增强：夯到拉）" if _S.discipline() == "law_personal_fun"
                else JG.load_data().disciplines().get(
                    _S.discipline(), {}).get("name", _S.discipline())
            )
        except Exception:
            s["grading_discipline_name"] = _S.discipline()
        dist = GS.weight_dist(_load_papers())
        if dist:
            s["by_tier"], s["by_journal"] = dist
            s["grading_pending"] = False
        else:
            s["grading_pending"] = True
        s["grading_overview"] = GS.overview(_load_papers(), compute=False)
    except Exception as e:
        log_error("stats grading", repr(e))
    # EN-W1：附 wiki 体检摘要（契约3：{"issues":int,"checked_at":str}）。
    # 读 data/state/wiki_lint.json（由自动更新循环保鲜）；文件不存在/损坏则不带该键。
    try:
        lf = C.STATE / "wiki_lint.json"
        if lf.exists():
            d = json.loads(lf.read_text(encoding="utf-8"))
            s["wiki_lint"] = {"issues": int(d.get("issues", 0)),
                              "checked_at": str(d.get("checked_at", ""))}
    except Exception as e:
        log_error("stats wiki_lint", repr(e))
    return s

# ── 浏览：收藏夹 + 推荐「值得读」──────────────────────────
_PC = {"data": None, "mtime": 0}
def _load_papers():
    if not C.PAPERS_JSONL.exists():
        return {}
    mt = C.PAPERS_JSONL.stat().st_mtime
    if _PC["data"] is None or _PC["mtime"] != mt:
        d = {}
        for line in open(C.PAPERS_JSONL, encoding="utf-8"):
            if line.strip():
                p = DF.normalize_record(json.loads(line)); d[p["key"]] = p
        _PC["data"] = d; _PC["mtime"] = mt
    return _PC["data"]

def _load_cats():
    f = C.CATEGORIES_DIR / "zotero_collections.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"tree": [], "by_collection": {}, "by_key": {}}

def _deep_keys():
    ek = C.STATE / "embedded_keys.txt"
    return set(ek.read_text(encoding="utf-8").split()) if ek.exists() else set()

def _deep_extract_items():
    """逐篇 PDF 提取状态。读失败时退空，不影响检索主链。"""
    try:
        import deep_extract_status as DES
        return DES.load_items()
    except Exception:
        return {}


def _deep_extract_counts(items=None, deep_keys=None, papers=None):
    """统计逐篇提取状态分布；与 _extract_record() 同口径折算早于 deep_extract_status.json 的历史深索篇目。"""
    try:
        import deep_extract_status as DES
        raw_items = _deep_extract_items() if items is None else items
        counts = DES.counts(raw_items)
        # 显式仅传 items 且未传 deep_keys 时保持纯统计语义（兼容既有单测直接传原始 items 字典）
        if items is not None and deep_keys is None:
            return counts
        dk = _deep_keys() if deep_keys is None else set(deep_keys)
        if not dk:
            return counts
        p_map = _load_papers() if papers is None else papers
        stem_fmt = {}
        for k, p in (p_map or {}).items():
            if not isinstance(p, dict):
                continue
            st = str(p.get("stem") or T.safe_name(k))
            fmt = str(p.get("fulltext_format") or ("pdf" if p.get("has_pdf") else "")).strip().lower()
            if st and fmt:
                stem_fmt[st] = fmt
        for stem in dk:
            rec = raw_items.get(str(stem))
            if isinstance(rec, dict) and rec.get("status"):
                continue
            fmt = stem_fmt.get(str(stem), "pdf")
            bucket = "ok_text" if (fmt and fmt != "pdf") else "ok_native"
            counts[bucket] = int(counts.get(bucket, 0)) + 1
        return counts
    except Exception:
        return {}


def _extract_record(stem, items=None, legacy_deep=False, fulltext_format=""):
    """返回一篇的有效提取状态，并兼容 OCR 状态文件出现前的深索记录。

    旧版提取器还没有本地 OCR：能成功进入 ``embedded_keys.txt`` 的正文只能来自
    PDF 原生文字层（或非 PDF 文本格式）。因此，已深索但 sidecar 无记录的旧文献
    按与 _deep_extract_counts 同一口径视为 ``ok_native`` / ``ok_text``。
    """
    rec = (items if items is not None else _deep_extract_items()).get(str(stem), {})
    if isinstance(rec, dict) and rec.get("status"):
        return dict(rec)
    if legacy_deep:
        fmt = str(fulltext_format or "").strip().lower()
        return {"status": "ok_text" if (fmt and fmt != "pdf") else "ok_native", "legacy_inferred": True}
    return {}


def _browse_filter_matches(name, isdeep, extract_rec, has_summary, summary_invalid):
    """浏览页状态筛选的单一口径；下拉计数和实际过滤必须共用。"""
    if not name:
        return True
    if name == "yes":
        return isdeep
    if name == "no":
        return not isdeep
    if name == "ocr":
        return extract_rec.get("status") == "ok_ocr"
    if name == "native":
        return extract_rec.get("status") == "ok_native"
    if name == "summary_yes":
        return has_summary
    if name == "summary_invalid":
        return summary_invalid
    if name == "summary_no":
        return isdeep and not has_summary and not summary_invalid
    return True


def _deep_no_text_keys():
    """兼容旧调用名：返回当前不可自动继续深索的提取终态。

    ocr_pending 不在这里——它必须能重新进入 extract，自动执行本地 OCR。
    """
    items = _deep_extract_items()
    blocked = {stem for stem, rec in items.items()
               if rec.get("status") in ("missing_pdf", "invalid_pdf", "missing_file",
                                        "invalid_file", "ocr_failed")}
    # 尚未迁移的极端情况仍尊重旧标记；正常启动会先 reconcile_legacy。
    nt = C.STATE / "deep_no_text.txt"
    if nt.exists() and not items:
        blocked.update(nt.read_text(encoding="utf-8").split())
    return blocked

def _summary_keys():
    """已生成且通过质量检查的检索摘要 stem 集合，与 embedded_keys.txt 同口径。
       用来统计「已深索里多少篇有检索摘要」= deep ∩ summary。"""
    try:
        import sac as _SAC
        return _SAC.summary_keys()
    except Exception:
        return set()

def _summary_issues():
    """异常检索摘要 {stem: reason}。只读，不在后台擅自重生成。"""
    try:
        import sac as _SAC
        return _SAC.summary_issues()
    except Exception:
        return {}

def _summary_coverage(deep_set, papers=None):
    """统一摘要统计口径；法规与普通文献都计入，因为摘要同样参与语义检索。"""
    deep_set = set(deep_set or set())
    summary_keys = _summary_keys()
    invalid_set = set(_summary_issues())
    missing_set = deep_set - summary_keys - invalid_set
    papers = _load_papers() if papers is None else papers
    statute_stems = {
        T.safe_name((p or {}).get("stem") or key)
        for key, p in (papers or {}).items()
        if (p or {}).get("itemtype") == "statute"
    }
    return {
        "done": len(deep_set & summary_keys),
        "invalid": len(deep_set & invalid_set),
        "missing": len(missing_set),
        "missing_statutes": len(missing_set & statute_stems),
    }

def _sac_generator():
    """当前深索摘要生成方（off / agent / server），供前端措辞与补生成入口判断。"""
    try:
        import settings as S
        return S.sac_conf().get("generator")
    except Exception:
        return None

def _is_siliconflow_base(base):
    """BF8 加固：判断 base_url 是否**真的**指向 SiliconFlow（按 host 精确匹配，而非子串包含）。
       旧写法 "siliconflow" in base 会把 evilsiliconflow.cn 之类的后缀伪造 base 也放行，
       导致用户填入恶意 base 时把回填的 SiliconFlow key 外发。"""
    try:
        from urllib.parse import urlsplit
        h = (urlsplit(base or "").hostname or "").lower()
    except Exception:
        return False
    return h in ("siliconflow.cn", "siliconflow.com") or h.endswith(".siliconflow.cn") or h.endswith(".siliconflow.com")


def _dedup_deep_marks():
    """BF34：深索标记文件是追加写，批次重试/进程中断会留下重复行——启动时保序去重、
       tmp+os.replace 原子重写自愈（与 BF33 的读侧去重配套，治本在此）。"""
    for f in (C.STATE / "embedded_keys.txt", C.STATE / "deep_no_text.txt", C.META_EMBEDDED):
        try:
            if not f.exists():
                continue
            lines = f.read_text(encoding="utf-8").split()
            uniq = list(dict.fromkeys(lines))          # 保序去重
            if len(uniq) < len(lines):
                import atomic_io as AIO
                AIO.atomic_write_text(f, "\n".join(uniq) + "\n")
                print(f"[server] 已清理 {len(lines) - len(uniq)} 条重复深索标记（{f.name}）", flush=True)
        except Exception as e:
            log_error("dedup deep marks", repr(e))

def _rec_score(p, g=None):
    """值得读打分：期刊权重为主 + 新近度 + 有全文附件（可深读）。
       学科感知权重(g)优先（0–1→0–10），缺则回退旧离散 tier_rank（峰值同为 ~12）。"""
    if g and g.get("weight") is not None:
        s = g["weight"] * 10.0
    else:
        s = (6 - p.get("tier_rank", 6)) * 2.0
    try:
        yr = int(p.get("year") or 0)
    except Exception:
        yr = 0
    if yr >= 2015:
        s += min(3.0, (yr - 2015) * 0.3)
    if p.get("has_fulltext"):
        s += 1.0
    return round(s, 2)

def _load_ai_topics():
    f = C.CATEGORIES_DIR / "ai_topics.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"topics": [], "by_key": {}}

# ══════════════════════════════════════════════════════════════════
#  F10/F11：自建「知识库分类」 + 分类→keys 解析 + 自动深索串行队列
# ══════════════════════════════════════════════════════════════════
import uuid
import textutil as T

def _atomic_json_write(path, obj, indent=None):
    """原子写 JSON，复用 atomic_io 唯一临时文件与瞬态锁重试；极端持久锁退化直写保不丢数据。"""
    import atomic_io as AIO
    target = Path(path)
    data = json.dumps(obj, ensure_ascii=False, indent=indent)
    try:
        AIO.atomic_write_text(target, data, encoding="utf-8", retries=6)
        return
    except PermissionError as last:
        # 重试仍失败：退化为直写目标（放弃原子性，但保证不丢数据）
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(data, encoding="utf-8")
        except Exception:
            raise last

def is_deep(key, deepk=None):
    """唯一的深索判定入口：分类文件存原始 key，embedded_keys.txt 存 safe_name(stem)。"""
    if deepk is None:
        deepk = _deep_keys()
    return T.safe_name(key) in deepk

_KBC_FILE = C.CATEGORIES_DIR / "kb_categories.json"
_KBC_LOCK = threading.Lock()
_KBC = {"data": None, "mtime": 0}

def _kbc_load():
    if not _KBC_FILE.exists():
        return {"version": 1, "categories": [], "updated_at": ""}
    mt = _KBC_FILE.stat().st_mtime
    if _KBC["data"] is None or _KBC["mtime"] != mt:
        _KBC["data"] = json.loads(_KBC_FILE.read_text(encoding="utf-8"))
        _KBC["mtime"] = mt
    return _KBC["data"]

def _kbc_save(doc):
    """原子写（对 OneDrive 占用重试）。调用方须持 _KBC_LOCK。"""
    doc["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _atomic_json_write(_KBC_FILE, doc, indent=1)
    _KBC["data"] = doc; _KBC["mtime"] = _KBC_FILE.stat().st_mtime

def _kbc_find(doc, cid):
    for c in doc["categories"]:
        if c["id"] == cid:
            return c
    return None

# ── 自动深索串行队列 ──────────────────────────────────────
_DEEP_QUEUE_FILE = C.STATE / "deep_queue.json"
_Q_LOCK = threading.Lock()
# K1：paused=深索暂停标志（不再起新批）；spp=近批「秒/篇」用于 ETA 外推；batch_start=当前批起跑时刻。
QUEUE = {"pending": [], "in_flight": [], "timer": None, "fails": 0,
         "paused": False, "spp": None, "batch_start": None}
_DEEP_BATCH = 50
_DEEP_DEBOUNCE = 4.0
_DEEP_MAX_RETRY = 3        # A3：同一批连续软失败超过此次数则暂停自动重试（避免坏 PDF/余额0 无限重试烧钱）

def _q_persist():
    """调用方须持 _Q_LOCK。"""
    try:
        _atomic_json_write(_DEEP_QUEUE_FILE, {
            "pending": QUEUE["pending"], "in_flight": QUEUE["in_flight"],
            "paused": bool(QUEUE.get("paused")),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception as e:
        log_error("deep_queue persist", repr(e))

def _q_boot():
    """startup 调用：回灌上次崩溃残留（in_flight 可能未跑完 → 回 pending，extract 幂等跳过已完成）。"""
    if _DEEP_QUEUE_FILE.exists():
        try:
            d = json.loads(_DEEP_QUEUE_FILE.read_text(encoding="utf-8"))
            QUEUE["pending"] = list(dict.fromkeys((d.get("in_flight") or []) + (d.get("pending") or [])))
            QUEUE["in_flight"] = []
            QUEUE["paused"] = bool(d.get("paused"))    # K1：恢复暂停标志（暂停态跨重启保留）
        except Exception:
            pass
    if QUEUE["pending"] and not QUEUE.get("paused"):
        _drain_deep_queue()

def _queue_keyset():
    with _Q_LOCK:
        return set(QUEUE["pending"]) | set(QUEUE["in_flight"])

def enqueue_deep(keys):
    """入队一批 raw key：剔除已深索/已在队/在跑。返回真正入队的。触发防抖排空。"""
    deepk = _deep_keys()
    with _Q_LOCK:
        have = set(QUEUE["pending"]) | set(QUEUE["in_flight"])
        newk = [k for k in keys if k not in have and not is_deep(k, deepk)]
        if newk:
            QUEUE["pending"].extend(newk); QUEUE["fails"] = 0; _q_persist()   # 新动作复位失败计数，重启自动重试
            if QUEUE["timer"]:
                QUEUE["timer"].cancel()
            QUEUE["timer"] = threading.Timer(_DEEP_DEBOUNCE, _drain_deep_queue)
            QUEUE["timer"].daemon = True; QUEUE["timer"].start()
    return newk

def _drain_deep_queue():
    """把一批 pending 转 in_flight 并起 deep build。撞锁则回滚，等 build 结束再排。"""
    with _Q_LOCK:
        QUEUE["timer"] = None
        # K1：暂停中不再起新批（正在跑的那批已在子进程里自然跑完，队列保留）。
        if BUILD["running"] or QUEUE.get("paused") or not QUEUE["pending"]:
            return
        batch = QUEUE["pending"][:_DEEP_BATCH]
        QUEUE["pending"] = QUEUE["pending"][_DEEP_BATCH:]
        QUEUE["in_flight"] = batch
        QUEUE["batch_start"] = time.time()   # K1：记本批起跑，用于 ETA「秒/篇」外推
        _q_persist()
    started = _run_build("deep", ["--scope", "keys:" + ",".join(batch)], on_done=_on_deep_done)
    if not started:
        with _Q_LOCK:
            QUEUE["pending"] = batch + QUEUE["pending"]
            QUEUE["in_flight"] = []; _q_persist()

def _on_deep_done(rc=0):
    """A3：深索子进程结束回调（收 returncode）。
       rc==0：本批已成功入库，清 in_flight、复位失败计数、继续排空后续。
       rc!=0：软失败——把 in_flight 退回 pending **队首**而非清空（否则该批 key 永久蒸发），
              在重试预算内自动重排；超预算则保留在 pending 但停自动重排，待人工/重启再试。"""
    should_drain = False
    with _Q_LOCK:
        batch = QUEUE["in_flight"]; QUEUE["in_flight"] = []
        # K1：成功批用「本批耗时/篇数」更新 seconds-per-paper 的 EMA，供 /index/queue 外推 ETA。
        if rc == 0 and batch and QUEUE.get("batch_start"):
            el = time.time() - QUEUE["batch_start"]
            spp = el / max(1, len(batch))
            prev = QUEUE.get("spp")
            QUEUE["spp"] = spp if not prev else (prev * 0.5 + spp * 0.5)
        QUEUE["batch_start"] = None
        if rc != 0 and batch:
            QUEUE["fails"] = QUEUE.get("fails", 0) + 1
            QUEUE["pending"] = batch + QUEUE["pending"]        # 退回队首，保住这批 key
            if QUEUE["fails"] <= _DEEP_MAX_RETRY:
                should_drain = True
                BUILD["log"].append(f"[deep] 本批深索失败(rc={rc})，已退回队列重试（第 {QUEUE['fails']} 次）。")
            else:
                BUILD["log"].append(f"[deep] 本批深索连续失败 {QUEUE['fails']} 次，暂停自动重试"
                                    f"（{len(batch)} 篇仍在队列，稍后可重新触发深索）。")
        else:
            QUEUE["fails"] = 0
            should_drain = bool(QUEUE["pending"])
        _q_persist()
    # EN-W2：Ingest 扳机——本批深索成功后，后台算「这批新文献影响了哪些综述页」。
    # 挂在锁外、daemon 线程里跑，绝不阻塞队列继续排空。
    if rc == 0 and batch:
        try:
            _wiki_suggest_async(batch)
        except Exception as e:
            log_error("wiki suggest (queue batch)", repr(e))
    if should_drain:
        _drain_deep_queue()

# ── EN-W2：Ingest 扳机——深索成功后自动算「新文献影响了哪些综述页」──────
# gist 三环里 Ingest 环此前为 0：新文献入库后 wiki 毫无反应，drift 就是这么积累的。
# 这里只**建议**不动手（复用 wiki_store.propose_updates：by_source 反查 + 检索同题页），
# 结果落 data/state/wiki_suggestions.json，前端/agent 拿去逐条处理或 dismiss。
_WIKI_SUGG_FILE = C.STATE / "wiki_suggestions.json"
_WIKI_SUGG_LOCK = threading.Lock()      # 读-改-写串行：深索回调与 dismiss 端点可能并发
_WIKI_SUGG_RESOLVED_MAX = 200            # 未处理项永不截断；仅已解决历史限制体积
_WIKI_SUGG_BATCH_LOG_EVERY = 20          # 长批次持续处理，只按此间隔留进度日志

def _wiki_sugg_load():
    """读建议清单（items 列表）。文件缺失/损坏退空表——建议是提示件，不值得为它报错。"""
    try:
        if _WIKI_SUGG_FILE.exists():
            d = json.loads(_WIKI_SUGG_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("items"), list):
                return d["items"]
    except Exception as e:
        log_error("wiki_suggestions load", repr(e))
    return []

def _wiki_sugg_save(items):
    """调用方须持 _WIKI_SUGG_LOCK。原子写（契约2 数据源）。"""
    pending = [x for x in items if x.get("status", "pending") == "pending"]
    resolved = [x for x in items if x.get("status", "pending") != "pending"][:_WIKI_SUGG_RESOLVED_MAX]
    _atomic_json_write(_WIKI_SUGG_FILE, {
        "items": pending + resolved,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=1)

def _wiki_suggest_batch(keys):
    """对一批新深索的 raw key 逐篇跑 propose_updates，pages 非空的追加进建议文件。
       每篇失败单独吞并记日志——一篇坏文献（题录缺失/检索异常）不能毁掉整批。"""
    keys = [k for k in dict.fromkeys(keys or []) if k]
    if not keys:
        return
    papers = _load_papers()
    updates, newpages = [], []
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    for pos, k in enumerate(keys, 1):
        try:
            r = W.propose_updates(k)
            title = (papers.get(k) or {}).get("title", "")
            pages = [{"id": a.get("id", ""), "title": a.get("title", "")}
                     for a in (r.get("affected") or []) if a.get("id")]
            if pages:
                updates.append({"key": k, "title": title, "pages": pages,
                                "kind": "update", "status": "pending", "created_at": ts})
            else:
                # A2/A3：没命中既有页 ≠ 没事做——这是「该为它新建 concept/entity 页」（wiki 空时=建首页）
                # 的信号。propose_updates 已算出提示（note=冷启动 / hints=新主题），此前被 `if pages` 丢弃，
                # 导致 wiki 只会就地修补、长不出新主题。这里保留成 new_page 建议，供 agent 决定要不要建页。
                hint = (r.get("note") or (r.get("hints") or [""])[0]
                        or "库里还没有讲这篇主题的综述页，考虑为它新建 concept / entity 页。")
                newpages.append({"key": k, "title": title, "pages": [],
                                 "kind": "new_page", "status": "pending",
                                 "hint": hint, "created_at": ts})
        except Exception as e:
            log_error(f"wiki suggest {k}", repr(e))     # 单篇失败不毁整批
        if pos % _WIKI_SUGG_BATCH_LOG_EVERY == 0:
            BUILD["log"].append(f"[wiki建议] 已分析 {pos}/{len(keys)} 篇")
            BUILD["log"] = BUILD["log"][-300:]
    found = updates + newpages          # 「更新既有页」优先在前；未处理项永不因条数上限丢失
    if not found:
        return
    with _WIKI_SUGG_LOCK:
        have = {x.get("key") for x in found}
        # 新建议在前；同 key 旧建议被顶掉（按 key 去重——同一篇重复深索只留最新一条）
        items = found + [x for x in _wiki_sugg_load() if x.get("key") not in have]
        _wiki_sugg_save(items)

def _wiki_suggest_async(keys):
    """起 daemon 线程算建议（propose_updates 含检索调用，不能在深索回调线程里同步跑）。"""
    threading.Thread(target=_wiki_suggest_batch, args=(list(keys),), daemon=True).start()

@app.get("/index/queue")
def deep_queue_status():
    """K1：深索队列/详情/ETA。items=当前在深索或在队首的若干篇 key+标题；
       eta_seconds 按近批速率外推（取不到给 null）。"""
    papers = _load_papers()
    deep_set = _deep_keys()
    deep_done = len(deep_set)
    summary_coverage = _summary_coverage(deep_set, papers)
    sac_done = summary_coverage["done"]
    sac_invalid = summary_coverage["invalid"]
    sac_missing = summary_coverage["missing"]
    manifest = json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8")) if C.INDEX_MANIFEST.exists() else {}
    with _Q_LOCK:
        pending = len(QUEUE["pending"]); in_flight = len(QUEUE["in_flight"])
        paused = bool(QUEUE.get("paused")); spp = QUEUE.get("spp")
        inflight_keys = list(QUEUE["in_flight"])
        shown = (inflight_keys + list(QUEUE["pending"]))[:8]
    items = [{"key": k, "title": (papers.get(k) or {}).get("title", "")} for k in shown]
    remaining = pending + in_flight
    eta_seconds = int(remaining * spp) if (spp and remaining) else None
    extract_counts = _deep_extract_counts()
    return {"pending": pending, "in_flight": in_flight, "paused": paused,
            "deep_done": deep_done,
            "with_fulltext": manifest.get("with_fulltext", manifest.get("with_pdf", 0)),
            "with_pdf": manifest.get("with_pdf", 0),
            "sac_done": sac_done, "sac_invalid": sac_invalid, "sac_missing": sac_missing,
            "sac_missing_statutes": summary_coverage["missing_statutes"],
            "sac_backfill": dict(BACKFILL),   # 深索摘要覆盖 + 补生成进度
            "deep_no_text": len(_deep_no_text_keys()),   # 旧前端兼容：当前不可继续的提取终态数
            "extract_status_counts": extract_counts,
            "ocr_pending": extract_counts.get("ocr_pending", 0),
            "ocr_failed": extract_counts.get("ocr_failed", 0),
            "missing_pdf": extract_counts.get("missing_pdf", 0),
            "invalid_pdf": extract_counts.get("invalid_pdf", 0),
            "missing_file": extract_counts.get("missing_file", 0),
            "invalid_file": extract_counts.get("invalid_file", 0),
            "eta_seconds": eta_seconds, "items": items,
            # 兼容旧前端字段
            "in_flight_keys": inflight_keys,
            # BF35：bulk=当前 deep 构建是整库深索(scope=all)；队列批次为 false。
            # 前端据此区分「整库深索中」与「队列批次在跑」两种进度文案。
            "bulk": bool(BUILD.get("bulk")),
            "building": BUILD["running"], "stage": BUILD["stage"]}

class DeepPauseQ(BaseModel):
    paused: bool = True

@app.post("/index/deep/pause")
def deep_pause(q: DeepPauseQ):
    """K1：置深索暂停标志。暂停后 _drain_deep_queue 不再起新批（正在跑的自然跑完），队列保留；
       恢复(paused=False)立即尝试继续排空。"""
    with _Q_LOCK:
        QUEUE["paused"] = bool(q.paused)
        _q_persist()
    if not q.paused:
        try:
            _drain_deep_queue()
        except Exception as e:
            log_error("deep resume drain", repr(e))
    return {"ok": True, "paused": bool(q.paused)}

# ── F11：分类 → keys 白名单解析 ──────────────────────────
def _resolve_category_keys(category):
    """把 category 值解析成原始 key 白名单 set；None/"" → None(不过滤)。
       前缀：kbc_（用户分类）/ topic:<id>（AI主题）/ zotero:<path>（收藏夹镜像）。未知前缀→空集(命中0，安全)。"""
    if not category:
        return None
    if category.startswith("kbc_"):
        with _KBC_LOCK:
            doc = _kbc_load(); c = _kbc_find(doc, category)
        return set(c["keys"]) if c else set()
    if category.startswith("topic:"):
        try:
            tid = int(category.split(":", 1)[1])
        except Exception:
            return set()
        ait = _load_ai_topics()
        return {k for k, v in ait.get("by_key", {}).items() if v == tid}
    if category.startswith("zotero:"):
        path = category.split(":", 1)[1]
        return set(_load_cats().get("by_collection", {}).get(path, []))
    return set()

# ── F10：知识库分类 CRUD 端点 ────────────────────────────
@app.get("/kb/categories")
def kb_categories_list():
    papers = _load_papers(); deepk = _deep_keys(); qset = _queue_keyset()
    with _KBC_LOCK:
        doc = _kbc_load()
        cats = [dict(c) for c in doc["categories"]]
    out = []
    for c in cats:
        live = [k for k in c.get("keys", []) if k in papers]
        deep = sum(1 for k in live if is_deep(k, deepk))
        nopdf = sum(1 for k in live if not papers[k].get("has_fulltext"))
        pend = sum(1 for k in live if k in qset)
        out.append({"id": c["id"], "name": c["name"], "source": c.get("source", "user"),
                    "count": len(live), "deep_count": deep, "no_pdf": nopdf,
                    "pending": pend, "updated_at": c.get("updated_at", "")})
    return {"categories": out}

class KbCatNewQ(BaseModel):
    name: str
    source: str = "user"

@app.post("/kb/categories")
def kb_cat_create(q: KbCatNewQ):
    name = (q.name or "").strip()
    if not name:
        return JSONResponse({"ok": False, "detail": "分类名不能为空"}, status_code=400)
    cid = "kbc_" + uuid.uuid4().hex[:8]
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with _KBC_LOCK:
        doc = _kbc_load()
        doc["categories"].append({"id": cid, "name": name, "source": q.source,
            "keys": [], "note": "", "created_at": now, "updated_at": now})
        _kbc_save(doc)
    return {"ok": True, "id": cid, "name": name}

class KbCatRenameQ(BaseModel):
    name: str

@app.patch("/kb/categories/{cid}")
def kb_cat_rename(cid: str, q: KbCatRenameQ):
    name = (q.name or "").strip()
    if not name:
        return JSONResponse({"ok": False, "detail": "分类名不能为空"}, status_code=400)
    with _KBC_LOCK:
        doc = _kbc_load(); c = _kbc_find(doc, cid)
        if not c:
            return JSONResponse({"ok": False, "detail": "无此分类"}, status_code=404)
        c["name"] = name; c["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _kbc_save(doc)
    return {"ok": True, "id": cid, "name": name}

@app.delete("/kb/categories/{cid}")
def kb_cat_delete(cid: str):
    with _KBC_LOCK:
        doc = _kbc_load()
        n = len(doc["categories"])
        doc["categories"] = [c for c in doc["categories"] if c["id"] != cid]
        if len(doc["categories"]) == n:
            return JSONResponse({"ok": False, "detail": "无此分类"}, status_code=404)
        _kbc_save(doc)
    return {"ok": True, "id": cid}

class KbMembersQ(BaseModel):
    keys: List[str] = []

@app.post("/kb/categories/{cid}/members")
def kb_cat_add_members(cid: str, q: KbMembersQ):
    papers = _load_papers(); deepk = _deep_keys()
    req = [k for k in dict.fromkeys(q.keys or []) if k]
    added, already = [], []
    with _KBC_LOCK:
        doc = _kbc_load(); c = _kbc_find(doc, cid)
        if not c:
            return JSONResponse({"ok": False, "detail": "无此分类"}, status_code=404)
        have = set(c["keys"])
        for k in req:
            (already if k in have else added).append(k)
        c["keys"].extend(added)
        c["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _kbc_save(doc)
    will_deep, no_pdf, already_deep = [], [], []
    for k in added:
        p = papers.get(k)
        if not p:
            continue
        if is_deep(k, deepk):
            already_deep.append(k)
        elif p.get("has_fulltext"):
            will_deep.append(k)
        else:
            no_pdf.append(k)
    queued = enqueue_deep(will_deep) if will_deep else []
    return {"ok": True, "added": added, "already": already,
            "will_deep": queued, "no_pdf": no_pdf, "already_deep": already_deep,
            "queued": len(queued)}

@app.delete("/kb/categories/{cid}/members")
def kb_cat_del_members(cid: str, q: KbMembersQ):
    rm = set(q.keys or [])
    with _KBC_LOCK:
        doc = _kbc_load(); c = _kbc_find(doc, cid)
        if not c:
            return JSONResponse({"ok": False, "detail": "无此分类"}, status_code=404)
        before = len(c["keys"])
        c["keys"] = [k for k in c["keys"] if k not in rm]
        removed = before - len(c["keys"])
        c["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _kbc_save(doc)
    return {"ok": True, "removed": removed}

def _enrich_cat_deep(cats):
    """给收藏夹树每个节点补 count_indexed（该夹+子孙里已深索的篇数，实时算）。
       深索是后置手动动作，建库时算会偏旧——故检索期用 embedded_keys.txt 现算，
       让浏览左树显示「已深索/总数」双数字，而非满屏 0（旧版只显示总数、无深索维度）。"""
    import textutil as T
    deepk = _deep_keys()
    by_col = cats.get("by_collection", {})
    def walk(n):
        direct = by_col.get(n.get("path", ""), [])
        di = sum(1 for k in direct if T.safe_name(k) in deepk)
        for c in n.get("children", []):
            di += walk(c)
        n["count_indexed"] = di
        return di
    for r in cats.get("tree", []):
        walk(r)
    return cats

@app.get("/categories")
def categories():
    return _enrich_cat_deep(_load_cats())

@app.get("/topics")
def topics():
    ait = _load_ai_topics()
    deepk = _deep_keys()   # F10：每主题补已深索数，前端显示 已深索/总篇数
    out = []
    for t in ait.get("topics", []):
        keys = t.get("keys") or []
        deep = sum(1 for k in keys if is_deep(k, deepk))
        out.append({"id": t["id"], "name": t["name"], "size": t["size"], "deep": deep,
                    "desc": t.get("desc") or ""})
    return {"topics": out}

# ── AI 主题聚类：用向量 KMeans 把已索引文献自动归类（无 LLM，簇数自适应）──
TOPICS_BUILD = {"running": False, "msg": ""}
@app.post("/topics/rebuild")
def topics_rebuild():
    """后台重跑 AI 主题聚类（build_ai_topics.py，需已建语义/深索索引）。"""
    if R.STATE.get("mode") != "full":
        return JSONResponse({"ok": False, "msg": "需先深索或建语义层（AI 主题按向量聚类，纯题录库还没有向量）", "need_index": True}, status_code=200)
    with _BUILD_LOCK:
        if TOPICS_BUILD["running"]:
            return {"ok": False, "msg": "AI 主题正在归类中，请稍候"}
        busy = _maintenance_busy_locked()
        if busy:
            return {"ok": False, "busy": True, "msg": busy}
        BUILD["running"] = True; BUILD["stage"] = "topics"
        TOPICS_BUILD["running"] = True; TOPICS_BUILD["msg"] = "归类中…"
        BUILD["started"] = time.time(); BUILD["rc"] = None; BUILD["cancelled"] = False
    def run():
        p = job = None
        try:
            env = dict(os.environ); env.pop("PYTHONUTF8", None)
            p, job = _spawn_build_process(
                [sys.executable, str(C.APP / "build_ai_topics.py")],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                creationflags=C.SUBPROC_NO_WINDOW,
                start_new_session=(sys.platform != "win32"))
            with _BUILD_LOCK:
                BUILD["proc"], BUILD["job"] = p, job
            p.communicate(timeout=900)
            BUILD["rc"] = p.returncode
            TOPICS_BUILD["msg"] = "完成" if p.returncode == 0 else f"失败(code={p.returncode})"
        except subprocess.TimeoutExpired:
            if p is not None:
                try:
                    _kill_tree(p, job)
                except Exception as e:
                    log_error("topics/rebuild timeout terminate", repr(e))
            BUILD["rc"] = -1
            TOPICS_BUILD["msg"] = "超时（15 分钟），已停止"
        except Exception as e:
            log_error("topics/rebuild", repr(e)); TOPICS_BUILD["msg"] = f"异常：{e}"
        finally:
            with _BUILD_LOCK:
                if BUILD.get("proc") is p:
                    BUILD["proc"], BUILD["job"] = None, None
                BUILD["running"] = False; BUILD["stage"] = ""
                TOPICS_BUILD["running"] = False
            _close_build_job(job)
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True}

@app.get("/topics/status")
def topics_status():
    return {"running": TOPICS_BUILD["running"], "msg": TOPICS_BUILD["msg"]}

# ── AI 抽词「找相似」：从标题抽实词做检索词（默认 AI，缺 key 退本地）──
class SimilarQ(BaseModel):
    title: str = ""
    provider: str = "siliconflow"
    base_url: str = ""
    api_key: str = ""
    model: str = ""

@app.post("/similar/keywords")
def similar_keywords(q: SimilarQ):
    """把一篇标题抽成 2-4 个检索关键词。优先 LLM（准），无 key 退本地实词。"""
    title = (q.title or "").strip()
    if not title:
        return {"ok": True, "keywords": ""}
    base, model = L.resolve(q.provider, q.base_url, q.model)
    key = q.api_key
    # BF8：key 外发守卫（仿 /chat）——检索引擎的 SiliconFlow key 只准回填给 SiliconFlow 的 base，
    # 否则用户任填一个第三方 base 就会把 key 发出去。无 key 时返回空 keywords，前端退本地分词。
    if not key and _is_siliconflow_base(base):
        try:
            import settings as S
            key = (S.api_conf() or {}).get("key", "")
        except Exception:
            key = ""
    if key:
        try:
            msgs = [{"role": "system", "content": "你是学术检索助手。把用户给的论文标题提炼成 2-4 个最核心的中文检索关键词，"
                     "用空格分隔，只输出关键词本身，不要解释、不要标点。"},
                    {"role": "user", "content": title}]
            kw = L.chat_once(msgs, base, key, model or "Qwen/Qwen2.5-7B-Instruct", temperature=0.2, timeout=30)
            kw = " ".join(re.findall(r"[一-鿿A-Za-z0-9]+", kw))[:60]
            if kw:
                return {"ok": True, "keywords": kw, "by": "ai"}
        except Exception as e:
            log_error("similar/keywords", repr(e))
    return {"ok": True, "keywords": "", "by": "none"}   # 前端据空回退本地抽词

@app.get("/similar/{key}")
def similar_vector(key: str, topk: int = 8):
    """C4/F6：真正的向量「找相似」。full 模式用该 key 已存向量（或现场 encode 其标题）在
       LanceDB 做 cosine 近邻、排除自身，results 每条结构与 /search 一致（前端复用 resultCard）。
       light 模式或取不到向量 → {ok:false}，前端回退现有 /similar/keywords 抽词法。"""
    try:
        res = R.neighbors(key, topk)
    except Exception as e:
        log_error("similar vector", repr(e))
        res = None
    if res is None:
        return {"ok": False}
    return {"ok": True, "key": key, "results": res}

# ── 综合层 wiki（答案沉淀 / 按需综述）──────────────────────────
class WikiSaveQ(BaseModel):
    query: str = ""
    answer: str
    sources: List[dict] = []      # 前端传 /chat 的 sources；服务端只认 key、重解析页级引用
    external_sources: Optional[List[Any]] = None
    model: str = ""               # generated_by（可信度审计）
    by_agent: bool = False        # 兼容旧客户端；实际身份由所用服务端入口决定

@app.post("/wiki/answer")
def wiki_answer(q: WikiSaveQ):
    """人从应用界面保存一次问答。Agent 使用独立入口，身份不再由请求字段自报。"""
    try:
        if q.external_sources:
            subject = (q.query or q.answer[:64]).strip()
            meta = W.save_research_page(
                W._answer_id(subject), "answer", "", subject, (q.answer or "").strip(),
                q.sources, generated_by=q.model, by_agent=False,
                external_sources=q.external_sources,
            )
        else:
            meta = W.save_answer(q.query, q.answer, q.sources, generated_by=q.model, by_agent=False)
        return {"ok": True, "id": meta["id"], "title": meta["title"],
                "indexed": meta.get("indexed", False), "pending_review": False,
                "n_sources": len(meta.get("sources", [])),
                "n_external_sources": len(meta.get("external_sources") or [])}
    except W.WikiWriteDenied as e:
        # 正常的写入护栏拒绝，不是故障，不进 errors.log
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except Exception as e:
        log_error("wiki/answer", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/wiki/answer/agent")
def wiki_answer_agent(q: WikiSaveQ):
    """Agent 沉淀问答；若目标页已经人工核验，只生成待审稿，不替换核验版。"""
    try:
        if q.external_sources:
            subject = (q.query or q.answer[:64]).strip()
            meta = W.save_research_page(
                W._answer_id(subject), "answer", "", subject, (q.answer or "").strip(),
                q.sources, generated_by=q.model, by_agent=True,
                external_sources=q.external_sources,
            )
        else:
            meta = W.save_answer(q.query, q.answer, q.sources, generated_by=q.model, by_agent=True)
        return {"ok": True, "id": meta["id"], "title": meta["title"],
                "indexed": meta.get("indexed", False),
                "pending_review": bool(meta.get("pending_review")),
                "verified_at": meta.get("verified_at", ""),
                "n_sources": len(meta.get("sources", [])),
                "n_external_sources": len(meta.get("external_sources") or [])}
    except W.WikiWriteDenied as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except Exception as e:
        log_error("wiki/answer/agent", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.get("/wiki/list")
def wiki_list(offset: int = 0, limit: int = 0):
    """EN-A0：分页（契约10）。offset/limit 可选；limit<=0 = 不截断（兼容旧调用方一把全拉）。
       响应新增 total=全量页数，页内字段保持不变。"""
    pages = W.list_pages()
    total = len(pages)
    off = max(0, int(offset or 0))
    lim = int(limit or 0)
    out = pages[off:off + lim] if lim > 0 else pages[off:]
    return {"pages": out, "total": total}


class WikiThemeQ(BaseModel):
    name: str = ""


class WikiThemeRenameQ(BaseModel):
    old_name: str
    new_name: str


@app.get("/wiki/themes")
def wiki_themes():
    """综述主题书架：自动分类计数 + 用户自定义主题。"""
    return W.list_themes()


@app.post("/wiki/themes")
def wiki_theme_create(q: WikiThemeQ):
    try:
        return {"ok": True, **W.create_theme(q.name)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/wiki/themes/rename")
def wiki_theme_rename(q: WikiThemeRenameQ):
    try:
        return {"ok": True, **W.rename_theme(q.old_name, q.new_name)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.delete("/wiki/themes/{name}")
def wiki_theme_delete(name: str):
    try:
        return {"ok": True, **W.delete_theme(name)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/wiki/page/{page_id}/theme")
def wiki_page_theme(page_id: str, q: WikiThemeQ):
    try:
        return {"ok": True, **W.set_page_theme(page_id, q.name)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("wiki/theme", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.get("/wiki/timeline")
def wiki_timeline(limit: int = 100):
    """EN-W3：全库时间线（契约1）。git log 解析优先，无 git 退 .history 快照目录。
       events=[{time,page_id,action,by_agent}]，新的在前；source=git|history。"""
    try:
        import wiki_vcs as V
        return V.log_events(max(1, min(int(limit or 100), 500)))
    except Exception as e:
        log_error("wiki/timeline", repr(e), traceback.format_exc())
        return {"events": [], "source": "history"}     # 时间线是展示件，失败退空不报 500

# ── EN-W2：wiki 更新建议（Ingest 扳机的消费端，契约2）──────────────
@app.get("/wiki/suggestions")
def wiki_suggestions(status: str = "pending", offset: int = 0, limit: int = 50):
    """深索扳机建议清单；未处理项支持分页且永不截断。status=all 可看解决历史。"""
    items = _wiki_sugg_load()
    if status != "all":
        items = [x for x in items if x.get("status", "pending") == status]
    offset = max(0, int(offset or 0)); limit = max(1, min(int(limit or 50), 200))
    page = items[offset:offset + limit]
    nxt = offset + len(page)
    return {"items": page, "total": len(items),
            "next_offset": nxt if nxt < len(items) else None}

class WikiSuggDismissQ(BaseModel):
    key: str

@app.post("/wiki/suggestions/dismiss")
def wiki_suggestions_dismiss(q: WikiSuggDismissQ):
    """兼容旧前端：把建议记录为用户忽略，不再静默删除审计记录。"""
    with _WIKI_SUGG_LOCK:
        items = _wiki_sugg_load()
        for x in items:
            if x.get("key") == q.key and x.get("status", "pending") == "pending":
                x.update({"status": "not_needed", "resolution": "用户在应用中忽略",
                          "reason": "用户在应用中忽略", "resolved_at": time.strftime("%Y-%m-%d %H:%M:%S")})
        _wiki_sugg_save(items)
    return {"ok": True}


class WikiSuggResolveQ(BaseModel):
    key: str
    status: str
    reason: str = ""
    related_page_ids: Optional[List[str]] = None


@app.post("/wiki/suggestions/resolve")
def wiki_suggestions_resolve(q: WikiSuggResolveQ):
    """记录 Agent 对建议的真实处理结果，不用“从队列删除”冒充完成。"""
    allowed = {"updated", "created", "not_needed", "blocked"}
    if q.status not in allowed:
        raise HTTPException(status_code=400, detail="status 必须是 updated/created/not_needed/blocked")
    if q.status in {"not_needed", "blocked"} and not q.reason.strip():
        raise HTTPException(status_code=400, detail="无需写入或阻塞时必须写明理由")
    found = False
    with _WIKI_SUGG_LOCK:
        items = _wiki_sugg_load()
        for x in items:
            if x.get("key") == q.key and x.get("status", "pending") == "pending":
                x.update({"status": q.status, "resolution": q.status,
                          "reason": q.reason.strip(),
                          "related_page_ids": list(dict.fromkeys(q.related_page_ids or [])),
                          "resolved_at": time.strftime("%Y-%m-%d %H:%M:%S")})
                found = True
                break
        _wiki_sugg_save(items)
    return {"ok": True, "found": found}

@app.get("/wiki/page/{page_id}")
def wiki_page(page_id: str, include_pending: bool = False):
    if include_pending:
        p = W.get_page(page_id, include_pending=True)
    else:
        p = W.get_page(page_id)
    if not p:
        return JSONResponse({"error": "无此综合页", "id": page_id}, status_code=404)
    try:
        from collections import Counter
        import grading_svc as GS
        papers_by_key = _load_papers()
        enriched, labels = [], Counter()
        for source in p.get("sources", []) or []:
            row = dict(source) if isinstance(source, dict) else {"key": str(source)}
            paper = papers_by_key.get(row.get("key")) or {}
            if paper:
                g = GS.evaluate_paper(paper, compute=False)
                row.update({k: g.get(k) for k in (
                    "source_type", "source_type_name", "objective_label", "band", "band_name",
                    "standard_band_name", "auto_band", "auto_band_name", "auto_standard_band_name",
                    "weight", "manual", "src",
                )})
                row.setdefault("title", paper.get("title", ""))
                labels[g.get("objective_label") or "文献"] += 1
            enriched.append(row)
        p["sources"] = enriched
        p["source_composition"] = [
            {"label": label, "count": count} for label, count in labels.most_common()
        ]
    except Exception as e:
        log_error("wiki/page grading", repr(e))
    return p

@app.delete("/wiki/page/{page_id}")
def wiki_delete(page_id: str):
    """§6.4 一键"不保存"：删 md + index 条目 + LanceDB 表行。**仅人用（UI）——不做成 MCP 工具，agent 无删权。**"""
    try:
        r = W.delete_page(page_id)
        if not r.get("deleted"):
            return JSONResponse({"ok": False, "detail": "无此综合页", "id": page_id}, status_code=404)
        return {"ok": True, "id": page_id, **r}
    except Exception as e:
        log_error("wiki/delete", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

# ── stale 写侧 + by_source 反查出口（此前两者都只建不用）──
class WikiStaleQ(BaseModel):
    stale: bool = True
    reason: str = ""
    by_agent: bool = False

@app.post("/wiki/stale/{page_id}")
def wiki_stale(page_id: str, q: WikiStaleQ):
    """标记/清除某综合页「已过时」。检索降权立即生效，无需重启。"""
    try:
        return {"ok": True, **W.set_stale(page_id, q.stale, q.reason, by_agent=q.by_agent)}
    except W.WikiWriteDenied as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("wiki/stale", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


class WikiLockQ(BaseModel):
    locked: bool = True


@app.post("/wiki/lock/{page_id}")
def wiki_lock(page_id: str, q: WikiLockQ):
    """人工冻结/解冻综合页；冻结后禁止 Agent 修改正文、互链或标脏（仅 UI 人工可用）。"""
    try:
        return {"ok": True, **W.set_locked(page_id, q.locked)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("wiki/lock", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

class WikiVerifyQ(BaseModel):
    page_id: str
    verified: bool = True

@app.post("/wiki/verify")
def wiki_verify(q: WikiVerifyQ):
    """W3：人工核验盖章——页面 frontmatter/index/内存三处写 verified_at。
       只给 UI 用，不做成 MCP 工具（核验是人的动作，agent 不得给自己的产出盖章）。"""
    try:
        r = W.set_verified(q.page_id, q.verified)
        return {"ok": True, "verified": r["verified"], "verified_at": r["verified_at"]}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("wiki/verify", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.get("/wiki/pending/{page_id}")
def wiki_pending_get(page_id: str):
    """只读查看某综合页的 Agent 待审修改正文、元数据与差异。"""
    try:
        pr = W.get_pending_review(page_id)
        if not pr:
            return JSONResponse({"ok": False, "detail": "该综合页当前没有待审修改", "id": page_id}, status_code=404)
        return {"ok": True, **pr}
    except Exception as e:
        log_error("wiki/pending", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.get("/wiki/review/{page_id}")
def wiki_pending_review(page_id: str):
    try:
        return {"ok": True, **W.pending_review_diff(page_id)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("wiki/review/read", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/wiki/review/{page_id}/accept")
def wiki_pending_accept(page_id: str):
    try:
        r = W.accept_pending_review(page_id)
        return {"ok": True, "id": page_id, "verified_at": r.get("verified_at", ""),
                "pending_review": False}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("wiki/review/accept", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/wiki/review/{page_id}/discard")
def wiki_pending_discard(page_id: str):
    try:
        return {"ok": True, **W.discard_pending_review(page_id)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("wiki/review/discard", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

class WikiHumanEditQ(BaseModel):
    content: str

@app.get("/wiki/edit/{page_id}")
def wiki_editable_content(page_id: str):
    """只返回可人工编辑的正文；frontmatter、标题、来源表与系统落款保持只读。"""
    try:
        return {"ok": True, "id": page_id, "content": W.editable_content(page_id)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("wiki/edit/read", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.post("/wiki/edit/{page_id}")
def wiki_edit_content(page_id: str, q: WikiHumanEditQ):
    """人工修订正文；保存成功即视为已核验，并保留来源、互链与版本历史。"""
    try:
        r = W.edit_page_by_human(page_id, q.content)
        return {"ok": True, "id": page_id, "verified_at": r.get("verified_at", "")}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("wiki/edit/write", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.get("/wiki/backlinks")
def wiki_backlinks(key: Optional[str] = None, page_id: Optional[str] = None):
    """key=论文 → 引用它的综合页；page_id=页 → 它的来源与互链（含 orphan 判定）。"""
    try:
        return {"ok": True, **W.backlinks(key=key, page_id=page_id)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("wiki/backlinks", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

# ── 波次2：互链写侧 / 任意页读写 / 体检 / 一源触多页 / 图 / 版本历史 ──
class WikiLinksQ(BaseModel):
    links: List[str] = []
    mode: str = "replace"           # replace | add | remove
    by_agent: bool = True           # 兼容旧客户端；此入口仅供 Agent，服务端强制为 True

@app.post("/wiki/links/{page_id}")
def wiki_set_links(page_id: str, q: WikiLinksQ):
    """写 links —— 把一堆孤岛补成一张图。拒绝自链与断链，返回 skipped。"""
    try:
        return {"ok": True, **W.set_links(page_id, q.links, q.mode, by_agent=True)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("wiki/links", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

class WikiUpdateQ(BaseModel):
    kind: Optional[str] = None
    title: Optional[str] = None
    content: str = ""
    sources: Optional[List[dict]] = None
    external_sources: Optional[List[Any]] = None
    mode: str = "replace"           # replace | append | replace_section
    section: Optional[str] = None
    if_revision: Optional[str] = None
    request_id: Optional[str] = None
    links: Optional[List[str]] = None
    model: str = ""
    by_agent: bool = True              # 兼容旧客户端；此入口本身即 Agent 入口，服务端强制为 True

@app.post("/wiki/page/{page_id}")
def wiki_update_page(page_id: str, q: WikiUpdateQ):
    """建 / 覆盖 / 追加 / 按小节局部替换任意 kind 的 wiki 页（含 entity / overview）。"""
    try:
        kwargs = {}
        if q.section is not None:
            kwargs["section"] = q.section
        if q.if_revision is not None:
            kwargs["if_revision"] = q.if_revision
        if q.request_id is not None:
            kwargs["request_id"] = q.request_id
        if q.external_sources is not None:
            kwargs["external_sources"] = q.external_sources
        m = W.update_page(page_id, kind=q.kind, title=q.title, content=q.content,
                          sources=q.sources, mode=q.mode, links=q.links,
                          generated_by=q.model, by_agent=True, **kwargs)
        return {"ok": True, "id": m["id"], "kind": m.get("kind"), "title": m.get("title"),
                "indexed": m.get("indexed", False), "degraded": m.get("degraded", False),
                "pending_review": bool(m.get("pending_review")),
                "verified_at": m.get("verified_at", ""),
                "revision": m.get("revision", ""),
                "idempotent_replay": bool(m.get("idempotent_replay")),
                "links": m.get("links", []), "n_sources": len(m.get("sources", [])),
                "n_external_sources": len(m.get("external_sources") or [])}
    except W.WikiWriteDenied as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("wiki/update", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.get("/wiki/lint")
def wiki_lint(min_mentions: int = 2):
    """gist 的 Lint：孤儿 / 过时 / 断链 / 来源 / 降级 / 缺失概念 / 重复外壳。纯读。"""
    try:
        return {"ok": True, **W.lint(min_mentions)}
    except Exception as e:
        log_error("wiki/lint", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.get("/wiki/graph")
def wiki_graph():
    """图视图数据：节点=页，边=links，孤儿页标出。给应用内的图视图用（不依赖 Obsidian）。"""
    try:
        return {"ok": True, **W.graph()}
    except Exception as e:
        log_error("wiki/graph", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.get("/wiki/propose/{source_key}")
def wiki_propose(source_key: str, topk: int = 12):
    """gist 核心：一篇源影响了哪些 wiki 页、每页该怎么改。只建议，不动手。"""
    try:
        return {"ok": True, **W.propose_updates(source_key, topk)}
    except Exception as e:
        log_error("wiki/propose", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.get("/wiki/history/{page_id}")
def wiki_history(page_id: str, limit: int = 30):
    try:
        return {"ok": True, **W.page_history(page_id, limit)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("wiki/history", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

class WikiRestoreQ(BaseModel):
    rev: str

@app.post("/wiki/restore/{page_id}")
def wiki_restore(page_id: str, q: WikiRestoreQ):
    """回滚某页到历史版本。回滚本身也记一版，可再滚回去。**仅人用**，不做成 MCP 工具。"""
    try:
        return {"ok": True, **W.restore_page(page_id, q.rev)}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("wiki/restore", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.get("/wiki/vcs")
def wiki_vcs_status():
    """版本历史后端：git（开发机）或 snapshot（多数 exe 用户机器上没装 git）。"""
    try:
        import wiki_vcs as V
        return {"ok": True, **V.status()}
    except Exception as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

# ══════════════════════════════════════════════════════════════════
#  Phase 5：半自动研究助手（选题/框架/带页级引注的资料汇编/建议补文献）
# ══════════════════════════════════════════════════════════════════
class ResearchQ(BaseModel):
    query: str = ""
    topic: str = ""
    topk: int = 14
    force: bool = False
    provider: str = "siliconflow"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    by_agent: bool = False        # 兼容旧客户端；研究助手写回入口由服务端强制为 Agent

def _research_llm(q):
    return {"provider": q.provider, "base_url": q.base_url, "api_key": q.api_key, "model": q.model}

@app.get("/research/pagemap/{key}")
def research_pagemap(key: str, pdf_page: Optional[int] = None):
    """查某篇 PDF页→期刊印刷页码 的映射与 quality；优先应用人工核准覆盖(pagemap_overrides.json)。"""
    try:
        import page_map as PM
        if pdf_page is not None:
            pr = PM.printed(key, pdf_page)
            if pr.get("method") == "none":
                doc = PM.build(key)
                if not doc:
                    return JSONResponse({"ok": False, "detail": "该篇无提取文本（未深索或扫描件）且无人工页码覆盖，无法建映射"}, status_code=404)
                return {"ok": True, "pdf_page": pdf_page, "resolved": pr, **doc}
            return {
                "ok": True,
                "key": key,
                "pdf_page": pdf_page,
                "resolved": pr,
                "issue": pr.get("issue", ""),
                "quality": pr.get("quality", ""),
                "online_first": bool(pr.get("online_first")),
                "map": {str(pdf_page): pr},
            }
        doc = PM.build(key)
        overrides = PM.load_overrides()
        ov_entry = overrides.get(T.safe_name(key)) or overrides.get(key)
        if not doc:
            if ov_entry:
                return {"ok": True, "key": key, "stem": T.safe_name(key), "quality": "override",
                        "override": ov_entry, "map": {}}
            return JSONResponse({"ok": False, "detail": "该篇无提取文本（未深索或扫描件），无法建映射"}, status_code=404)
        out = dict(doc)
        if ov_entry:
            out["override"] = ov_entry
            mp = dict(out.get("map") or {})
            for pp_s in list(mp.keys()):
                try:
                    pr = PM.printed(key, int(pp_s))
                    if pr.get("method") in ("override", "override_unmapped"):
                        mp[pp_s] = pr
                except Exception:
                    pass
            out["map"] = mp
        return {"ok": True, **out}
    except Exception as e:
        log_error("research/pagemap", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.post("/research/digest")
def research_digest(q: ResearchQ):
    """能力二：给一个子题 query → 带印刷页引注的综述 + 覆盖评级 + 缺口。存 kind=digest wiki 页。"""
    try:
        import research_assistant as RA
        m = RA.digest(q.query or q.topic, topk=q.topk, llm=_research_llm(q), force=q.force, by_agent=True)
        # 透传 degraded（未配/失效 key、LLM 调用失败、或库内无命中的降级页）：降级页不入检索表，
        # MCP/前端据此如实措辞，别再无条件宣称「已写回 wiki 页、可被检索」。
        return {"ok": True, "id": m["id"], "title": m["title"], "kind": m.get("kind"),
                "cached": m.get("cached", False), "indexed": m.get("indexed", False),
                "pending_review": bool(m.get("pending_review")),
                "verified_at": m.get("verified_at", ""),
                "degraded": m.get("degraded", False), "degraded_reason": m.get("degraded_reason"),
                "coverage": m.get("coverage"), "n_sources": len(m.get("sources", []))}
    except W.WikiWriteDenied as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except Exception as e:
        log_error("research/digest", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.post("/research/scope")
def research_scope(q: ResearchQ):
    """能力一：主题 → 范围映射 + 选题拆解 + 标题候选 + 三级大纲(★/☆)。存 kind=outline wiki 页。"""
    try:
        import research_assistant as RA
        m = RA.scope(q.topic or q.query, topk=q.topk, llm=_research_llm(q), force=q.force, by_agent=True)
        return {"ok": True, "id": m["id"], "title": m["title"], "kind": m.get("kind"),
                "cached": m.get("cached", False), "indexed": m.get("indexed", False),
                "pending_review": bool(m.get("pending_review")),
                "verified_at": m.get("verified_at", ""),
                "degraded": m.get("degraded", False), "degraded_reason": m.get("degraded_reason"),
                "n_sources": len(m.get("sources", []))}
    except W.WikiWriteDenied as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)
    except Exception as e:
        log_error("research/scope", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

@app.post("/research/suggest_sources")
def research_suggest(q: ResearchQ):
    """能力三：覆盖评估 + 脚注引文挖掘缺失文献 + 库内错配（按期刊层级排）。只读，不写库。"""
    try:
        import research_assistant as RA
        return {"ok": True, **RA.suggest_sources(q.topic or q.query, topk=q.topk, llm=_research_llm(q))}
    except Exception as e:
        log_error("research/suggest_sources", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

# ══════════════════════════════════════════════════════════════════
#  EN-A：Agent 接入的服务端地基（蓝图 G1/G2/G4 + 入库闭环）
#  单篇题录 / 引注引擎出口 / 本地路径入库 / AI 使用声明
# ══════════════════════════════════════════════════════════════════

@app.get("/paper/{key}")
def paper_detail(key: str):
    """EN-A1（契约4）：单篇完整题录——agent 写引注/核出处前先拿全字段，别再从 /papers
       整表里大海捞针。cited_by_wiki 走 wiki index.json 的 by_source 反查（W.backlinks）；
       statute_status 读 papers.jsonl 同名字段（法源改造写入；缺省空串）。"""
    p = _load_papers().get(key)
    if not p:
        return JSONResponse({"detail": f"未找到文献 {key}（可先用 /papers 枚举）"}, status_code=404)
    import grading_svc as GS
    g = GS.evaluate_paper(p, compute=True)
    cited_by_wiki = []
    try:
        cited_by_wiki = [{"id": c.get("id"), "title": c.get("title", "")}
                         for c in W.backlinks(key=key).get("cited_by", [])]
    except Exception as e:
        log_error("paper detail backlinks", repr(e))   # 反查失败不拦题录主体
    stem = p.get("stem") or T.safe_name(key)
    _isdeep = is_deep(key)
    extract_status = _extract_record(stem, legacy_deep=_isdeep, fulltext_format=p.get("fulltext_format", ""))
    text_layer_suspect = bool(extract_status.get("text_layer_suspect"))
    if not text_layer_suspect:
        try:
            ef = C.EXTRACTED / f"{stem}.json"
            if ef.is_file():
                text_layer_suspect = bool(json.loads(ef.read_text(encoding="utf-8")).get("text_layer_suspect"))
        except Exception:
            pass
    pdf_path = str(p.get("pdf_path") or (
        p.get("fulltext_path") if (p.get("fulltext_format") == "pdf" or p.get("has_pdf")) else ""
    ) or "").strip()
    summary_info = {"summary": "", "valid": False, "reason": ""}
    try:
        import sac as SAC
        summary_info = SAC.inspect(stem)
    except Exception as e:
        log_error("paper detail retrieval summary", repr(e))
    result = {
        "key": key, "title": p.get("title", ""), "author": p.get("author", ""),
        "authors": p.get("authors", p.get("author", "")),
        "editors": p.get("editors", ""),
        "translators": p.get("translators", ""),
        "creators": p.get("creators", []),
        "year": p.get("year", ""), "journal": p.get("journal", ""),
        "itemtype": p.get("itemtype", ""),
        "weight_tier": (g["band_name"] if g else p.get("journal_tier", "")),
        "collections": p.get("collections", []),
        "official_pages": p.get("official_pages", ""),
        "has_pdf": bool(p.get("has_pdf", False)),
        "has_fulltext": bool(p.get("has_fulltext", False)),
        "fulltext_format": p.get("fulltext_format", ""),
        "deep": _isdeep,
        "no_text": stem in _deep_no_text_keys(),
        "text_layer_suspect": text_layer_suspect,
        "extract_status": extract_status,
        # abstract 保留作兼容；新增明确命名，避免 Agent 把 Zotero 题录摘要误当成 SAC 检索摘要。
        "abstract": p.get("abstract", ""),
        "bibliographic_abstract": p.get("abstract", ""),
        "retrieval_summary": summary_info.get("summary", ""),
        "retrieval_summary_valid": bool(summary_info.get("valid")),
        "retrieval_summary_error": summary_info.get("reason", ""),
        "ingested_at": p.get("ingested_at", ""),
        "statute_status": p.get("statute_status", "") or "",
        "source_origin": p.get("source_origin", ""),
        "statute_version_label": p.get("statute_version_label", ""),
        "statute_meta": p.get("statute_meta", {}) if p.get("itemtype") == "statute" else {},
        "cited_by_wiki": cited_by_wiki,
    }
    if pdf_path:
        result["pdf_path"] = pdf_path
    if g:
        result.update({k: g.get(k) for k in (
            "source_type", "source_type_name", "objective_label", "objective_label_display",
            "underlying_objective_label", "underlying_catalogs",
            "band", "band_name",
            "standard_band_name", "auto_band", "auto_band_name", "auto_standard_band_name",
            "internal_tier", "weight", "rank", "band_rank",
            "hit_catalogs", "explain", "manual", "src",
        )})
    for field in (
        "doi", "issn", "volume", "issue", "url", "website_title", "access_date", "publisher", "place", "isbn",
        "edition", "series", "book_title", "university", "thesis_type", "institution",
        "report_type", "report_number", "conference_name", "proceedings_title", "court",
        "docket_number", "decision_date", "standard_number", "version",
    ):
        result[field] = p.get(field, "")
    return result

@app.get("/cite/{key}")
def cite_paper(key: str, page: Optional[int] = None, position: Optional[int] = None,
               locator: Optional[str] = None, style: str = "footnote", heading: Optional[str] = None):
    """EN-A2（契约5，G2 引注引擎出口）：薄封装 cite_format——格式由规则做、绝不交 LLM。
       page 保留作 PDF 兼容参数；position/locator 用于非 PDF 的章节、段落或行号定位。
       heading（可选）：法条条号（如「第201条」）——不传时对 statute 按 (key,page) 反查该页 chunk 的 heading 自动补。
       missing_fields 让 agent 知道哪些字段缺了该去补题录，而不是让它自己瞎编。"""
    if style not in ("footnote", "compact"):
        return JSONResponse({"detail": "style 仅支持 footnote | compact"}, status_code=400)
    p = _load_papers().get(key)
    if not p:
        return JSONResponse({"detail": f"未找到文献 {key}"}, status_code=404)
    import cite_format as CF
    import page_map as PM
    hit = dict(p)                      # papers.jsonl 字段名与检索结果 hit 一致，直接当 hit 用
    pos = page if page is not None else position
    hit["page"] = pos
    hit["locator"] = (locator or "").strip()
    # 法条条号：优先用调用方传入的 heading；否则 statute + page 给定时，从命中 chunk 行按 (key,page) 反查该页 heading。
    head = (heading or "").strip()
    if not head and pos is not None and (p.get("itemtype") or "").strip() == "statute":
        try:
            head = R.find_statute_heading(key, pos)
        except Exception as e:
            log_error("cite heading lookup", repr(e))
    formatted = CF.footnote(hit, heading=head) if style == "footnote" else CF.compact(hit, heading=head)
    # 印刷页展示串 + 推算标记：只有映射真产出了推算值才算 estimated（没映射不算）
    printed_disp, page_estimated = "", False
    if page is not None and p.get("fulltext_format") == "pdf":
        try:
            pm = PM.printed(key, page) or {}
            printed_disp = pm.get("display") or ""
            page_estimated = bool(pm.get("printed") is not None
                                  and (pm.get("method") in ("interp", "offset", "pdfseq")
                                       or float(pm.get("conf") or 0) < 0.7))
        except Exception as e:
            log_error("cite printed", repr(e))
    it = (p.get("itemtype") or "").strip()
    miss = CF.missing_fields(hit)
    return {"ok": True, "key": key, "style": style, "page": page, "position": pos,
            "locator": hit.get("locator", ""), "fulltext_format": p.get("fulltext_format", ""),
            "printed_page": printed_disp, "itemtype": it,
            "formatted": formatted, "missing_fields": miss,
            "page_estimated": page_estimated}


class StatuteAddQ(BaseModel):
    title: str
    short_title: str = ""
    issuing_authority: str
    passed_date: str = ""
    revision_dates: List = Field(default_factory=list)
    effective_date: str = ""
    legal_level: str = ""
    document_number: str = ""
    source_url: str
    fetched_at: str = ""
    version_label: str = ""
    validity_status: str = "现行有效"
    body_markdown: str
    summary: str = ""
    confirm: bool = False
    confirmation_token: str = ""
    confirm_unofficial: bool = False


@app.post("/statutes/add")
def add_statute(q: StatuteAddQ):
    """预览校验与确认写入共用一个端点；confirm=false 时保证零持久写入。"""
    import statute_store as SS
    payload = q.model_dump() if hasattr(q, "model_dump") else q.dict()
    try:
        draft = SS.validate_draft(payload)
        if not q.confirm:
            return {
                "ok": True, "requires_confirmation": True,
                "confirmation_token": draft["confirmation_token"],
                "preview": {k: draft.get(k) for k in (
                    "key", "title", "short_title", "issuing_authority", "passed_date",
                    "revision_dates", "effective_date", "legal_level", "document_number",
                    "source_url", "source_host", "official_source", "statute_version_label",
                    "validity_status", "body_sha256", "body_chars", "article_count",
                    "first_article", "last_article", "summary_chars", "summary_quality")},
                "detail": "校验通过但尚未落盘；请向用户展示预览，确认后携令牌重调 confirm=true。",
            }
        result = SS.add_confirmed(payload, q.confirmation_token)
    except SS.StatuteValidationError as e:
        if q.confirm:
            try:
                SS.record_failure(payload, e)
            except Exception as log_error_exc:
                log_error("statute failure record", repr(log_error_exc))
        return JSONResponse({"detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("statute add", repr(e), traceback.format_exc())
        return JSONResponse({"detail": f"法规入库失败：{e}"}, status_code=500)

    record = result.get("record") or {}
    changes = result.get("status_changes") or []
    for change in changes:
        try:
            change["cited_by_wiki"] = [
                {"id": x.get("id"), "title": x.get("title", "")}
                for x in W.backlinks(key=change["key"]).get("cited_by", [])
            ]
        except Exception as e:
            log_error("statute backlinks", repr(e))
            change["cited_by_wiki"] = []
    building = False
    queued_refresh = False
    if result.get("status") == "added":
        key = str(record.get("key") or "")

        def _index_statute_body(rc):
            if rc != 0 or not key:
                try:
                    _drain_post_build_tasks()
                except Exception as e:
                    log_error("statute post drain", repr(e))
                return
            # all 先把法规写入统一题录，再只对这一部法规走 Markdown 提取/切条/嵌入。
            # 明确跳过 SAC，避免一次法规入库暗中触发生成式摘要或额外 LLM 费用。
            started = _run_build(
                "statute",
                ["--scope", "keys:" + key, "--only-stem", T.safe_name(key), "--skip-sac"],
            )
            if not started:
                _queue_statute_refresh(key)
                log_error("statute deep index", "法规题录已入库，但条文索引遇锁已转入排队自动补跑")

        building = bool(_run_build("all", on_done=_index_statute_body))
        if not building:
            _queue_statute_refresh(key)
            queued_refresh = True
            # 若构建锁刚好在排队瞬间释放，立即尝试排空一次消除 TOCTOU 窗口
            if _drain_statute_refresh():
                building = True
                queued_refresh = False
    if result.get("summary_written"):
        summary_hint = "检索摘要已通过质量检查并一并写入，将在本次条文建索引时作为语义检索前缀生效。"
    elif result.get("summary_preserved"):
        summary_hint = "检测到该 key 已有检索摘要，已原样保留，未覆盖。"
    else:
        summary_hint = ("本篇尚无检索摘要，请调用 submit_agent_summaries 补写，"
                        "否则会被统计为缺失。")
    return {
        "ok": True, "status": result.get("status"), "key": record.get("key"),
        "title": record.get("title", ""), "validity_status": record.get("validity_status", ""),
        "body_sha256": record.get("body_sha256", ""), "building": building,
        "queued": queued_refresh,
        "summary_written": bool(result.get("summary_written")),
        "summary_preserved": bool(result.get("summary_preserved")),
        "summary_chars": int(result.get("summary_chars") or 0),
        "summary_missing": not bool(result.get("summary_written") or result.get("summary_preserved")),
        "summary_hint": summary_hint,
        "status_changes": changes,
        "detail": ("法规版本已原子落盘并开始增量建索引（题录完成后自动切分并嵌入条文）。" if building else
                   ("法规版本已落盘；当前有构建任务在运行，已自动排队将在本轮结束后自动刷新题录并索引条文。" if queued_refresh else
                    "法规版本已落盘；若当前有维护任务，完成后请手动更新知识库。")) + summary_hint,
    }

class LocalPathQ(BaseModel):
    path: str
    note: Optional[str] = None

@app.post("/ingest/local_path")
def ingest_local_path(q: LocalPathQ):
    """EN-A5（契约8）：按本地绝对路径把一份受支持全文收进受管文件夹并触发增量建库——
       agent 替用户"把桌面上这篇收进库里"的入库闭环。仅文件夹模式；Zotero 模式的
       入库动作属于 Zotero（改它的库文件是越权），400 提示走 Zotero。"""
    import settings as S, hashlib as _hl, shutil
    if S.source() != "folder":
        return JSONResponse({"detail": "Zotero 模式请把全文附件附到 Zotero 条目上（支持 PDF、EPUB、DOCX、Markdown、TXT；Zotero 是它库的唯一主人），"
                                       "随后等自动更新或点「更新知识库」即可入库。"}, status_code=400)
    folder = S.folder_dir()
    if not folder:
        return JSONResponse({"detail": "未配置受管文件夹，请先在向导/设置里选定"}, status_code=400)
    # 路径安全：只接受绝对路径（相对路径取决于服务进程 cwd，agent 传来毫无意义且易被诱导）、拒绝目录
    src = Path((q.path or "").strip())
    if not str(src) or not src.is_absolute():
        return JSONResponse({"detail": "只接受绝对路径"}, status_code=400)
    if src.is_dir():
        return JSONResponse({"detail": "只接受单个全文文件，不接受目录"}, status_code=400)
    if not src.exists():
        return JSONResponse({"detail": f"文件不存在：{src}"}, status_code=400)
    if not DF.supported_file(src):
        return JSONResponse({"detail": "只支持 PDF、EPUB、DOCX、Markdown、TXT 文件（不支持 HTML）"}, status_code=400)
    try:
        data = src.read_bytes()
    except Exception as e:
        return JSONResponse({"detail": f"读取文件失败：{e}"}, status_code=400)
    import folder_source as FS
    fp = Path(folder)
    # sha1 查重（同 /ingest/files 的 R2 思路：先按大小粗筛，同大小才读盘算 sha1，大库不卡）
    h = _hl.sha1(data).hexdigest()
    dup = None
    for rec in FS.scan(folder):
        pth = Path(rec.get("fulltext_path") or rec.get("source_path") or "")
        try:
            if pth.stat().st_size != len(data):
                continue
            if _hl.sha1(pth.read_bytes()).hexdigest() == h:
                dup = pth; break
        except Exception:
            continue
    if dup is not None:
        return {"ok": True, "status": "duplicate", "key": FS.stable_key(folder, str(dup)),
                "building": False, "need_review": True,
                "hint": f"内容相同的全文文件已在库中（{dup.name}），未重复入库。"}
    dst = _dedupe_name(fp / src.name)     # 同名不同容 → 加序号，绝不覆盖既有文件
    try:
        shutil.copy2(str(src), str(dst))
    except Exception as e:
        log_error("ingest/local_path copy", repr(e), traceback.format_exc())
        return JSONResponse({"detail": f"复制进受管文件夹失败：{e}"}, status_code=500)
    key = FS.stable_key(folder, str(dst))
    if q.note:                            # 入库备注留痕（追加 jsonl，供人日后查"这篇谁让收的"）
        try:
            nf = C.FOLDER_DIR_STATE / "ingest_notes.jsonl"
            with open(nf, "a", encoding="utf-8") as f:
                f.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "key": key,
                                    "file": dst.name, "note": q.note}, ensure_ascii=False) + "\n")
        except Exception as e:
            log_error("ingest/local_path note", repr(e))
    # 触发增量建库：BUILD 忙时不建（building:false），调用方稍后触发即可——文件已落
    # 受管文件夹，下一次任何 folder build/自动更新都会把它捎上，不会丢
    building = False
    if not BUILD["running"]:
        building = bool(_run_build("folder"))
    return {"ok": True, "status": "added", "key": key, "building": building, "need_review": True,
            "hint": ("已复制进受管文件夹并开始后台抽题录+建索引。" if building
                     else "已复制进受管文件夹；当前有构建在跑，稍后自动更新或手动「更新知识库」即可入索引。")
                    + "题录由 AI 抽取，请在「浏览」页核对（needs_review）。"}

class DisclosureQ(BaseModel):
    page_ids: List[str] = []

@app.post("/research/disclosure")
def research_disclosure(q: DisclosureQ):
    """EN-A6（契约9，G4）：按所选 wiki 页的元数据生成《生成式 AI 使用声明》模板文本。
       规则拼装、零 LLM——披露必须是机械的事实陈述（实现在 research_assistant.disclosure）。"""
    try:
        import research_assistant as RA
        return {"text": RA.disclosure(q.page_ids)}
    except Exception as e:
        log_error("research/disclosure", repr(e), traceback.format_exc())
        return JSONResponse({"detail": str(e)}, status_code=400)

class DedupItem(BaseModel):
    title: str = ""
    authors: str = ""
    year: Union[str, int, None] = ""
    doi: str = ""

class DedupCheckQ(BaseModel):
    items: List[DedupItem] = []

DEDUP_MAX_ITEMS = 200

@app.post("/papers/dedup_check")
def papers_dedup_check(q: DedupCheckQ):
    """外部题录批量查重：库里已经有哪些、哪些还缺。只读，零 LLM，不联网。

       给 Agent 用的场景：从库外（知网、万方、Google Scholar…）一次检索回几十条题录，
       下载之前先问一句「哪些已经有了」。判定只看题名同一性（归一化 + 字符 bigram 相似度
       + 作者/年份旁证），**不走语义检索**——语义检索会把同题不同篇判成同一篇，用来查重必然出错。"""
    items = q.items or []
    if not items:
        return {"ok": False, "detail": "items 为空。"}
    if len(items) > DEDUP_MAX_ITEMS:
        return JSONResponse(
            {"ok": False, "detail": f"一次最多查 {DEDUP_MAX_ITEMS} 条，收到 {len(items)} 条。"},
            status_code=400)
    try:
        import dedup_match as DM
        out = DM.check_batch(_load_papers().values(),
                             [{"title": it.title, "authors": it.authors,
                               "year": "" if it.year is None else str(it.year),
                               "doi": it.doi or ""} for it in items])
        return {"ok": True, "n_library": len(_load_papers()), **out}
    except Exception as e:
        log_error("papers/dedup_check", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)

_SOURCE_TYPE_FILTERS = {
    "journal_article": {"journal_article"}, "book": {"book"}, "book_section": {"book_section"},
    "thesis": {"thesis"}, "legal_source": {"legal_source"}, "case": {"case"},
    "standard": {"standard"}, "report": {"report"}, "preprint": {"preprint"},
    "conference_paper": {"conference_paper"}, "dataset": {"dataset"},
    "web": {"web", "newspaper", "other"},
}


_PAPER_QUERY_FIELDS = (
    "title", "author", "authors", "editors", "translators", "journal", "year",
    "doi", "isbn", "issn", "publisher",
    "book_title", "website_title", "institution", "university", "conference_name",
    "court", "docket_number", "standard_number", "report_number",
)


def _paper_metadata_match_rank(p: dict, query: str) -> Optional[int]:
    """本地题录查找：全部词都需命中；题名精确/开头/包含优先，其次作者和其他字段。"""
    q = " ".join(str(query or "").split()).casefold()
    if not q:
        return 0
    title = " ".join(str(p.get("title") or "").split()).casefold()
    author = " ".join(str(p.get("author") or "").split()).casefold()
    values = [str(p.get(field) or "") for field in _PAPER_QUERY_FIELDS]
    haystack = " ".join(values).casefold()
    if not all(token in haystack for token in q.split()):
        return None
    if title == q:
        return 0
    if title.startswith(q):
        return 1
    if q in title:
        return 2
    if q in author:
        return 3
    return 4


@app.get("/papers")
def papers(collection: Optional[str] = None, topic: Optional[int] = None,
           category: Optional[str] = None, deep: Optional[str] = None,
           sort: str = "recommend", limit: int = 300, offset: int = 0,
           since: Optional[str] = None, source_type: Optional[str] = None,
           objective_label: Optional[str] = None, query: Optional[str] = None):
    # EN-A7：since=YYYY-MM-DD 按 ingested_at 过滤（配合 whats_new：「上次见面后新入了什么」）。
    # ingested_at 形如 "YYYY-MM-DD HH:MM:SS"，与 since 直接字典序比较即可；
    # 没有 ingested_at 的老条目（空串）在 since 模式下会被滤掉——它们本来就不是"新入库"。
    papers = _load_papers(); cats = _load_cats(); deepk = _deep_keys()
    notextk = _deep_no_text_keys()   # 兼容旧字段：当前不可继续深索的终态
    extract_items = _deep_extract_items()
    sumk = _summary_keys()           # 有效检索摘要（SAC）的 safe_name(stem) 集合
    sum_issues = _summary_issues()
    if category:
        # 统一走 _resolve_category_keys（与 /search 同一条路）：kbc_/topic:/zotero: 都能过滤；
        # 旧写法只认 kbc_ 前缀，topic:/zotero: 会静默落到全库，list_sources 聚焦失效。
        ks = _resolve_category_keys(category) or set()
        items = [papers[k] for k in ks if k in papers]
    elif topic is not None:
        ait = _load_ai_topics()
        tk = [k for k, tid in ait.get("by_key", {}).items() if tid == topic]
        items = [papers[k] for k in tk if k in papers]
    elif collection and collection in cats.get("by_collection", {}):
        items = [papers[k] for k in cats["by_collection"][collection] if k in papers]
    else:
        items = list(papers.values())
    query = " ".join(str(query or "").split())
    match_ranks = {}
    if query:
        matched = []
        for p in items:
            rank = _paper_metadata_match_rank(p, query)
            if rank is not None:
                matched.append(p)
                match_ranks[p["key"]] = rank
        items = matched
    import grading_svc as GS
    out = []
    filter_counts = {name: 0 for name in (
        "all", "yes", "no", "ocr", "native",
        "summary_yes", "summary_invalid", "summary_no",
    )}
    source_type_counts = {name: 0 for name in _SOURCE_TYPE_FILTERS}
    objective_label_counts = {}
    wanted_types = _SOURCE_TYPE_FILTERS.get(source_type) if source_type else None
    wanted_label = (objective_label or "").strip() or None
    if wanted_label == "CSSCI来源":
        wanted_label = "CSSCI"
    if source_type and wanted_types is None:
        return JSONResponse({"detail": f"未知文献类型：{source_type}"}, status_code=400)
    for p in items:
        _isdeep = is_deep(p["key"], deepk)
        stem = p.get("stem") or T.safe_name(p["key"])
        summary_stem = T.safe_name(stem)
        extract_rec = _extract_record(
            stem, extract_items, legacy_deep=_isdeep, fulltext_format=p.get("fulltext_format", "")
        )
        has_summary = summary_stem in sumk
        summary_invalid = summary_stem in sum_issues
        if since and (p.get("ingested_at") or "") < since:   # EN-A7：早于 since（或无入库时间）的滤掉
            continue
        g = GS.evaluate_paper(p, compute=False)
        actual_type = g.get("source_type") or "other"
        actual_label = g.get("objective_label") or "来源"
        deep_match = not deep or _browse_filter_matches(
            deep, _isdeep, extract_rec, has_summary, summary_invalid)
        label_match = wanted_label is None or actual_label == wanted_label
        if deep_match and label_match:
            for group, members in _SOURCE_TYPE_FILTERS.items():
                if actual_type in members:
                    source_type_counts[group] += 1
                    break
        if wanted_types is not None and actual_type not in wanted_types:
            continue
        if deep_match and (wanted_types is None or actual_type in wanted_types):
            objective_label_counts[actual_label] = objective_label_counts.get(actual_label, 0) + 1
        if not label_match:
            continue
        filter_counts["all"] += 1
        for filter_name in ("yes", "no", "ocr", "native",
                            "summary_yes", "summary_invalid", "summary_no"):
            if _browse_filter_matches(filter_name, _isdeep, extract_rec,
                                      has_summary, summary_invalid):
                filter_counts[filter_name] += 1
        if not deep_match:
            continue
        out.append({
            "key": p["key"], "title": p.get("title", ""), "author": p.get("author", ""),
            "authors": p.get("authors", p.get("author", "")),
            "editors": p.get("editors", ""),
            "translators": p.get("translators", ""),
            "creators": p.get("creators", []),
            "year": p.get("year", ""), "journal": p.get("journal", ""),
            "journal_tier": p.get("journal_tier", ""), "tier_rank": p.get("tier_rank", 6),
            "weight_tier": g.get("band_name", ""),
            "weight_rank": g.get("rank", 6),
            "journal_weight": g.get("weight"),
            "weight_needs_review": g.get("needs_review", False),
            "weight_src": g.get("src"),
            **{k: g.get(k) for k in (
                "source_type", "source_type_name", "objective_label", "objective_label_display",
                "underlying_objective_label", "underlying_catalogs",
                "band", "band_name",
                "standard_band_name", "auto_band", "auto_band_name", "auto_standard_band_name",
                "internal_tier", "band_rank", "hit_catalogs",
                "explain", "manual",
            )},
            "official_pages": p.get("official_pages", ""), "has_pdf": p.get("has_pdf", False),
            "has_fulltext": p.get("has_fulltext", False),
            "fulltext_format": p.get("fulltext_format", ""),
            "collections": p.get("collections", []),
            "needs_review": bool(p.get("needs_review", False)),   # folder 模式：AI 抽的题录待核对
            "no_text": stem in notextk,
            "extract_status": extract_rec,
            "ingested_at": p.get("ingested_at", ""),               # 供「最新入库」排序
            "itemtype": p.get("itemtype", ""),
            "statute_status": p.get("statute_status", ""),         # EN-L5：法条时效徽标（浏览卡 statuteBadge 读它）
            "score": _rec_score(p, g), "deep": _isdeep,
            "has_summary": has_summary,
            "summary_invalid": summary_invalid,
            "summary_error": sum_issues.get(summary_stem, ""),
        })
    if sort == "match" and query:
        def _match_y(x):
            try:
                return int(str(x.get("year") or "0")[:4])
            except (TypeError, ValueError):
                return 0
        out.sort(key=lambda x: (match_ranks.get(x["key"], 9), -_match_y(x)))
    elif sort == "recommend":
        out.sort(key=lambda x: -x["score"])
    elif sort == "year":
        def _y(x):
            try: return int(x["year"] or 0)
            except Exception: return 0
        out.sort(key=lambda x: -_y(x))
    elif sort == "ingested":
        out.sort(key=lambda x: x.get("ingested_at", ""), reverse=True)   # 最新入库优先
    # W1：分页出口——大库此前只能看到前 limit 篇，其余永远翻不到；total=过滤后总数供前端算页数
    off = max(0, int(offset or 0))
    return {"papers": out[off:off + limit], "total": len(out),
            "filter_counts": filter_counts,
            "source_type_counts": source_type_counts,
            "objective_label_counts": objective_label_counts,
            "collection": collection, "topic": topic, "category": category, "deep": deep,
            "source_type": source_type, "objective_label": wanted_label,
            "sort": sort, "since": since, "query": query}

# ── 单篇手动改档（法源权重改造 2026-07-12）──────────────────
class TierOverrideQ(BaseModel):
    key: str
    tier: Optional[str] = None      # authority/top/core/normal；兼容历史 T?；None/空 = 恢复自动

@app.post("/paper/tier")
def set_paper_tier(q: TierOverrideQ):
    """手动提高/降低某篇的档位（存 data/tier_overrides.json，优先级最高，即改即生效）。"""
    import source_rules as SR
    import grading_svc as GS
    tier = (q.tier or "").strip() or None
    if tier and tier not in SR.OVERRIDE_VALUES:
        return JSONResponse({"detail": f"非法档位 {tier}（可选 authority/top/core/normal 或留空恢复自动）"},
                            status_code=400)
    p = _load_papers().get(q.key)
    if not p:
        return JSONResponse({"detail": f"未找到文献 {q.key}"}, status_code=404)
    try:
        SR.set_override(q.key, tier)
    except Exception as e:
        log_error("paper tier override", repr(e))
        return JSONResponse({"detail": f"写入改档失败：{e}"}, status_code=500)
    g = GS.evaluate_paper(p)
    return {"ok": True, "key": q.key, "override": tier,
            "effective": g or {"tier": None, "cn": p.get("journal_tier", "未知"),
                               "weight": None, "rank": p.get("tier_rank", 6),
                               "needs_review": False}}

# ── 打开主全文附件 ─────────────────────────────────────────
class OpenPdfQ(BaseModel):
    key: str

@app.post("/open_source")
@app.post("/open_pdf")              # 兼容旧前端/客户端
def open_pdf(q: OpenPdfQ):
    """用系统默认应用打开某篇的主全文附件。"""
    p = _load_papers().get(q.key)
    if not p:
        return JSONResponse({"ok": False, "msg": "无此文献"}, status_code=404)
    path = (p.get("fulltext_path") or "").strip()
    if not path or not Path(path).exists():
        return JSONResponse({"ok": False, "msg": "未找到主全文附件（可能仅题录、或文件已移动/未同步）"}, status_code=200)
    try:
        if sys.platform == "win32":
            os.startfile(path)  # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return {"ok": True, "path": path, "format": p.get("fulltext_format", "")}
    except Exception as e:
        log_error("open_pdf", repr(e))
        return JSONResponse({"ok": False, "msg": f"打开失败：{e}"}, status_code=200)


def _launch_jump_target(kind: str, target: str):
    """调起 Zotero URI 或系统默认阅读器打开文件（Windows os.startfile 不弹终端黑窗）。"""
    if not target:
        raise ValueError("空打开目标")
    if sys.platform == "win32":
        os.startfile(target)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target])


@app.get("/jump")
def jump_to_source(key: str, page: Optional[int] = None, json_mode: int = Query(0, alias="json")):
    """供 AI 对话 Markdown 与前端点击后直达 Zotero 对应 PDF 页（或选中条目/打开本地文件）。"""
    import jump_link as JL
    p = _load_papers().get(key)
    if not p:
        msg = f"库内未找到文献 key={key}"
        if json_mode:
            return JSONResponse({"ok": False, "msg": msg}, status_code=404)
        return HTMLResponse(f"<html><body><p>{html_mod.escape(msg)}</p></body></html>", status_code=404)
    kind, target = JL.resolve_open_target(p, key=key, pdf_page=page)
    if not target:
        msg = "该条目没有可用的 Zotero 定位或本地全文附件"
        if json_mode:
            return JSONResponse({"ok": False, "msg": msg}, status_code=404)
        return HTMLResponse(f"<html><body><p>{html_mod.escape(msg)}</p></body></html>", status_code=404)
    try:
        _launch_jump_target(kind, target)
    except Exception as e:
        log_error("jump_to_source", repr(e))
        if json_mode:
            return JSONResponse({"ok": False, "msg": f"唤起失败：{e}"}, status_code=500)
        return HTMLResponse(
            f"<html><body><p>唤起失败：{html_mod.escape(str(e))}</p></body></html>",
            status_code=500,
        )
    if json_mode:
        return {"ok": True, "key": key, "page": page, "kind": kind, "target": target}
    page_tip = f"（第 {int(page)} 页）" if page and int(page) > 0 else ""
    title = html_mod.escape(str(p.get("title") or key))
    return HTMLResponse(
        "<!doctype html><html><head><meta charset='utf-8'><title>已在 Zotero 打开</title></head>"
        "<body style='font-family:system-ui,sans-serif;padding:24px;line-height:1.6'>"
        f"<h3>已在 Zotero 打开《{title}》{page_tip}</h3>"
        "<p>如果 Zotero 没有立刻切到对应页面，请确认 Zotero 客户端正在运行；此标签页可关闭。</p>"
        "<script>setTimeout(function(){try{window.close();}catch(e){}},180);</script>"
        "</body></html>"
    )

# ══════════════════════════════════════════════════════════════════
#  读取论文全文（agent 的 ingest 地基）
#  此前 agent 只能拿到 220 字检索片段；逐页正文一直躺在 config.EXTRACTED 里，
#  却只有 _extracted_excerpt 内部自用、没有任何出口。gist 的 ingest 主干
#  "the LLM reads it, extracts the key information" 因此走不通。
# ══════════════════════════════════════════════════════════════════
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def _cn_to_int(raw: str):
    """把中文/阿拉伯条号数字转为整数供等价比对（如 二十六 <-> 26），失败返回 None。"""
    s = str(raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total, num, seen = 0, 0, False
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
            seen = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            total += (num if num else 1) * unit
            num = 0
            seen = True
        else:
            return None
    return (total + num) if seen else None


def _article_label(value):
    """用 chunk.normalize_article_query 归一化条号（兼容繁体條、支条、日文の、§/Art./Section）。"""
    import chunk as CH
    return CH.normalize_article_query(value)


def _article_match_key(label: str) -> str:
    """将归一化条号进一步规约到阿拉伯数字口径，用于匹配「第17条」与「第十七条」。"""
    norm = _article_label(label)
    if not norm:
        return ""
    m = re.fullmatch(r"第([一二三四五六七八九十百千零〇\d]+)条((?:[之の][一二三四五六七八九十百千零〇\d]+)*)", norm)
    if not m:
        return norm.lower()
    main_i = _cn_to_int(m.group(1))
    main_s = str(main_i) if main_i is not None else m.group(1)
    tail = m.group(2) or ""
    parts = []
    if tail:
        for sep, num in re.findall(r"([之の])([一二三四五六七八九十百千零〇\d]+)", tail):
            ni = _cn_to_int(num)
            parts.append(f"{sep}{ni if ni is not None else num}")
    return f"第{main_s}条{''.join(parts)}"


_RE_MD_CHAPTER = re.compile(
    r"^(?:#{2,6}\s+.+"
    r"|第[一二三四五六七八九十百千零〇\d]+[编編分编章節节部分](?:\s+.*|$)"
    r"|(?:总\s*则|總\s*則|分\s*则|分\s*則|附\s*则|附\s*則)$"
    r"|(?:Chapter|Part|Title|Book)\s+[IVXLCDM\d]+\b.*)$",
    re.I,
)


def _statute_body_md_path(key: str, stem: str, paper: dict) -> Optional[Path]:
    """若目标为 statute_store 管理的法规且磁盘存在 body.md，返回该路径；否则 None。"""
    cands = []
    origin = str(paper.get("source_origin") or "").strip()
    if origin == "statute_store" or paper.get("itemtype") == "statute":
        if key:
            cands.append(C.STATUTES_DIR / key / "body.md")
        if stem and stem != key:
            cands.append(C.STATUTES_DIR / stem / "body.md")
        fp = str(paper.get("fulltext_path") or "").strip()
        if fp and Path(fp).name.lower() == "body.md":
            cands.append(Path(fp))
    for c in cands:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def _slice_statute_articles_from_text(text: str):
    """从法规 Markdown/纯文本按行切出 [(label, chapter, body_text), ...]，保留全部「款」换行与章名。"""
    import chunk as CH
    articles = []
    chapter = ""
    cur_label = ""
    cur_chapter = ""
    cur_lines = []

    def _flush():
        nonlocal cur_label, cur_chapter, cur_lines
        if cur_label and cur_lines:
            body = "\n".join(cur_lines).strip()
            if body:
                articles.append((cur_label, cur_chapter, body))
        cur_label, cur_chapter, cur_lines = "", "", []

    for raw_line in (text or "").splitlines():
        stripped = raw_line.strip()
        # 顶层书名标题（# 法律全称）仅作为文档标题，不并入条文正文
        if stripped.startswith("# ") and not stripped.startswith("## "):
            if cur_label:
                _flush()
            continue
        # 兼容 Markdown 标题/加粗包装的条文头（如 `### 第十七条` / `**第十七条**`），避免被 _RE_MD_CHAPTER 误吞
        art_probe = re.sub(r"^(?:#{2,6}\s+)?(?:\*\*)?", "", stripped).strip() if stripped else ""
        m_art = CH.RE_ARTICLE_NO.match(art_probe) if art_probe else None
        if m_art:
            lbl = _article_label(m_art.group(0))
            if lbl:
                _flush()
                cur_label = lbl
                cur_chapter = chapter
                cur_lines = [raw_line.rstrip()]
                continue
        if stripped and _RE_MD_CHAPTER.match(stripped) and len(stripped) <= 80:
            _flush()
            chapter = re.sub(r"^#{2,6}\s+", "", stripped).strip()
            continue
        if cur_label:
            cur_lines.append(raw_line.rstrip())
    _flush()
    return articles


def _find_article_in_sliced(sliced, requested_article: str):
    """在切好的 [(label, chapter, body)] 中按精确优先、简繁/中阿数字等价兜底匹配。"""
    if not sliced:
        return None
    for lbl, chap, body in sliced:
        if lbl == requested_article:
            return lbl, chap, body
    req_k = _article_match_key(requested_article)
    if req_k:
        for lbl, chap, body in sliced:
            if _article_match_key(lbl) == req_k:
                return lbl, chap, body
    return None


def _join_chunk_texts(chunks):
    text = ""
    for chunk in chunks:
        part = str(chunk.get("text") or "").strip()
        if not part:
            continue
        overlap = 0
        for n in range(min(160, len(text), len(part)), 0, -1):
            if text[-n:] == part[:n]:
                overlap = n
                break
        text += ("\n" if text and not overlap else "") + part[overlap:]
    return text


@app.get("/source/{key}")
def read_source(key: str, from_page: int = 1, to_page: int = 0, max_chars: int = 20000,
                article: str = ""):
    """按位置序号返回正文；PDF 带页码，其他格式带章节/段落/行号定位。

    诚实降级：读不到时明确区分「无此篇 / 只有题录无全文附件 / 尚未深索 / 扫描件无文字」，
    各给 reason + 可执行的 detail——绝不返回空串让 agent 以为这篇没内容。"""
    import textutil as T
    papers = _load_papers()
    p = papers.get(key)
    if not p:
        return JSONResponse({"ok": False, "reason": "not_found",
                             "detail": f"知识库中没有 key={key} 的文献。可先用 /papers 或 list_sources 枚举。"},
                            status_code=404)
    p = DF.normalize_record(dict(p))
    title = p.get("title", "")

    raw_article = str(article or "").strip()
    requested_article = _article_label(raw_article) if raw_article else ""
    if raw_article and not requested_article:
        return JSONResponse(
            {
                "ok": False,
                "reason": "invalid_article",
                "key": key,
                "title": title,
                "detail": (
                    f"无法解析条号参数 {raw_article!r}，已拒绝退回整部全文。"
                    "请传入规范条号，示例：第17条、第十七条、17、第26条之2、26-2、第六条の五、§ 1、Art. 12、Section 14。"
                ),
            },
            status_code=400,
        )

    if not p.get("has_fulltext"):
        return {"ok": False, "reason": "no_fulltext", "key": key, "title": title,
                "detail": "该篇只有题录、没有可读取的全文附件。"}

    stem = p.get("stem") or T.safe_name(key)
    fmt_default = p.get("fulltext_format") or ""

    # 法规按条读取：若属于 statute_store 且磁盘存在 body.md，优先直接从 body.md 精确切片（保留款换行与章名）
    if requested_article:
        body_md = _statute_body_md_path(key, stem, p)
        if body_md is not None:
            try:
                raw_md = body_md.read_text(encoding="utf-8")
                sliced = _slice_statute_articles_from_text(raw_md)
                hit = _find_article_in_sliced(sliced, requested_article)
                if hit:
                    _lbl, chap, art_body = hit
                    full_body = f"{chap}\n\n{art_body}" if chap else art_body
                    budget = max(500, int(max_chars or 20000))
                    truncated = len(full_body) > budget
                    full_body = full_body[:budget]
                    return {
                        "ok": True, "key": key, "title": title, "author": p.get("author", ""),
                        "year": p.get("year", ""), "journal": p.get("journal", ""),
                        "fulltext_format": fmt_default or "markdown",
                        "n_pages_total": len(sliced),
                        "returned_pages": 1, "chars": len(full_body), "truncated": truncated,
                        "next_page": None, "article": requested_article,
                        "chapter": chap, "source": "statute_body_md",
                        "pages": [{"position": 1, "pdf_page": None, "printed_page": "",
                                   "locator": f"{chap} · {requested_article}" if chap else requested_article,
                                   "chapter": chap, "text": full_body}],
                    }
            except Exception as e:
                log_error("source/read body.md", repr(e))

    f = C.EXTRACTED / f"{stem}.json"
    if not f.exists():
        return {"ok": False, "reason": "not_deep_indexed", "key": key, "title": title,
                "detail": "该篇尚未深索，没有可读全文。请在应用「浏览」页勾选它深索，"
                          "或调用 localkb_build(stage='deep')。"}
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except Exception as e:
        log_error("source/read", repr(e))
        return JSONResponse({"ok": False, "reason": "unreadable", "key": key,
                             "detail": f"提取文件损坏：{e}"}, status_code=500)

    pages = rec.get("pages") or []
    if not any((pg.get("text") or "").strip() for pg in pages):
        status = _extract_record(stem).get("status")
        details = {
            "missing_pdf": "该篇记录的 PDF 附件已不在磁盘上，请先在 Zotero 中修复附件路径。",
            "invalid_pdf": "该 PDF 无法打开，可能已损坏、未同步完整或被其他程序占用。",
            "missing_file": "该篇记录的全文附件已不在磁盘上，请先在 Zotero 中修复附件路径。",
            "invalid_file": "该全文附件无法读取，可能已损坏、未同步完整或格式不规范。",
            "ocr_pending": "该篇正在等待本地 OCR，完成深索后即可读取正文。",
            "ocr_failed": "本地 OCR 已运行，但没有识别出有效文字；可检查 PDF 后重试。",
        }
        return {"ok": False, "reason": status or "no_extracted_text", "key": key,
                "title": title, "detail": details.get(status, "该篇暂时没有可读正文。")}

    if requested_article:
        req_key = _article_match_key(requested_article)
        chunk_file = C.CHUNKS / f"{stem}.json"
        try:
            chunks = json.loads(chunk_file.read_text(encoding="utf-8"))
        except Exception:
            chunks = []
        matching = [c for c in chunks
                    if _article_label(c.get("heading")) == requested_article]
        if not matching and req_key:
            matching = [c for c in chunks
                        if _article_match_key(c.get("heading")) == req_key]
        if matching:
            matching.sort(key=lambda c: (int(c.get("page") or 0), str(c.get("chunk_id") or "")))
            body = _join_chunk_texts(matching)
            budget = max(500, int(max_chars or 20000))
            truncated = len(body) > budget
            body = body[:budget]
            first_pos = int(matching[0].get("page") or 0)
            fmt = rec.get("document_format") or fmt_default
            return {
                "ok": True, "key": key, "title": title, "author": p.get("author", ""),
                "year": p.get("year", ""), "journal": p.get("journal", ""),
                "fulltext_format": fmt, "n_pages_total": len({c.get("heading") for c in chunks if c.get("heading")}),
                "returned_pages": 1, "chars": len(body), "truncated": truncated, "next_page": None,
                "article": requested_article,
                "pages": [{"position": first_pos, "pdf_page": first_pos if fmt == "pdf" else None,
                           "printed_page": "", "locator": requested_article, "text": body}],
            }
        # 回退：从 extracted 全文页文本按条号切片匹配（兼容无 chunks 或旧切块未标条号）
        joined_ext = "\n".join((pg.get("text") or "") for pg in pages)
        sliced_ext = _slice_statute_articles_from_text(joined_ext)
        ext_hit = _find_article_in_sliced(sliced_ext, requested_article)
        if ext_hit:
            _lbl, chap, art_body = ext_hit
            full_body = f"{chap}\n\n{art_body}" if chap else art_body
            budget = max(500, int(max_chars or 20000))
            truncated = len(full_body) > budget
            full_body = full_body[:budget]
            fmt = rec.get("document_format") or fmt_default
            return {
                "ok": True, "key": key, "title": title, "author": p.get("author", ""),
                "year": p.get("year", ""), "journal": p.get("journal", ""),
                "fulltext_format": fmt, "n_pages_total": len(sliced_ext),
                "returned_pages": 1, "chars": len(full_body), "truncated": truncated, "next_page": None,
                "article": requested_article, "chapter": chap, "source": "extracted",
                "pages": [{"position": 1, "pdf_page": 1 if fmt == "pdf" else None,
                           "printed_page": "", "locator": requested_article, "text": full_body}],
            }
        available = []
        for c in chunks:
            heading = _article_label(c.get("heading"))
            if heading and heading not in available:
                available.append(heading)
        if not available:
            available = [lbl for lbl, _ch, _bd in sliced_ext]
        return {"ok": False, "reason": "article_not_found", "key": key, "title": title,
                "detail": f"未找到{requested_article}；已识别条文范围："
                          + (f"{available[0]} 至 {available[-1]}" if available else "无")}

    lo = max(1, int(from_page or 1))
    # pages 只保存有文字的页；混合 PDF 若有一页 OCR 仍失败，页码会有空洞。
    # 不能用 len(pages) 当末页，否则 [1, 3] 会把真实第 3 页误裁掉。
    last_page = max([int(pg.get("page", 0) or 0) for pg in pages]
                    + [int(rec.get("total_pages", 0) or 0)])
    hi = int(to_page) if to_page else last_page
    try:
        import page_map as PM
    except Exception:
        PM = None

    out, used, truncated, next_page = [], 0, False, None
    budget = max(500, int(max_chars or 20000))
    for pg in pages:
        n = int(pg.get("page", 0) or 0)
        if n < lo or n > hi:
            continue
        txt = (pg.get("text") or "").strip()
        if not txt:
            continue
        if used + len(txt) > budget and out:      # 至少给一页，别因预算太小返回空
            truncated, next_page = True, n
            break
        used += len(txt)
        fmt = rec.get("document_format") or p.get("fulltext_format") or "pdf"
        pr = PM.printed(key, n) if PM and fmt == "pdf" else {}
        out.append({"position": n, "pdf_page": n if fmt == "pdf" else None,
                    "printed_page": (pr or {}).get("display", ""),
                    "locator": DF.locator_label(fmt, n, pg.get("heading"), pg.get("locator_label")),
                    "text": txt})

    return {"ok": True, "key": key, "title": title,
            "author": p.get("author", ""), "year": p.get("year", ""), "journal": p.get("journal", ""),
            "fulltext_format": rec.get("document_format") or p.get("fulltext_format") or "pdf",
            "n_pages_total": last_page, "returned_pages": len(out),
            "chars": used, "truncated": truncated, "next_page": next_page,
            "pages": out}

# ── 三档索引触发 ──────────────────────────────────────────
@app.post("/index/light")
def index_light_ep():
    # BF9：即时索引此前完全绕开构建锁——与 build 子进程并发重写 papers.jsonl/bm25 会写坏索引。
    # 与 /index/deep(scope=all) 同款约定：忙时返回 {ok:false,busy:true}，前端已能处理 ok:false。
    with _BUILD_LOCK:
        busy = _maintenance_busy_locked()
        if busy:
            return {"ok": False, "busy": True, "msg": busy}
        BUILD["running"] = True; BUILD["stage"] = "light"
        BUILD["started"] = time.time(); BUILD["rc"] = None; BUILD["cancelled"] = False
        BUILD["log"] = ["[light] 即时索引启动…"]   # 不留上次构建的日志尾巴
    try:
        import importlib, index_light as IL
        importlib.reload(IL)
        stats = IL.main()
        try:
            import build_categories as BC
            importlib.reload(BC); BC.main()          # 只读 zotero.sqlite，约 1s；失败不影响词法索引
        except Exception as e:
            log_error("index/light categories", repr(e), traceback.format_exc())
        # BF9：仿 _run_build 的重载窗口——先置未就绪，防 tbl 新旧错位时检索拿到错误的空命中
        R.STATE["ready"] = False
        R.load_all()
        return {"ok": True, **stats["coverage"]}
    except Exception as e:
        log_error("index/light", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "msg": str(e)}, status_code=500)
    finally:
        with _BUILD_LOCK:
            BUILD["running"] = False
            BUILD["stage"] = ""
        # 与 _run_build 收尾对齐：补跑构建期间排队的新法规刷新 / 深索入队 / 异步 BM25 刷新。
        try:
            _drain_post_build_tasks()
        except Exception as e:
            log_error("index/light drain", repr(e))


def _queue_statute_refresh(key: str = ""):
    """连续 add_statute 遇构建锁忙碌时登记排队，当前构建结束后自动补跑轻量刷新与条文索引。"""
    global _STATUTE_REFRESH_PENDING
    with _BUILD_LOCK:
        _STATUTE_REFRESH_PENDING = True
        k = str(key or "").strip()
        if k and k not in _STATUTE_PENDING_KEYS:
            _STATUTE_PENDING_KEYS.append(k)


def _drain_statute_refresh():
    """若存在排队的法规刷新，在构建空闲时自动补跑一次轻量刷新与条文索引。"""
    global _STATUTE_REFRESH_PENDING
    with _BUILD_LOCK:
        if not _STATUTE_REFRESH_PENDING or BUILD["running"] or _backup_running():
            return False
        pending_keys = list(dict.fromkeys(k for k in _STATUTE_PENDING_KEYS if k))
        _STATUTE_REFRESH_PENDING = False
        _STATUTE_PENDING_KEYS.clear()

    def _after_all(rc):
        if rc != 0 or not pending_keys:
            try:
                _drain_post_build_tasks()
            except Exception as e:
                log_error("statute drain post", repr(e))
            return
        only_args = [arg for k in pending_keys for arg in ("--only-stem", T.safe_name(k))]
        started = _run_build(
            "statute",
            ["--scope", "keys:" + ",".join(pending_keys), *only_args, "--skip-sac"],
        )
        if not started:
            for k in pending_keys:
                _queue_statute_refresh(k)

    started = _run_build("all", on_done=_after_all)
    if not started:
        with _BUILD_LOCK:
            _STATUTE_REFRESH_PENDING = True
            for k in pending_keys:
                if k not in _STATUTE_PENDING_KEYS:
                    _STATUTE_PENDING_KEYS.append(k)
        return False
    return True


def _stems_all_in_bm25(stems) -> bool:
    """检查给定 stem 列表的切块是否已全部存在于现有 bm25_ids.json 中。"""
    stems = [T.safe_name(s) for s in (stems or []) if s]
    if not stems:
        return False
    ids_path = C.BM25_DIR / "bm25_ids.json"
    if not ids_path.is_file():
        return False
    try:
        bm25_ids = json.loads(ids_path.read_text(encoding="utf-8"))
        if not isinstance(bm25_ids, list) or not bm25_ids:
            return False
        bm25_set = set(bm25_ids)
        for stem in stems:
            cf = C.CHUNKS / f"{stem}.json"
            if cf.is_file():
                chunks = json.loads(cf.read_text(encoding="utf-8"))
                cids = [c.get("chunk_id") for c in chunks if isinstance(c, dict) and c.get("chunk_id")]
                if not cids or not set(cids).issubset(bm25_set):
                    return False
            else:
                if not any(
                    T.safe_name(str(cid).split("::", 1)[0]) == stem
                    for cid in bm25_set
                ):
                    return False
        return True
    except Exception:
        return False


def _run_cmd_blocking(cmd, log_tag="build"):
    """阻塞运行单个子进程并受 BUILD['proc']/BUILD['job'] 追踪，支持 /build/cancel，全程无黑窗。"""
    env = _child_env()
    p, job = _spawn_build_process(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
        creationflags=C.SUBPROC_NO_WINDOW,
        start_new_session=(sys.platform != "win32"))
    with _BUILD_LOCK:
        BUILD["proc"], BUILD["job"] = p, job
    try:
        out, _ = p.communicate()
    finally:
        with _BUILD_LOCK:
            if BUILD.get("proc") is p:
                BUILD["proc"], BUILD["job"] = None, None
        _close_build_job(job)
    try:
        out_txt = (out or b"").decode("utf-8", errors="replace")
        BUILD["log"].append(f"[{log_tag}] rc={p.returncode}")
        for ln in out_txt.splitlines()[-20:]:
            BUILD["log"].append(ln)
        BUILD["log"] = BUILD["log"][-300:]
    except Exception:
        pass
    return p.returncode


def _bm25_refresh_worker():
    """后台异步线程：在 _BUILD_LOCK 保护下合并刷新全表 BM25 并重载检索器，不与其它建库撞锁。"""
    global _BM25_REFRESH_PENDING, _BM25_REFRESH_RUNNING
    try:
        while True:
            with _BM25_REFRESH_LOCK:
                if not _BM25_REFRESH_PENDING:
                    _BM25_REFRESH_RUNNING = False
                    return
            # 若当前有其它建库或备份占用锁，先让出等待；若因备份占用，则定时重试避免永远悬空
            need_backup_retry = False
            with _BUILD_LOCK:
                if BUILD["running"]:
                    with _BM25_REFRESH_LOCK:
                        _BM25_REFRESH_RUNNING = False
                    return
                if _backup_running():
                    with _BM25_REFRESH_LOCK:
                        _BM25_REFRESH_RUNNING = False
                    need_backup_retry = True
                else:
                    BUILD["running"] = True
                    BUILD["stage"] = "bm25_refresh"
                    BUILD["started"] = time.time()
                    BUILD["rc"] = None
                    BUILD["cancelled"] = False
                    BUILD["log"].append("[bm25_refresh] 后台刷新 BM25 词法索引…")
                    BUILD["log"] = BUILD["log"][-300:]
            if need_backup_retry:
                _schedule_bm25_refresh(delay=15.0)
                return
            with _BM25_REFRESH_LOCK:
                _BM25_REFRESH_PENDING = False
            rc = 0
            try:
                # 仅触发 embed_index 的 BM25 全表重建路径（--force-bm25 确保即使行数碰巧相等也强制重刷）
                cmd = [
                    sys.executable, str(C.APP / "embed_index.py"),
                    "--batch", "32", "--only-stem", "__bm25_refresh_only__", "--force-bm25",
                ]
                rc = _run_cmd_blocking(cmd, log_tag="bm25_refresh")
                BUILD["rc"] = rc
                if rc == 0:
                    try:
                        R.STATE["ready"] = False
                        R.load_all()
                        BUILD["log"].append("[bm25_refresh] BM25 已刷新并重载检索器。")
                    except Exception as e:
                        log_error("bm25_refresh reload", repr(e))
            except Exception as e:
                log_error("bm25_refresh worker", repr(e), traceback.format_exc())
                rc = -1
                BUILD["rc"] = rc
            finally:
                with _BUILD_LOCK:
                    BUILD["running"] = False
                    BUILD["stage"] = ""
            # 若刷新期间有新法规刷新或深索任务排队，一并排空
            try:
                if _drain_statute_refresh():
                    with _BM25_REFRESH_LOCK:
                        _BM25_REFRESH_RUNNING = False
                    return
                _drain_deep_queue()
            except Exception as e:
                log_error("bm25_refresh drain", repr(e))
    except Exception as e:
        log_error("bm25_refresh outer", repr(e), traceback.format_exc())
        with _BM25_REFRESH_LOCK:
            _BM25_REFRESH_RUNNING = False


def _launch_bm25_refresh_now():
    global _BM25_REFRESH_RUNNING, _BM25_REFRESH_TIMER
    with _BM25_REFRESH_LOCK:
        _BM25_REFRESH_TIMER = None
        if not _BM25_REFRESH_PENDING or _BM25_REFRESH_RUNNING:
            return False
        _BM25_REFRESH_RUNNING = True
    threading.Thread(target=_bm25_refresh_worker, daemon=True, name="paperpiggy-bm25-refresh").start()
    return True


def _schedule_bm25_refresh(delay: Optional[float] = None):
    """去重合并地提交一次后台异步 BM25 刷新，彻底消除 MCP 180s 超时。"""
    global _BM25_REFRESH_PENDING, _BM25_REFRESH_TIMER
    wait_s = _BM25_DEBOUNCE_DONE if delay is None else max(0.0, float(delay))
    with _BM25_REFRESH_LOCK:
        _BM25_REFRESH_PENDING = True
        if _BM25_REFRESH_RUNNING:
            return True
        if _BM25_REFRESH_TIMER is not None:
            try:
                _BM25_REFRESH_TIMER.cancel()
            except Exception:
                pass
            _BM25_REFRESH_TIMER = None
        if wait_s <= 0:
            _BM25_REFRESH_RUNNING_NOW = True
        else:
            _BM25_REFRESH_RUNNING_NOW = False
            t = threading.Timer(wait_s, _launch_bm25_refresh_now)
            t.daemon = True
            _BM25_REFRESH_TIMER = t
            t.start()
    if _BM25_REFRESH_RUNNING_NOW:
        _launch_bm25_refresh_now()
    return True


def _drain_post_build_tasks():
    """构建收尾统一排空：优先补跑排队的新法规刷新，再排空深索队列，最后续跑待刷新 BM25。"""
    if _drain_statute_refresh():
        return
    _drain_deep_queue()
    with _BM25_REFRESH_LOCK:
        need_bm25 = _BM25_REFRESH_PENDING and not _BM25_REFRESH_RUNNING and _BM25_REFRESH_TIMER is None
    if need_bm25 and not BUILD["running"]:
        _launch_bm25_refresh_now()

def _child_env():
    """任务五：子进程统一 env——强制 UTF-8 输出（PYTHONIOENCODING）+ 开 UTF-8 模式（PYTHONUTF8=1），
       让 build 子进程稳定输出 UTF-8，server 端按 utf-8 解码不再乱码。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _spawn_build_process(cmd, **kwargs):
    """启动 build 子进程；Windows 必须先成功加入 Job Object 才允许继续运行。"""
    job = _new_build_job()
    proc = None
    try:
        proc = subprocess.Popen(cmd, **kwargs)
        if job is not None:
            job.assign(proc)
        return proc, job
    except Exception:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()  # Popen 持有原进程 HANDLE，不通过裸 PID 寻址
                proc.wait(timeout=5)
            except Exception:
                pass
        _close_build_job(job)
        raise


def _run_build(stage, extra=None, on_done=None, detailed=False):
    # B1：原子「判 running + 置 True」并在调用线程内同步置位（不再等子线程 start() 后才置），
    # 多路触发时后来者立即拿到 running=True → return False，不会并发跑两个子进程。
    with _BUILD_LOCK:
        busy = _maintenance_busy_detail_locked()
        if busy:
            return {"ok": False, **busy} if detailed else False
        BUILD["running"] = True; BUILD["stage"] = stage; BUILD["started"] = time.time()
        BUILD["log"] = [f"[{stage}] 启动…"]; BUILD["rc"] = None
        BUILD["proc"] = None; BUILD["job"] = None; BUILD["cancelled"] = False
        # BF35：整库深索(scope=all)标记——extra 形如 ["--scope","all"]；队列批次是 "keys:..."，不算 bulk
        BUILD["bulk"] = bool(stage == "deep" and "all" in (extra or []))
    # EN-W2：整库深索(scope=all)记下构建前的已深索集合（safe_name(stem)），
    # 成功收尾后与新集合作差 → 本轮真正新深索的篇 → 触发 wiki 更新建议。
    # 队列批次不走这里（keys 已知，由 _on_deep_done 直接触发），避免双算。
    pre_deep = _deep_keys() if BUILD["bulk"] else None
    def run():
        rc, job = None, None
        try:
            env = _child_env()   # 任务五：稳定 UTF-8 输出，避免 build 日志乱码
            cmd = [sys.executable, str(C.APP / "build_all.py"), "--stage", stage] + (extra or [])
            p, job = _spawn_build_process(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                creationflags=C.SUBPROC_NO_WINDOW,   # ★ 不闪黑窗（Windows）
                # macOS/Linux：起在独立进程组，取消时 killpg 连孙进程一起杀
                start_new_session=(sys.platform != "win32"))
            with _BUILD_LOCK:
                BUILD["proc"] = p         # 留 Popen/Job 句柄给 /build/cancel
                BUILD["job"] = job
            for raw in p.stdout:
                BUILD["log"].append(raw.decode("utf-8", errors="replace").rstrip())
                BUILD["log"] = BUILD["log"][-300:]
            # A3：取子进程 returncode（此前 p.wait() 取到却从不检查）。非 0 = 软失败（余额0/PDF异常）。
            rc = p.wait()
            if BUILD.get("cancelled"):
                BUILD["log"].append("[build] 已被用户取消。已完成的部分已保存，可随时继续。")
            elif rc != 0:
                BUILD["log"].append(f"[build] 子进程以非 0 退出（returncode={rc}）——本批未成功完成。")
        except Exception as e:
            log_error(f"build {stage}", repr(e), traceback.format_exc())
            BUILD["log"].append("[build] 异常：" + str(e))
            rc = -1
        finally:
            BUILD["rc"] = rc
            with _BUILD_LOCK:
                BUILD["proc"] = None
                BUILD["job"] = None
            _close_build_job(job)
            # B2：重载期间表句柄、BM25 与题录状态并非原子切换。
            # 重载全程保持 running=True（锁未释放前不接受新 build）+ 短暂 ready=False（检索先返回未就绪，
            # 而非错误的空命中）；load_all 成功后自会把 ready 置回 True。
            try:
                R.STATE["ready"] = False
                R.load_all(); BUILD["log"].append("[build] 索引已重载。")
            except Exception as e:
                BUILD["log"].append("[build] 重载失败：" + str(e))
            with _BUILD_LOCK:
                BUILD["running"] = False
                BUILD["stage"] = ""          # F4：构建结束复位 stage，避免残留 "deep" 让顶栏误报「深索中」
                BUILD["bulk"] = False        # BF35：构建结束复位整库深索标记
            # EN-W2：整库深索成功收尾 → 差集出本轮新深索的篇，触发 wiki 更新建议。
            # 放在索引重载之后：propose_updates 里的检索要用重载后的新表/新题录才准。
            # embedded_keys.txt 存的是 safe_name(stem)，须映射回原始 key 才能给 propose_updates。
            if rc == 0 and not BUILD.get("cancelled") and pre_deep is not None:
                try:
                    new_stems = _deep_keys() - pre_deep
                    if new_stems:
                        newk = [k for k in _load_papers() if T.safe_name(k) in new_stems]
                        _wiki_suggest_async(newk)
                except Exception as e:
                    log_error("wiki suggest (bulk deep)", repr(e))
            # A3/A4：把 returncode 贯通给回调（失败时上层决定退回队列/不推进 sig）。
            if on_done:
                try:
                    on_done(rc)
                except Exception as e:
                    log_error("deep queue on_done", repr(e))
            elif not BUILD.get("cancelled") and not (pre_deep is not None and rc != 0):
                # 被取消时不排空队列——否则子进程一死就立刻起新批，用户会以为取消没生效。
                # ★ 整库深索失败(rc≠0)时也不立刻排空：否则紧接着起的队列批次会把全局 BUILD["rc"]
                #   从非0覆写成0/None（server.py:2535 起手重置 + 空批退0），前端在 deep 忙→闲的
                #   跳变里读到 rc=0/None 就误报「✓ 深索完成」，而其实半个库没入。让失败的整库深索
                #   自然落地(idle, rc≠0)，队列已持久化，改由下次 enqueue / 每日增量 / 重启时排空。
                #   条件 pre_deep is not None ⟺ 本次是整库深索；常规 all/semantic/light/folder 维持原样。
                try:
                    _drain_post_build_tasks()
                except Exception as e:
                    log_error("deep queue drain", repr(e))
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "stage": stage} if detailed else True

# ── 更新知识库（增量 all 档：读 Zotero 新增题录 + 补语义层，不动深索）──
# 前端「更新知识库」按钮 POST /build（此前无此路由、404 被静默吞→按钮假死）。
# _run_build("all") 走 build_all.py 的增量管线（已入库跳过），深索仍由用户手动触发。
@app.post("/build")
def build_ep():
    # 文件夹模式必须走 stage=folder（含 folder_ingest 的 LLM 抽题录），否则手动「更新知识库」
    # 只跑 all 管线、跳过题录抽取，新全文文件永远停留在文件名占位题录（与自动更新循环同一分派）。
    import settings as S
    stage = "folder" if S.source() == "folder" else "all"
    return _run_build(stage, detailed=True)

def _kill_tree(p, job=None):
    """终止建库进程树。子进程（build_all）会派生嵌入/抽取 worker 孙进程，只杀本体它们会变孤儿、
       继续跑继续烧 API 额度。
       Windows：终止本 server 持有的 Job Object，不按 PID 枚举系统进程。
       macOS/Linux：子进程用 start_new_session 起在独立进程组里（见 _run_build 的 Popen），
          这里 killpg 杀整组；拿不到进程组则兜底 terminate。"""
    if sys.platform == "win32":
        if job is not None:
            job.terminate(1)
            return
        # Job 建立前的极小窗口只可能持有 Popen；terminate 使用 Popen 内部的原进程 HANDLE。
        p.terminate()
        return
    else:
        try:
            import os as _os, signal as _sig
            _os.killpg(_os.getpgid(p.pid), _sig.SIGTERM)   # 杀整个进程组（含嵌入/抽取孙进程）
            return
        except Exception as e:
            log_error("build/cancel killpg", repr(e))
    p.terminate()

@app.post("/build/cancel")
def build_cancel():
    """取消正在跑的建库/深索子进程。整库深索(scope=all)此前一旦开始就停不下来，
       可能空跑数小时并烧掉 API 额度。深索是增量的：已完成的篇已落盘，随时可继续。
       同时暂停深索队列——否则子进程一死，_drain_deep_queue 立刻起新批。"""
    with _BUILD_LOCK:
        p, job = BUILD.get("proc"), BUILD.get("job")
        if not BUILD["running"] or p is None:
            return JSONResponse({"ok": False, "detail": "当前没有正在运行的任务"}, status_code=409)
        BUILD["cancelled"] = True
    try:
        with _Q_LOCK:
            QUEUE["paused"] = True
            _q_persist()
    except Exception as e:
        log_error("build/cancel pause-queue", repr(e))
    try:
        _kill_tree(p, job)   # Job/进程组都引用原对象，不会命中复用后的 PID
    except Exception as e:
        log_error("build/cancel", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": f"终止失败：{e}"}, status_code=500)
    BUILD["log"].append("[build] 收到取消请求，正在停止…")
    return {"ok": True, "stage": BUILD.get("stage"), "queue_paused": True}

@app.get("/build/status")
def build_status():
    return {"running": BUILD["running"], "stage": BUILD["stage"],
            "log": BUILD["log"][-300:], "started": BUILD["started"],
            # cancellable：有活着的子进程句柄才能取消（供前端决定是否显示「取消」按钮）
            "cancellable": bool(BUILD["running"] and BUILD.get("proc") is not None),
            "cancelled": bool(BUILD.get("cancelled")),
            "rc": BUILD.get("rc")}   # 构建返回码：前端据此区分「更新完成」与「更新失败」（余额0/子进程崩溃）

@app.post("/index/retry_no_text")
def retry_no_text():
    """兼容旧路由名：清除全文附件提取失败终态与旧产物，让用户修好附件后重新深索。"""
    notext = _deep_no_text_keys()   # safe_name(stem) 集合
    if not notext:
        return {"ok": True, "cleared": 0, "msg": "当前没有待重试的全文附件提取失败篇。"}
    papers = _load_papers()
    keys = [k for k, p in papers.items()
            if (p.get("stem") or T.safe_name(k)) in notext]
    if not keys:
        return {"ok": True, "cleared": 0, "msg": "无正文标记对应的篇已不在库中。"}
    try:
        import folder_ingest as FI
        FI._purge_key_artifacts(keys)   # 清深索标记 + 删 extracted/chunks/pagemap/summaries
        import deep_extract_status as DES
        DES.remove([(papers.get(k) or {}).get("stem") or T.safe_name(k) for k in keys])
    except Exception as e:
        log_error("retry_no_text purge", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=500)
    return {"ok": True, "cleared": len(keys),
            "msg": f"已清除 {len(keys)} 篇的提取失败状态与旧产物；修好附件后重新深索，会自动尝试本地 OCR。"}

# ── 文件夹模式：建库（后台，含 N 次 LLM 抽题录）+ 拖入入库 ──
@app.post("/index/folder_build")
def index_folder_build():
    import settings as S
    if S.source() != "folder":
        return JSONResponse({"ok": False, "msg": "当前非文件夹模式"}, status_code=400)
    try:
        import folder_meta as FM
        ready = FM.available()
    except Exception:
        ready = False
    if not ready:
        return JSONResponse({"ok": False, "need_key": True,
                             "msg": "未配置 API Key（用于自动抽取题录）；也可先建粗库（文件名题名），配好 Key 后再更新"},
                            status_code=200)  # 200 + need_key：前端可选择继续无 key 建库
    return {"ok": _run_build("folder")}

@app.post("/index/folder_build_nokey")
def index_folder_build_nokey():
    """无 key 也建库：folder_ingest 在无 key 时正常退出（退回文件名题名），仍能建词法层。"""
    import settings as S
    if S.source() != "folder":
        return JSONResponse({"ok": False, "msg": "当前非文件夹模式"}, status_code=400)
    return {"ok": _run_build("folder")}


class FolderMetaUpdateQ(BaseModel):
    key: str
    meta: Dict[str, Any] = Field(default_factory=dict)
    clear_needs_review: bool = True


@app.post("/folder/meta")
def update_folder_meta(q: FolderMetaUpdateQ):
    """人工核对/编辑文件夹模式单篇题录，并写入 meta_source='manual' 锁定以防被自动重抽覆盖。"""
    import folder_meta as FM
    import folder_ingest as FI
    import folder_source as FS
    cache = FS._load_cache()
    entry = dict(cache.get(q.key) or {})
    cur_meta = dict(entry.get("meta") or {})
    allowed = set(FM.META_FIELDS)
    for k, v in (q.meta or {}).items():
        if k in allowed:
            cur_meta[k] = str(v or "").strip()
    if not cur_meta.get("title"):
        p = _load_papers().get(q.key) or {}
        cur_meta["title"] = p.get("title") or q.key
    entry["meta"] = cur_meta
    entry["meta_source"] = "manual"
    if q.clear_needs_review:
        entry["needs_review"] = False
    file_path = entry.get("file") or ((_load_papers().get(q.key) or {}).get("fulltext_path") or "")
    if file_path and Path(file_path).exists() and not entry.get("sha1"):
        entry["sha1"] = FI._file_sha1(file_path)
    with FI._CACHE_LOCK:
        cache[q.key] = entry
    FI._save_cache(cache)
    return {"ok": True, "key": q.key, "meta": cur_meta, "meta_source": "manual",
            "needs_review": bool(entry.get("needs_review", False))}

def _dedupe_name(dst):
    """同名不同容→加序号后缀，避免覆盖。"""
    if not dst.exists():
        return dst
    stem, suf = dst.stem, dst.suffix
    i = 2
    while True:
        cand = dst.with_name(f"{stem} ({i}){suf}")
        if not cand.exists():
            return cand
        i += 1

class IngestFile(BaseModel):
    name: str
    content_b64: str                              # 文件内容 base64（避免依赖 python-multipart）

class IngestQ(BaseModel):
    files: List[IngestFile] = []

@app.post("/ingest/files")
def ingest_files(q: IngestQ):
    """拖入/选择的支持格式文件复制进受管文件夹 → 去重 → 后台 folder build。
       用 JSON base64 而非 multipart，避免分发版缺 python-multipart。"""
    import settings as S, hashlib as _hl, base64 as _b64
    if S.source() != "folder":
        return JSONResponse({"ok": False, "msg": "仅文件夹模式支持拖入入库"}, status_code=400)
    folder = S.folder_dir()
    if not folder:
        return JSONResponse({"ok": False, "msg": "未配置受管文件夹"}, status_code=400)
    if BUILD["running"]:
        return JSONResponse({"ok": False, "msg": "正在建库/入库中，请稍后再拖入", "building": True}, status_code=409)
    fp = Path(folder)
    # R2：先按文件大小建索引，只有大小撞车的候选才按需算 sha1（并缓存），
    # 避免每拖一篇就把受管文件夹里每个全文文件全量读盘算 sha1。
    size_index = {}          # size -> [paths]
    import folder_source as FS
    for raw in FS.scan(str(fp)):
        p = Path(raw)
        try:
            size_index.setdefault(p.stat().st_size, []).append(p)
        except Exception:
            pass
    _sha1_cache = {}         # path -> sha1（仅对大小相同的候选按需算一次）
    def _is_dup(data):
        cands = size_index.get(len(data))
        if not cands:
            return False
        h = _hl.sha1(data).hexdigest()
        for p in cands:
            hp = _sha1_cache.get(p)
            if hp is None:
                try:
                    hp = _hl.sha1(p.read_bytes()).hexdigest()
                except Exception:
                    hp = ""
                _sha1_cache[p] = hp
            if hp and hp == h:
                return True
        return False
    added, skipped, failed = [], [], []
    for f in (q.files or []):
        name = f.name or "untitled"
        if not DF.supported_file(name):
            failed.append({"name": name, "reason": "不支持的格式"}); continue
        try:
            data = _b64.b64decode((f.content_b64 or "").split(",")[-1])
            if _is_dup(data):
                skipped.append(name); continue
            dst = _dedupe_name(fp / Path(name).name)
            dst.write_bytes(data)
            # 把新写入的文件计入索引/缓存，供同批后续文件去重（原逻辑靠 existing.add）
            size_index.setdefault(len(data), []).append(dst)
            _sha1_cache[dst] = _hl.sha1(data).hexdigest()
            added.append(dst.name)
        except Exception as e:
            failed.append({"name": name, "reason": str(e)})
    try:
        import folder_meta as FM
        ready = FM.available()
    except Exception:
        ready = False
    building = False
    if added:
        building = _run_build("folder")   # 后台增量：只处理新 key（幂等）；无 key 时 folder_ingest 退文件名
    return {"ok": True, "added": len(added), "added_names": added,
            "skipped": len(skipped), "failed": failed,
            "building": building, "need_key": (not ready)}

@app.post("/index/semantic")
def index_semantic_ep():
    return {"ok": _run_build("semantic")}

class DeepQ(BaseModel):
    scope: str = "all"

@app.post("/index/deep")
def index_deep_ep(q: DeepQ):
    # C7/A1：手动深索不再静默丢弃。
    #  - scope="keys:k1,k2..."（勾选若干篇深索）→ 走持久队列 enqueue_deep：撞锁自动排队、
    #    崩溃可回灌续跑，绝不因忙而蒸发。返回真正入队数 queued。
    #  - scope="all"（整库深索）→ 忙时返回 {ok:false,busy:true} 让前端提示「已有任务在跑」，
    #    而非假装成功。
    scope = (q.scope or "all").strip()
    if scope.startswith("keys:"):
        raw = scope[len("keys:"):]
        keys = [k for k in (raw.split(",")) if k.strip()]
        queued = enqueue_deep(keys)
        return {"ok": True, "queued": len(queued), "scope": scope}
    started = _run_build("deep", ["--scope", scope])
    if not started:
        return {"ok": False, "busy": True, "scope": scope}
    return {"ok": True, "queued": scope, "scope": scope}

# ── #7：Agent 驱动深索（切块→Agent写摘要→带摘要嵌入，一趟完成，阻塞式逐批）──
class DeepAgentSummary(BaseModel):
    key: str
    summary: str = ""

class DeepAgentQ(BaseModel):
    summaries: Optional[List[DeepAgentSummary]] = None   # 带上一批 Agent 写的摘要则先写盘+嵌入
    batch: int = 15

def _run_stage_blocking(stage, extra=None):
    """阻塞跑一段建库阶段；仍发布 Popen/Job 句柄，允许 /build/cancel 安全停止。

    当 stage == "deep_embed" 且满足纯摘要回填（agent_summary_repair / sac_backfill / --skip-bm25）
    或 deep_agent 延后 BM25 刷新（--defer-bm25）时，直接调用 embed_index.py 并传入 --skip-bm25，
    把 200+ 秒的全表 BM25 阻塞降到秒级（新增切块由后台去重线程异步刷新 BM25 并重载检索器）。
    """
    extra_list = list(extra or [])
    if stage == "deep_embed":
        cur_stage = str(BUILD.get("stage") or "")
        defer_bm25 = ("--defer-bm25" in extra_list)
        skip_bm25 = (
            "--skip-bm25" in extra_list
            or defer_bm25
            or cur_stage in ("agent_summary_repair", "sac_backfill")
        )
        if skip_bm25:
            embed_args = [a for a in extra_list if a not in ("--skip-bm25", "--defer-bm25")]
            if defer_bm25:
                # 新增切块同步入向量表，跳过同步 BM25 重建（紧接着由 _schedule_bm25_refresh 在后台刷新）
                cmd = [sys.executable, str(C.APP / "embed_index.py"), "--batch", "32", "--defer-bm25", *embed_args]
            else:
                cmd = [sys.executable, str(C.APP / "embed_index.py"), "--batch", "32", "--skip-bm25", *embed_args]
            rc = _run_cmd_blocking(cmd, log_tag=f"{cur_stage or 'deep_embed'}:embed")
            if rc != 0:
                return rc
            # 非纯摘要修补场景软运行 page_map（增量为秒级；失败不阻断）
            if cur_stage not in ("agent_summary_repair", "sac_backfill"):
                try:
                    _run_cmd_blocking([sys.executable, str(C.APP / "page_map.py"), "--all"],
                                      log_tag="deep_agent:pagemap")
                except Exception as e:
                    log_error("deep_embed pagemap", repr(e))
            return 0
    cmd = [sys.executable, str(C.APP / "build_all.py"), "--stage", stage] + extra_list
    return _run_cmd_blocking(cmd, log_tag=f"deep_agent:{stage}")

def _extracted_excerpt(stem, limit=1800):
    """取该篇提取正文前 ~limit 字，供 Agent 写摘要。无提取文本（未切块/扫描件）→ ""。"""
    f = C.EXTRACTED / f"{stem}.json"
    if not f.exists():
        return ""
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return ""
    txt = "\n".join((pg.get("text") or "") for pg in rec.get("pages", []))
    return txt[:limit]

def _deep_agent_run(q: DeepAgentQ):
    import sac as SAC
    wrote = 0
    bm25_refresh_needed = False
    # ① 带 summaries：写进 summaries.json，再阻塞跑 deep_embed 把上一批带摘要嵌入（标记已深索）
    if q.summaries:
        result = SAC.write_summaries([{"key": s.key, "summary": s.summary} for s in q.summaries])
        if result["errors"]:
            return {"ok": False, "stage": "summary_validation", "wrote": 0,
                    "summary_errors": result["errors"],
                    "error": "本批摘要未通过质量检查，整批未写入；请修正后重新提交"}
        wrote = result["written"]
        accepted_stems = result.get("accepted_keys") or [T.safe_name(s.key) for s in q.summaries if s.key]
        already_in_bm25 = _stems_all_in_bm25(accepted_stems)
        embed_extra = ["--skip-bm25"] if already_in_bm25 else ["--skip-bm25", "--defer-bm25"]
        # BF16：接住子阶段退出码——此前 rc≠0（余额不足/网络断）也照样返回 ok:true，
        # agent 会向用户误报「已嵌入入库」，实际一篇都没进。
        rc = _run_stage_blocking("deep_embed", embed_extra)
        if rc != 0:
            return {"ok": False, "stage": "deep_embed",
                    "error": f"深索子阶段失败(rc={rc})：可能是 API 余额不足或网络问题，请稍后重试"}
        bm25_refresh_needed = not already_in_bm25
        try:                              # 嵌入后重载索引，让新深索的篇立刻可语义检索
            R.STATE["ready"] = False
            R.load_all()
        except Exception as e:
            log_error("deep_agent reload", repr(e))
        # EN-W2 Ingest 扳机：Agent 深索循环也要触发 wiki 更新建议。本批 summaries 的 key 已成功嵌入并重载，
        # 逐一分析哪些综合页引用了它们、是否需标脏/重生（整库 pre_deep 差集路径不覆盖此 Agent 循环）。
        try:
            _wiki_suggest_async([s.key for s in q.summaries])
        except Exception as e:
            log_error("deep_agent wiki suggest", repr(e))
    # ② 选下一批 pending-deep（有PDF、未深索、非扫描件），阻塞跑 deep_prepare(extract+chunk)
    finished = False
    try:
        papers = _load_papers(); deepk = _deep_keys(); notext = _deep_no_text_keys()
        cand = [p for p in papers.values()
                if p.get("has_fulltext") and not is_deep(p["key"], deepk)
                and T.safe_name(p["key"]) not in notext]
        batch_n = max(1, int(q.batch or 15))
        batch = cand[:batch_n]
        to_summarize = []
        if batch:
            keys = [p["key"] for p in batch]
            # BF16：deep_prepare 失败（抽取/切块子进程崩）时 excerpt 都是空的，agent 拿去写摘要毫无意义
            rc = _run_stage_blocking("deep_prepare", ["--scope", "keys:" + ",".join(keys)])
            if rc != 0:
                return {"ok": False, "stage": "deep_prepare",
                        "error": f"深索子阶段失败(rc={rc})：可能是 API 余额不足或网络问题，请稍后重试"}
            for p in batch:
                to_summarize.append({"key": p["key"], "title": p.get("title", ""),
                                     "excerpt": _extracted_excerpt(p["stem"])})
        finished = (len(batch) == 0)
    finally:
        if bm25_refresh_needed:
            # 无论本批后续 deep_prepare 是否报错，只要本批已写入向量，就必须排期刷新 BM25；
            # 末批立即刷新，多批循环中间防抖 60s 避免与下一批 Agent 摘要生成抢锁
            _schedule_bm25_refresh(delay=_BM25_DEBOUNCE_DONE if finished else _BM25_DEBOUNCE_MORE)
    manifest = json.loads(C.INDEX_MANIFEST.read_text(encoding="utf-8")) if C.INDEX_MANIFEST.exists() else {}
    # ③ 汇总返回。finished=没有更多待处理（末批：summaries 已提交且无新篇也能收尾）
    return {"ok": True, "wrote": wrote, "to_summarize": to_summarize,
            "done": len(_deep_keys()),
            "with_fulltext": manifest.get("with_fulltext", manifest.get("with_pdf", 0)),
            "with_pdf": manifest.get("with_pdf", 0),
            "remaining": max(0, len(cand) - len(batch)),
            "finished": finished,
            "bm25_refresh_scheduled": bm25_refresh_needed}

@app.post("/index/deep_agent")
def index_deep_agent(q: DeepAgentQ):
    """#7：Agent 驱动深索的单批处理（阻塞，可跑 30-60s）。尊重构建锁：有其它构建在跑→busy。
       用法见 MCP 工具 deep_index：首次不带 summaries→返回 to_summarize；带 summaries 再调→
       嵌入上一批+返回下一批；循环至 finished=true。"""
    global _BM25_REFRESH_TIMER
    with _BM25_REFRESH_LOCK:
        # 新批次到达时取消上一批尚未触发的防抖定时器，避免在多批循环中途抢占 _BUILD_LOCK
        if _BM25_REFRESH_TIMER is not None:
            try:
                _BM25_REFRESH_TIMER.cancel()
            except Exception:
                pass
            _BM25_REFRESH_TIMER = None
    with _BUILD_LOCK:
        busy = _maintenance_busy_locked()
        if busy:
            return {"ok": False, "busy": True, "msg": busy}
        BUILD["running"] = True; BUILD["stage"] = "deep_agent"
        BUILD["started"] = time.time(); BUILD["rc"] = None
        BUILD["cancelled"] = False       # BF14：每次构建开始都复位取消标记，避免上次取消残留误报
    try:
        return _deep_agent_run(q)
    except Exception as e:
        log_error("index/deep_agent", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=200)
    finally:
        with _BUILD_LOCK:
            BUILD["running"] = False
            BUILD["stage"] = ""          # F4：deep_agent 结束同样复位 stage
        try:
            _drain_post_build_tasks()    # 与 _run_build/light 收尾对齐：补跑排队法规刷新/深索入队/异步BM25
        except Exception as e:
            log_error("deep_agent drain", repr(e))

# ── 补生成检索摘要（SAC backfill）────────────────────────────
# 给「已深索但没有检索摘要」的篇：读切块生成 ~150 字摘要 → 写 summaries.json →
# 撤销其深索标记 → 跑 deep_embed 重嵌入（带摘要前缀）。摘要只有重嵌入后才对检索生效，
# 所以这一步必然要重嵌入；切块/提取产物保留不删，embed_index add 前按 key 删旧行、无重复。
def _backfill_gap_stems(only=None):
    """可补生成的候选 stem：已深索、摘要缺失或异常、且正文可用。
       only 给定（stem 集合）时只取其中的，用于「为某一篇/某几篇生成」。"""
    deep = _deep_keys(); sumk = _summary_keys(); notext = _deep_no_text_keys()
    gap = [s for s in deep if s not in sumk and s not in notext]
    if only is not None:
        only = set(only)
        gap = [s for s in gap if s in only]
    return gap

def _chunk_title_body(stem, n_body=6):
    """读该 stem 的切块文件，取 title + 前 n_body 块正文供生成摘要。无块→(None, None)。"""
    f = C.CHUNKS / f"{stem}.json"
    if not f.exists():
        return None, None
    try:
        cs = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    if not cs:
        return None, None
    title = cs[0].get("title", "") or stem
    body = "\n".join(c.get("text", "") for c in cs[:n_body])
    return title, body

def _unmark_deep(stems):
    """从 embedded_keys.txt 撤销这些 stem 的「已深索」标记（保序重写，保留其它行）。
       调用时已持 BUILD 锁（无 build/embed 子进程在写此文件），单进程内安全。"""
    stems = set(s for s in stems if s)
    if not stems:
        return
    ek = C.STATE / "embedded_keys.txt"
    with _BACKFILL_LOCK:
        try:
            if not ek.exists():
                return
            lines = ek.read_text(encoding="utf-8").splitlines()
            kept = [l for l in lines if l.strip() and l.strip() not in stems]
            ek.write_text("".join(l + "\n" for l in kept), encoding="utf-8")
        except Exception as e:
            log_error("unmark_deep", repr(e))

def _sac_backfill_worker(gap):
    import sac as SAC
    try:
        def _items():
            for stem in gap:
                title, body = _chunk_title_body(stem)
                if title is None:      # 无切块（扫描件/产物缺失）→ 无法补，跳过
                    continue
                yield (stem, title, "", body)
        def _prog(n, fail):
            with _BACKFILL_LOCK:
                BACKFILL["done"] = n; BACKFILL["fail"] = fail
        n, fail = SAC.gen_missing(_items(), log=lambda m: BUILD["log"].append(m), on_progress=_prog)
        with _BACKFILL_LOCK:
            BACKFILL["done"] = n; BACKFILL["fail"] = fail
        if n <= 0:
            with _BACKFILL_LOCK:
                BACKFILL["phase"] = ""
                BACKFILL["msg"] = f"未生成摘要（失败 {fail}，请检查 API key / 额度 / 网络）。"
            return
        # 只对本轮真正拿到摘要的篇撤标 + 重嵌入
        newly = [s for s in gap if s in SAC.summary_keys()]
        _unmark_deep(newly)
        with _BACKFILL_LOCK:
            BACKFILL["phase"] = "重嵌入中"; BACKFILL["at"] = time.time()
        rc = _run_stage_blocking("deep_embed")
        try:
            R.STATE["ready"] = False; R.load_all()
        except Exception as e:
            log_error("sac_backfill reload", repr(e))
        with _BACKFILL_LOCK:
            BACKFILL["phase"] = ""
            BACKFILL["msg"] = (f"已为 {n} 篇补上检索摘要并重嵌入 ✓" if rc == 0
                               else f"已生成 {n} 篇摘要，但重嵌入失败(rc={rc})，可稍后重试补生成。")
    except Exception as e:
        log_error("sac_backfill worker", repr(e), traceback.format_exc())
        with _BACKFILL_LOCK:
            BACKFILL["phase"] = ""; BACKFILL["msg"] = "补生成异常：" + str(e)
    finally:
        with _BACKFILL_LOCK:
            BACKFILL["running"] = False; BACKFILL["at"] = time.time()
        with _BUILD_LOCK:
            BUILD["running"] = False; BUILD["stage"] = ""
        try:
            _drain_post_build_tasks() # 收尾补跑排队法规刷新/深索入队/异步BM25
        except Exception as e:
            log_error("sac_backfill drain", repr(e))

class SacBackfillQ(BaseModel):
    keys: Optional[List[str]] = None   # 原始 key 列表；给定则只为这几篇生成（单篇/指定范围），空=全部缺摘要的篇


class AgentSummaryItem(BaseModel):
    key: str
    summary: str


class AgentSummaryRepairQ(BaseModel):
    summaries: List[AgentSummaryItem]


@app.post("/maintenance/summaries/agent")
def maintenance_agent_summaries(q: AgentSummaryRepairQ):
    """接收 Agent 编写的摘要，并只重嵌入指定文献。

    该入口严格尊重 generator=agent；质量检查整批原子拒绝。重嵌入失败时恢复摘要，
    并保留这些 key 的“待深索”状态，避免摘要文件与索引假装一致。
    """
    import sac as SAC
    import settings as S
    if S.sac_conf().get("generator") != "agent":
        return {"ok": False, "wrong_generator": True,
                "msg": "当前检索摘要未选择“交给 Agent 生成”，未写入。"}
    items = [{"key": x.key, "summary": x.summary} for x in q.summaries]
    if not items:
        return {"ok": False, "msg": "没有提交摘要。"}
    snap = SAC.snapshot([x["key"] for x in items])
    with _BUILD_LOCK:
        busy = _maintenance_busy_locked()
        if busy:
            return {"ok": False, "busy": True, "msg": busy}
        BUILD["running"] = True; BUILD["stage"] = "agent_summary_repair"
        BUILD["started"] = time.time(); BUILD["rc"] = None; BUILD["cancelled"] = False
    try:
        result = SAC.write_summaries(items)
        if result["errors"]:
            return {"ok": False, "summary_errors": result["errors"],
                    "msg": "摘要质量检查未通过，整批未写入。"}
        stems = result["accepted_keys"]
        _unmark_deep(stems)
        only_args = [arg for stem in stems for arg in ("--only-stem", stem)]
        rc = _run_stage_blocking("deep_embed", only_args)
        BUILD["rc"] = rc
        if rc != 0:
            SAC.restore(snap)
            return {"ok": False, "stage": "deep_embed", "rc": rc,
                    "msg": "重嵌入失败；已恢复写前摘要，相关文献保留为待重嵌入状态，可安全重试。"}
        try:
            R.STATE["ready"] = False; R.load_all()
        except Exception as e:
            log_error("agent summary reload", repr(e))
        valid, deep = SAC.summary_keys(), _deep_keys()
        missing = [s for s in stems if s not in valid or s not in deep]
        if missing:
            return {"ok": False, "stage": "verify", "missing": missing,
                    "msg": "摘要已写入，但复核未通过，请重试维护。"}
        try:
            _wiki_suggest_async([x["key"] for x in items])
        except Exception as e:
            log_error("agent summary wiki suggest", repr(e))
        return {"ok": True, "written": result["written"], "keys": stems,
                "msg": f"已写入并重嵌入 {result['written']} 篇 Agent 检索摘要。"}
    finally:
        with _BUILD_LOCK:
            BUILD["running"] = False; BUILD["stage"] = ""
        try:
            _drain_post_build_tasks()
        except Exception as e:
            log_error("agent summary drain", repr(e))

@app.post("/index/sac_backfill")
def index_sac_backfill(q: SacBackfillQ = None):
    """生成检索摘要（知识库建设第②步）：为「已深索但缺摘要」的篇生成摘要并重嵌入。
       后台跑，进度见 /index/status.sac_backfill。keys 给定则只为这几篇生成（浏览页单篇⚪点生成）。
       无论当前 generator=off/agent/server，用户点这里都强制用可用 API key 生成一次。"""
    import sac as SAC
    if not SAC.key_available():
        return {"ok": False, "need_key": True,
                "msg": "生成检索摘要需要可用的 AI：请到 设置 → 建库 → 检索摘要，在“PaperPiggy 自动生成”下选择复用 SiliconFlow Key，或填写其他 AI 厂商的 Key 和模型。"}
    only = None
    if q and q.keys:
        only = {T.safe_name(k) for k in q.keys if k}
    gap = _backfill_gap_stems(only=only)
    if not gap:
        return {"ok": True, "started": False, "total": 0,
                "msg": ("这篇已有检索摘要，无需再生成。" if only else "所有已深索文献都已有检索摘要，无需生成。")}
    with _BUILD_LOCK:
        busy = _maintenance_busy_locked()
        if busy:
            return {"ok": False, "busy": True, "msg": busy}
        BUILD["running"] = True; BUILD["stage"] = "sac_backfill"
        BUILD["started"] = time.time(); BUILD["rc"] = None; BUILD["cancelled"] = False
    with _BACKFILL_LOCK:
        BACKFILL.update({"running": True, "phase": "生成摘要中", "done": 0,
                         "total": len(gap), "fail": 0, "msg": "", "at": time.time()})
    threading.Thread(target=_sac_backfill_worker, args=(gap,), daemon=True).start()
    return {"ok": True, "started": True, "total": len(gap)}

@app.get("/summary")
def get_summary(key: str):
    """只读查看某篇的检索摘要（~150 字，AI 生成、给语义检索用的嵌入前缀，不是原文摘要）。
       返回 has_summary / summary / deep（该篇是否已深索——未深索无法生成摘要）。"""
    stem = T.safe_name(key)
    import sac as SAC
    info = SAC.inspect(stem)
    return {"key": key, "deep": stem in _deep_keys(),
            "has_summary": info["valid"], "summary": info["summary"],
            "summary_invalid": bool(info["reason"]), "summary_error": info["reason"]}

# ── 检索 ──────────────────────────────────────────────────
class SearchQ(BaseModel):
    query: str
    topk: int = C.RERANK_TOPK
    sort: Optional[str] = None
    min_weight: float = 0.0                       # 引用权重下限过滤（0=不过滤）
    category: Optional[str] = None                # F11：限定检索范围到某个分类（kbc_/topic:/zotero:）
    source_scope: Optional[str] = None             # all/literature/statute；避免法规正文淹没学术来源
    # 综合层(wiki)页与文献同表同通道，默认参与检索。起草类任务要「只从原始文献出发」时传 false。
    # ⚠ 别以为 source_scope!=all 就等于排除了 wiki——那只是「页 id 不在 papers.jsonl 里」的副作用，
    #   scope=all 时 keys 为 None、那条路根本不跑。真正的开关是这一个（retriever 按 _is_wiki 判定）。
    include_wiki: bool = True

_SEARCH_CTRL_SURROGATE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
_SEARCH_MAX_QUERY_CHARS = 2000


def _sanitize_search_query(raw: str) -> str:
    cleaned = _SEARCH_CTRL_SURROGATE_RE.sub("", str(raw or "")).strip()
    if len(cleaned) > _SEARCH_MAX_QUERY_CHARS:
        cleaned = cleaned[:_SEARCH_MAX_QUERY_CHARS].strip()
    return cleaned


@app.post("/search")
def search(q: SearchQ):
    clean_query = _sanitize_search_query(q.query)
    if not clean_query:
        return JSONResponse({"ok": False, "detail": "检索词不能为空"}, status_code=400)
    if not R.STATE.get("ready"):
        # UX8：两态文案——建过库只是重建/重载窗口（稍等即可），从未建库才需要走向导；
        # 此前一律"先建立即时索引"，害老用户在重载的几秒里被误导去重建。
        msg = (R.STATE.get("error") or
               ("索引正在重建或加载，请稍候几秒再搜" if C.INDEX_MANIFEST.exists()
                else "还没建立索引——请到 设置 → 应用 → 重新查看引导 完成首次建库"))
        return JSONResponse({"error": msg, "ready": False}, status_code=503)
    t0 = time.time()
    keys = _resolve_category_keys(q.category)
    scope = (q.source_scope or "all").strip()
    if scope not in ("all", "literature", "statute"):
        return JSONResponse({"detail": "source_scope 仅支持 all | literature | statute"}, status_code=400)
    if scope != "all":
        papers = _load_papers()
        scope_keys = {k for k, p in papers.items()
                      if ((p.get("itemtype") == "statute") == (scope == "statute"))}
        keys = scope_keys if keys is None else (set(keys) & scope_keys)
        if not keys:
            return {"query": clean_query, "mode": R.STATE.get("mode"), "category": q.category,
                    "source_scope": scope, "include_wiki": bool(q.include_wiki),
                    "took_ms": round((time.time() - t0) * 1000),
                    "results": []}
    try:
        res = R.search(clean_query, q.topk, q.sort, q.min_weight, keys=keys,
                       include_wiki=bool(q.include_wiki))
    except Exception as e:
        # BF36：API 模式下嵌入/重排后端挂了（余额0/断网）此前抛成裸 500「服务器内部错误」，
        # 用户不知道该去哪修——detail 给人话，前端 jpost 已会读 detail 展示。
        log_error("search", repr(e), traceback.format_exc())
        raise HTTPException(status_code=500,
                            detail=f"{e}（→ 请到 设置 检查检索引擎 API Key 或余额）")
    # 给命中行补结构化提取状态；旧 no_text 字段只表示当前终态阻塞。
    try:
        notext = _deep_no_text_keys()
        extract_items = _deep_extract_items()
        papers = _load_papers()
        for x in res:
            k = x.get("key")
            if k:
                p = papers.get(k) or {}
                stem = p.get("stem") or T.safe_name(k)
                x["no_text"] = stem in notext
                x["extract_status"] = _extract_record(
                    stem, extract_items, legacy_deep=is_deep(k), fulltext_format=p.get("fulltext_format", ""))
    except Exception as e:
        log_error("search no_text tag", repr(e))
    return {"query": clean_query, "mode": R.STATE.get("mode"), "category": q.category,
            "source_scope": scope, "include_wiki": bool(q.include_wiki),
            "took_ms": round((time.time() - t0) * 1000), "results": res}

# ── RAG 对话 ──────────────────────────────────────────────
class ChatQ(BaseModel):
    query: str
    history: List[dict] = []
    provider: str = "deepseek"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    topk: int = 6
    sort: Optional[str] = None
    category: Optional[str] = None                # F11：限定对话检索范围到某个分类

SYS_TMPL = (
    "你是严谨的法学文献研究助手。请**只依据下面提供的文献片段**回答用户问题，"
    "每个论点后用 [编号] 标注来源；若不足以回答请如实说明不要编造。回答用中文。\n\n=== 文献片段 ===\n{ctx}"
)

@app.post("/chat")
def chat(q: ChatQ):
    keys = _resolve_category_keys(q.category)
    # C6/A5：检索后端(嵌入/重排 API)挂了不能被误报成「模型没返回内容，请检查对话模型/Key」。
    # 把同步的 R.search 包 try：失败则 hits=[]、记下真因，稍后在 SSE 里先 yield error 再照常作答。
    search_err = None
    hits = []
    if R.STATE.get("ready"):
        try:
            hits = R.search(q.query, q.topk, q.sort, keys=keys)
        except Exception as e:
            log_error("chat search", repr(e))
            search_err = "检索后端暂时不可用（可能余额/网络/超时），本次未附引用"
    ctx = "\n\n".join(
        f"[{i+1}] {h.get('citation','')}\n{(h.get('context') or h.get('text') or '')[:1200]}"
        for i, h in enumerate(hits)
    ) or "（暂无检索结果）"
    messages = ([{"role": "system", "content": SYS_TMPL.format(ctx=ctx)}]
                + list(q.history) + [{"role": "user", "content": q.query}])
    base, model = L.resolve(q.provider, q.base_url, q.model)
    api_key = q.api_key
    # 对话选 SiliconFlow 但没单独填 key 时，自动复用检索引擎已配的 SiliconFlow key（一个 key 通吃，免费模型开箱即用）
    if not api_key and _is_siliconflow_base(base):
        try:
            import settings as S
            api_key = (S.api_conf() or {}).get("key", "") or api_key
        except Exception:
            pass

    def gen():
        yield "data: " + json.dumps({"sources": hits}, ensure_ascii=False) + "\n\n"
        if search_err:      # C6：先把检索失败的真因抛给前端 j.error 分支，再照常让模型作答
            yield "data: " + json.dumps({"error": search_err}, ensure_ascii=False) + "\n\n"
        try:
            for delta in L.chat_stream(messages, base, api_key, model):
                yield "data: " + json.dumps({"delta": delta}, ensure_ascii=False) + "\n\n"
        except Exception as e:
            log_error("chat", repr(e))
            yield "data: " + json.dumps({"error": str(e)}, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")

# ── 备份与恢复 ────────────────────────────────────────────
# 设计见 backup.py 文件头。这里只负责：后台线程 + 进度 + 「正在建索引时拒绝」。
#
# ⚠️ 本节所有错误一律 **HTTP 200 + {"ok": false, "error": ...}**，不用 4xx + msg。
#    原因见 CLAUDE.md §6：前端 jpost() 在非 2xx 时只读 detail/error、**不读 msg**，
#    真实原因会被吞成「/backup/create 400」这种没用的提示。
BACKUP = {
    "running": False, "stage": "", "done": 0, "total": 0,
    "result": None, "error": None, "kind": "", "started_at": 0.0,
    "cancellable": False, "cancel_requested": False, "task_id": 0,
}
_BACKUP_CANCEL = threading.Event()
_BACKUP_WORKER = None
_BACKUP_SEQ = 0


class BackupQ(BaseModel):
    include_index: Optional[bool] = False
    include_key: Optional[bool] = False


class BackupPathQ(BaseModel):
    path: str


def _backup_busy_reason():
    """能不能现在动数据？—— 建索引时打包会得到一个『看着正常、实则损坏』的副本。"""
    if BACKUP["running"]:
        return "已经有一个备份/恢复任务在跑了，等它结束。"
    if BUILD["running"]:
        return "正在建索引（或深索），此时打包会得到损坏的向量库。等它跑完再备份。"
    return None


def _heal_stale_backup_locked():
    """任务线程已消失却仍占槽时自动修复，避免一次异常让维护功能永久假忙。

    新线程从占槽到登记句柄有极短窗口，因此只清理持续 30 秒以上且没有活线程的状态。
    调用方必须持有 _BUILD_LOCK。
    """
    global _BACKUP_WORKER
    if not BACKUP["running"]:
        return False
    worker_alive = bool(_BACKUP_WORKER and _BACKUP_WORKER.is_alive())
    started = float(BACKUP.get("started_at") or 0)
    if worker_alive or not started or time.time() - started < 30:
        return False
    BACKUP.update({
        "running": False, "stage": "已自动释放异常占用",
        "done": 0, "total": 0, "result": {"cleaned_stale": True},
        "error": None, "kind": "", "cancellable": False,
        "cancel_requested": False,
    })
    _BACKUP_CANCEL.clear()
    _BACKUP_WORKER = None
    BUILD["log"].append("[backup] 检测到备份线程已不存在，已自动释放异常占用。")
    return True


def _backup_status_view():
    with _BUILD_LOCK:
        _heal_stale_backup_locked()
        return {k: v for k, v in BACKUP.items()}


def _claim_backup(stage, kind="manual", cancellable=True):
    """原子检查并占用备份槽，避免 check/set 之间被建库线程抢入。"""
    global _BACKUP_SEQ, _BACKUP_WORKER
    with _BUILD_LOCK:
        _heal_stale_backup_locked()
        busy = _backup_busy_reason()
        if busy:
            return busy
        _BACKUP_SEQ += 1
        _BACKUP_CANCEL.clear()
        _BACKUP_WORKER = None
        BACKUP.update({"running": True, "stage": stage, "done": 0, "total": 0,
                       "result": None, "error": None, "kind": kind,
                       "started_at": time.time(), "cancellable": bool(cancellable),
                       "cancel_requested": False, "task_id": _BACKUP_SEQ})
    return None


def _release_backup(task_id=None):
    global _BACKUP_WORKER
    with _BUILD_LOCK:
        if task_id is not None and BACKUP.get("task_id") != task_id:
            return
        BACKUP["running"] = False
        BACKUP["cancellable"] = False
        BACKUP["cancel_requested"] = False
        _BACKUP_WORKER = None


def _backup_schedule(conf):
    """返回前端可直接展示的下次自动备份时间。"""
    auto = bool(conf.get("auto"))
    days = max(1, int(conf.get("every_days") or 7))
    last = conf.get("last_at") or ""
    if not auto:
        return {"next_at": "", "due": False}
    if not last:
        return {"next_at": "", "due": True}
    try:
        last_ts = time.mktime(time.strptime(last, "%Y-%m-%d %H:%M:%S"))
        next_ts = last_ts + days * 86400
        return {
            "next_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(next_ts)),
            "due": time.time() >= next_ts,
        }
    except Exception:
        return {"next_at": "", "due": True}


def _start_backup_worker(kind, stage, include_index=False, include_key=False):
    """统一启动手动/自动备份；返回 (started, busy_reason)。"""
    global _BACKUP_WORKER
    busy = _claim_backup(stage, kind=kind, cancellable=True)
    if busy:
        return False, busy
    task_id = BACKUP["task_id"]
    import backup as BK

    def work():
        try:
            def prog(done, total):
                with _BUILD_LOCK:
                    if BACKUP.get("task_id") == task_id:
                        BACKUP["done"], BACKUP["total"] = done, total

            manifest = BK.create(
                include_index=bool(include_index),
                include_key=bool(include_key),
                on_progress=prog,
                should_cancel=_BACKUP_CANCEL.is_set,
            )
            try:
                import settings as S
                S.save({"backup": {"last_at": manifest["created"]}})
            except Exception:
                pass
            with _BUILD_LOCK:
                if BACKUP.get("task_id") == task_id:
                    BACKUP["result"] = manifest
                    BACKUP["stage"] = "完成"
            if kind == "auto":
                BUILD["log"].append(
                    f"[auto] 已自动备份 → {manifest['path']}（{manifest['size'] / 1e6:.1f} MB）"
                )
        except BK.BackupCancelled:
            with _BUILD_LOCK:
                if BACKUP.get("task_id") == task_id:
                    BACKUP["result"] = {"cancelled": True}
                    BACKUP["error"] = None
                    BACKUP["stage"] = "已停止"
            BUILD["log"].append("[backup] 用户已停止当前备份，临时文件已清理。")
        except Exception as e:
            log_error("auto_backup" if kind == "auto" else "backup_create", repr(e))
            with _BUILD_LOCK:
                if BACKUP.get("task_id") == task_id:
                    BACKUP["error"] = str(e)
                    BACKUP["stage"] = "失败"
        finally:
            _release_backup(task_id)

    worker = threading.Thread(target=work, daemon=True, name=f"paperpiggy-backup-{task_id}")
    with _BUILD_LOCK:
        if BACKUP.get("task_id") == task_id:
            _BACKUP_WORKER = worker
    try:
        worker.start()
    except Exception:
        _release_backup(task_id)
        raise
    return True, None


def _auto_backup_tick():
    """兼容旧定时循环；备份由独立组件调度，不再复制活动资料。"""
    return


class BackupConfQ(BaseModel):
    dir: Optional[str] = None
    auto: Optional[bool] = None
    every_days: Optional[int] = None
    keep: Optional[int] = None
    include_index: Optional[bool] = None


@app.get("/backup/config")
def backup_config_get():
    import settings as S
    import backup as BK
    c = dict(S.DEFAULT["backup"])
    c.update(S.load().get("backup") or {})
    c["effective_dir"] = str(BK.backup_dir())    # dir 为空时的实际落点，前端拿来当 placeholder
    c.update(_backup_schedule(c))
    return {"ok": True, **c}


@app.post("/backup/config")
def backup_config_set(q: BackupConfQ):
    import settings as S
    patch = {k: v for k, v in q.dict().items() if v is not None}
    if "dir" in patch and patch["dir"]:
        p = Path(patch["dir"])
        try:
            p.mkdir(parents=True, exist_ok=True)
            t = p / ".write_test"
            t.write_text("x", encoding="utf-8")
            t.unlink()
        except Exception as e:
            return {"ok": False, "error": f"这个目录写不进去：{p}（{e}）"}
    if patch:
        S.save({"backup": patch})
    return backup_config_get()


@app.get("/backup/list")
def backup_list():
    import backup as BK
    try:
        return {"ok": True, "dir": str(BK.backup_dir()), "items": BK.list_backups()}
    except Exception as e:
        log_error("backup_list", repr(e))
        return {"ok": False, "error": str(e), "items": []}


@app.get("/backup/estimate")
def backup_estimate(with_index: int = 0):
    """让用户在点之前就知道「这一下要写 3.2 GB」，而不是点完等半天。"""
    import backup as BK
    try:
        return {"ok": True, "bytes": BK.estimate(bool(with_index))}
    except Exception as e:
        return {"ok": False, "error": str(e), "bytes": 0}


@app.post("/backup/create")
def backup_create(q: BackupQ = None):
    return {"ok": False, "error": "备份已升级，请使用同页的独立备份任务。"}


@app.get("/backup/status")
def backup_status():
    return {"ok": True, **_backup_status_view()}


@app.post("/backup/cancel")
def backup_cancel():
    with _BUILD_LOCK:
        _heal_stale_backup_locked()
        if not BACKUP["running"]:
            return {"ok": False, "error": "当前没有正在运行的备份。"}
        if not BACKUP.get("cancellable"):
            return {"ok": False, "error": "数据恢复不能中途停止，请等它完成。"}
        BACKUP["cancel_requested"] = True
        BACKUP["stage"] = "正在停止备份"
        _BACKUP_CANCEL.set()
    return {"ok": True, "msg": "已请求停止；当前文件处理完后会清理临时包。"}


@app.post("/backup/inspect")
def backup_inspect(q: BackupPathQ):
    import backup as BK
    try:
        return {"ok": True, **BK.inspect(q.path)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/backup/restore")
def backup_restore(q: BackupPathQ):
    return {"ok": False, "error": "请从备份与恢复页面确认后恢复；旧备份包也可在该页恢复。"}


@app.post("/backup/open_dir")
def backup_open_dir():
    """在资源管理器里打开备份目录（用户要把 zip 拷走/确认云盘同步了没）。"""
    import backup as BK
    d = BK.backup_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(d))  # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(d)])
        else:
            subprocess.Popen(["xdg-open", str(d)])
        return {"ok": True, "dir": str(d)}
    except Exception as e:
        return {"ok": False, "error": str(e), "dir": str(d)}


class BrowserOptionsQ(BaseModel):
    startup_page: Optional[str] = None
    allow_agent_launch: Optional[bool] = None


class BrowserOpenQ(BaseModel):
    by_agent: Optional[bool] = None
    foreground: Optional[bool] = None


@app.get("/browser/config")
def browser_config():
    """只读发现专用浏览器连接与选项（含 startup_page / allow_agent_launch）；不启动、不显示窗口。"""
    import dedicated_browser as DB
    try:
        res = DB.discovery()
        if isinstance(res, dict) and ("startup_page" not in res or "allow_agent_launch" not in res):
            cfg = DB.get_config()
            res.setdefault("startup_page", cfg.get("startup_page", ""))
            res.setdefault("allow_agent_launch", bool(cfg.get("allow_agent_launch", False)))
        return res
    except DB.BrowserError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)


@app.post("/browser/options")
def browser_options(q: BrowserOptionsQ):
    """保存专用浏览器选项（启动主页 startup_page、是否允许 Agent 后台静默拉起 allow_agent_launch）。"""
    import dedicated_browser as DB
    kwargs = {}
    if q.startup_page is not None:
        kwargs["startup_page"] = q.startup_page
    if q.allow_agent_launch is not None:
        kwargs["allow_agent_launch"] = bool(q.allow_agent_launch)
    try:
        if not kwargs:
            return {"ok": True, **DB.get_config()}
        return DB.set_options(**kwargs)
    except DB.BrowserError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/browser/open")
def browser_open(request: Request, q: Optional[BrowserOpenQ] = None):
    """打开专用浏览器：用户点击顶栏按钮或受控 Agent 后台静默拉起。"""
    origin = request.headers.get("origin")
    if ((origin and origin.rstrip("/") != str(request.base_url).rstrip("/"))
            or request.headers.get("sec-fetch-site") == "cross-site"
            or request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"):
        return JSONResponse({"ok": False, "detail": "请从 PaperPiggy 顶栏打开专用浏览器。"}, status_code=403)
    import dedicated_browser as DB
    kwargs = {"foreground": True if (q is None or q.foreground is None) else bool(q.foreground)}
    if q is not None and q.by_agent is not None:
        kwargs["by_agent"] = bool(q.by_agent)
    try:
        return DB.open_browser(**kwargs)
    except DB.BrowserError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=409)


def _extract_browser_jump_url(request: Request, url: str) -> str:
    """兼容标准 URL 编码与未转义的查询串（防止目标链接里的 & 参数被截断）。"""
    from urllib.parse import unquote
    extra_keys = [k for k in request.query_params.keys() if k not in ("url", "reuse", "json")]
    if extra_keys:
        raw_q = str(request.url.query or "")
        m = re.search(r"(?:^|&)url=(.*)$", raw_q)
        if m:
            raw_val = m.group(1)
            raw_val = re.sub(r"&(?:reuse|json)=[01](?=&|$)", "", raw_val)
            if raw_val.lower().startswith(("http%3a", "https%3a")):
                return unquote(raw_val)
            return raw_val
    return url


_JUMP_FORBIDDEN_DESTS = frozenset({
    "image", "script", "style", "font", "media", "audio", "video",
    "object", "embed", "empty", "iframe", "frame", "worker",
    "sharedworker", "serviceworker", "manifest", "track", "xslt",
})


@app.get("/browser/jump")
def browser_jump(
    request: Request,
    url: str = Query(..., description="待通过小猪专用浏览器打开的 http/https 网址"),
    reuse: int = Query(1, description="若小猪浏览器已有完全相同的标签页则直接复用激活"),
    json_mode: int = Query(0, alias="json"),
):
    """供 PaperPiggy 项目内任意 AI 对话与本地文档点击后，将链接定向送入小猪专用浏览器打开。"""
    sec_dest = (request.headers.get("sec-fetch-dest") or "").strip().lower()
    sec_mode = (request.headers.get("sec-fetch-mode") or "").strip().lower()
    sec_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if (
        sec_dest in _JUMP_FORBIDDEN_DESTS
        or sec_mode == "no-cors"
        or (sec_site == "cross-site" and sec_mode != "navigate")
    ):
        msg = "拒绝跨站子资源请求触发浏览器跳转，请直接点击链接访问。"
        if json_mode:
            return JSONResponse({"ok": False, "detail": msg}, status_code=403)
        return HTMLResponse(
            "<!doctype html><html><head><meta charset='utf-8'><title>已拦截跳转</title></head>"
            f"<body><p>{html_mod.escape(msg)}</p></body></html>",
            status_code=403,
        )
    import dedicated_browser as DB
    target_url = _extract_browser_jump_url(request, url)
    try:
        res = DB.open_url(target_url, activate=True, reuse=bool(reuse))
    except DB.BrowserError as e:
        msg = str(e)
        if json_mode:
            return JSONResponse({"ok": False, "msg": msg, "url": target_url}, status_code=409)
        safe_url = html_mod.escape(target_url)
        safe_msg = html_mod.escape(msg)
        return HTMLResponse(
            "<!doctype html><html><head><meta charset='utf-8'><title>未能转入小猪浏览器</title></head>"
            "<body style='font-family:system-ui,sans-serif;padding:24px;line-height:1.6'>"
            f"<h3>未能转入小猪浏览器</h3><p>{safe_msg}</p>"
            f"<p>原链接：<a href='{safe_url}'>{safe_url}</a></p>"
            "</body></html>",
            status_code=409,
        )
    except Exception as e:
        log_error("browser_jump", repr(e))
        if json_mode:
            return JSONResponse({"ok": False, "msg": f"打开失败：{e}"}, status_code=500)
        return HTMLResponse(
            f"<html><body><p>打开失败：{html_mod.escape(str(e))}</p></body></html>",
            status_code=500,
        )
    if json_mode:
        return res
    safe_url = html_mod.escape(res["url"])
    return HTMLResponse(
        "<!doctype html><html><head><meta charset='utf-8'><title>已在小猪浏览器打开</title></head>"
        "<body style='font-family:system-ui,sans-serif;padding:24px;line-height:1.6'>"
        "<h3>已在小猪浏览器打开</h3>"
        f"<p style='word-break:break-all'><a href='{safe_url}'>{safe_url}</a></p>"
        "<p style='color:#666'>此中转标签页可自动关闭或直接关闭。</p>"
        "<script>setTimeout(function(){try{window.close();}catch(e){}},120);</script>"
        "</body></html>"
    )


def _reject_cross_site(request: Request):
    origin = request.headers.get("origin")
    if ((origin and origin.rstrip("/") != str(request.base_url).rstrip("/"))
            or request.headers.get("sec-fetch-site") == "cross-site"):
        return JSONResponse({"ok": False, "detail": "请从 PaperPiggy 设置页操作链接分流器。"}, status_code=403)
    return None


class BrowserRouterConfigQ(BaseModel):
    enabled: Optional[bool] = None
    rules: Optional[List[Any]] = None
    fallback_command: Optional[str] = None


class BrowserRouterRegisterQ(BaseModel):
    open_settings: Optional[bool] = False


class BrowserRouterUnregisterQ(BaseModel):
    force: Optional[bool] = False


@app.get("/browser/router/status")
def browser_router_status():
    """只读返回小猪链接分流器的注册状态、当前系统默认浏览器、兜底浏览器及规则。"""
    import browser_router as BR
    return BR.status()


@app.post("/browser/router/config")
def browser_router_config(request: Request, q: BrowserRouterConfigQ):
    """保存小猪链接分流器配置（开关、扩展分流规则、兜底浏览器命令，带防死循环校验）。"""
    denied = _reject_cross_site(request)
    if denied is not None:
        return denied
    import browser_router as BR
    kwargs = {}
    if q.enabled is not None:
        kwargs["enabled"] = bool(q.enabled)
    if q.rules is not None:
        kwargs["rules"] = q.rules
    if q.fallback_command is not None:
        kwargs["fallback_command"] = q.fallback_command
    try:
        return BR.update_config(**kwargs)
    except BR.RouterError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/browser/router/register")
def browser_router_register(request: Request, q: Optional[BrowserRouterRegisterQ] = None):
    """在 HKCU 注册「PaperPiggy 链接分流器」，自动记住原默认浏览器并按需打开系统默认应用设置。"""
    denied = _reject_cross_site(request)
    if denied is not None:
        return denied
    import browser_router as BR
    open_settings = bool(q.open_settings) if q is not None else False
    try:
        return BR.register_router(open_settings=open_settings)
    except BR.RouterError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/browser/router/unregister")
def browser_router_unregister(request: Request, q: Optional[BrowserRouterUnregisterQ] = None):
    """停用链接分流器并清理 HKCU 注册表项（若当前系统默认仍是分流器，先提示切回原浏览器）。"""
    denied = _reject_cross_site(request)
    if denied is not None:
        return denied
    import browser_router as BR
    force = bool(q.force) if q is not None else False
    try:
        res = BR.unregister_router(force=force)
        if not res.get("ok") and res.get("need_switch_first"):
            return JSONResponse(res, status_code=409)
        return res
    except BR.RouterError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/browser/router/open-settings")
def browser_router_open_settings(request: Request):
    """打开 Windows 系统「默认应用」设置页（ms-settings:defaultapps）。"""
    denied = _reject_cross_site(request)
    if denied is not None:
        return denied
    import browser_router as BR
    try:
        return BR.open_default_apps_settings()
    except BR.RouterError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


# ── 波次 2B：页码覆盖 / 原页渲染 / 文稿体检 / DOCX & Zotero 工具链 / 记忆压缩 ──
class PageMapOverrideQ(BaseModel):
    key: str
    page_map: Dict[str, Any]
    note: str = ""


@app.get("/pagemap/overrides")
def pagemap_overrides_list():
    """列出全部人工核准印刷页码覆盖。"""
    import page_map as PM
    items = PM.list_overrides()
    return {"ok": True, "overrides": items, "total": len(items)}


@app.post("/pagemap/override")
def pagemap_override_set(q: PageMapOverrideQ):
    """设置某篇 PDF 的已核准印刷页码覆盖规则并持久化。"""
    import page_map as PM
    try:
        entry = PM.set_override(q.key, q.page_map, note=q.note)
        return {"ok": True, "override": entry}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("pagemap/override set", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=500)


@app.delete("/pagemap/override/{stem}")
def pagemap_override_clear(stem: str):
    """清除某篇 PDF 的人工核准印刷页码覆盖。"""
    import page_map as PM
    try:
        removed = PM.clear_override(stem)
        return {"ok": True, "stem": stem, "removed": bool(removed)}
    except Exception as e:
        log_error("pagemap/override clear", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


class RenderPageQ(BaseModel):
    key: str
    pdf_page: int
    dpi: int = 160


def _png_dimensions(png_bytes: bytes):
    """从标准 PNG IHDR 块解析 (width, height)，避免无谓解码整张图片。"""
    if isinstance(png_bytes, (bytes, bytearray)) and len(png_bytes) >= 24 and png_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", png_bytes[16:24])
        return int(w), int(h)
    return 0, 0


@app.post("/source/render_page")
def source_render_page(q: RenderPageQ):
    """把库内某篇 PDF 的指定页渲染为临时 PNG（只读，绝不修改原 PDF 或新增未登记 DATA 目录）。"""
    import extract as EX
    key = str(q.key or "").strip()
    if not key:
        return JSONResponse({"ok": False, "detail": "key 不能为空"}, status_code=400)
    p = _load_papers().get(key)
    if not p:
        return JSONResponse({"ok": False, "detail": f"未找到文献 {key}"}, status_code=404)
    p = DF.normalize_record(dict(p))
    pdf_path = str(p.get("pdf_path") or p.get("fulltext_path") or "").strip()
    fmt = str(p.get("fulltext_format") or (DF.detect_format(pdf_path) if pdf_path else "")).strip().lower()
    if fmt != "pdf" or not pdf_path:
        return JSONResponse({"ok": False, "detail": "该文献没有可渲染的本地 PDF 附件"}, status_code=400)
    src_file = Path(pdf_path)
    if not src_file.is_file():
        return JSONResponse({"ok": False, "detail": f"本地 PDF 文件不存在：{pdf_path}"}, status_code=404)
    try:
        req_dpi = int(q.dpi or 160)
        eff_dpi = max(36, min(req_dpi, 300))
        png_bytes = EX.render_pdf_page_png(src_file, int(q.pdf_page), dpi=req_dpi)
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except FileNotFoundError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("source/render_page", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": f"渲染失败：{e}"}, status_code=500)
    out_dir = Path(tempfile.gettempdir()) / "paperpiggy_page_preview"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = T.safe_name(p.get("stem") or key)
    out_path = out_dir / f"{safe_stem}_p{int(q.pdf_page)}_{eff_dpi}dpi.png"
    import atomic_io as AIO
    AIO.atomic_write_bytes(out_path, png_bytes)
    # 清理超出 80 张的旧预览图，防止临时目录无限增长
    try:
        pngs = sorted(out_dir.glob("*.png"), key=lambda x: x.stat().st_mtime, reverse=True)
        for old_p in pngs[80:]:
            old_p.unlink(missing_ok=True)
    except Exception:
        pass
    width, height = _png_dimensions(png_bytes)
    return {
        "ok": True,
        "key": key,
        "title": p.get("title", ""),
        "pdf_page": int(q.pdf_page),
        "dpi": eff_dpi,
        "path": str(out_path.resolve()),
        "width": width,
        "height": height,
        "size_bytes": len(png_bytes),
    }


def _reject_unc_paths(*vals) -> Optional[str]:
    r"""拒绝 Windows UNC / 网络共享路径（\\host\share 或 //host/share），防止 SMB 出站连接。"""
    for v in vals:
        if not v:
            continue
        if isinstance(v, (list, tuple)):
            err = _reject_unc_paths(*v)
            if err:
                return err
            continue
        s = str(v).strip()
        if s.startswith(("\\\\", "//")) or str(Path(s).drive).startswith("\\\\"):
            return f"拒绝访问网络共享(UNC)路径：{s}"
    return None


class AuditDraftQ(BaseModel):
    path: str
    mode: str = "draft"
    profile: str = "general"
    custom_rules: Optional[Dict[str, Any]] = None


@app.post("/tools/audit_draft")
def tools_audit_draft(q: AuditDraftQ):
    """运行 draft_gate 对本地 .docx / .md / .txt 文稿做只读质量与体例体检。"""
    import draft_gate as DG
    raw_path = str(q.path or "").strip()
    if not raw_path:
        return JSONResponse({"ok": False, "detail": "path 不能为空"}, status_code=400)
    unc_err = _reject_unc_paths(raw_path)
    if unc_err:
        return JSONResponse({"ok": False, "detail": unc_err}, status_code=400)
    target = Path(raw_path)
    if not target.exists():
        return JSONResponse({"ok": False, "detail": f"文件不存在：{raw_path}"}, status_code=404)
    if not target.is_file():
        return JSONResponse({"ok": False, "detail": f"目标不是普通文件：{raw_path}"}, status_code=400)
    try:
        return DG.audit_file(
            target,
            mode=str(q.mode or "draft"),
            profile=str(q.profile or "general"),
            custom_rules=q.custom_rules,
        )
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except FileNotFoundError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except Exception as e:
        log_error("tools/audit_draft", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=500)


class DocxKitQ(BaseModel):
    action: str
    inputs: Optional[List[str]] = None
    output_path: Optional[str] = None
    docx_path: Optional[str] = None
    path: Optional[str] = None
    md_path: Optional[str] = None
    src_docx: Optional[str] = None
    out_docx: Optional[str] = None
    template_docx: Optional[str] = None
    pdf_path: Optional[str] = None
    out_dir: Optional[str] = None
    title: str = ""
    author: str = ""
    abstract: str = ""
    keywords: str = ""
    note_mode: str = "footnote"
    run_gate: bool = False
    gate_profile: str = "general"
    author_alias: str = "作者"
    extra_sensitive_terms: Optional[List[str]] = None
    keep_insertions: bool = True
    probe_len: int = 16
    pages: Optional[List[int]] = None
    dpi: int = 150
    with_markup: bool = False
    prefer: str = "auto"
    replacements: Optional[List[Dict[str, str]]] = None
    orig_docx: Optional[str] = None
    tracked_docx: Optional[str] = None
    expected_sha256: Optional[str] = None
    target: Optional[str] = "body"


@app.post("/tools/docx_kit")
def tools_docx_kit(q: DocxKitQ):
    """学术 DOCX 工具箱统一分派：assemble | inspect | build | anonymize | clean_en | accept_revisions | verify_pdf。"""
    import docx_kit as DK
    act = str(q.action or "").strip().lower()
    unc_err = _reject_unc_paths(
        q.inputs, q.output_path, q.docx_path, q.path, q.md_path,
        q.src_docx, q.out_docx, q.template_docx, q.pdf_path, q.out_dir,
        q.orig_docx, q.tracked_docx,
    )
    if unc_err:
        return JSONResponse({"ok": False, "detail": unc_err}, status_code=400)
    try:
        if act == "assemble":
            if not q.inputs:
                return JSONResponse({"ok": False, "detail": "assemble 需要非空 inputs 列表"}, status_code=400)
            res = DK.assemble_markdown(q.inputs, output_path=q.output_path)
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "inspect":
            target = q.docx_path or q.path or q.src_docx
            if not target:
                return JSONResponse({"ok": False, "detail": "inspect 需要 docx_path"}, status_code=400)
            res = DK.inspect_template(target)
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "build":
            if not q.md_path or not q.out_docx:
                return JSONResponse({"ok": False, "detail": "build 需要 md_path 与 out_docx"}, status_code=400)
            res = DK.build_manuscript_docx(
                q.md_path, q.out_docx, template_docx=q.template_docx,
                title=q.title, author=q.author, abstract=q.abstract, keywords=q.keywords,
                note_mode=q.note_mode, run_gate=bool(q.run_gate), gate_profile=q.gate_profile,
            )
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "anonymize":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx:
                return JSONResponse({"ok": False, "detail": "anonymize 需要 src_docx 与 out_docx"}, status_code=400)
            res = DK.anonymize_docx(
                src, q.out_docx,
                author_alias=q.author_alias,
                extra_sensitive_terms=q.extra_sensitive_terms,
            )
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "clean_en":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx:
                return JSONResponse({"ok": False, "detail": "clean_en 需要 src_docx 与 out_docx"}, status_code=400)
            res = DK.clean_en_word_traps(src, q.out_docx)
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "accept_revisions":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx:
                return JSONResponse({"ok": False, "detail": "accept_revisions 需要 src_docx 与 out_docx"}, status_code=400)
            res = DK.accept_revisions_selective(src, q.out_docx, keep_insertions=bool(q.keep_insertions))
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "verify_pdf":
            docx_p = q.docx_path or q.src_docx
            if not docx_p or not q.pdf_path:
                return JSONResponse({"ok": False, "detail": "verify_pdf 需要 docx_path 与 pdf_path"}, status_code=400)
            res = DK.verify_pdf_footnotes(docx_p, q.pdf_path, probe_len=int(q.probe_len or 16))
            return {"action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "render_pdf":
            if not q.pdf_path or not q.out_dir:
                return JSONResponse({"ok": False, "detail": "render_pdf 需要 pdf_path 与 out_dir"}, status_code=400)
            imgs = DK.render_pdf_pages(q.pdf_path, q.out_dir, pages=q.pages, dpi=int(q.dpi or 150))
            return {"ok": True, "action": act, "images": imgs}
        if act == "convert_pdf":
            src = q.docx_path or q.src_docx
            if not src or not q.pdf_path:
                return JSONResponse({"ok": False, "detail": "convert_pdf 需要 docx_path 与 pdf_path"}, status_code=400)
            res = DK.convert_docx_to_pdf(src, q.pdf_path, with_markup=bool(q.with_markup), prefer=str(q.prefer or "auto"))
            return {"action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "strip_comments":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx:
                return JSONResponse({"ok": False, "detail": "strip_comments 需要 src_docx 与 out_docx"}, status_code=400)
            res = DK.strip_comments(src, q.out_docx, expected_sha256=q.expected_sha256)
            return {"ok": True, "action": act, **res}
        if act == "track_changes":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx or not q.replacements:
                return JSONResponse({"ok": False, "detail": "track_changes 需要 src_docx、out_docx 与 replacements"}, status_code=400)
            res = DK.apply_track_changes(
                src, q.out_docx, q.replacements,
                author=str(q.author or "Reviewer"),
                expected_sha256=q.expected_sha256,
                target=str(q.target or "body"),
            )
            return {"action": act, **res}
        if act == "verify_track_changes":
            o = q.orig_docx or q.src_docx
            t = q.tracked_docx or q.docx_path
            if not o or not t:
                return JSONResponse({"ok": False, "detail": "verify_track_changes 需要 orig_docx 与 tracked_docx"}, status_code=400)
            res = DK.verify_track_changes_original(o, t)
            return {"action": act, **res}
        if act == "move_note_refs":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx:
                return JSONResponse({"ok": False, "detail": "move_note_refs 需要 src_docx 与 out_docx"}, status_code=400)
            res = DK.move_note_refs_before_punct(src, q.out_docx, expected_sha256=q.expected_sha256)
            return {"ok": True, "action": act, **res}
        return JSONResponse(
            {"ok": False, "detail": f"未知 action：{q.action}（支持 assemble/inspect/build/anonymize/clean_en/accept_revisions/verify_pdf/render_pdf/convert_pdf/strip_comments/track_changes/verify_track_changes/move_note_refs）"},
            status_code=400,
        )
    except FileNotFoundError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error(f"tools/docx_kit:{act}", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


class ZoteroFieldsQ(BaseModel):
    action: str
    docx_path: Optional[str] = None
    path: Optional[str] = None
    note_kind: str = "footnote"
    before_docx: Optional[str] = None
    after_docx: Optional[str] = None
    src_docx: Optional[str] = None
    out_docx: Optional[str] = None
    specs: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = None
    mapping: Optional[Dict[str, Any]] = None
    zotero_api: Optional[str] = None
    require_pref: bool = True
    strict_verbatim: bool = True
    timeout: float = 30.0
    raise_on_active_fields: bool = False


@app.post("/tools/zotero_fields")
def tools_zotero_fields(q: ZoteroFieldsQ):
    """Zotero 活引注域操作分派：check | export | diff | insert | convert_footnotes | refresh_http | unify_punctuation。"""
    import zotero_fields as ZF
    act = str(q.action or "").strip().lower()
    unc_err = _reject_unc_paths(q.docx_path, q.path, q.before_docx, q.after_docx, q.src_docx, q.out_docx)
    if unc_err:
        return JSONResponse({"ok": False, "detail": unc_err}, status_code=400)
    try:
        api_url = ZF._validate_local_zotero_api(q.zotero_api or ZF.DEFAULT_ZOTERO_API)
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    try:
        if act == "check":
            target = q.docx_path or q.path or q.src_docx
            if not target:
                return JSONResponse({"ok": False, "detail": "check 需要 docx_path"}, status_code=400)
            res = ZF.check_fields(target)
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "export":
            target = q.docx_path or q.path or q.src_docx
            if not target:
                return JSONResponse({"ok": False, "detail": "export 需要 docx_path"}, status_code=400)
            notes = ZF.export_footnotes(target, note_kind=str(q.note_kind or "footnote"))
            return {"ok": True, "action": act, "note_kind": q.note_kind, "total": len(notes), "notes": notes}
        if act == "diff":
            if not q.before_docx or not q.after_docx:
                return JSONResponse({"ok": False, "detail": "diff 需要 before_docx 与 after_docx"}, status_code=400)
            res = ZF.diff_fields(q.before_docx, q.after_docx)
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "insert":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx or q.specs is None:
                return JSONResponse({"ok": False, "detail": "insert 需要 src_docx、out_docx 与 specs"}, status_code=400)
            res = ZF.insert_fields(src, q.out_docx, q.specs, zotero_api=api_url, require_pref=bool(q.require_pref))
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "convert_footnotes":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx or q.mapping is None:
                return JSONResponse({"ok": False, "detail": "convert_footnotes 需要 src_docx、out_docx 与 mapping"}, status_code=400)
            res = ZF.convert_plain_footnotes(
                src, q.out_docx, q.mapping, zotero_api=api_url, strict_verbatim=bool(q.strict_verbatim),
            )
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "refresh_http":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx:
                return JSONResponse({"ok": False, "detail": "refresh_http 需要 src_docx 与 out_docx"}, status_code=400)
            res = ZF.refresh_direct_http(src, q.out_docx, zotero_api=api_url, timeout=float(q.timeout or 30.0))
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "unify_punctuation":
            src = q.src_docx or q.docx_path
            if not src or not q.out_docx:
                return JSONResponse({"ok": False, "detail": "unify_punctuation 需要 src_docx 与 out_docx"}, status_code=400)
            res = ZF.unify_note_punctuation(
                src, q.out_docx, raise_on_active_fields=bool(q.raise_on_active_fields),
            )
            return {"ok": True, "action": act, **res} if isinstance(res, dict) else {"ok": True, "action": act, "result": res}
        if act == "unstick":
            res = ZF.unstick_zotero_dialog()
            return {"action": act, **res}
        return JSONResponse(
            {"ok": False, "detail": f"未知 action：{q.action}（支持 check/export/diff/insert/convert_footnotes/refresh_http/unify_punctuation/unstick）"},
            status_code=400,
        )
    except FileNotFoundError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=404)
    except (ValueError, RuntimeError) as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error(f"tools/zotero_fields:{act}", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


class MemoryCompactQ(BaseModel):
    source: str = "core"
    target: str = "log"
    entry_snippets: Optional[List[str]] = None
    summary_pointer: str = ""
    dry_run: bool = False
    src_space: str = "default"
    dst_space: Optional[str] = None


@app.post("/memory/compact")
def memory_compact(q: MemoryCompactQ):
    """受保护的零丢失项目记忆搬迁压缩：自动全目录备份 + 双边字符与条数守恒校验（支持跨空间）。"""
    import agent_ws as AW
    fn = getattr(AW, "compact_memory_entries", None)
    if not callable(fn):
        return JSONResponse(
            {"ok": False, "detail": "agent_ws.compact_memory_entries 尚未就绪，请等待或升级 agent_ws 模块。"},
            status_code=501,
        )
    try:
        AW.ensure_scaffold()
        res = fn(
            source=q.source,
            target=q.target,
            entry_snippets=q.entry_snippets,
            summary_pointer=q.summary_pointer,
            dry_run=bool(q.dry_run),
            src_space=str(q.src_space or "default"),
            dst_space=(str(q.dst_space).strip() if q.dst_space else None),
        )
        if isinstance(res, dict):
            return res
        return {"ok": True, "result": res}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("memory/compact", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


# ── 多空间分区管理与受控空间自整理端点 ────────────────────────────────
class SpaceCreateQ(BaseModel):
    space_id: str
    name: str
    template: str = "blank"
    description: str = ""
    strict_isolation: Optional[bool] = None


class SpaceUpdateQ(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    archived: Optional[bool] = None


class SpaceMigrateQ(BaseModel):
    src_space: str = "default"
    dst_space: str
    memory_snippets: Optional[List[str]] = None
    memory_target: str = "core"
    summary_pointer: str = ""
    skills: Optional[List[str]] = None
    tools: Optional[List[str]] = None
    tasks: Optional[List[str]] = None
    outputs: Optional[List[str]] = None
    create_if_missing: Optional[Dict[str, Any]] = None
    allow_locked: bool = False
    allow_shared: bool = False
    dry_run: bool = True
    confirm: bool = False


@app.get("/spaces")
def spaces_list(include_archived: bool = False):
    """列出所有工作空间与 4 套一键新建模板。"""
    import space_store as SS
    return {
        "ok": True,
        "spaces": SS.list_spaces(include_archived=bool(include_archived)),
        "templates": SS.list_templates(),
    }


@app.post("/spaces")
def spaces_create(q: SpaceCreateQ):
    """按模板新建工作空间。"""
    import space_store as SS
    try:
        sp = SS.create_space(
            space_id=q.space_id,
            name=q.name,
            template=q.template,
            description=q.description,
            strict_isolation=q.strict_isolation,
        )
        return {"ok": True, "space": sp}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("spaces/create", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.patch("/spaces/{space_id}")
def spaces_update(space_id: str, q: SpaceUpdateQ):
    """更新空间显示名称、说明或归档状态（default 不允许归档）。"""
    import space_store as SS
    try:
        sp = SS.update_space(
            space_id=space_id,
            name=q.name,
            description=q.description,
            archived=q.archived,
        )
        return {"ok": True, "space": sp}
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/spaces/{space_id}/sync_topic_index")
def spaces_sync_topic_index(space_id: str, dry_run: bool = False):
    """Tier 1A：自动备份并幂等补齐漏登主题档案索引行。"""
    import agent_ws as AW
    import space_store as SS
    try:
        sid = SS.resolve_space_id(space_id, require_exists=True)
        return AW.sync_topic_index(space_id=sid, dry_run=bool(dry_run))
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.get("/spaces/{space_id}/drift")
def spaces_drift(space_id: str):
    """Tier 2：只读分析指定空间的跨域漂移与共享工具/定时任务依赖，供生成《空间整理建议单》。"""
    import space_store as SS
    try:
        return SS.analyze_space_drift(space_id=space_id)
    except ValueError as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/spaces/migrate")
def spaces_migrate(q: SpaceMigrateQ):
    """Tier 2：受控跨空间原子搬迁（默认 dry_run=True 预览，正式执行须 confirm=True）。"""
    import space_store as SS
    if not q.dry_run:
        with _BUILD_LOCK:
            busy = _maintenance_busy_locked()
            if busy:
                return JSONResponse({"ok": False, "busy": True, "detail": busy}, status_code=409)
    try:
        return SS.migrate_assets(
            src_space=q.src_space,
            dst_space=q.dst_space,
            memory_snippets=q.memory_snippets,
            memory_target=q.memory_target,
            summary_pointer=q.summary_pointer,
            skills=q.skills,
            tools=q.tools,
            tasks=q.tasks,
            outputs=q.outputs,
            create_if_missing=q.create_if_missing,
            allow_locked=bool(q.allow_locked),
            allow_shared=bool(q.allow_shared),
            dry_run=bool(q.dry_run),
            confirm=bool(q.confirm),
        )
    except (ValueError, FileNotFoundError, FileExistsError) as e:
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)
    except Exception as e:
        log_error("spaces/migrate", repr(e), traceback.format_exc())
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


# ── 应用内更新（版本升级）────────────────────────────────
# 只换 app\（纯代码），data\ / 0_Agent* / models\ 一律不碰 —— 数据安全的保证全在 updater.apply()。
# 分工：server 负责「查新版 + 下载增量包」；真正的替换由 launcher 的 pywebview 桥
# apply_update() 拉起独立 updater 进程执行（因为要先关掉应用、解锁 app\ 里的 .py）。
UPDATE = {"checking": False, "info": None, "checked_at": 0,
          "downloading": False, "done": 0, "total": 0, "zip": None, "error": None}


@app.get("/update/check")
def update_check(force: int = 0):
    """查 GitHub 有没有新版。结果缓存 10 分钟，避免频繁打 GitHub API。"""
    import updater as UPD
    now = time.time()
    if not force and UPDATE["info"] and not UPDATE["info"].get("error") and (now - UPDATE["checked_at"] < 600):
        return {"ok": True, "cached": True, **UPDATE["info"]}
    try:
        info = UPD.check()
        UPDATE["info"] = info
        UPDATE["checked_at"] = 0 if info.get("error") else now
        return {"ok": True, "cached": False, **info}
    except Exception as e:
        log_error("update_check", repr(e))
        return {"ok": False, "error": str(e)}


@app.post("/update/open_installer")
def update_open_installer():
    """在默认浏览器打开当前 Release 的完整安装器；URL 只能来自官方 GitHub Release。"""
    import updater as UPD
    try:
        info = UPDATE.get("info") or UPD.check()
        url = str(info.get("installer_url") or "")
        prefix = f"https://github.com/{UPD.GH_OWNER}/{UPD.GH_REPO}/releases/download/"
        if not url.startswith(prefix) or not url.lower().endswith(".exe"):
            raise ValueError("当前 Release 没有可用的完整安装器")
        if sys.platform == "win32":
            os.startfile(url)  # noqa: S606 —— 固定官方 HTTPS 前缀，交给默认浏览器
        else:
            import webbrowser
            if not webbrowser.open(url):
                raise OSError("系统浏览器未接受打开请求")
        return {"ok": True, "url": url}
    except Exception as e:
        log_error("update open installer", repr(e))
        return JSONResponse({"ok": False, "detail": str(e)}, status_code=400)


@app.post("/update/download")
def update_download():
    """下载 app 增量包到 update\（后台跑，进度见 /update/status）。"""
    import updater as UPD
    if UPDATE["downloading"]:
        return {"ok": False, "error": "已经在下载了"}
    info = UPDATE["info"] or UPD.check()
    if not info.get("has_update"):
        return {"ok": False, "error": "当前已是最新版，没有可下载的更新"}

    UPDATE.update({"downloading": True, "done": 0, "total": 0, "zip": None, "error": None})

    def work():
        try:
            def prog(d, t):
                UPDATE["done"], UPDATE["total"] = d, t
            r = UPD.download(info, progress=prog)
            if r.get("ok"):
                UPDATE["zip"] = r["zip"]
            else:
                UPDATE["error"] = r.get("error") or "下载失败"
        except Exception as e:
            log_error("update_download", repr(e))
            UPDATE["error"] = str(e)
        finally:
            UPDATE["downloading"] = False

    threading.Thread(target=work, daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/update/status")
def update_status():
    return {"ok": True, **{k: UPDATE[k] for k in
            ("downloading", "done", "total", "zip", "error")}}


class MirrorQ(BaseModel):
    mirror_base: str = ""


@app.get("/update/mirror")
def update_mirror_get():
    import settings as S
    return {"ok": True, "mirror_base": (S.load().get("update") or {}).get("mirror_base") or ""}


@app.post("/update/mirror")
def update_mirror_set(q: MirrorQ):
    import settings as S
    v = (q.mirror_base or "").strip()
    S.save({"update": {"mirror_base": v}})
    return {"ok": True, "mirror_base": v}


# ── 静态 UI ───────────────────────────────────────────────
WEB = C.APP / "web"

@app.get("/")
def index():
    # 任务六：显式 charset=utf-8，避免 WebView2 按系统 GBK 解码整页
    return FileResponse(str(WEB / "index.html"), media_type="text/html; charset=utf-8")

app.mount("/static", StaticFiles(directory=str(WEB)), name="static")

import backup_api
backup_api.register(app, sys.modules[__name__])

if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    import backup_runner
    if backup_runner.active_paperpiggy_restore(C.DATA):
        print("小猪正在原位恢复，暂不启动后端；完成后请重新打开。", flush=True)
        sys.exit(0)
    print(f"本地知识库服务启动：http://{C.DAEMON_HOST}:{C.DAEMON_PORT}", flush=True)
    uvicorn.run(app, host=C.DAEMON_HOST, port=C.DAEMON_PORT, log_level="warning")
