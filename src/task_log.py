# -*- coding: utf-8 -*-
"""结构化运行日志 —— 任务级、可复核、可离线审计。

**为什么需要它**：应用原有的 `logs/` 是散装文本日志（谁打印谁负责措辞），
没有任务级结构，无法回答「这次研究任务一共调了哪些工具、各花多久、哪一步出错了、
模型被调用了多少次」。而审计与竞赛复核场景要的正是这个。

落点：`C.LOGS / "task_log.jsonl"`，一行一条 JSON，**只追加、不改写历史行**。
     （刻意复用既有的 C.LOGS，不新增 C.DATA 级路径常量 —— 那会触发 backup.py
      四清单与 check_guides ⑥ 的登记要求，见 CLAUDE.md §5。日志本就属可重建产物。）

**隐私纪律（重要）**：只记参数的**摘要**——键名、值长度、值的 sha1 前 8 位——
绝不记参数原文。检索词、论断原文、文件路径、密钥都可能出现在参数里，而日志是最容易
被整包外发的东西（竞赛要提交、报 bug 要贴）。需要复现某次调用时，用 sha1 前缀比对即可。

**失败静默**：所有写日志的动作都被 try/except 包住。**日志永远不能让主流程失败** ——
记不上就算了，比把一次真实的检索搞崩强。
"""
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import atomic_io
import config as C

_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_SEQ = 0
# 进程级运行号：同一次应用启动内的调用共享它，便于把一次会话的调用串起来看。
_RUN = time.strftime("%Y%m%d-%H%M%S")

# 日志轮转与有界汇总配置（归档文件同样落在 C.LOGS，绝不触碰 C.DATA 根目录）
MAX_LOG_BYTES = 5 * 1024 * 1024
MAX_ARCHIVES = 5
SUMMARY_MAX_RECORDS = 10000
_SUMMARY_MAX_BYTES = 8 * 1024 * 1024
_TAIL_CHUNK_BYTES = 8192

# 模型调用计数器（嵌入 / 重排 / 生成）。由各引擎在自己的热路径上 +1，
# 工具调用结束时取差值，得到「这次调用期间模型被调了几次」。
_MODEL_CALLS = {"embed": 0, "rerank": 0, "llm": 0}


def log_file():
    return C.LOGS / "task_log.jsonl"


def _archive_path(base: Path, idx: int) -> Path:
    return base.with_name(f"{base.stem}.{idx}{base.suffix}")


def _rotate_if_needed_locked(path: Path, incoming_bytes: int):
    """在持有 _WRITE_LOCK 时按体积执行编号轮转：task_log.jsonl -> task_log.1.jsonl ...

    采用“先暂存当前活动文件、再顺移旧归档”的两阶段顺序：
    若 Windows 上外部查看器锁住 task_log.jsonl 导致无法改名，第一步即安全中止，
    绝不会先删/移空历史归档（task_log.1..N.jsonl）而把旧日志全部洗掉。
    """
    max_bytes = int(MAX_LOG_BYTES or 0)
    if max_bytes <= 0 or not path.exists():
        return
    try:
        cur_size = path.stat().st_size
    except OSError:
        return
    if cur_size <= 0 or cur_size + max(0, int(incoming_bytes)) <= max_bytes:
        return

    max_arch = max(0, int(MAX_ARCHIVES or 0))
    if max_arch == 0:
        try:
            path.unlink()
        except OSError:
            pass
        return

    staged = atomic_io.unique_temp_path(path, tag="rot")
    atomic_io.replace_with_retry(path, staged, retries=3)
    try:
        for idx in range(max_arch - 1, 0, -1):
            src = _archive_path(path, idx)
            dst = _archive_path(path, idx + 1)
            if src.exists():
                atomic_io.replace_with_retry(src, dst, retries=3)
        atomic_io.replace_with_retry(staged, _archive_path(path, 1), retries=3)
    except Exception:
        if staged.exists() and not path.exists():
            try:
                atomic_io.replace_with_retry(staged, path, retries=3)
            except OSError:
                pass
        raise

    # 若运行期调小过 MAX_ARCHIVES，顺手清理超出上限的旧编号归档。
    prefix = f"{path.stem}."
    suffix = path.suffix
    try:
        for item in path.parent.iterdir():
            name = item.name
            if not (name.startswith(prefix) and name.endswith(suffix)):
                continue
            mid = name[len(prefix):-len(suffix) if suffix else None]
            if mid.isdigit() and int(mid) > max_arch:
                try:
                    item.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def bump(kind, n=1):
    """模型调用计数 +n。kind ∈ embed | rerank | llm。热路径调用，必须极轻且不抛。"""
    try:
        with _LOCK:
            if kind in _MODEL_CALLS:
                _MODEL_CALLS[kind] += n
    except Exception:
        pass


def _snapshot():
    try:
        with _LOCK:
            return dict(_MODEL_CALLS)
    except Exception:
        return {}


def _digest(args):
    """参数摘要：键名 + 类型 + 规模 + 内容哈希前缀。**不含原文。**"""
    out = {}
    try:
        for k, v in (args or {}).items():
            if isinstance(v, str):
                h = hashlib.sha1(v.encode("utf-8", "ignore")).hexdigest()[:8]
                out[k] = f"str[{len(v)}]#{h}"
            elif isinstance(v, (list, tuple)):
                out[k] = f"list[{len(v)}]"
            elif isinstance(v, dict):
                out[k] = f"dict[{len(v)}]"
            elif isinstance(v, bool) or v is None:
                out[k] = repr(v)          # 布尔与空值本身不敏感，原样记便于复核
            else:
                out[k] = f"{type(v).__name__}={v}"   # 数字类：topk / limit 之类，原样记有用
    except Exception:
        return {"_": "digest_failed"}
    return out


def next_task_id():
    global _SEQ
    try:
        with _LOCK:
            _SEQ += 1
            return f"T-{_RUN}-{_SEQ:04d}"
    except Exception:
        return f"T-{_RUN}-????"


def write(rec):
    """追加一条记录（含线程安全体积轮转）。失败静默。"""
    try:
        payload = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        with _WRITE_LOCK:
            C.LOGS.mkdir(parents=True, exist_ok=True)
            path = log_file()
            try:
                _rotate_if_needed_locked(path, len(payload))
            except Exception:
                pass
            with open(path, "ab") as f:
                f.write(payload)
    except Exception:
        pass


class step:
    """上下文管理器：包住一次工具调用，自动记录耗时、成败、模型调用数。

        with task_log.step("mcp", "search_localkb", args) as s:
            out = do_tool(name, args)
            s.note(hits=len(out))

    异常会被记录后**原样抛出** —— 这里只观测，不改变控制流。
    """

    def __init__(self, surface, tool, args=None):
        self.surface = surface
        self.tool = tool
        self.args = args
        self.task_id = next_task_id()
        self.extra = {}
        self._t0 = 0.0
        self._m0 = {}

    def note(self, **kw):
        try:
            self.extra.update(kw)
        except Exception:
            pass

    def __enter__(self):
        self._t0 = time.time()
        self._m0 = _snapshot()
        return self

    def __exit__(self, et, ev, tb):
        try:
            m1 = _snapshot()
            calls = {k: m1.get(k, 0) - self._m0.get(k, 0) for k in m1}
            rec = {
                "task_id": self.task_id,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "surface": self.surface,
                "tool": self.tool,
                "args": _digest(self.args),
                "ms": int((time.time() - self._t0) * 1000),
                "ok": et is None,
                "model_calls": {k: v for k, v in calls.items() if v},
            }
            if et is not None:
                rec["error"] = f"{et.__name__}: {str(ev)[:200]}"
            if self.extra:
                rec["result"] = self.extra
            write(rec)
        except Exception:
            pass
        return False        # 绝不吞异常


def _read_tail_lines_bytes(path: Path, max_lines: int, max_bytes=None, chunk_size=_TAIL_CHUNK_BYTES):
    """从文件末尾反向按块读取最多 max_lines 行非空原始字节，返回 (lines, bytes_read)。"""
    if max_lines <= 0 or not path.exists():
        return [], 0
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            file_size = f.tell()
            if file_size <= 0:
                return [], 0
            pos = file_size
            read_total = 0
            chunks = []
            nl_count = 0
            next_check = max_lines + 1
            while pos > 0:
                to_read = min(chunk_size, pos)
                if max_bytes is not None:
                    rem = max_bytes - read_total
                    if rem <= 0:
                        break
                    to_read = min(to_read, rem)
                pos -= to_read
                f.seek(pos)
                buf = f.read(to_read)
                chunks.append(buf)
                read_total += len(buf)
                nl_count += buf.count(b"\n")
                # 至少攒够 max_lines + 1 个换行符（兼容末尾换行与首行残片裁切），并核对非空行数
                if nl_count >= next_check:
                    raw_check = b"".join(reversed(chunks))
                    if pos > 0:
                        cut = raw_check.find(b"\n")
                        raw_check = raw_check[cut + 1:] if cut != -1 else b""
                    non_empty = [ln for ln in raw_check.splitlines() if ln.strip()]
                    if len(non_empty) >= max_lines:
                        return non_empty[-max_lines:], read_total
                    next_check = nl_count + max(64, max_lines - len(non_empty))
    except OSError:
        return [], 0

    raw = b"".join(reversed(chunks))
    if pos > 0:
        cut = raw.find(b"\n")
        if cut == -1:
            return [], read_total
        raw = raw[cut + 1:]
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    return lines[-max_lines:], read_total


def _parse_jsonl_bytes(lines):
    out = []
    for raw in lines:
        try:
            text = raw.decode("utf-8", errors="ignore").strip()
            if not text:
                continue
            out.append(json.loads(text))
        except Exception:
            pass
    return out


def tail(n=200, *, include_archives=True, max_bytes=None):
    """从文件末尾按块读取最近 n 条（不足时按新到旧顺延归档文件），避免加载全量历史。"""
    try:
        limit = int(n or 0)
        if limit <= 0:
            return []
        base = log_file()
        candidates = [base]
        if include_archives:
            for idx in range(1, max(0, int(MAX_ARCHIVES or 0)) + 1):
                arch = _archive_path(base, idx)
                if arch.exists():
                    candidates.append(arch)

        collected_newest_first = []
        remaining_lines = limit
        remaining_bytes = max_bytes

        for path in candidates:
            if remaining_lines <= 0:
                break
            if remaining_bytes is not None and remaining_bytes <= 0:
                break
            if not path.exists():
                continue
            raw_lines, used_bytes = _read_tail_lines_bytes(
                path, remaining_lines, max_bytes=remaining_bytes
            )
            if remaining_bytes is not None:
                remaining_bytes -= used_bytes
            parsed = _parse_jsonl_bytes(raw_lines)
            if parsed:
                collected_newest_first.append(parsed)
                remaining_lines -= len(parsed)

        if not collected_newest_first:
            return []
        out = []
        for chunk in reversed(collected_newest_first):
            out.extend(chunk)
        return out[-limit:]
    except Exception:
        return []


def summary(max_records=SUMMARY_MAX_RECORDS):
    """按工具聚合的有界统计（从尾部读取，限制条数与字节数），供复核时一眼看全貌。"""
    rows = tail(max_records, include_archives=True, max_bytes=_SUMMARY_MAX_BYTES)
    agg = {}
    for r in rows:
        t = r.get("tool") or "?"
        a = agg.setdefault(t, {"n": 0, "fail": 0, "ms_total": 0, "embed": 0, "rerank": 0, "llm": 0})
        a["n"] += 1
        if not r.get("ok"):
            a["fail"] += 1
        a["ms_total"] += int(r.get("ms") or 0)
        for k in ("embed", "rerank", "llm"):
            a[k] += int((r.get("model_calls") or {}).get(k) or 0)
    for t, a in agg.items():
        a["ms_avg"] = int(a["ms_total"] / a["n"]) if a["n"] else 0
    return {"total": len(rows), "by_tool": agg}


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    s = summary()
    print(f"运行日志：{log_file()}")
    print(f"共 {s['total']} 条")
    print(f"{'工具':28} {'次数':>5} {'失败':>4} {'均耗时ms':>9} {'嵌入':>5} {'重排':>5} {'生成':>5}")
    for t, a in sorted(s["by_tool"].items(), key=lambda kv: -kv[1]["n"]):
        print(f"{t:28} {a['n']:5} {a['fail']:4} {a['ms_avg']:9} {a['embed']:5} {a['rerank']:5} {a['llm']:5}")
