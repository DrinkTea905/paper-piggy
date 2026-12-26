# -*- coding: utf-8 -*-
"""共享原子文件/目录写入工具（仅使用 Python 标准库）。

解决两类常见并发与崩溃损坏隐患：
1. 静态 `.tmp` 文件名在并发写入（多线程/多进程）时会互相踩踏甚至在 replace 时丢文件；
   此处临时名包含 pid、线程 id 与随机短 uuid，落在目标同目录以确保同卷原子 rename。
2. Windows 上杀软/索引器/并发读可能瞬间占用目标句柄导致 `os.replace` 报
   `PermissionError`（WinError 5/32/33）；此处带短指数退避重试，并在任何失败路径
   清理遗留临时文件，避免半写入或孤儿临时文件堆积。
"""
import json
import os
import random
import shutil
import threading
import time
import uuid
from pathlib import Path

# Windows 瞬态句柄占用错误码：ACCESS_DENIED(5), SHARING_VIOLATION(32), LOCK_VIOLATION(33)
_WIN_TRANSIENT_ERRNOS = frozenset({5, 32, 33})


def unique_temp_path(target, *, tag="tmp") -> Path:
    """在 target 同目录下生成进程/线程/随机三重隔离的临时路径。"""
    p = Path(target)
    token = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    return p.parent / f".{p.name}.{tag}.{token}"


def _is_transient_replace_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) in _WIN_TRANSIENT_ERRNOS


def replace_with_retry(src, dst, retries=8, base_delay=0.015):
    """带随机抖动指数退避的跨句柄竞争安全 os.replace（Windows 瞬态锁重试）。"""
    attempts = max(0, int(retries)) + 1
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if attempt + 1 >= attempts or not _is_transient_replace_error(exc):
                raise
            delay = min(0.5, base_delay * (2 ** attempt))
            time.sleep(delay * random.uniform(0.6, 1.4))


_replace_with_retry = replace_with_retry


def atomic_write_bytes(path, data, retries=8) -> Path:
    """原子写入字节串：同目录唯一临时文件 -> flush + best-effort fsync -> 重试 replace。"""
    if isinstance(data, (bytes, bytearray, memoryview)):
        raw = bytes(data) if not isinstance(data, bytes) else data
    else:
        raise TypeError(f"atomic_write_bytes 需要 bytes-like 对象，收到 {type(data).__name__}")
    target = Path(path)
    if target.is_dir():
        raise IsADirectoryError(f"目标路径是目录而非文件：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = unique_temp_path(target, tag="tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        replace_with_retry(tmp, target, retries=retries)
        return target
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_text(path, text, encoding="utf-8", retries=8) -> Path:
    """原子写入文本（先编码再落盘，编码错误不触碰磁盘）。"""
    if not isinstance(text, str):
        raise TypeError(f"atomic_write_text 需要 str，收到 {type(text).__name__}")
    return atomic_write_bytes(path, text.encode(encoding), retries=retries)


def atomic_write_json(path, obj, *, ensure_ascii=False, indent=2, retries=8) -> Path:
    """原子写入 JSON（先序列化再落盘，序列化错误不触碰磁盘）。"""
    payload = json.dumps(obj, ensure_ascii=ensure_ascii, indent=indent)
    return atomic_write_text(path, payload, encoding="utf-8", retries=retries)


def _fallback_merge_dir(src: Path, dst: Path, retries: int):
    """目录句柄被锁住时的逐文件原子替换兜底：处理类型冲突并清理目标中的过期残留。"""
    dst.mkdir(parents=True, exist_ok=True)
    src_dirs = set()
    src_files = []
    for item in sorted(src.rglob("*")):
        rel = item.relative_to(src)
        if item.is_dir():
            src_dirs.add(rel)
            dst_item = dst / rel
            if dst_item.exists() and not dst_item.is_dir():
                dst_item.unlink()
            dst_item.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            src_files.append((rel, item))

    # 元数据 JSON（如 bm25_ids.json）放在最后替换，尽量保证读侧先看到完整数据文件。
    src_files.sort(key=lambda pair: (pair[0].suffix.lower() == ".json", pair[0].as_posix()))
    src_file_rels = {rel for rel, _ in src_files}
    for rel, item in src_files:
        dst_item = dst / rel
        if dst_item.is_dir():
            shutil.rmtree(dst_item)
        dst_item.parent.mkdir(parents=True, exist_ok=True)
        replace_with_retry(item, dst_item, retries=retries)

    # 清理目标目录里不再存在于新目录中的过期文件与空目录（自底向上，best-effort）。
    for existing in sorted(dst.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        rel = existing.relative_to(dst)
        try:
            if existing.is_file() or existing.is_symlink():
                if rel not in src_file_rels:
                    existing.unlink()
            elif existing.is_dir():
                if rel not in src_dirs:
                    existing.rmdir()
        except OSError:
            pass
    shutil.rmtree(src, ignore_errors=True)


def atomic_replace_dir(tmp_dir, target_dir, retries=5) -> Path:
    """将完整写入好的临时目录原子切换为目标目录。

    优先整目录双次 replace（先移走旧目录、再上位新目录、最后删除旧目录）；
    若目标目录在 Windows 上被并发读占用无法整目录改名，先确保旧目录回滚完整，
    再退回逐文件原子替换、清理过期残留文件并移除临时目录。
    """
    src = Path(tmp_dir)
    dst = Path(target_dir)
    if not src.is_dir():
        raise FileNotFoundError(f"临时目录不存在或不是目录：{src}")
    try:
        if src.resolve() == dst.resolve():
            raise ValueError(f"tmp_dir 与 target_dir 不能指向同一目录：{src}")
    except OSError:
        pass
    if dst.exists() and not dst.is_dir():
        raise NotADirectoryError(f"目标路径已存在且不是目录：{dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)

    if not dst.exists():
        try:
            replace_with_retry(src, dst, retries=retries)
            return dst
        except OSError as exc:
            # 并发写入方抢先建好 dst 时，转入既有目标替换分支
            if not dst.exists():
                raise exc

    old = unique_temp_path(dst, tag="old")
    try:
        try:
            replace_with_retry(dst, old, retries=retries)
        except FileNotFoundError:
            # 并发写入方刚把 dst 移走：直接尝试原子上位，避免误建空目录
            replace_with_retry(src, dst, retries=retries)
            return dst
        try:
            replace_with_retry(src, dst, retries=retries)
        except OSError:
            if not dst.exists() and old.exists():
                try:
                    replace_with_retry(old, dst, retries=retries)
                except OSError:
                    pass
            raise
        shutil.rmtree(old, ignore_errors=True)
        return dst
    except OSError as exc:
        if not _is_transient_replace_error(exc):
            raise
        # 目录句柄被占用时先保障目标目录恢复，再逐文件原子替换并清理过期文件。
        if not dst.exists() and old.exists():
            replace_with_retry(old, dst, retries=retries)
        _fallback_merge_dir(src, dst, retries=retries)
        return dst
