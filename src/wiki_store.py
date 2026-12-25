# -*- coding: utf-8 -*-
"""
综合层（wiki）存储 —— 把 LLM 的综合**持久化**成带引用、可累积、互链的页面。

- Phase 0：把一次 /chat 问答存成 answer 页（markdown + YAML frontmatter）→ 更新 index.json
  → 嵌入进 LanceDB（chunk_id 以 "::wiki" 结尾，row_type="wiki"）从此可被检索。
- 复用 sac.py 的"LLM→幂等 JSON→原子写"写回模式；嵌入/入表委托 retriever。检索组件热态时
  **进程内即时可搜**；冷态时不为一次写回单独唤醒模型，下一次检索会自动回灌，仍无需重启/重建。
- 只写 DATA/wiki/，随便删不影响文献库/Zotero（config §0 独立性保证）。

provenance 命脉：每页带 sources(论文 key + 页级引用) + generated_by(模型) + generated_at(时间戳)
+ stale(是否过时)。index.json 是元数据的权威事实来源；.md 是给人/Obsidian 读的渲染件。
"""
import sys, os, json, time, hashlib, re, threading, difflib
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C
import llm as L


class WikiWriteDenied(PermissionError):
    """Agent 请求违反 wiki 写入护栏时抛出，例如覆盖人工保存但尚未核验的页面。"""


# index.json 的读-改-写必须串行：FastAPI 是多线程的，两个并发写会丢更新
# （_atomic_write 只防文件撕裂，不防 read-modify-write 的丢更新）。
_INDEX_LOCK = threading.RLock()

# v3 → v4：人工核验页采用“核验版 + Agent 待审修改”双轨；
# Agent 不再覆盖核验版，待审稿不入检索，只有人接受/编辑后才发布为新的核验版。
# 升级机制沿 v0→v1 先例（见 ensure_scaffold / _FACTORY_HASHES）：仅当用户没手改过才自动升级。
SCHEMA_VERSION = "v5"

WIKI_MD_SEED = """# 本地知识库 · 综合层（Wiki）约定 — schema v5

> 本目录（data/wiki/）是"综合层"：把 LLM 对文献的理解**持久化**成可累积、带引用、互链的页面。
> 它是文献库之上的**附加缓存**，不是替代——删除本目录不影响文献库/Zotero/索引。

## 页面种类（kind）
- answer   一次 /chat 问答沉淀下来的综述
- concept  概念页（按需生成 + 缓存）
- topic    主题页（对应 AI 主题聚类的一簇）
- digest   资料汇编（带印刷页引注的综述）
- outline  选题框架 / 三级大纲
- entity   **实体页**：作者、机构、案件、制度——随每次 ingest 增量加厚的骨干节点
- overview **总论页**：随全库演进的 thesis；每读一篇新文献，它被强化或被挑战

## 每页结构
YAML frontmatter（id/kind/title/subject/theme/sources/generated_at/generated_by/stale/by_agent/links）+ markdown 正文。
- theme：用户手动整理到的主题；留空时，应用会按来源与 AI 主题的重合度自动归类。
- sources：本页综合所依据的论文 key（provenance 命脉；每个 key 可回溯到印刷页码）。
- generated_at / generated_by：生成时间与模型（可信度审计）。
- stale：该页已被新文献推翻或不再成立。用 `mark_stale` 置位，检索中乘性重罚。
- by_agent：agent 写回、未经人工核验（界面标 🤖）。
- locked：人工冻结保护开关；为 true 时禁止 agent 修改正文、互链或标脏（也不生成待审稿）。
- source_revs：来源论文全文文件指纹快照；来源原文被替换并重提后，体检可标出 `source_replaced`。
- links：交叉链接到其它 wiki 页 id。用 `set_wiki_links` 维护——**这是把一堆孤岛补成一张图的唯一途径**。
frontmatter 自足：删掉 index.json 也能从各 .md 完整重建。
正文中也可以用 `[[page-id]]` 或 `[[page-id|显示文字]]` 互链到其它 wiki 页；
**链接目标必须真实存在**（lint 的 body_broken_link 会查出指向不存在页的正文互链）。

## 新建页 vs 原地编辑（判定规则）
每次要写回时先做这道判断（经验上这条启发式约 90% 情况给出正确选择，靠的就是把规则写死在本 schema 里）：
- **新建页**：内容是一个可独立成链接目标的**新概念 / 新实体**（人物、机构、案件、制度、学说）——
  它值得被其它页 [[互链]] 指到，就为它建新页（选对 kind：概念用 concept、实体用 entity）。
- **原地编辑**：内容是**既有页**的属性、进展、修正或补充证据——用 update_wiki_page 原地改。
  只改局部小节时优先使用 `mode="replace_section"` 并传 `section`（小节标题），**保留原页其余小节与结构**，
  别整页推倒重写；可传 `if_revision`（并发版本校验）和 `request_id`（防重试重复写入）。
- **拿不准**：原地 append 到最相关的既有页末尾，并在追加内容开头注明「（新增，待归置：…）」，
  留给人工后续决定要不要拆成独立页。

## 写回纪律（给人与 agent）
1. 每个论断后带 [n] 引用，n 对应"参考来源"里的论文；不臆造、不给无出处的断言。
2. 下判断前先 `read_source` 读原文，不要只凭检索片段。
3. 综合是快照不是定论：读者以原文页码为准；旧综合可能已过时。
4. 只写 data/wiki/；绝不改动文献库、索引、Zotero。你能写、不能删。
5. **核验版与待审修改分离**：Agent 更新人工核验页时，系统只保存一份“待审修改”，
   不覆盖核验版、也不进入检索；人可在应用里查看差异后接受并核验，或放弃修改。
   旧页被推翻时仍先用 `mark_stale` 标脏并写清理由。
6. 矛盾/争议只作"未核实"的只读提示，绝不落成 wiki 断言。
7. 新增/更新一篇文献后，用 `propose_wiki_updates(key)` 看它影响了哪些页，逐页处理。
   gist 的经验是：**一篇源常常触及 10-15 个页**。只写一页往往说明你漏了。
8. 定期 `lint_wiki` 体检：孤儿页、过时页、断链、该有独立页却没有的概念。

## 检索中的表现
每页作为一行进同一张 LanceDB 表（chunk_id 以 "::wiki" 结尾）参与召回；命中时标注
"（来自既有综合，可能已过时）"。新鲜页同分让位于原始文献；stale 页乘性重罚，沉到真论文之下。
未配 AI 模型时生成的「证据清单」不入检索表。

## 版本历史
每次写入、人工核验和待审处理都会记一版（有 git 用 git，无 git 用 .history 快照）。
应用可比较核验版与 Agent 待审稿，并接受、编辑后核验或放弃修改；已发布版本仍可从历史回滚。
所以放手改——改错了能退回来。
"""


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _atomic_write(path: Path, text: str, retries=6):
    """原子写文本（复用 atomic_io 唯一临时文件与 Windows 瞬态锁退避重试）。"""
    import atomic_io as AIO
    AIO.atomic_write_text(path, text, encoding="utf-8", retries=retries)


# 页种 → 目录。加 entity（实体页）/ overview（演进中的总论）——gist 反复点名却一直缺席的两个骨干页种。
# 所有遍历 kind 的地方都用 KINDS，别再散落多份字符串元组（曾漏掉新 kind 导致删除/重建时遗漏文件）。
KIND_DIRS = {
    "answer":   lambda: C.WIKI_ANSWERS_DIR,
    "concept":  lambda: C.WIKI_CONCEPTS_DIR,
    "topic":    lambda: C.WIKI_TOPICS_DIR,
    "digest":   lambda: C.WIKI_DIGEST_DIR,
    "outline":  lambda: C.WIKI_OUTLINE_DIR,
    "entity":   lambda: C.WIKI_ENTITY_DIR,
    "overview": lambda: C.WIKI_OVERVIEW_DIR,
}
KINDS = tuple(KIND_DIRS)
PENDING_DIR_NAME = ".pending"


_DEFAULT_WIKI_GITIGNORE = (
    "# index.json 可由各 .md 的 frontmatter 完整重建，不入库（否则每次写入都产生一次大 JSON 变更）\n"
    "index.json\n"
    "index.corrupt-*.json\n"
    "# 无 git 时的快照兜底，与 git 互斥\n"
    ".history/\n"
    "# 幂等请求日志（运行态缓存，不入版本历史）\n"
    ".wiki_requests.json\n"
)


def _ensure_wiki_gitignore():
    """确保 data/wiki/.gitignore 排除了 .wiki_requests.json；已有文件缺失时安全追加，不破坏用户其它项。"""
    gi = C.WIKI_DIR / ".gitignore"
    try:
        if not gi.exists():
            _atomic_write(gi, _DEFAULT_WIKI_GITIGNORE)
            return
        cur = gi.read_text(encoding="utf-8")
        lines = [ln.strip() for ln in cur.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if ".wiki_requests.json" not in lines:
            sep = "" if (not cur or cur.endswith("\n")) else "\n"
            addition = f"{sep}# 幂等请求日志（运行态缓存，不入版本历史）\n.wiki_requests.json\n"
            _atomic_write(gi, cur + addition)
    except Exception as e:
        print(f"[wiki] 更新 .gitignore 失败（不影响写入）：{e}", file=sys.stderr, flush=True)


def ensure_scaffold():
    """建目录 + 保证 .gitignore 与 WIKI.md 存在且不过期。

    WIKI.md 是 gist 的第 3 层 schema，会被 MCP initialize 整篇下发给 agent —— 它过期，
    agent 就照着旧规约干活（比如不知道有 entity 页、不知道该 mark_stale 而不是覆盖）。
    但用户可能手改过它，所以只在**内容仍是我们某个已知旧版原样**时才升级；
    一旦发现被改动过，就保留用户版本，只提示一句。"""
    for d in [C.WIKI_DIR, C.WIKI_DIR / PENDING_DIR_NAME] + [f() for f in KIND_DIRS.values()]:
        d.mkdir(parents=True, exist_ok=True)
    _ensure_wiki_gitignore()
    if not C.WIKI_SCHEMA_MD.exists():
        _atomic_write(C.WIKI_SCHEMA_MD, WIKI_MD_SEED)
        return
    try:
        cur = C.WIKI_SCHEMA_MD.read_text(encoding="utf-8")
    except Exception:
        return
    if f"schema {SCHEMA_VERSION}" in cur:
        return
    if _looks_untouched(cur):
        # EN-W6：留档名按旧版内容里的版本号命名（v1 起标题带 "schema vN"；探不到的老文件按 v0 处理），
        # 别再写死 WIKI.v0.md——否则 v1→v2 升级会把 v1 存进 v0 的档。
        m = re.search(r"schema (v\d+)", cur)
        old_ver = m.group(1) if m else "v0"
        _atomic_write(C.WIKI_DIR / f"WIKI.{old_ver}.md", cur)      # 留档
        _atomic_write(C.WIKI_SCHEMA_MD, WIKI_MD_SEED)
        print(f"[wiki] WIKI.md 已升级到 schema {SCHEMA_VERSION}（旧版留档为 WIKI.{old_ver}.md）",
              file=sys.stderr, flush=True)
        try:
            import wiki_vcs as V
            V.commit(f"WIKI.md 升级到 schema {SCHEMA_VERSION}")
        except Exception:
            pass
    else:
        newp = _ensure_wiki_sidecar()
        print("[wiki] WIKI.md 似乎被手工改过，已保留你的版本；新版规约另存为 "
              f"{newp.name if newp else 'WIKI.new.md'}，可在应用里查看差异并交给 Agent 合并",
              file=sys.stderr, flush=True)


# 各历史版本出厂 WIKI.md 的 normalized（去所有空白）sha1。
# 只有内容与某个出厂版**一字不差**时才自动升级。
# 不能靠"含有某几个特征串"来判断——用户在文件末尾追加自己的规矩后，特征串依然都在，
# 那样会把他写的东西直接覆盖掉。
_FACTORY_HASHES = {
    "2d7c7749b165d5640772d62791c6f9e569aa5e47",   # schema v0
    "21793476a7a6538582a3d14eb0651f426d4b45a6",   # schema v1（EN-W6：升 v2 时对 v1 出厂原样放行自动升级）
    "ae231356c6227b1fa88b02982a29611b1ae3f52b",   # schema v2（升 v3 时放行自动升级）
    "53d369cf71b4583d60a44084e702f23d8873f672",   # schema v3（未来升级时不得删除）
    "e2f9cc229104ba93b4e2deef799016c310d0daf6",   # schema v4（核验版 + Agent 待审稿）
    "2126cbf9be0c984f0f4a2fb46b46884488cd426e",   # schema v5（小节替换 / 冻结保护 / 版本并发 / 来源替换告警）
}
# 一个 schema 版本只能对应一份出厂正文。只改 seed 却忘记 bump 版本时，check_guides 必须挡住发布。
_SCHEMA_HASHES = {
    "v2": "ae231356c6227b1fa88b02982a29611b1ae3f52b",
    "v3": "53d369cf71b4583d60a44084e702f23d8873f672",
    "v4": "e2f9cc229104ba93b4e2deef799016c310d0daf6",
    "v5": "2126cbf9be0c984f0f4a2fb46b46884488cd426e",
}


def _norm_hash(text):
    return hashlib.sha1(re.sub(r"\s+", "", text or "").encode("utf-8")).hexdigest()


def _looks_untouched(text):
    """WIKI.md 是否仍是某个出厂原样（没被用户改过一个字）。"""
    return _norm_hash(text) in _FACTORY_HASHES


_UPDATE_STATE = ".paperpiggy-template-updates.json"


def _wiki_state_path():
    return C.WIKI_DIR / _UPDATE_STATE


def _load_wiki_state():
    try:
        d = json.loads(_wiki_state_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_wiki_state(d):
    p = _wiki_state_path()
    _atomic_write(p, json.dumps(d, ensure_ascii=False, indent=2))


def _current_wiki_sidecar():
    wanted = _norm_hash(WIKI_MD_SEED)
    for p in [C.WIKI_DIR / "WIKI.new.md"] + [C.WIKI_DIR / f"WIKI.new.{i}.md" for i in range(2, 100)]:
        try:
            if p.exists() and _norm_hash(p.read_text(encoding="utf-8")) == wanted:
                return p
        except Exception:
            continue
    return None


def _ensure_wiki_sidecar():
    """写当前规约旁本；任何被用户改过的旧旁本都保留并换新编号。"""
    hit = _current_wiki_sidecar()
    if hit:
        return hit
    p = C.WIKI_DIR / "WIKI.new.md"
    if p.exists():
        try:
            if _norm_hash(p.read_text(encoding="utf-8")) not in _FACTORY_HASHES:
                for i in range(2, 100):
                    alt = C.WIKI_DIR / f"WIKI.new.{i}.md"
                    if not alt.exists():
                        p = alt
                        break
        except Exception:
            return None
    _atomic_write(p, WIKI_MD_SEED)
    return p


def upgrade_status(include_ignored=False):
    ensure_scaffold()
    try:
        cur = C.WIKI_SCHEMA_MD.read_text(encoding="utf-8")
    except Exception:
        cur = ""
    wanted = _norm_hash(WIKI_MD_SEED)
    if _norm_hash(cur) == wanted or f"schema {SCHEMA_VERSION}" in cur:
        return {"pending_count": 0, "items": []}
    sidecar = _ensure_wiki_sidecar()
    status = "pending" if sidecar else "customized"
    if _load_wiki_state().get("wiki/WIKI.md") == wanted:
        status = "ignored"
    if status == "ignored" and not include_ignored:
        return {"pending_count": 0, "items": []}
    item = {"kind": "wiki", "key": "wiki/WIKI.md", "label": "综述库写回规约",
            "status": status, "main_path": str(C.WIKI_SCHEMA_MD),
            "new_path": str(sidecar or ""), "current_hash": wanted}
    return {"pending_count": int(status == "pending"), "items": [item]}


def template_diff():
    old = C.WIKI_SCHEMA_MD.read_text(encoding="utf-8") if C.WIKI_SCHEMA_MD.exists() else ""
    return "".join(difflib.unified_diff(
        old.splitlines(True), WIKI_MD_SEED.splitlines(True),
        fromfile="你的版本/WIKI.md", tofile="新版出厂/WIKI.md", n=3)) or "（只有空白差异）"


def acknowledge_update(current_hash):
    if current_hash != _norm_hash(WIKI_MD_SEED):
        raise ValueError("这条升级提醒已经过期，请刷新后再试")
    d = _load_wiki_state()
    d["wiki/WIKI.md"] = current_hash
    _save_wiki_state(d)


def replace_with_factory(current_hash):
    if current_hash != _norm_hash(WIKI_MD_SEED):
        raise ValueError("新版已变化，请刷新后再试")
    C.WIKI_DIR.mkdir(parents=True, exist_ok=True)
    backup = None
    if C.WIKI_SCHEMA_MD.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = C.WIKI_DIR / f"WIKI.user-backup-{stamp}.md"
        i = 2
        while backup.exists():
            backup = C.WIKI_DIR / f"WIKI.user-backup-{stamp}-{i}.md"
            i += 1
        _atomic_write(backup, C.WIKI_SCHEMA_MD.read_text(encoding="utf-8"))
    _atomic_write(C.WIKI_SCHEMA_MD, WIKI_MD_SEED)
    d = _load_wiki_state()
    d.pop("wiki/WIKI.md", None)
    _save_wiki_state(d)
    return str(backup or "")


# ═══ index.json（页元数据缓存；.md 的 frontmatter 才是可重建的事实来源）════════
def _parse_frontmatter(text):
    """解析本模块自己写出的 frontmatter（固定 `key: value`，值为 JSON 或裸串）。不依赖 pyyaml。"""
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end < 0:
        return None
    meta = {}
    for ln in text[3:end].strip().splitlines():
        if ":" not in ln:
            continue
        k, _, v = ln.partition(":")
        k, v = k.strip(), v.strip()
        try:
            meta[k] = json.loads(v)      # title/sources/links/stale/by_agent 都是合法 JSON
        except Exception:
            meta[k] = v                  # id/kind/generated_at/generated_by 是裸串
    return meta or None


def _build_by_source(pages):
    """反查：某论文 key → 引用它的 wiki 页 id 列表（供 stale 传播 / backlinks）。"""
    bs = {}
    for p in pages:
        for s in p.get("sources", []):
            key = s.get("key") if isinstance(s, dict) else s
            if key:
                bs.setdefault(key, [])
                if p["id"] not in bs[key]:
                    bs[key].append(p["id"])
    return bs


def _rebuild_index_from_disk():
    """从各 kind 目录的 .md frontmatter 重建 index.json。
       旧行为是解析失败就静默返回空表，而紧接着的任何一次保存都会把这张空表写回盘
       —— 所有旧页的元数据被永久裁掉。宁可慢，也不能丢。"""
    pages = []
    for kind in KINDS:
        d = kind_dir(kind)
        if not d.exists():
            continue
        for f in sorted(d.glob("*.md")):
            try:
                fm = _parse_frontmatter(f.read_text(encoding="utf-8"))
            except Exception:
                fm = None
            if not fm or not fm.get("id"):
                continue
            entry = {
                "id": fm["id"], "kind": fm.get("kind", kind), "title": fm.get("title", ""),
                "subject": fm.get("subject", "") or fm.get("title", ""),
                "theme": fm.get("theme", "") or "",
                "sources": [{"key": k, "citation": _resolve_citation(k)}
                            for k in (fm.get("sources") or [])],
                "generated_at": fm.get("generated_at", ""),
                "generated_by": fm.get("generated_by", ""),
                "verified_at": fm.get("verified_at", "") or "",   # W3：核验章随 .md 重建，不因 index 损坏而丢
                "stale": bool(fm.get("stale")), "by_agent": bool(fm.get("by_agent")),
                "locked": bool(fm.get("locked")),
                "source_revs": fm.get("source_revs") if isinstance(fm.get("source_revs"), dict) else {},
                "links": fm.get("links") or [],
            }
            ext = _norm_external_sources(fm.get("external_sources"))
            if ext:
                entry["external_sources"] = ext
            pages.append(entry)
    print(f"[wiki] index.json 已从 {len(pages)} 个 .md 重建", file=sys.stderr, flush=True)
    idx = {"pages": pages, "by_source": _build_by_source(pages), "updated_at": _now()}
    try:
        _save_index(idx)     # 立刻落盘：否则此后每次 load_index 都要重新报损坏并全盘重扫
    except Exception as e:
        print(f"[wiki] 重建结果落盘失败（仅本次内存可用）：{e}", file=sys.stderr, flush=True)
    return idx


def load_index():
    """损坏/缺失时**不**返回空表（那等于授权下一次保存清空全库），而是从 .md 扫盘重建。"""
    if C.WIKI_INDEX.exists():
        raw = None
        try:
            raw = C.WIKI_INDEX.read_text(encoding="utf-8")
            idx = json.loads(raw)
            if isinstance(idx, dict) and isinstance(idx.get("pages"), list):
                return idx
            raise ValueError("结构异常：pages 不是列表")
        except Exception as e:
            print(f"[wiki] index.json 损坏（{e}），改从 .md 重建", file=sys.stderr, flush=True)
            if raw is not None:                     # 坏文件留档，便于事后查证
                try:
                    _atomic_write(C.WIKI_DIR / f"index.corrupt-{int(time.time())}.json", raw)
                except Exception:
                    pass
            return _rebuild_index_from_disk()
    return _rebuild_index_from_disk()               # 不存在也扫盘：可能只是 index.json 被误删


def _save_index(idx):
    with _INDEX_LOCK:
        idx["updated_at"] = _now()
        _atomic_write(C.WIKI_INDEX, json.dumps(idx, ensure_ascii=False, indent=1))


def index_map():
    """id -> 页元数据 dict（供 retriever 载入 M["wiki"]，做标注/降权/展示）。"""
    return {p["id"]: p for p in load_index().get("pages", [])}


def is_indexed(page_id):
    """该 wiki 页是否**真的**在 LanceDB 检索表里（full 模式入表成功才算）。
       wiki-cached-indexed-true：命中缓存时据此按实回填 indexed，
       避免 light 模式/入表失败时仍谎报 indexed=True。"""
    try:
        import retriever as R
        cid = f"{page_id}::wiki"
        return cid in R.existing_chunk_ids([cid])
    except Exception:
        return False


def _upsert_index(meta):
    with _INDEX_LOCK:                     # 读-改-写必须串行，否则并发保存会丢页
        idx = load_index()
        pages = [p for p in idx.get("pages", []) if p.get("id") != meta["id"]]
        # W3：verified_at 一并入表；正文被重写(_persist_page)时 meta 无此键 → 置空=核验自然失效
        entry = {k: meta.get(k) for k in
                 ("id", "kind", "title", "subject", "sources", "generated_at", "generated_by",
                  "verified_at", "stale", "by_agent", "locked", "links", "theme", "source_revs")}
        ext = _norm_external_sources(meta.get("external_sources"))
        if ext:
            entry["external_sources"] = ext
        pages.append(entry)
        idx["pages"] = pages
        idx["by_source"] = _build_by_source(pages)
        _save_index(idx)


# ═══ id / 标题 / 路径 ════════════════════════════════════════════
def _norm(s):
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


def _answer_id(query):
    h = hashlib.sha1(_norm(query).encode("utf-8")).hexdigest()[:8]
    return f"answer-{h}"


def _title_from(query, answer):
    """Phase 0 标题：用问题首句（Phase 1 概念/主题页由 LLM 命名）。"""
    base = (query or answer or "").strip().replace("\n", " ")
    base = re.sub(r"[?？。.!！]+$", "", base)
    return base[:40] or "本地综合"


def kind_dir(kind):
    f = KIND_DIRS.get(kind)
    return f() if f else C.WIKI_ANSWERS_DIR


_PAGE_ID_RE = re.compile(r"^[\w-]{1,120}$", re.UNICODE)


def validate_page_id(page_id):
    """只接受可安全用作单个 Markdown 文件名的稳定页面 id。"""
    page_id = str(page_id or "")
    if not _PAGE_ID_RE.fullmatch(page_id):
        raise ValueError("页面 id 只能包含字母、数字、中文、下划线和连字符，且不超过 120 字符")
    return page_id


def page_path(page_id, kind):
    page_id = validate_page_id(page_id)
    root = kind_dir(kind).resolve()
    path = (root / f"{page_id}.md").resolve()
    try:
        path.relative_to(root)
    except ValueError as e:  # 双保险：即使未来放宽 id 规则，也不能越出对应页种目录
        raise ValueError("页面路径越出了综述库目录") from e
    return path


def pending_page_path(page_id, kind):
    """Agent 对人工核验页的待审稿；与已发布 Markdown 物理分离，不参与 index 重建与检索。"""
    page_id = validate_page_id(page_id)
    kind = kind if kind in KINDS else "answer"
    root = (C.WIKI_DIR / PENDING_DIR_NAME / kind_dir(kind).name).resolve()
    path = (root / f"{page_id}.md").resolve()
    try:
        path.relative_to(root)
    except ValueError as e:
        raise ValueError("待审页面路径越出了综合库目录") from e
    return path


def _pending_path_for_meta(meta):
    return pending_page_path(meta["id"], meta.get("kind", "answer"))


def has_pending_review(page_id, kind=None):
    meta = index_map().get(page_id) if kind is None else {"id": page_id, "kind": kind}
    return bool(meta and _pending_path_for_meta(meta).exists())


def _read_pending(page_id, meta=None):
    meta = meta or index_map().get(page_id)
    if not meta:
        return None
    path = _pending_path_for_meta(meta)
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        fm = _parse_frontmatter(text)
    except Exception:
        return None
    if not fm or fm.get("id") != page_id:
        return None
    return {"path": path, "markdown": text, "meta": fm}



def _page_revision(page_id, kind="answer"):
    """返回页文件内容的 16 位乐观锁版本戳；不存在时返回空串。"""
    p = page_path(page_id, kind or "answer")
    if not p.exists():
        return ""
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except Exception:
        return ""


def _requests_log_path():
    return C.WIKI_DIR / ".wiki_requests.json"


def _get_wiki_request(request_id):
    rid = str(request_id or "").strip()
    if not rid:
        return None
    p = _requests_log_path()
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        ent = d.get(rid) if isinstance(d, dict) else None
        return dict(ent.get("result") or {}) if isinstance(ent, dict) else None
    except Exception:
        return None


def _save_wiki_request(request_id, result):
    rid = str(request_id or "").strip()
    if not rid or not isinstance(result, dict):
        return
    p = _requests_log_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    d[rid] = {"ts": _now(), "result": dict(result)}
    if len(d) > 300:
        keep = list(d.items())[-300:]
        d = dict(keep)
    try:
        _ensure_wiki_gitignore()
        _atomic_write(p, json.dumps(d, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _current_source_rev(key):
    """读取文献深索提取产物里记录的文件指纹（source_rev）；未深索或无指纹时返回空串。"""
    k = str(key or "").strip()
    if not k:
        return ""
    try:
        p = C.EXTRACTED / f"{k}.json"
        if not p.exists():
            try:
                import retriever as R
                st = str(((R.M.get("papers") or {}).get(k) or {}).get("stem") or "").strip()
                if st:
                    p = C.EXTRACTED / f"{st}.json"
            except Exception:
                pass
        if not p.exists():
            return ""
        data = json.loads(p.read_text(encoding="utf-8"))
        return str((data or {}).get("source_rev") or "").strip()
    except Exception:
        return ""


def _collect_source_revs(norm_sources, existing=None):
    old_revs = (existing or {}).get("source_revs") if isinstance((existing or {}).get("source_revs"), dict) else {}
    revs = {}
    for s in norm_sources or []:
        k = (s.get("key") if isinstance(s, dict) else s) or ""
        k = str(k).strip()
        if not k:
            continue
        rev = _current_source_rev(k) or str(old_revs.get(k) or "").strip()
        if rev:
            revs[k] = rev
    return revs


def _replace_markdown_section(old_body, section, replacement_body):
    """按 Markdown 标题替换指定小节正文，保留同级或更高级别的后续小节。"""
    target = re.sub(r"^#+\s*", "", str(section or "").strip()).strip()
    if not target:
        raise ValueError("mode='replace_section' 需要提供 section（目标小节标题）")
    lines = (old_body or "").splitlines()
    in_fence = False
    start_idx = None
    start_level = None
    norm = lambda s: re.sub(r"[\s`*_：:]+", "", s).lower()
    target_norm = norm(target)
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", ln)
        if not m:
            continue
        hd = m.group(2).strip()
        if hd == target or hd.lower() == target.lower() or norm(hd) == target_norm:
            start_idx = idx
            start_level = len(m.group(1))
            break
    if start_idx is None:
        raise ValueError(f"未找到小节「{target}」，请先用 get_wiki_page 核对小节标题")
    end_idx = len(lines)
    in_fence = False
    for idx in range(start_idx + 1, len(lines)):
        s = lines[idx].strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", lines[idx])
        if m and len(m.group(1)) <= start_level:
            end_idx = idx
            break
    rep_lines = (replacement_body or "").strip().splitlines()
    has_head = bool(rep_lines and re.match(r"^#{1,6}\s+", rep_lines[0]))
    if has_head:
        new_slice = rep_lines
    else:
        new_slice = [lines[start_idx], ""] + rep_lines
    tail = lines[end_idx:]
    out = lines[:start_idx] + new_slice + ([""] + tail if tail else [])
    return "\n".join(out).strip()


# ═══ 页面渲染（frontmatter + markdown；不依赖 pyyaml）═══════════════
def _norm_external_sources(items):
    """规整外部官方出处列表（用于无本地论文 key 但有明确外部权威出处的综述/汇编页）。"""
    if not items or not isinstance(items, list):
        return []
    out = []
    for it in items:
        if isinstance(it, str):
            s = it.strip()
            if s:
                out.append(s)
        elif isinstance(it, dict):
            cleaned = {str(k): v for k, v in it.items() if v not in (None, "", [])}
            if cleaned:
                out.append(cleaned)
    return out


def _frontmatter(meta):
    def jl(items):
        return "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in items) + "]"
    src_keys = [(s.get("key") if isinstance(s, dict) else s) for s in meta.get("sources", [])]
    ext_sources = _norm_external_sources(meta.get("external_sources"))
    verified_at = str(meta.get("verified_at") or "").strip()
    # subject / by_agent / verified_at / external_sources 一并落盘：.md 必须自足到能重建 index.json
    lines = [
        "---",
        f"id: {meta['id']}",
        f"kind: {meta['kind']}",
        f"title: {json.dumps(meta.get('title', ''), ensure_ascii=False)}",
        f"subject: {json.dumps(meta.get('subject', '') or '', ensure_ascii=False)}",
        f"theme: {json.dumps(meta.get('theme', '') or '', ensure_ascii=False)}",
        f"sources: {jl([k for k in src_keys if k])}",
        *([f"external_sources: {json.dumps(ext_sources, ensure_ascii=False)}"]
          if (ext_sources or "external_sources" in meta) else []),
        f"generated_at: {meta.get('generated_at', '')}",
        f"generated_by: {meta.get('generated_by', '')}",
        *([f"verified_at: {verified_at}"] if verified_at else []),
        f"stale: {'true' if meta.get('stale') else 'false'}",
        f"by_agent: {'true' if meta.get('by_agent') else 'false'}",
        f"locked: {'true' if meta.get('locked') else 'false'}",
        *([f"source_revs: {json.dumps(meta.get('source_revs'), ensure_ascii=False)}"] if meta.get("source_revs") else []),
        f"links: {jl(meta.get('links', []))}",
        "---",
    ]
    return "\n".join(lines)


def _render_md(meta, question, answer, sources):
    body = [_frontmatter(meta), "", f"# {meta.get('title', '')}", ""]
    if question:
        body += [f"> **研究问题**：{question}", ""]
    body.append(answer.strip())
    if sources:
        body += ["", "---", "", "**参考来源**（可回溯到论文页码）：", ""]
        for i, s in enumerate(sources, 1):
            body.append(f"{i}. {s.get('citation', '') or s.get('key', '')}")
    gb = meta.get("generated_by", "") or ""
    if is_degraded(gb):
        body += ["", f"*（⚠ {degraded_reason(gb)}。生成于 {meta.get('generated_at', '')}，"
                 f"基于 {len(sources)} 篇。请以原文为准。）*"]
    else:
        body += ["", f"*（本页为本地综合，生成于 {meta.get('generated_at', '')} · 基于 "
                 f"{len(sources)} 篇 · 模型 {gb or '未知'}；可能已过时，请以原文为准。）*"]
    return "\n".join(body)


def _strip_leading_scaffold(body, title="", question=""):
    """剥掉调用方误放进正文开头的渲染外壳（同名 H1 / 同一研究问题）。

    _render_md 会统一生成这两行。MCP 调用方若把完整 Markdown 又塞进 content，旧行为会把
    标题和研究问题各写两遍。这里只处理**开头且内容完全相同**的外壳，不碰正文中正常的小标题。
    """
    lines = (body or "").strip().splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)

    title = (title or "").strip()
    question = (question or "").strip()
    if lines and title and lines[0].strip() == f"# {title}":
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)

    if lines and question:
        qline = lines[0].strip()
        if re.fullmatch(r">\s*\*\*研究问题\*\*[：:]\s*" + re.escape(question), qline):
            lines.pop(0)
            while lines and not lines[0].strip():
                lines.pop(0)
    return "\n".join(lines).strip()


_AUTO_FOOTER_LINE_RE = re.compile(
    r"(?m)^\*(?:（|\()(?:本页为本地综合，生成于 [^\n]*|⚠ [^\n]*)(?:）|\))\*\s*$"
)
_AUTO_SOURCES_DIVIDER_RE = re.compile(
    r"\n[ \t]*---[ \t]*\n+\s*\*\*参考来源\*\*(?:（可回溯到论文页码）)?[：:]?"
)
_AUTO_SOURCES_HEAD_RE = re.compile(
    r"\n\s*\*\*参考来源\*\*（可回溯到论文页码）[：:]?"
)


def _strip_leading_frontmatter(body):
    """若调用方把带本模块 YAML frontmatter 的整篇 .md 传回正文，先安全剥掉开头 frontmatter。"""
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").lstrip()
    if text.startswith("---\n"):
        end = text.find("\n---", 3)
        if end > 0 and re.search(r"(?m)^id:\s*\S+", text[4:end]):
            rest = text[end + 4:]
            return rest.lstrip("\n").strip()
    return (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _strip_trailing_scaffold(body):
    """剥掉正文尾部误带入的自动渲染参考来源块与落款行，避免 _render_md 重复叠加。"""
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    while text:
        prev = text
        text = _AUTO_SOURCES_DIVIDER_RE.split(text, maxsplit=1)[0].strip()
        text = _AUTO_SOURCES_HEAD_RE.split(text, maxsplit=1)[0].strip()
        text = _AUTO_FOOTER_LINE_RE.sub("", text).strip()
        if text == prev:
            break
    return text


def _clean_body_for_persist(body, title="", question=""):
    """落盘前统一剥离头尾自动渲染外壳（frontmatter / 同名标题 / 研究问题 / 参考来源块 / 自动尾注）。"""
    text = _strip_leading_frontmatter(body)
    text = _strip_leading_scaffold(text, title, question)
    text = _strip_trailing_scaffold(text)
    return text


def _leading_scaffold_count(body, title="", question=""):
    """返回正文开头连续出现了几层同名渲染外壳；正常落盘页应恰好为 1。"""
    rest, count = (body or "").strip(), 0
    while rest:
        stripped = _strip_leading_scaffold(rest, title, question)
        if stripped == rest:
            break
        count += 1
        rest = stripped
    return count


def _plain_body(answer, sources):
    """给 reranker/嵌入用的纯文本（答案 + 来源引用），比 markdown 更利于语义匹配。"""
    src = " ".join(s.get("citation", "") for s in sources)
    return (answer + "\n" + src).strip()


def _snapshot(page_id, message="", path=None):
    """记一版历史（git 或快照兜底）。永不抛异常——版本历史是安全网，不是写入路径上的关卡。"""
    try:
        import wiki_vcs as V
        meta = index_map().get(page_id)
        if not meta:
            return None
        p = Path(path) if path is not None else page_path(page_id, meta.get("kind", "answer"))
        return V.snapshot(page_id, p, message)
    except Exception as e:
        print(f"[wiki] 记录版本失败（不影响写入）{page_id}：{e}", file=sys.stderr, flush=True)
        return None


def page_history(page_id, limit=30):
    import wiki_vcs as V
    meta = index_map().get(page_id)
    if not meta:
        raise ValueError(f"无此综合页 {page_id}")
    return {"id": page_id, "title": meta.get("title", ""), "backend": V.backend(),
            "versions": V.history(page_id, kind_dir(meta.get("kind", "answer")).name, limit)}


def restore_page(page_id, rev):
    """把某页回滚到历史版本：取回旧 .md → 重写盘 → 重建 index 条目 → 重新入表。
       回滚本身也会记一版（可再回滚回去）。"""
    import wiki_vcs as V
    if has_pending_review(page_id):
        raise ValueError("这一页有 Agent 待审修改，请先接受或放弃修改，再回滚已发布版本")
    with _INDEX_LOCK:
        meta = index_map().get(page_id)
        if not meta:
            raise ValueError(f"无此综合页 {page_id}")
        kind = meta.get("kind", "answer")
        old_md = V.read_at(page_id, rev, kind_dir(kind).name)
        fm = _parse_frontmatter(old_md)
        if not fm or fm.get("id") != page_id:
            raise ValueError(f"版本 {rev} 的内容不是这一页（frontmatter 对不上）")
        _atomic_write(page_path(page_id, kind), old_md)

        entry = {
            "id": page_id, "kind": fm.get("kind", kind), "title": fm.get("title", ""),
            "subject": fm.get("subject", "") or fm.get("title", ""),
            "theme": fm.get("theme", "") or "",
            "sources": [{"key": k, "citation": _resolve_citation(k)} for k in (fm.get("sources") or [])],
            "generated_at": fm.get("generated_at", ""), "generated_by": fm.get("generated_by", ""),
            "verified_at": fm.get("verified_at", "") or "",   # W3：回滚版本里若有核验章则一并恢复
            "stale": bool(fm.get("stale")), "by_agent": bool(fm.get("by_agent")),
            "locked": bool(fm.get("locked")),
            "source_revs": fm.get("source_revs") if isinstance(fm.get("source_revs"), dict) else {},
            "links": fm.get("links") or [],
        }
        ext = _norm_external_sources(fm.get("external_sources"))
        if ext:
            entry["external_sources"] = ext
        _upsert_index(entry)

    body = re.sub(r"^---[\s\S]*?\n---\n?", "", old_md).strip()
    if not is_degraded(entry["generated_by"]):
        try:
            import retriever as R
            R.index_wiki_page(page_id, entry["title"], body, entry)
        except Exception as e:
            print(f"[wiki] 回滚后重新入表失败：{e}", file=sys.stderr, flush=True)
    _snapshot(page_id, f"回滚到 {rev}")
    return {"id": page_id, "restored_from": rev, "title": entry["title"]}


def is_degraded(generated_by):
    """降级产物判定：未配 key / LLM 调用失败 / 库内无命中。

    这类页的正文**不是综合**，而是原文片段清单或占位提示（见 research_assistant._fallback_body）。
    它们绝不能进检索表与真论文同台竞争——否则用户搜到的"综述"其实是自己文献的片段复读，
    还带着 wiki 徽标冒充综合。成功的 LLM 综述 generated_by=模型名。
    （generated_by 为空不算降级：网页手工保存答案时可能不带模型名。）"""
    gb = (generated_by or "").strip()
    return gb.startswith("fallback(") or gb in ("no-hits", "no-key")


def degraded_reason(generated_by):
    """给人看的降级原因（法学研究者读得懂的话，不是 "fallback(no-key)" 这种黑话）。"""
    gb = (generated_by or "").strip()
    if gb in ("no-key", "fallback(no-key)"):
        return "未配置 AI 模型，本页只是库内原文片段的清单，不是 AI 写的综述"
    if gb == "no-hits":
        return "知识库里没有相关文献，本页没有实质内容"
    if gb.startswith("fallback("):
        return "AI 生成失败，本页退化成了库内原文片段的清单，不是 AI 写的综述"
    return ""


def _resolve_citation(key, fallback=""):
    """服务端权威解析论文/法规 key -> 页级引用（优先内存题录，兜底本地法规实时元数据）。"""
    try:
        import retriever as R
        p = (R.M.get("papers") or {}).get(key)
        if p:
            return R._page_cite(p)
    except Exception:
        pass
    try:
        import statute_store as SS
        for meta in SS.load_metadata() or []:
            if (meta or {}).get("key") == key:
                title = str(meta.get("title") or "").strip()
                auth = str(meta.get("issuing_authority") or "").strip()
                ver = str(meta.get("statute_version_label") or meta.get("effective_date") or "").strip()
                extra = "，".join(x for x in (auth, ver) if x)
                if title:
                    return f"《{title}》" + (f"（{extra}）" if extra else "")
                break
    except Exception:
        pass
    return fallback or key


def _paper_keys():
    """取当前文献目录中的全部 key（含本地法规库实时元数据）；优先内存，冷态回退 papers.jsonl。纯读。"""
    keys = set()
    try:
        import retriever as R
        papers = R.M.get("papers") or {}
        if papers:
            keys.update(papers)
    except Exception:
        pass

    if not keys:
        try:
            if C.PAPERS_JSONL.exists():
                with C.PAPERS_JSONL.open("r", encoding="utf-8") as f:
                    for line in f:
                        try:
                            key = str((json.loads(line) or {}).get("key") or "").strip()
                        except Exception:
                            continue
                        if key:
                            keys.add(key)
        except Exception:
            pass

    # 同时并入本地法规库实时元数据：刚用 add_statute 入库的法规立即可挂进综述页来源，
    # 不必等异步轻量索引写完 papers.jsonl。
    try:
        import statute_store as SS
        for meta in SS.load_metadata() or []:
            key = str((meta or {}).get("key") or "").strip()
            if key:
                keys.add(key)
    except Exception:
        pass
    return keys


def _source_suggestions(key, known_keys):
    """给错一位的 Zotero key 提示最接近候选；不自动替换，避免把引用指错论文。"""
    return difflib.get_close_matches(key, sorted(known_keys), n=3, cutoff=0.55)


# ═══ EN-W4：来源相关性门槛——低相关命中不配进 provenance ═══════════════
# 真实案例：digest-92820857 的 sources 混入了测试文件和离题文献——检索召回的长尾命中
# 被原样落成「本页所依据的论文」，读者据此回溯就会扑空。落盘前按相对分过滤。
def _src_score_margin():
    """相对最高分的容差。用**相对差**而非绝对阈值，是因为两种 reranker 分数尺度天差地别：
    本地 bge-reranker 输出 0~10+ 的 logit（史称 wiki 降权“纸糊”教训——别拿 0.05 去挡 10 分），
    API（SiliconFlow）重排返回 0~1 的归一分。绝对阈值只能对一端有效，相对差两端通吃。
    数值经 getattr 从 config 取（config.py 归 Worker 4，不在里面加字段，这里给默认值）。"""
    try:
        import settings as S
        if S.is_api():
            return float(getattr(C, "WIKI_SRC_SCORE_MARGIN_API", 0.3))
    except Exception:
        pass
    return float(getattr(C, "WIKI_SRC_SCORE_MARGIN", 3.0))


def filter_provenance(hits, min_keep=2):
    """按「相对最高分」过滤：保留 score >= best - margin 的条目。
    - 只有带数值 score 的 dict 参与比较；不带 score 的条目（纯 key 字符串、老调用方）原样保留——
      无从判断相关性时宁可放行，也别把真来源滤掉。
    - **至少保留 min_keep(=2) 条**带分条目：全都很差时别把 provenance 清空——
      空 provenance 比弱 provenance 更糟（lint 会把它报成 no_sources，页也失去可回溯性）。"""
    hits = list(hits or [])
    scored = [(i, float(h.get("score"))) for i, h in enumerate(hits)
              if isinstance(h, dict) and isinstance(h.get("score"), (int, float))]
    if len(scored) <= min_keep:
        return hits
    best = max(sc for _, sc in scored)
    keep = {i for i, sc in scored if sc >= best - _src_score_margin()}
    if len(keep) < min_keep:               # 门槛卡得只剩 1 条时，放行分数最高的前 min_keep 条
        keep = {i for i, _ in sorted(scored, key=lambda t: -t[1])[:min_keep]}
    scored_idx = {i for i, _ in scored}
    return [h for i, h in enumerate(hits) if i not in scored_idx or i in keep]


def _norm_sources(sources):
    """规整 sources：去重 key，服务端权威解析页级引用（客户端 citation 作兜底）。
    EN-W4：先过相关性门槛——answer/digest 等页沉淀时，调用方若在 sources 里带了检索 score，
    低于「最高分 - margin」的离题命中在此被剔除，不落成 provenance。
    若对话检索命中了既有 wiki 页，则把该页展开为它的原始论文来源；frontmatter 仍只落论文 key。"""
    seen, pending = set(), []
    for s in filter_provenance(sources):
        if isinstance(s, str):
            s = {"key": s, "citation": ""}
        k = (s.get("key") or "").strip()
        if not k or k in seen:
            continue
        seen.add(k)
        pending.append((k, s.get("citation", "")))

    if not pending:
        return []
    known = _paper_keys()
    if not known:
        raise ValueError("文献目录尚未加载，无法校验来源 key；整页未写入，请稍后重试")
    expanded, source_pages_without_provenance, wiki_map = [], [], None
    for key, citation in pending:
        if key in known:
            expanded.append((key, citation))
            continue
        if wiki_map is None:
            wiki_map = index_map()
        wiki_page = wiki_map.get(key)
        if not wiki_page:
            expanded.append((key, citation))
            continue
        page_sources = wiki_page.get("sources") or []
        if not page_sources:
            source_pages_without_provenance.append(key)
            continue
        for source in page_sources:
            skey = str(source.get("key") if isinstance(source, dict) else source or "").strip()
            scite = source.get("citation", "") if isinstance(source, dict) else ""
            if skey:
                expanded.append((skey, scite))

    if source_pages_without_provenance:
        raise ValueError("作为来源的综合页没有论文 provenance：" + "、".join(source_pages_without_provenance) +
                         "。整页未写入，请先给这些综合页补来源")
    # wiki 展开后再去重，避免同一篇论文经多个综合页重复出现。
    pending, seen = [], set()
    for key, citation in expanded:
        if key not in seen:
            seen.add(key)
            pending.append((key, citation))
    invalid = [(k, _source_suggestions(k, known)) for k, _ in pending if k not in known]
    if invalid:
        details = []
        for key, suggestions in invalid:
            hint = f"（可能是 {'、'.join(suggestions)}）" if suggestions else ""
            details.append(key + hint)
        raise ValueError("来源 key 不存在：" + "；".join(details) + "。整页未写入，请先核对 key")

    return [{"key": k, "citation": _resolve_citation(k, citation)} for k, citation in pending]


def _persist_pending(page_id, kind, title, subject, body, norm_sources, generated_by, existing,
                     pending_links=None, external_sources=None):
    """把 Agent 对人工核验页的正文/来源更新写成待审稿，不触碰已发布页与检索行。"""
    if is_degraded(generated_by or ""):
        raise WikiWriteDenied("降级的证据清单不能作为人工核验页的待审修改，请先恢复正常综合能力")
    final_title = (title or existing.get("title") or _title_from(subject, body)).strip()
    body = _clean_body_for_persist(body, final_title, subject)
    if not body:
        raise ValueError("正文只有重复的标题/研究问题，拒绝写入空页面")
    pending = _read_pending(page_id, existing)
    pending_fm = (pending or {}).get("meta") or {}
    ext = _norm_external_sources(
        external_sources if external_sources is not None
        else (pending_fm.get("external_sources") or existing.get("external_sources")))
    meta = {
        "id": page_id, "kind": kind,
        "title": final_title,
        "subject": subject or existing.get("subject") or existing.get("title") or page_id,
        "sources": norm_sources,
        "generated_at": _now(), "generated_by": generated_by or "agent",
        "stale": bool(existing.get("stale")),
        "by_agent": True,
        "links": list(pending_links if pending_links is not None
                      else (pending_fm["links"]
                            if "links" in pending_fm and isinstance(pending_fm.get("links"), list)
                            else (existing.get("links") or []))),
        "theme": existing.get("theme", "") or "",
        "locked": bool(existing.get("locked")),
        "source_revs": _collect_source_revs(norm_sources, existing),
        "query": subject,
    }
    if ext or external_sources is not None or "external_sources" in pending_fm:
        meta["external_sources"] = ext
    path = pending_page_path(page_id, kind)
    _atomic_write(path, _render_md(meta, meta["subject"], body, norm_sources))
    meta.update({
        "pending_review": True,
        "verified_at": existing.get("verified_at") or "",
        "indexed": False,
        "degraded": False,
    })
    _snapshot(page_id, "agent提交待审修改", path=path)
    return meta


def _persist_page(page_id, kind, title, subject, body, norm_sources, generated_by="", by_agent=False,
                  human_edit=False, pending_links=None, verified_at="", history_message="",
                  external_sources=None, preserve_stale=True):
    """写盘 + 更新 index.json + 嵌入入表。answer/concept/topic 三种页共用。返回 page-meta。
    by_agent=True 标记“Agent 经 MCP 写回”；新页未经人工核验，已核验页则只生成待审稿。

    写权护栏：Agent 更新人工核验页时写入独立待审稿，已发布核验版和检索结果保持不变；
    人工创建但尚未标记核验的页面仍不允许 Agent 静默覆盖。"""
    with _INDEX_LOCK:
        existing = index_map().get(page_id)
        if existing and by_agent and not human_edit and existing.get("locked"):
            raise WikiWriteDenied(
                f"「{existing.get('title') or page_id}」已被用户冻结保护，禁止 Agent 修改（也不生成待审稿）。")
        if existing and by_agent and not human_edit and existing.get("verified_at"):
            return _persist_pending(page_id, kind, title, subject, body, norm_sources,
                                    generated_by, existing, pending_links=pending_links,
                                    external_sources=external_sources)
        if existing and by_agent and not human_edit and not existing.get("by_agent"):
            raise WikiWriteDenied(
                f"「{existing.get('title') or page_id}」是人工保存的未核验综合页，agent 不得覆盖。"
                f"请换一个标题，或先用 get_wiki_page({page_id}) 读它再决定。")
        final_title = (title or _title_from(subject, body)).strip()
        body = _clean_body_for_persist(body, final_title, subject)
        if not body:
            raise ValueError("正文只有重复的标题/研究问题，拒绝写入空页面")
        ext = _norm_external_sources(
            external_sources if external_sources is not None
            else (existing or {}).get("external_sources"))
        meta = {
            "id": page_id, "kind": kind,
            "title": final_title,
            "subject": subject, "sources": norm_sources,
            "generated_at": _now(), "generated_by": generated_by or "",
            # 人工只改正文时默认保留 stale 与来源身份；接受 Agent 待审更新(preserve_stale=False)或普通重生时清 stale。
            "stale": bool(existing.get("stale")) if (human_edit and preserve_stale and existing) else False,
            "by_agent": bool(by_agent),
            # 重生/覆盖时保留既有互链；人工接受待审稿时一次性发布待审互链。
            "links": list(pending_links if human_edit and pending_links is not None
                          else ((existing or {}).get("links") or [])),
            # 主题与冻结态是人的整理结果；重新生成正文不撤销。
            "theme": (existing or {}).get("theme", "") or "",
            "locked": bool((existing or {}).get("locked")),
            "source_revs": _collect_source_revs(norm_sources, existing),
            "query": subject,
        }
        if ext:
            meta["external_sources"] = ext
        if verified_at:
            meta["verified_at"] = verified_at
        # 写盘与 index 更新必须同在锁内，否则护栏检查与落盘之间存在 TOCTOU 窗口
        _atomic_write(page_path(page_id, kind), _render_md(meta, subject, body, norm_sources))
        _upsert_index(meta)          # RLock 可重入
    indexed, degraded = False, is_degraded(meta["generated_by"])
    if degraded:
        # 降级页只存盘、可在综述库阅读，但不进检索表（否则片段清单会冒充综合污染召回）
        print(f"[wiki] 降级页 {page_id}（{meta['generated_by']}）仅存盘、不入检索表",
              file=sys.stderr, flush=True)
    else:
        try:
            import retriever as R
            indexed = R.index_wiki_page(page_id, meta["title"], _plain_body(body, norm_sources), meta)
        except Exception as e:
            print(f"[wiki] 入表失败（仅存盘，重建索引后可检索）：{e}", file=sys.stderr, flush=True)
    meta["indexed"] = bool(indexed)
    meta["degraded"] = degraded
    meta["revision"] = _page_revision(page_id, kind)
    action = history_message or (
        "人修订并核验正文" if human_edit and verified_at
        else "人修订正文" if human_edit
        else f"{'agent' if by_agent else '人'}写入 {kind} 页")
    _snapshot(page_id, action)
    return meta


# ═══ 对外：保存一次问答为 answer 页（Phase 0 核心）═══════════════════
def save_answer(query, answer, sources=None, generated_by="", title="", by_agent=False):
    """把一次问答存成 answer 页 + 入表。sources: list of {key, citation}（或纯 key 字符串）。
    幂等：同一问题 → 同一 id → 覆盖旧页（含重生更新 generated_at）。
    by_agent=True：Agent 经 MCP save_synthesis 写回；新页立即保存为未核验页，
    同一页已有核验版时只生成不参与检索的待审稿。"""
    ensure_scaffold()
    query = (query or "").strip()
    answer = (answer or "").strip()
    if not answer:
        raise ValueError("空答案，拒绝沉淀")
    page_id = _answer_id(query or answer[:64])
    return _persist_page(page_id, "answer", title, query, answer,
                         _norm_sources(sources), generated_by, by_agent)


# ═══ 对外：研究助手写回 digest / outline 页（Phase B/C）═══════════════
def save_research_page(page_id, kind, title, subject, body, sources=None, generated_by="", by_agent=False,
                       external_sources=None):
    """把研究助手产出的资料汇编(digest)/大纲(outline)持久化成 wiki 页 + 入表可检索。
       sources: list of {key, citation} 或纯 key。复用 _persist_page（answer/concept 同一套）。"""
    ensure_scaffold()
    if not (body or "").strip():
        raise ValueError("空正文，拒绝写回")
    return _persist_page(page_id, kind, title, subject, body, _norm_sources(sources), generated_by, by_agent,
                         external_sources=external_sources)


# ═══ 对外：按需生成概念页 / 主题页（Phase 1）——检索证据 → LLM 综合 + LLM 命名 → 缓存 ═══
SYN_SYS = (
    "你是严谨的法学文献研究助手。请**只依据下面提供的文献片段**，就「{subject}」写一篇结构化中文综述。\n"
    "严格要求：\n"
    "1) 第一行只输出标题，格式必须为「标题：<一个准确、精炼的中文标题>」；\n"
    "2) 随后正文分点综述：核心问题、主要立场 / 学理谱系、主要争点；每个论断后用 [编号] 标注来源；\n"
    "3) 只依据给定片段，信息不足处如实说明，不臆造、不给无出处的论断。\n\n"
    "=== 文献片段 ===\n{ctx}"
)


def _slug(s):
    s = re.sub(r'[\\/:*?"<>|\s]+', "", (s or "").strip())
    return s[:30] or ("h" + hashlib.sha1((s or "x").encode("utf-8")).hexdigest()[:8])


def _load_ai_topics():
    f = C.CATEGORIES_DIR / "ai_topics.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"topics": []}


def _theme_state_path():
    """主题册放在 wiki 目录内，随综述库一起备份，不新增独立数据落点。"""
    return C.WIKI_DIR / "themes.json"


def _load_theme_state():
    path = _theme_state_path()
    if not path.exists():
        return {"themes": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        themes = data.get("themes", []) if isinstance(data, dict) else []
        return {"themes": [str(x).strip() for x in themes if str(x).strip()]}
    except Exception:
        return {"themes": []}


def _save_theme_state(themes):
    clean = list(dict.fromkeys(str(x).strip() for x in themes if str(x).strip()))
    _atomic_write(_theme_state_path(), json.dumps(
        {"themes": clean, "updated_at": _now()}, ensure_ascii=False, indent=1))


def _valid_theme_name(name):
    name = re.sub(r"\s+", " ", str(name or "").strip())
    if not name:
        raise ValueError("主题名称不能为空")
    if len(name) > 40:
        raise ValueError("主题名称最多 40 个字")
    if name in {"全部综述", "未分类"}:
        raise ValueError(f"「{name}」是系统分类，不能作为自定义主题")
    return name


def _topic_label(name):
    """把聚类器的「中文 · 近义词 · English」名称压成适合侧栏的短标签。"""
    parts = [x.strip() for x in re.split(r"[·|/、,，]+", str(name or "")) if x.strip()]
    chinese = [re.sub(r"修改$", "", x).strip() for x in parts if re.search(r"[\u4e00-\u9fff]", x)]
    chinese = [x for x in chinese if x]
    if chinese:
        # 优先信息量更高的较长中文词；Python 排序稳定，同长度沿用聚类器给出的顺序。
        return sorted(chinese, key=len, reverse=True)[0][:20]
    return (parts[0] if parts else "未分类")[:20]


def _auto_theme(meta, topics=None):
    """零 API 自动分类：以综述来源 key 和 AI 主题成员 key 的重合度判定。"""
    page_keys = {str(s.get("key") if isinstance(s, dict) else s) for s in (meta.get("sources") or [])}
    page_keys.discard("")
    if not page_keys:
        return {"name": "未分类", "source": "none", "topic_id": None, "overlap": 0}
    topics = topics if topics is not None else (_load_ai_topics().get("topics") or [])
    best = None
    for pos, topic in enumerate(topics):
        keys = {str(x) for x in (topic.get("keys") or []) if str(x)}
        overlap = len(page_keys & keys)
        if not overlap:
            continue
        score = (overlap, overlap / max(1, len(page_keys)), -pos)
        if best is None or score > best[0]:
            best = (score, topic, overlap)
    if not best:
        return {"name": "未分类", "source": "none", "topic_id": None, "overlap": 0}
    topic = best[1]
    return {"name": _topic_label(topic.get("name")), "source": "auto",
            "topic_id": topic.get("id"), "overlap": best[2]}


def _effective_theme(meta, topics=None):
    manual = str(meta.get("theme") or "").strip()
    if manual:
        return {"name": manual, "source": "manual", "topic_id": None, "overlap": 0}
    return _auto_theme(meta, topics)


def _gather_evidence(query, topk):
    """用现有检索（零改动）召回论据；剔除既有综合页，避免拿旧综合当证据造成漂移/复利。"""
    try:
        import retriever as R
        hits = R.search(query, topk, "blend") if R.STATE.get("ready") else []
    except Exception:
        hits = []
    hits = [h for h in hits if not h.get("is_wiki")]
    # EN-W4：ctx 与 srcs 必须用**同一份**过滤后的列表——LLM 按 ctx 的 [n] 写引用，
    # 页面「参考来源」再从 srcs 编号；两边名单不一致会出现「正文引了 [n]、来源里没有 n」，
    # 恰好毁掉 provenance 的可回溯性。离题长尾片段 LLM 少看几条无损失。
    hits = filter_provenance(hits)
    ctx = "\n\n".join(
        f"[{i+1}] {h.get('citation','')}\n{(h.get('context') or h.get('text') or '')[:1000]}"
        for i, h in enumerate(hits)) or "（暂无检索结果）"
    seen, srcs = set(), []
    for h in hits:
        k = h.get("key", "")
        if k and k not in seen:
            seen.add(k); srcs.append({"key": k, "citation": h.get("citation", "")})
    return ctx, srcs


def _parse_title(text, fallback):
    """从 LLM 输出解析「标题：xxx」首行 + 正文（用户拍板：概念/主题页标题由 LLM 命名）。"""
    lines = (text or "").strip().splitlines()
    title, start = fallback, 0
    for i, ln in enumerate(lines[:3]):
        m = re.match(r'^\s*(?:#+\s*)?\**\s*标题[:：]\s*(.+?)\**\s*$', ln)
        if m:
            title = m.group(1).strip().strip('《》""\' '); start = i + 1; break
    body = "\n".join(lines[start:]).strip()
    return (title[:40] or fallback), (body or (text or "").strip())


def _resolve_llm(llm):
    base, model = L.resolve(llm.get("provider", ""), llm.get("base_url", ""), llm.get("model", ""))
    key = llm.get("api_key", "")
    if not key:
        try:
            import settings as S
            key = (S.api_conf() or {}).get("key", "")
        except Exception:
            pass
    return base, model, key


def _synthesize(page_id, kind, subject, force, llm):
    """核心：命中缓存直接返回（0 LLM）；否则检索证据 → LLM 综合 + 命名 → 存盘入表。"""
    ensure_scaffold()
    if not force:
        cached = index_map().get(page_id)
        if cached:
            # wiki-cached-indexed-true：按实回填 indexed（该页是否真在检索表里），不再恒 True。
            m = dict(cached); m["cached"] = True; m["indexed"] = is_indexed(page_id)
            return m
    ctx, srcs = _gather_evidence(subject, llm.get("topk", 8))
    base, model, key = _resolve_llm(llm)
    messages = [{"role": "system", "content": SYN_SYS.format(subject=subject, ctx=ctx)},
                {"role": "user", "content": f"请就「{subject}」写这篇综述。"}]
    text = L.chat_once(messages, base, key, model)
    title, body = _parse_title(text, subject)
    meta = _persist_page(page_id, kind, title, subject, body, srcs, generated_by=model)
    meta["cached"] = False
    return meta


def synthesize_concept(concept, force=False, **llm):
    concept = (concept or "").strip()
    if not concept:
        raise ValueError("概念名为空")
    return _synthesize(f"concept-{_slug(concept)}", "concept", concept, force, llm)


def synthesize_topic(topic_id, force=False, **llm):
    ait = _load_ai_topics()
    t = next((x for x in ait.get("topics", []) if int(x.get("id", -1)) == int(topic_id)), None)
    if not t:
        raise ValueError(f"无此 AI 主题 id={topic_id}（请先建 AI 主题聚类）")
    subject = t.get("name") or f"主题{topic_id}"
    return _synthesize(f"topic-{topic_id}", "topic", subject, force, llm)


def regenerate(page_id, **llm):
    """重生某综合页（覆盖、更新 generated_at）。answer 页无原始检索种子，需回对话重问。"""
    meta = index_map().get(page_id)
    if not meta:
        raise ValueError(f"无此综合页 {page_id}")
    kind = meta.get("kind")
    if kind == "answer":
        raise ValueError("answer 页由对话生成，请在对话里重新提问后再保存")
    subject = meta.get("subject") or meta.get("query") or meta.get("title")
    return _synthesize(page_id, kind, subject, True, llm)


# ═══ 对外：列表 / 取单页 ═══════════════════════════════════════════
def list_pages():
    idx = load_index()
    topics = _load_ai_topics().get("topics") or []
    out = []
    for p in sorted(idx.get("pages", []), key=lambda x: x.get("generated_at", ""), reverse=True):
        theme = _effective_theme(p, topics)
        pending = has_pending_review(p["id"], p.get("kind", "answer"))
        out.append({"id": p["id"], "kind": p.get("kind", "answer"), "title": p.get("title", ""),
                    "generated_at": p.get("generated_at", ""), "generated_by": p.get("generated_by", ""),
                    "verified_at": p.get("verified_at") or "",   # W3：人工核验时间（无则空串）
                    "pending_review": pending,
                    "stale": bool(p.get("stale")), "by_agent": bool(p.get("by_agent")),
                    "locked": bool(p.get("locked")),
                    "revision": _page_revision(p["id"], p.get("kind", "answer")),
                    "degraded": is_degraded(p.get("generated_by", "")),
                    "degraded_reason": degraded_reason(p.get("generated_by", "")),
                    "theme": theme["name"], "theme_source": theme["source"],
                    "theme_overlap": theme["overlap"],
                    "n_sources": len(p.get("sources", []))})
    return out


def list_themes():
    """返回主题侧栏数据。自动主题来自现有本地聚类，手动主题即使为空也保留。"""
    pages = list_pages()
    custom = _load_theme_state()["themes"]
    counts, sources = {}, {}
    for p in pages:
        name = p.get("theme") or "未分类"
        counts[name] = counts.get(name, 0) + 1
        sources.setdefault(name, p.get("theme_source") or "none")
    order = list(custom)
    order += [x for x in counts if x not in order and x != "未分类"]
    if counts.get("未分类"):
        order.append("未分类")
    return {"themes": [{"name": name, "count": counts.get(name, 0),
                         "custom": name in custom,
                         "source": "manual" if name in custom else sources.get(name, "auto")}
                        for name in order],
            "total": len(pages)}


def create_theme(name):
    name = _valid_theme_name(name)
    with _INDEX_LOCK:
        state = _load_theme_state()
        if name not in state["themes"]:
            state["themes"].append(name)
            _save_theme_state(state["themes"])
    return {"name": name}


def _sync_theme_frontmatter(meta):
    path = page_path(meta["id"], meta.get("kind", "answer"))
    if not path.exists():
        return
    txt = path.read_text(encoding="utf-8")
    val = json.dumps(meta.get("theme", "") or "", ensure_ascii=False)
    end = txt.find("\n---", 3) if txt.startswith("---") else -1
    if end < 0:
        return
    head = txt[:end]
    if re.search(r"(?m)^theme:", head):
        head = re.sub(r"(?m)^theme:.*$", f"theme: {val}", head, count=1)
    else:
        head += f"\ntheme: {val}"
    new = head + txt[end:]
    if new != txt:
        _atomic_write(path, new)


def set_page_theme(page_id, name=""):
    """固定到自定义主题；传空串则恢复按来源自动归类。只改整理元数据，不改正文。"""
    name = re.sub(r"\s+", " ", str(name or "").strip())
    if name:
        name = _valid_theme_name(name)
    with _INDEX_LOCK:
        idx = load_index()
        meta = next((p for p in idx.get("pages", []) if p.get("id") == page_id), None)
        if not meta:
            raise ValueError(f"无此综合页 {page_id}")
        meta["theme"] = name
        if name:
            state = _load_theme_state()
            if name not in state["themes"]:
                state["themes"].append(name)
                _save_theme_state(state["themes"])
        _save_index(idx)
        _sync_theme_frontmatter(meta)
    try:
        import retriever as R
        if page_id in (R.M.get("wiki") or {}):
            R.M["wiki"][page_id]["theme"] = name
    except Exception:
        pass
    _snapshot(page_id, f"人整理主题：{name or '恢复自动分类'}")
    return {"id": page_id, "theme": _effective_theme(meta)}


def rename_theme(old_name, new_name):
    old_name, new_name = _valid_theme_name(old_name), _valid_theme_name(new_name)
    with _INDEX_LOCK:
        state = _load_theme_state()
        if old_name not in state["themes"]:
            raise ValueError("自动主题不能直接改名；请新建自定义主题后移动综述")
        if new_name != old_name and new_name in state["themes"]:
            raise ValueError("已有同名主题")
        state["themes"] = [new_name if x == old_name else x for x in state["themes"]]
        idx = load_index()
        changed = []
        for meta in idx.get("pages", []):
            if (meta.get("theme") or "") == old_name:
                meta["theme"] = new_name
                _sync_theme_frontmatter(meta)
                changed.append(meta["id"])
        _save_theme_state(state["themes"])
        _save_index(idx)
    return {"name": new_name, "moved": len(changed)}


def delete_theme(name):
    """删主题不删页：清掉人工归类，页面立即回到自动主题或「未分类」。"""
    name = _valid_theme_name(name)
    with _INDEX_LOCK:
        state = _load_theme_state()
        if name not in state["themes"]:
            raise ValueError("自动主题不能删除")
        state["themes"] = [x for x in state["themes"] if x != name]
        idx = load_index()
        changed = []
        for meta in idx.get("pages", []):
            if (meta.get("theme") or "") == name:
                meta["theme"] = ""
                _sync_theme_frontmatter(meta)
                changed.append(meta["id"])
        _save_theme_state(state["themes"])
        _save_index(idx)
    return {"deleted": name, "reset_pages": len(changed)}


def _editable_body(markdown, meta):
    """只取用户可编辑的正文，隐藏自动维护的 frontmatter、标题、研究问题、来源表与落款。"""
    body = re.sub(r"^---[\s\S]*?\n---\n?", "", (markdown or "").replace("\r\n", "\n")).strip()
    lines = body.splitlines()
    title = (meta or {}).get("title", "").strip()
    if lines and lines[0].strip() == f"# {title}":
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    if lines and re.match(r"^>\s*\*\*研究问题\*\*[：:]", lines[0].strip()):
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    body = "\n".join(lines).strip()
    return _strip_trailing_scaffold(body)


def _pending_age_days(path, pm):
    """计算待审修改已滞留的天数（优先解析 frontmatter generated_at，回退文件 mtime）。"""
    ts = None
    raw = str((pm or {}).get("generated_at") or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        if raw:
            try:
                ts = time.mktime(time.strptime(raw[:19], fmt))
                break
            except Exception:
                pass
    if ts is None and path is not None:
        try:
            ts = Path(path).stat().st_mtime
        except Exception:
            ts = None
    if ts is None:
        return 0.0
    return max(0.0, round((time.time() - ts) / 86400.0, 2))


def get_pending_review(page_id):
    """读取某页的 Agent 待审修改详情（正文/元数据/差异/滞留天数），供 MCP 与维护链路查看。"""
    meta = index_map().get(page_id)
    if not meta:
        return None
    pending = _read_pending(page_id, meta)
    if not pending:
        return None
    pm = pending["meta"]
    pending_sources = [{"key": k, "citation": _resolve_citation(k)}
                       for k in (pm.get("sources") or [])]
    return {
        "id": page_id,
        "kind": meta.get("kind", "answer"),
        "title": pm.get("title") or meta.get("title", ""),
        "has_pending": True,
        "pending_meta": dict(pm),
        "pending_body": _editable_body(pending["markdown"], pm),
        "pending_markdown": pending["markdown"],
        "pending_generated_at": pm.get("generated_at", ""),
        "pending_generated_by": pm.get("generated_by", ""),
        "pending_sources": pending_sources,
        "pending_links": list(pm.get("links") or []),
        "pending_diff": pending_review_diff(page_id),
        "age_days": _pending_age_days(pending["path"], pm),
    }


def get_page(page_id, include_pending=False):
    meta = index_map().get(page_id)
    if not meta:
        return None
    path = page_path(page_id, meta.get("kind", "answer"))
    md = path.read_text(encoding="utf-8") if path.exists() else ""
    src_cites = []
    for s in meta.get("sources", []):
        key = s.get("key") if isinstance(s, dict) else s
        cite = s.get("citation") if isinstance(s, dict) else ""
        src_cites.append({"key": key, "citation": cite or _resolve_citation(key)})
    theme = _effective_theme(meta)
    pending = _read_pending(page_id, meta)
    pending_meta = (pending or {}).get("meta") or {}
    out = {"id": page_id, "kind": meta.get("kind"), "title": meta.get("title", ""),
           "generated_at": meta.get("generated_at", ""), "generated_by": meta.get("generated_by", ""),
           "verified_at": meta.get("verified_at") or "",   # W3：人工核验时间（无则空串）
           "pending_review": bool(pending),
           "pending_generated_at": pending_meta.get("generated_at", "") if pending else "",
           "pending_generated_by": pending_meta.get("generated_by", "") if pending else "",
           "stale": bool(meta.get("stale")), "by_agent": bool(meta.get("by_agent")),
           "locked": bool(meta.get("locked")),
           "revision": _page_revision(page_id, meta.get("kind", "answer")),
           "degraded": is_degraded(meta.get("generated_by", "")),
           "degraded_reason": degraded_reason(meta.get("generated_by", "")),
           "links": meta.get("links", []), "sources": src_cites, "markdown": md,
           "theme": theme["name"], "theme_source": theme["source"]}
    if meta.get("external_sources"):
        out["external_sources"] = list(meta.get("external_sources") or [])
    if include_pending:
        if pending:
            out["pending_body"] = _editable_body(pending["markdown"], pending_meta)
            out["pending_markdown"] = pending["markdown"]
            out["pending_meta"] = dict(pending_meta)
            out["pending_diff"] = pending_review_diff(page_id)
            out["pending_age_days"] = _pending_age_days(pending["path"], pending_meta)
        else:
            out["pending_body"] = ""
            out["pending_markdown"] = ""
            out["pending_meta"] = None
            out["pending_diff"] = None
            out["pending_age_days"] = 0.0
    return out


read_page = get_page


def reindex_missing_pages():
    """存量回灌：把「非降级、但不在检索表」的综合页补嵌回检索表，兑现『重建索引后可检索』的承诺。
       触发场景：① light 模式下保存过的页；② full 模式嵌入曾失败（如 API 余额0→403）的页；
       ③ 全量重建表(overwrite)把已入表的 wiki 行一并冲掉后——它们在任何重建/重载路径里都不会被自动补回。
       只在 full 模式（检索表已载入）下有意义，由 retriever._load_wiki_index 在表载入后调用。返回回灌页数。"""
    try:
        import retriever as R
    except Exception:
        return 0
    if "tbl" not in R.M:
        return 0
    pages = list(index_map().items())
    present = R.existing_chunk_ids([f"{pid}::wiki" for pid, _ in pages])
    to_index = []
    for pid, meta in pages:
        if is_degraded(meta.get("generated_by", "")):
            continue                                   # 降级页按设计不入表
        if f"{pid}::wiki" in present:
            continue                                   # 已在表内
        try:
            pg = get_page(pid)
            if not pg:
                continue
            to_index.append((
                pid,
                meta.get("title", ""),
                _plain_body(pg.get("markdown", ""), meta.get("sources") or []),
                meta,
            ))
        except Exception as e:
            print(f"[wiki] 回灌综合页 {pid} 读取失败（跳过）：{e}", file=sys.stderr, flush=True)
    if not to_index:
        return 0
    if hasattr(R, "index_wiki_pages_batch"):
        try:
            n = int(R.index_wiki_pages_batch(to_index) or 0)
        except Exception as e:
            print(f"[wiki] 批量回灌综合页失败（跳过）：{e}", file=sys.stderr, flush=True)
            n = 0
    else:
        n = 0
        for pid, title, body, meta in to_index:
            try:
                if R.index_wiki_page(pid, title, body, meta):
                    n += 1
            except Exception as e:
                print(f"[wiki] 回灌综合页 {pid} 失败（跳过）：{e}", file=sys.stderr, flush=True)
    if n:
        print(f"[wiki] 回灌 {n} 个未入表的综合页到检索表", file=sys.stderr, flush=True)
    return n


# ═══ 对外：stale 写侧（此前只有消费端：检索降权 / UI 徽章 / config 惩罚值，
#     却没有任何代码把 stale 置 True——一台永不触发的死机关）═══════════════
def set_stale(page_id, stale=True, reason="", by_agent=False):
    """标记/清除某页「已过时」。三处同步：index.json + .md frontmatter + 检索期内存 M["wiki"]。
       不改内存的话，降权要等下次重启才生效。"""
    with _INDEX_LOCK:
        idx = load_index()
        meta = next((p for p in idx.get("pages", []) if p.get("id") == page_id), None)
        if not meta:
            raise ValueError(f"无此综合页 {page_id}")
        if by_agent and meta.get("locked"):
            raise WikiWriteDenied(f"「{meta.get('title') or page_id}」已被用户冻结保护，Agent 不得更改过时状态。")
        meta["stale"] = bool(stale)
        if reason:
            meta["stale_reason"] = reason
        elif "stale_reason" in meta:
            meta.pop("stale_reason")
        _save_index(idx)

        # 同步 .md 的 frontmatter（.md 是可重建的事实来源，不能与 index.json 说法不一）
        path = page_path(page_id, meta.get("kind", "answer"))
        if path.exists():
            try:
                txt = path.read_text(encoding="utf-8")
                new = re.sub(r"(?m)^stale: (?:true|false)$",
                             f"stale: {'true' if stale else 'false'}", txt, count=1)
                if new != txt:
                    _atomic_write(path, new)
            except Exception as e:
                print(f"[wiki] 同步 .md stale 失败 {page_id}：{e}", file=sys.stderr, flush=True)

    # 让检索期降权立刻生效（M["wiki"] 是 _wiki_penalty 的数据源）
    try:
        import retriever as R
        if page_id in (R.M.get("wiki") or {}):
            R.M["wiki"][page_id]["stale"] = bool(stale)
    except Exception:
        pass
    return {"id": page_id, "stale": bool(stale), "reason": reason,
            "title": meta.get("title", ""), "kind": meta.get("kind")}

def set_locked(page_id, locked=True):
    """人工冻结/解冻某综合页；冻结后禁止 Agent 修改正文、互链或标脏（仅 UI 人工可用）。"""
    flag = bool(locked)
    with _INDEX_LOCK:
        idx = load_index()
        meta = next((p for p in idx.get("pages", []) if p.get("id") == page_id), None)
        if not meta:
            raise ValueError(f"无此综合页 {page_id}")
        meta["locked"] = flag
        _save_index(idx)
        path = page_path(page_id, meta.get("kind", "answer"))
        if path.exists():
            try:
                txt = path.read_text(encoding="utf-8")
                end = txt.find("\n---", 3) if txt.startswith("---") else -1
                if end > 0:
                    head = txt[:end]
                    if re.search(r"(?m)^locked:", head):
                        head = re.sub(r"(?m)^locked:.*$", f"locked: {'true' if flag else 'false'}", head, count=1)
                    else:
                        head = head + f"\nlocked: {'true' if flag else 'false'}"
                    new = head + txt[end:]
                    if new != txt:
                        _atomic_write(path, new)
            except Exception as e:
                print(f"[wiki] 同步 .md locked 失败 {page_id}：{e}", file=sys.stderr, flush=True)
    try:
        import retriever as R
        if page_id in (R.M.get("wiki") or {}):
            R.M["wiki"][page_id]["locked"] = flag
    except Exception:
        pass
    _snapshot(page_id, "人冻结页面（禁止Agent修改）" if flag else "人解除页面冻结")
    return {
        "id": page_id,
        "locked": flag,
        "title": meta.get("title", ""),
        "kind": meta.get("kind"),
        "revision": _page_revision(page_id, meta.get("kind", "answer")),
    }


def editable_content(page_id):
    """返回只含正文的 Markdown；有待审稿时编辑待审正文，保存即发布为新的核验版。"""
    page = get_page(page_id)
    if not page:
        raise ValueError(f"无此综合页 {page_id}")
    pending = _read_pending(page_id)
    if pending:
        return _editable_body(pending["markdown"], pending["meta"])
    return _editable_body(page.get("markdown", ""), page)


def edit_page_by_human(page_id, content):
    """人工修订正文并自动视为已核验；有待审稿时以待审稿的来源/标题为基础发布。"""
    body = (content or "").strip()
    if not body:
        raise ValueError("正文不能为空")
    pending = _read_pending(page_id)
    if pending:
        return accept_pending_review(page_id, edited_body=body)
    with _INDEX_LOCK:
        existing = index_map().get(page_id)
        if not existing:
            raise ValueError(f"无此综合页 {page_id}")
        current = dict(existing)
    verified_at = _now()
    meta = _persist_page(
        page_id,
        current.get("kind", "answer"),
        current.get("title", ""),
        current.get("subject") or current.get("title") or page_id,
        body,
        list(current.get("sources") or []),
        current.get("generated_by", ""),
        by_agent=bool(current.get("by_agent")),
        human_edit=True,
        verified_at=verified_at,
        external_sources=current.get("external_sources"),
    )
    meta["verified_at"] = verified_at
    return meta


def pending_review_diff(page_id):
    """比较已发布核验版与 Agent 待审稿；差异完全本地、确定性生成，不调用模型。"""
    current = get_page(page_id)
    if not current:
        raise ValueError(f"无此综合页 {page_id}")
    pending = _read_pending(page_id)
    if not pending:
        raise ValueError("这一页没有待审修改")
    pm = pending["meta"]
    before_body = _editable_body(current.get("markdown", ""), current)
    after_body = _editable_body(pending["markdown"], pm)
    body_diff = "".join(difflib.unified_diff(
        before_body.splitlines(True), after_body.splitlines(True),
        fromfile="已核验版", tofile="Agent 待审版", n=3))
    old_sources = [s.get("key") if isinstance(s, dict) else s for s in current.get("sources", [])]
    new_sources = list(pm.get("sources") or [])
    old_links = list(current.get("links") or [])
    new_links = list(pm.get("links") or [])
    return {
        "id": page_id,
        "verified_at": current.get("verified_at") or "",
        "pending_generated_at": pm.get("generated_at", ""),
        "pending_generated_by": pm.get("generated_by", ""),
        "title_before": current.get("title", ""),
        "title_after": pm.get("title", ""),
        "body_diff": body_diff or "（正文没有文字差异）",
        "sources_added": [x for x in new_sources if x not in old_sources],
        "sources_removed": [x for x in old_sources if x not in new_sources],
        "links_added": [x for x in new_links if x not in old_links],
        "links_removed": [x for x in old_links if x not in new_links],
    }


def accept_pending_review(page_id, edited_body=None):
    """发布待审稿并由当前用户核验；待审正文可先由用户编辑。"""
    with _INDEX_LOCK:
        existing = index_map().get(page_id)
        if not existing:
            raise ValueError(f"无此综合页 {page_id}")
        pending = _read_pending(page_id, existing)
        if not pending:
            raise ValueError("这一页没有待审修改")
        pm = pending["meta"]
        body = (edited_body if edited_body is not None
                else _editable_body(pending["markdown"], pm)).strip()
        if not body:
            raise ValueError("待审正文为空，不能发布")
        norm_sources = _norm_sources(pm.get("sources") or [])
        links = list(pm["links"] if "links" in pm and isinstance(pm.get("links"), list)
                     else (existing.get("links") or []))
        ext_sources = (pm.get("external_sources") if "external_sources" in pm
                       else existing.get("external_sources"))
    try:
        pending["path"].unlink(missing_ok=True)
    except OSError as e:
        raise RuntimeError(f"无法开始发布待审稿：{e}") from e
    try:
        verified_at = _now()
        meta = _persist_page(
            page_id,
            existing.get("kind", "answer"),
            pm.get("title") or existing.get("title", ""),
            pm.get("subject") or existing.get("subject") or existing.get("title") or page_id,
            body,
            norm_sources,
            pm.get("generated_by", "agent"),
            by_agent=True,
            human_edit=True,
            pending_links=links,
            verified_at=verified_at,
            history_message=("人编辑并核验 Agent 待审修改"
                             if edited_body is not None else "人接受并核验 Agent 待审修改"),
            external_sources=ext_sources,
            preserve_stale=False,
        )
    except Exception:
        # 发布失败时把待审稿恢复，用户不会无声丢失尚未处理的 Agent 修改。
        _atomic_write(pending["path"], pending["markdown"])
        raise
    meta["verified_at"] = verified_at
    meta["pending_review"] = False
    return meta


def discard_pending_review(page_id):
    """放弃 Agent 待审稿；已发布核验版与检索行从未被改动。"""
    with _INDEX_LOCK:
        existing = index_map().get(page_id)
        if not existing:
            raise ValueError(f"无此综合页 {page_id}")
        pending = _read_pending(page_id, existing)
        if not pending:
            raise ValueError("这一页没有待审修改")
        pending["path"].unlink(missing_ok=True)
    _snapshot(page_id, "人放弃 Agent 待审修改")
    return {"id": page_id, "discarded": True, "verified_at": existing.get("verified_at") or ""}


def set_verified(page_id, verified=True, allow_pending=False):
    """人工切换核验状态，三处同步（index.json + .md frontmatter + 检索期内存）。

    核验仍只由 UI 中的人操作，不暴露为 MCP 工具；取消核验时移除 verified_at。
    """
    if not allow_pending and has_pending_review(page_id):
        raise ValueError("这一页有 Agent 待审修改，请先查看差异并接受或放弃修改")
    ts = _now() if verified else ""
    with _INDEX_LOCK:
        idx = load_index()
        meta = next((p for p in idx.get("pages", []) if p.get("id") == page_id), None)
        if not meta:
            raise ValueError(f"无此综合页 {page_id}")
        if verified:
            meta["verified_at"] = ts
        else:
            meta.pop("verified_at", None)
        _save_index(idx)

        # 同步 .md frontmatter（只动 frontmatter 区，避免误伤正文里的 --- 分隔线）
        path = page_path(page_id, meta.get("kind", "answer"))
        if path.exists():
            try:
                txt = path.read_text(encoding="utf-8")
                end = txt.find("\n---", 3) if txt.startswith("---") else -1
                if end >= 0:
                    head = txt[:end]
                    if not verified:
                        head = re.sub(r"(?m)^verified_at:.*\n?", "", head, count=1)
                        new = head.rstrip() + txt[end:]
                    elif re.search(r"(?m)^verified_at:", head):
                        head = re.sub(r"(?m)^verified_at:.*$", f"verified_at: {ts}", head, count=1)
                        new = head + txt[end:]
                    else:
                        new = head + f"\nverified_at: {ts}" + txt[end:]
                    if new != txt:
                        _atomic_write(path, new)
            except Exception as e:
                print(f"[wiki] 同步 .md verified_at 失败 {page_id}：{e}", file=sys.stderr, flush=True)

    # 同步检索期内存（供前端徽章/后续按核验态调权直接生效，无需重启）
    try:
        import retriever as R
        if page_id in (R.M.get("wiki") or {}):
            R.M["wiki"][page_id]["verified_at"] = ts
    except Exception:
        pass
    _snapshot(page_id, "人核验当前版本" if verified else "人撤销核验")
    return {"id": page_id, "verified": bool(verified), "verified_at": ts,
            "title": meta.get("title", ""), "kind": meta.get("kind")}


def set_links(page_id, links, mode="replace", by_agent=False):
    """写 links —— gist 的 cross-references。此前 links 恒为 []，wiki 是一堆孤岛而非图。

    mode: replace=整体替换 / add=并入 / remove=移除。
    只接受**已存在**的页 id（拒绝断链），自动去重、剔除自链。返回 {links, skipped}。
    by_agent=True 时，已核验页的互链变化只写入待审稿；其余情况直接更新并在历史标注身份。"""
    want = [str(x).strip() for x in (links or []) if str(x).strip()]
    with _INDEX_LOCK:
        idx = load_index()
        by_id = {p["id"]: p for p in idx.get("pages", [])}
        meta = by_id.get(page_id)
        if not meta:
            raise ValueError(f"无此综合页 {page_id}")
        if by_agent and meta.get("locked"):
            raise WikiWriteDenied(f"「{meta.get('title') or page_id}」已被用户冻结保护，Agent 不得修改互链。")

        pending = _read_pending(page_id, meta) if by_agent and meta.get("verified_at") else None
        base_meta = (pending or {}).get("meta") or meta
        cur = list(base_meta.get("links") or [])
        if mode == "remove":
            # 删除分支必须允许移除已不存在的断链 id（绝不先按 by_id 过滤掉断链！）。
            remove_set = set(want)
            skipped = [x for x in want if x not in cur]
            new = [x for x in cur if x not in remove_set]
        else:
            skipped = [x for x in want if x == page_id or x not in by_id]
            valid = [x for x in want if x != page_id and x in by_id]
            if mode == "add":
                new = cur + [x for x in valid if x not in cur]
            else:
                new = valid
        seen, out = set(), []
        for x in new:                      # 去重保序
            if x not in seen:
                seen.add(x); out.append(x)
        # 无实质变化直接 no-op：严禁为已核验页制造空/无变化待审稿，也不刷快照历史。
        if out == cur:
            res = {"id": page_id, "links": out, "skipped": skipped, "changed": False}
            if by_agent and meta.get("verified_at"):
                res["pending_review"] = bool(pending)
                res["verified_at"] = meta.get("verified_at") or ""
            return res
        if by_agent and meta.get("verified_at"):
            if pending:
                body = _editable_body(pending["markdown"], pending["meta"])
            else:
                current = get_page(page_id) or {}
                body = _editable_body(current.get("markdown", ""), current)
            staged = _persist_pending(
                page_id,
                meta.get("kind", "answer"),
                base_meta.get("title") or meta.get("title", ""),
                base_meta.get("subject") or meta.get("subject") or meta.get("title") or page_id,
                body,
                _norm_sources(base_meta.get("sources") or meta.get("sources") or []),
                base_meta.get("generated_by") or "agent",
                meta,
                pending_links=out,
                external_sources=base_meta.get("external_sources") or meta.get("external_sources"),
            )
            return {"id": page_id, "links": out, "skipped": skipped, "changed": True,
                    "pending_review": True, "verified_at": staged.get("verified_at", "")}
        meta["links"] = out
        _save_index(idx)

        # 同步 .md 的 frontmatter（.md 必须自足到能重建 index.json）
        path = page_path(page_id, meta.get("kind", "answer"))
        if path.exists():
            try:
                txt = path.read_text(encoding="utf-8")
                jl = "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in out) + "]"
                new_txt = re.sub(r"(?m)^links: .*$", f"links: {jl}", txt, count=1)
                if new_txt != txt:
                    _atomic_write(path, new_txt)
                pending_path = pending_page_path(page_id, meta.get("kind", "answer"))
                if pending_path.exists():
                    pending_txt = pending_path.read_text(encoding="utf-8")
                    pending_new = re.sub(r"(?m)^links: .*$", f"links: {jl}", pending_txt, count=1)
                    if pending_new != pending_txt:
                        _atomic_write(pending_path, pending_new)
            except Exception as e:
                print(f"[wiki] 同步 .md links 失败 {page_id}：{e}", file=sys.stderr, flush=True)

    try:                                   # 让 UI/检索期元数据即时反映
        import retriever as R
        if page_id in (R.M.get("wiki") or {}):
            R.M["wiki"][page_id]["links"] = out
    except Exception:
        pass
    # 时间线按动作前缀「agent」判 by_agent（wiki_vcs.log_events）——机器改动是最该被复核的，别标成人
    _snapshot(page_id, f"{'agent' if by_agent else '人'}调整互链({mode})")
    return {"id": page_id, "links": out, "skipped": skipped, "changed": True}


def update_page(page_id, kind=None, title=None, content=None, sources=None,
                mode="replace", links=None, generated_by="", by_agent=False,
                section=None, if_revision=None, request_id=None, external_sources=None):
    """建 / 覆盖 / 追加 / 按小节局部替换任意 kind 的 wiki 页。

    - 页不存在：按给定 kind 新建（kind 必填）。
    - 页已存在：mode=replace 覆盖正文；mode=append 追加；mode=replace_section 只替换指定小节标题下正文。
    - 已被用户冻结（locked）的页，Agent（by_agent=True）不可写入、互链或标脏。
    - if_revision 非空时做乐观并发校验；request_id 非空时支持重试幂等重放。
    """
    page_id = validate_page_id(page_id)
    ensure_scaffold()
    if mode not in ("replace", "append", "replace_section"):
        raise ValueError(f"未知 mode={mode}，可选 replace / append / replace_section")
    body = (content or "").strip()
    if not body:
        raise ValueError("空正文，拒绝写入")

    with _INDEX_LOCK:
        cached = _get_wiki_request(request_id)
        if cached is not None:
            cached["idempotent_replay"] = True
            return cached
        existing = index_map().get(page_id)
        if existing and by_agent and existing.get("locked"):
            raise WikiWriteDenied(
                f"「{existing.get('title') or page_id}」已被用户冻结保护，禁止 Agent 修改（也不生成待审稿）。")
        if if_revision is not None and str(if_revision).strip():
            want_rev = str(if_revision).strip()
            cur_rev = _page_revision(page_id, existing.get("kind", "answer")) if existing else ""
            if cur_rev != want_rev:
                raise WikiWriteDenied(
                    f"页面版本冲突（当前 revision={cur_rev or '空'}，传入 if_revision={want_rev}），"
                    "请先用 get_wiki_page 读取最新版后再修改。")
        base_meta = existing or {}
        if existing:
            kind = kind or existing.get("kind")
            pending = _read_pending(page_id, existing) if by_agent and existing.get("verified_at") else None
            base_meta = (pending or {}).get("meta") or existing
            if mode in ("append", "replace_section"):
                if pending:
                    old_body = _editable_body(pending["markdown"], pending["meta"])
                else:
                    old = get_page(page_id) or {}
                    old_body = _editable_body(old.get("markdown", ""), old)
                if mode == "append":
                    body = (old_body + "\n\n" + body).strip()
                else:
                    body = _replace_markdown_section(old_body, section, body)
            old_sources = list(base_meta.get("sources") or [])
            if mode in ("append", "replace_section"):
                merged = old_sources if sources is None else (old_sources + list(sources or []))
            elif sources is None:
                merged = old_sources
            else:
                merged = list(sources)
        else:
            if mode == "replace_section":
                raise ValueError("mode='replace_section' 只能用于已存在的综合页")
            if not kind:
                raise ValueError("新建页必须指定 kind：" + "/".join(KINDS))
            merged = list(sources or [])
        if kind not in KINDS:
            raise ValueError(f"未知 kind={kind}，可选：{'/'.join(KINDS)}")
        subject = base_meta.get("subject") or title or page_id

        meta = _persist_page(page_id, kind, title or base_meta.get("title", ""),
                             subject, body, _norm_sources(merged), generated_by, by_agent,
                             pending_links=links, external_sources=external_sources)
        if links is not None and not meta.get("pending_review"):
            try:
                meta["links"] = set_links(page_id, links, mode="replace", by_agent=by_agent)["links"]
            except Exception as e:
                print(f"[wiki] 写 links 失败 {page_id}：{e}", file=sys.stderr, flush=True)
        meta["revision"] = _page_revision(page_id, kind)
        _save_wiki_request(request_id, meta)
        return meta


def backlinks(key=None, page_id=None):
    """反查。by_source 表建好落盘却一直零消费者，这是它的第一个出口。
       - key=论文 key   → 哪些综合页引用了这篇论文（stale 传播 / lint 的地基）
       - page_id=页 id  → 该页引用了哪些论文(sources)，以及哪些页 links 指向它(inbound)
    """
    idx = load_index()
    pages = idx.get("pages", [])
    by_id = {p["id"]: p for p in pages}

    if key:
        ids = (idx.get("by_source") or {}).get(key, [])
        return {"key": key, "cited_by": [
            {"id": i, "title": by_id.get(i, {}).get("title", ""),
             "kind": by_id.get(i, {}).get("kind", ""),
             "stale": bool(by_id.get(i, {}).get("stale"))}
            for i in ids if i in by_id]}

    if page_id:
        p = by_id.get(page_id)
        if not p:
            raise ValueError(f"无此综合页 {page_id}")
        inbound = [{"id": q["id"], "title": q.get("title", "")}
                   for q in pages if page_id in (q.get("links") or [])]
        outbound = [{"id": i, "title": by_id.get(i, {}).get("title", "")}
                    for i in (p.get("links") or []) if i in by_id]
        return {"page_id": page_id, "title": p.get("title", ""),
                "sources": p.get("sources", []),
                "links_out": outbound, "links_in": inbound,
                "orphan": not inbound and not outbound}

    raise ValueError("需要 key 或 page_id 之一")


def graph():
    """给前端图视图的邻接数据：节点=wiki 页，边=links。孤儿页标出来。
       用户不装 Obsidian，所以这张图要长在应用自己的界面里。"""
    idx = load_index()
    pages = idx.get("pages", [])
    ids = {p["id"] for p in pages}
    edges, deg = [], {p["id"]: 0 for p in pages}
    for p in pages:
        for t in (p.get("links") or []):
            if t in ids:
                edges.append({"source": p["id"], "target": t})
                deg[p["id"]] += 1
                deg[t] += 1
    nodes = [{"id": p["id"], "title": p.get("title", ""), "kind": p.get("kind", "answer"),
              "stale": bool(p.get("stale")), "by_agent": bool(p.get("by_agent")),
              "degraded": is_degraded(p.get("generated_by", "")),
              "n_sources": len(p.get("sources") or []), "degree": deg[p["id"]],
              "orphan": deg[p["id"]] == 0}
             for p in pages]
    return {"nodes": nodes, "edges": edges,
            "n_orphan": sum(1 for n in nodes if n["orphan"])}


def _lookup_paper_for_probe(source_key):
    """按 key 查找文献/法规题录以构造 propose_updates 探针文本；优先内存，回退磁盘与法规库。"""
    try:
        import retriever as R
        paper = (R.M.get("papers") or {}).get(source_key)
        if paper:
            return paper
    except Exception:
        pass
    try:
        if C.PAPERS_JSONL.exists():
            with C.PAPERS_JSONL.open("r", encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(rec, dict) and rec.get("key") == source_key:
                        return rec
    except Exception:
        pass
    try:
        import statute_store as SS
        for meta in SS.load_metadata() or []:
            if (meta or {}).get("key") == source_key:
                return {
                    "key": source_key,
                    "title": meta.get("title", ""),
                    "keywords": meta.get("short_title", ""),
                    "abstract": " ".join(x for x in (
                        meta.get("issuing_authority", ""), meta.get("legal_level", "")) if x),
                }
    except Exception:
        pass
    return {}


def _propose_score_threshold(score_type):
    """按不同召回通道的分数尺度选用合理的相关度门槛，避免误判新建页或引入噪声。"""
    st = str(score_type or "").strip().lower()
    if st == "rerank_local":
        return float(getattr(C, "WIKI_PROPOSE_MIN_RERANK_LOCAL", 0.0))
    if st == "rerank_api":
        return float(getattr(C, "WIKI_PROPOSE_MIN_RERANK_API", 0.25))
    if st == "cosine":
        return float(getattr(C, "WIKI_PROPOSE_MIN_COSINE", 0.48))
    if st == "lexical":
        return float(getattr(C, "WIKI_PROPOSE_MIN_LEXICAL", 0.15))
    return float(getattr(C, "WIKI_PROPOSE_MIN_SCORE", 0.25))


def propose_updates(source_key, topk=8):
    """gist 的核心命题「a single source might touch 10-15 wiki pages」——变成一次可执行调用。

    给一篇论文 key，回答：**它影响了哪些 wiki 页、每页该怎么改**。两条线索：
      1) 直接引用：by_source 反查（这些页的结论可能被这篇补充或推翻）。
      2) 主题相关但未引用：专门调用 retriever.search_wiki_only 在综述库内部召回候选页
         （不受几十万条论文切块挤占、也不施加反综述降权），按分数阈值区分 update vs new_page；
         当 search_wiki_only 不可用/无向量时优雅回退旧路径。

    只**建议**，不动手。agent 拿到后逐页决定 update_wiki_page / mark_stale / set_wiki_links。
    """
    idx = load_index()
    pages = idx.get("pages", [])
    by_id = {p["id"]: p for p in pages}
    if not pages:
        return {"key": source_key, "n_affected": 0, "affected": [],
                "recommendation": "new_page", "search_channel": "none",
                "note": "综合层还没有任何页——这篇文献可以成为第一页的素材。"}

    cited_ids = set((idx.get("by_source") or {}).get(source_key, []))
    affected = []
    for pid in cited_ids:
        p = by_id.get(pid)
        if not p:
            continue
        affected.append({
            "id": pid, "title": p.get("title", ""), "kind": p.get("kind", ""),
            "theme": p.get("theme", "") or "",
            "relation": "cites_this_source",
            "stale": bool(p.get("stale")),
            "action": ("该页已引用这篇。若这篇是新增/刚更新的，核对页内结论是否仍成立："
                       "成立则无需动作；被推翻则 mark_stale 并 update_wiki_page 重写。"),
        })

    # 主题相关但未引用：优先走纯综述库通道 search_wiki_only，避免被论文切块挤占导致 95%+ 误判新建页
    related = []
    channel = "none"
    paper = _lookup_paper_for_probe(source_key)
    probe = " ".join(x for x in (
        paper.get("title", ""), paper.get("keywords", ""), (paper.get("abstract") or "")[:300]
    ) if x).strip()
    if probe:
        wiki_hits = None
        try:
            import retriever as R
            if hasattr(R, "search_wiki_only"):
                wiki_hits = R.search_wiki_only(probe, topk=max(1, int(topk or 8)))
                channel = "wiki_only"
        except Exception as e:
            print(f"[wiki] propose_updates search_wiki_only 失败，回退旧路径：{e}",
                  file=sys.stderr, flush=True)
            wiki_hits = None

        if wiki_hits is not None:
            for h in wiki_hits:
                pid = str(h.get("page_id") or h.get("key") or "").strip()
                if not pid or pid in cited_ids or pid not in by_id:
                    continue
                sc = h.get("score")
                stype = h.get("score_type", "")
                if isinstance(sc, (int, float)) and float(sc) < _propose_score_threshold(stype):
                    continue
                p = by_id[pid]
                related.append({
                    "id": pid,
                    "title": p.get("title", "") or h.get("title", ""),
                    "kind": p.get("kind", "") or h.get("kind", ""),
                    "theme": p.get("theme", "") or h.get("theme", "") or "",
                    "relation": "same_topic_not_cited",
                    "score": sc,
                    "score_type": stype,
                    "stale": bool(p.get("stale")),
                    "action": ("这页讲同一主题却没引用这篇。read_source 读完这篇后，"
                               "若它补充或挑战了页内论点，用 update_wiki_page(mode='append') 并入并加引注。"),
                })
        else:
            # 优雅回退旧路径（search_wiki_only 不可用时）
            try:
                import retriever as R
                if R.STATE.get("ready"):
                    channel = "fallback_search"
                    for h in R.search(probe, max(1, int(topk or 8)), "blend"):
                        if not h.get("is_wiki"):
                            continue
                        pid = h.get("key", "")
                        if pid in cited_ids or pid not in by_id:
                            continue
                        p = by_id[pid]
                        related.append({
                            "id": pid, "title": p.get("title", ""), "kind": p.get("kind", ""),
                            "theme": p.get("theme", "") or "",
                            "relation": "same_topic_not_cited",
                            "score": h.get("score"),
                            "stale": bool(p.get("stale")),
                            "action": ("这页讲同一主题却没引用这篇。read_source 读完这篇后，"
                                       "若它补充或挑战了页内论点，用 update_wiki_page(mode='append') 并入并加引注。"),
                        })
            except Exception as e:
                print(f"[wiki] propose_updates 检索相关页失败：{e}", file=sys.stderr, flush=True)

    affected += related
    recommendation = "update" if affected else "new_page"
    hint = []
    if not affected:
        hint.append("没有既有页与这篇直接相关。考虑为它新建 concept / entity 页，"
                    "并用 set_wiki_links 接进已有的图。")
    else:
        hint.append(f"这篇触及 {len(affected)} 个已有页（{len(cited_ids)} 个直接引用它，"
                    f"{len(related)} 个同题未引用）。逐页处理，别只改一页。")
    if len(affected) < 3:
        hint.append("gist 的经验是一篇源常触及 10-15 页。若你的 wiki 还很小，"
                    "这说明该补更多 entity / concept 页，而不是这篇不重要。")
    return {"key": source_key, "n_affected": len(affected), "affected": affected,
            "recommendation": recommendation, "search_channel": channel, "hints": hint}


def _extract_body_wiki_targets(body_txt):
    targets = set()
    for m in re.finditer(r"\[\[([^\[\]|\n]+?)(?:\|[^\[\]\n]*)?\]\]", body_txt or ""):
        t = m.group(1).strip()
        if t:
            targets.add(t)
    return targets


def lint(min_mentions=2):
    """gist 三大操作之一：wiki 健康体检。纯读（index.json + 各页 .md + 待审稿），不碰检索、不调 LLM、零副作用。

    查十类问题（含来源替换告警），并支持：
      - 感知已核验页的待审修改：待审稿已修复的条目打标 has_pending_review/fix_pending_review，
        单列 actionable_issues 避免维护死循环；
      - external_sources 外部官方出处不再触发阻断性 no_sources，改入信息提醒 external_only_sources；
      - 统计 unthemed_pages（theme 为空的页面 id）与 pending_reviews 滞留摘要（含 age_days）。"""
    idx = load_index()
    pages = idx.get("pages", [])
    by_id = {p["id"]: p for p in pages}

    # 预读所有待审稿，供待审摘要与“是否已在待审中修复”判定共用。
    pending_info = {}
    pending_inbound = {p["id"]: [] for p in pages}
    pending_reviews = []
    for p in pages:
        pid = p["id"]
        pend = _read_pending(pid, p)
        if not pend:
            continue
        pm = pend["meta"]
        p_body_raw = re.sub(r"^---[\s\S]*?\n---\n?", "", pend["markdown"])
        p_links = list(pm.get("links") or [])
        p_src_keys = {str(s.get("key") if isinstance(s, dict) else s or "").strip()
                      for s in (pm.get("sources") or [])}
        p_src_keys.discard("")
        p_ext = _norm_external_sources(pm.get("external_sources"))
        age_days = _pending_age_days(pend["path"], pm)
        pending_info[pid] = {
            "meta": pm,
            "markdown": pend["markdown"],
            "body_raw": p_body_raw,
            "body_editable": _editable_body(pend["markdown"], pm),
            "links": p_links,
            "source_keys": p_src_keys,
            "external_sources": p_ext,
            "body_targets": _extract_body_wiki_targets(p_body_raw),
            "source_revs": pm.get("source_revs") if isinstance(pm.get("source_revs"), dict) else {},
            "age_days": age_days,
        }
        for t in p_links:
            if t in pending_inbound and t != pid:
                pending_inbound[t].append(pid)
        pending_reviews.append({
            "id": pid,
            "title": p.get("title", ""),
            "kind": p.get("kind", ""),
            "verified_at": p.get("verified_at") or "",
            "pending_generated_at": pm.get("generated_at", ""),
            "pending_generated_by": pm.get("generated_by", ""),
            "age_days": age_days,
        })
    pending_reviews.sort(key=lambda x: (-x["age_days"], x["id"]))

    unthemed_pages = [p["id"] for p in pages if not str(p.get("theme") or "").strip()]

    # 读取各页正文与 frontmatter（复用一次读盘，同时服务 external_sources、正文断链、重复外壳与待审比对）
    page_files = {}
    for p in pages:
        pid = p["id"]
        path = page_path(pid, p.get("kind", "answer"))
        if not path.exists():
            continue
        try:
            txt = path.read_text(encoding="utf-8")
        except Exception:
            continue
        page_files[pid] = {
            "txt": txt,
            "fm": _parse_frontmatter(txt) or {},
            "body_raw": re.sub(r"^---[\s\S]*?\n---\n?", "", txt),
            "body_editable": _editable_body(txt, p),
        }

    def _annotate_pending(item, pid, fixed):
        p_meta = by_id.get(pid) or {}
        if p_meta.get("verified_at") and pid in pending_info:
            item["has_pending_review"] = True
            item["fix_pending_review"] = bool(fixed)
        return item

    inbound = {p["id"]: [] for p in pages}
    broken = []
    for p in pages:
        pid = p["id"]
        pend = pending_info.get(pid)
        for t in (p.get("links") or []):
            if t in inbound:
                inbound[t].append(pid)
            else:
                it = {"page_id": pid, "title": p.get("title", ""), "dangling": t}
                fixed = bool(pend and t not in pend["links"])
                broken.append(_annotate_pending(it, pid, fixed))

    orphan, stale_pages, no_src, degraded_pages, invalid_sources, source_replaced = [], [], [], [], [], []
    external_only_sources = []
    known_keys = _paper_keys()
    for p in pages:
        pid = p["id"]
        brief = {"id": pid, "title": p.get("title", ""), "kind": p.get("kind", "")}
        pend = pending_info.get(pid)
        pf = page_files.get(pid) or {}
        ext_sources = _norm_external_sources(
            p.get("external_sources") or (pf.get("fm") or {}).get("external_sources"))

        if not (p.get("links") or []) and not inbound[pid]:
            it = dict(brief)
            fixed_by_self = bool(pend and any(t in by_id and t != pid for t in pend["links"]))
            fixed_by_in = bool(pending_inbound.get(pid))
            if p.get("verified_at") and pid in pending_info:
                it["has_pending_review"] = True
                it["fix_pending_review"] = bool(fixed_by_self or fixed_by_in)
            elif fixed_by_in:
                it["has_pending_review"] = True
                it["fix_pending_review"] = True
            orphan.append(it)

        if p.get("stale"):
            it = dict(brief)
            fixed = bool(pend and (
                not pend["meta"].get("stale")
                or (pend["body_editable"] and pend["body_editable"] != pf.get("body_editable", ""))
            ))
            stale_pages.append(_annotate_pending(it, pid, fixed))

        if not (p.get("sources") or []):
            if ext_sources:
                external_only_sources.append({
                    **brief,
                    "n_external_sources": len(ext_sources),
                    "external_sources": ext_sources,
                })
            else:
                it = dict(brief)
                fixed = bool(pend and (pend["source_keys"] or pend["external_sources"]))
                no_src.append(_annotate_pending(it, pid, fixed))

        if is_degraded(p.get("generated_by", "")):
            it = {**brief, "reason": degraded_reason(p.get("generated_by", ""))}
            fixed = bool(pend and not is_degraded(pend["meta"].get("generated_by", "")))
            degraded_pages.append(_annotate_pending(it, pid, fixed))

        if known_keys:
            for source in (p.get("sources") or []):
                key = str(source.get("key") if isinstance(source, dict) else source or "").strip()
                if key and key not in known_keys:
                    it = {**brief, "key": key, "suggestions": _source_suggestions(key, known_keys)}
                    fixed = bool(pend and key not in pend["source_keys"])
                    invalid_sources.append(_annotate_pending(it, pid, fixed))

        saved_revs = p.get("source_revs") or {}
        if isinstance(saved_revs, dict):
            for skey, srev in saved_revs.items():
                cur_rev = _current_source_rev(skey)
                if srev and cur_rev and cur_rev != srev:
                    it = {**brief, "key": skey,
                          "saved_rev": srev[:8], "current_rev": cur_rev[:8],
                          "reason": f"来源 {skey} 的底层全文文件已变更"}
                    fixed = bool(pend and (
                        skey not in pend["source_keys"]
                        or pend["source_revs"].get(skey) == cur_rev
                    ))
                    source_replaced.append(_annotate_pending(it, pid, fixed))

    # 被多页标题提及、却无独立页的概念：用已有 concept 页的 slug 反查
    have = {p.get("subject") or p.get("title", "") for p in pages if p.get("kind") == "concept"}
    titles = [p.get("title", "") for p in pages]
    mentions = {}
    for p in pages:
        subj = (p.get("subject") or "").strip()
        if not subj or len(subj) < 2:
            continue
        n = sum(1 for t in titles if subj in t)
        if n >= min_mentions and subj not in have:
            mentions[subj] = n
    missing_concept = [{"concept": k, "mentioned_in": v}
                       for k, v in sorted(mentions.items(), key=lambda kv: -kv[1])][:10]

    # EN-W5：正文断链 + 重复外壳检查
    body_broken, duplicate_scaffold = [], []
    for p in pages:
        pid = p["id"]
        pf = page_files.get(pid)
        if not pf:
            continue
        pend = pending_info.get(pid)
        body_txt = pf["body_raw"]
        if _leading_scaffold_count(body_txt, p.get("title", ""), p.get("subject", "")) > 1:
            it = {"id": pid, "title": p.get("title", ""), "kind": p.get("kind", "")}
            fixed = bool(pend and _leading_scaffold_count(
                pend["body_raw"], pend["meta"].get("title", ""), pend["meta"].get("subject", "")) <= 1)
            duplicate_scaffold.append(_annotate_pending(it, pid, fixed))
        seen_t = set()
        for m in re.finditer(r"\[\[([^\[\]|\n]+?)(?:\|[^\[\]\n]*)?\]\]", body_txt):
            target = m.group(1).strip()
            if target and target not in by_id and target not in seen_t:
                seen_t.add(target)
                it = {"page_id": pid, "title": p.get("title", ""), "dangling": target}
                fixed = bool(pend and target not in pend["body_targets"])
                body_broken.append(_annotate_pending(it, pid, fixed))

    issues = {"orphan": orphan, "stale": stale_pages, "broken_link": broken,
              "body_broken_link": body_broken,
              "no_sources": no_src, "degraded": degraded_pages, "missing_concept": missing_concept,
              "invalid_source": invalid_sources, "duplicate_scaffold": duplicate_scaffold,
              "source_replaced": source_replaced}
    total = sum(len(v) for v in issues.values())
    pending_fixed = sum(
        1 for lst in issues.values() for it in lst
        if isinstance(it, dict) and it.get("fix_pending_review")
    )
    actionable = total - pending_fixed
    suggestions = _lint_suggestions(issues)
    if pending_fixed:
        suggestions.append(
            f"其中 {pending_fixed} 项问题已有 Agent 待审修改准备修复，待用户在综述库审阅接受即可，无需重复修改。"
        )
    if external_only_sources:
        suggestions.append(
            f"提示：{len(external_only_sources)} 个页仅引用外部官方出处（external_sources），未计入阻断性无来源错误。"
        )
    return {
        "n_pages": len(pages),
        "n_issues": total,
        "actionable_issues": actionable,
        "pending_fixed_issues": pending_fixed,
        "healthy": total == 0,
        "actionable_healthy": actionable == 0,
        "issues": issues,
        "external_only_sources": external_only_sources,
        "unthemed_pages": unthemed_pages,
        "pending_reviews": pending_reviews,
        "suggestions": suggestions,
    }


def _lint_suggestions(issues):
    s = []
    if issues["orphan"]:
        s.append(f"{len(issues['orphan'])} 个孤儿页：用 set_wiki_links 把它们接进知识图，"
                 f"或确认它们确实该独立存在。")
    if issues["stale"]:
        s.append(f"{len(issues['stale'])} 个页已标过时：读新文献后用 update_wiki_page 重写，"
                 f"再 mark_stale(stale=false) 清除标记。")
    if issues["broken_link"]:
        s.append(f"{len(issues['broken_link'])} 条断链指向已删除的页：用 set_wiki_links(mode='remove') 清掉。")
    if issues.get("body_broken_link"):
        s.append(f"{len(issues['body_broken_link'])} 处正文互链 [[…]] 指向不存在的页："
                 f"改成真实存在的页 id，或先把目标页建出来（update_wiki_page）。")
    if issues["no_sources"]:
        s.append(f"{len(issues['no_sources'])} 个页没有来源论文——先补来源或标为待核验；"
                 f"无来源只表示可追溯性不足，**不等于结论已过时**，不得据此 mark_stale。")
    if issues["degraded"]:
        s.append(f"{len(issues['degraded'])} 个降级页（未配 AI 模型时生成的片段清单）："
                 f"配好模型后重新生成。")
    if issues["missing_concept"]:
        names = "、".join(x["concept"] for x in issues["missing_concept"][:3])
        s.append(f"这些概念被反复提及却没有独立页：{names}…… 考虑各建一个 concept 页。")
    if issues.get("invalid_source"):
        s.append(f"{len(issues['invalid_source'])} 个来源 key 在文献目录中不存在："
                 f"按候选提示核对真实 key，再用 update_wiki_page 重写该页来源；不要凭猜测替换。")
    if issues.get("duplicate_scaffold"):
        s.append(f"{len(issues['duplicate_scaffold'])} 个页重复写了标题或研究问题："
                 f"用 update_wiki_page(mode='replace') 保留一份正文外壳后重写。")
    if issues.get("source_replaced"):
        s.append(f"{len(issues['source_replaced'])} 条引用的底层原文文件已更换（source_replaced）："
                 f"用 read_source 核对新版页码与表述后，视情况更新对应小节。")
    if not s:
        s.append("综合层健康：无孤儿页、无过时页、无断链、无缺失/无效来源、无重复标题或研究问题。")
    return s


# ═══ 对外：一键"不保存"——丢弃某页（§6.4 opt-out；仅人用，不给 agent）═══════
def delete_page(page_id):
    """删三处：data/wiki/**/<id>.md 文件 + index.json 条目（含重建 by_source）+ LanceDB wiki 行。
    幂等：缺哪处删哪处。返回 {deleted, md, table}。**只应由 UI/HTTP 触发，绝不暴露为 MCP 工具。**"""
    page_id = validate_page_id(page_id)
    with _INDEX_LOCK:            # 读 index → 删 md → 改 index 全程串行，避免与并发保存互相覆盖
        idx = load_index()
        meta = next((p for p in idx.get("pages", []) if p.get("id") == page_id), None)

        md_removed = False
        for k in KINDS:                              # 跨目录兜底删 md
            p = page_path(page_id, k)
            if p.exists():
                try:
                    p.unlink(); md_removed = True
                except Exception as e:
                    print(f"[wiki] 删 md 失败 {p}：{e}", file=sys.stderr, flush=True)
            pp = pending_page_path(page_id, k)
            if pp.exists():
                try:
                    pp.unlink(); md_removed = True
                except Exception as e:
                    print(f"[wiki] 删待审稿失败 {pp}：{e}", file=sys.stderr, flush=True)

        if meta:                                      # 删 index 条目并重建 by_source 反查
            pages = [p for p in idx.get("pages", []) if p.get("id") != page_id]
            idx["pages"] = pages
            idx["by_source"] = _build_by_source(pages)
            _save_index(idx)

    table_removed = False
    try:
        import retriever as R
        table_removed = R.delete_wiki_page(page_id)   # 删表行 + 内存 records/wiki（幂等）
    except Exception as e:
        print(f"[wiki] 删表行失败：{e}", file=sys.stderr, flush=True)

    if md_removed:
        try:                                    # 让删除也进版本历史，否则 git 工作区永远是脏的
            import wiki_vcs as V
            V.record_delete(page_id)
        except Exception as e:
            print(f"[wiki] 记录删除失败（不影响删除本身）：{e}", file=sys.stderr, flush=True)

    return {"deleted": bool(meta) or md_removed or table_removed,
            "md": md_removed, "table": table_removed}
