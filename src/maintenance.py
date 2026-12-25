# -*- coding: utf-8 -*-
"""知识库全量维护的只读盘点与完成判定。

这里不替 Agent 做内容判断，也不直接触发付费/破坏性操作；它只把散落在索引、
检索摘要、模板升级、工作区健康、疑似重复条目与 wiki 中的状态汇成一张可执行清单。
真正的写操作仍走各自已有的受保护接口。
"""
import json
import re
import sys
import threading
import time
from pathlib import Path

import config as C


_VECTOR_OPT_LOCK = threading.Lock()
_BLOCKED_EXTRACT_STATUSES = frozenset({
    "missing_pdf", "invalid_pdf", "missing_file", "invalid_file", "ocr_failed",
})


def _vector_store_health(db_dir=None, table_name=None):
    """只读盘点 LanceDB 向量库体积、版本清单、碎片数与标量索引状态，绝不修改任何文件。"""
    try:
        import embed_index as EI
        return EI.inspect_lancedb_health(
            db_dir if db_dir is not None else C.LANCEDB_DIR,
            table_name=table_name or C.TABLE_NAME,
        )
    except Exception as e:
        return {
            "exists": False,
            "table_exists": False,
            "needs_optimize": False,
            "reasons": [],
            "error": str(e),
        }


def optimize_vector_store(db_dir=None, table_name=None, *, cleanup_older_than_minutes=0):
    """受互斥锁保护的向量库压缩与标量索引治理入口（可供 HTTP/MCP 维护动作调用）。

    若作用于当前进程活跃的 LanceDB 目录且检索表句柄已打开，会自动通过 retriever 的
    生命周期条件变量等待在途检索完成后再压缩并刷新表句柄，避免并发查询撞上已清理旧分片。
    """
    if not _VECTOR_OPT_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "向量库压缩优化已在运行中，请稍后再试"}
    t0 = time.perf_counter()
    try:
        import lancedb
        import embed_index as EI

        target_dir = Path(db_dir) if db_dir is not None else C.LANCEDB_DIR
        tname = table_name or C.TABLE_NAME
        before = EI.inspect_lancedb_health(target_dir, table_name=tname)
        if not before.get("table_exists"):
            return {
                "ok": True,
                "skipped": True,
                "reason": "no_table",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "before": before,
                "after": before,
                "reclaimed_bytes": 0,
                "reclaimed_mb": 0.0,
                "versions_before": 0,
                "versions_after": 0,
                "fragments_before": 0,
                "fragments_after": 0,
                "indexes_created": [],
                "indexes_after": [],
            }

        is_live_db = False
        try:
            is_live_db = (
                tname == C.TABLE_NAME
                and (db_dir is None or target_dir.resolve() == C.LANCEDB_DIR.resolve())
            )
        except OSError:
            is_live_db = (db_dir is None and tname == C.TABLE_NAME)

        ret_mod = sys.modules.get("retriever") if is_live_db else None
        live_tbl = (
            ret_mod.M.get("tbl")
            if (ret_mod is not None and isinstance(getattr(ret_mod, "M", None), dict))
            else None
        )
        live_matches = False
        if live_tbl is not None:
            tbl_uri, tbl_name = EI._table_uri_and_name(live_tbl)
            name_ok = (not tbl_name) or (tbl_name == tname)
            uri_ok = True
            if tbl_uri:
                try:
                    uri_ok = (Path(tbl_uri).resolve() == target_dir.resolve())
                except OSError:
                    uri_ok = (tbl_uri == str(target_dir))
            live_matches = name_ok and uri_ok

        if live_matches and ret_mod is not None:
            cv = getattr(ret_mod, "_RETRIEVAL_CV", None)
            if cv is not None:
                with cv:
                    while ret_mod.STATE.get("active_retrievals", 0) > 0:
                        cv.wait(timeout=0.5)
                    ret_mod.STATE["optimizing"] = True
                    try:
                        tbl = ret_mod.M.get("tbl")
                        if tbl is not None and hasattr(tbl, "optimize"):
                            opt_res = EI.optimize_lancedb_table(
                                tbl, cleanup_older_than_minutes=cleanup_older_than_minutes
                            )
                            try:
                                if hasattr(tbl, "checkout_latest"):
                                    tbl.checkout_latest()
                                ret_mod.M["row_count"] = tbl.count_rows()
                            except Exception:
                                pass
                        else:
                            db = lancedb.connect(str(target_dir))
                            opt_res = EI.optimize_lancedb_table(
                                db.open_table(tname),
                                cleanup_older_than_minutes=cleanup_older_than_minutes,
                            )
                    finally:
                        ret_mod.STATE["optimizing"] = False
                        cv.notify_all()
            else:
                db = lancedb.connect(str(target_dir))
                opt_res = EI.optimize_lancedb_table(
                    db.open_table(tname),
                    cleanup_older_than_minutes=cleanup_older_than_minutes,
                )
        else:
            db = lancedb.connect(str(target_dir))
            if not EI._db_has_table(db, tname):
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "no_table",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "before": before,
                    "after": before,
                    "reclaimed_bytes": 0,
                    "reclaimed_mb": 0.0,
                    "versions_before": before.get("version_count", 0),
                    "versions_after": before.get("version_count", 0),
                    "fragments_before": before.get("data_file_count", 0),
                    "fragments_after": before.get("data_file_count", 0),
                    "indexes_created": [],
                    "indexes_after": before.get("index_names", []),
                }
            opt_res = EI.optimize_lancedb_table(
                db.open_table(tname),
                cleanup_older_than_minutes=cleanup_older_than_minutes,
            )

        after = EI.inspect_lancedb_health(target_dir, table_name=tname)
        reclaimed = max(0, int(before.get("total_bytes") or 0) - int(after.get("total_bytes") or 0))
        return {
            "ok": bool(opt_res.get("ok", True)),
            "skipped": bool(opt_res.get("skipped", False)),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "before": before,
            "after": after,
            "reclaimed_bytes": reclaimed,
            "reclaimed_mb": round(reclaimed / (1024 * 1024), 2),
            "versions_before": before.get("version_count", 0),
            "versions_after": after.get("version_count", 0),
            "fragments_before": before.get("data_file_count", 0),
            "fragments_after": after.get("data_file_count", 0),
            "indexes_created": list(opt_res.get("indexes_created") or []),
            "indexes_after": list(after.get("index_names") or []),
            "index_errors": list(opt_res.get("index_errors") or []),
        }
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    finally:
        _VECTOR_OPT_LOCK.release()


def _load_paper_records():
    """读取 papers.jsonl 全部记录，返回 (list[dict], {safe_stem: record})。"""
    try:
        import textutil as T
        rows = []
        by_stem = {}
        if not C.PAPERS_JSONL.exists():
            return rows, by_stem
        for line in C.PAPERS_JSONL.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            p = json.loads(line)
            key = str(p.get("key") or "")
            if not key:
                continue
            stem = str(p.get("stem") or T.safe_name(key))
            rec = {
                "key": key,
                "stem": stem,
                "title": str(p.get("title") or key),
                "author": str(p.get("author") or ""),
                "year": str(p.get("year") or ""),
                "journal": str(p.get("journal") or ""),
                "has_fulltext": bool(
                    p.get("has_fulltext") or p.get("has_pdf")
                    or p.get("fulltext_path") or p.get("pdf_path")
                ),
            }
            rows.append(rec)
            by_stem[stem] = rec
            by_stem[T.safe_name(key)] = rec
        return rows, by_stem
    except Exception:
        return [], {}


def _papers_by_stem():
    _rows, by_stem = _load_paper_records()
    return {stem: {"key": r["key"], "title": r["title"]} for stem, r in by_stem.items()}


def _deep_embedded_stems():
    ek = C.STATE / "embedded_keys.txt"
    try:
        if ek.exists():
            return {x for x in ek.read_text(encoding="utf-8").split() if x}
    except Exception:
        pass
    return set()


def _blocked_extract_stems():
    stems = set()
    try:
        p = C.STATE / "deep_extract_status.json"
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            items = data.get("items") if isinstance(data, dict) else None
            if isinstance(items, dict):
                for stem, rec in items.items():
                    if isinstance(rec, dict) and rec.get("status") in _BLOCKED_EXTRACT_STATUSES:
                        stems.add(str(stem))
    except Exception:
        pass
    try:
        legacy = C.STATE / "deep_no_text.txt"
        if legacy.exists():
            stems.update(x for x in legacy.read_text(encoding="utf-8").split() if x)
    except Exception:
        pass
    return stems


def _wiki_suggestions():
    p = C.STATE / "wiki_suggestions.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d.get("items", []) if isinstance(d, dict) else []
    except Exception:
        return []


def _duplicate_candidates(rows, limit=20):
    """只读巡检 papers.jsonl 中标准化标题重合但 key 不同的疑似重复条目（最多返回 limit 组交用户判断）。"""
    groups = {}
    for r in rows:
        raw_title = str(r.get("title") or "").strip()
        norm = re.sub(
            r"[\s\-—–_·、,，.。:：;；'\"“”‘’（）()《》〈〉【】\[\]?!？！]+",
            "",
            raw_title,
        ).casefold()
        if len(norm) < 4:
            continue
        groups.setdefault(norm, []).append(r)

    out = []
    for norm, items in groups.items():
        uniq = []
        seen_keys = set()
        for it in items:
            k = it["key"]
            if k not in seen_keys:
                seen_keys.add(k)
                uniq.append(it)
        if len(uniq) < 2:
            continue
        authors = {str(it.get("author") or "").strip() for it in uniq if str(it.get("author") or "").strip()}
        out.append({
            "normalized_title": norm,
            "count": len(uniq),
            "different_authors": len(authors) > 1,
            "items": [
                {
                    "key": it["key"],
                    "title": it["title"],
                    "author": it["author"],
                    "year": it["year"],
                    "journal": it["journal"],
                }
                for it in uniq
            ],
        })
    out.sort(key=lambda g: (-g["count"], g["normalized_title"]))
    return out[:limit]


try:
    import agent_ws as _AW_CONST
    MEMORY_DOMAIN_SOFT_MAX = int(getattr(_AW_CONST, "MEMORY_TOOLDOM_WARN_CHARS", 35000))
except Exception:
    MEMORY_DOMAIN_SOFT_MAX = 35000   # 单个工具经验子域的软上限：与 agent_ws.MEMORY_TOOLDOM_WARN_CHARS 同源


def _memory_health(space_id="default"):
    """记忆分区的健康度（支持指定空间，并补充主题档案索引漏登巡检）。

    记忆进维护清单的理由：它是 agent **每次开工都要整份读**的东西，长歪的代价比 wiki 长歪更大
    ——单向堆积的作业经验涨到十几万字时，「开工必读」实际上变成了「读第一段就开工」。
    这里顺带调 ensure_scaffold()，所以用户说一句「维护」，还没分区的工具经验就已经拆好了。
    """
    try:
        import agent_ws as AW
        sid = str(space_id or "default").strip().lower() or "default"
        if sid == "default":
            AW.ensure_scaffold()
        core_detail = AW.check_core_budget_detail(space_id=sid)
        doms = AW.list_memory_tooldoms(space_id=sid)
        topics = AW.list_memory_topics(space_id=sid)
        legacy = AW.read_memory_section("tools", space_id=sid)[1]
        unfiled_path = AW.find_memory_tooldom(AW.MEMORY_TOOLDOM_FALLBACK, space_id=sid)
        unfiled_n = (len(AW._split_tools_entries(unfiled_path.read_text(encoding="utf-8")))
                     if unfiled_path else 0)
        tdiff = AW.topic_index_diff(space_id=sid)
        return {
            "space_id": sid,
            "core": {
                "chars": core_detail["chars"],
                "max": core_detail["max_chars"],
                "warn_chars": core_detail["warn_chars"],
                "lines": core_detail["lines"],
                "soft_max_lines": core_detail["soft_max_lines"],
                "full": core_detail["full"],
                "warn": core_detail["warn"],
                "line_warn": core_detail["line_warn"],
            },
            "domains": doms,
            "unpartitioned": len(AW._split_tools_entries(legacy)),
            "unfiled": unfiled_n,
            "oversized": [d["name"] for d in doms if d["chars"] > MEMORY_DOMAIN_SOFT_MAX],
            "missing_when": [d["name"] for d in doms
                             if d["when"] == "未标注" or d["when"].startswith("（补一句")],
            "topics_unlabelled": [t["name"] for t in topics if t["status"] == "未标注"],
            "topics_missing_in_core": [t["name"] for t in tdiff["missing_in_core"]],
            "topics_orphan_in_core": list(tdiff["orphan_in_core"]),
        }
    except Exception:
        return {}


def _memory_todo(mem):
    """记忆健康度 → 自动处理项。全是 agent 自己能做完的活，不涉及付费与删除。"""
    out = []
    if not mem:
        return out
    if mem.get("unpartitioned"):
        out.append({"kind": "memory_unpartitioned", "count": mem["unpartitioned"],
                    "action": "工具经验仍堆在单文件里（自动迁移没跑成）：按子域拆进 工具经验/，"
                              "每份写清「何时该读」，原文一字不改"})
    if mem.get("unfiled"):
        out.append({"kind": "memory_unfiled_tools", "count": mem["unfiled"],
                    "action": "逐条读「未归类」子域，改投到合适子域"
                              "（append_project_memory target=\"tools:<子域>\"），搬完把原条目删掉"})
    if mem.get("oversized"):
        out.append({"kind": "memory_domain_oversized", "count": len(mem["oversized"]),
                    "action": "子域过大（" + "、".join(mem["oversized"]) + "）：按更细的作业环节再分，"
                              "可用 compact_project_memory 安全搬迁"})
    if mem.get("missing_when"):
        out.append({"kind": "memory_domain_missing_when", "count": len(mem["missing_when"]),
                    "action": "补「何时该读」那一行（" + "、".join(mem["missing_when"]) + "）："
                              "core 索引全靠它决定要不要展开"})
    if mem.get("topics_unlabelled"):
        out.append({"kind": "memory_topic_unlabelled", "count": len(mem["topics_unlabelled"]),
                    "action": "主题档案缺状态行（" + "、".join(mem["topics_unlabelled"]) + "）："
                              "用 set_memory_topic_status 标 进行中/已完成/已作废"})
    if mem.get("topics_missing_in_core"):
        out.append({"kind": "memory_topic_index_missing", "count": len(mem["topics_missing_in_core"]),
                    "topics": mem["topics_missing_in_core"][:30],
                    "action": "以下磁盘主题档案未登记在项目记忆顶部索引（"
                              + "、".join(mem["topics_missing_in_core"][:10])
                              + ("…" if len(mem["topics_missing_in_core"]) > 10 else "")
                              + "）：调 sync_memory_topic_index 一键安全补齐（备份后仅追加，不删原行）"})
    core = mem.get("core") or {}
    if core.get("warn"):
        out.append({"kind": "memory_core_bloated", "count": core.get("chars", 0),
                    "action": f"项目记忆已 {core.get('chars')} 字（上限 {core.get('max')}）："
                              "请用 compact_project_memory 把主题结论移进 主题档案/、把历史移进 变更日志.md，只留当前真相"})
    return out


def _memory_reminders(mem):
    """记忆软提醒（不阻断维护完成状态）。"""
    out = []
    if not mem:
        return out
    core = mem.get("core") or {}
    if not core.get("warn") and core.get("line_warn"):
        out.append({"kind": "memory_core_long", "count": core.get("lines", 0),
                    "action": f"项目记忆已 {core.get('lines')} 行（软警戒 {core.get('soft_max_lines')} 行）："
                              "建议用 compact_project_memory 将历史流水或完结主题搬家瘦身，保持 core 精炼"})
    if mem.get("topics_orphan_in_core"):
        out.append({"kind": "memory_topic_index_orphan", "count": len(mem["topics_orphan_in_core"]),
                    "files": mem["topics_orphan_in_core"][:20],
                    "action": "项目记忆中提到了磁盘上已不存在的主题档案引用（"
                              + "、".join(mem["topics_orphan_in_core"][:6])
                              + "），请人工确认后清理（绝不静默删行）"})
    return out


# ── Tier 1D：全量记忆与任务密钥/PII 分级扫描（严格只读、脱敏汇报、绝不自动删正文）────────
_SECRET_PATTERNS = (
    ("bearer_token", re.compile(r"\bBearer\s+([A-Za-z0-9._\-]{12,})")),
    ("api_key_sk", re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})")),
    ("github_token", re.compile(r"\b((?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{16,})")),
    ("jwt_token", re.compile(r"\b(eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,})")),
    ("explicit_secret_kv", re.compile(
        r"(?i)\b(?:api[_\-\s]?key|access[_\-\s]?token|auth[_\-\s]?token|secret[_\-\s]?key|client[_\-\s]?secret)\b"
        r"\s*[:=：]\s*[\"'`]?([A-Za-z0-9._\-/+]{16,})[\"'`]?"
    )),
)
_SECRET_PLACEHOLDERS = frozenset({
    "your_api_key", "your-api-key", "your_token_here", "placeholder", "example",
    "xxxxxxxx", "changeme", "replace_me", "redacted", "dummy_token",
})
_PURE_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{32,64}$")
_PHONE_RE = re.compile(r"(?<![0-9A-Za-z])(?:\+?86[\s\-]?)?(1[3-9]\d[\s\-]?\d{4}[\s\-]?\d{4})(?![0-9A-Za-z])")
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")
_IDCARD_RE = re.compile(r"(?<![0-9A-Za-z])([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?![0-9A-Za-z])")
_ALLOW_PII_MARKER = "allow-pii"


def _mask_sensitive(val: str) -> str:
    s = str(val or "").strip()
    if len(s) <= 8:
        return s[:2] + "***" + s[-2:] if len(s) > 4 else "***"
    return s[:4] + "…" + s[-4:]


def _memory_secret_scan(space_id="default"):
    """全量只读扫描记忆与定时任务中的高危凭据（secret_high）与个人隐私信息（pii_notice）。
    严格脱敏：绝不回显明文、绝不静默删改正文；支持 `<!-- allow-pii: ... -->` 豁免学术通讯信息。"""
    import agent_ws as AW
    sid = str(space_id or "default").strip().lower() or "default"
    targets = []
    for p in (AW.memory_file(sid), AW.changelog_file(sid)):
        if p.is_file():
            targets.append(p)
    for d in (AW.topics_dir(sid), AW.tooldoms_dir(sid)):
        if d.is_dir():
            targets.extend(sorted(f for f in d.glob("*.md") if f.is_file()))
    tdir = AW.tasks_dir(sid)
    if tdir.is_dir():
        for sub in sorted(tdir.iterdir()):
            tf = sub / "任务.md"
            if tf.is_file():
                targets.append(tf)

    rely_root = AW.rely_dir(sid)
    secret_high = []
    pii_notice = []

    for fp in targets:
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        try:
            rel_label = fp.relative_to(rely_root).as_posix()
        except Exception:
            rel_label = fp.name

        for idx, line in enumerate(lines, 1):
            # 检查本行或前 2 行是否有学术通讯豁免标记
            window = "\n".join(lines[max(0, idx - 3):idx]).casefold()
            pii_exempt = _ALLOW_PII_MARKER in window

            for kind, pat in _SECRET_PATTERNS:
                for m in pat.finditer(line):
                    raw_val = m.group(1).strip()
                    low = raw_val.casefold()
                    if any(ph in low for ph in _SECRET_PLACEHOLDERS):
                        continue
                    if kind == "explicit_secret_kv" and _PURE_HEX_HASH_RE.match(raw_val):
                        continue
                    secret_high.append({
                        "file": rel_label,
                        "line": idx,
                        "kind": kind,
                        "masked": _mask_sensitive(raw_val),
                    })

            if not pii_exempt:
                for m in _PHONE_RE.finditer(line):
                    pii_notice.append({
                        "file": rel_label,
                        "line": idx,
                        "kind": "phone",
                        "masked": _mask_sensitive(m.group(1)),
                    })
                for m in _EMAIL_RE.finditer(line):
                    val = m.group(1)
                    if val.casefold().endswith(("@example.com", "@example.org", "@localhost")):
                        continue
                    pii_notice.append({
                        "file": rel_label,
                        "line": idx,
                        "kind": "email",
                        "masked": _mask_sensitive(val),
                    })
                for m in _IDCARD_RE.finditer(line):
                    pii_notice.append({
                        "file": rel_label,
                        "line": idx,
                        "kind": "id_card",
                        "masked": _mask_sensitive(m.group(1)),
                    })

    # 检查是否存在可能留有历史明文快照的记忆迁移备份目录
    mig_backup_dir = AW.maintenance_dir(sid) / "记忆迁移备份"
    has_history_snapshots = mig_backup_dir.is_dir() and any(mig_backup_dir.iterdir())
    return {
        "space_id": sid,
        "scanned_files": len(targets),
        "secret_high": secret_high[:50],
        "secret_high_total": len(secret_high),
        "pii_notice": pii_notice[:50],
        "pii_notice_total": len(pii_notice),
        "has_history_snapshots": has_history_snapshots,
        "snapshot_reminder": (
            "轮换/移出高危密钥后，请同步核查并清理 `0_Agent资料库/升级与备份/记忆迁移备份/` 中的旧快照，防止旧副本残留凭据。"
            if (secret_high and has_history_snapshots) else ""
        ),
    }


def _dir_size_and_count(path):
    total_bytes, total_files = 0, 0
    if not path.is_dir():
        return 0, 0
    try:
        for cur in path.rglob("*"):
            if cur.is_file():
                total_files += 1
                try:
                    total_bytes += cur.stat().st_size
                except OSError:
                    pass
    except Exception:
        pass
    return total_bytes, total_files


def _disk_bloat_audit(space_id="default"):
    """只读盘点升级与备份残留体积（绝不自动删除，交由用户确认处理）。"""
    import agent_ws as AW
    sid = str(space_id or "default").strip().lower() or "default"
    mdir = AW.maintenance_dir(sid)
    items = []
    for sub_name, desc in (
        ("外部技能备份", "外部技能更新回滚缓存（已排除出日常核心备份）"),
        ("_tmp_skill_extract", "外部技能临时解压残留（可确认清理）"),
        ("记忆迁移备份", "历史记忆精简与迁移快照"),
    ):
        p = mdir / sub_name
        sz, cnt = _dir_size_and_count(p)
        if cnt:
            items.append({"name": sub_name, "path": str(p), "bytes": sz, "files": cnt, "note": desc})
    if sid == "default":
        home = AW.base_dir()
        for pat, desc in (("你改过的旧代码-*", "历史应用更新保全的旧代码副本"), ("_reset_index_backup_*", "历史清空索引留下的备份")):
            for p in sorted(home.glob(pat)):
                if p.is_dir():
                    sz, cnt = _dir_size_and_count(p)
                    items.append({"name": p.name, "path": str(p), "bytes": sz, "files": cnt, "note": desc})
    total_mb = round(sum(x["bytes"] for x in items) / (1024 * 1024), 2)
    return {"items": items, "total_mb": total_mb}


def _workflow_sync_checks():
    """内化脱敏版工作流一致性自检：核对两份论文初稿共用关键规则与根入口一致。"""
    import agent_ws as AW
    issues = []
    sdir = AW.skills_dir("default")
    jj = AW._read(sdir / "论文初稿（少年司法版）.md")
    gen = AW._read(sdir / "论文初稿（通用暂用版）.md")
    if jj and gen:
        for phrase in ("写作与体例偏好.md", "过程材料", "双数字"):
            in_jj = phrase in jj
            in_gen = phrase in gen
            if in_jj != in_gen:
                issues.append(f"两份论文初稿对「{phrase}」的同步规则不一致（少年司法版={in_jj}，通用版={in_gen}）")
    agents_md = AW._read(AW.home_docs_dir() / "AGENTS.md")
    claude_md = AW._read(AW.home_docs_dir() / "CLAUDE.md")
    if agents_md and claude_md:
        for marker in ("项目记忆闸门", "append_project_memory"):
            if (marker in agents_md) != (marker in claude_md):
                issues.append(f"根目录 AGENTS.md 与 CLAUDE.md 的「{marker}」规则不同步")
    return issues


def _workspace_health(upgrade=None, space_id="default"):
    """巡检 Agent 工作区健康度：待合并残留、工作流 Frontmatter、说明.md 洁净度、磁盘残留与同步一致性。"""
    try:
        import agent_ws as AW
        sid = str(space_id or "default").strip().lower() or "default"
        pdir = AW.pending_dir(sid)
        sdir = AW.skills_dir(sid)
        non_wf = set(getattr(AW, "NON_WORKFLOW_SKILL_FILES", ("说明.md", "自定义工作流索引.md")))
        pending_files = []
        if pdir.is_dir():
            pending_files = sorted(
                str(p.relative_to(pdir)).replace("\\", "/")
                for p in pdir.rglob("*")
                if p.is_file()
            )
        active_pending_paths = {
            str(x.get("new_path") or "")
            for x in ((upgrade or {}).get("template_items") or [])
            if x.get("status") == "pending" and x.get("new_path")
        }
        stale_residuals = []
        if pdir.is_dir():
            for p in sorted(pdir.rglob("*")):
                if p.is_file() and str(p) not in active_pending_paths:
                    stale_residuals.append(str(p.relative_to(pdir)).replace("\\", "/"))

        fm_issues = []
        custom_missing_fm = []
        valid_activations = {"auto_match", "explicit_only", "fallback", ""}
        if sdir.is_dir():
            core_set = set(getattr(AW, "CORE_WORKFLOW_FILES", ())) if sid == "default" else set()
            opt_set = set(getattr(AW, "OPTIONAL_WORKFLOW_FILES", ())) if sid == "default" else set()
            aux_set = set(getattr(AW, "AUX_WORKFLOW_FILES", ())) if sid == "default" else set()
            for p in sorted(sdir.glob("*.md")):
                if not p.is_file() or p.name in non_wf or ".new" in p.stem or ".user-backup-" in p.stem:
                    continue
                txt = AW._read(p)
                fm = AW.parse_workflow_frontmatter(txt)
                if fm.get("error"):
                    fm_issues.append({"filename": p.name, "reason": fm["error"]})
                elif p.name in core_set or p.name in opt_set:
                    if not fm.get("has_frontmatter"):
                        fm_issues.append({"filename": p.name, "reason": "内置/扩展工作流缺少顶部 YAML Frontmatter"})
                    elif not fm.get("kind") or not fm.get("activation") or not fm.get("summary"):
                        fm_issues.append({"filename": p.name, "reason": "Frontmatter 缺少 kind / activation / summary 字段"})
                    elif p.name in opt_set and fm.get("activation") != "explicit_only":
                        fm_issues.append({
                            "filename": p.name,
                            "reason": f"按需扩展工作流 activation 必须保持 explicit_only，当前为 {fm.get('activation')!r}",
                        })
                    elif fm.get("activation") not in valid_activations:
                        fm_issues.append({
                            "filename": p.name,
                            "reason": f"未知 activation 取值：{fm.get('activation')!r}",
                        })
                elif p.name not in aux_set:
                    if not fm.get("has_frontmatter"):
                        # 仅温馨提醒，绝不静默改为 explicit_only（保留当前 auto_match 语义）
                        custom_missing_fm.append(p.name)
                    elif fm.get("activation") not in valid_activations:
                        fm_issues.append({
                            "filename": p.name,
                            "reason": f"未知 activation 取值：{fm.get('activation')!r}",
                        })

        skills_readme_modified = False
        if sid == "default":
            skills_readme = sdir / "说明.md"
            if skills_readme.is_file():
                readme_h = AW._norm_hash(AW._read(skills_readme))
                skills_readme_modified = readme_h not in AW._FACTORY_HASHES.get("rely/技能/说明.md", set())

        sync_issues = _workflow_sync_checks() if sid == "default" else []
        disk_bloat = _disk_bloat_audit(sid)

        return {
            "space_id": sid,
            "pending_total": len(pending_files),
            "pending_residuals": stale_residuals[:50],
            "pending_residuals_count": len(stale_residuals),
            "workflow_frontmatter_issues": fm_issues,
            "custom_missing_frontmatter": custom_missing_fm[:50],
            "custom_missing_frontmatter_count": len(custom_missing_fm),
            "skills_readme_modified": skills_readme_modified,
            "sync_issues": sync_issues,
            "disk_bloat": disk_bloat,
            "ok": not stale_residuals and not fm_issues and not skills_readme_modified and not sync_issues,
        }
    except Exception:
        return {}


def audit_all(index_status=None, include_all_suggestions=False, space_id="default"):
    """返回完整维护快照，并把问题分为自动处理/需决策/外部阻塞/提醒四类（支持多空间自整理与安全扫描）。"""
    import space_store as SS

    sid = SS.resolve_space_id(space_id, require_exists=True)
    space_meta = SS.get_space(sid)

    # 非学术空间（memory_only）：只做本空间记忆、工作区、安全扫描与磁盘体检，绝不触碰学术库/Wiki
    if not SS.is_academic_write_allowed(sid):
        auto, decision, blocked, reminders = [], [], [], []
        memory = _memory_health(space_id=sid)
        auto.extend(_memory_todo(memory))
        reminders.extend(_memory_reminders(memory))
        workspace_health = _workspace_health(upgrade=None, space_id=sid)
        security_alerts = _memory_secret_scan(space_id=sid)
        if security_alerts.get("secret_high_total"):
            decision.append({
                "kind": "security_secret_high",
                "count": security_alerts["secret_high_total"],
                "items": security_alerts["secret_high"][:20],
                "action": (
                    f"【高危安全告警】检出 {security_alerts['secret_high_total']} 处疑似明文接口密钥/令牌"
                    "（仅报行号与脱敏片段，绝不自动删正文），请人工移出至安全配置并轮换密钥"
                    + (f"；{security_alerts['snapshot_reminder']}" if security_alerts.get("snapshot_reminder") else "")
                ),
            })
        if security_alerts.get("pii_notice_total"):
            reminders.append({
                "kind": "security_pii_notice",
                "count": security_alerts["pii_notice_total"],
                "action": f"检出 {security_alerts['pii_notice_total']} 处疑似手机号/邮箱/证件号（可用 <!-- allow-pii --> 标记豁免常规联络信息）",
            })
        if workspace_health and workspace_health.get("custom_missing_frontmatter_count"):
            reminders.append({
                "kind": "custom_skills_missing_frontmatter",
                "count": workspace_health["custom_missing_frontmatter_count"],
                "action": "部分自定义技能缺少顶部元数据（保留当前自动匹配行为，可在维护确认后补齐触发说明）",
            })
        return {
            "scope": "space",
            "space_id": sid,
            "space": space_meta,
            "rule": "非学术空间独立维护：整理本空间记忆与技能，绝不写入学术文献库或综述库",
            "memory": memory,
            "workspace_health": workspace_health,
            "security_alerts": security_alerts,
            "space_organization": {"space_id": sid, "checked": False, "has_drift": False},
            "auto": auto, "decision": decision, "blocked": blocked, "reminders": reminders,
            "complete": not auto and not decision,
        }

    import sac as SAC
    import settings as S
    import upgrade_health as UH
    import wiki_store as W

    idx = dict(index_status or {})
    upgrade = UH.health()
    lint = W.lint()
    suggestions = _wiki_suggestions()
    pending_suggestions = [x for x in suggestions if x.get("status", "pending") == "pending"]
    resolved_counts = {}
    for x in suggestions:
        st = str(x.get("status", "pending") or "pending")
        if st != "pending":
            resolved_counts[st] = resolved_counts.get(st, 0) + 1

    paper_rows, papers_by_stem = _load_paper_records()
    papers = {stem: {"key": r["key"], "title": r["title"]} for stem, r in papers_by_stem.items()}
    raw_summary_issues = SAC.summary_issues()
    summary_issues = []
    for stem, reason in raw_summary_issues.items():
        meta = papers.get(stem, {"key": stem, "title": stem})
        summary_issues.append({**meta, "stem": stem, "reason": reason})

    deep_stems = _deep_embedded_stems()
    blocked_stems = _blocked_extract_stems()
    queued_stems = set()
    try:
        import textutil as T
        for qfield in ("queue_keys", "pending_keys", "in_flight_keys"):
            for k in (idx.get(qfield) or []):
                queued_stems.add(T.safe_name(str(k)))
    except Exception:
        pass

    undeep_all = [
        r["key"] for r in paper_rows
        if r["has_fulltext"]
        and r["stem"] not in deep_stems
        and r["stem"] not in blocked_stems
        and r["stem"] not in queued_stems
    ]
    undeep_count = len(undeep_all)
    undeep_keys = undeep_all[:50]
    idx["undeep_count"] = undeep_count
    idx["undeep_keys"] = undeep_keys

    if deep_stems:
        valid_sum_stems = SAC.summary_keys()
        invalid_sum_stems = set(raw_summary_issues.keys())
        missing_sum_stems = sorted(deep_stems - valid_sum_stems - invalid_sum_stems)
        missing_summary_keys = [
            papers.get(stem, {}).get("key") or stem
            for stem in missing_sum_stems[:50]
        ]
    else:
        missing_sum_stems = []
        missing_summary_keys = []

    sac_missing_count = (
        int(idx.get("sac_missing") or 0)
        if "sac_missing" in idx
        else len(missing_sum_stems)
    )

    generator = S.sac_conf().get("generator", "off")
    auto, decision, blocked, reminders = [], [], [], []

    pending_templates = [x for x in upgrade.get("template_items", [])
                         if x.get("status") == "pending"]
    if pending_templates:
        auto.append({"kind": "template_merge", "count": len(pending_templates),
                     "action": "读取差异并合并；只有真实语义冲突才询问用户"})

    summary_gap = len(summary_issues) + sac_missing_count
    if summary_gap and generator == "agent":
        auto.append({"kind": "agent_summaries", "count": summary_gap,
                     "action": "Agent 读正文生成摘要，提交质量检查并重嵌入"})
    elif summary_gap and generator == "server":
        decision.append({"kind": "paid_summaries", "count": summary_gap,
                         "action": "估算服务端生成费用并征求确认"})

    if pending_suggestions:
        auto.append({"kind": "wiki_suggestions", "count": len(pending_suggestions),
                     "action": "逐条读来源并更新、建页或记录无需写入的理由"})

    actionable_lint = int(lint.get("actionable_issues", lint.get("n_issues", 0)) or 0)
    if actionable_lint:
        auto.append({"kind": "wiki_lint", "count": actionable_lint,
                     "action": "修复可处理问题；无来源不等同于过时；待审稿已修复的问题不重复处理"})

    unthemed_pages = list(lint.get("unthemed_pages") or [])
    if unthemed_pages:
        auto.append({
            "kind": "wiki_unthemed",
            "count": len(unthemed_pages),
            "pages": unthemed_pages[:50],
            "action": "为未归类综述页选择最贴合的既有主题并调用 set_wiki_theme",
        })

    pending_reviews = list(lint.get("pending_reviews") or [])
    if pending_reviews:
        max_age_days = max((int(x.get("age_days") or 0) for x in pending_reviews), default=0)
        reminders.append({
            "kind": "wiki_pending_reviews",
            "count": len(pending_reviews),
            "max_age_days": max_age_days,
            "pages": [
                {"id": x.get("id", ""), "title": x.get("title", ""), "age_days": int(x.get("age_days") or 0)}
                for x in pending_reviews[:20]
            ],
            "action": f"有 {len(pending_reviews)} 篇已核验综述页存在待审修改（最长滞留 {max_age_days} 天），待用户在综述库审阅接受或放弃",
        })

    if undeep_count:
        reminders.append({
            "kind": "undeep_sources",
            "count": undeep_count,
            "keys": undeep_keys,
            "action": f"有 {undeep_count} 篇带全文附件的文献尚未深索（非阻塞终态且不在队列中）；可由用户确认后按需深索",
        })

    memory = _memory_health(space_id=sid)
    auto.extend(_memory_todo(memory))
    reminders.extend(_memory_reminders(memory))

    security_alerts = _memory_secret_scan(space_id=sid)
    if security_alerts.get("secret_high_total"):
        decision.insert(0, {
            "kind": "security_secret_high",
            "count": security_alerts["secret_high_total"],
            "items": security_alerts["secret_high"][:20],
            "action": (
                f"【高危安全告警】检出 {security_alerts['secret_high_total']} 处疑似明文接口密钥/令牌"
                "（仅报行号与脱敏片段，绝不自动删正文），请人工移出至安全配置并轮换密钥"
                + (f"；{security_alerts['snapshot_reminder']}" if security_alerts.get("snapshot_reminder") else "")
            ),
        })
    if security_alerts.get("pii_notice_total"):
        reminders.append({
            "kind": "security_pii_notice",
            "count": security_alerts["pii_notice_total"],
            "action": f"检出 {security_alerts['pii_notice_total']} 处疑似手机号/邮箱/证件号（学术通讯信息可用 <!-- allow-pii --> 豁免，绝不自动删正文）",
        })

    space_org = SS.analyze_space_drift(space_id=sid)
    if space_org.get("has_drift"):
        sug_names = "、".join(
            f"{x['name']}({x['suggested_id']})" for x in (space_org.get("suggested_spaces") or [])
        )
        lock_n = len(space_org.get("active_task_locks") or [])
        shared_n = len(space_org.get("shared_infrastructure") or [])
        decision.append({
            "kind": "space_drift_organize",
            "count": int(space_org.get("total_candidates") or 0),
            "suggested_spaces": space_org.get("suggested_spaces") or [],
            "action": (
                f"检测到 {space_org.get('total_candidates', 0)} 项非学术跨域内容（建议分区：{sug_names or '按需新建'}）；"
                f"含 {shared_n} 项跨空间共享基础设施（默认留共享层）与 {lock_n} 项活跃外部定时任务硬引用（按策略A默认锁原位防断链）。"
                "请先用 migrate_space_assets(dry_run=True) 出具《空间整理建议单》，经用户确认后再一键原子搬迁。"
            ),
        })
    if space_org.get("client_rule_warnings"):
        reminders.append({
            "kind": "client_rules_unscoped",
            "count": len(space_org["client_rule_warnings"]),
            "action": f"检测到 {len(space_org['client_rule_warnings'])} 份客户端全局规则（.agents/rules/）未加「仅学术空间生效」前置守卫，切入生活/技术空间时可能串味",
        })

    workspace_health = _workspace_health(upgrade=upgrade, space_id=sid)
    if workspace_health and not workspace_health.get("ok", True):
        wh_parts = []
        fm_n = len(workspace_health.get("workflow_frontmatter_issues") or [])
        if fm_n:
            wh_parts.append(f"{fm_n} 份工作流 Frontmatter 异常")
        if workspace_health.get("skills_readme_modified"):
            wh_parts.append("技能/说明.md 已被手工修改")
        res_n = int(workspace_health.get("pending_residuals_count") or 0)
        if res_n:
            wh_parts.append(f"待合并目录残留 {res_n} 个未关联副本")
        sync_n = len(workspace_health.get("sync_issues") or [])
        if sync_n:
            wh_parts.append(f"{sync_n} 处工作流/入口同步漂移")
        reminders.append({
            "kind": "workspace_health",
            "count": fm_n + (1 if workspace_health.get("skills_readme_modified") else 0) + res_n + sync_n,
            "action": "工作区巡检提醒：" + "；".join(wh_parts) + "（详见 workspace_health 字段）",
        })
    if workspace_health and workspace_health.get("custom_missing_frontmatter_count"):
        reminders.append({
            "kind": "custom_skills_missing_frontmatter",
            "count": workspace_health["custom_missing_frontmatter_count"],
            "action": (
                f"有 {workspace_health['custom_missing_frontmatter_count']} 份自定义技能缺少顶部元数据"
                "（保持当前自动匹配行为不静默改动，可在确认后补齐摘要与触发口径）"
            ),
        })
    bloat = (workspace_health or {}).get("disk_bloat") or {}
    if float(bloat.get("total_mb") or 0) >= 30.0:
        reminders.append({
            "kind": "disk_bloat_residuals",
            "count": len(bloat.get("items") or []),
            "total_mb": bloat.get("total_mb"),
            "action": f"升级与备份/历史残留目录共占 {bloat.get('total_mb')} MB（外部技能缓存已排除出日常核心备份；如需清理请人工确认，绝不静默删文件）",
        })
    vector_store = _vector_store_health()
    if vector_store.get("needs_optimize"):
        reasons = vector_store.get("reasons") or []
        reminders.append({
            "kind": "lancedb_bloat",
            "count": len(reasons) or 1,
            "total_mb": vector_store.get("total_mb"),
            "versions": vector_store.get("version_count"),
            "fragments": vector_store.get("data_file_count"),
            "missing_scalar_indexes": vector_store.get("missing_scalar_indexes") or [],
            "action": (
                "向量库需要压缩或索引优化（"
                + "；".join(reasons)
                + "），建议在无建库/备份任务时执行向量库压缩优化以回收空间并加速过滤检索"
            ),
        })

    duplicate_candidates = _duplicate_candidates(paper_rows, limit=20)
    if duplicate_candidates:
        reminders.append({
            "kind": "duplicate_candidates",
            "count": len(duplicate_candidates),
            "action": f"发现 {len(duplicate_candidates)} 组标准化标题重合的疑似重复条目（只读巡检，交由用户核对）",
        })

    index_health = upgrade.get("index") or {}
    if index_health.get("state") == "stale":
        decision.append({"kind": "rebuild_index", "count": 1,
                         "action": index_health.get("action") or "重建索引"})

    for key, label in (("missing_pdf", "PDF 附件缺失"), ("invalid_pdf", "PDF 损坏"),
                       ("missing_file", "全文附件缺失"), ("invalid_file", "全文附件无法读取"),
                       ("ocr_failed", "本地 OCR 失败")):
        n = int(idx.get(key) or 0)
        if n:
            blocked.append({"kind": key, "count": n, "label": label,
                            "action": "需要用户修复或替换源文件后重试"})

    wiki_out = {
        "pending": pending_suggestions[:50],
        "pending_total": len(pending_suggestions),
        "resolved_counts": resolved_counts,
        "total_items": len(suggestions),
        "lint": lint,
        "unthemed_pages": unthemed_pages[:50],
        "unthemed_total": len(unthemed_pages),
        "pending_reviews": pending_reviews[:50],
        "pending_reviews_total": len(pending_reviews),
    }
    if include_all_suggestions:
        wiki_out["all_items"] = suggestions

    return {
        "scope": "full",
        "space_id": sid,
        "space": space_meta,
        "rule": "用户只要提到维护，就全量审查；简单事项直接处理，需要用户决策的集中询问",
        "index": idx,
        "undeep_count": undeep_count,
        "undeep_keys": undeep_keys,
        "upgrade": upgrade,
        "summaries": {
            "generator": generator,
            "issues": summary_issues[:50],
            "issues_total": len(summary_issues),
            "missing": sac_missing_count,
            "missing_keys": missing_summary_keys,
        },
        "wiki": wiki_out,
        "memory": memory,
        "security_alerts": security_alerts,
        "space_organization": space_org,
        "workspace_health": workspace_health,
        "vector_store": vector_store,
        "duplicate_candidates": duplicate_candidates,
        "auto": auto, "decision": decision, "blocked": blocked, "reminders": reminders,
        "complete": not auto and not decision,
    }


def report_markdown(before, after, actions=None):
    """生成维护前后对照报告正文；调用方负责选择交付物路径。"""
    actions = actions or []
    lines = ["# 知识库全面维护报告", "", "## 执行原则", "",
             "用户提到维护后执行全量审查；简单事项直接处理，需决策事项单独确认。", "",
             "## 已执行", ""]
    lines.extend(f"- {x}" for x in actions)
    if not actions:
        lines.append("- 本轮仅完成审查，未发生写操作。")
    lines += ["", "## 前后对照", "",
              f"- 自动处理项：{len(before.get('auto', []))} → {len(after.get('auto', []))}",
              f"- 待用户决策：{len(before.get('decision', []))} → {len(after.get('decision', []))}",
              f"- 外部阻塞项：{len(after.get('blocked', []))}",
              f"- 提醒事项：{len(after.get('reminders', []))}", "", "## 剩余事项", ""]
    for x in after.get("decision", []) + after.get("blocked", []) + after.get("reminders", []):
        lines.append(f"- {x.get('kind')}：{x.get('count', 1)}；{x.get('action', '')}")
    if not after.get("decision") and not after.get("blocked") and not after.get("reminders"):
        lines.append("- 无。")
    return "\n".join(lines) + "\n"
