# -*- coding: utf-8 -*-
"""指引 ↔ 代码 一致性校验器（**DEV_ONLY：不进分发包**，见 build_bundle.DEV_ONLY）。

背景：本项目有三套「不会自动跟着代码走」的指引（用户指引 / agent 指引 / 开发者文档），
历史上已经漂过一次——`MCP接入说明.md` 写 28 个工具而代码里有 32 个。靠人肉纪律已被证明失败，
所以把**机器能判定的部分**全部断言掉，塞进 build_bundle 的开头，校验不过就中止打包。
设计见 docs/MAINTENANCE.md §2.3。

本脚本**纯只读**，不改任何文件。任一检查失败 → 退出码 1。文件缺失等情况记「跳过」，不算失败。

用法：  python check_guides.py
"""
import io, json, re, sys, contextlib
from pathlib import Path

SRC = Path(__file__).resolve().parent
sys.path.insert(0, str(SRC))

# Windows 控制台默认 cp936 编码不下 ✅/❌（U+2705 等），不 reconfigure 会直接 UnicodeEncodeError。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAILED = []


def ok(name, detail=""):
    print(f"✅ {name}" + (f" —— {detail}" if detail else ""))


def bad(name, detail):
    print(f"❌ {name} —— {detail}")
    FAILED.append(name)


def skip(name, why):
    print(f"⏭  跳过 {name} —— {why}")


# ── ① MCP 工具表是否过期（复用 gen_mcp_doc 的 --check，它是工具表的单一事实源）──────────
def check_tools_table():
    name = "① MCP 工具表与 mcp_server.TOOLS 一致"
    try:
        import gen_mcp_doc
    except Exception as e:
        return skip(name, f"import gen_mcp_doc 失败：{e}")
    buf, argv = io.StringIO(), sys.argv[:]
    sys.argv = ["gen_mcp_doc.py", "--check"]   # --check 模式只比对、不写文件
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = gen_mcp_doc.main()
    finally:
        sys.argv = argv
    msg = " ".join(buf.getvalue().split())
    ok(name, msg) if rc == 0 else bad(name, msg + "（跑 `python gen_mcp_doc.py` 修）")


# ── ② Resources / Prompts 表：gen_mcp_doc 只管 TOOLS，这两张表是手改的 ─────────────────
#    localkb://memory 当年就是这么漏掉的——所以这里做双向集合比对（漏了 / 多了都报）。
def _canon(u):
    """`localkb://page/{id}` 与文档里的 `localkb://page/<id>` 视为同一条。"""
    return re.sub(r"[{<][^}>]*[}>]", "*", u.strip())


def _doc_table_cells(txt, heading):
    """截出 `## <heading>…` 到下一个 `##` 之间的表格，返回每行第一列反引号里的内容。"""
    m = re.search(r"^##\s*" + heading + r".*?$(.*?)(?=^##\s|\Z)", txt, re.S | re.M)
    return None if not m else re.findall(r"^\|\s*`([^`]+)`", m.group(1), re.M)


def check_resources_prompts(doc_txt):
    import mcp_server as M
    # Resources：代码侧 = RESOURCES + RESOURCE_TEMPLATES（文档表里两者混在一张表）
    name = "② MCP接入说明.md 的 Resources 表与 RESOURCES/RESOURCE_TEMPLATES 一致"
    cells = _doc_table_cells(doc_txt, "Resources")
    code = {_canon(r["uri"]) for r in M.RESOURCES} | \
           {_canon(t["uriTemplate"]) for t in getattr(M, "RESOURCE_TEMPLATES", [])}
    if cells is None:
        skip(name, "文档里找不到 `## Resources` 段")
    else:
        doc = {_canon(c) for c in cells}
        miss, extra = sorted(code - doc), sorted(doc - code)
        if miss or extra:
            bad(name, f"文档 {len(cells)} 行 / 代码 {len(code)} 条；"
                      f"文档缺：{miss or '无'}；文档多余：{extra or '无'}（手改文档那张表）")
        else:
            ok(name, f"{len(code)} 条")

    # Prompts：文档单元格形如 `/ingest-source key=<论文key>`，取斜杠后的命令名
    name = "② MCP接入说明.md 的 Prompts 表与 PROMPTS 一致"
    cells = _doc_table_cells(doc_txt, "Prompts")
    if cells is None:
        return skip(name, "文档里找不到 `## Prompts` 段")
    doc = {c.strip().lstrip("/").split()[0] for c in cells if c.strip()}
    code = {p["name"] for p in M.PROMPTS}
    miss, extra = sorted(code - doc), sorted(doc - code)
    if miss or extra:
        bad(name, f"文档 {len(cells)} 行 / 代码 {len(code)} 条；文档缺：{miss or '无'}；文档多余：{extra or '无'}")
    else:
        ok(name, f"{len(code)} 条")


# ── ③ 内置工作流：_WF_* 常量数 == ensure_scaffold 落盘数 == _SKILLS_README 列表 == 首页卡片数 ──
_CN_NUM = {
    "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    "十一": 11, "十二": 12, "十三": 13, "十四": 14, "十五": 15,
    "十六": 16, "十七": 17, "十八": 18, "十九": 19, "二十": 20,
}


def check_workflows():
    name = "③ 内置工作流数量：_WF_* == ensure_scaffold == _SKILLS_README == index.html 第3章卡片"
    ws = SRC / "agent_ws.py"
    html_p = SRC / "web" / "index.html"
    if not ws.exists() or not html_p.exists():
        return skip(name, "agent_ws.py 或 web/index.html 不存在")
    src = ws.read_text(encoding="utf-8")
    consts = re.findall(r"^(_WF_[A-Z_]+)\s*=", src, re.M)                       # 常量定义
    files = re.findall(r'skills_dir\(\)\s*/\s*"([^"]+\.md)"\s*,\s*_WF_[A-Z_]+', src)  # 真正落盘的
    import agent_ws
    sec = re.search(r"^##\s*现有工作流(.*?)(?=^##\s|\Z)", agent_ws._SKILLS_README, re.S | re.M)
    listed = re.findall(r"`([^`]+\.md)`", sec.group(1)) if sec else []          # 说明.md 里列出的

    html = html_p.read_text(encoding="utf-8")
    m = re.search(r"<!--\s*第\s*3\s*章.*?-->(.*?)<!--\s*第\s*4\s*章", html, re.S)
    if not m:
        return skip(name, "index.html 里找不到「第 3 章 … 第 4 章」注释锚点")
    ch3 = m.group(1)
    cards = len(re.findall(r'class="ag-trio-i"', ch3))
    mn = re.search(r"([一二三四五六七八九十两\d]+)\s*条开箱即用的工作流", ch3)
    n_txt = (_CN_NUM.get(mn.group(1)) or int(mn.group(1))) if (mn and (mn.group(1) in _CN_NUM or mn.group(1).isdigit())) else None

    n = len(consts)
    errs = []
    if len(files) != n:
        errs.append(f"ensure_scaffold 只落盘 {len(files)} 个（常量 {n} 个）")
    if sorted(listed) != sorted(files):
        errs.append(f"_SKILLS_README 列的是 {listed}，实际落盘 {files}")
    if cards != n:
        errs.append(f"index.html 第3章有 {cards} 张工作流卡（应为 {n}）")
    if n_txt is not None and n_txt != n:
        errs.append(f"index.html 硬写着「{mn.group(1)}条开箱即用的工作流」（应为 {n}）")
    # 卡片标题应含文件名（去掉 .md）——防止「数量对了但改的不是同一条」
    for f in files:
        if f[:-3] not in ch3:
            errs.append(f"index.html 第3章没提到「{f[:-3]}」")
    required = ("## 触发条件", "## 开工前检查", "## 用户决策点", "## 完成标准", "## 最终报告")
    for const in consts:
        body = getattr(agent_ws, const, "")
        miss = [h for h in required if h not in body]
        if miss:
            errs.append(f"{const} 缺工作流强制章节：{miss}")
    maintenance = getattr(agent_ws, "_WF_WIKI", "")
    for phrase in ("全量审查", "简单事项直接处理", "maintenance_audit", "复核", "全面总结"):
        if phrase not in maintenance:
            errs.append(f"维护工作流缺关键闭环语义「{phrase}」")
    memory_contract = ("项目记忆闸门（最高优先级）", "开始任何任务前，必须先完整读取",
                       "凡写进其他私有记忆", "append_project_memory")
    for entry_name, body in (("_ROOT_AGENTS", agent_ws._ROOT_AGENTS),
                             ("_ROOT_CLAUDE", agent_ws._ROOT_CLAUDE)):
        for phrase in memory_contract:
            if phrase not in body:
                errs.append(f"{entry_name} 缺项目记忆强制语义「{phrase}」")
    try:
        import mcp_server
        # check_guides 承诺纯只读；instructions() 会 ensure_scaffold()，因此只核对静态强制头。
        mcp_instructions = mcp_server._INSTRUCTIONS_HEAD
        for phrase in ("开始任何任务前，必须先调用 read_project_memory",
                       "服务器会拒绝其他工具调用", "同一实质内容同步到项目记忆"):
            if phrase not in mcp_instructions:
                errs.append(f"MCP 初始化指令缺项目记忆强制语义「{phrase}」")
    except Exception as e:
        errs.append(f"无法核对 MCP 项目记忆闸门：{e}")
    for phrase in ("每次任务开始，PaperPiggy 都会要求 Agent 先完整读取项目记忆",
                   "未读时 PaperPiggy 会拒绝其他知识库工具"):
        if phrase not in html:
            errs.append(f"应用内指引缺项目记忆语义「{phrase}」")
    companion = agent_ws.workflow_companion_specs("论文初稿（少年司法版）.md")
    if len(companion) != 1:
        errs.append(f"少年司法初稿应登记 1 份自动附带材料，实际 {len(companion)} 份")
    else:
        ckey, cpath, ctext, _cmask, _cseed = companion[0]
        if ckey != agent_ws._JJ_DRAFT_COMPANION_KEY:
            errs.append("少年司法初稿的伴随材料键与单一事实源不一致")
        if cpath.parent != agent_ws.handbooks_dir():
            errs.append("伴随材料没有落在 技能/参考手册 子目录")
        if cpath.name in files or any(h in ctext for h in required):
            errs.append("伴随材料被误建成第七条顶层工作流")
    bad(name, "；".join(errs)) if errs else ok(name, f"{n} 条：{', '.join(files)}")


# ── ④ WIKI_MD_SEED 的 "schema vN" 必须等于 SCHEMA_VERSION ────────────────────────────
#    忘了 bump 会**静默**让老库永远收到过期规约（不报错、不告警）——本项目最阴的坑。
def check_wiki_schema():
    name = "④ WIKI_MD_SEED 里的 schema vN == wiki_store.SCHEMA_VERSION"
    try:
        import wiki_store as W
    except Exception as e:
        return skip(name, f"import wiki_store 失败：{e}")
    m = re.search(r"schema\s+(v\d+)", W.WIKI_MD_SEED)
    if not m:
        return bad(name, "WIKI_MD_SEED 标题里找不到 `schema vN` 字样")
    if m.group(1) != W.SCHEMA_VERSION:
        return bad(name, f"种子写 {m.group(1)}，SCHEMA_VERSION 是 {W.SCHEMA_VERSION} —— 忘了同步会让老库永远收不到新规约")
    h = W._norm_hash(W.WIKI_MD_SEED)
    if W._SCHEMA_HASHES.get(W.SCHEMA_VERSION) != h:
        return bad(name, f"schema {W.SCHEMA_VERSION} 已登记正文 hash 为 {W._SCHEMA_HASHES.get(W.SCHEMA_VERSION)}，"
                         f"当前 seed 是 {h}；修改规约正文必须 bump SCHEMA_VERSION")
    if h not in W._FACTORY_HASHES:
        return bad(name, f"当前 WIKI_MD_SEED hash {h} 未追加进 _FACTORY_HASHES；下版会误判成用户改过")
    ok(name, f"都是 {m.group(1)}，当前出厂 hash 已登记")


def check_template_factory_hashes():
    name = "④b Agent 出厂模板当前 hash 全部已登记（工作流、扩展工作流与脚本含精确指纹）"
    try:
        import agent_ws as A
    except Exception as e:
        return skip(name, f"import agent_ws 失败：{e}")
    missing = []
    missing_exact = []
    specs = A._template_specs()
    spec_keys = {k for k, *_ in specs}
    extra_exact_keys = {
        "rely/工具/kb.py",
        "rely/工具/draft_gate.py",
        "rely/参考格式/zotero-create-items-template.js",
    }
    expected_optional_keys = {f"rely/技能/{fn}" for fn in getattr(A, "OPTIONAL_WORKFLOW_FILES", ())}
    for req_key in sorted(expected_optional_keys | {"rely/工具/draft_gate.py", "rely/参考格式/zotero-create-items-template.js"}):
        if req_key not in spec_keys:
            missing_exact.append(f"{req_key}=未在 _template_specs() 登记")
    for key, _path, text, mask, _seed in specs:
        h = A._norm_hash(text, mask)
        if h not in A._FACTORY_HASHES.get(key, set()):
            missing.append(f"{key}={h}")
        need_exact = (
            (key.startswith("rely/技能/") and key != "rely/技能/说明.md")
            or key in extra_exact_keys
        )
        if need_exact:
            exact = A._exact_hash(text, mask)
            if exact not in A._WORKFLOW_FACTORY_EXACT_HASHES.get(key, set()):
                missing_exact.append(f"{key}={exact}")
    if missing or missing_exact:
        parts = []
        if missing:
            parts.append("normalized 缺失：" + "；".join(missing))
        if missing_exact:
            parts.append("工作流/脚本 exact 缺失：" + "；".join(missing_exact))
        return bad(name, "请运行 agent_ws.py --print-hashes 并追加对应指纹：" + "；".join(parts))
    ok(name, f"{len(specs)} 份模板全部已登记")


# ── ⑤ 版本号只能有一处字面量：config.APP_VERSION ──────────────────────────────────────
#    收敛的写法（只匹配「名字里带 version 的东西 = 'X.Y.Z'」），宁可漏报也不误报。
_VER = re.compile(r"""(?i)\b([A-Za-z_][\w.]*version\w*)\s*[:=]\s*["'](v?\d+\.\d+(?:\.\d+)?)["']""")
#    ⚠️ dist/ 必须排除：构建产物里有整个 CPython 标准库（argparse.py 的 __version__=1.1 之类），
#       不排除的话会形成死锁 —— 构建产生 dist/ → 这项检查变红 → build_bundle 的 verify_guides()
#       中止下一次打包。build/（py312 运行时）同理。
_SKIP_DIRS = {"__pycache__", "data", "logs", "0_Agent交付物", "0_Agent资料库", "spaces",
              "node_modules", ".git", "dist", "build", ".venv", "site-packages", "_archive"}


def check_single_version():
    name = "⑤ 版本字面量只出现在 config.py（APP_VERSION 是唯一事实源）"
    hits = []
    for p in SRC.rglob("*"):
        if p.suffix.lower() not in (".py", ".js", ".html") or not p.is_file():
            continue
        if p.name in ("config.py", "check_guides.py") or _SKIP_DIRS & set(x.name for x in p.parents):
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for var, ver in _VER.findall(line):
                hits.append(f"{p.relative_to(SRC).as_posix()}:{i} {var}={ver}")
    if hits:
        return bad(name, "别处也写死了版本号（应改读 config.APP_VERSION）：" + "；".join(hits[:8]))
    try:
        import config
        ok(name, f"config.APP_VERSION = {config.APP_VERSION}")
    except Exception:
        ok(name, "别处无版本字面量（config.APP_VERSION 未读到，另行确认）")


_DATA_PATH = re.compile(r'(?:^|[^_A-Za-z])(?:C\.)?DATA\s*/\s*"([^"/]+)"')


def check_backup_coverage():
    """⑥ 每一个 data/ 落点都必须在 backup.py 里被分类（备份 / 索引 / 永不 / 特殊）。

    为什么要有这条：备份清单一旦漏了某个文件，**用户是不会知道的** —— 备份看起来成功了，
    直到他恢复之后才发现某样东西没了。而漏掉的往往正是最贵的：
    第一版清单凭印象列，就漏了 grading_memo.json（689 条 LLM 期刊分级，花过真钱）、
    summaries/（SAC 检索摘要，花过 API 钱）、tier_overrides.json（用户一条条手改的档位）。
    所以：新增任何 `C.DATA / "xxx"`，都必须在 backup.py 的四个清单里选一个落座，否则构建失败。

    ⚠️ **盲区（有意为之，但要知道）**：本检查只扫 `C.DATA / "xxx"` 这一层，**不扫 home 级
    `C.DATA.parent / "xxx"`**（如 `0_Agent交付物`/`0_Agent资料库`，它们归 backup.CORE_IN_HOME）。
    将来谁在 home 级新增一个需备份的数据目录，这里**不会**报警——那一层的备份归类纯靠人。
    见 docs/MAINTENANCE.md §1.5「home 级落点」那一行。
    """
    name = "⑥ data/ 的每个落点都在 backup.py 里分了类（防备份静默漏数据）"
    try:
        import backup as BK
    except Exception as e:
        return skip(name, f"backup.py 导不进来：{e}")

    known = set(BK.CORE_IN_DATA) | set(BK.INDEX_IN_DATA) | set(BK.NEVER_IN_DATA) | set(BK.SPECIAL_IN_DATA)
    found = {}
    for p in sorted(SRC.glob("*.py")):
        if p.name in ("check_guides.py", "backup.py"):
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for m in _DATA_PATH.findall(line):
                found.setdefault(m, f"{p.name}:{i}")

    missing = {k: v for k, v in found.items() if k not in known}
    if missing:
        return bad(name, "这些 data/ 落点没在 backup.py 里分类，备份会静默漏掉它们（"
                         "去 backup.py 把它加进 CORE_IN_DATA / INDEX_IN_DATA / NEVER_IN_DATA "
                         "之一）：" + "；".join(f"{k}（{v}）" for k, v in sorted(missing.items())))
    ok(name, f"{len(found)} 个落点全部已分类"
             f"（备份 {len(BK.CORE_IN_DATA)} / 索引 {len(BK.INDEX_IN_DATA)} / "
             f"永不 {len(BK.NEVER_IN_DATA)} / 特殊 {len(BK.SPECIAL_IN_DATA)}）")


# ── ⑦ 浏览器原生对话框会显示本地服务地址、样式也不受应用控制，统一禁用 ─────────────────
_NATIVE_DIALOG = re.compile(
    r"(?<![\w$])(?:(?:window|globalThis|self)\s*\.\s*)?(confirm|alert)\s*\("
)


def _native_dialog_hits(txt):
    """返回原生 confirm/alert 调用的行号与函数名；uiConfirm/uiNotice 不会命中。"""
    return [(txt.count("\n", 0, m.start()) + 1, m.group(1)) for m in _NATIVE_DIALOG.finditer(txt)]


def check_native_browser_dialogs():
    name = "⑦ 前端不调用浏览器原生 confirm/alert"
    web = SRC / "web"
    if not web.exists():
        return skip(name, "web/ 不存在")
    hits = []
    for p in sorted(web.rglob("*.js")):
        for line, fn in _native_dialog_hits(p.read_text(encoding="utf-8", errors="ignore")):
            hits.append(f"{p.relative_to(SRC).as_posix()}:{line} {fn}()")
    if hits:
        return bad(name, "请改用 uiConfirm/uiNotice：" + "；".join(hits[:12]))
    ok(name)


# ── ⑧ 长期指引标题下不放版本公告；新功能说明必须进入对应章节 ─────────────────────────
def _top_pinned_guide_note_hits(html):
    hits = []
    for guide_id in ("home-guide", "ag-guide"):
        guide_start = html.find(f'id="{guide_id}"')
        body_start = html.find('<div class="ag-guide-body">', guide_start)
        first_chapter = html.find('<section class="ag-ch">', body_start)
        if guide_start < 0 or body_start < 0 or first_chapter < 0:
            hits.append(f"#{guide_id} 结构不完整")
            continue
        if 'class="ag-note"' in html[body_start:first_chapter]:
            hits.append(f"#{guide_id} 标题下、第一章前存在 ag-note")
    return hits


def check_no_top_pinned_guide_notes():
    name = "⑧ 两份长期指引标题下没有顶置公告"
    index = SRC / "web" / "index.html"
    if not index.exists():
        return skip(name, "web/index.html 不存在")
    html = index.read_text(encoding="utf-8", errors="ignore")
    hits = _top_pinned_guide_note_hits(html)
    if hits:
        return bad(name, "；".join(hits) + "。请把功能说明归入对应步骤/章节，版本变化写 CHANGELOG.md")
    ok(name)


def check_index_contract_audit():
    """实现文件可以变，但每次发版必须明确审计它是否改变索引产物契约。"""
    name = "⑨ 索引实现变化已登记到稳定产物契约（防升级误报/漏报）"
    try:
        import upgrade_health as UH
    except Exception as e:
        return skip(name, f"import upgrade_health 失败：{e}")
    pending = UH.unaudited_implementation_changes()
    if pending:
        detail = "；".join(
            f"{group}: 契约={item['contract']}，实现指纹={item['implementation_fingerprint']}"
            for group, item in pending.items())
        return bad(
            name,
            detail + "。请审计改动：产物语义不变则把新实现指纹及理由登记进 "
            "upgrade_health._AUDITED_IMPLEMENTATIONS；语义变化则先提升对应契约 id。")
    ok(name, f"{len(UH.CURRENT_INDEX_CONTRACTS)} 组契约均有当前实现审计记录")


def check_kb_memory_ssot():
    """十、直读桥 kb.py 的记忆读写与 agent_ws 单一事实源对齐（不含旧 200 行口径、支持 tools:<子域>）。"""
    name = "⑩ kb.py 记忆口径与 agent_ws 一致"
    kb_p = SRC / "kb.py"
    if not kb_p.exists():
        return skip(name, "kb.py 不存在")
    txt = kb_p.read_text(encoding="utf-8", errors="ignore")
    errs = []
    if "上限 200 行" in txt or "MEM_FILES" in txt:
        errs.append("仍含已废止的 200 行 / MEM_FILES 旧实现")
    if "tools:" not in txt or "MEMORY_CORE_MAX_CHARS" not in txt and "_memory_view_text" not in txt:
        errs.append("未复用 agent_ws/mcp_server 的 tools:<子域> 分区记忆口径")
    if errs:
        return bad(name, "；".join(errs))
    ok(name, "已复用 agent_ws 四区记忆与 3 万字口径")


_CATALOG_FORBIDDEN_PATH_TOKENS = (
    "d:\\localkb",
    "d:/localkb",
    "c:/users/",
    "c:\\users\\",
    "/users/",
    "/home/",
)


def _scan_catalog_json(data, filename, empty_levels, path_leaks):
    if isinstance(data, dict):
        if "level" in data and not str(data.get("level") or "").strip():
            empty_levels.append(f"{filename}:{data.get('name') or '未命名'}")
        for v in data.values():
            _scan_catalog_json(v, filename, empty_levels, path_leaks)
    elif isinstance(data, list):
        for item in data:
            _scan_catalog_json(item, filename, empty_levels, path_leaks)
    elif isinstance(data, str):
        low = data.lower()
        for tok in _CATALOG_FORBIDDEN_PATH_TOKENS:
            if tok in low:
                path_leaks.append(f"{filename} 含本地路径标记 {tok}")
                break


def check_catalogs_and_agents_sync():
    """十一、期刊目录无空 level/本机路径泄露，且根目录 AGENTS.md 与 CLAUDE.md 保持完全同步。"""
    name = "⑪ 期刊目录洁净（无空 level/本机路径）且 AGENTS.md 与 CLAUDE.md 同步"
    errs = []
    cat_dir = SRC / "journal_grading" / "catalogs"
    cat_count = 0
    if cat_dir.is_dir():
        empty_levels = []
        path_leaks = []
        for p in sorted(cat_dir.glob("*.json")):
            cat_count += 1
            raw = p.read_text(encoding="utf-8")
            low_raw = raw.lower()
            for tok in _CATALOG_FORBIDDEN_PATH_TOKENS:
                if tok in low_raw:
                    path_leaks.append(f"{p.name} 原文含 {tok}")
                    break
            try:
                parsed = json.loads(raw)
            except Exception as e:
                errs.append(f"{p.name} JSON 解析失败：{e}")
                continue
            _scan_catalog_json(parsed, p.name, empty_levels, path_leaks)
        if empty_levels:
            errs.append(f"存在 {len(empty_levels)} 条空 level 记录（例：{'、'.join(empty_levels[:5])}）")
        if path_leaks:
            errs.append("存在本机路径泄露：" + "；".join(dict.fromkeys(path_leaks[:6])))
    else:
        errs.append("找不到 journal_grading/catalogs 目录")

    repo_root = SRC.parent
    agents_p = repo_root / "AGENTS.md"
    claude_p = repo_root / "CLAUDE.md"
    sync_note = ""
    if agents_p.is_file() and claude_p.is_file():
        a_norm = agents_p.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
        c_norm = claude_p.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
        if a_norm != c_norm:
            errs.append("根目录 AGENTS.md 与 CLAUDE.md 内容不一致（请同步两份总纲）")
        else:
            sync_note = "，AGENTS.md == CLAUDE.md"
    elif agents_p.is_file() or claude_p.is_file():
        errs.append("根目录 AGENTS.md 与 CLAUDE.md 仅存在其中一份")

    if errs:
        return bad(name, "；".join(errs))
    ok(name, f"{cat_count} 份目录全部洁净{sync_note}")


def main():
    print("=== 指引 ↔ 代码 一致性校验（只读）===")
    doc = SRC / "MCP接入说明.md"
    check_tools_table()
    if doc.exists():
        check_resources_prompts(doc.read_text(encoding="utf-8"))
    else:
        skip("② Resources/Prompts 表", "MCP接入说明.md 不存在")
    check_workflows()
    check_wiki_schema()
    check_template_factory_hashes()
    check_single_version()
    check_backup_coverage()
    check_native_browser_dialogs()
    check_no_top_pinned_guide_notes()
    check_index_contract_audit()
    check_kb_memory_ssot()
    check_catalogs_and_agents_sync()
    print("-" * 60)
    if FAILED:
        print(f"❌ {len(FAILED)} 项不一致——改了功能忘了同步指引。逐条修完再打包。")
        return 1
    print("✅ 全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
