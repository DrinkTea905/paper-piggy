# -*- coding: utf-8 -*-
"""知识库全量维护的只读盘点与完成判定。

这里不替 Agent 做内容判断，也不直接触发付费/破坏性操作；它只把散落在索引、
检索摘要、模板升级、工作区健康、疑似重复条目与 wiki 中的状态汇成一张可执行清单。
真正的写操作仍走各自已有的受保护接口。
"""
import json
import re

import config as C


_BLOCKED_EXTRACT_STATUSES = frozenset({
    "missing_pdf", "invalid_pdf", "missing_file", "invalid_file", "ocr_failed",
})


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


def _memory_health():
    """记忆分区的健康度。

    记忆进维护清单的理由：它是 agent **每次开工都要整份读**的东西，长歪的代价比 wiki 长歪更大
    ——单向堆积的作业经验涨到十几万字时，「开工必读」实际上变成了「读第一段就开工」。
    这里顺带调 ensure_scaffold()，所以用户说一句「维护」，还没分区的工具经验就已经拆好了。
    """
    try:
        import agent_ws as AW
        AW.ensure_scaffold()
        core_detail = AW.check_core_budget_detail()
        doms = AW.list_memory_tooldoms()
        topics = AW.list_memory_topics()
        legacy = AW.read_memory_section("tools")[1]
        unfiled_path = AW.find_memory_tooldom(AW.MEMORY_TOOLDOM_FALLBACK)
        unfiled_n = (len(AW._split_tools_entries(unfiled_path.read_text(encoding="utf-8")))
                     if unfiled_path else 0)
        return {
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
    return out


def _workspace_health(upgrade=None):
    """巡检 Agent 工作区健康度：待合并残留、工作流 Frontmatter 异常、技能/说明.md 篡改。"""
    try:
        import agent_ws as AW
        pdir = AW.pending_dir()
        sdir = AW.skills_dir()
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
        valid_activations = {"auto_match", "explicit_only", "fallback", ""}
        if sdir.is_dir():
            core_set = set(getattr(AW, "CORE_WORKFLOW_FILES", ()))
            opt_set = set(getattr(AW, "OPTIONAL_WORKFLOW_FILES", ()))
            aux_set = set(getattr(AW, "AUX_WORKFLOW_FILES", ()))
            for p in sorted(sdir.glob("*.md")):
                if not p.is_file() or p.name == "说明.md" or ".new" in p.stem or ".user-backup-" in p.stem:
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
                elif p.name not in aux_set and fm.get("has_frontmatter"):
                    if fm.get("activation") not in valid_activations:
                        fm_issues.append({
                            "filename": p.name,
                            "reason": f"未知 activation 取值：{fm.get('activation')!r}",
                        })

        skills_readme = sdir / "说明.md"
        skills_readme_modified = False
        if skills_readme.is_file():
            readme_h = AW._norm_hash(AW._read(skills_readme))
            skills_readme_modified = readme_h not in AW._FACTORY_HASHES.get("rely/技能/说明.md", set())

        return {
            "pending_total": len(pending_files),
            "pending_residuals": stale_residuals[:50],
            "pending_residuals_count": len(stale_residuals),
            "workflow_frontmatter_issues": fm_issues,
            "skills_readme_modified": skills_readme_modified,
            "ok": not stale_residuals and not fm_issues and not skills_readme_modified,
        }
    except Exception:
        return {}


def audit_all(index_status=None, include_all_suggestions=False):
    """返回完整维护快照，并把问题分为自动处理/需决策/外部阻塞/提醒四类。"""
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

    memory = _memory_health()
    auto.extend(_memory_todo(memory))
    reminders.extend(_memory_reminders(memory))

    workspace_health = _workspace_health(upgrade=upgrade)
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
        reminders.append({
            "kind": "workspace_health",
            "count": fm_n + (1 if workspace_health.get("skills_readme_modified") else 0) + res_n,
            "action": "工作区巡检提醒：" + "；".join(wh_parts) + "（详见 workspace_health 字段）",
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
        "workspace_health": workspace_health,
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
