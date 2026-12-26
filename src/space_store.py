# -*- coding: utf-8 -*-
"""PaperPiggy 多空间（Space）注册表、模板创建、跨域漂移检测与受控原子搬迁引擎。

设计原则：
  1. 出厂不预置空壳空间：仅保留内置默认 `default`（学术研究），老用户升级 100% 原地保留
     `0_Agent资料库/`、`0_Agent交付物/`、`data/` 与既有定时任务，零冲击、零迁移。
  2. 新建空间落点无歧义、兼容双备份链路：
     · 人类可见工作区：<HOME>/spaces/<space_id>/{0_Agent资料库, 0_Agent交付物}/
       （纯 ASCII slug 避免 Windows 命令行/脚本编码坑；中文显示名存注册表与 space.json；
         单条无通配 "spaces" 入 backup.CORE_IN_HOME，自动进入备份与原位恢复）
     · 空间元数据注册表：data/spaces_core/registry.json（独立于 settings.json，重置默认设置
       与清空索引永不删除空间；入 backup.CORE_IN_DATA）
     · 启动自愈发现：若 registry.json 损坏或缺失，可从 spaces/*/space.json 自动重建
     · 路径便携：注册表一律存相对 <HOME> 的路径，整目录搬盘即开即用
  3. 能力硬门禁（红线②）：新建非学术空间默认 kb_policy="memory_only"，代码层拦截
     全部学术文献库/法条/综述库写入入口，允许跨空间只读检索。
  4. 受控跨空间搬迁（策略 A）：先构筑跨任务/跨技能引用图，共享基础设施默认留在共享层，
     被启用中外部定时任务硬引用的脚本/交付目录默认锁定原位并输出《外部定时任务待改路径对照表》；
     执行前双边全量快照、记忆搬迁强制双边字数守恒与零重复校验、文件搬迁逐件 SHA-256 核对并
     归档源件（绝不无备份删除），任一步失败双边原子回滚。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

import config as C

DEFAULT_SPACE_ID = "default"
SPACES_HOME_DIRNAME = "spaces"
SPACES_CORE_DIRNAME = "spaces_core"
REGISTRY_FILENAME = "registry.json"
DRIFT_RULES_FILENAME = "drift_rules.json"
SPACE_MANIFEST_FILENAME = "space.json"
SPACE_GUIDE_FILENAME = "SPACE.md"

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
_RESERVED_IDS = frozenset({
    "default", "all", "_shared", "shared", "spaces", "data", "app", "models",
    "python", "git", "logs", "update", "con", "prn", "aux", "nul",
})

# 空间能力策略：Phase 1 区分 academic_rag（仅 default）与 memory_only（新建非学术/隔离空间）
VALID_KB_POLICIES = ("academic_rag", "memory_only")

# 全部 16 个学术 KB / Wiki / 摘要综述 / 索引 / 模板写入口（MCP 工具名），memory_only 空间硬拦截
ACADEMIC_WRITE_MCP_TOOLS = frozenset({
    # Wiki / 摘要综述写入（9）
    "save_synthesis",
    "update_wiki_page",
    "build_digest",
    "research_outline",
    "mark_stale",
    "set_wiki_theme",
    "set_wiki_links",
    "resolve_wiki_suggestion",
    "propose_wiki_updates",
    # 文献 / 法源 / 索引 / 摘要 / 页码 / 模板写入（7）
    "add_source",
    "add_statute",
    "localkb_build",
    "deep_index",
    "submit_agent_summaries",
    "set_page_override",
    "merge_template_upgrade",
})

# 4 套一键新建空间模板（全选 A 拍板方案）
SPACE_TEMPLATES = {
    "tech": {
        "id": "tech",
        "suggested_slug": "tech",
        "name": "技术与工程",
        "kind": "tech",
        "kb_policy": "memory_only",
        "strict_isolation": False,
        "allow_personal_profile": True,
        "description": "工具调试、自动化脚本、软件与设备配置、技术排障与社区经验",
        "guide_focus": (
            "本空间用于技术排障、工具运维、软件/环境配置与自动化脚本。\n"
            "- 回答与交付追求准确、可复现、可验证，不套用法学论文格式或学术引注体例。\n"
            "- 严禁将技术日志、配置笔记或代码经验写入学术文献库或学术综述库（Wiki）。\n"
            "- 涉及系统权限、删除文件、覆盖配置或网络凭据的操作前必须先向用户确认。"
        ),
    },
    "life": {
        "id": "life",
        "suggested_slug": "life",
        "name": "个人生活与财务",
        "kind": "life",
        "kb_policy": "memory_only",
        "strict_isolation": False,
        "allow_personal_profile": True,
        "description": "个人理财追踪、日常消费、手账整理、简历更新与生活行政代办",
        "guide_focus": (
            "本空间用于个人生活事务、财务追踪、消费整理与日常代办。\n"
            "- 财务与账号相关任务默认坚持只读核验、绝不代点下单/转账/付款/删除，关键步骤交由本人确认。\n"
            "- 严禁在项目记忆或变更日志中写入明文密码、接口密钥、完整银行卡或敏感令牌。\n"
            "- 严禁将生活记录、理财台账或个人日常文件写入学术文献库或学术综述库（Wiki）。"
        ),
    },
    "topic": {
        "id": "topic",
        "suggested_slug": "topic",
        "name": "独立课题 / 协作（强隔离）",
        "kind": "topic",
        "kb_policy": "memory_only",
        "strict_isolation": True,
        "allow_personal_profile": False,
        "description": "独立研究项目、他人代管课题或需严格边界隔离的专项工作区",
        "guide_focus": (
            "本空间为**强隔离独立课题空间**。\n"
            "- 默认不继承主学术空间的项目记忆、个人投稿信息、个人档案与特定部门法体例偏好。\n"
            "- 严禁将本课题的任何笔记、草稿或中间结论写入主学术文献库、主综述库或主空间记忆。\n"
            "- 若本会话此前在主空间工作过，切入本强隔离空间时建议优先另开干净会话，避免前序历史串味。"
        ),
    },
    "blank": {
        "id": "blank",
        "suggested_slug": "custom",
        "name": "通用空白空间",
        "kind": "general",
        "kb_policy": "memory_only",
        "strict_isolation": False,
        "allow_personal_profile": True,
        "description": "自定义用途的干净工作区，仅预置四区记忆与交付目录",
        "guide_focus": (
            "本空间为自定义工作区。\n"
            "- 记忆、技能、定时任务与交付物均在本空间目录内独立维护。\n"
            "- 严禁将非学术内容写入主学术文献库或学术综述库（Wiki）。"
        ),
    },
}


def home_root() -> Path:
    return C.DATA.parent


def spaces_core_dir() -> Path:
    return C.DATA / SPACES_CORE_DIRNAME


def registry_path() -> Path:
    return spaces_core_dir() / REGISTRY_FILENAME


def drift_rules_path() -> Path:
    return spaces_core_dir() / DRIFT_RULES_FILENAME


def spaces_home_root() -> Path:
    return home_root() / SPACES_HOME_DIRNAME


def _default_space_entry() -> dict:
    return {
        "id": DEFAULT_SPACE_ID,
        "name": "学术研究",
        "kind": "academic",
        "template": "academic",
        "kb_policy": "academic_rag",
        "strict_isolation": False,
        "allow_personal_profile": True,
        "description": "默认学术研究与文献知识库工作区（挂载文献库、期刊分级、法规库与综述库）",
        "rel_root": "",
        "builtin": True,
        "archived": False,
        "created_at": "",
    }


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    raw = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    last = None
    for i in range(6):
        try:
            tmp.write_text(raw, encoding="utf-8", newline="\n")
            os.replace(tmp, path)
            return
        except PermissionError as e:
            last = e
            time.sleep(0.04 * (2 ** i))
    try:
        tmp.unlink(missing_ok=True)
    except Exception:
        pass
    if last:
        raise last


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    last = None
    for i in range(6):
        try:
            tmp.write_text(text, encoding="utf-8", newline="\n")
            os.replace(tmp, path)
            return
        except PermissionError as e:
            last = e
            time.sleep(0.04 * (2 ** i))
    try:
        tmp.unlink(missing_ok=True)
    except Exception:
        pass
    if last:
        raise last


def validate_space_id(space_id: str) -> str:
    sid = str(space_id or "").strip().lower()
    if not sid:
        raise ValueError("空间代号（space_id）不能为空，请使用小写英文字母、数字、下划线或短横线（如 tech / life）。")
    if sid in _RESERVED_IDS:
        raise ValueError(f"空间代号「{sid}」为系统保留名，请换一个代号。")
    if not _SLUG_RE.match(sid):
        raise ValueError(
            f"空间代号「{sid}」格式不合法：需以小写英文字母或数字开头，长度 1–32，仅含 a-z、0-9、_、-。"
        )
    return sid


def _normalize_entry(sid: str, raw: dict) -> dict:
    if sid == DEFAULT_SPACE_ID:
        base = _default_space_entry()
        if isinstance(raw, dict):
            if str(raw.get("name") or "").strip():
                base["name"] = str(raw["name"]).strip()
            if str(raw.get("description") or "").strip():
                base["description"] = str(raw["description"]).strip()
        return base
    tpl = SPACE_TEMPLATES.get(str(raw.get("template") or ""), SPACE_TEMPLATES["blank"])
    kb_policy = str(raw.get("kb_policy") or "memory_only")
    if kb_policy not in VALID_KB_POLICIES:
        kb_policy = "memory_only"
    rel_root = str(raw.get("rel_root") or f"{SPACES_HOME_DIRNAME}/{sid}").replace("\\", "/").rstrip("/")
    return {
        "id": sid,
        "name": str(raw.get("name") or sid).strip() or sid,
        "kind": str(raw.get("kind") or tpl["kind"]).strip() or "general",
        "template": str(raw.get("template") or tpl["id"]).strip() or "blank",
        "kb_policy": kb_policy,
        "strict_isolation": bool(raw.get("strict_isolation", tpl["strict_isolation"])),
        "allow_personal_profile": bool(raw.get("allow_personal_profile", tpl["allow_personal_profile"])),
        "description": str(raw.get("description") or tpl["description"]).strip(),
        "rel_root": rel_root,
        "builtin": False,
        "archived": bool(raw.get("archived", False)),
        "created_at": str(raw.get("created_at") or ""),
    }


def _discover_disk_spaces() -> dict[str, dict]:
    """启动自愈发现：扫描 <HOME>/spaces/*/space.json，即使 registry.json 丢失也能自动恢复注册表。"""
    found: dict[str, dict] = {}
    root = spaces_home_root()
    if not root.is_dir():
        return found
    try:
        for child in sorted(root.iterdir()):
            if _is_link_or_junction(child) or not child.is_dir():
                continue
            sid = child.name.strip().lower()
            if sid in _RESERVED_IDS or not _SLUG_RE.match(sid):
                continue
            mf = child / SPACE_MANIFEST_FILENAME
            if mf.is_file() and not _is_link_or_junction(mf):
                try:
                    data = json.loads(mf.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        data["rel_root"] = f"{SPACES_HOME_DIRNAME}/{child.name}"
                        found[sid] = _normalize_entry(sid, data)
                        continue
                except Exception:
                    pass
            # 若目录下已有 0_Agent资料库 但缺 space.json，同样保守纳管不丢失
            if (child / C.AGENT_RELY_NAME).is_dir():
                found[sid] = _normalize_entry(sid, {
                    "id": sid,
                    "name": sid,
                    "rel_root": f"{SPACES_HOME_DIRNAME}/{child.name}",
                })
    except Exception:
        pass
    return found


def load_registry(auto_heal: bool = True) -> dict:
    """读取空间注册表；仅含 default 时不强制写盘（老用户升级零多余文件），发现磁盘自愈项时同步落盘。"""
    rp = registry_path()
    spaces: dict[str, dict] = {DEFAULT_SPACE_ID: _default_space_entry()}
    file_loaded = False
    dirty = False

    if rp.is_file():
        try:
            raw = json.loads(rp.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("spaces"), dict):
                file_loaded = True
                for sid, ent in raw["spaces"].items():
                    if not isinstance(ent, dict):
                        continue
                    key = str(sid or "").strip().lower()
                    if key == DEFAULT_SPACE_ID:
                        spaces[DEFAULT_SPACE_ID] = _normalize_entry(DEFAULT_SPACE_ID, ent)
                    elif key not in _RESERVED_IDS and _SLUG_RE.match(key):
                        spaces[key] = _normalize_entry(key, ent)
        except Exception:
            dirty = True

    if auto_heal:
        discovered = _discover_disk_spaces()
        for sid, ent in discovered.items():
            if sid not in spaces:
                spaces[sid] = ent
                dirty = True

    reg = {"schema": 1, "spaces": spaces}
    if dirty and (file_loaded or len(spaces) > 1):
        try:
            _atomic_write_json(rp, reg)
        except Exception:
            pass
    return reg


def save_registry(reg: dict) -> None:
    spaces = dict(reg.get("spaces") or {})
    if DEFAULT_SPACE_ID not in spaces:
        spaces[DEFAULT_SPACE_ID] = _default_space_entry()
    _atomic_write_json(registry_path(), {"schema": 1, "spaces": spaces})


def list_templates() -> list[dict]:
    order = ("tech", "life", "topic", "blank")
    return [dict(SPACE_TEMPLATES[k]) for k in order]


def resolve_space_id(space_id: str | None = None, *, require_exists: bool = False) -> str:
    raw = str(space_id or "").strip().lower()
    if not raw or raw == DEFAULT_SPACE_ID:
        return DEFAULT_SPACE_ID
    reg = load_registry()
    if raw in reg["spaces"]:
        return raw
    # 允许按中文显示名匹配
    want = str(space_id or "").strip()
    for sid, ent in reg["spaces"].items():
        if ent.get("name") == want:
            return sid
    if require_exists:
        avail = "、".join(f"{e['id']}（{e['name']}）" for e in reg["spaces"].values())
        raise ValueError(f"找不到空间「{space_id}」。当前可用空间：{avail}")
    return validate_space_id(raw)


def space_exists(space_id: str | None) -> bool:
    sid = str(space_id or "").strip().lower()
    if not sid or sid == DEFAULT_SPACE_ID:
        return True
    return sid in load_registry()["spaces"]


def get_space(space_id: str | None = None) -> dict:
    sid = resolve_space_id(space_id, require_exists=True)
    reg = load_registry()
    ent = dict(reg["spaces"][sid])
    ent["paths"] = space_paths(sid)
    return ent


def list_spaces(include_archived: bool = False) -> list[dict]:
    reg = load_registry()
    out = []
    # default 永远排第一，其余按创建时间/代号稳定排序
    keys = [DEFAULT_SPACE_ID] + sorted(k for k in reg["spaces"] if k != DEFAULT_SPACE_ID)
    for sid in keys:
        ent = dict(reg["spaces"][sid])
        if not include_archived and ent.get("archived"):
            continue
        ent["paths"] = space_paths(sid)
        out.append(ent)
    return out


def _is_link_or_junction(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
        ij = getattr(os.path, "isjunction", None)
        return bool(ij and ij(p))
    except OSError:
        return True


def _reject_links_in_tree(root_path: Path) -> None:
    """拒绝符号链接与 Windows NTFS 目录联接（junction），包括目录内部任意层级。"""
    if _is_link_or_junction(root_path):
        raise ValueError(f"拒绝搬迁符号链接或目录联接：{root_path}")
    if root_path.is_dir():
        for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
            cur_dir = Path(dirpath)
            for d in list(dirnames):
                sub = cur_dir / d
                if _is_link_or_junction(sub):
                    raise ValueError(f"拒绝搬迁目录内的符号链接或目录联接：{sub}")
            for fn in filenames:
                fp = cur_dir / fn
                if _is_link_or_junction(fp):
                    raise ValueError(f"拒绝搬迁目录内的符号链接或目录联接：{fp}")


def space_home_dir(space_id: str | None = None) -> Path:
    sid = resolve_space_id(space_id, require_exists=False)
    if sid == DEFAULT_SPACE_ID:
        import agent_ws as AW
        return AW.base_dir()
    sid = validate_space_id(sid)
    reg = load_registry()
    ent = reg["spaces"].get(sid)
    rel = str((ent or {}).get("rel_root") or f"{SPACES_HOME_DIRNAME}/{sid}").strip()
    rel_norm = rel.replace("\\", "/")
    rel_path = Path(rel)
    if (
        not rel
        or "\x00" in rel
        or rel_norm.startswith("/")
        or rel_path.is_absolute()
        or rel_path.drive
        or ":" in rel
        or ".." in rel_norm.split("/")
    ):
        raise ValueError(f"空间「{sid}」的根目录路径非法：{rel}")
    spaces_root = spaces_home_root().resolve()
    cand = home_root() / rel_path
    if (cand.exists() or cand.is_symlink()) and _is_link_or_junction(cand):
        raise ValueError(f"空间「{sid}」的根目录路径不得为符号链接或目录联接：{rel}")
    cand_resolved = cand.resolve()
    try:
        cand_resolved.relative_to(spaces_root)
    except ValueError as exc:
        raise ValueError(f"空间「{sid}」的根目录路径越界：{rel}") from exc
    if cand_resolved == spaces_root:
        raise ValueError(f"空间「{sid}」的根目录路径无效：{rel}")
    return cand


def space_paths(space_id: str | None = None) -> dict:
    sid = resolve_space_id(space_id, require_exists=False)
    base = space_home_dir(sid)
    rely = base / C.AGENT_RELY_NAME
    output = base / C.AGENT_OUTPUT_NAME
    mem = rely / "记忆"
    skills = rely / "技能"
    tools = rely / "工具"
    tasks = rely / "定时任务"
    tables = rely / "研究表格"
    maint = rely / "升级与备份"
    return {
        "space_id": sid,
        "home_dir": str(base),
        "rely_dir": str(rely),
        "output_dir": str(output),
        "memory_dir": str(mem),
        "memory_file": str(mem / "项目记忆.md"),
        "memory_tools_file": str(mem / "工具经验.md"),
        "memory_tooldoms_dir": str(mem / "工具经验"),
        "memory_topics_dir": str(mem / "主题档案"),
        "memory_changelog_file": str(mem / "变更日志.md"),
        "skills_dir": str(skills),
        "tools_dir": str(tools),
        "tasks_dir": str(tasks),
        "tables_dir": str(tables),
        "maintenance_dir": str(maint),
        "space_guide_file": str(rely / SPACE_GUIDE_FILENAME),
        "space_manifest_file": str(base / SPACE_MANIFEST_FILENAME),
    }


def is_academic_write_allowed(space_id: str | None = None) -> bool:
    sid = resolve_space_id(space_id, require_exists=False)
    if sid == DEFAULT_SPACE_ID:
        return True
    reg = load_registry()
    ent = reg["spaces"].get(sid)
    if not ent:
        return False
    return ent.get("kb_policy") == "academic_rag"


def academic_write_block_reason(space_id: str | None, tool_or_action: str) -> str:
    sid = resolve_space_id(space_id, require_exists=False)
    reg = load_registry()
    ent = reg["spaces"].get(sid) or {"name": sid}
    return (
        f"当前空间「{ent.get('name', sid)}」（{sid}）未挂载学术知识库（kb_policy=memory_only），"
        f"已按硬红线拦截对学术库/综述库的写入操作（{tool_or_action}）。"
        f"如需操作学术文献或综述库，请先切换到学术空间（switch_space(space=\"default\")）；"
        f"若仅需参考学术资料，可直接调用只读检索/阅读工具。"
    )


def _space_guide_text(entry: dict, tpl: dict) -> str:
    iso_note = (
        "是（强隔离：不继承主学术空间偏好与个人档案，建议独立会话）"
        if entry.get("strict_isolation")
        else "标准隔离（独立记忆/技能/定时任务/交付物，共享浏览器与通用工具）"
    )
    return (
        f"# 空间规约：{entry['name']}（{entry['id']}）\n\n"
        f"- **空间类型**：{entry['kind']}（模板：{tpl['name']}）\n"
        f"- **知识库权限**：`{entry['kb_policy']}`（严禁向学术文献库与学术综述库写入；必要时可显式只读查阅）\n"
        f"- **隔离级别**：{iso_note}\n"
        f"- **定位说明**：{entry['description']}\n\n"
        f"## 本空间行为边界\n\n"
        f"{tpl['guide_focus']}\n\n"
        f"## 目录约定\n\n"
        f"- `0_Agent资料库/记忆/`：本空间独立四区记忆（`项目记忆.md`、`工具经验/`、`主题档案/`、`变更日志.md`）\n"
        f"- `0_Agent资料库/技能/`：本空间专属工作流与技能（全局通用技能如《使用小猪浏览器》可按需复用）\n"
        f"- `0_Agent资料库/定时任务/`：本空间专属定时任务登记\n"
        f"- `0_Agent交付物/`：本空间成品目录（建议保持根目录仅留最终成品，中间材料放 `过程材料/`）\n"
    )


def _space_core_memory_seed(entry: dict) -> str:
    return (
        f"# 项目记忆（空间：{entry['name']}）\n\n"
        f"> 本文件仅记录「{entry['name']}」空间的**当前真相**（长期偏好、固定规则、已定决策、各主题一行状态），"
        f"与学术研究空间物理隔离。\n"
        f"> 单条 ≤600 字、全文 ≤3 万字；具体事务细节放 `主题档案/<主题名>.md`，操作避坑放 `工具经验/<子域>.md`，"
        f"过程流水放 `变更日志.md`。\n"
        f"> ⛔ 严禁在本文件写入明文密码、API Key、Bearer 令牌等高危凭据。\n\n"
        f"## 空间定位与规则\n\n"
        f"- 用途：{entry['description']}\n\n"
        f"## 各主题状态（一主题一行，详情在 主题档案/）\n\n"
        f"<!-- 示例：- 【进行中】主题名：一句话进展（详情见 主题档案/主题名.md） -->\n"
    )


def _space_skills_readme(entry: dict) -> str:
    return (
        f"# 技能目录（空间：{entry['name']}）\n\n"
        f"这里存放仅属于「{entry['name']}」空间的自定义工作流与操作规范（每条一个 `.md` 文件）。\n"
        f"放入本目录的 `.md` 文件会被 `list_workflows(space=\"{entry['id']}\")` 自动发现；"
        f"顶部可写 YAML Frontmatter（`kind: custom`、`activation: auto_match | explicit_only`、`summary: 一句话用途`）。\n"
    )


def _space_output_readme(entry: dict) -> str:
    return (
        f"# Agent 交付物（空间：{entry['name']}）\n\n"
        f"本目录专门存放「{entry['name']}」空间产生的成品文件，与学术空间交付物分开保存。\n"
        f"建议按「交付目录两层分区」整理：每个任务文件夹根目录只留最终成品，中间稿、日志、截图和脚本收进 `过程材料/`。\n"
    )


def create_space(
    space_id: str,
    name: str,
    template: str = "blank",
    description: str = "",
    strict_isolation: bool | None = None,
    allow_personal_profile: bool | None = None,
) -> dict:
    """按一键模板新建托管空间，落盘 <HOME>/spaces/<space_id>/ 并登记 registry.json。"""
    sid = validate_space_id(space_id)
    disp = str(name or "").strip()
    if not disp:
        raise ValueError("空间显示名称（name）不能为空。")
    tpl_key = str(template or "blank").strip().lower()
    if tpl_key not in SPACE_TEMPLATES:
        raise ValueError(f"未知空间模板「{template}」，可选：{', '.join(SPACE_TEMPLATES)}")
    tpl = SPACE_TEMPLATES[tpl_key]

    reg = load_registry()
    if sid in reg["spaces"]:
        raise ValueError(f"空间「{sid}」已存在（{reg['spaces'][sid]['name']}）。")

    rel_root = f"{SPACES_HOME_DIRNAME}/{sid}"
    entry = _normalize_entry(sid, {
        "id": sid,
        "name": disp,
        "kind": tpl["kind"],
        "template": tpl["id"],
        "kb_policy": "memory_only",
        "strict_isolation": tpl["strict_isolation"] if strict_isolation is None else bool(strict_isolation),
        "allow_personal_profile": (
            tpl["allow_personal_profile"] if allow_personal_profile is None else bool(allow_personal_profile)
        ),
        "description": str(description or "").strip() or tpl["description"],
        "rel_root": rel_root,
        "builtin": False,
        "archived": False,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })

    base = home_root() / Path(rel_root)
    rely = base / C.AGENT_RELY_NAME
    output = base / C.AGENT_OUTPUT_NAME
    mem = rely / "记忆"
    for d in (
        base, output, output / "定时任务", rely,
        mem, mem / "主题档案", mem / "工具经验",
        rely / "技能", rely / "工具", rely / "定时任务",
        rely / "研究表格", rely / "升级与备份",
    ):
        d.mkdir(parents=True, exist_ok=True)

    # 写入自描述 manifest（启动自愈发现真源）与种子文件（绝不覆盖已存在文件）
    _atomic_write_json(base / SPACE_MANIFEST_FILENAME, entry)
    seeds = [
        (rely / SPACE_GUIDE_FILENAME, _space_guide_text(entry, tpl)),
        (mem / "项目记忆.md", _space_core_memory_seed(entry)),
        (mem / "工具经验.md", "# 工具经验（指路页）\n\n本空间的作业避坑记录按子域存放在 `工具经验/<子域>.md` 中；跨空间通用工具经验保存在主共享层。\n"),
        (mem / "变更日志.md", f"# 变更日志（空间：{entry['name']}）\n\n> 只增不改的过程流水与归档记录。\n"),
        (rely / "技能" / "说明.md", _space_skills_readme(entry)),
        (output / "README.md", _space_output_readme(entry)),
    ]
    for p, txt in seeds:
        if not p.exists():
            _atomic_write_text(p, txt)

    reg["spaces"][sid] = entry
    save_registry(reg)
    res = dict(entry)
    res["paths"] = space_paths(sid)
    return res


def update_space(
    space_id: str,
    name: str | None = None,
    description: str | None = None,
    archived: bool | None = None,
) -> dict:
    sid = resolve_space_id(space_id, require_exists=True)
    reg = load_registry()
    ent = dict(reg["spaces"][sid])
    if name is not None:
        v = str(name).strip()
        if not v:
            raise ValueError("空间显示名称不能为空。")
        ent["name"] = v
    if description is not None:
        ent["description"] = str(description).strip()
    if archived is not None:
        if sid == DEFAULT_SPACE_ID and archived:
            raise ValueError("默认学术空间（default）不允许归档或停用。")
        ent["archived"] = bool(archived)
    reg["spaces"][sid] = ent
    save_registry(reg)
    if sid != DEFAULT_SPACE_ID:
        mf = space_home_dir(sid) / SPACE_MANIFEST_FILENAME
        if mf.parent.is_dir():
            try:
                _atomic_write_json(mf, ent)
            except Exception:
                pass
    ent["paths"] = space_paths(sid)
    return ent


# ══════════════════════════════════════════════════════════════════════════════
# 跨域漂移检测 + 跨空间共享引用图 + 外部定时任务断链预检（Tier 2 建议单底层）
# ══════════════════════════════════════════════════════════════════════════════

_DOMAIN_RULES = {
    "life": {
        "label": "个人生活与财务",
        "keywords": (
            "理财", "基金", "定投", "持仓", "记账", "预算", "消费", "家务",
            "购物", "手账", "简历", "求职", "生活", "日常待办", "日常代办",
            "健康", "旅行",
        ),
    },
    "tech": {
        "label": "技术与工程",
        "keywords": (
            "脚本", "服务器", "部署", "docker", "git", "api", "自动化",
            "命令行", "网络代理", "代理服务器", "socks5", "域名", "webhook", "爬虫", "插件开发",
            "环境配置", "运维", "排障", "调试",
        ),
    },
    "topic": {
        "label": "独立课题 / 协作（强隔离）",
        "keywords": (
            "独立工作区", "代管课题", "他人课题", "协作课题",
        ),
    },
}

_ACADEMIC_KEYWORDS = (
    "论文", "综述", "期刊", "投稿", "审稿", "引注", "脚注", "zotero", "法条", "法源",
    "少年司法", "未成年人", "先议", "核准追诉", "刑诉", "实证", "裁判文书", "三大刊",
    "clsci", "cssci", "知网", "文献", "页码", "博论", "开题", "学术", "wiki",
    "orcid", "投稿常用", "通讯邮箱", "通讯地址", "顺藤摸瓜", "参考文献",
    "工作流", "子代理", "修订", "批注", "成稿", "原稿", "大纲", "docx", "pptx",
    "核验", "审读", "引文",
)


def _extract_custom_kw_list(val) -> list[str]:
    items = val.get("keywords") if isinstance(val, dict) else val
    if not isinstance(items, (list, tuple)):
        return []
    out = []
    for x in items:
        if isinstance(x, str):
            s = x.strip().casefold()
            if s:
                out.append(s)
    return out


def _load_custom_drift_rules() -> tuple[dict[str, list[str]], list[str], list[str]]:
    """只读读取可选本地自定义漂移规则（data/spaces_core/drift_rules.json）；不存在时不创建。

    支持：
      - domains / life / tech / topic：补充各域关键词；
      - academic / academic_keywords：补充学术保留关键词；
      - ignore / ignore_items：永久免提示清单（匹配文件名、去后缀名、任务/目录名或记忆片段）。
    """
    p = drift_rules_path()
    if not p.is_file():
        return {}, [], []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}, [], []
    if not isinstance(raw, dict):
        return {}, [], []
    domains_src = raw.get("domains") if isinstance(raw.get("domains"), dict) else raw
    extra_domains: dict[str, list[str]] = {}
    for dom in _DOMAIN_RULES:
        kws = _extract_custom_kw_list(domains_src.get(dom))
        if kws:
            extra_domains[dom] = kws
    extra_academic = _extract_custom_kw_list(
        raw.get("academic")
        or raw.get("academic_keywords")
        or domains_src.get("academic")
        or domains_src.get("academic_keywords")
    )
    ignore_items = _extract_custom_kw_list(
        raw.get("ignore")
        or raw.get("ignore_items")
    )
    return extra_domains, extra_academic, ignore_items


def _effective_domain_rules() -> dict[str, dict]:
    extra_domains, _, _ = _load_custom_drift_rules()
    if not extra_domains:
        return _DOMAIN_RULES
    merged: dict[str, dict] = {}
    for dom, cfg in _DOMAIN_RULES.items():
        extras = extra_domains.get(dom)
        if extras:
            kws = list(cfg["keywords"])
            seen = set(kws)
            for kw in extras:
                if kw not in seen:
                    kws.append(kw)
                    seen.add(kw)
            merged[dom] = {"label": cfg["label"], "keywords": tuple(kws)}
        else:
            merged[dom] = cfg
    return merged


def _effective_academic_keywords() -> tuple[str, ...]:
    _, extra_academic, _ = _load_custom_drift_rules()
    if not extra_academic:
        return _ACADEMIC_KEYWORDS
    kws = list(_ACADEMIC_KEYWORDS)
    seen = set(kws)
    for kw in extra_academic:
        if kw not in seen:
            kws.append(kw)
            seen.add(kw)
    return tuple(kws)


def _effective_drift_ignores() -> list[str]:
    _, _, ignore_items = _load_custom_drift_rules()
    return ignore_items


_DRIFT_IGNORE_MARKER_RE = re.compile(r"(?:<!--\s*allow-drift\s*-->|#\s*allow-drift\b)", re.I)


def _is_drift_ignored(
    name: str = "",
    body: str = "",
    *,
    stem: str = "",
    ignore_items: list[str] | None = None,
) -> bool:
    """命中行内豁免标记（<!-- allow-drift --> / # allow-drift）或本机 drift_rules.json 的 ignore 清单时跳过提示。"""
    if body and _DRIFT_IGNORE_MARKER_RE.search(body):
        return True
    ignores = ignore_items if ignore_items is not None else _effective_drift_ignores()
    if not ignores:
        return False
    n_low = str(name or "").strip().casefold()
    s_low = str(stem or "").strip().casefold()
    b_low = str(body or "").casefold()
    for pat in ignores:
        if not pat:
            continue
        if (n_low and (n_low == pat or pat in n_low)) or (s_low and (s_low == pat or pat in s_low)):
            return True
        if not n_low and not s_low and b_low and pat in b_low:
            return True
    return False


_MIGRATION_POINTER_RE = re.compile(
    r"(?:空间分区迁移指针|维护精简指针|已搬迁至\s*`?spaces/|已归口\s*`?spaces/|已全载入工作流|由\s*compact_memory_entries\s*搬迁)",
    re.I,
)

_TASK_ENABLED_RE = re.compile(r"(?m)^\s*启用\s*[:：]\s*(true|yes|是|1)\s*$", re.I)
_TASK_SCHEDULER_RE = re.compile(r"(?m)^\s*(?:调度器|运行方|执行环境|scheduler)\s*[:：]\s*(.+?)\s*$", re.I)
_REF_TOKEN_RE = re.compile(
    r"([A-Za-z0-9_\-\u4e00-\u9fff]+\.(?:py|md|json|xlsx|bat|ps1))"
    r"|((?:0_Agent资料库|0_Agent交付物)[/\\][^\s`\"')\]>]+)",
    re.I,
)


def _classify_domain(text: str) -> str | None:
    low = str(text or "").casefold()
    rules = _effective_domain_rules()
    scores = {}
    for dom, cfg in rules.items():
        hits = [kw for kw in cfg["keywords"] if kw in low]
        if hits:
            scores[dom] = len(hits)
    if not scores:
        return None
    # topic 优先级最高（如明确写了独立工作区/协作课题）
    if "topic" in scores:
        return "topic"
    best = max(scores.items(), key=lambda kv: kv[1])[0]
    return best


def _is_academic_text(text: str) -> bool:
    low = str(text or "").casefold()
    return sum(1 for kw in _effective_academic_keywords() if kw in low) >= 2


def _is_pointer_or_migrated_block(text: str) -> bool:
    return bool(_MIGRATION_POINTER_RE.search(str(text or "")))


def _classify_item_domain(title: str, body: str = "", *, ref_info: dict | None = None) -> str | None:
    """结合标题优先级、学术密度与引用方归属综合判域，避免纯学术资产因正文顺口提及词被误判。"""
    title_dom = _classify_domain(title)
    if title_dom:
        return title_dom
    combined = f"{title}\n{body}" if body else str(title or "")
    body_dom = _classify_domain(combined)
    if not body_dom:
        return None
    # 若该资产仅被学术任务/技能调用（且标题本身并非非学术），归学术而非漂移
    if ref_info and ref_info.get("domains") == ["academic"]:
        return None
    # 标题本身不属非学术，且正文具有明显学术密度，不因顺口提及"协作课题"/"简历"等词误判漂移
    if _is_academic_text(combined):
        return None
    return body_dom


def _find_synced_target_space(reg: dict, target_template: str, subdir_key: str, src_path: Path) -> str | None:
    """检查目标类型空间中是否已存在同名且内容 SHA-256 完全一致的副本（用于消除策略 A 重复提示）。"""
    if not src_path.is_file():
        return None
    try:
        src_hash = _sha256_file(src_path)
    except Exception:
        return None
    for sp_id, ent in (reg.get("spaces") or {}).items():
        if sp_id == DEFAULT_SPACE_ID or ent.get("archived"):
            continue
        if ent.get("template") != target_template and ent.get("kind") != target_template and sp_id != target_template:
            continue
        dst_file = Path(space_paths(sp_id)[subdir_key]) / src_path.name
        if dst_file.is_file():
            try:
                if _sha256_file(dst_file) == src_hash:
                    return sp_id
            except Exception:
                continue
    return None


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except Exception:
        return ""


def _parse_tasks_inventory(space_id: str = DEFAULT_SPACE_ID) -> list[dict]:
    """只读盘点某空间 定时任务/*/任务.md，提取启用状态、调度器、引用脚本与归属域。"""
    tdir = Path(space_paths(space_id)["tasks_dir"])
    out = []
    if not tdir.is_dir():
        return out
    for sub in sorted(tdir.iterdir()):
        if not sub.is_dir():
            continue
        tf = sub / "任务.md"
        if not tf.is_file():
            continue
        txt = _read_text_safe(tf)
        enabled = bool(_TASK_ENABLED_RE.search(txt))
        m_sch = _TASK_SCHEDULER_RE.search(txt)
        scheduler = m_sch.group(1).strip() if m_sch else "外部调度器（未显式标注）"
        refs = set()
        for m in _REF_TOKEN_RE.finditer(txt):
            tok = (m.group(1) or m.group(2) or "").strip()
            if tok:
                refs.add(tok.replace("\\", "/"))
        dom = _classify_domain(sub.name + "\n" + txt[:1500])
        if _is_academic_text(sub.name + "\n" + txt[:1000]) and dom != "topic":
            # 学术周报/文献巡检任务虽可能调用通用辅助脚本，但本质属于学术任务
            if any(k in sub.name for k in ("周报", "知识库", "文献", "论文", "综述", "学术")):
                dom = "academic"
        out.append({
            "name": sub.name,
            "path": str(sub),
            "task_file": str(tf),
            "enabled": enabled,
            "scheduler": scheduler,
            "domain": dom or "academic",
            "refs": sorted(refs),
            "text_preview": txt[:300],
        })
    return out


def _build_reference_graph(space_id: str = DEFAULT_SPACE_ID) -> dict:
    """构筑跨任务/跨技能引用图：识别共享基础设施（被 ≥2 个域共同引用）与活跃定时任务硬引用锁。"""
    paths = space_paths(space_id)
    tasks = _parse_tasks_inventory(space_id)

    # token_lower -> {"domains": set, "callers": list, "active_tasks": list}
    ref_map: dict[str, dict] = {}

    def _record(token: str, domain: str, caller: str, active_task: dict | None = None):
        key = token.strip().replace("\\", "/").rstrip("/").casefold()
        if not key:
            return
        # 同时按纯文件名/末级目录名与交付物一级主题目录记一份，避免子文件路径与顶层目录对不上
        keys = {key}
        base = key.rsplit("/", 1)[-1]
        if base:
            keys.add(base)
        out_prefix = f"{C.AGENT_OUTPUT_NAME.casefold()}/"
        if key.startswith(out_prefix):
            segs = [s for s in key[len(out_prefix):].split("/") if s]
            if segs:
                keys.add(f"{out_prefix}{segs[0]}")
        for k in keys:
            rec = ref_map.setdefault(k, {"domains": set(), "callers": [], "active_tasks": []})
            rec["domains"].add(domain)
            if caller not in rec["callers"]:
                rec["callers"].append(caller)
            if active_task and active_task["name"] not in [x["name"] for x in rec["active_tasks"]]:
                rec["active_tasks"].append({
                    "name": active_task["name"],
                    "scheduler": active_task["scheduler"],
                    "task_file": active_task["task_file"],
                })

    for t in tasks:
        for r in t["refs"]:
            _record(r, t["domain"], f"定时任务:{t['name']}", t if t["enabled"] else None)
        # 关键词级共享基础设施依赖识别（如任务描述未写具体脚本名，但显式引用了共享浏览器或个人档案组件）
        low_t = _read_text_safe(Path(t["task_file"])).casefold()
        for infra_tok, markers in (
            ("personal_profile.py", ("personal_profile.py", "个人档案")),
            ("使用小猪浏览器.md", ("localkb://browser", "小猪浏览器", "browser/jump")),
        ):
            if any(mk in low_t for mk in markers):
                _record(infra_tok, t["domain"], f"定时任务:{t['name']}", t if t["enabled"] else None)

    # 同时扫描自定义技能中的相互引用
    sdir = Path(paths["skills_dir"])
    if sdir.is_dir():
        for sf in sorted(sdir.glob("*.md")):
            if sf.name in ("说明.md", "自定义工作流索引.md"):
                continue
            txt = _read_text_safe(sf)
            dom = _classify_item_domain(sf.stem, txt[:1200]) or "academic"
            for m in _REF_TOKEN_RE.finditer(txt):
                tok = (m.group(1) or m.group(2) or "").strip()
                if tok and tok.casefold() != sf.name.casefold():
                    _record(tok, dom, f"技能:{sf.name}")

    return {"tasks": tasks, "ref_map": ref_map}


def _lookup_ref_info(ref_map: dict, *candidates: str) -> dict:
    domains = set()
    callers = []
    active_tasks = []
    seen_tasks = set()
    for c in candidates:
        k = str(c or "").strip().replace("\\", "/").casefold()
        if not k:
            continue
        for probe in (k, k.rsplit("/", 1)[-1]):
            ent = ref_map.get(probe)
            if not ent:
                continue
            domains.update(ent["domains"])
            for cl in ent["callers"]:
                if cl not in callers:
                    callers.append(cl)
            for at in ent["active_tasks"]:
                if at["name"] not in seen_tasks:
                    seen_tasks.add(at["name"])
                    active_tasks.append(at)
    return {
        "domains": sorted(domains),
        "callers": callers,
        "active_tasks": active_tasks,
        "shared_infrastructure": ("academic" in domains and len(domains) >= 2),
        "locked_by_active_task": bool(active_tasks),
    }


def _scan_client_rules_guards() -> list[dict]:
    """扫描 <HOME>/.agents/rules/*.md，检查是否对学术写作规则缺少空间守卫。"""
    rdir = home_root() / ".agents" / "rules"
    issues = []
    if not rdir.is_dir():
        return issues
    guard_markers = ("仅在学术空间", "非学术空间", "space", "仅学术", "学术研究空间")
    academic_rule_markers = ("humanizer", "论文", "学术", "引注", "法学", "去ai味", "审稿")
    for p in sorted(rdir.glob("*.md")):
        txt = _read_text_safe(p)
        low = (p.name + "\n" + txt).casefold()
        if any(mk in low for mk in academic_rule_markers) and not any(g in low for g in guard_markers):
            issues.append({
                "file": str(p),
                "name": p.name,
                "reason": "该客户端级全局规则会在所有对话无条件注入，但未声明「仅在学术空间生效」前置守卫，切入生活/技术空间时易发生规则串味。",
                "suggestion": "在文件首部补加一句：「适用范围：仅在 PaperPiggy 学术研究空间（default）生效；进入生活、技术或强隔离独立课题空间时自动跳过。」",
            })
    return issues


def analyze_space_drift(space_id: str = DEFAULT_SPACE_ID) -> dict:
    """只读巡检学术空间中的跨域漂移资产，生成《空间整理建议单》数据（0 付费、纯规则确定性）。"""
    sid = resolve_space_id(space_id, require_exists=True)
    reg = load_registry()
    ent = reg["spaces"][sid]
    if ent.get("kind") != "academic":
        return {
            "space_id": sid,
            "checked": False,
            "has_drift": False,
            "suggested_spaces": [],
            "candidates": {"skills": [], "tools": [], "tasks": [], "outputs": [], "memory_blocks": [], "tooldoms": []},
            "shared_infrastructure": [],
            "active_task_locks": [],
            "client_rule_warnings": _scan_client_rules_guards(),
        }

    import agent_ws as AW
    paths = space_paths(sid)
    graph = _build_reference_graph(sid)
    ref_map = graph["ref_map"]
    tasks = graph["tasks"]

    builtin_skill_names = (
        set(getattr(AW, "CORE_WORKFLOW_FILES", ()))
        | set(getattr(AW, "OPTIONAL_WORKFLOW_FILES", ()))
        | set(getattr(AW, "AUX_WORKFLOW_FILES", ()))
        | {"说明.md", "自定义工作流索引.md"}
    )
    builtin_tool_names = {"kb.py", "draft_gate.py"}

    cands = {
        "skills": [],
        "tools": [],
        "tasks": [],
        "outputs": [],
        "memory_blocks": [],
        "tooldoms": [],
    }
    shared_infra = []
    active_locks = []
    suggested_map: dict[str, int] = {}
    ignore_items = _effective_drift_ignores()

    def _bump(dom: str):
        suggested_map[dom] = suggested_map.get(dom, 0) + 1

    # 1. 自定义技能
    sdir = Path(paths["skills_dir"])
    if sdir.is_dir():
        for sf in sorted(sdir.glob("*.md")):
            if not sf.is_file() or sf.name in builtin_skill_names or ".new" in sf.stem or ".user-backup-" in sf.stem:
                continue
            txt = _read_text_safe(sf)
            if _is_drift_ignored(sf.name, txt, stem=sf.stem, ignore_items=ignore_items):
                continue
            rinfo = _lookup_ref_info(ref_map, sf.name, f"{C.AGENT_RELY_NAME}/技能/{sf.name}")
            dom = _classify_item_domain(sf.stem, txt[:1500], ref_info=rinfo)
            if not dom:
                continue
            synced_sid = (
                _find_synced_target_space(reg, dom, "skills_dir", sf)
                if rinfo["locked_by_active_task"] and not rinfo["shared_infrastructure"]
                else None
            )
            item = {
                "name": sf.name,
                "path": str(sf),
                "target_template": dom,
                "shared_infrastructure": rinfo["shared_infrastructure"],
                "locked_by_active_task": rinfo["locked_by_active_task"],
                "callers": rinfo["callers"],
                "active_tasks": rinfo["active_tasks"],
                "recommended_action": (
                    "保留共享层（被学术与非学术任务共用）" if rinfo["shared_infrastructure"]
                    else (
                        f"策略A已同步（{synced_sid} 空间已有同内容副本，原件由活跃任务锁定）"
                        if synced_sid else (
                            "复制副本至目标空间（活跃任务锁定原件）" if rinfo["locked_by_active_task"]
                            else f"迁移至 {dom} 空间"
                        )
                    )
                ),
            }
            if synced_sid:
                item["already_synced_to_space"] = synced_sid
            if rinfo["shared_infrastructure"]:
                shared_infra.append({"type": "skill", **item})
            elif not synced_sid:
                cands["skills"].append(item)
                _bump(dom)
            if rinfo["locked_by_active_task"]:
                active_locks.append({"type": "skill", **item})

    # 2. 自定义工具脚本
    tdir = Path(paths["tools_dir"])
    if tdir.is_dir():
        for tf in sorted(tdir.iterdir()):
            if tf.name in builtin_tool_names or tf.name.startswith("."):
                continue
            txt = _read_text_safe(tf)[:2000] if tf.is_file() else ""
            if _is_drift_ignored(tf.name, txt, stem=tf.stem, ignore_items=ignore_items):
                continue
            rinfo = _lookup_ref_info(ref_map, tf.name, f"{C.AGENT_RELY_NAME}/工具/{tf.name}")
            dom = _classify_item_domain(tf.name, txt, ref_info=rinfo)
            if not dom:
                continue
            synced_sid = (
                _find_synced_target_space(reg, dom, "tools_dir", tf)
                if rinfo["locked_by_active_task"] and not rinfo["shared_infrastructure"]
                else None
            )
            item = {
                "name": tf.name,
                "path": str(tf),
                "target_template": dom,
                "shared_infrastructure": rinfo["shared_infrastructure"],
                "locked_by_active_task": rinfo["locked_by_active_task"],
                "callers": rinfo["callers"],
                "active_tasks": rinfo["active_tasks"],
                "recommended_action": (
                    "保留共享层（被学术与非学术任务共用）" if rinfo["shared_infrastructure"]
                    else (
                        f"策略A已同步（{synced_sid} 空间已有同内容副本，原件由活跃任务锁定）"
                        if synced_sid else (
                            "策略A：锁定原位不移动，待改完外部定时任务路径后再迁" if rinfo["locked_by_active_task"]
                            else f"迁移至 {dom} 空间"
                        )
                    )
                ),
            }
            if synced_sid:
                item["already_synced_to_space"] = synced_sid
            if rinfo["shared_infrastructure"]:
                shared_infra.append({"type": "tool", **item})
            elif not synced_sid:
                cands["tools"].append(item)
                _bump(dom)
            if rinfo["locked_by_active_task"]:
                active_locks.append({"type": "tool", **item})

    # 3. 定时任务
    for t in tasks:
        if t["domain"] == "academic":
            continue
        t_txt = _read_text_safe(Path(t["task_file"]))
        if _is_drift_ignored(t["name"], t_txt, ignore_items=ignore_items):
            continue
        dom = t["domain"]
        item = {
            "name": t["name"],
            "path": t["path"],
            "task_file": t["task_file"],
            "target_template": dom,
            "enabled": t["enabled"],
            "scheduler": t["scheduler"],
            "locked_by_active_task": t["enabled"],
            "recommended_action": (
                "策略A：先迁移关联记忆与技能副本，保留原目录防断链，并按清单更新外部调度器路径"
                if t["enabled"] else f"迁移至 {dom} 空间"
            ),
        }
        cands["tasks"].append(item)
        _bump(dom)
        if t["enabled"]:
            active_locks.append({"type": "task", **item})

    # 4. 交付物顶层目录
    odir = Path(paths["output_dir"])
    if odir.is_dir():
        for sub in sorted(odir.iterdir()):
            if not sub.is_dir() or sub.name in ("定时任务", "投稿管理", "Zotero题录操作"):
                continue
            if _is_drift_ignored(sub.name, ignore_items=ignore_items):
                continue
            dom = _classify_domain(sub.name)
            if not dom:
                continue
            rinfo = _lookup_ref_info(ref_map, sub.name, f"{C.AGENT_OUTPUT_NAME}/{sub.name}")
            item = {
                "name": sub.name,
                "path": str(sub),
                "target_template": dom,
                "shared_infrastructure": rinfo["shared_infrastructure"],
                "locked_by_active_task": rinfo["locked_by_active_task"],
                "active_tasks": rinfo["active_tasks"],
                "recommended_action": (
                    "策略A：锁定原位不移动（被活跃外部定时任务引用）"
                    if rinfo["locked_by_active_task"] else f"迁移至 {dom} 空间交付物"
                ),
            }
            cands["outputs"].append(item)
            _bump(dom)
            if rinfo["locked_by_active_task"]:
                active_locks.append({"type": "output", **item})

    # 5. 项目记忆.md 段落块
    mfile = Path(paths["memory_file"])
    if mfile.is_file():
        raw_mem = _read_text_safe(mfile)
        blocks = [b.strip() for b in re.split(r"\r?\n[ \t]*\r?\n+", raw_mem) if b.strip()]
        for idx, blk in enumerate(blocks):
            if idx == 0 and blk.lstrip().startswith("# "):
                continue
            if _is_pointer_or_migrated_block(blk):
                continue
            if _is_drift_ignored(body=blk, ignore_items=ignore_items):
                continue
            non_comment_lines = [
                ln.strip() for ln in blk.splitlines()
                if ln.strip() and not ln.strip().startswith("<!--")
            ]
            first_content_line = non_comment_lines[0] if non_comment_lines else ""
            m_head = re.match(r"^(?:【[^】]{1,80}】|#{1,4}\s+[^\r\n]{1,80})", first_content_line)
            title_probe = m_head.group(0) if m_head else first_content_line[:60]
            dom = _classify_item_domain(title_probe, blk)
            if not dom:
                continue
            first_line = next((ln.strip() for ln in blk.splitlines() if ln.strip()), "")
            cands["memory_blocks"].append({
                "snippet": first_line[:80],
                "chars": len(blk),
                "target_template": dom,
            })
            _bump(dom)

    # 6. 工具经验子域
    td_dir = Path(paths["memory_tooldoms_dir"])
    if td_dir.is_dir():
        for df in sorted(td_dir.glob("*.md")):
            txt = _read_text_safe(df)
            if _is_drift_ignored(df.name, txt, stem=df.stem, ignore_items=ignore_items):
                continue
            dom = _classify_item_domain(df.stem, txt[:1200])
            if not dom:
                continue
            cands["tooldoms"].append({
                "name": df.stem,
                "path": str(df),
                "chars": len(txt),
                "target_template": dom,
            })
            _bump(dom)

    existing_ids = set(reg["spaces"].keys())
    suggested_spaces = []
    for dom, cnt in sorted(suggested_map.items(), key=lambda kv: (-kv[1], kv[0])):
        tpl = SPACE_TEMPLATES.get(dom, SPACE_TEMPLATES["blank"])
        suggested_spaces.append({
            "template": dom,
            "suggested_id": tpl["suggested_slug"],
            "name": tpl["name"],
            "already_exists": tpl["suggested_slug"] in existing_ids,
            "candidate_count": cnt,
        })

    total_cands = sum(len(v) for v in cands.values())
    rule_warnings = _scan_client_rules_guards()
    return {
        "space_id": sid,
        "checked": True,
        "has_drift": total_cands > 0,
        "total_candidates": total_cands,
        "suggested_spaces": suggested_spaces,
        "candidates": cands,
        "shared_infrastructure": shared_infra,
        "active_task_locks": active_locks,
        "client_rule_warnings": rule_warnings,
    }


# ══════════════════════════════════════════════════════════════════════════════
# 受控跨空间原子搬迁引擎（策略 A + 双边快照 + 双边校验 + 失败双边回滚）
# ══════════════════════════════════════════════════════════════════════════════

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(1 << 16)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _copy_verify_path(src: Path, dst: Path) -> list[dict]:
    """复制文件或目录并逐文件校验 SHA-256，返回已复制文件清单（绝不创建或遍历 symlink/junction）。"""
    records = []
    _reject_links_in_tree(src)
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        h1, h2 = _sha256_file(src), _sha256_file(dst)
        if h1 != h2:
            raise RuntimeError(f"文件校验和不一致：{src.name}")
        records.append({"src": str(src), "dst": str(dst), "sha256": h1})
        return records
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            cur_dir = Path(dirpath)
            dirnames.sort()
            for d in dirnames:
                sub = cur_dir / d
                if _is_link_or_junction(sub):
                    raise ValueError(f"拒绝搬迁目录内的符号链接或目录联接：{sub}")
                (dst / sub.relative_to(src)).mkdir(parents=True, exist_ok=True)
            for fn in sorted(filenames):
                cur = cur_dir / fn
                if _is_link_or_junction(cur):
                    raise ValueError(f"拒绝搬迁目录内的符号链接或目录联接：{cur}")
                rel = cur.relative_to(src)
                target = dst / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cur, target)
                h1, h2 = _sha256_file(cur), _sha256_file(target)
                if h1 != h2:
                    raise RuntimeError(f"目录文件校验和不一致：{rel}")
                records.append({"src": str(cur), "dst": str(target), "sha256": h1})
        return records
    raise FileNotFoundError(f"待搬迁源路径不存在：{src}")


def _snapshot_tree(src_dir: Path, snap_dir: Path) -> None:
    if not src_dir.is_dir():
        return
    snap_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_dir, snap_dir, symlinks=False, dirs_exist_ok=True)


def _restore_tree(snap_dir: Path, live_dir: Path) -> None:
    if not snap_dir.is_dir():
        return
    live_dir.mkdir(parents=True, exist_ok=True)
    backed_rels = set()
    for bp in snap_dir.rglob("*"):
        rel = bp.relative_to(snap_dir)
        backed_rels.add(rel)
        dst = live_dir / rel
        if bp.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            raw = bp.read_bytes()
            tmp = dst.parent / f".{dst.name}.rb.{os.getpid()}.tmp"
            tmp.write_bytes(raw)
            os.replace(tmp, dst)
    for cur in sorted(live_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        rel = cur.relative_to(live_dir)
        if rel not in backed_rels:
            if cur.is_file() or cur.is_symlink():
                cur.unlink()
            elif cur.is_dir():
                try:
                    cur.rmdir()
                except OSError:
                    pass


def _resolve_asset_relpath(kind: str, raw_name: str, src_root: Path, dst_root: Path) -> tuple[str, Path, Path]:
    """校验待搬迁资产相对路径，拒绝绝对路径、盘符、空段、「..」、尾随空格/点以及符号链接/目录联接逃逸。"""
    raw = str(raw_name or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError(f"待搬迁的{kind}路径不能为空或包含非法字符。")
    if raw.startswith(("/", "\\")) or ":" in raw:
        raise ValueError(f"待搬迁的{kind}必须使用相对路径，禁止绝对路径或盘符：{raw_name}")
    p = Path(raw)
    if p.is_absolute() or p.drive:
        raise ValueError(f"待搬迁的{kind}必须使用相对路径，禁止绝对路径或盘符：{raw_name}")
    norm = raw.replace("\\", "/").rstrip("/")
    segs = norm.split("/")
    if not norm or any(
        seg in ("", ".", "..")
        or seg != seg.strip()
        or seg.endswith(".")
        for seg in segs
    ):
        raise ValueError(f"待搬迁的{kind}路径包含非法片段（禁止「..」「.」、空段或尾随空格/点）：{raw_name}")
    rel_path = Path(*segs)
    src_base = src_root.resolve()
    dst_base = dst_root.resolve()
    # 沿未解引用路径逐级排查 symlink / Windows NTFS junction（即使目标指向同一根目录也一律拒绝）
    for root in (src_root, dst_root):
        cur = root
        for seg in segs:
            cur = cur / seg
            if (cur.exists() or cur.is_symlink()) and _is_link_or_junction(cur):
                raise ValueError(f"待搬迁的{kind}路径包含符号链接或目录联接：{raw_name}")
    src_path = src_root / rel_path
    dst_path = dst_root / rel_path
    src_resolved = src_path.resolve(strict=False)
    dst_resolved = dst_path.resolve(strict=False)
    try:
        src_resolved.relative_to(src_base)
        dst_resolved.relative_to(dst_base)
    except ValueError as exc:
        raise ValueError(f"待搬迁的{kind}路径越界：{raw_name}") from exc
    if src_resolved == src_base or dst_resolved == dst_base:
        raise ValueError(f"待搬迁的{kind}路径不能指向根目录本身：{raw_name}")
    return norm, src_path, dst_path


def migrate_assets(
    src_space: str = DEFAULT_SPACE_ID,
    dst_space: str = "",
    memory_snippets: list[str] | None = None,
    memory_target: str = "core",
    summary_pointer: str = "",
    skills: list[str] | None = None,
    tools: list[str] | None = None,
    tasks: list[str] | None = None,
    outputs: list[str] | None = None,
    create_if_missing: dict | None = None,
    allow_locked: bool = False,
    allow_shared: bool = False,
    dry_run: bool = True,
    confirm: bool = False,
) -> dict:
    """受控跨空间原子搬迁。

    策略 A（默认）：
      - 共享基础设施（被学术与非学术共同引用）默认拒绝拆离（保留共享位），除非显式 allow_shared=True；
      - 被活跃外部定时任务硬引用的工具脚本与交付物默认锁定原位不移动（仅搬迁记忆并可复制技能副本），
        同时输出《外部定时任务待改路径对照表》，除非显式 allow_locked=True；
      - 绝不创建 symlink/junction，绝不无备份删除源件（源件一律归档进 跨空间迁移备份/<ts>/archived_from_source/）。
    """
    import agent_ws as AW
    import backup_runner

    src_id = resolve_space_id(src_space, require_exists=True)
    if not str(dst_space or "").strip():
        raise ValueError("必须指定目标空间 dst_space。")
    dst_raw = resolve_space_id(dst_space, require_exists=False)
    if dst_raw == src_id:
        raise ValueError("源空间与目标空间不能相同。")

    dst_exists = space_exists(dst_raw)
    if not dst_exists and not create_if_missing:
        raise ValueError(f"目标空间「{dst_raw}」尚未创建；可先调用 create_space 或传入 create_if_missing 参数。")

    if not dry_run:
        if not confirm:
            raise ValueError("正式执行跨空间搬迁必须先预览（dry_run=True）并显式传入 confirm=True。")
        if backup_runner.active_paperpiggy_restore(C.DATA):
            raise RuntimeError("当前正在执行备份原位恢复，禁止跨空间搬迁。")

    src_paths = space_paths(src_id)
    dst_paths = space_paths(dst_raw)
    graph = _build_reference_graph(src_id)
    ref_map = graph["ref_map"]
    tasks_by_name = {t["name"]: t for t in graph["tasks"]}

    mem_snips = [str(s).strip() for s in (memory_snippets or []) if str(s).strip()]
    skill_list = [str(x).strip() for x in (skills or []) if str(x).strip()]
    tool_list = [str(x).strip() for x in (tools or []) if str(x).strip()]
    task_list = [str(x).strip() for x in (tasks or []) if str(x).strip()]
    out_list = [str(x).strip() for x in (outputs or []) if str(x).strip()]

    if not (mem_snips or skill_list or tool_list or task_list or out_list):
        raise ValueError("请至少指定一项待搬迁内容（memory_snippets / skills / tools / tasks / outputs）。")

    plan_items = []
    locked_skipped = []
    shared_skipped = []
    external_scheduler_checklist = []

    def _queue_asset(kind: str, name: str, src_path: Path, dst_path: Path, rel_key: str, *, copy_only_if_locked: bool = False):
        if not src_path.exists():
            raise FileNotFoundError(f"待搬迁的{kind}不存在：{src_path}")
        _reject_links_in_tree(src_path)
        if dst_path.exists():
            raise FileExistsError(f"目标空间已存在同名{kind}：{dst_path}（已拒绝覆盖）")
        rinfo = _lookup_ref_info(ref_map, name, rel_key)
        if kind == "task":
            tmeta = tasks_by_name.get(name)
            if tmeta and tmeta.get("enabled"):
                rinfo["locked_by_active_task"] = True
                rinfo["active_tasks"] = [{
                    "name": tmeta["name"],
                    "scheduler": tmeta["scheduler"],
                    "task_file": tmeta["task_file"],
                }]
        if rinfo["shared_infrastructure"] and not allow_shared:
            shared_skipped.append({
                "kind": kind,
                "name": name,
                "src": str(src_path),
                "callers": rinfo["callers"],
                "reason": "跨空间共享基础设施，按策略 A 保留在共享层，未搬离。",
            })
            return
        if rinfo["locked_by_active_task"] and not allow_locked:
            for at in rinfo["active_tasks"]:
                external_scheduler_checklist.append({
                    "task_name": at["name"],
                    "scheduler": at["scheduler"],
                    "asset_kind": kind,
                    "old_path": str(src_path),
                    "target_path": str(dst_path),
                    "status": "已按策略A锁定原位；请先在外部调度器更新路径后再二次搬迁"
                              if not copy_only_if_locked
                              else "已复制副本到目标空间、原件保留防断链；请同步更新外部调度器路径",
                })
            if copy_only_if_locked:
                plan_items.append({
                    "kind": kind, "name": name, "src": str(src_path),
                    "dst": str(dst_path), "mode": "copy_keep_source",
                })
            else:
                locked_skipped.append({
                    "kind": kind, "name": name, "src": str(src_path),
                    "active_tasks": rinfo["active_tasks"],
                    "reason": "被启用中的外部定时任务硬引用，按策略 A 锁定原位不移动。",
                })
            return
        if rinfo["locked_by_active_task"]:
            for at in rinfo["active_tasks"]:
                external_scheduler_checklist.append({
                    "task_name": at["name"],
                    "scheduler": at["scheduler"],
                    "asset_kind": kind,
                    "old_path": str(src_path),
                    "target_path": str(dst_path),
                    "status": "已按显式确认同步迁移；请立即在外部调度器将旧路径改为新路径",
                })
        plan_items.append({
            "kind": kind, "name": name, "src": str(src_path),
            "dst": str(dst_path), "mode": "move_archive_source",
        })

    for fn in skill_list:
        norm_fn, sp, dp = _resolve_asset_relpath(
            "skill", fn, Path(src_paths["skills_dir"]), Path(dst_paths["skills_dir"]),
        )
        _queue_asset(
            "skill", norm_fn, sp, dp,
            f"{C.AGENT_RELY_NAME}/技能/{norm_fn}",
            copy_only_if_locked=True,
        )
    for fn in tool_list:
        norm_fn, sp, dp = _resolve_asset_relpath(
            "tool", fn, Path(src_paths["tools_dir"]), Path(dst_paths["tools_dir"]),
        )
        _queue_asset(
            "tool", norm_fn, sp, dp,
            f"{C.AGENT_RELY_NAME}/工具/{norm_fn}",
        )
    for tn in task_list:
        norm_tn, sp, dp = _resolve_asset_relpath(
            "task", tn, Path(src_paths["tasks_dir"]), Path(dst_paths["tasks_dir"]),
        )
        _queue_asset(
            "task", norm_tn, sp, dp,
            f"{C.AGENT_RELY_NAME}/定时任务/{norm_tn}",
        )
    for on in out_list:
        norm_on, sp, dp = _resolve_asset_relpath(
            "output", on, Path(src_paths["output_dir"]), Path(dst_paths["output_dir"]),
        )
        _queue_asset(
            "output", norm_on, sp, dp,
            f"{C.AGENT_OUTPUT_NAME}/{norm_on}",
        )

    # 预览记忆搬迁（验证片段唯一命中与字符守恒）
    mem_preview = None
    if mem_snips:
        mem_preview = AW.compact_memory_entries(
            source="core",
            target=memory_target,
            entry_snippets=mem_snips,
            summary_pointer=summary_pointer,
            dry_run=True,
            src_space=src_id,
            dst_space=dst_raw,
        )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "src_space": src_id,
            "dst_space": dst_raw,
            "will_create_dst_space": not dst_exists,
            "memory_plan": mem_preview,
            "file_plan": plan_items,
            "shared_skipped": shared_skipped,
            "locked_skipped": locked_skipped,
            "external_scheduler_checklist": external_scheduler_checklist,
        }

    created_space = None
    if not dst_exists:
        spec = dict(create_if_missing or {})
        created_space = create_space(
            space_id=dst_raw,
            name=spec.get("name") or dst_raw,
            template=spec.get("template") or "blank",
            description=spec.get("description") or "",
            strict_isolation=spec.get("strict_isolation"),
            allow_personal_profile=spec.get("allow_personal_profile"),
        )

    # Step 1: 双边全量快照备份
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup_root = Path(space_paths(DEFAULT_SPACE_ID)["maintenance_dir"]) / "跨空间迁移备份" / f"{ts}_{src_id}_to_{dst_raw}"
    if backup_root.exists():
        backup_root = backup_root.with_name(f"{backup_root.name}_{uuid.uuid4().hex[:6]}")
    src_snap = backup_root / "src_snapshot"
    dst_snap = backup_root / "dst_snapshot"
    arch_dir = backup_root / "archived_from_source"
    backup_root.mkdir(parents=True, exist_ok=True)

    tracked_subdirs = ("记忆", "技能", "工具", "定时任务")
    src_rely = Path(src_paths["rely_dir"])
    dst_rely = Path(dst_paths["rely_dir"])
    for sd in tracked_subdirs:
        _snapshot_tree(src_rely / sd, src_snap / sd)
        _snapshot_tree(dst_rely / sd, dst_snap / sd)

    journal_path = backup_root / "migration-journal.json"
    journal = {
        "state": "prepared",
        "timestamp": ts,
        "src_space": src_id,
        "dst_space": dst_raw,
        "copied_files": [],
        "archived_sources": [],
        "memory_result": None,
    }
    _atomic_write_json(journal_path, journal)

    moved_outputs_undo: list[tuple[Path, Path]] = []
    created_dst_paths: list[Path] = []
    try:
        # Step 2: 跨空间记忆双边守恒搬迁
        if mem_snips:
            mem_res = AW.compact_memory_entries(
                source="core",
                target=memory_target,
                entry_snippets=mem_snips,
                summary_pointer=summary_pointer,
                dry_run=False,
                src_space=src_id,
                dst_space=dst_raw,
            )
            journal["memory_result"] = mem_res

        # Step 3: 文件类资产逐件 SHA-256 校验复制 + 源件移入归档（绝不 unlink）
        for item in plan_items:
            sp = Path(item["src"])
            dp = Path(item["dst"])
            recs = _copy_verify_path(sp, dp)
            created_dst_paths.append(dp)
            journal["copied_files"].extend(recs)
            if item["mode"] == "move_archive_source":
                arch_dst = arch_dir / item["kind"] / item["name"]
                arch_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(sp), str(arch_dst))
                moved_outputs_undo.append((arch_dst, sp))
                journal["archived_sources"].append({"from": str(sp), "archived_to": str(arch_dst)})

        journal["state"] = "completed"
        _atomic_write_json(journal_path, journal)
    except Exception as exc:
        # Step 4: 双边原子回滚（绝不静默跳过目标侧！）
        rb_errors = []
        # 先撤销已移走归档的交付物/文件
        for arch_p, orig_p in reversed(moved_outputs_undo):
            try:
                if arch_p.exists() and not orig_p.exists():
                    orig_p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(arch_p), str(orig_p))
            except Exception as re_exc:
                rb_errors.append(f"还原源件 {orig_p} 失败：{re_exc}")
        # 删除本次在目标交付物目录新建的目录/文件
        for dp in reversed(created_dst_paths):
            try:
                if dp.is_dir():
                    shutil.rmtree(dp)
                elif dp.is_file():
                    dp.unlink()
            except Exception as re_exc:
                rb_errors.append(f"清理目标半成品 {dp} 失败：{re_exc}")
        # 双边回滚 rely 四大核心子目录
        for sd in tracked_subdirs:
            try:
                if (src_snap / sd).is_dir():
                    _restore_tree(src_snap / sd, src_rely / sd)
            except Exception as re_exc:
                rb_errors.append(f"回滚源空间 {sd} 失败：{re_exc}")
            try:
                if (dst_snap / sd).is_dir():
                    _restore_tree(dst_snap / sd, dst_rely / sd)
            except Exception as re_exc:
                rb_errors.append(f"回滚目标空间 {sd} 失败：{re_exc}")
        journal["state"] = "rolled_back"
        journal["error"] = str(exc)
        journal["rollback_errors"] = rb_errors
        try:
            _atomic_write_json(journal_path, journal)
        except Exception:
            pass
        if rb_errors:
            raise RuntimeError(f"跨空间搬迁失败（{exc}），且回滚出现异常：{'；'.join(rb_errors)}") from exc
        raise RuntimeError(f"跨空间搬迁失败，已双边原子回滚：{exc}") from exc

    return {
        "ok": True,
        "dry_run": False,
        "src_space": src_id,
        "dst_space": dst_raw,
        "created_space": created_space,
        "backup_dir": str(backup_root),
        "memory_result": journal["memory_result"],
        "migrated_items": plan_items,
        "shared_skipped": shared_skipped,
        "locked_skipped": locked_skipped,
        "external_scheduler_checklist": external_scheduler_checklist,
    }
