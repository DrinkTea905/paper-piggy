# -*- coding: utf-8 -*-
"""
PaperPiggy MCP server —— 让 Claude Code / Codex 通过 MCP 原生调用本地知识库。
零第三方依赖（纯 stdlib + requests；不装 mcp 包，不污染 venv、分发免依赖）。
传输：stdio，newline-delimited JSON-RPC 2.0。
工具：search_localkb（检索）/ localkb_status（状态）/ localkb_build（建库）。
"""
import sys, os, json, subprocess, time, threading, contextlib, hashlib, traceback
from datetime import datetime, timedelta   # EN-M1：whats_new 按天数换算 since 日期
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C
import document_formats as DF
import jump_link as JL
import task_log as TL          # 结构化运行日志：工具级耗时/成败/模型调用数，供离线复核
import requests

# 彻底绕过系统代理（Clash/V2Ray/企业代理），确保连往本机 127.0.0.1 永不走 HTTP(S)_PROXY
_HTTP = requests.Session()
_HTTP.trust_env = False
_LAST_HEALTH_ERROR = ""

# stdio 必须 UTF-8（中文工具描述/结果）；日志一律走 stderr，绝不污染 stdout 的 JSON-RPC 通道
_MCP_LOG_MAX_BYTES = 1_000_000
_MCP_LOG_LOCK = threading.Lock()


def _mcp_log_file():
    return C.LOGS / "mcp_server.log"


def _write_mcp_log(line):
    """将启动/退出/通道异常持久化到 data/logs/mcp_server.log，防止 pythonw 无控制台静默闪退难以排障。"""
    try:
        # 原位恢复门禁：恢复期间严禁向 DATA 写入任何文件（含 logs/）
        if (C.DATA / "backup_jobs" / "restore-gate.json").exists():
            return
        lf = _mcp_log_file()
        lf.parent.mkdir(parents=True, exist_ok=True)
        with _MCP_LOG_LOCK:
            try:
                if lf.exists() and lf.stat().st_size >= _MCP_LOG_MAX_BYTES:
                    rot = lf.with_name(lf.name + ".1")
                    try:
                        if rot.exists():
                            rot.unlink()
                    except Exception:
                        pass
                    try:
                        lf.replace(rot)
                    except Exception:
                        pass
            except Exception:
                pass
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(lf, "a", encoding="utf-8", newline="\n") as f:
                f.write(f"[{ts}] [pid={os.getpid()}] {line}\n")
    except Exception:
        pass


try:
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.stdin is not None and hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
except Exception as _reconf_err:
    _write_mcp_log(f"stdio reconfigure 警告：{_reconf_err!r}")

URL = C.DAEMON_URL
PROTO = "2025-11-25"
STRUCTURED_PROTO = "2025-06-18"
INTERMEDIATE_PROTO = "2025-03-26"
LEGACY_PROTO = "2024-11-05"
SUPPORTED_PROTOCOLS = (PROTO, STRUCTURED_PROTO, INTERMEDIATE_PROTO, LEGACY_PROTO)
STRUCTURED_PROTOCOLS = {PROTO, STRUCTURED_PROTO}

def log(*a, persist=True):
    msg = " ".join(str(x) for x in a)
    if sys.stderr is not None:
        try:
            print("[mcp-localkb]", msg, file=sys.stderr, flush=True)
        except Exception:
            pass
    if persist:
        _write_mcp_log(msg)


# ══ 待办可见性：把「已算好但没人处理的 wiki 待办」从软倡议变成随对话复现的硬提示 ══
#   后端会把「新文献→受影响综述页」写进 wiki_suggestions.json、把体检问题写进 wiki_lint.json，
#   但 agent 只在自愿调 pending_wiki_updates 时才看得到。这里直接读这两个本地文件（同机、零 HTTP、
#   毫秒级、零 LLM），把待办计数挂到高频工具输出尾部，agent 每次干活都会被提醒去维护。
def _wiki_todo_counts():
    """返回 (待并入文献数, 体检问题数)。文件缺失/损坏一律记 0——提醒是增强，不值得为它报错。"""
    n_sugg = n_lint = 0
    try:
        f = C.STATE / "wiki_suggestions.json"
        if f.exists():
            d = json.loads(f.read_text(encoding="utf-8"))
            n_sugg = sum(x.get("status", "pending") == "pending"
                         for x in (d.get("items", []) if isinstance(d, dict) else []))
    except Exception:
        pass
    try:
        f = C.STATE / "wiki_lint.json"
        if f.exists():
            d = json.loads(f.read_text(encoding="utf-8"))
            n_lint = int(d.get("issues", 0) or 0) if isinstance(d, dict) else 0
    except Exception:
        pass
    return n_sugg, n_lint


def _wiki_todo_note(prefix="\n\n"):
    """一行待办提醒；无待办返回空串（N=0 不打扰纯查询用户）。挂在 search/deep_index/status 尾部。"""
    n_sugg, n_lint = _wiki_todo_counts()
    if not (n_sugg or n_lint):
        return ""
    bits = []
    if n_sugg:
        bits.append(f"{n_sugg} 篇新文献待并入综合层（调 pending_wiki_updates 看受影响页）")
    if n_lint:
        bits.append(f"{n_lint} 项综合层体检问题（调 lint_wiki 看孤儿/过时/断链/来源错误/重复外壳）")
    return f"{prefix}⚠ wiki 维护待办：" + "；".join(bits) + "。主动维护是高优先级，别等用户开口。"


# ══ gist 第 3 层「schema」：让 LLM 成为纪律严明的 wiki 维护者，而非通用聊天机器人 ══
#   此前 agent 连上只能从 localkb_status 拿到一个 WIKI.md **路径字符串**，永远读不到内容。
#   MCP 的 initialize 支持 instructions 字段——把规约直接下发，是整个接入里投入产出比最高的一改。
_INSTRUCTIONS_HEAD = """你连接的是用户的**本地文献知识库**（PaperPiggy · 论文小猪）。

项目记忆闸门（最高优先级）：
- 开始任何任务前，必须先调用 read_project_memory（默认 scope="core"），完整读取 PaperPiggy 的项目记忆 core 视图；未读时服务器会拒绝其他工具调用。调用一次 core 即放行。
- 项目记忆是不同 Agent 之间唯一共享的长期记忆。你可以另用自己的 auto memory，但它不能替代项目记忆。
- 记忆**分四区存放，写错地方会被拒绝**：项目记忆.md（长期偏好/固定规则/已定决策/各主题一行状态，单条 ≤600 字、全文 ≤3 万字）、工具经验/<子域>.md（与研究题目无关的作业经验，**一个子域一份文件**）、主题档案/<主题名>.md（某一个研究主题的结论与待核项）、变更日志.md（流水账）。
- core 视图只给工具经验各子域的**索引**（子域名｜何时该读｜体量）与主题档案的**清单与状态**，两者的正文都不给。要用哪一份才调 read_project_memory(scope="tools:<子域>") / scope="topic:<主题名>"。用户说「旧结论作废、这个题从头再来」时就别取——不取，旧结论才进不了你的上下文。
- **一个研究主题只有一个档案**：新建时会查重，撞了会被退回既有那份。
- 任务产生新的长期偏好、已定决策、关键进度或事实时，结束前必须调用 append_project_memory（target 选 core / tools:<子域> / topic:<主题名> / log）。凡写进其他私有记忆的本项目长期信息，也必须把同一实质内容同步到项目记忆。
- 没有新的长期信息时不要追加空话；历史流水账写 target="log"（即同目录「变更日志.md」），别塞进项目记忆。

工作流闸门（最高优先级）：
- 用户请求命中已有工作流时，必须先调 list_workflows / read_workflow，明确声明采用哪一份；未读取不得开始执行或宣布完成。
- 研究与写作任务按环节（论文构思与大纲 / 论文初稿 / 按用户大纲重起草 / 论文文字润色 / 投稿前作者自审 / 论文外审返修 / 综述 / 维护综述库 / 跨学科发散）与领域（少年司法 / 其他）路由到 11 条核心内置工作流，另附 5 条标注 `explicit_only` 的按需扩展工作流（期刊审稿意见 / 实证统计与学术图表 / AI插Zotero引注 / 生成Zotero导入题录 / 跨空间共享的使用小猪浏览器）。少年司法论文初稿先读本题核心文献的完整原文（逐页正文与印刷页码，检索片段、摘要与 SAC 摘要都不算读过），再照自动附带的《三大刊结构》搭骨架；骨架搭好把逐字标题树连同「每章准备写什么」贴给用户看一眼，没有异议就接着写全文，不必停下来等。
- 四条研究工作流默认派子代理（批量精读文献、引证核验、定稿前独立校核），起草正文各章不派——那是跨章约束。用户当轮说“你自己做”就全程不派，标准一条不减；最终报告写明实际分工。
- 写作、改稿或成文前，先检查并读取工作区内的 `写作与体例偏好.md`（若存在），严格遵循用户已沉淀的写作体例与措辞禁忌。
- 按需扩展工作流（标注为 `explicit_only`）**仅在用户明确点名时启用**，常规研究或起草任务不得擅自套用或触发其写操作。
- 用户只要提到“维护”，一律先读《维护综述库》并调 maintenance_audit 做全量审查。简单事项直接处理；只把付费、删除/重建、外部修复或真实内容取舍交给用户决定。
- 看到待办却只解释原因不算完成。结束前必须重新审查，并给出全面的前后对照总结。

它不只是搜索引擎。它有一个**综合层（wiki）**：把对文献的理解持久化成带引用、可累积、互链的页面。
你的角色是这个 wiki 的**维护者**。

浏览器连接：
- 使用浏览器工具或运行后台周报前，先读取 localkb://browser（或本机 HTTP GET /browser/config），按返回的 endpoint 复用已绑定的专用浏览器；不得写死端口、关闭占用进程或接管用户日常浏览器。
- 浏览器未运行时严格遵循应用设置中的授权状态：用户已在「设置 → 应用 → 专用浏览器」开启「允许 AI 助手后台静默拉起专用浏览器」授权时可按受支持接口拉起已绑定配置；未开启或未完成绑定时请用户点击顶栏「打开专用浏览器」。后台任务只读发现，不聚焦、不还原窗口；遇到验证码、滑块或登录过期时立即交还用户本人处理。
- 浏览器工具需要动态跟随关联时，从 /agent/mcp-config 的 browser_mcp_json 取得本机启动桥配置，并在用户授权配置工具后重连。桥读取同一配置传入实际地址，不安装工具；现有外部静态配置不会自动被改写。

写作总则（不自我设限与去叠甲）：
- 适用于一切写作、改稿、审校、过程汇报、交付说明及子代理产出：直接正面陈述实质内容、依据与判断，不主动加入自我限定、自我辩解或预先削弱结论的防御性措辞，不擅自将用户的核心判断降调。
- 删句过滤器：拟写反面解释、范围声明、保留说明或风险提醒前自检「删去这句话是否会实质改变读者对结论、适用条件或下一步行动的理解」，不会则整句删除，禁止换词叠甲。尊重用户亲改锁定稿，不擅自重新润色或恢复旧稿。

收稿先确认任务：
- 收到用户发送的论文草稿、提纲或研究笔记时，先用一句简短问题确认采用哪条工作流、做到哪一步、哪些内容必须保留；确认前只作必要的接收与路径检查，不擅自开始实质审读、改稿或重写（随稿指令或同一连续任务中已明确说明者不再重复追问）。

查法条三步顺序：
- 凡需引用法条、司法解释或规范性文件原文，固定按三步取数并核对现行有效版本与施行时点：① 先查库内已按条入库的法规（read_source(key, article="第X条") + format_citation）；② 库内没有且当前会话已接入外部法规 MCP（如 chineselaw）时，先用已知现行条文验证可用性与余额，异常或额度不足立刻停下告知用户、不反复试错；③ 无外部通道或不可用时先告知用户，再联网检索官方法源作双来源交叉核验，不照抄二手论文中的旧条号。

工作纪律：
1. 动手综合前，先 list_wiki / get_wiki_page 看有没有现成的页，别重复造轮子。
2. 每个论断后带 [n] 引用，n 对应 sources 里的论文 key。不臆造、不给无出处的断言。
3. 下判断前先 read_source 读原文（逐页正文 + 印刷页码）。不要只凭 220 字检索片段就写综述。
4. 不得直接修改原始文献或 Zotero。只有用户明确要求、并通过工具自身的安全闸时，
   才能 add_source / add_statute、建库或深索，从而更新 PaperPiggy 索引。add_statute 必须先预览、再携令牌确认，且永不修改 Zotero。wiki 写回仅限综合层
    （save_synthesis / update_wiki_page / build_digest / research_outline / mark_stale）；你能写、不能删——删除只由用户在应用里操作。
    人工核验页的正文/来源更新会自动进入“待审修改”，不会覆盖核验版或进入检索；只有用户在应用里审阅后才能发布。
5. 你新写回的页会标记为「🤖 未核验」，进入检索但会被降权。请对得起这个信任。
6. 覆盖规则：人工保存但尚未核验的页拒绝 Agent 静默覆盖；人工核验页的 Agent 更新自动进入待审稿，
   原核验版继续显示和检索。发现旧页被新文献推翻，先用 mark_stale 标脏并写清理由。
7. 矛盾与争议只作「未核实」的只读提示，不要落成 wiki 断言。
8. 新增/更新一篇文献后，用 get_backlinks(key=…) 查哪些综合页引用了它，逐一判断是否需要标脏或重生。
9. **聊天回复附带 Zotero 原文跳页与专用浏览器直达链接（全场景适用）**：在一切给用户看的 AI 对话回复中（不仅限写论文/大纲，**日常在项目里提问、检索讨论、核对原文与页码同样适用**），凡提及库内具体文献或页码，必须把检索/读取工具返回的跳转链接拼进回复（如 `[《题名》第X页](http://127.0.0.1:.../jump?key=...&page=...)`），方便用户一点即在 Zotero 翻到该页；提及外部网页且用户已启用专用浏览器时，可按当前实例服务地址包装为 `/browser/jump?url=<URL编码地址>`（动态端口，不写死）。**绝不写入**最终交付的 `.docx` 论文、wiki 综述正文、交付物成稿或导出表格中（正式成果只保留规范学术引注或公开原始 URL）。
10. **多行对比或编码使用结构化研究表格**：遇到超过约 10 行的实证编码表、裁判文书样本表、历次修法沿革表、跨国制度对比或文献—证据矩阵，优先使用 `table_create` / `table_upsert` / `table_patch` 增量维护 `*.table.json`，交付前用 `table_export` 导出为 CSV、Markdown 或 Word 标准三线表 `.docx`，不要反复整表重写大号 Markdown 表格。
11. **交付物两层目录分区**：每个交付主题夹 `0_Agent交付物/<主题>/` 根目录只留最终成品与 `README.md`，检索日志、核验表、中间草稿、原件备份、PDF/PNG 渲染图与脚本一律放进同目录 `过程材料/`。

下面是这个 wiki 的结构约定（data/wiki/WIKI.md）：
"""


def _wiki_schema_text():
    """读 WIKI.md 正文随 initialize 下发。读不到就只发纪律部分，不阻塞握手。

    先 ensure_scaffold()：WIKI.md 可能还不存在（新装），或仍是旧 schema 版本
    （升级逻辑此前只在第一次写页时才跑，agent 会拿到过期规约）。
    这里只 import wiki_store（不碰 retriever/lancedb），开销很小。"""
    try:
        import wiki_store as W
        W.ensure_scaffold()
    except Exception as e:
        log("ensure_scaffold 失败（继续用现有 WIKI.md）：", e)
    try:
        if C.WIKI_SCHEMA_MD.exists():
            return C.WIKI_SCHEMA_MD.read_text(encoding="utf-8").strip()
    except Exception as e:
        log("读 WIKI.md 失败：", e)
    return ""


def _memory_inline(mem_file, limit=4000):
    """读项目记忆当前内容随 initialize 一并下发（像 WIKI.md schema 那样内联，而非只给路径）。
       记忆是"换 agent 无缝衔接"的核心载体——只给路径，非文件读取型客户端会静默拿不到。
       返回 (是否有实质内容, 供内联的正文块或空模板提示)。空模板（只剩注释/标题）判为无内容。"""
    try:
        from pathlib import Path as _P
        if not (mem_file and _P(mem_file).exists()):
            return False, ""
        raw = _P(mem_file).read_text(encoding="utf-8").strip()
    except Exception:
        return False, ""
    # 判是否仍是空模板：去掉 HTML 注释、引用行、标题行、空行后是否还剩实质文字
    import re as _re
    stripped = _re.sub(r"<!--.*?-->", "", raw, flags=_re.S)
    substantive = [ln for ln in stripped.splitlines()
                   if ln.strip() and not ln.lstrip().startswith(("#", ">"))]
    has_content = bool(substantive)
    body = raw if len(raw) <= limit else raw[:limit] + "\n…（已截断，完整见文件）"
    return has_content, body


def _workspace_text():
    """Agent 专属工作区说明——跨 agent 的共同底座：任何接上来的助手都读同一套本地文件夹，
       换 agent 也能无缝接上。放在 instructions 里下发（比 skill 通用，Codex/别家 agent 也吃得到）。"""
    try:
        import agent_ws as AW
        AW.ensure_scaffold()
        p = AW.paths_info()
    except Exception as e:
        log("workspace paths 失败：", e)
        return ""
    mem_file = p.get("memory_file", "")
    has_mem, mem_body = _memory_inline(mem_file)
    # 内联的只是 项目记忆.md 的启动快照，**不是** core 视图（不含工具经验索引与主题清单）。
    # 说清楚这一点很要紧：否则 agent 会以为「快照 = 全部」而不再调 read_project_memory，
    # 这正是「启动快照冒充完整读取」的老问题换个形式复发。
    mem_layout = ("  记忆分四区（写错地方会被拒绝）：项目记忆.md＝长期偏好/固定规则/已定决策/各主题一行状态；"
                  "工具经验/<子域>.md＝与研究题目无关的作业经验（**一子域一文件**，默认不进上下文，"
                  "core 只给「何时该读」索引，用 read_project_memory(scope=\"tools:<子域>\") 单独取）；"
                  "主题档案/<主题名>.md＝某一个研究主题的结论"
                  "（**一主题一档案**，默认不进上下文，用 read_project_memory(scope=\"topic:<主题名>\") 单独取）；"
                  "变更日志.md＝流水账。\n"
                  "  写入走 append_project_memory 的 target=core / tools:<子域> / topic:<主题名> / log，或直接改对应文件。\n")
    if has_mem:
        mem_block = ("· 项目记忆（下面内联的**只是 项目记忆.md 的启动快照**，不含工具经验索引与主题档案清单；"
                     "开始任务仍须先调用 read_project_memory 读取完整 core 视图。换任何 AI 助手都从这里接上）：\n"
                     f"  目录：{p.get('memory_dir', '') or mem_file}\n"
                     "  ┌─ 当前项目记忆 ─────────────\n"
                     + "".join(f"  │ {ln}\n" for ln in mem_body.splitlines())
                     + "  └────────────────────────────\n"
                     + mem_layout)
    else:
        mem_block = (f"· 项目记忆：{p.get('memory_dir', '') or mem_file}\n"
                     "  —— 现在还是空模板。开工时把「用户是谁/偏好/已定决策/当前在做」补进去。"
                     "这是换 agent 无缝衔接的关键。\n"
                     + mem_layout)
    try:
        pending = AW.upgrade_status().get("items", [])
        if pending:
            names = "、".join(x.get("label", x.get("key", "")) for x in pending)
            upgrade_block = ("\n⚠ 专属资料库有新版待合并：" + names + "。\n"
                             "用户原文件已保留，新版集中放在「升级与备份/待合并」。不要擅自覆盖；开始相关工作前先比较两版，"
                             "保留用户个性化规则，把新版新增要求合并进去；冲突处先问用户。\n")
        else:
            upgrade_block = ""
    except Exception:
        upgrade_block = ""
    try:
        custom_entry = AW.custom_root_entry_info()
    except Exception:
        custom_entry = {"path": p.get("agents_file", ""), "exists": False, "customized": False}
    entry_path = custom_entry.get("path") or p.get("agents_file", "")
    if custom_entry.get("customized"):
        custom_entry_block = (
            f"\n⚠ 检测到用户已自定义根入口规则文件：{entry_path}\n"
            "  若本次会话是在其他项目目录、无项目会话或 T3 Code 全局模式下连接，客户端不会自动加载该文件；\n"
            "  开始任何任务前请优先读取该文件，并遵守其中的用户定制规则（含优先于默认流程的前置闸门）。\n"
        )
    else:
        custom_entry_block = ""
    return (
        "\n\n══ 你的专属工作区（都在用户本机、人类可读；换任何 AI 助手都读这套，务必先看）══\n"
        + (f"· 根工作入口：{entry_path}\n" if entry_path else "")
        + custom_entry_block
        + mem_block
        + upgrade_block
        + f"· 技能/工作流：{p.get('skills_dir','')}（**一个工作流一个文件**。内置 11 条核心工作流：论文初稿（少年司法版）.md / "
        "综述（少年司法版）.md / 论文初稿（通用暂用版）.md / 综述.md / 维护综述库.md / 跨学科发散与补文献.md / "
        "论文构思与大纲.md / 重新起草（用户大纲优先）.md / 论文文字润色.md / 投稿前作者自审.md / 论文外审返修.md；"
        "另有 5 条仅用户显式点名才触发的 `explicit_only` 扩展工作流：期刊审稿意见.md / 实证统计与学术图表.md / AI插Zotero引注.md / 生成Zotero导入题录.md / 使用小猪浏览器.md（跨空间共享）；"
        "写作体例个人偏好在 `记忆/写作与体例偏好.md`。动手写作或维护前先调 list_workflows / read_workflow。"
        "用户要你建新工作流时，直接**新建一个 .md 文件**即可自动发现，无需手改 `说明.md`。）\n"
        f"· 参考格式：{p.get('formats_dir','')}（用户放的排版范本；改 docx 格式时保护 Zotero 引注域、不重建文档）\n"
        f"· 交付模板：{p.get('templates_dir','')}\n"
        f"· 定时任务定义：{p.get('tasks_dir','')}（每任务一个「任务.md」：搜什么/多久/成果放哪）\n"
        f"· 交付物落点：{p.get('output_dir','')}\n"
        "  —— 你替用户写的成品放这里，**每个主题一个子文件夹**（根目录只放终稿与 README，中间稿/日志/核验表/备份/渲染图归 `过程材料/`）。\n\n"
        "主动维护（优先级高，别等用户开口）：\n"
        "· 深索一批文献后 / 想维护 wiki 时，先调 pending_wiki_updates 拿受影响页清单，再逐页判断标脏或重写。\n"
        "· 定期调 lint_wiki 给综合层做体检（孤儿页/过时页/断链/来源错误/重复外壳/缺失概念），照清单修。\n"
        "· 接入本库、或每次检索/深索后，工具输出尾部若出现「⚠ wiki 维护待办」，就顺手把它清掉——别累积。\n"
        "· 跑完定时任务后，依检索到的时效内容更新相关综合页——时效资料是 wiki 的活水。\n"
        "· 产出交付物前，和用户确认交付形态（篇幅/引注/要不要 .docx），可参照交付模板。\n"
    )


def _instance_line():
    """同一台机器上可能并存多份 PaperPiggy（正式安装 / 竞赛包 / 开发态），
       每份有自己的库、自己的 wiki、自己的项目记忆。agent 若不知道自己连的是哪一份，
       就会拿 A 库的结论写回 B 库——而两边看起来一模一样，错了也没有任何报错。
       所以把身份放在 instructions 最前面，随 initialize 一次性下发。"""
    return ("══ 本次连接的是哪一份库 ══\n"
            f"· 名称：{C.APP_TITLE}（MCP server 名 {C.MCP_NAME}）\n"
            f"· 服务：{C.DAEMON_URL}\n"
            f"· 数据目录：{C.DATA}\n"
            "同机可能并存多份 PaperPiggy，各有各的文献、综述与项目记忆。你读到和写回的一切都只属于"
            "上面这一份；用户同时开着别的实例时，别把那边的结论搬过来，也别把这边的写过去。\n\n")


_SESSION = {"active_space": "default", "read_spaces": set()}
_PRE_GATE_TOOLS = frozenset({"read_project_memory", "list_spaces", "create_space", "switch_space"})


def _resolve_tool_space(args=None):
    raw = str((args or {}).get("space") or "").strip()
    if raw:
        try:
            import space_store as SS
            return SS.resolve_space_id(raw, require_exists=False)
        except Exception:
            return raw.lower()
    return str(_SESSION.get("active_space") or "default")


def _spaces_roster_text():
    try:
        import space_store as SS
        spaces = SS.list_spaces(include_archived=False)
    except Exception:
        return ""
    if not spaces:
        return ""
    lines = ["══ 可用工作空间（Space 分区管理）══"]
    for sp in spaces:
        kb_tag = "挂载学术文献库与综述库" if sp.get("kb_policy") == "academic_rag" else "独立工作区（不写入学术库/综述库）"
        iso = " · 强隔离" if sp.get("strict_isolation") else ""
        lines.append(f"- `{sp['id']}`｜{sp['name']}（{kb_tag}{iso}）：{sp.get('description', '')}")
    if len(spaces) > 1:
        lines.append(
            "多空间路由规则：先判断本次任务属于哪个空间，再调用 `read_project_memory(space=\"<空间代号>\")` "
            "（一次完成切换空间、读取该空间记忆并打开该空间权限闸门）；也可先调 `list_spaces` / `switch_space`。"
            "非学术空间严禁写入学术文献库或综述库，学术 `WIKI.md` 规约仅在 `default` 学术空间适用（可按需读 `localkb://schema`）。"
        )
    else:
        lines.append(
            "当前仅启用默认学术空间 `default`（不预置空壳空间）。如需将生活、技术或独立课题分开，可调 `create_space` 按模板新建，"
            "或在维护时通过 `maintenance_audit` / `migrate_space_assets` 安全整理分流。"
        )
    return "\n".join(lines) + "\n\n"


def instructions():
    roster = _spaces_roster_text()
    try:
        import space_store as SS
        multi_space = len(SS.list_spaces(include_archived=False)) > 1
    except Exception:
        multi_space = False
    if multi_space:
        # 多空间模式下瘦身 initialize：不无条件灌入整篇学术 WIKI.md，减少进入生活/技术空间时的上下文噪音
        body = (
            _instance_line()
            + roster
            + _INSTRUCTIONS_HEAD
            + "（当前已启用多空间模式：完整学术综合层规约 `data/wiki/WIKI.md` 仅在 `default` 学术空间生效，"
              "请按需通过 `localkb://schema` 读取；进入非学术空间只需先调 `read_project_memory(space=\"<id>\")` 即可载入该空间规约与记忆。）"
        )
    else:
        s = _wiki_schema_text()
        body = _instance_line() + roster + _INSTRUCTIONS_HEAD + (s or "（WIKI.md 尚未生成；首次写回综合页时会自动创建。）")
    try:
        import wiki_store as W
        pending = W.upgrade_status().get("items", [])
        if pending:
            body += ("\n\n⚠ 当前 WIKI.md 是用户改过的旧规约，新版已另存 WIKI.new.md。"
                     "不得擅自覆盖；维护综述库前先提醒用户，并按用户选择比较合并。")
    except Exception:
        pass
    return body + _workspace_text()


def _project_memory_read_succeeded(text):
    """只有确实拿到项目记忆内容（空模板也算）才打开会话闸门。
    ⚠ 这是**前缀黑名单**式判定，两个方向都会静默出错：新加的失败文案若不以已知前缀开头会被
    误判成读成功而放行；成功抬头若不慎以这些前缀开头则永远开不了闸。所以 read_project_memory
    的每一条失败返回都统一以「读项目记忆失败：」开头（scope 非法、主题不存在都走这个前缀）。"""
    body = str(text or "").lstrip()
    return bool(body) and not body.startswith((
        "读项目记忆失败：", "项目记忆文件尚未创建。", "（项目记忆尚未创建）", "（读项目记忆失败：",
    ))


# ── 记忆视图：scope 解析 / core 视图组装 / 分段 ────────────────────────
MEMORY_VIEW_MAX_CHARS = 15000
# ⚠ 与 _memory_inline 的 4000 是**两套**阈值，别互相冒充：那个管 initialize 的启动快照
#   （只是个引子，够不够都要再调本工具），这个管 read_project_memory 的返回体。
#   刻意自己分段而不依赖客户端「超限自动转存临时文件」的兜底——那等于把一次读变成四次读。


def _memory_scope_parse(scope):
    """scope → (kind, 名字)。kind ∈ core|topic|tooldom|tools|all；非法返回 (None, 原串)。"""
    s = str(scope or "core").strip()
    if not s or s.casefold() == "core":
        return "core", ""
    if s.casefold() == "all":
        return "all", ""
    if s.casefold() == "tools":
        return "tools", ""
    low = s.casefold()
    for pre in ("topic:", "主题:", "主题："):
        if low.startswith(pre.casefold()):
            n = s[len(pre):].strip()
            return ("topic", n) if n else (None, s)
    for pre in ("tools:", "工具:", "工具："):
        if low.startswith(pre.casefold()):
            n = s[len(pre):].strip()
            return ("tooldom", n) if n else ("tools", "")
    return None, s


def _memory_scope_opens_gate(args):
    """闸门口径：只有 core / all 视图算「读过项目记忆」。
    单独取一份主题档案**不算**——这正是分区的意义：主题正文不读也能开工，用户说
    「旧结论作废、从头重来」时旧结论就物理上进不了上下文。
    不传 scope（老客户端、以及契约测试的 arguments={}）= core，向后兼容。"""
    kind, _ = _memory_scope_parse((args or {}).get("scope"))
    return kind in ("core", "all")


def _memory_view_text(AW, full=False, space_id="default"):
    """组装 core / all 视图 → (抬头, 正文)，支持多空间隔离读取。"""
    sid = str(space_id or "default").strip().lower() or "default"
    core_exists, core_body = AW.read_memory_section("core", space_id=sid)
    tools_exists, tools_body = AW.read_memory_section("tools", space_id=sid)
    domains = AW.list_memory_tooldoms(space_id=sid)
    topics = AW.list_memory_topics(space_id=sid)
    if sid == "default" and not tools_exists and not domains and not topics:
        if not core_exists:
            return "", ""
        body = core_body.strip()
        if not body:
            return "", f"项目记忆还是空的（{AW.memory_file(sid)}）。开工时把用户是谁/偏好/已定决策补进去。"
        return "", f"项目记忆（{AW.memory_file(sid)}）：\n\n{body}"
    parts = []
    if sid != "default":
        guide_p = AW.rely_dir(sid) / "SPACE.md"
        if guide_p.is_file():
            parts.append(f"━━ 空间规约 SPACE.md（空间：{sid}）━━\n{guide_p.read_text(encoding='utf-8').strip()}\n")
    parts.append(f"━━ 项目记忆.md ━━\n{core_body.strip() or '（还是空的——开工时把长期偏好/固定规则/已定决策补进去）'}")
    if domains:
        drows = "\n".join(
            f"- {d['name']} ｜ 何时该读: {d['when']} ｜ {d['chars']} 字 ｜ 改于 {d['modified']}"
            for d in domains)
        if full:
            parts.append(f"\n━━ 工具经验（{len(domains)} 个子域，全文）━━\n{drows}")
            for d in domains:
                _f, _n, db = AW.read_memory_tooldom(d["name"], space_id=sid)
                parts.append(f"\n──── 工具经验《{d['name']}》────\n{db.strip()}")
        else:
            parts.append(
                f"\n━━ 工具经验（{len(domains)} 个子域 · 只列索引，正文未读）━━\n{drows}\n"
                "「何时该读」对上了本次任务，才调 read_project_memory(scope=\"tools:<子域>\") 取正文，"
                "名字照抄上面这张索引。用不上的不要取——取了就再也不能不看见。")
    elif tools_exists and tools_body.strip() != str(getattr(AW, "_TOOLS_NOTE", "")).strip():
        parts.append(f"\n━━ 工具经验.md（尚未分区）━━\n{tools_body.strip() or '（还是空的）'}")
    else:
        parts.append("\n━━ 工具经验 ━━\n（还没有任何工具经验子域。与题目无关的作业经验用 "
                     "append_project_memory(target=\"tools:<子域>\") 建档，一个作业子域一份文件。）")
    if topics:
        rows = "\n".join(
            f"- {t['name']} ｜ 状态: {t['status']} ｜ {t['chars']} 字 ｜ 改于 {t['modified']}"
            for t in topics)
        if full:
            parts.append(f"\n━━ 主题档案（{len(topics)} 份，全文）━━\n{rows}")
            for t in topics:
                _f, _d, tb = AW.read_memory_topic(t["name"], space_id=sid)
                parts.append(f"\n──── 主题档案《{t['name']}》────\n{tb.strip()}")
        else:
            parts.append(
                f"\n━━ 主题档案（{len(topics)} 份 · 只列清单，正文未读）━━\n{rows}\n"
                "要用某一份时才调 read_project_memory(scope=\"topic:<主题名>\")，名字照抄上面这张清单。\n"
                "用户说「旧结论作废、这个题从头再来」时就**别取**——不取，旧结论才进不来。")
    else:
        parts.append("\n━━ 主题档案 ━━\n（还没有任何主题档案。某个主题的结论用 "
                     "append_project_memory(target=\"topic:<主题名>\") 建档，一个主题一个档案。）")
    scope_name = "all" if full else "core"
    space_tag = f"空间={sid} · " if sid != "default" else ""
    custom_entry_note = ""
    if sid == "default" and not full:
        try:
            ce = AW.custom_root_entry_info()
            if ce.get("customized") and ce.get("path"):
                custom_entry_note = (
                    f"\n⚠ 用户已自定义根入口规则文件（{ce['path']}）："
                    "跨目录全局会话不会自动加载该文件，请确保已先读取其中的个人规则。"
                )
        except Exception:
            pass
    head = (f"项目记忆 · {space_tag}{scope_name} 视图（{AW.memory_dir(sid)}）\n"
            + ("包含四类记忆的全部正文，仅供维护类任务使用。"
               if full else
               "本视图 = 项目记忆.md 全文 + 工具经验各子域的索引 + 主题档案清单"
               "（工具经验与主题档案的正文都不在其中，按需单独取）。"
               "读到本视图即视为已读项目记忆，本空间工具已放行。")
            + custom_entry_note)
    return head, "\n".join(parts)


def _memory_paged(head, body, scope, part=1):
    """把视图切成 ≤MEMORY_VIEW_MAX_CHARS 的段并注明总长与剩余段数。
    按行边界切（不切断 markdown 标题/表格行）；单行超长才硬切。
    续段措辞照 pending_wiki_updates 的命令式来——「还有下一页」写得客气，agent 就真的不翻。"""
    head = (str(head or "").strip() + "\n\n") if str(head or "").strip() else ""
    body = str(body or "")
    budget = max(2000, MEMORY_VIEW_MAX_CHARS - len(head) - 400)   # 400 留给抬头/尾注
    segs, cur, used = [], [], 0
    for ln in body.splitlines(True):
        while len(ln) > budget:                     # 病态长行：硬切，不然永远放不进一段
            if cur:
                segs.append("".join(cur))
                cur, used = [], 0
            segs.append(ln[:budget])
            ln = ln[budget:]
        if used + len(ln) > budget and cur:
            segs.append("".join(cur))
            cur, used = [], 0
        cur.append(ln)
        used += len(ln)
    if cur:
        segs.append("".join(cur))
    segs = segs or [""]
    n = len(segs)
    i = max(1, min(int(part or 1), n))
    out = head
    if n > 1:
        out += f"（全文 {len(body)} 字，共 {n} 段；本段 {i}/{n}）\n\n"
    out += segs[i - 1].rstrip()
    if i < n:
        out += (f"\n\n━━ 本段结束 ━━ 还有 {n - i} 段未读："
                f"继续调 read_project_memory(scope=\"{scope}\", part={i + 1})，不得在此提前结束。")
    return out


def send(msg):
    if sys.stdout is None:
        log("无法发送 JSON-RPC 响应：sys.stdout 为 None（无标准输出管道）")
        raise BrokenPipeError("sys.stdout is None")
    try:
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError, ValueError) as e:
        log(f"stdout 写入失败（客户端管道已关闭或异常）：{e!r}")
        raise

def health():
    global _LAST_HEALTH_ERROR
    _LAST_HEALTH_ERROR = ""
    try:
        data = _HTTP.get(URL + "/health", timeout=3).json()
        if not (isinstance(data, dict)
                and data.get("app") == "paperpiggy"
                and data.get("service") == "paperpiggy-local-api"):
            return None
        remote_dir = str(data.get("data_dir") or "").strip()
        if remote_dir:
            expected_dir = str(C.DATA.resolve())
            try:
                same = Path(remote_dir).resolve() == C.DATA.resolve()
            except Exception:
                same = (os.path.normcase(os.path.normpath(remote_dir))
                        == os.path.normcase(os.path.normpath(expected_dir)))
            if not same:
                _LAST_HEALTH_ERROR = (
                    f"实例身份核验失败（已拒绝跨库误连）：端口 {URL} 当前服务的知识库数据目录为 "
                    f"「{remote_dir}」，与本 MCP 进程期望的数据目录「{expected_dir}」不一致。"
                    f"请检查 LOCALKB_PORT / LOCALKB_DATA 环境变量，或切换至对应实例后重试。"
                )
                log(_LAST_HEALTH_ERROR)
                return None
        return data
    except Exception:
        return None


def _up_error(fallback="错误：知识库服务启动失败。"):
    """返回服务不可用的明确原因：若因多实例 data_dir 不一致被拦，优先展示身份不匹配提示。"""
    return f"错误：{_LAST_HEALTH_ERROR}" if _LAST_HEALTH_ERROR else fallback


def _pythonw_executable():
    """惰性拉起本地后端服务 server.py 时优先使用 PaperPiggy.exe（任务管理器显示「论文小猪」），缺失则回退 pythonw.exe。"""
    current = Path(sys.executable)
    for cand in (
        current.with_name("PaperPiggy.exe"),
        C.APP.parent / "python" / "PaperPiggy.exe",
    ):
        if cand.exists():
            return str(cand)
    pyw = current if current.name.lower() == "pythonw.exe" else current.with_name("pythonw.exe")
    return str(pyw if pyw.exists() else current)

def _server_log():
    """server 子进程 stdout/stderr 落 logs/server.log（换机排障命脉，替代 DEVNULL 静默）。
    取不到日志文件则回退 DEVNULL，绝不让本进程的 stdout（JSON-RPC 通道）被污染。"""
    try:
        C.LOGS.mkdir(parents=True, exist_ok=True)
        f = open(C.LOGS / "server.log", "ab")
        f.write((f"\n===== [{time.strftime('%Y-%m-%d %H:%M:%S')}] MCP 拉起 server.py =====\n")
                .encode("utf-8", "replace"))
        f.flush()
        return f
    except Exception:
        return subprocess.DEVNULL


def _ensure_up_mutex_name():
    digest = hashlib.sha1(str(C.DATA.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"Local\\PaperPiggy_EnsureUp_{digest}"


@contextlib.contextmanager
def _ensure_up_lock(timeout_s=30.0):
    """跨进程/跨线程启动互斥锁：防止并发子代理同时拉起重复 server.py 触发 WinError 10048。"""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        k32.ReleaseMutex.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.CreateMutexW(None, False, _ensure_up_mutex_name())
        if not handle:
            yield False
            return
        acquired = False
        try:
            wait_ms = max(0, int(float(timeout_s) * 1000))
            rc = k32.WaitForSingleObject(handle, wait_ms)
            # WAIT_OBJECT_0 (0x0) 与 WAIT_ABANDONED (0x80) 均表示已获得互斥体所有权
            acquired = rc in (0x00000000, 0x00000080)
            yield acquired
        finally:
            if acquired:
                try:
                    k32.ReleaseMutex(handle)
                except Exception:
                    pass
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass
        return

    fh = None
    acquired = False
    try:
        import fcntl
        C.LOGS.mkdir(parents=True, exist_ok=True)
        fh = open(C.LOGS / "ensure_up.lock", "a+b")
        deadline = time.time() + max(0.0, float(timeout_s))
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    break
                time.sleep(0.05)
        yield acquired
    except Exception:
        yield False
    finally:
        if fh is not None:
            if acquired:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
            try:
                fh.close()
            except Exception:
                pass


def ensure_up(wait=120):
    global _LAST_HEALTH_ERROR
    _LAST_HEALTH_ERROR = ""
    # BLOCKER 修复：判活按“服务是否应答”而非“索引是否 ready”。
    # 旧逻辑用 ready 判活：全新库（未建索引，ready 恒 False）或重载窗口里，即便 server 正常在跑，
    # 也会再 Popen 一个注定 bind 失败的重复进程、并空等 120s 后误报“服务启动失败”——27 个走 ensure_up
    # 的工具全体死锁且报错误导。改为：只要 /health 有应答就放行，让各端点自己的 503/人话错误透传给 agent。
    if health() is not None:
        return True
    # 若该端口已被另一份 PaperPiggy 实例占用（data_dir 不匹配），立刻拒连、不再重复拉起或白等 120s。
    if _LAST_HEALTH_ERROR:
        return False

    t0 = time.time()
    end_t = t0 + max(0.0, float(wait or 0))
    lock_timeout = min(30.0, max(5.0, float(wait or 0)))
    with _ensure_up_lock(timeout_s=lock_timeout):
        # 双重检查锁：拿到跨进程互斥锁后重新探活，若其他并发子代理已完成拉起则直接放行。
        _LAST_HEALTH_ERROR = ""
        if health() is not None:
            return True
        if _LAST_HEALTH_ERROR:
            return False
        logf = _server_log()
        try:
            subprocess.Popen([_pythonw_executable(), str(C.APP / "server.py")],
                             stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                             creationflags=C.SUBPROC_NO_WINDOW, close_fds=True)
        finally:
            if logf != subprocess.DEVNULL:
                try:
                    logf.close()
                except Exception:
                    pass
        log("拉起知识库服务（首次加载模型）...")
        # 在互斥锁内短暂等待端口绑定就绪（最多 20s，不超出总 wait 预算），
        # 释放锁后等待中的兄弟子代理即可命中二次探活，避免重复拉起碰撞端口。
        hold_until = min(end_t, time.time() + 20.0)
        while time.time() < hold_until:
            time.sleep(min(0.5, max(0.05, hold_until - time.time())))
            if health() is not None:
                return True
            if _LAST_HEALTH_ERROR:
                return False

    while time.time() < end_t:
        time.sleep(min(2.0, max(0.05, end_t - time.time())))
        if health() is not None:   # 只等服务起来能应答，不等 ready（空库 ready 恒 False，会白等满 120s）
            return True
        if _LAST_HEALTH_ERROR:
            return False
    return False

TOOLS = [
    {
        "name": "search_localkb",
        "description": "检索本地文献知识库（用户自己的 Zotero 库或导入的全文文件夹，支持 PDF、EPUB、DOCX、Markdown、TXT）。返回带期刊等级、原文定位、可回溯引用的结果，用于查找某主题的相关文献、论点或原文段落。发现型检索默认同一篇最多返回2段，不用重复弱段凑满条数，适合先广泛找文献；定向深读与逐页核对请再用 read_source。可先用 localkb_status 了解库内篇数与学科。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索问题或主题词，如「深度学习在医学影像中的应用」"},
                "topk": {"type": "integer", "description": "返回条数（默认 8）", "default": 8},
                "sort": {"type": "string", "enum": ["blend", "relevance", "tier"],
                          "description": "排序：blend=相关+权威(默认) / relevance=纯相关 / tier=先期刊层级", "default": "blend"},
                "category": {"type": "string",
                    "description": "限定检索范围到某个知识库分类（可选）。取值来自 list_kb_categories 的 id（kbc_…）、或 topic:<n>、或 zotero:<收藏夹路径>。留空=全库。"},
                "source_scope": {"type": "string", "enum": ["all", "literature", "statute"],
                    "default": "all", "description": "all=全部；literature=只检索学术/文献来源；statute=只检索法规原文。"},
                "include_wiki": {"type": "boolean", "default": True,
                    "description": "结果里是否包含**综合层（wiki）页**——那是你/别的助手以前写的综合，标记为「📝综合」，不是一手文献。"
                                   "起草类任务要求「只从原始文献出发重新检索」时传 false，结果只剩一手文献与法规原文。"
                                   "注意 source_scope 一旦不是 all（literature/statute）或指定了 category，综合页本来就已被排除；"
                                   "include_wiki 主要用于 source_scope=\"all\"（既要文献又要法规、但不要综合页）的场景。"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_kb_categories",
        "description": "列出本地知识库的自建「知识库分类」及 AI 主题，返回可用于 search_localkb 的 category id。"
                       "先列分类、再带 category 检索，可把检索聚焦到某一组文献。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "resolve_page",
        "description": "把某篇文献的『PDF 顺序页号』解析成『期刊印刷页码』（读者翻期刊看到的那一页）。"
                       "写带页级引注时用它把检索命中的 page 换成正确印刷页；标『页码推算』者为连续性推算、请核对。",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string", "description": "文献 key（取自 search_localkb 结果的 «key:...»）"},
            "pdf_page": {"type": "integer", "description": "检索结果里该 chunk 的 page（PDF 顺序页号）"}},
            "required": ["key", "pdf_page"]},
    },
    {
        "name": "build_digest",
        "description": "半自动研究助手·能力二：给一个子题，返回并写回一节『带期刊印刷页引注的资料汇编综述』"
                       "（含覆盖评级 ◎○△▲▽ 与诚实的资料缺口提示）。新页标 🤖 未核验并可被检索；"
                       "若同页已有人工核验版，则只提交不参与检索的待审修改。",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "子题/研究问题"},
            "topk": {"type": "integer", "description": "召回条数（默认 14）", "default": 14}},
            "required": ["query"]},
    },
    {
        "name": "research_outline",
        "description": "半自动研究助手·能力一：给研究主题，返回并写回『选题拆解 + 标题参考 + 三级大纲(★核心/☆辅助)』的框架页。"
                       "论证主线须由学者自定，本工具只做启发。新页标 🤖 未核验；"
                       "若同页已有人工核验版，则只提交不参与检索的待审修改。",
        "inputSchema": {"type": "object", "properties": {
            "topic": {"type": "string", "description": "研究主题/方向"}},
            "required": ["topic"]},
    },
    {
        "name": "suggest_new_sources",
        "description": "半自动研究助手·能力三：给主题，返回『建议新增文献（脚注引文挖掘库内缺失、按被引频次）+ 库内错配（有全文附件未深索）+ 覆盖评估』。只读、不写库。",
        "inputSchema": {"type": "object", "properties": {
            "topic": {"type": "string", "description": "研究主题"}},
            "required": ["topic"]},
    },
    {
        "name": "check_duplicates",
        "description": "外部题录批量查重：把库外检索到的一批文献题录（标题/作者/年份）交给它，"
                       "逐条返回『库里已有 / 疑似已有 / 库里没有』。用于补文献时先筛掉重复，再决定下载哪些。"
                       "只看题名同一性（归一化 + 相似度 + 作者年份旁证），**不是语义检索**——"
                       "search_localkb 会把同题不同篇判成高相关，拿它查重必然误判。只读、零 LLM、不联网，一次最多 200 条。",
        "inputSchema": {"type": "object", "properties": {
            "items": {"type": "array", "description": "待查的外部题录，一次最多 200 条",
                      "items": {"type": "object", "properties": {
                          "title": {"type": "string", "description": "文献标题（必填）"},
                          "authors": {"type": "string", "description": "作者，多位用分号或逗号分隔（可选，能显著提高判定把握）"},
                          "year": {"type": "string", "description": "年份（可选，同上）"},
                          "doi": {"type": "string", "description": "DOI（可选；提供时优先精确匹配）"}},
                          "required": ["title"]}}},
            "required": ["items"]},
    },
    {
        "name": "export_disclosure",
        "description": "半自动研究助手·G4：按所选综合页(digest/outline 等的 id)生成《生成式 AI 使用声明》文本（规则拼装、零 LLM），"
                       "用于论文投稿的 AIGC 合规披露。传入相关 wiki 页 id 列表即可。",
        "inputSchema": {"type": "object", "properties": {
            "page_ids": {"type": "array", "items": {"type": "string"},
                         "description": "要纳入声明的综合页 id（如 digest-xxxx / outline-xxxx），可传多个"}},
            "required": ["page_ids"]},
    },
    {
        "name": "localkb_status",
        "description": "查看本地知识库索引状态（词法/语义/全文各档就绪情况、已索引篇数）。查【深索】进度请用 deep_status。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_workflows",
        "description": "列出指定空间（默认当前活跃空间）下现有工作流及路径。请求命中工作流时必须先调用，再用 read_workflow 读取全文。",
        "inputSchema": {"type": "object", "properties": {
            "space": {"type": "string", "description": "可选空间代号（默认当前活跃空间，通常为 default）"},
        }},
    },
    {
        "name": "read_workflow",
        "description": "读取指定工作流全文，并自动附带该工作流登记的参考材料。开始写作、维护或跨学科发散前必须先读匹配工作流并照完成标准执行。",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "工作流文件名或名称，如 论文初稿（少年司法版） / 综述 / 维护综述库 / 使用小猪浏览器"},
            "space": {"type": "string", "description": "可选空间代号（默认当前活跃空间）"}},
            "required": ["name"]},
    },
    {
        "name": "maintenance_audit",
        "description": "全量维护统一入口：一次盘点模板、索引、全文附件深索/PDF OCR、检索摘要、wiki 待办、记忆健康、凭据/隐私安全告警及多空间跨域漂移，并区分自动处理/需决策/外部阻塞。用户只要提到维护就先调用。",
        "inputSchema": {"type": "object", "properties": {
            "include_all_suggestions": {"type": "boolean", "default": False,
                                        "description": "是否返回全部历史 wiki 建议（默认 false 精简输出，仅保留待处理项）"},
            "space": {"type": "string", "description": "可选空间代号（默认当前活跃空间；非学术空间仅审计本空间记忆、技能与安全）"},
        }},
    },
    {
        "name": "get_template_upgrade_diff",
        "description": "读取某条 Agent 模板/工作流升级的差异与并发校验 hash，供 Agent 保留用户定制后完成语义合并。",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string", "description": "maintenance_audit 返回的模板 key"}},
            "required": ["key"]},
    },
    {
        "name": "merge_template_upgrade",
        "description": "提交 Agent 合并后的模板正文；写前校验文件未变化并自动存入集中历史备份。只有真实语义冲突才应先问用户。",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string"}, "current_hash": {"type": "string"},
            "main_hash": {"type": "string"}, "merged_text": {"type": "string"}},
            "required": ["key", "current_hash", "main_hash", "merged_text"]},
    },
    {
        "name": "submit_agent_summaries",
        "description": "在设置选择“交给 Agent 生成”时，提交你根据 read_source 原文写好的检索摘要；整批质量检查后只重嵌入指定文献。",
        "inputSchema": {"type": "object", "properties": {
            "summaries": {"type": "array", "items": {"type": "object", "properties": {
                "key": {"type": "string"}, "summary": {"type": "string"}},
                "required": ["key", "summary"]}}}, "required": ["summaries"]},
    },
    {
        "name": "resolve_wiki_suggestion",
        "description": "记录一条 wiki 建议的真实处理结果。更新/建页后标 updated/created；无需写入或阻塞时必须写理由。",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string"},
            "status": {"type": "string", "enum": ["updated", "created", "not_needed", "blocked"]},
            "reason": {"type": "string"},
            "related_page_ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["key", "status"]},
    },
    {
        "name": "deep_status",
        "description": "查看本地库【深索】进度：已深索篇数 / 有全文附件总数 / 队列真实状态 / 摘要有效、异常与缺失数 /"
                       " 预计剩余时间（ETA）/ 当前在深索或队首的篇。深索前后可随时查，了解深到哪了。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "deep_index",
        "description": "深索用户的本地文献库——切块→你自己写检索摘要→带摘要嵌入，一趟完成，不用「先深索再单独补摘要」。"
                       "用法（循环）：第一次【不带 summaries】调用我 → 我返回 to_summarize（若干篇的 key、标题、正文节选 excerpt）；"
                       "你为每篇写一段【约150字的中文检索摘要】（概括核心主题/研究方法/主要结论，供语义检索用）；"
                       "再【带 summaries=[{key, summary}]】调用我 → 我把上一批带着你的摘要嵌入入库、并返回下一批待写摘要；"
                       "摘要会先过质量检查：过短、乱码、无限重复或失控长文会让整批拒绝写入，并返回具体 key 与原因；修正后重交。"
                       "如此循环，直到我返回 finished=true 表示全部深索完成。每批默认 15 篇（可用 batch 调整）。"
                       "若返回 busy=true 说明有其它构建在跑，稍后再调。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "summaries": {"type": "array",
                    "description": "上一批你写好的摘要；每项 {key, summary}。首次调用留空。",
                    "items": {"type": "object", "properties": {
                        "key": {"type": "string", "description": "文献 key（取自我上一轮返回的 to_summarize）"},
                        "summary": {"type": "string", "description": "你写的约150字中文检索摘要"}},
                        "required": ["key", "summary"]}},
                "batch": {"type": "integer", "description": "每批处理篇数（默认 15）", "default": 15},
            },
        },
    },
    {
        "name": "localkb_build",
        "description": "触发本地知识库建库/更新。stage: light(即时词法,秒级) / semantic(语义,分钟级) / deep(全文深索)。"
                       "加了新文献后用来增量更新。注意：deep 深索大库很慢，且服务端摘要需 API Key——"
                       "推荐改用 deep_index 让你（Agent）自己写检索摘要，一趟把深索+摘要都做完（无需 API Key、质量可控）。",
        "inputSchema": {
            "type": "object",
            "properties": {"stage": {"type": "string", "enum": ["light", "semantic", "deep"],
                                     "description": "建库档位（默认 light）", "default": "light"}},
        },
    },
    {
        "name": "save_synthesis",
        "description": "把一段综合结论回填本地知识库的「综合层」。用 search_localkb 检索后，"
                       "可把你综合出的结论/文献综述存成一张带引用、可累积、之后能被检索到的综合页（answer 页）——"
                       "同类问题下次可直接命中该缓存综合，探索开始累积。每个论断请带 [n] 引用，sources 填所依据论文的 key。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "综合页标题 / 对应的研究问题"},
                "content": {"type": "string", "description": "综合正文（每个论断后用 [n] 标注来源）"},
                "sources": {"type": "array", "items": {"type": "string"},
                            "description": "所依据的论文 key 列表（取自 search_localkb 结果里的 «key:...»）"},
                "external_sources": {"type": "array", "items": {"type": ["string", "object"]},
                                     "description": "可选：库外权威出处列表（如官方白皮书、统计报告的字符串或 {title, url} 对象）"},
            },
            "required": ["content"],
        },
    },
    {
        "name": "list_wiki",
        "description": "列出本地知识库综合层里已存的 wiki 综合页（answer/concept/topic）。"
                       "动手写综合前先查有没有现成的，避免重复造轮子（先读 index、后写回）。"
                       "页数多时用 offset 翻页（返回里会注明总页数与当前 offset）。",
        # EN-M2：分页——大综合层此前一次全量返回，既费 token 又可能被客户端截断
        "inputSchema": {"type": "object", "properties": {
            "offset": {"type": "integer", "default": 0, "description": "跳过前多少条（翻页用）"},
            "limit": {"type": "integer", "default": 100, "description": "本页最多返回多少条"},
        }},
    },
    {
        "name": "get_wiki_page",
        "description": "取某个 wiki 综合页的正文（markdown）+ 其来源的论文级页码引用；传 include_pending=true 时一并查看待审修改正文与差异。"
                       "配合 list_wiki：先列后取，复用已有综合而非从零重写。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string",
                       "description": "wiki 页 id（来自 list_wiki，如 answer-xxxx / concept-xxxx / topic-N）"},
                "include_pending": {"type": "boolean", "default": False,
                                    "description": "true=同时返回待审修改（pending_body / pending_meta / pending_diff）"},
            },
            "required": ["id"],
        },
    },
    # ── ingest 地基：读原文。检索只给 220 字片段，真正读懂一篇文献要靠这个 ──
    {
        "name": "read_source",
        "description": "读某篇论文的**原文正文**（PDF 按页并附期刊印刷页码；其他格式按章节、段落或行号定位）。检索结果只给 220 字片段；"
                       "要真正读懂一篇文献、写综述、或核对引注，必须用这个先读原文。"
                       "key 来自 search_localkb 结果里的 «key:…» 或 list_sources。"
                       "未深索 / 只有题录 / 扫描件时会明确告知原因与补救办法，不会静默返回空。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "论文 key"},
                "from_page": {"type": "integer", "description": "起始位置序号（PDF 为顺序页；其他格式为章节/段落单元，默认 1）", "default": 1},
                "to_page": {"type": "integer", "description": "结束位置序号（0 = 直到末尾）", "default": 0},
                "max_chars": {"type": "integer",
                              "description": "最多返回多少字（默认 20000）。超出会截断并告诉你 next_page，从那页续读。",
                              "default": 20000},
                "article": {"type": "string",
                            "description": "法规可按条读取，如“第17条”“第二十条”“26-2”“第26条之2”“第六条の五”“§ 1”“Art. 12”；给出后忽略 from_page/to_page，无法解析时会显式报错。"},
            },
            "required": ["key"],
        },
    },
    {
        "name": "list_sources",
        "description": "列出知识库里的文献题录。支持按关键词 query、客观标签 objective_label、排序 sort、深索与摘要状态 deep 过滤，"
                       "以及 compact=true 紧凑目录模式（一次最多列出 300 条 key | title | author | year | journal）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "deep": {"type": "string", "enum": ["yes", "no", "all", "summary_no", "summary_invalid"], "default": "all",
                         "description": "yes=已深索 / no=未深索 / summary_no=已深索但缺摘要 / summary_invalid=摘要异常 / all=全部"},
                "category": {"type": "string", "description": "限定到某分类 id（来自 list_kb_categories）"},
                "source_type": {
                    "type": "string",
                    "enum": ["journal_article", "book", "book_section", "thesis", "legal_source",
                             "case", "standard", "report", "preprint", "conference_paper", "dataset", "web"],
                    "description": "按识别后的真实文献性质过滤；web 包含网页、报纸和其他文件。",
                },
                "query": {"type": "string", "description": "按题名、作者、刊名、年份或 DOI 关键词筛选题录"},
                "objective_label": {"type": "string", "description": "按客观标签过滤，如 三大刊 / CLSCI / CSSCI / CSSCI扩展 / 北大核心 / SSCI Q1 / 法源"},
                "sort": {"type": "string", "enum": ["recommend", "year", "ingested", "match"], "default": "recommend",
                         "description": "排序：recommend=综合推荐 / year=年份倒序 / ingested=最新入库 / match=关键词匹配度"},
                "compact": {"type": "boolean", "default": False,
                            "description": "true=紧凑目录模式，一次最多列出 300 条「key | title | author | year | journal」"},
                "limit": {"type": "integer", "default": 50},
                # EN-M2：分页——千篇大库此前只能看到前 limit 篇，其余永远列不到
                "offset": {"type": "integer", "default": 0, "description": "跳过前多少条（翻页用）"},
            },
        },
    },
    # ── lint 地基：stale 写侧 + by_source 反查 ──
    {
        "name": "mark_stale",
        "description": "把某综合页标记为「已过时」（或清除标记）。当新文献推翻了旧综合、或页内断言不再成立时用。"
                       "标记后该页在检索里显著降权、界面显示 ⚠ 徽标。"
                       "这是健康检查(lint)的核心动作：**不要**直接覆盖别人的结论页，而应标脏并写清理由。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string", "description": "综合页 id（来自 list_wiki）"},
                "stale": {"type": "boolean", "default": True, "description": "true=标为过时；false=清除标记"},
                "reason": {"type": "string", "description": "为什么过时。务必写清楚——用户会读这句话。"},
            },
            "required": ["page_id"],
        },
    },
    {
        "name": "get_backlinks",
        "description": "反查关联。给 key（论文）→ 哪些综合页引用了这篇（新增或更新这篇后，据此判断哪些页要标脏/重生）；"
                       "给 page_id（综合页）→ 它引用了哪些论文、与哪些页互链、是不是孤儿页。"
                       "这是 ingest 后「一篇源触及多个 wiki 页」和 lint 的起点。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "论文 key（与 page_id 二选一）"},
                "page_id": {"type": "string", "description": "综合页 id（与 key 二选一）"},
            },
        },
    },
    # ── 维护权：建/改页 + 建互链 ──
    {
        "name": "update_wiki_page",
        "description": "建立或修改一个 wiki 综合页。这是维护 wiki 的主要动作。\n"
                       "kind 可选：answer(问答沉淀) / concept(概念) / topic(主题) / digest(资料汇编) / "
                       "outline(选题框架) / **entity(实体页：作者、机构、案件、制度)** / **overview(总论页：随全库演进的核心论点)**。\n"
                       "mode='append' 把新内容与来源并入既有页；'replace_section' 只替换指定小节标题（section）下的正文并保留其余小节；"
                       "'replace' 整体重写，显式传 sources 时会替换旧来源，replace 不传 sources 则保留旧来源。\n"
                       "可选 if_revision（来自 get_wiki_page）做并发保护，可选 request_id 防重试重复写入。\n"
                       "护栏：已冻结（locked）页拒绝 Agent 写入；更新人工核验页时只生成待审修改，核验版和检索结果不变。"
                       "每个论断带 [n] 引用，sources 填论文 key。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string",
                            "description": "页 id。新建时自取，建议带类型前缀，如 entity-chenruihua / concept-xxx / overview-main"},
                "kind": {"type": "string",
                         "enum": ["answer", "concept", "topic", "digest", "outline", "entity", "overview"],
                         "description": "页种。新建时必填"},
                "title": {"type": "string"},
                "content": {"type": "string", "description": "markdown 正文，每个论断后带 [n] 引用"},
                "sources": {"type": "array", "items": {"type": "string"},
                            "description": "本页所依据论文的 key 列表（provenance 命脉，别留空）"},
                "external_sources": {"type": "array", "items": {"type": ["string", "object"]},
                                     "description": "可选：库外权威出处列表（如官方白皮书、统计报告的字符串或 {title, url} 对象）"},
                "mode": {"type": "string", "enum": ["replace", "append", "replace_section"], "default": "replace"},
                "section": {"type": "string", "description": "仅 mode='replace_section' 时使用：要替换的目标 Markdown 小节标题"},
                "if_revision": {"type": "string", "description": "可选乐观并发版本号（来自 get_wiki_page）；不匹配则拒绝覆盖"},
                "request_id": {"type": "string", "description": "可选幂等请求 id；重试时防止重复写入"},
                "links": {"type": "array", "items": {"type": "string"},
                          "description": "交叉链接到的其它 wiki 页 id（可选，也可事后用 set_wiki_links）"},
            },
            "required": ["page_id", "content"],
        },
    },
    {
        "name": "set_wiki_theme",
        "description": "把一个 wiki 综合页固定到指定研究主题。只修改整理元数据，不改正文、引用或人工核验状态；"
                       "theme 传空串时恢复按来源自动归类。适合把中英文重复标签收束到用户确认的研究主线。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string", "description": "要整理的 wiki 页 id（来自 list_wiki）"},
                "theme": {"type": "string", "description": "要固定的主题名称；空串表示恢复自动分类"},
            },
            "required": ["page_id", "theme"],
        },
    },
    {
        "name": "set_wiki_links",
        "description": "维护某页的交叉链接（wiki 页之间的边）。**这是把一堆孤立页面变成一张知识图的唯一途径**——"
                       "没有 links，每一页都是孤儿，lint 会一直报警。"
                       "只接受已存在的页 id，自动拒绝自链与断链。已核验页的互链修改同样只进入待审稿。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string"},
                "links": {"type": "array", "items": {"type": "string"}, "description": "目标页 id 列表"},
                "mode": {"type": "string", "enum": ["replace", "add", "remove"], "default": "replace"},
            },
            "required": ["page_id", "links"],
        },
    },
    # ── gist 的 Lint 与 Ingest 编排 ──
    {
        "name": "lint_wiki",
        "description": "综合层健康体检（gist 三大操作之一）。查：孤儿页、已过时页、断链、无来源论文的页、"
                       "未配 AI 模型时生成的降级页、被反复提及却没有独立页的概念、无效来源 key、重复标题/研究问题。"
                       "返回问题清单 + 建议动作。"
                       "定期跑一次，wiki 才不会烂掉。纯读，不改任何东西。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_mentions": {"type": "integer", "default": 2,
                                 "description": "一个概念被至少多少个页提及才算「该有独立页」"},
            },
        },
    },
    {
        "name": "propose_wiki_updates",
        "description": "**读完一篇文献后必调**。给论文 key，返回这篇影响了哪些既有 wiki 页、每页该怎么改。\n"
                       "两条线索：① 直接引用它的页（结论可能被推翻）；② 讲同一主题却没引用它的页（该更新却没人知道）。\n"
                       "gist 的经验：一篇源常常触及 10-15 个页。拿到清单后逐页执行 "
                       "update_wiki_page / mark_stale / set_wiki_links，别只改一页就收工。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "论文 key"},
                "topk": {"type": "integer", "default": 12, "description": "检索同题页时取多少候选"},
            },
            "required": ["key"],
        },
    },
    # ── EN-M1：论文写作工作流工具（引注排版 / 单篇元数据 / 找相似 / 新进速报 / 收单篇）──
    {
        "name": "format_citation",
        "description": "把一篇文献排成规范引注（脚注格式）。写论文脚注时用：key 来自 search_localkb / list_sources。"
                       "PDF 用 pdf_page（会换算期刊印刷页码）；其他格式传 position 和 locator（来自 search_localkb 或 read_source）。"
                       "返回里若有 missing_fields（题录缺字段）或 page_estimated（页码为推算）请提醒用户人工核对。"
                       "注意：引领词（参见/见/转引自）由作者按引用性质自定，本工具不加。"
                       "排注前建议先用 read_source 对照原文核对引文与页码。",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string", "description": "文献 key"},
            "pdf_page": {"type": "integer", "description": "PDF 顺序页号（可选；给了才带页码引注）"},
            "position": {"type": "integer", "description": "非 PDF 原文位置序号（可选）"},
            "locator": {"type": "string", "description": "非 PDF 人类可读定位，如章节、标题段或行号范围（可选）"},
            "article": {"type": "string", "description": "法规条文号，如“第二十条”；法规引注按条而非页码。"},
            "style": {"type": "string", "enum": ["footnote", "compact"], "default": "footnote",
                      "description": "footnote=法学脚注全格式（默认）/ compact=紧凑格式"}},
            "required": ["key"]},
    },
    {
        "name": "get_source_meta",
            "description": "取**单篇**文献的完整题录与状态：按原顺序保留的 creator 角色（作者/编者/译者/机构作者）、年份、真实文献性质、唯一客观标签、四档评价、有无全文附件、主全文格式、是否深索、"
                       "题录摘要（bibliographic_abstract）与 SAC 检索摘要（retrieval_summary，二者明确分开）、"
                       "法条时效（statute_status）、以及哪些 wiki 综合页引用了它（cited_by_wiki）。"
                       "替代『list_sources 翻找 + get_backlinks 反查』两跳——精读一篇前先调它一次拿全貌。",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string", "description": "文献 key（来自 search_localkb / list_sources）"}},
            "required": ["key"]},
    },
    {
        "name": "similar_sources",
        "description": "给一篇 key，返回**向量近邻**的相似文献（cosine，非关键词匹配）。"
                       "精读完一篇后用它扩展检索面——换角度找到 search_localkb 用词召不回的同题文献。"
                       "需要语义索引（full 模式）且该篇已入向量表；不满足时会明确告知回退办法。",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string", "description": "种子文献 key"},
            "topk": {"type": "integer", "default": 8, "description": "返回条数（默认 8）"}},
            "required": ["key"]},
    },
    {
        "name": "whats_new",
        "description": "列出最近 N 天新入库的文献（按入库时间倒序）。回访一个久未碰的库时先调它，"
                       "了解「上次之后进了什么新东西」。返回的 affected_pages 恒为空数组——"
                       "逐篇分析太贵，请对关心的新篇配合 propose_wiki_updates / get_wiki_page 深入。",
        "inputSchema": {"type": "object", "properties": {
            "days": {"type": "integer", "default": 7, "description": "回看多少天（默认 7）"},
            "limit": {"type": "integer", "default": 20, "description": "最多返回多少篇（默认 20）"}},
        },
    },
    {
        "name": "add_source",
        "description": "把本机一个全文文件收进知识库（支持 PDF、EPUB、DOCX、Markdown、TXT；只加不删，不支持 HTML）。用户在对话里给了本地文件路径、想让它进库时用。"
                       "题录由 AI 自动抽取、**待人工核对**（应用里会标「题录待核对」）。收录后建库在后台跑，"
                       "稍后可用 localkb_status / deep_status 查进度。仅 folder（文件夹）模式可用："
                       "Zotero 模式会拒绝并提示把全文文件附到 Zotero 条目上。",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string", "description": "PDF、EPUB、DOCX、Markdown 或 TXT 的本机绝对路径"},
            "note": {"type": "string", "description": "备注（可选，随题录保存）"}},
            "required": ["path"]},
    },
    {
        "name": "add_statute",
        "description": "把 Agent 从官方网页取得并核对的法律法规/司法解释原文写入独立本地法规库，不修改 Zotero。"
                       "必须先 confirm=false 预览校验；向用户展示版本、域名、条文范围与哈希并获确认后，"
                       "再携 confirmation_token 调 confirm=true。非 gov.cn/court.gov.cn/spp.gov.cn 官方域名"
                       "还必须显式 confirm_unofficial=true。正文必须是保留第X条结构的完整 Markdown，不得提交网页 HTML。"
                       "可同时提交约150字中文 summary；它会在预检阶段经过与 submit_agent_summaries 相同的质量检查，"
                       "并在确认入库后随条文一并嵌入。未提交时不会自动生成，入库结果会提示后续补写。",
        "inputSchema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "法规全称"},
            "short_title": {"type": "string", "description": "简称（可选）"},
            "issuing_authority": {"type": "string", "description": "制定机关"},
            "passed_date": {"type": "string", "description": "通过日期 YYYY-MM-DD"},
            "revision_dates": {"type": "array", "description": "历次修订，可传 YYYY-MM-DD 或 {date,label}",
                               "items": {"type": ["string", "object"]}},
            "effective_date": {"type": "string", "description": "施行日期 YYYY-MM-DD"},
            "legal_level": {"type": "string", "description": "效力位阶"},
            "document_number": {"type": "string", "description": "文号"},
            "source_url": {"type": "string", "description": "官方原文 HTTPS URL"},
            "fetched_at": {"type": "string", "description": "抓取时间（可选）"},
            "version_label": {"type": "string", "description": "引注版本，如“2025年修订”"},
            "validity_status": {"type": "string", "enum": ["尚未施行", "现行有效", "已修订", "已废止"],
                                "default": "现行有效"},
            "body_markdown": {"type": "string", "description": "已核对的完整法规正文 Markdown"},
            "summary": {"type": "string", "description": "可选：约150字中文检索摘要；随法规预检、确认并嵌入"},
            "confirm": {"type": "boolean", "default": False,
                        "description": "false=只预览不落盘；用户确认后才可 true"},
            "confirmation_token": {"type": "string", "description": "预览返回的确认令牌"},
            "confirm_unofficial": {"type": "boolean", "default": False,
                                   "description": "非官方白名单 URL 的二次确认"}},
            "required": ["title", "issuing_authority", "source_url", "body_markdown"]},
    },
    {
        "name": "pending_wiki_updates",
        "description": "拉取服务器已算好的「待处理综合页更新」清单——最近深索/新增的文献可能影响哪些既有 wiki 页。"
                       "深索一批文献后、或想主动维护 wiki 时**先调它**，直接拿到受影响页清单（无需自己对每篇跑 "
                       "propose_wiki_updates），再逐页处理；有 next_offset 时必须继续翻页，直到全部清零。",
        "inputSchema": {"type": "object", "properties": {
            "offset": {"type": "integer", "default": 0, "description": "分页偏移"},
            "limit": {"type": "integer", "default": 30, "description": "每页数量（1-100）"}}},
    },
    # ── 跨 agent 无缝衔接：项目记忆读/写（不依赖 agent 恰好有本地文件读写习惯）──
    {
        "name": "read_project_memory",
        "description": "读用户的**项目记忆**。它是换任何 AI 助手都共享的本地文件，按四类分区存放："
                       "项目记忆.md（长期偏好/固定规则/当前在做/各主题一行状态）、工具经验/<子域>.md（与研究题目无关的作业经验，一子域一文件）、"
                       "主题档案/<主题名>.md（某一个研究主题的结论与待核项）、变更日志.md（流水账）。"
                       "**每次任务开工前必须先调用一次本工具**（默认 scope=\"core\"）；在此之前，服务器会拒绝其他 PaperPiggy 工具调用。"
                       "调用一次 scope=\"core\" 即视为已读、立即放行——**主题档案不读也能开工**，这是刻意的：用户要求"
                       "「旧结论作废、从头重来」时，不取旧主题档案，它就物理上进不了你的上下文。"
                       "initialize 只内联启动快照，不能替代本次读取。",
        "inputSchema": {"type": "object", "properties": {
            "scope": {"type": "string", "default": "core",
                      "description": "core（默认）=项目记忆.md 全文 + 工具经验各子域的**索引**（子域名/何时该读/字数）+ 主题档案的**目录清单**（文件名/状态/字数/修改日期）——后两者都不含正文；"
                                     "tools:<子域>=只读某一份工具经验子域正文（索引里的名字照抄，「何时该读」对上了才取）；tools=只重列一次索引；"
                                     "topic:<主题名>=只读某一份主题档案正文（清单里的名字照抄）；all=全部内容，仅维护类任务用。"},
            "part": {"type": "integer", "default": 1,
                     "description": "分段序号。返回体超过 15000 字时会分段，尾部会告诉你还剩几段、下一段传几。"},
            "space": {"type": "string",
                      "description": "可选空间代号（如 default / tech / life）。传入空间代号读 core/all 时会一步完成切换会话空间、读取该空间记忆并打开该空间权限闸门。"}}},
    },
    {
        "name": "append_project_memory",
        "description": "把一条长期信息追加进项目记忆。**先想清楚写哪一区**——写错地方会被拒绝，不是提醒：\n"
                       "· target=\"core\"（默认）：长期偏好、固定规则、已定决策、各主题一行状态。单条 ≤600 字、全文 ≤3 万字，超了写不进去。\n"
                       "· target=\"tools:<子域>\"：与研究题目无关的作业经验（DOCX 生成链、检索方法、某工具的坑）。判据=换个题目还用得上。"
                       "**一个作业子域一份文件**，子域名照抄 core 视图里的工具经验索引；新子域会查重。"
                       "光写 target=\"tools\" 也收，但会落进「未归类」等着维护时分流。\n"
                       "· target=\"topic:<主题名>\"：**某一个研究主题**的结论、材料判断、待核项。"
                       "一个研究主题只有一个档案——新建时会查重，撞了会被退回既有那份。档案不存在则自动新建并写入状态行。\n"
                       "· target=\"log\"：历史流水账（变更日志.md）。\n"
                       "任务产生新的长期信息时结束前必须调用；若也写入了 Agent 自己的 auto memory，必须把同一实质内容同步到这里。"
                       "纯追加、不覆盖已有内容。",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "description": "要记住的一条内容。只在 target=topic 且单纯改状态时可以省略。"},
            "target": {"type": "string", "default": "core",
                       "description": "core（默认）/ tools:<子域> / topic:<主题名> / log。见上面的分区判据。"},
            "status": {"type": "string",
                       "description": "只在 target=\"topic:<主题名>\" 时有效：顺带把该档案的状态行改成 进行中 / 已完成 / 已作废。"},
            "request_id": {"type": "string",
                           "description": "可选幂等请求 id；重试同一 request_id 不会重复追加。"},
            "space": {"type": "string", "description": "可选空间代号（默认当前活跃空间）"}}},
    },
    {
        "name": "set_memory_topic_status",
        "description": "只改某份**主题档案**首部的状态行，不追加正文（改一行不必重发全文）。"
                       "状态只能是 进行中 / 已完成 / 已作废；建议一并写 reason，日后回看才知道为什么作废。"
                       "档案不存在时不会顺手新建——建档案请走 append_project_memory(target=\"topic:<主题名>\")，那条路上有查重闸。",
        "inputSchema": {"type": "object", "properties": {
            "topic": {"type": "string", "description": "主题名（照抄 read_project_memory 的主题档案清单）"},
            "status": {"type": "string", "enum": ["进行中", "已完成", "已作废"], "description": "新状态"},
            "reason": {"type": "string", "description": "改成该状态的理由，可选（作废时强烈建议写）"},
            "space": {"type": "string", "description": "可选空间代号（默认当前活跃空间）"}},
            "required": ["topic", "status"]},
    },
    # ── 轻量结构化研究矩阵表（.table.json，支持局部增改与 Word 三线表/CSV 导出）──
    {
        "name": "table_create",
        "description": "新建或演进一张结构化研究矩阵表（存为 `0_Agent交付物/` 或 `0_Agent资料库/研究表格/` 下的 `*.table.json`）。"
                       "适合裁判文书编码、跨国制度对比、修法沿革或文献—证据大表，避免大 Markdown 表格反复整表重写。",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string", "description": "表格相对路径（如 `研究表格/附条件不起诉编码.table.json` 或 `<主题>/矩阵.table.json`）"},
            "title": {"type": "string", "description": "表格标题（导出 Word/Markdown 时作表题）"},
            "description": {"type": "string", "description": "编码口径或制表说明（可选）"},
            "columns": {"type": "array", "description": "列定义数组", "items": {"type": "object", "properties": {
                "id": {"type": "string", "description": "列标识（英文/中文简短键名）"},
                "name": {"type": "string", "description": "展示列名"},
                "type": {"type": "string", "enum": ["text", "select", "number", "date", "boolean", "paper_key", "printed_page"], "default": "text"},
                "options": {"type": "array", "items": {"type": "string"}, "description": "type=select 时的合法枚举值"},
                "unit": {"type": "string", "description": "单位（如 月 / 篇 / %）"},
                "required": {"type": "boolean", "default": False},
            }, "required": ["id"]}},
            "if_revision": {"type": "integer", "description": "演进已有表格列定义时的乐观锁 revision"},
            "request_id": {"type": "string", "description": "可选幂等请求 id"},
            "space": {"type": "string", "description": "可选工作空间代号（默认当前活跃空间）"},
        }, "required": ["path", "columns"]},
    },
    {
        "name": "table_query",
        "description": "查询研究矩阵表：不传 path 时列出当前全部 `.table.json` 清单与行数/revision；传 path 时返回列定义、当前 revision 与筛选排序后的行。",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string", "description": "表格路径（可选；省略时列出全部表格）"},
            "filters": {"type": "array", "description": "条件列表：{column, equals, contains, in, gt, lt, is_empty}", "items": {"type": "object"}},
            "sort_by": {"type": "string", "description": "按某列 id 排序"},
            "desc": {"type": "boolean", "default": False},
            "offset": {"type": "integer", "default": 0},
            "limit": {"type": "integer", "default": 100},
            "space": {"type": "string", "description": "可选工作空间代号（默认当前活跃空间）"},
        }},
    },
    {
        "name": "table_upsert",
        "description": "向研究矩阵表批量新增或按主键列更新若干行（只修改涉及行并自动递增 revision，支持 paper_key 库内文献校验与乐观并发锁）。",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string", "description": "表格路径"},
            "rows": {"type": "array", "description": "行对象数组；每行可直接写列名键，或写 {row_id?, cells: {...}}", "items": {"type": "object"}},
            "key_column": {"type": "string", "description": "按该列值匹配已有行作更新；未命中则新增"},
            "if_revision": {"type": "integer", "description": "可选乐观锁版本号；不匹配返回冲突"},
            "allow_external_keys": {"type": "boolean", "default": False, "description": "paper_key 列是否允许填库外文献说明"},
            "request_id": {"type": "string", "description": "可选幂等请求 id"},
            "space": {"type": "string", "description": "可选工作空间代号（默认当前活跃空间）"},
        }, "required": ["path", "rows"]},
    },
    {
        "name": "table_patch",
        "description": "按 row_id 精确修补研究矩阵表中的局部单元格（如补全待核样本的少数列）。",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string", "description": "表格路径"},
            "patches": {"type": "array", "items": {"type": "object", "properties": {
                "row_id": {"type": "string"},
                "cells": {"type": "object"},
            }, "required": ["row_id", "cells"]}},
            "if_revision": {"type": "integer", "description": "可选乐观锁版本号"},
            "allow_external_keys": {"type": "boolean", "default": False},
            "request_id": {"type": "string"},
            "space": {"type": "string", "description": "可选工作空间代号（默认当前活跃空间）"},
        }, "required": ["path", "patches"]},
    },
    {
        "name": "table_export",
        "description": "把结构化研究矩阵表导出为成品文件：csv（带 UTF-8 BOM 方便 Excel 打开）、docx（自动把 paper_key 展开为作者/题名并生成 Word 标准三线表）或 md。",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string", "description": "源 `.table.json` 路径"},
            "format": {"type": "string", "enum": ["csv", "docx", "md"], "default": "csv"},
            "out_path": {"type": "string", "description": "可选导出目标路径；默认与源表同目录同名换扩展名"},
            "space": {"type": "string", "description": "可选工作空间代号（默认当前活跃空间）"},
        }, "required": ["path"]},
    },
    # ── 波次 2B 新增 7 个高凝聚力工具 ──
    {
        "name": "set_page_override",
        "description": "设置、查询或清除某篇 PDF 文献的已核准期刊印刷页码覆盖（持久化写入 pagemap_overrides.json，优先级高于自动检测与网络首发标记）。"
                       "支持逐页映射（{\"1\": 65, \"2\": 66}）、固定偏移（{\"offset\": 64}）或首页锚定（{\"start_pdf\": 1, \"start_printed\": 65}）。",
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["set", "get", "list", "clear"], "default": "set",
                       "description": "set=设置覆盖（默认）/ get=查询单篇 / list=列出全部覆盖 / clear=清除覆盖"},
            "key": {"type": "string", "description": "文献 key（action 为 set / get / clear 时必填）"},
            "page_map": {"type": "object",
                         "description": "action='set' 时必填：页码覆盖规则字典，如 {\"1\": 65}、{\"offset\": 64} 或 {\"start_pdf\": 1, \"start_printed\": 65}"},
            "note": {"type": "string", "description": "人工核准说明（可选）"},
        }},
    },
    {
        "name": "render_source_page",
        "description": "将知识库中某篇 PDF 的指定顺序页渲染为 PNG 图片，返回本机临时图片路径与像素尺寸，供 Agent 读图核验伪文本层、扫描件、图表或期刊印刷页码。"
                       "纯只读，绝不修改原 PDF。",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string", "description": "PDF 文献 key（来自 search_localkb / list_sources）"},
            "pdf_page": {"type": "integer", "description": "PDF 顺序页号（从 1 开始）"},
            "dpi": {"type": "integer", "default": 160, "description": "渲染清晰度 DPI（默认 160，上限 300）"},
        }, "required": ["key", "pdf_page"]},
    },
    {
        "name": "compact_project_memory",
        "description": "受保护的零丢失项目记忆搬迁与压缩：自动对整个记忆目录做全量备份，再把指定条目从源区搬迁至目标区（如 core → log 或 core → topic:<主题名>），"
                       "并执行字符与条数守恒校验，绝不静默删字。支持 dry_run=true 先预演。",
        "inputSchema": {"type": "object", "properties": {
            "source": {"type": "string", "default": "core",
                       "description": "源记忆区，支持 core 或 tools:<子域>"},
            "target": {"type": "string", "default": "log",
                       "description": "目标记忆区，支持 log / topic:<主题名> / tools:<子域>"},
            "entry_snippets": {"type": "array", "items": {"type": "string"},
                               "description": "待搬迁条目的唯一文本片段列表（必填，每条须在源文件中唯一命中）"},
            "summary_pointer": {"type": "string", "default": "",
                                "description": "留在源区的简短指针说明（可选）"},
            "dry_run": {"type": "boolean", "default": False,
                        "description": "true=只预演不写盘；false=备份并执行搬迁与守恒校验"},
            "space": {"type": "string", "description": "可选源空间代号（默认当前活跃空间）"},
            "dst_space": {"type": "string", "description": "可选目标空间代号（跨空间搬迁时可设 target=\"core\" 并执行双边守恒与双边回滚）"},
        }, "required": ["entry_snippets"]},
    },
    {
        "name": "audit_draft",
        "description": "运行三层学术文稿体检门控（draft_gate），对本地 .docx / .md / .txt 文稿做只读硬体例与正文污染检查："
                       "检测 PaperPiggy 内部 key 与跳页链接泄露、Markdown 残留、DOCX 脚注完整性、占位词/作业过程污染及学科体例红线。绝不修改原稿。",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string", "description": "待体检文稿（.docx / .md / .txt）的本机绝对路径"},
            "mode": {"type": "string", "enum": ["draft", "submission"], "default": "draft",
                     "description": "draft=初稿模式（占位词告警不拦截）/ submission=投稿模式（占位词硬拦截）"},
            "profile": {"type": "string", "enum": ["general", "cn-law", "cn-law-strict", "en-journal"], "default": "general",
                        "description": "学科体例档位"},
            "custom_rules": {"type": "object", "description": "可选自定义规则覆盖字典"},
        }, "required": ["path"]},
    },
    {
        "name": "docx_toolkit",
        "description": "学术 DOCX 全流程工具箱：支持多章节 Markdown 拼接（assemble）、范本样式体检（inspect）、按范本构建带脚注/尾注稿件（build）、"
                       "四层双盲匿名深清（anonymize）、英文 Word 排版坑清理（clean_en）、选择性接受修订（accept_revisions）、"
                       "DOCX 导出 PDF（convert_pdf，Word/WPS COM 优先含僵尸进程清理、失败自动降级纯 ASCII 短路径 LibreOffice）、"
                       "PDF 关键页渲染为 PNG 供视觉复核（render_pdf）、"
                       "批注五处彻底清理（strip_comments）、安全写入修订痕迹与原文反向重建防篡改验收（track_changes / verify_track_changes）、"
                       "错位注码移回标点前（move_note_refs）以及导出 PDF 脚注一致性核验（verify_pdf）。"
                       "所有写操作均输出至新文件，绝不覆盖原稿。",
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string",
                       "enum": ["assemble", "inspect", "build", "anonymize", "clean_en", "accept_revisions",
                                "verify_pdf", "render_pdf", "convert_pdf", "strip_comments", "track_changes",
                                "verify_track_changes", "move_note_refs"],
                       "description": "操作类型"},
            "inputs": {"type": "array", "items": {"type": "string"}, "description": "assemble：按顺序拼接的 Markdown 路径列表"},
            "output_path": {"type": "string", "description": "assemble：合并输出 Markdown 路径（可选）"},
            "docx_path": {"type": "string", "description": "inspect / verify_pdf / convert_pdf：目标 .docx 绝对路径"},
            "md_path": {"type": "string", "description": "build：源 Markdown 绝对路径"},
            "src_docx": {"type": "string", "description": "anonymize / clean_en / accept_revisions / strip_comments / track_changes / move_note_refs：源 .docx 绝对路径"},
            "out_docx": {"type": "string", "description": "build / anonymize / clean_en / accept_revisions / strip_comments / track_changes / move_note_refs：输出新 .docx 绝对路径"},
            "template_docx": {"type": "string", "description": "build：可选 Word 范本 .docx 路径"},
            "pdf_path": {"type": "string", "description": "verify_pdf / render_pdf / convert_pdf：导出或待渲染 PDF 绝对路径"},
            "out_dir": {"type": "string", "description": "render_pdf：渲染 PNG 图片的输出目录绝对路径"},
            "pages": {"type": "array", "items": {"type": "integer"}, "description": "render_pdf：可选页码列表（从 1 开始；省略时渲染全部页）"},
            "dpi": {"type": "integer", "default": 150, "description": "render_pdf：渲染清晰度 DPI（默认 150）"},
            "title": {"type": "string", "description": "build：标题（可选）"},
            "author": {"type": "string", "description": "build / track_changes：作者或修订署名（可选）"},
            "abstract": {"type": "string", "description": "build：摘要（可选）"},
            "keywords": {"type": "string", "description": "build：关键词（可选）"},
            "note_mode": {"type": "string", "enum": ["footnote", "endnote"], "default": "footnote",
                          "description": "build：脚注或尾注模式"},
            "run_gate": {"type": "boolean", "default": False, "description": "build：构建后是否连带运行 draft_gate 体检"},
            "gate_profile": {"type": "string", "enum": ["general", "cn-law", "cn-law-strict", "en-journal"], "default": "general",
                             "description": "build：run_gate=true 时的体例档位"},
            "author_alias": {"type": "string", "default": "作者", "description": "anonymize：作者匿名替身词"},
            "extra_sensitive_terms": {"type": "array", "items": {"type": "string"}, "description": "anonymize：额外脱敏词列表"},
            "keep_insertions": {"type": "boolean", "default": True, "description": "accept_revisions：是否保留插入修订"},
            "probe_len": {"type": "integer", "default": 16, "description": "verify_pdf：脚注正文比对探针长度"},
            "with_markup": {"type": "boolean", "default": False, "description": "convert_pdf：Word/WPS COM 导出时是否保留修订标记（Item=7）"},
            "prefer": {"type": "string", "enum": ["auto", "word_com", "libreoffice"], "default": "auto",
                       "description": "convert_pdf：导出引擎优先级"},
            "replacements": {"type": "array", "items": {"type": "object"}, "description": "track_changes：替换列表 [{old, new}]"},
            "target": {"type": "string", "enum": ["body", "footnotes", "endnotes", "all"], "default": "body",
                       "description": "track_changes：修订作用范围（默认 body；可选 footnotes / endnotes / all）"},
            "orig_docx": {"type": "string", "description": "verify_track_changes：原稿 .docx 路径"},
            "tracked_docx": {"type": "string", "description": "verify_track_changes：带修订 .docx 路径"},
            "expected_sha256": {"type": "string", "description": "可选防覆写守卫：目标已存在且哈希不符时拒绝覆盖"},
        }, "required": ["action"]},
    },
    {
        "name": "zotero_live_citations",
        "description": "Zotero Word 活引注域操作工具（check / export / diff / insert / convert_footnotes / refresh_http / unify_punctuation / unstick）。"
                       "【重要约束】只读核对（check / export / diff）与温和解堵卡住的 Zotero 弹窗（unstick）随时可用；"
                       "写入与刷新类操作（insert / convert_footnotes / refresh_http / unify_punctuation）仅在用户明确点名要求操作 Zotero 活引注域时启用，"
                       "一律写入新的 out_docx 副本、绝不覆盖原稿；"
                       "refresh_http 全平台支持直连本机运行中的 Zotero 本体 HTTP 接口刷新引注域。",
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string",
                       "enum": ["check", "export", "diff", "insert", "convert_footnotes", "refresh_http", "unify_punctuation", "unstick"],
                       "description": "操作类型：只读核对(check/export/diff)、弹窗解堵(unstick) 或 受控写入刷新(insert/convert_footnotes/refresh_http/unify_punctuation)"},
            "docx_path": {"type": "string", "description": "check / export：待核查 .docx 绝对路径"},
            "note_kind": {"type": "string", "enum": ["footnote", "endnote"], "default": "footnote",
                          "description": "export：导出脚注或尾注"},
            "before_docx": {"type": "string", "description": "diff：修改前 .docx 绝对路径"},
            "after_docx": {"type": "string", "description": "diff：修改后 .docx 绝对路径"},
            "src_docx": {"type": "string", "description": "写入/刷新类：源 .docx 绝对路径（绝不被覆盖）"},
            "out_docx": {"type": "string", "description": "写入/刷新类：输出新 .docx 绝对路径"},
            "specs": {"type": ["array", "object"], "description": "insert：活引注域注入规格（列表或含 mode/items/library_id 的对象）"},
            "mapping": {"type": "object", "description": "convert_footnotes：纯文本脚注到 Zotero 条目映射字典（{\"1\": [...]} 或 {\"notes\": {...}, \"rebuild\": {...}, \"library_id\": \"...\"}）"},
            "zotero_api": {"type": "string", "description": "可选：Zotero 本地 HTTP 地址"},
            "require_pref": {"type": "boolean", "default": True, "description": "insert：是否要求源文档已有 ZOTERO_PREF"},
            "strict_verbatim": {"type": "boolean", "default": True, "description": "convert_footnotes：是否严格保留原脚注非引注文字"},
            "timeout": {"type": "number", "default": 30.0, "description": "refresh_http：请求 Zotero 超时秒数"},
            "raise_on_active_fields": {"type": "boolean", "default": False,
                                       "description": "unify_punctuation：含活跃 Zotero 域时是否报错拒改"},
        }, "required": ["action"]},
    },
    {
        "name": "list_journal_catalogs",
        "description": "查询当前学科各客观期刊目录（三大刊、CLSCI、CSSCI、SSCI、TSSCI 等）的届期版本、官方来源与检查日期，透明核验期刊评价依据。只读。",
        "inputSchema": {"type": "object", "properties": {
            "discipline": {"type": "string", "description": "可选学科代码（如 law / law_personal）；留空默认当前学科"},
        }},
    },
    # ── 多空间分区管理与受控空间自整理工具 ──
    {
        "name": "list_spaces",
        "description": "列出 PaperPiggy 全部工作空间（含当前会话活跃空间、权限策略 kb_policy、目录路径及 4 套一键新建模板）。可在读取项目记忆前调用。",
        "inputSchema": {"type": "object", "properties": {
            "include_archived": {"type": "boolean", "default": False, "description": "是否包含已归档空间"},
        }},
    },
    {
        "name": "create_space",
        "description": "按内置模板在 spaces/<space_id>/ 下新建一个独立工作空间（含独立记忆、技能、定时任务与交付物，默认不挂载学术库写入权限）。可在读取项目记忆前调用。",
        "inputSchema": {"type": "object", "properties": {
            "space_id": {"type": "string", "description": "空间英文代号（小写字母/数字/下划线/短横线，如 tech / life / bro_thesis）"},
            "name": {"type": "string", "description": "空间中文显示名称（如 个人生活与财务 / 技术与工程）"},
            "template": {"type": "string", "enum": ["tech", "life", "topic", "blank"], "default": "blank",
                         "description": "内置模板：tech（技术与工程）/ life（个人生活与财务）/ topic（独立课题·强隔离）/ blank（通用空白）"},
            "description": {"type": "string", "description": "空间定位说明（可选）"},
            "strict_isolation": {"type": "boolean", "description": "是否开启强隔离（topic 模板默认 true）"},
        }, "required": ["space_id", "name"]},
    },
    {
        "name": "switch_space",
        "description": "切换当前 MCP 会话的活跃空间（仅影响本会话，不影响并发的其他对话或后台定时任务）。切到新空间后若尚未读取该空间记忆，需调用 read_project_memory(space=...) 开闸。",
        "inputSchema": {"type": "object", "properties": {
            "space": {"type": "string", "description": "目标空间代号（如 default / tech / life）或中文显示名"},
        }, "required": ["space"]},
    },
    {
        "name": "sync_memory_topic_index",
        "description": "Tier 1 安全自动整理：比对磁盘 主题档案/ 与 项目记忆.md 索引行，自动备份后幂等补齐漏登主题（兼容「各主题状态」与「各主题档案」标题），绝不删既有行。",
        "inputSchema": {"type": "object", "properties": {
            "space": {"type": "string", "description": "可选空间代号（默认当前活跃空间）"},
            "dry_run": {"type": "boolean", "default": False, "description": "true=只预演不写盘"},
        }},
    },
    {
        "name": "migrate_space_assets",
        "description": "Tier 2 受控跨空间原子搬迁：先以 dry_run=true 出具《空间整理建议单》与共享工具/活跃外部定时任务断链预检（策略A默认保护共享工具并锁定被活跃定时任务硬引用的脚本与交付目录），经用户确认后传 dry_run=false, confirm=true 执行双边快照、双边字符守恒记忆搬迁、SHA-256 核对文件归档与失败双边回滚。",
        "inputSchema": {"type": "object", "properties": {
            "src_space": {"type": "string", "default": "default", "description": "源空间代号"},
            "dst_space": {"type": "string", "description": "目标空间代号"},
            "memory_snippets": {"type": "array", "items": {"type": "string"}, "description": "待搬迁项目记忆条目的唯一文本片段列表"},
            "memory_target": {"type": "string", "default": "core", "description": "写入目标空间的记忆区（默认 core）"},
            "summary_pointer": {"type": "string", "default": "", "description": "可选留在源空间记忆的一行指针说明"},
            "skills": {"type": "array", "items": {"type": "string"}, "description": "待搬迁技能文件名列表（如 理财通助手.md）"},
            "tools": {"type": "array", "items": {"type": "string"}, "description": "待搬迁工具脚本名列表"},
            "tasks": {"type": "array", "items": {"type": "string"}, "description": "待搬迁定时任务目录名列表"},
            "outputs": {"type": "array", "items": {"type": "string"}, "description": "待搬迁交付物子目录名列表"},
            "create_if_missing": {"type": "object", "description": "若目标空间尚不存在，可传 {name, template, description} 一并创建"},
            "allow_locked": {"type": "boolean", "default": False, "description": "默认 false（策略A：锁定活跃外部定时任务硬引用路径）；仅在用户确认同步更新调度器后可设 true"},
            "allow_shared": {"type": "boolean", "default": False, "description": "默认 false（保留跨空间共享基础设施不拆离）"},
            "dry_run": {"type": "boolean", "default": True, "description": "默认 true 只预演并输出《空间整理建议单》与外部调度器改造清单"},
            "confirm": {"type": "boolean", "default": False, "description": "dry_run=false 时必须显式传 true 才执行真实写入"},
        }, "required": ["dst_space"]},
    },
]

# MCP 2025-06-18 工具契约元数据。旧版 2024-11-05 客户端会由 tools_for_protocol()
# 得到只含 name/description/inputSchema 的兼容视图，不会看到它不认识的新字段。
_TOOL_TITLES = {
    "search_localkb": "检索本地知识库",
    "list_kb_categories": "列出知识库分类",
    "resolve_page": "解析印刷页码",
    "build_digest": "生成资料汇编",
    "research_outline": "生成研究大纲",
    "suggest_new_sources": "建议补充文献",
    "check_duplicates": "外部题录查重",
    "export_disclosure": "生成 AI 使用声明",
    "localkb_status": "查看知识库状态",
    "list_workflows": "列出研究工作流",
    "read_workflow": "读取研究工作流",
    "maintenance_audit": "全量维护审计",
    "get_template_upgrade_diff": "查看模板升级差异",
    "merge_template_upgrade": "合并模板升级",
    "submit_agent_summaries": "提交 Agent 检索摘要",
    "resolve_wiki_suggestion": "记录 Wiki 建议处理结果",
    "deep_status": "查看深索状态",
    "deep_index": "执行全文深索",
    "localkb_build": "构建知识库索引",
    "save_synthesis": "保存综合结论",
    "list_wiki": "列出 Wiki 综合页",
    "get_wiki_page": "读取 Wiki 综合页",
    "read_source": "读取文献原文",
    "list_sources": "列出文献题录",
    "mark_stale": "标记综合页过时状态",
    "get_backlinks": "查询来源与页面反链",
    "update_wiki_page": "建立或更新 Wiki 综合页",
    "set_wiki_theme": "设置 Wiki 研究主题",
    "set_wiki_links": "维护 Wiki 页面互链",
    "lint_wiki": "检查 Wiki 健康状态",
    "propose_wiki_updates": "分析文献影响页面",
    "format_citation": "格式化页级引注",
    "get_source_meta": "读取文献完整题录",
    "similar_sources": "查找相似文献",
    "whats_new": "查看近期新增文献",
    "add_source": "添加全文来源",
    "add_statute": "添加法规原文",
    "pending_wiki_updates": "列出待处理 Wiki 更新",
    "read_project_memory": "读取项目记忆",
    "append_project_memory": "追加项目记忆",
    "set_memory_topic_status": "设置主题档案状态",
    "table_create": "新建或演进研究矩阵表",
    "table_query": "查询结构化研究矩阵表",
    "table_upsert": "增改研究矩阵表行数据",
    "table_patch": "修补研究矩阵表单元格",
    "table_export": "导出研究表格为CSV/三线表DOCX",
    "set_page_override": "管理印刷页码覆盖",
    "render_source_page": "渲染PDF原页为图片",
    "compact_project_memory": "压缩搬迁项目记忆",
    "audit_draft": "学术文稿质量体检",
    "docx_toolkit": "学术DOCX排版与核验工具箱",
    "zotero_live_citations": "Zotero活引注域操作",
    "list_journal_catalogs": "查询客观期刊目录版本",
    "list_spaces": "列出多工作空间与模板",
    "create_space": "按模板新建工作空间",
    "switch_space": "切换本会话活跃空间",
    "sync_memory_topic_index": "补齐主题档案索引",
    "migrate_space_assets": "受控跨空间原子搬迁",
}

_WRITE_TOOLS = {
    "build_digest", "research_outline", "merge_template_upgrade",
    "submit_agent_summaries", "resolve_wiki_suggestion", "deep_index", "localkb_build",
    "save_synthesis", "mark_stale", "update_wiki_page", "set_wiki_theme",
    "set_wiki_links", "add_source", "add_statute", "append_project_memory",
    "set_memory_topic_status", "table_create", "table_upsert", "table_patch", "table_export",
    "set_page_override", "compact_project_memory", "docx_toolkit", "zotero_live_citations",
    "create_space", "sync_memory_topic_index", "migrate_space_assets",
}
_IDEMPOTENT_WRITE_TOOLS = {
    "mark_stale", "set_wiki_theme", "set_memory_topic_status",
    "set_page_override", "sync_memory_topic_index",
}

_OUTPUT_SCHEMAS = {
    "search_localkb": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "mode": {"type": ["string", "null"]},
            "took_ms": {"type": ["number", "null"]},
            "results": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["query", "results"],
    },
    "list_wiki": {
        "type": "object",
        "properties": {
            "total": {"type": "integer"},
            "offset": {"type": "integer"},
            "pages": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["total", "offset", "pages"],
    },
    "list_sources": {
        "type": "object",
        "properties": {
            "total": {"type": "integer"},
            "offset": {"type": "integer"},
            "papers": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["total", "offset", "papers"],
    },
    "get_source_meta": {"type": "object"},
    "whats_new": {"type": "object"},
}

for _tool in TOOLS:
    _name = _tool["name"]
    _readonly = _name not in _WRITE_TOOLS
    _tool["title"] = _TOOL_TITLES[_name]
    _tool["annotations"] = {
        "readOnlyHint": _readonly,
        "destructiveHint": False,
        "idempotentHint": _readonly or _name in _IDEMPOTENT_WRITE_TOOLS,
        "openWorldHint": False,
    }
    if _name in _OUTPUT_SCHEMAS:
        _tool["outputSchema"] = _OUTPUT_SCHEMAS[_name]


def tools_for_protocol(protocol_version):
    """按 initialize 协商结果返回严格兼容的工具清单。"""
    if protocol_version in STRUCTURED_PROTOCOLS:
        return TOOLS
    legacy_fields = {"name", "description", "inputSchema"}
    return [{k: v for k, v in tool.items() if k in legacy_fields} for tool in TOOLS]


def _structured_fallback(name, args, text):
    """新协议下为无命中/不可用等文本结果补一个符合 outputSchema 的空结构。"""
    if name == "search_localkb":
        return {"query": str(args.get("query") or ""), "mode": None,
                "took_ms": None, "results": []}
    if name == "list_wiki":
        return {"total": 0, "offset": int(args.get("offset", 0) or 0), "pages": []}
    if name == "list_sources":
        return {"total": 0, "offset": int(args.get("offset", 0) or 0), "papers": []}
    if name == "get_source_meta":
        return {"ok": False, "key": str(args.get("key") or ""), "message": str(text)}
    if name == "whats_new":
        return {"days": int(args.get("days", 7) or 7),
                "new_papers": [], "affected_pages": []}
    return None


def _validate_json_value(value, schema, path="arguments"):
    """覆盖当前工具 schema 所用子集的无依赖 JSON Schema 校验（支持联合类型如 ['string', 'object']）。"""
    if not isinstance(schema, dict):
        return
    expected = schema.get("type")
    checks = {
        "object": lambda x: isinstance(x, dict),
        "array": lambda x: isinstance(x, list),
        "string": lambda x: isinstance(x, str),
        "integer": lambda x: isinstance(x, int) and not isinstance(x, bool),
        "number": lambda x: isinstance(x, (int, float)) and not isinstance(x, bool),
        "boolean": lambda x: isinstance(x, bool),
        "null": lambda x: x is None,
    }
    if isinstance(expected, list):
        valid_types = [t for t in expected if t in checks]
        if valid_types and not any(checks[t](value) for t in valid_types):
            raise ValueError(f"{path} 类型错误：应为 {' 或 '.join(valid_types)}")
    elif expected in checks and not checks[expected](value):
        raise ValueError(f"{path} 类型错误：应为 {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} 取值无效：应为 {schema['enum']}")
    is_obj = expected == "object" or (isinstance(expected, list) and "object" in expected)
    if is_obj and isinstance(value, dict):
        required = schema.get("required") or []
        missing = [key for key in required if key not in value]
        if missing:
            raise ValueError(f"{path} 缺少必填参数：" + "、".join(missing))
        properties = schema.get("properties") or {}
        for key, child in properties.items():
            if key in value:
                _validate_json_value(value[key], child, f"{path}.{key}")
    is_arr = expected == "array" or (isinstance(expected, list) and "array" in expected)
    if is_arr and isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            _validate_json_value(item, schema["items"], f"{path}[{index}]")

# ══ MCP resources：把 schema / 索引 / 页面暴露成资源，agent 可直接读 ══
RESOURCES = [
    {"uri": "localkb://browser", "name": "专用浏览器连接配置",
     "description": "只读发现实际 endpoint、浏览器程序、资料目录、端口、startup_page（启动主页）与 allow_agent_launch（是否允许 Agent 后台静默拉起）状态；不启动或聚焦。浏览器工具与后台自动化必须读取此处，不得写死端口。",
     "mimeType": "application/json"},
    {"uri": "localkb://schema", "name": "WIKI.md — 综合层结构约定",
     "description": "gist 第 3 层 schema：页种、每页结构、写回纪律、检索表现。写回前请读。",
     "mimeType": "text/markdown"},
    {"uri": "localkb://index", "name": "综合层索引",
     "description": "所有 wiki 页的清单（id/kind/title/来源数/是否过时/是否 agent 写回）。",
     "mimeType": "application/json"},
    {"uri": "localkb://lint", "name": "综合层体检报告",
     "description": "当前的孤儿页 / 过时页 / 断链 / 无来源页 / 缺失概念页。",
     "mimeType": "application/json"},
    {"uri": "localkb://memory", "name": "项目记忆 — core 视图",
     "description": "用户是谁/偏好/已定决策/当前在做 + 工具经验子域索引 + 主题档案清单（两者都不含正文）。"
                    "换任何 AI 助手都读这份接上之前的工作；主题正文用 read_project_memory(scope=\"topic:<主题名>\") 单独取。",
     "mimeType": "text/markdown"},
    {"uri": "localkb://spaces", "name": "多工作空间注册表与模板",
     "description": "列出当前所有已创建的工作空间、权限边界（kb_policy）与 4 套内置空间模板（只读）。",
     "mimeType": "application/json"},
]

# EN-M4：resource template 声明。read_resource 早就实现了 localkb://page/{id}，
# 但从未在任何 list 里声明——agent 根本发现不了这条路。按 MCP 规范走
# resources/templates/list（老客户端不调这个方法，无破坏性）。
RESOURCE_TEMPLATES = [
    {"uriTemplate": "localkb://page/{id}", "name": "某个 wiki 综合页正文",
     "description": "按页 id 直读综合页 markdown（id 来自 list_wiki 或 localkb://index）。",
     "mimeType": "text/markdown"},
    {"uriTemplate": "localkb://space/{space_id}/memory", "name": "指定空间的项目记忆 core 视图",
     "description": "按空间代号直读对应空间的 SPACE.md、项目记忆与索引，并打开该空间本会话记忆闸门。",
     "mimeType": "text/markdown"},
]

# ══ MCP prompts：把 gist 的三大操作做成斜杠命令 ══
PROMPTS = [
    {
        "name": "ingest-source",
        "description": "把一篇文献读进 wiki：读原文 → 看它影响哪些页 → 逐页更新 → 建互链（gist 的 Ingest）",
        "arguments": [{"name": "key", "description": "论文 key（可先用 list_sources 找）", "required": True}],
    },
    {
        "name": "lint-wiki",
        "description": "给综合层做体检并修复：孤儿页补互链、过时页重写、断链清理（gist 的 Lint）",
        "arguments": [],
    },
    {
        "name": "query-and-file",
        "description": "回答一个问题，并把好答案沉淀回 wiki，接进已有的知识图（gist 的 Query）",
        "arguments": [{"name": "question", "description": "研究问题", "required": True}],
    },
]


def prompt_text(name, args):
    a = args or {}
    if name == "ingest-source":
        k = a.get("key", "")
        return (f"请把论文 {k} 读进综合层，严格按下面的顺序：\n"
                f"1. read_source(key='{k}') 读原文（长文分页读完，别只读第一页）。\n"
                f"2. propose_wiki_updates(key='{k}') 看它影响了哪些既有页。\n"
                f"3. 对每个受影响页：结论仍成立就跳过；被这篇补充或挑战了，就 "
                f"update_wiki_page(mode='append') 并入并加 [n] 引注；被推翻了就 mark_stale 并写清理由。\n"
                f"4. 若这篇引出了新的实体（作者/机构/案件/制度）或新概念，用 update_wiki_page 建 entity/concept 页。\n"
                f"5. 用 set_wiki_links 把新页接进已有的图——别留孤儿页。\n"
                f"6. 更新 overview 总论页：这篇是强化了还是挑战了现有论点？\n"
                f"7. 最后把你做了什么、触及哪几页，简要报告给我。\n"
                f"gist 的经验是一篇源常触及 10-15 个页。只改一页通常说明你漏了。")
    if name == "lint-wiki":
        return ("请给综合层做一次体检并修复：\n"
                "1. lint_wiki() 拿到问题清单。\n"
                "2. 孤儿页：读它的内容，用 set_wiki_links 接到语义相关的页上。\n"
                "3. 断链：set_wiki_links(mode='remove') 清掉指向已删除页的链接。\n"
                "4. 过时页：read_source 读最新的相关文献，update_wiki_page 重写，再 mark_stale(stale=false)。\n"
                "5. 无来源页：补 sources，或告诉我它为什么该留着。\n"
                "6. 缺失概念页：用 update_wiki_page(kind='concept') 补上，并接进图。\n"
                "改完再跑一次 lint_wiki 确认。全程不要删除任何页——你没有删除权限，"
                "该删的页列给我，由我在应用里删。")
    if name == "query-and-file":
        q = a.get("question", "")
        return (f"请回答：{q}\n\n"
                f"步骤：\n"
                f"1. list_wiki() 看有没有现成的综合页已经回答过——有就直接读它（get_wiki_page），别重复造轮子。\n"
                f"2. search_localkb 检索证据；对关键的几篇 read_source 读原文，不要只凭片段下结论。\n"
                f"3. 写出带 [n] 引注的答案给我看。\n"
                f"4. 如果这个答案有长期价值，用 update_wiki_page 沉淀成一页（kind 自选），"
                f"并用 set_wiki_links 接进已有的知识图。\n"
                f"gist 的原则：好答案应该像导入的文献一样在知识库里复利，而不是消失在聊天记录里。")
    return f"未知 prompt：{name}"

def _err_of(resp):
    """把非 2xx 响应翻成人话。此前 search_localkb 直接 .json() 后读 results，
       服务端 503「索引未就绪」会被吞成「未检索到相关文献」——把真实原因藏了。"""
    try:
        j = resp.json()
    except Exception:
        return f"HTTP {resp.status_code}"
    return str(j.get("detail") or j.get("error") or j.get("msg") or f"HTTP {resp.status_code}")


def _eval_tag(item):
    """统一展示新评价口径：优先 objective_label_display / objective_label + band_name，告别新旧标签分裂。"""
    lbl = str(item.get("objective_label_display") or item.get("objective_label") or item.get("journal_tier") or "").strip()
    band = str(item.get("band_name") or "").strip()
    if lbl and band and band not in lbl:
        return f"{lbl}·{band}"
    return lbl or band or "文献"


def do_tool(name, args):
    # Tier 3 红线②（代码层硬门禁）：非学术空间（kb_policy=memory_only）严禁写入学术文献库/法条/综述库或篡改 default 出厂模板
    try:
        import space_store as SS
        if name in SS.ACADEMIC_WRITE_MCP_TOOLS:
            _active_sid = _resolve_tool_space(args)
            if not SS.is_academic_write_allowed(_active_sid):
                return SS.academic_write_block_reason(_active_sid, name)
    except Exception:
        pass
    if name == "search_localkb":
        if not ensure_up():
            return _up_error("错误：知识库服务启动失败（请确认 PaperPiggy 已安装、Python 环境正常，或查看 logs/server.log）。")
        resp = _HTTP.post(URL + "/search", json={"query": args["query"],
                          "topk": args.get("topk", 8), "sort": args.get("sort", "blend"),
                          "category": args.get("category"),
                          "source_scope": args.get("source_scope", "all"),
                          "include_wiki": bool(args.get("include_wiki", True))}, timeout=120)
        if resp.status_code != 200:
            return f"检索失败：{_err_of(resp)}"
        r = resp.json()
        res = r.get("results", [])
        if not res:
            return f"未检索到与「{args.get('query')}」相关的文献。"
        out = [f"检索「{args.get('query')}」（{r.get('mode')} 模式，{r.get('took_ms')}ms）命中 {len(res)} 条：\n"]
        for i, x in enumerate(res, 1):
            if x.get("is_wiki"):
                # 可信度分层：给 agent 一眼看清这行是权威综合、还是它自己上次没核过的草稿/已过时页。
                tag = "📝综合"
                if x.get("stale"):
                    tag += "·⚠已过时"
                elif x.get("pending_review"):
                    tag += "·🟠有待审修改"
                elif x.get("by_agent") and not x.get("verified_at"):
                    tag += "·🤖未核实"
                elif x.get("verified_at"):
                    tag += "·✓已核验"
            else:
                tag = _eval_tag(x)
            st = x.get("statute_status") or ""           # 契约11：法条时效徽标（已修订/已废止）
            ju = ""
            if not x.get("is_wiki"):
                pg_num = x.get("page") if x.get("fulltext_format") == "pdf" else None
                jurl = JL.make_jump_url(x.get("key", ""), pg_num, base_url=URL)
                if jurl:
                    x["jump_url"] = jurl
                    ju = f"  [在 Zotero 打开]({jurl})"
            out.append(f"[{i}] ({tag}{'·' + st if st else ''}) {x.get('citation')}  «key:{x.get('key', '')}»{ju}")
            out.append(f"    {(x.get('text') or '').strip()[:220]}")
        # EN-M3：structuredContent——文本仍是主载体，结构化件供支持 MCP 2025-06 的客户端程序化取用
        return "\n".join(out) + _wiki_todo_note(), {"query": args.get("query"), "mode": r.get("mode"),
                                "took_ms": r.get("took_ms"), "results": res}
    if name == "list_kb_categories":
        if not ensure_up():
            return _up_error()
        cats = _HTTP.get(URL + "/kb/categories", timeout=15).json().get("categories", [])
        tops = _HTTP.get(URL + "/topics", timeout=15).json().get("topics", [])
        out = ["可用知识库分类（把 id 传给 search_localkb 的 category 即可聚焦）："]
        for c in cats:
            out.append(f"- {c['id']}  {c['name']}（{c['count']} 篇，已深索 {c['deep_count']}）")
        for t in tops:
            out.append(f"- topic:{t['id']}  {t['name']}（{t['size']} 篇，AI主题）")
        return "\n".join(out) if (cats or tops) else "暂无分类；可在应用「浏览」里新建。"
    if name == "resolve_page":
        if not ensure_up():
            return _up_error()
        from urllib.parse import quote as _url_quote
        raw_key = str(args.get("key", ""))
        pp_raw = args.get("pdf_page")
        r = _HTTP.get(
            URL + "/research/pagemap/" + _url_quote(raw_key, safe=""),
            params={"pdf_page": int(pp_raw)} if pp_raw is not None else None,
            timeout=30,
        ).json()
        if not r.get("ok"):
            return f"无法解析该篇页码：{r.get('detail', '未知')}"
        pp = str(pp_raw)
        e = r.get("resolved") or (r.get("map") or {}).get(pp)
        if not e:
            return f"该篇无 PDF 第 {pp} 页的映射（quality={r.get('quality')}）。"
        jurl = JL.make_jump_url(raw_key, pp_raw, base_url=URL)
        ju = f"  [在 Zotero 打开第 {pp} 页]({jurl})" if jurl else ""
        if e.get("method") == "online_first" or r.get("online_first"):
            return f"PDF 第 {pp} 页 → 网络首发/无正式印刷页（method=online_first，刊期={e.get('issue') or r.get('issue') or '未解析'}）{ju}"
        if e.get("printed") is None:
            reason = e.get("reason") or "未映射到正式印刷页码"
            return f"PDF 第 {pp} 页 → 无正式印刷页码（{reason}，method={e.get('method')}）{ju}"
        approx = e.get("method") in ("interp", "offset", "pdfseq") or float(e.get("conf", 0) or 0) < 0.7
        disp = f"{e['printed']}（页码推算）" if approx else str(e["printed"])
        return f"PDF 第 {pp} 页 → 期刊印刷页码 第 {disp} 页（method={e.get('method')}, 刊期={e.get('issue') or r.get('issue') or '未解析'}）{ju}"
    if name == "build_digest":
        if not ensure_up():
            return _up_error()
        r = _HTTP.post(URL + "/research/digest",
                       json={"query": args.get("query", ""), "topk": args.get("topk", 14), "by_agent": True},
                       timeout=300).json()
        if not r.get("ok"):
            return f"生成资料汇编失败：{r.get('detail', '未知')}"
        cov = r.get("coverage") or {}
        if r.get("pending_review"):
            return (f"资料汇编「{r.get('title')}」已作为 **Agent 待审修改** 提交（id={r.get('id')}，"
                    f"覆盖 {cov.get('symbol', '')}{cov.get('label', '')}，{r.get('n_sources')} 篇来源）。"
                    f"原人工核验版仍在检索中；请用户在 PaperPiggy 综述库查看差异并接受、编辑或放弃。")
        # 降级页（未配/失效 key、LLM 调用失败、或库内无命中）按设计不入检索表——别再无条件宣称「可被检索」。
        if r.get("degraded"):
            reason = r.get("degraded_reason") or "未配置 AI 模型 / 调用失败 / 库内无命中"
            return (f"资料汇编「{r.get('title')}」已生成，但为**降级产物**（{reason}）：仅是带源证据清单，"
                    f"**未入检索表、不可被检索**（覆盖 {cov.get('symbol', '')}{cov.get('label', '')}，{r.get('n_sources')} 篇来源）。"
                    f"配好 AI 模型/补足余额后重新生成即得正式综述。用 get_wiki_page({r.get('id')!r}) 取正文。")
        return (f"已生成资料汇编「{r.get('title')}」（id={r.get('id')}，覆盖 {cov.get('symbol', '')}{cov.get('label', '')}，"
                f"{r.get('n_sources')} 篇来源，已写回 wiki 页、可被检索）。用 get_wiki_page({r.get('id')!r}) 取正文。")
    if name == "research_outline":
        if not ensure_up():
            return _up_error()
        r = _HTTP.post(URL + "/research/scope",
                       json={"topic": args.get("topic", ""), "by_agent": True}, timeout=300).json()
        if not r.get("ok"):
            return f"生成大纲失败：{r.get('detail', '未知')}"
        if r.get("pending_review"):
            return (f"选题框架「{r.get('title')}」已作为 **Agent 待审修改** 提交（id={r.get('id')}，"
                    f"{r.get('n_sources')} 篇线索）。原人工核验版仍在检索中；"
                    f"请用户在 PaperPiggy 综述库查看差异并接受、编辑或放弃。")
        if r.get("degraded"):
            reason = r.get("degraded_reason") or "未配置 AI 模型 / 调用失败 / 库内无命中"
            return (f"已生成选题框架「{r.get('title')}」，但为**降级产物**（{reason}）：为库内线索清单、未入检索表。"
                    f"用 get_wiki_page({r.get('id')!r}) 取大纲。")
        return (f"已生成选题框架「{r.get('title')}」（id={r.get('id')}，{r.get('n_sources')} 篇线索）。"
                f"论证主线请自定；用 get_wiki_page({r.get('id')!r}) 取大纲。")
    if name == "suggest_new_sources":
        if not ensure_up():
            return _up_error()
        r = _HTTP.post(URL + "/research/suggest_sources",
                       json={"topic": args.get("topic", "")}, timeout=120).json()
        if not r.get("ok"):
            return f"建议失败：{r.get('detail', '未知')}"
        cov = r.get("coverage") or {}
        out = [f"主题「{args.get('topic')}」覆盖：{cov.get('symbol', '')}{cov.get('label', '')}"
               f"（命中 {cov.get('n')} 篇，高层级 {cov.get('n_high')} 篇）。", r.get("gap_note", "")]
        mc = r.get("missing_cited") or []
        if mc:
            out.append("\n建议新增（从正文与法学页底脚注深挖、已过滤法规并与现有库去重，按期刊等级与被引频次排序）：")
            for it in mc[:15]:
                tier = str(it.get("journal_tier") or "").strip()
                meta_bits = [x for x in (it.get("journal"), str(it.get("year") or "").strip()) if x]
                tier_tag = f"[{tier}] " if tier else ""
                meta_str = f"（{' · '.join(meta_bits)}）" if meta_bits else ""
                line = f"- {tier_tag}{it.get('author', '')}《{it.get('title', '')}》{meta_str} — 被引 {it.get('freq', 1)} 次"
                cites = it.get("citing_sources") or []
                cite_parts = []
                for cs in cites[:2]:
                    ctitle = cs.get("title") or cs.get("source_key") or ""
                    pno = cs.get("printed_page") or (f"pdf p.{cs.get('pdf_page')}" if cs.get("pdf_page") else "")
                    skey = cs.get("source_key") or ""
                    jurl = JL.make_jump_url(skey, cs.get("pdf_page"), base_url=URL) if skey and cs.get("pdf_page") else ""
                    if jurl:
                        cite_parts.append(f"见《{ctitle}》{pno}（[在 Zotero 打开]({jurl})）")
                    else:
                        cite_parts.append(f"见《{ctitle}》{pno}".strip())
                if cite_parts:
                    line += "\n  出处：" + "；".join(cite_parts)
                out.append(line)
        mm = r.get("mismatch_undeep") or []
        if mm:
            out.append("\n库内已有但未深索（建议深索纳入本主题）：")
            for it in mm[:10]:
                out.append(f"- {it.get('citation') or it.get('title')}")
        return "\n".join(x for x in out if x)
    if name == "check_duplicates":
        if not ensure_up():
            return _up_error()
        items = args.get("items") or []
        if not items:
            return "需要 items：待查的外部题录列表（每条至少给 title）。"
        payload = [{"title": str(it.get("title") or ""),
                    "authors": str(it.get("authors") or it.get("author") or ""),
                    "year": str(it.get("year") or ""),
                    "doi": str(it.get("doi") or it.get("DOI") or "")} for it in items]
        resp = _HTTP.post(URL + "/papers/dedup_check", json={"items": payload}, timeout=120)
        if resp.status_code != 200:
            return f"查重失败：{_err_of(resp)}"
        r = resp.json()
        if not r.get("ok"):
            return "查重失败：" + str(r.get("detail") or r)
        c = r.get("counts") or {}
        rows = r.get("results") or []
        out = [f"外部候选 {len(rows)} 条 × 库内 {r.get('n_library', 0)} 篇题录查重："
               f"已有 {c.get('exists', 0)} · 疑似 {c.get('probable', 0)} · 缺失 {c.get('missing', 0)}"]
        for verdict, head in (("exists", "【库里已有】不要重复收录"),
                              ("probable", "【疑似已有】需人工确认后再决定"),
                              ("missing", "【库里没有】可以补进来")):
            picked = [x for x in rows if x.get("verdict") == verdict]
            if not picked:
                continue
            out.append("")
            out.append(f"{head}（{len(picked)} 条）：")
            for x in picked:
                if verdict == "missing":
                    out.append(f"- {x.get('title')}")
                    continue
                m = (x.get("matches") or [{}])[0]
                out.append(f"- {x.get('title')}")
                out.append(f"    → 库内 [{m.get('key')}] {m.get('title')}"
                           f"（{m.get('year') or '年份不详'}）｜{x.get('reason')}")
        return "\n".join(out)

    if name == "export_disclosure":
        if not ensure_up():
            return _up_error()
        pids = args.get("page_ids") or []
        if not pids:
            return "请提供要纳入声明的综合页 id（page_ids）。"
        r = _HTTP.post(URL + "/research/disclosure", json={"page_ids": pids}, timeout=60).json()
        if not r.get("text"):
            return f"生成 AI 使用声明失败：{r.get('detail', '未知')}"
        return r["text"]
    if name == "list_workflows":
        import agent_ws as AW
        import space_store as SS
        sid = SS.resolve_space_id(_resolve_tool_space(args), require_exists=True)
        if sid == "default":
            AW.ensure_scaffold()

        def _fmt_wf_line(item):
            stem = str(item.get("stem") or item.get("name") or "").strip()
            path = str(item.get("path") or "").strip()
            trig = item.get("triggers")
            if isinstance(trig, list):
                trig = " / ".join(str(x) for x in trig if x)
            hint = str(trig or item.get("summary") or "").strip()
            shared_tag = " [共享]" if item.get("space_id") == "shared" else ""
            return f"- {stem}{shared_tag}：{path}" + (f" ｜ {hint}" if hint else "")

        if callable(getattr(AW, "list_workflows_meta", None)):
            meta = AW.list_workflows_meta(space_id=sid) or {}
            builtin_list = list(meta.get("builtin") or [])
            optional_list = list(meta.get("optional") or [])
            custom_list = list(meta.get("custom") or [])
            seen_fns = {x.get("filename") for x in (builtin_list + optional_list + custom_list)}
            aux_list = [
                it for it in (meta.get("workflows") or [])
                if it.get("filename") not in seen_fns and it.get("kind") == "auxiliary"
            ]
            if not (builtin_list or optional_list or custom_list or aux_list) and meta.get("workflows"):
                for it in meta.get("workflows") or []:
                    if it.get("is_optional") or it.get("kind") == "optional":
                        optional_list.append(it)
                    elif it.get("is_builtin") or it.get("kind") == "builtin":
                        builtin_list.append(it)
                    elif it.get("kind") == "auxiliary":
                        aux_list.append(it)
                    else:
                        custom_list.append(it)
            if not (builtin_list or optional_list or custom_list or aux_list):
                return f"当前空间（{sid}）还没有工作流文件。"
            sp_tag = f"（空间：{sid}）" if sid != "default" else ""
            out = [f"现有工作流{sp_tag}（请求命中时必须先用 read_workflow 读取）："]
            if builtin_list:
                out.append("\n核心内置工作流（固定顺序）：")
                out.extend(_fmt_wf_line(x) for x in builtin_list)
            if optional_list:
                out.append("\n按需扩展工作流（仅用户明确点名时启用）：")
                out.extend(_fmt_wf_line(x) for x in optional_list)
            if custom_list:
                out.append("\n用户自建工作流（自定义或迁移保留文件，仅在任务明确命中时读取）：")
                out.extend(_fmt_wf_line(x) for x in custom_list)
            if aux_list:
                out.append("\n辅助兜底说明（仅无 MCP 等特殊环境按需使用）：")
                out.extend(_fmt_wf_line(x) for x in aux_list)
            return "\n".join(out)

        eligible = [p for p in AW.skills_dir(sid).glob("*.md")
                    if p.name not in getattr(AW, "NON_WORKFLOW_SKILL_FILES", ("说明.md",))
                    and ".new" not in p.stem and ".user-backup-" not in p.stem]
        opt_names = set(getattr(AW, "OPTIONAL_WORKFLOW_FILES", ())) | set(getattr(AW, "AUX_WORKFLOW_FILES", ()))
        builtin = [
            path for key, path, _text, _mask, _seed in AW._template_specs()
            if sid == "default" and key.startswith("rely/技能/") and key != "rely/技能/说明.md"
            and path in eligible and path.name not in opt_names
        ]
        optional = [
            path for key, path, _text, _mask, _seed in AW._template_specs()
            if sid == "default" and key.startswith("rely/技能/") and path in eligible and path.name in opt_names
        ]
        known_set = set(builtin) | set(optional)
        custom = sorted((p for p in eligible if p not in known_set), key=lambda p: p.name)
        if not builtin and not optional and not custom:
            return "当前没有工作流文件。"
        out = ["现有工作流（请求命中时必须先用 read_workflow 读取）："]
        if builtin:
            out.append("\n核心内置工作流（固定顺序）：")
            out.extend(f"- {p.stem}：{p}" for p in builtin)
        if optional:
            out.append("\n按需扩展工作流（仅用户明确点名时启用）：")
            out.extend(f"- {p.stem}：{p}" for p in optional)
        if custom:
            out.append("\n用户自建工作流（自定义或迁移保留文件，仅在任务明确命中时读取）：")
            out.extend(f"- {p.stem}：{p}" for p in custom)
        return "\n".join(out)
    if name == "read_workflow":
        import re as _re
        import agent_ws as AW
        import space_store as SS
        sid = SS.resolve_space_id(_resolve_tool_space(args), require_exists=True)
        if sid == "default":
            AW.ensure_scaffold()
        raw_name = str(args.get("name") or "").strip()
        wanted = _re.sub(r"\.md$", "", Path(raw_name).name, flags=_re.I).strip() if raw_name else ""
        non_wf = set(getattr(AW, "NON_WORKFLOW_SKILL_FILES", ("说明.md", "自定义工作流索引.md")))
        files = [p for p in AW.skills_dir(sid).glob("*.md")
                 if p.name not in non_wf and ".new" not in p.stem and ".user-backup-" not in p.stem]
        if sid != "default":
            seen_stems = {p.stem for p in files}
            for fn in getattr(AW, "SHARED_OPTIONAL_WORKFLOW_FILES", ()):
                sp = AW.skills_dir("default") / fn
                if sp.is_file() and sp.stem not in seen_stems:
                    files.append(sp)
        hits = [p for p in files if p.stem == wanted]
        if not hits:
            hits = [p for p in files if wanted and wanted in p.stem]
        if len(hits) != 1:
            return "未找到唯一匹配的工作流；请先调 list_workflows。"
        workflow = hits[0]
        out = [f"工作流文件：{workflow}", "", workflow.read_text(encoding="utf-8")]
        if sid == "default":
            for _key, path, _text, _mask, _seed in AW.workflow_companion_specs(workflow.name):
                out.extend([
                    "",
                    "---",
                    "",
                    f"自动附带参考材料：{path}",
                    "本材料不是独立工作流；主工作流的路线、决策点、证据要求和完成标准优先。",
                    "",
                ])
                try:
                    out.append(path.read_text(encoding="utf-8"))
                except Exception as e:
                    out.append(f"【自动附带失败】应读取该材料但无法打开：{type(e).__name__}: {e}")
        return "\n".join(out)
    if name == "maintenance_audit":
        if not ensure_up():
            return _up_error()
        params = {}
        if args.get("include_all_suggestions"):
            params["include_all_suggestions"] = 1
        sid = _resolve_tool_space(args)
        if sid and sid != "default":
            params["space"] = sid
        r = _HTTP.get(URL + "/maintenance/audit", params=params, timeout=120).json()
        return json.dumps(r, ensure_ascii=False, indent=2)
    if name == "get_template_upgrade_diff":
        if not ensure_up():
            return _up_error()
        key = str(args.get("key") or "")
        h = _HTTP.get(URL + "/upgrade/health", params={"include_ignored": "true"}, timeout=30).json()
        item = next((x for x in h.get("template_items", []) if x.get("kind") == "agent" and x.get("key") == key), None)
        if not item:
            return "没有找到这条待合并模板；请重新调 maintenance_audit。"
        d = _HTTP.get(URL + "/upgrade/diff", params={"kind": "agent", "key": key}, timeout=30).json()
        payload = {"key": key, "label": item.get("label"),
                   "current_hash": item.get("current_hash"), "main_hash": item.get("main_hash"),
                   "main_path": item.get("main_path"), "new_path": item.get("new_path"),
                   "diff": d.get("diff", "")}
        if d.get("factory_delta_diff"):
            payload["factory_delta_diff"] = d.get("factory_delta_diff")
        if d.get("previous_factory_hash"):
            payload["previous_factory_hash"] = d.get("previous_factory_hash")
        return json.dumps(payload, ensure_ascii=False, indent=2)
    if name == "merge_template_upgrade":
        if not ensure_up():
            return _up_error()
        body = {k: args.get(k, "") for k in ("key", "current_hash", "main_hash", "merged_text")}
        body["kind"] = "agent"
        resp = _HTTP.post(URL + "/upgrade/merge", json=body, timeout=60)
        if resp.status_code != 200:
            return "合并失败：" + _err_of(resp)
        r = resp.json()
        lines = [f"合并完成，用户原文件备份：{r.get('backup') or '（原文件不存在）'}"]
        if r.get("archived_pending"):
            lines.append(f"已归档待合并新版：{r.get('archived_pending')}")
        if r.get("kept_user_sidecars"):
            lines.append(f"保留的用户手写旁本：{r.get('kept_user_sidecars')}")
        if r.get("diff_summary"):
            lines.append(f"改动摘要：{r.get('diff_summary')}")
        return "\n".join(lines)
    if name == "submit_agent_summaries":
        if not ensure_up():
            return _up_error()
        body = {"summaries": args.get("summaries") or []}
        r = _HTTP.post(URL + "/maintenance/summaries/agent", json=body, timeout=1800).json()
        if not r.get("ok"):
            if r.get("summary_errors"):
                return "摘要质量检查未通过，整批未写入：\n" + "\n".join(
                    f"- {x.get('key')}: {x.get('reason')}" for x in r["summary_errors"])
            return "Agent 摘要修复失败：" + str(r.get("msg") or r)
        return r.get("msg") or json.dumps(r, ensure_ascii=False)
    if name == "resolve_wiki_suggestion":
        if not ensure_up():
            return _up_error()
        body = {"key": args.get("key", ""), "status": args.get("status", ""),
                "reason": args.get("reason", ""),
                "related_page_ids": args.get("related_page_ids") or []}
        resp = _HTTP.post(URL + "/wiki/suggestions/resolve", json=body, timeout=30)
        if resp.status_code != 200:
            return "记录处理结果失败：" + _err_of(resp)
        r = resp.json()
        return "已记录处理结果。" if r.get("found") else "该建议已处理或不存在；无需重复记录。"
    if name == "localkb_status":
        h = health()
        if h is None:
            if _LAST_HEALTH_ERROR:
                h = {"status": "mismatch", "error": _LAST_HEALTH_ERROR,
                     "expected_data_dir": str(C.DATA.resolve()), "daemon_url": URL}
            else:
                h = {"status": "down"}
        else:
            try:
                # EN-M2 连带：/wiki/list 分页后本页条数≠总数，优先读 total（老后端无 total 再退 len）
                j = _HTTP.get(URL + "/wiki/list", timeout=10).json()
                h["wiki_pages"] = j.get("total", len(j.get("pages", [])))
            except Exception:
                pass
        h["wiki_schema_md"] = str(C.WIKI_SCHEMA_MD)   # agent 去这里读综合层的写回规约（等价 CLAUDE.md）
        # 待办可见性：新会话/换 agent 接入后调 status 就能看到有多少 wiki 维护待办堆着，
        # 不必等它自己想起来去 pending_wiki_updates（把"口头优先级"变成"接入即可见的优先级"）。
        n_sugg, n_lint = _wiki_todo_counts()
        h["wiki_pending_updates"] = n_sugg
        h["wiki_lint_issues"] = n_lint
        note = _wiki_todo_note(prefix="")
        return (json.dumps(h, ensure_ascii=False) + ("\n" + note if note else ""))
    if name == "deep_status":
        if not ensure_up():
            return _up_error()
        s = _HTTP.get(URL + "/index/queue", timeout=15).json()
        eta = s.get("eta_seconds")
        active = bool(s.get("pending") or s.get("in_flight") or s.get("building"))
        state = "⏸ 已暂停" if s.get("paused") else ("运行中" if active else "空闲（队列已清空）")
        eta_s = f"约剩 {max(1, int(eta // 60))} 分钟" if eta else ("无需等待" if not active else "未知")
        with_fulltext = s.get("with_fulltext", s.get("with_pdf", 0))
        out = [f"深索进度：已深索 {s.get('deep_done')}/{with_fulltext} 篇（有全文附件）。",
               f"队列：待处理 {s.get('pending')}、在跑 {s.get('in_flight')}、"
               f"{state}。",
               f"检索摘要：有效 {s.get('sac_done', 0)}、异常 {s.get('sac_invalid', 0)}、缺失 {s.get('sac_missing', 0)}。",
               f"预计剩余：{eta_s}。"]
        if s.get("sac_missing_statutes", 0):
            out.append(f"摘要缺失中有法规 {s.get('sac_missing_statutes')} 篇。法规与普通文献采用同一统计口径，"
                       "因为摘要同样参与语义检索；可在 add_statute 时传 summary，或入库后调用 "
                       "submit_agent_summaries 补写。")
        blocked = [("PDF缺失", s.get("missing_pdf", 0)), ("PDF损坏", s.get("invalid_pdf", 0)),
                   ("附件缺失", s.get("missing_file", 0)), ("附件无法读取", s.get("invalid_file", 0)),
                   ("OCR失败", s.get("ocr_failed", 0)), ("等待OCR", s.get("ocr_pending", 0))]
        blocked = [f"{label} {n}" for label, n in blocked if n]
        if blocked:
            out.append("提取异常：" + "、".join(blocked) + "。")
        items = s.get("items") or []
        if items:
            out.append("当前在深索/队首：")
            for it in items[:8]:
                out.append(f"- {it.get('title') or it.get('key')}")
        return "\n".join(out)
    if name == "deep_index":
        if not ensure_up():
            return _up_error()
        body = {"batch": args.get("batch", 15)}
        sm = args.get("summaries")
        if sm:
            body["summaries"] = [{"key": x.get("key", ""), "summary": x.get("summary", "")}
                                 for x in sm if x.get("key")]
        r = _HTTP.post(URL + "/index/deep_agent", json=body, timeout=1800).json()
        if r.get("busy"):
            return "知识库正在建库/深索中（有其它构建任务在跑），请稍后再调用 deep_index。"
        if not r.get("ok"):
            # BF16：后端子阶段失败返回 {ok:false,error,stage}——把人话透传给 agent，
            # 否则 agent 拿不到真因会向用户误报「已嵌入入库」。
            if r.get("summary_errors"):
                details = "\n".join(f"- {x.get('key')}: {x.get('reason')}"
                                     for x in r["summary_errors"])
                return "摘要质量检查未通过，本批一篇也没有写入。请修正后原批重交：\n" + details
            return "深索失败：" + str(r.get("error") or r.get("detail") or r)
        done, wp, rem = r.get("done"), r.get("with_fulltext", r.get("with_pdf")), r.get("remaining")
        ts = r.get("to_summarize") or []
        if r.get("finished") and not ts:
            tail = f"（本次已把 {r.get('wrote')} 篇摘要嵌入入库）" if r.get("wrote") else ""
            # 深索完成正是维护 wiki 的时机：服务端已在后台按新文献算「受影响综述页」。
            # 无条件提示先拉 pending_wiki_updates（异步建议可能刚落盘，计数或稍滞后）。
            return (f"✅ 深索全部完成。已深索 {done}/{wp} 篇（有全文附件），无更多待处理。{tail}\n\n"
                    f"➡ 下一步（高优先级）：调 pending_wiki_updates 看这批新文献影响了哪些既有综述页，逐页判断标脏/重写；"
                    f"再 lint_wiki 给综合层做一次体检。别让新文献与 wiki 脱节。" + _wiki_todo_note(prefix="\n"))
        out = []
        if r.get("wrote"):
            out.append(f"已把上一批 {r.get('wrote')} 篇摘要嵌入入库。")
        out.append(f"进度：已深索 {done}/{wp} 篇，剩余约 {rem} 篇待写摘要。")
        out.append(f"请给下面 {len(ts)} 篇各写一段约150字中文检索摘要，"
                   f"然后带 summaries=[{{key, summary}}] 再次调用 deep_index：\n")
        for i, x in enumerate(ts, 1):
            out.append(f"[{i}] key: {x.get('key')}")
            out.append(f"    标题：{x.get('title')}")
            ex = (x.get("excerpt") or "").strip().replace("\n", " ")
            out.append(f"    正文节选：{ex[:1200]}" if ex else "    正文节选：（无可抽文本，可能是扫描件，可跳过此篇不写摘要）")
        # A4：每深索一批，服务端就按新文献算出「受影响/该新建的综述页」——把累积待办也提示给 agent
        return "\n".join(out) + _wiki_todo_note()
    if name == "localkb_build":
        if not ensure_up():
            return _up_error("服务启动失败")
        stage = args.get("stage", "light")
        ep = {"light": "/index/light", "semantic": "/index/semantic", "deep": "/index/deep"}[stage]
        body = {"scope": "all"} if stage == "deep" else {}
        r = _HTTP.post(URL + ep, json=body, timeout=(900 if stage == "light" else 10)).json()
        return json.dumps(r, ensure_ascii=False)
    if name == "save_synthesis":
        if not ensure_up():
            return _up_error()
        body = {"query": args.get("title", ""), "answer": args.get("content", ""),
                "sources": [{"key": k} for k in (args.get("sources") or [])],
                "model": "agent"}
        if args.get("external_sources"):
            body["external_sources"] = args.get("external_sources")
        r = _HTTP.post(URL + "/wiki/answer/agent", json=body, timeout=120).json()
        if r.get("ok"):
            if r.get("pending_review"):
                return (f"已为人工核验页「{r.get('title')}」提交待审修改（id={r.get('id')}，"
                        f"引用 {r.get('n_sources')} 篇）。核验版和检索结果未被覆盖；"
                        "请用户在应用的综述页查看差异后接受或放弃。")
            state = "已入表可检索" if r.get("indexed") else "已存盘，重建索引后可检索"
            return f"已沉淀为综合页：{r.get('title')}（id={r.get('id')}，{state}，引用 {r.get('n_sources')} 篇）。"
        return "沉淀失败：" + str(r.get("detail") or r)
    if name == "list_wiki":
        if not ensure_up():
            return _up_error()
        # EN-M2：分页——后端 /wiki/list 已支持 offset/limit 并返回 total（契约10）
        off, lim = int(args.get("offset", 0) or 0), int(args.get("limit", 100) or 100)
        r = _HTTP.get(URL + "/wiki/list", params={"offset": off, "limit": lim}, timeout=30).json()
        pages = r.get("pages", [])
        total = r.get("total", len(pages))   # 老后端无 total 时兜底本页条数
        if not pages:
            return ("综合层还没有任何 wiki 页（可用 save_synthesis 写回第一条）。" if off == 0
                    else f"offset={off} 超出范围（共 {total} 条）。")
        out = [f"综合层共 {total} 页，本页 offset={off}、返回 {len(pages)} 页（动手前先看有没有现成的）："]
        for p in pages:
            if p.get("pending_review"):
                flag = "🟠有待审修改"
            elif p.get("verified_at"):
                flag = "✓已核验"
            else:
                flag = "🤖未核验" if p.get("by_agent") else "🧑未核验"
            stale = "·⚠过时" if p.get("stale") else ""
            out.append(f"- [{p.get('id')}] {p.get('kind')}{stale} {flag} {p.get('title', '')}"
                       f"（基于 {p.get('n_sources', 0)} 篇 · {str(p.get('generated_at', ''))[:10]}）")
        if off + len(pages) < total:
            out.append(f"…… 还有 {total - off - len(pages)} 页未列出，续取请传 offset={off + len(pages)}。")
        return "\n".join(out), {"total": total, "offset": off, "pages": pages}
    if name == "get_wiki_page":
        if not ensure_up():
            return _up_error()
        pid = args.get("id", "")
        inc_pending = bool(args.get("include_pending", False))
        params = {"include_pending": 1} if inc_pending else {}
        r = _HTTP.get(URL + "/wiki/page/" + pid, params=params, timeout=30)
        if r.status_code == 404:
            return f"无此综合页：{pid}（先用 list_wiki 查 id）。"
        p = r.json()
        head = (f"# {p.get('title', '')}\n（{p.get('kind')} · 基于 {len(p.get('sources', []))} 篇 · "
                f"生成于 {str(p.get('generated_at', ''))[:10]} · 模型 {p.get('generated_by', '') or '未知'}"
                f"{'·⚠可能已过时' if p.get('stale') else ''}）")
        if p.get("pending_review"):
            head += ("\n\n> 🟠 Agent 已提交待审修改；下方仍是人工核验版，检索也继续使用核验版。"
                     "请用户在应用里查看差异并决定接受或放弃。")
        srcs = "\n".join(f"[{i+1}] {s.get('citation') or s.get('key')}"
                         for i, s in enumerate(p.get("sources", [])))
        text_out = head + "\n\n" + p.get("markdown", "") + ("\n\n来源页级引用：\n" + srcs if srcs else "")
        if inc_pending and (p.get("pending_body") or p.get("pending_meta") or p.get("pending_diff")):
            pm = p.get("pending_meta") or {}
            pd = p.get("pending_diff") or {}
            p_lines = ["\n\n━━ 待审修改（未发布）━━"]
            if pm:
                p_lines.append(f"提交模型：{pm.get('generated_by') or '未知'} · 时间：{pm.get('generated_at') or ''}")
            if pd.get("sources_added") or pd.get("sources_removed"):
                p_lines.append(f"来源变动：+{pd.get('sources_added') or []} / -{pd.get('sources_removed') or []}")
            if pd.get("body_diff"):
                p_lines.append("差异：\n" + str(pd.get("body_diff")))
            if p.get("pending_body"):
                p_lines.append("待审正文：\n" + str(p.get("pending_body")))
            text_out += "\n".join(p_lines)
        return text_out

    # ── 读原文（ingest 地基）──
    if name == "read_source":
        if not ensure_up():
            return _up_error()
        key = str(args.get("key", "")).strip()
        if not key:
            return "需要 key（论文标识）。可从 search_localkb 结果的 «key:…» 或 list_sources 取得。"
        resp = _HTTP.get(URL + "/source/" + key,
                         params={"from_page": args.get("from_page", 1),
                                 "to_page": args.get("to_page", 0),
                                 "max_chars": args.get("max_chars", 20000),
                                 "article": args.get("article", "")}, timeout=90)
        if resp.status_code == 404:
            return f"知识库里没有 key={key} 的文献。先用 list_sources 或 search_localkb 确认 key。"
        if resp.status_code != 200:
            return f"读取失败：{_err_of(resp)}"
        r = resp.json()
        if not r.get("ok"):
            return f"读不到这篇的全文（{r.get('reason')}）：{r.get('detail', '')}"
        fmt = DF.format_label(r.get("fulltext_format") or "全文")
        doc_jump = JL.make_jump_url(key, None, base_url=URL)
        head = (f"《{r.get('title', '')}》 {r.get('author', '')} {r.get('year', '')} {r.get('journal', '')}\n"
                f"主全文格式：{fmt}；共 {r.get('n_pages_total')} 个位置单元；本次返回 {r.get('returned_pages')} 个 / {r.get('chars')} 字。"
                + (f"\nZotero 原文跳转：[打开原文]({doc_jump})" if doc_jump else ""))
        if r.get("truncated"):
            head += f"\n⚠ 已按 max_chars 截断——续读请传 from_page={r.get('next_page')}。"
        body = []
        for pg in r.get("pages", []):
            pp = pg.get("printed_page") or ""
            pg_jump = JL.make_jump_url(key, pg.get("pdf_page"), base_url=URL) if pg.get("pdf_page") else ""
            mark = ("—— " + (pg.get("locator") or (f"PDF 第 {pg.get('pdf_page')} 页" if pg.get("pdf_page") else f"位置 {pg.get('position')}"))
                    + (f"（印刷页 {pp}）" if pp else "")
                    + (f" · [在 Zotero 打开该页]({pg_jump})" if pg_jump else "")
                    + " ——")
            body.append(f"\n{mark}\n{pg.get('text', '')}")
        # 原文只走 MCP 标准 content 文本通道。正文可达 2 万字；若再放进
        # structuredContent 会重复占用 token，若只放元数据又会被部分客户端误当成完整结果。
        return head + "\n" + "".join(body)

    if name == "list_sources":
        if not ensure_up():
            return _up_error()
        # EN-M2：分页——/papers 已支持 offset/total，千篇大库终于能翻到后面
        compact = bool(args.get("compact", False))
        off = int(args.get("offset", 0) or 0)
        if compact:
            raw_lim = args.get("limit")
            lim = min(300, max(1, int(raw_lim if raw_lim is not None else 300)))
        else:
            lim = max(1, int(args.get("limit", 50) or 50))
        params = {"limit": lim, "offset": off}
        deep = args.get("deep", "all")
        if deep in ("yes", "no", "summary_no", "summary_invalid", "ocr", "native", "summary_yes"):
            params["deep"] = deep
        if args.get("category"):
            params["category"] = args["category"]
        if args.get("source_type"):
            params["source_type"] = args["source_type"]
        if args.get("query"):
            params["query"] = str(args["query"]).strip()
        if args.get("objective_label"):
            params["objective_label"] = str(args["objective_label"]).strip()
        if args.get("sort"):
            params["sort"] = str(args["sort"]).strip()
        elif params.get("query"):
            params["sort"] = "match"
        resp = _HTTP.get(URL + "/papers", params=params, timeout=30)
        if resp.status_code != 200:
            return f"列举失败：{_err_of(resp)}"
        r = resp.json()
        items = r.get("papers", [])
        total = r.get("total", len(items))
        if not items:
            return ("没有符合条件的文献。" if off == 0
                    else f"offset={off} 超出范围（符合条件共 {total} 篇）。")
        scope = {"yes": "已深索", "no": "未深索", "all": "全部",
                 "summary_no": "缺摘要", "summary_invalid": "摘要异常"}.get(deep, "全部")
        mode_note = "（紧凑目录模式）" if compact else ""
        out = [f"{scope}文献{mode_note}：符合条件共 {total} 篇，本页 offset={off}、返回 {len(items)} 篇："]
        if compact:
            for p in items[:300]:
                out.append(
                    f"{p.get('key', '')} | {p.get('title', '')} | {p.get('author', '')}"
                    f" | {p.get('year', '')} | {p.get('journal', '')}"
                )
        else:
            for p in items:
                flags = []
                if p.get("no_text"):
                    flags.append("扫描件·不可读全文")
                if not p.get("has_fulltext", p.get("has_pdf")):
                    flags.append("仅题录·无全文附件")
                tail = ("　[" + "；".join(flags) + "]") if flags else ""
                label = p.get("objective_label_display") or p.get("objective_label") or p.get("source_type_name") or "文献"
                band = p.get("band_name") or ""
                out.append(f"- [{label}] «key:{p.get('key')}» {p.get('title', '')}"
                           f"（{p.get('author', '')} {p.get('year', '')}，{p.get('journal', '')}"
                           f"{'·评价 ' + band if band else ''}）{tail}")
        if off + len(items) < total:
            out.append(f"…… 还有 {total - off - len(items)} 篇未列出，续取请传 offset={off + len(items)}。")
        return "\n".join(out), {"total": total, "offset": off, "papers": items}

    # ── lint 地基：标脏 + 反查 ──
    if name == "mark_stale":
        if not ensure_up():
            return _up_error()
        pid = str(args.get("page_id", "")).strip()
        if not pid:
            return "需要 page_id（来自 list_wiki）。"
        stale = args.get("stale", True)
        resp = _HTTP.post(URL + "/wiki/stale/" + pid,
                          json={"stale": bool(stale), "reason": args.get("reason", ""), "by_agent": True}, timeout=30)
        if resp.status_code == 404:
            return f"无此综合页：{pid}（先用 list_wiki 查 id）。"
        if resp.status_code == 409:
            return "拒绝标记：" + _err_of(resp)
        if resp.status_code != 200:
            return f"标记失败：{_err_of(resp)}"
        r = resp.json()
        if stale:
            return (f"已把「{r.get('title')}」标为过时（检索中显著降权，界面显示 ⚠ 徽标）。"
                    f"理由：{r.get('reason') or '（未填）'}")
        return f"已清除「{r.get('title')}」的过时标记。"

    if name == "get_backlinks":
        if not ensure_up():
            return _up_error()
        key, pid = args.get("key"), args.get("page_id")
        if not key and not pid:
            return "需要 key（论文）或 page_id（综合页）之一。"
        resp = _HTTP.get(URL + "/wiki/backlinks",
                         params={k: v for k, v in (("key", key), ("page_id", pid)) if v}, timeout=30)
        if resp.status_code != 200:
            return f"反查失败：{_err_of(resp)}"
        r = resp.json()
        if key:
            cb = r.get("cited_by", [])
            if not cb:
                return f"没有任何综合页引用论文 {key}。（若刚读完这篇，可考虑写一页综合。）"
            out = [f"引用了论文 {key} 的综合页共 {len(cb)} 个——新增/更新这篇后，逐一判断是否需要 mark_stale 或重生："]
            for p in cb:
                out.append(f"- [{p['id']}] {p['kind']} {p['title']}{'（已标过时）' if p.get('stale') else ''}")
            return "\n".join(out)
        out = [f"综合页「{r.get('title')}」（{pid}）："]
        out.append(f"- 引用论文 {len(r.get('sources', []))} 篇：" +
                   "、".join((s.get("citation") or s.get("key", ""))[:40] for s in r.get("sources", [])[:8]))
        out.append(f"- 出链到 {len(r.get('links_out', []))} 页；被 {len(r.get('links_in', []))} 页链入")
        if r.get("orphan"):
            out.append("- ⚠ 这是一个**孤儿页**：既不链出、也无人链入。考虑给它补互链。")
        return "\n".join(out)

    # ── 维护权 ──
    if name == "update_wiki_page":
        if not ensure_up():
            return _up_error()
        pid = str(args.get("page_id", "")).strip()
        if not pid:
            return "需要 page_id。新建时自取，建议带类型前缀（entity-xxx / concept-xxx / overview-main）。"
        body = {"kind": args.get("kind"), "title": args.get("title"),
                "content": args.get("content", ""),
                "mode": args.get("mode", "replace"), "links": args.get("links"),
                "by_agent": True, "model": "agent"}
        for extra_k in ("section", "if_revision", "request_id", "external_sources"):
            if args.get(extra_k) is not None:
                body[extra_k] = args.get(extra_k)
        if "sources" in args:
            body["sources"] = [{"key": k} for k in (args.get("sources") or [])]
        resp = _HTTP.post(URL + "/wiki/page/" + pid, json=body, timeout=120)
        if resp.status_code == 409:
            return "拒绝写入：" + _err_of(resp)
        if resp.status_code != 200:
            return "写入失败：" + _err_of(resp)
        r = resp.json()
        if r.get("changed") is False:
            msg = f"「{pid}」互链未发生变化，现有 {len(r['links'])} 条互链：{'、'.join(r['links']) or '（无）'}"
            if r.get("skipped"):
                msg += f"\n⚠ 已跳过 {len(r['skipped'])} 个无效目标（自链或不存在的页）：{'、'.join(r['skipped'])}"
            return msg
        if r.get("pending_review"):
            return (f"已为人工核验页「{r.get('title')}」提交待审修改"
                    f"（id={r.get('id')}，引用 {r.get('n_sources')} 篇）。"
                    "核验版和检索结果未被覆盖；请用户在应用里审阅差异。")
        state = "已入表可检索" if r.get("indexed") else "已存盘"
        tail = f"，互链 {len(r.get('links') or [])} 条" if r.get("links") else ""
        rev_tail = f"，rev={r['revision']}" if r.get("revision") else ""
        replay_tail = "（幂等重放）" if r.get("idempotent_replay") else ""
        verb = "追加到" if args.get("mode") == "append" else ("替换小节于" if args.get("mode") == "replace_section" else "写入")
        return (f"已{verb}「{r.get('title')}」"
                f"（id={r.get('id')}，kind={r.get('kind')}，{state}，引用 {r.get('n_sources')} 篇{tail}{rev_tail}）{replay_tail}。")

    if name == "set_wiki_theme":
        if not ensure_up():
            return _up_error()
        pid = str(args.get("page_id", "")).strip()
        if not pid:
            return "需要 page_id（来自 list_wiki）。"
        theme = str(args.get("theme", "") or "").strip()
        resp = _HTTP.post(URL + "/wiki/page/" + pid + "/theme",
                          json={"name": theme}, timeout=30)
        if resp.status_code != 200:
            return "设置主题失败：" + _err_of(resp)
        r = resp.json()
        effective = r.get("theme") or {}
        label = effective.get("name") or "未归类"
        source = effective.get("source") or "auto"
        action = (f"已固定到主题「{label}」" if source == "manual"
                  else f"已恢复自动归类（当前为「{label}」）")
        return f"「{pid}」{action}；正文、引用和人工核验状态均未改动。"

    if name == "set_wiki_links":
        if not ensure_up():
            return _up_error()
        pid = str(args.get("page_id", "")).strip()
        resp = _HTTP.post(URL + "/wiki/links/" + pid,
                          json={"links": args.get("links") or [], "mode": args.get("mode", "replace"),
                                "by_agent": True},   # 时间线标注：这是 agent 动的图
                          timeout=30)
        if resp.status_code != 200:
            return "写互链失败：" + _err_of(resp)
        r = resp.json()
        if r.get("changed") is False:
            msg = f"「{pid}」互链未发生变化，现有 {len(r['links'])} 条互链：{'、'.join(r['links']) or '（无）'}"
            if r.get("skipped"):
                msg += f"\n⚠ 已跳过 {len(r['skipped'])} 个无效目标（自链或不存在的页）：{'、'.join(r['skipped'])}"
            return msg
        if r.get("pending_review"):
            msg = (f"已为人工核验页「{pid}」提交互链待审修改："
                   f"{'、'.join(r['links']) or '（无互链）'}。核验版的互链和检索结果未改变。")
            if r.get("skipped"):
                msg += f"\n? 已跳过 {len(r['skipped'])} 个无效目标：{'、'.join(r['skipped'])}"
            return msg
        msg = f"「{pid}」现有 {len(r['links'])} 条互链：{'、'.join(r['links']) or '（无）'}"
        if r.get("skipped"):
            msg += f"\n⚠ 已跳过 {len(r['skipped'])} 个无效目标（自链或不存在的页）：{'、'.join(r['skipped'])}"
        return msg

    # ── gist 的 Lint 与 Ingest 编排 ──
    if name == "lint_wiki":
        if not ensure_up():
            return _up_error()
        resp = _HTTP.get(URL + "/wiki/lint", params={"min_mentions": args.get("min_mentions", 2)}, timeout=60)
        if resp.status_code != 200:
            return "体检失败：" + _err_of(resp)
        r = resp.json()
        if r.get("healthy"):
            return (f"综合层健康（共 {r['n_pages']} 页）：无孤儿页、无过时页、无断链、"
                    "无缺失/无效来源、无重复标题或研究问题。")
        iss = r["issues"]
        act_n = r.get("actionable_issues")
        act_str = f"（可操作待修 {act_n} 个）" if act_n is not None and act_n != r["n_issues"] else ""
        out = [f"综合层体检：{r['n_pages']} 页，发现 {r['n_issues']} 个问题{act_str}。\n"]
        # 每一类都必须有稳定标签；旧字典曾漏配 body_broken_link，一有正文断链整份报告就崩掉。
        label = {"orphan": "孤儿页（无任何互链）", "stale": "已标过时", "broken_link": "断链",
                 "body_broken_link": "正文互链指向不存在的页",
                 "no_sources": "无来源论文", "degraded": "降级页（未配 AI 模型时生成）",
                 "missing_concept": "被反复提及却无独立页的概念",
                 "invalid_source": "来源 key 在文献目录中不存在",
                 "source_replaced": "来源文献底层全文已替换",
                 "duplicate_scaffold": "重复标题或研究问题"}
        for k, items in iss.items():
            if not items:
                continue
            out.append(f"■ {label.get(k, k)}（{len(items)}）：")
            for x in items[:8]:
                pend_tag = " [已有待审修复]" if x.get("fix_pending_review") else ""
                if k in ("broken_link", "body_broken_link"):  # 二者条目同构：page_id/title/dangling
                    out.append(f"   - [{x['page_id']}] {x['title']} → 指向不存在的 {x['dangling']}{pend_tag}")
                elif k == "missing_concept":
                    out.append(f"   - 「{x['concept']}」被 {x['mentioned_in']} 个页提及")
                elif k == "invalid_source":
                    hint = "（可能是 " + "、".join(x.get("suggestions") or []) + "）" if x.get("suggestions") else ""
                    out.append(f"   - [{x['id']}] {x['title']} → {x['key']}{hint}{pend_tag}")
                else:
                    extra = f"（{x['reason']}）" if x.get("reason") else ""
                    out.append(f"   - [{x['id']}] {x['title']}{extra}{pend_tag}")
            if len(items) > 8:
                out.append(f"   …… 还有 {len(items) - 8} 个")
        out.append("\n建议动作：")
        out += [f"  · {s}" for s in r.get("suggestions", [])]
        return "\n".join(out)

    if name == "propose_wiki_updates":
        if not ensure_up():
            return _up_error()
        key = str(args.get("key", "")).strip()
        resp = _HTTP.get(URL + "/wiki/propose/" + key, params={"topk": args.get("topk", 12)}, timeout=90)
        if resp.status_code != 200:
            return "分析失败：" + _err_of(resp)
        r = resp.json()
        out = [f"论文 {key} 触及 {r['n_affected']} 个既有综合页：\n"]
        for a in r.get("affected", []):
            rel = "直接引用了这篇" if a["relation"] == "cites_this_source" else "同主题但未引用这篇"
            flag = "（已标过时）" if a.get("stale") else ""
            out.append(f"■ [{a['id']}] {a['kind']} · {a['title']}{flag}\n   关系：{rel}\n   建议：{a['action']}")
        for h in r.get("hints", []) or [r.get("note", "")]:
            if h:
                out.append(f"\n提示：{h}")
        return "\n".join(out)

    if name == "pending_wiki_updates":
        if not ensure_up():
            return _up_error()
        offset = max(0, int(args.get("offset", 0) or 0))
        limit = max(1, min(int(args.get("limit", 30) or 30), 100))
        resp = _HTTP.get(URL + "/wiki/suggestions",
                         params={"status": "pending", "offset": offset, "limit": limit}, timeout=30)
        if resp.status_code != 200:
            return "读取待办失败：" + _err_of(resp)
        data = resp.json() or {}; items = data.get("items") or []
        if not items:
            return "当前没有待处理的 wiki 更新建议（最近没有新深索的文献，或都已处理）。"
        n_new = sum(1 for it in items if it.get("kind") == "new_page")
        n_upd = len(items) - n_new
        parts = []
        if n_upd: parts.append(f"{n_upd} 篇影响既有综述页")
        if n_new: parts.append(f"{n_new} 篇是新主题候选")
        total = int(data.get("total") or len(items))
        out = [f"待处理共 {total} 篇；本页 {offset + 1}-{offset + len(items)}" +
               ("（" + "、".join(parts) + "）" if parts else "") + "，请逐一处理：\n"]
        for it in items:
            title = it.get("title") or it.get("key") or "?"
            if it.get("kind") == "new_page":
                out.append(f"■ {title}（key={it.get('key','')}）\n   🆕 新主题候选：{it.get('hint','') or '读原文后判断建页、并入已有页或无需写入'}")
            else:
                pages = it.get("pages") or []
                plist = "、".join(f"[{p.get('id','')}] {p.get('title','')}" for p in pages) or "（无具体页，深索后自查）"
                out.append(f"■ {title}（key={it.get('key','')}）\n   可能影响：{plist}")
        out.append("\n处理：影响既有页的 → get_wiki_page 看结论是否仍成立，被推翻→mark_stale + update_wiki_page、仍成立→跳过；"
                   "新主题候选 → read_source 后决定建页、并入或无需写入；每条最后调 resolve_wiki_suggestion 记录结果。")
        if data.get("next_offset") is not None:
            out.append(f"\n还有下一页：继续调 pending_wiki_updates(offset={data['next_offset']}, limit={limit})，不得在此提前结束。")
        return "\n".join(out)

    # ── 项目记忆读/写（同机直接读写文件，无需 server 端点；换 agent 无缝衔接的核心载体）──
    #    落点与硬约束的唯一事实源是 agent_ws（CLAUDE.md §5）；这里只负责组装视图、分段与措辞。
    if name == "read_project_memory":
        try:
            import agent_ws as AW
            import space_store as SS
            sid = SS.resolve_space_id(_resolve_tool_space(args), require_exists=True)
            if sid == "default":
                AW.ensure_scaffold()
            scope_raw = str(args.get("scope") or "core").strip()
            kind, topic = _memory_scope_parse(scope_raw)
            if kind is None:
                return ("读项目记忆失败：scope 只能是 core / tools:<子域> / topic:<主题名> / all，"
                        f"收到「{scope_raw}」。先用 scope=\"core\" 拿索引与清单，再照抄里面的名字。")
            if kind == "tooldom":
                found, disp, body = AW.read_memory_tooldom(topic, space_id=sid)
                if not found:
                    names = [x["name"] for x in AW.list_memory_tooldoms(space_id=sid)]
                    tip = ("；现有子域：" + "、".join(names)) if names else "；当前还没有任何工具经验子域"
                    return f"读项目记忆失败：没有名为「{topic}」的工具经验子域{tip}。"
                head = (f"工具经验《{disp}》（空间：{sid}）\n"
                        "这只是**一个作业子域**，不是项目记忆全部；开工闸门要的是 scope=\"core\"。")
                return _memory_paged(head, body, scope_raw, int(args.get("part") or 1))
            if kind == "tools":
                doms = AW.list_memory_tooldoms(space_id=sid)
                if not doms:
                    return ("工具经验还没有任何子域。作业经验用 "
                            "append_project_memory(target=\"tools:<子域>\") 建档。")
                rows = "\n".join(
                    f"- {d['name']} ｜ 何时该读: {d['when']} ｜ {d['chars']} 字 ｜ 改于 {d['modified']}"
                    for d in doms)
                return (f"工具经验索引（空间：{sid}，{len(doms)} 个子域，正文未读）\n"
                        "这只是索引，不是项目记忆全部；开工闸门要的是 scope=\"core\"。\n\n" + rows
                        + "\n\n取正文：read_project_memory(scope=\"tools:<子域>\")。")
            if kind == "topic":
                found, disp, body = AW.read_memory_topic(topic, space_id=sid)
                if not found:
                    names = [x["name"] for x in AW.list_memory_topics(space_id=sid)]
                    tip = ("；现有主题：" + "、".join(names)) if names else "；当前还没有任何主题档案"
                    return f"读项目记忆失败：没有名为「{topic}」的主题档案{tip}。"
                head = (f"主题档案《{disp}》（空间：{sid}）\n"
                        "这只是**一个主题**的档案，不是项目记忆全部；开工闸门要的是 scope=\"core\"。")
                return _memory_paged(head, body, scope_raw, int(args.get("part") or 1))
            head, body = _memory_view_text(AW, full=(kind == "all"), space_id=sid)
            if not body.strip():
                return "项目记忆文件尚未创建。"
            return _memory_paged(head, body, scope_raw, int(args.get("part") or 1))
        except Exception as e:
            return "读项目记忆失败：" + str(e)
    if name == "append_project_memory":
        try:
            import agent_ws as AW
            import space_store as SS
            sid = SS.resolve_space_id(_resolve_tool_space(args), require_exists=True)
            if sid == "default":
                AW.ensure_scaffold()
            ok, msg = AW.append_memory(target=str(args.get("target") or "core"),
                                       text=str(args.get("text") or ""),
                                       status=(args.get("status") if args.get("status") is not None else None),
                                       request_id=str(args.get("request_id") or ""),
                                       space_id=sid)
            return msg if ok else ("写项目记忆被拒绝：" + msg)
        except Exception as e:
            return "写项目记忆失败：" + str(e)
    if name == "set_memory_topic_status":
        try:
            import agent_ws as AW
            import space_store as SS
            sid = SS.resolve_space_id(_resolve_tool_space(args), require_exists=True)
            if sid == "default":
                AW.ensure_scaffold()
            ok, msg = AW.set_topic_status(str(args.get("topic") or ""),
                                          str(args.get("status") or ""),
                                          str(args.get("reason") or ""),
                                          space_id=sid)
            return msg if ok else ("改主题档案状态被拒绝：" + msg)
        except Exception as e:
            return "改主题档案状态失败：" + str(e)

    # ── EN-M1：论文写作工作流工具 ──────────────────────────────
    if name == "format_citation":
        if not ensure_up():
            return _up_error()
        key = str(args.get("key", "")).strip()
        if not key:
            return "需要 key（文献标识，来自 search_localkb / list_sources）。"
        params = {"style": args.get("style", "footnote")}
        if args.get("pdf_page") is not None:
            params["page"] = args["pdf_page"]
        elif args.get("position") is not None:
            params["position"] = args["position"]
        if args.get("locator"):
            params["locator"] = args["locator"]
        if args.get("article"):
            params["heading"] = args["article"]
        resp = _HTTP.get(URL + "/cite/" + key, params=params, timeout=30)
        if resp.status_code == 404:
            return f"知识库里没有 key={key} 的文献。先用 list_sources 或 search_localkb 确认 key。"
        if resp.status_code != 200:
            return f"排注失败：{_err_of(resp)}"
        r = resp.json()
        out = [r.get("formatted", "")]
        if r.get("page_estimated"):
            out.append("⚠ 页码为连续性推算值，请用 read_source 对照原文核对页码。")
        mf = r.get("missing_fields") or []
        if mf:
            out.append("⚠ 题录缺字段：" + "、".join(mf) + "——引注可能不完整，请人工补齐。")
        out.append("（引领词「参见/见/转引自」由作者按引用性质自定，本工具不加。）")
        return "\n".join(out)

    if name == "get_source_meta":
        if not ensure_up():
            return _up_error()
        key = str(args.get("key", "")).strip()
        if not key:
            return "需要 key（文献标识）。"
        resp = _HTTP.get(URL + "/paper/" + key, timeout=30)
        if resp.status_code == 404:
            return f"知识库里没有 key={key} 的文献。先用 list_sources 或 search_localkb 确认 key。"
        if resp.status_code != 200:
            return f"读取题录失败：{_err_of(resp)}"
        p = resp.json()
        flags = []
        if p.get("deep"):
            flags.append("已深索·可 read_source 读全文")
        elif p.get("has_fulltext", p.get("has_pdf")):
            flags.append(f"有{DF.format_label(p.get('fulltext_format') or '全文附件')}·未深索")
        else:
            flags.append("仅题录·无全文附件")
        if p.get("no_text"):
            flags.append("扫描件·不可抽文本")
        if p.get("statute_status"):
            flags.append("法条时效：" + p["statute_status"])
        obj_disp = p.get("objective_label_display") or p.get("objective_label") or ""
        underlying = p.get("underlying_objective_label") or ""
        if underlying and obj_disp and underlying not in obj_disp:
            obj_disp = f"{obj_disp}〔{underlying}〕"
        evaluation = " · ".join(x for x in (
            p.get("source_type_name"), obj_disp, p.get("band_name")
        ) if x)
        meta_jump = JL.make_jump_url(key, None, base_url=URL)
        if meta_jump:
            p["jump_url"] = meta_jump
        out = [f"《{p.get('title', '')}》 «key:{key}»" + (f"  [在 Zotero 打开]({meta_jump})" if meta_jump else ""),
               f"{p.get('author') or ((p.get('editors') or '') + ('（编）' if p.get('editors') else ''))}，{p.get('journal', '')}，{p.get('year', '')}"
               f"（{evaluation or p.get('itemtype', '')}）",
               f"官方页码：{p.get('official_pages') or '未知'}　收藏夹：{'、'.join(p.get('collections') or []) or '（无）'}",
               f"状态：{'；'.join(flags)}　入库：{str(p.get('ingested_at', ''))[:10]}"]
        if p.get("pdf_path"):
            out.append(f"本地 PDF 路径：{p['pdf_path']}")
        if p.get("text_layer_suspect") or (p.get("extract_status") or {}).get("text_layer_suspect"):
            out.append("⚠ 伪文本层预警：检测到疑似纯页码/乱码伪文本层，核对原文请用 render_source_page 渲染原页图片读图核验。")
        if p.get("bibliographic_abstract") or p.get("abstract"):
            out.append("题录摘要（来自 Zotero / 文献元数据）：" +
                       str(p.get("bibliographic_abstract") or p.get("abstract"))[:500])
        if p.get("retrieval_summary_valid"):
            out.append("检索摘要（SAC，用于语义检索）：" + str(p.get("retrieval_summary") or "")[:500])
        elif p.get("retrieval_summary_error"):
            out.append("⚠ 检索摘要（SAC）异常：" + str(p["retrieval_summary_error"]))
        else:
            out.append("检索摘要（SAC）：尚未生成")
        cb = p.get("cited_by_wiki") or []
        if cb:
            out.append(f"被 {len(cb)} 个综合页引用：" + "、".join(f"[{w.get('id')}] {w.get('title', '')}" for w in cb[:10]))
        else:
            out.append("尚无综合页引用这篇。")
        return "\n".join(out), p   # EN-M3：整份题录作 structuredContent

    if name == "similar_sources":
        if not ensure_up():
            return _up_error()
        key = str(args.get("key", "")).strip()
        if not key:
            return "需要 key（种子文献标识）。"
        resp = _HTTP.get(URL + "/similar/" + key, params={"topk": args.get("topk", 8)}, timeout=60)
        if resp.status_code != 200:
            return f"找相似失败：{_err_of(resp)}"
        r = resp.json()
        if not r.get("ok"):
            return ("这篇暂时算不了向量相似（需要语义索引 full 模式、且该篇已入向量表）。"
                    "可先 localkb_build(stage='semantic') 建语义索引，或改用 search_localkb 换关键词检索。")
        res = r.get("results") or []
        if not res:
            return f"没有找到与 {key} 相似的其它文献。"
        out = [f"与 «key:{key}» 向量最相近的 {len(res)} 篇（可据此扩展检索面）："]
        for i, x in enumerate(res, 1):
            tag = "📝综合" if x.get("is_wiki") else _eval_tag(x)
            out.append(f"[{i}] ({tag}) {x.get('citation')}  «key:{x.get('key', '')}»")
        return "\n".join(out)

    if name == "whats_new":
        if not ensure_up():
            return _up_error()
        days = max(1, int(args.get("days", 7) or 7))
        limit = max(1, int(args.get("limit", 20) or 20))
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        resp = _HTTP.get(URL + "/papers",
                         params={"sort": "ingested", "since": since, "limit": limit}, timeout=30)
        if resp.status_code != 200:
            return f"查询失败：{_err_of(resp)}"
        items = resp.json().get("papers", [])
        # 双保险：后端 since 未生效时（老版本），按返回的 ingested_at 在客户端再筛一遍
        items = [p for p in items if str(p.get("ingested_at", ""))[:10] >= since][:limit]
        if not items:
            return f"最近 {days} 天没有新入库的文献。"
        out = [f"最近 {days} 天新入库 {len(items)} 篇（按入库时间倒序）："]
        for p in items:
            out.append(f"- «key:{p.get('key')}» {p.get('title', '')}"
                       f"（{p.get('author', '')} {p.get('year', '')}，{p.get('journal', '')}"
                       f"，入库 {str(p.get('ingested_at', ''))[:10]}）")
        out.append("想知道这些新篇动了哪些综合页？对关心的篇逐一调 propose_wiki_updates / get_wiki_page。")
        # affected_pages 恒为空数组：对每篇现跑 propose 太贵，语义在工具描述里已申明
        return "\n".join(out), {"since": since, "days": days,
                                "new_papers": items, "affected_pages": []}

    if name == "add_source":
        if not ensure_up():
            return _up_error()
        path = str(args.get("path", "")).strip()
        if not path:
            return "需要 path（PDF、EPUB、DOCX、Markdown 或 TXT 的本机绝对路径）。"
        resp = _HTTP.post(URL + "/ingest/local_path",
                          json={"path": path, "note": args.get("note") or None}, timeout=300)
        if resp.status_code != 200:
            # zotero 模式返回 400，detail 已提示把全文附件附到 Zotero 条目上。
            return f"收录失败：{_err_of(resp)}"
        r = resp.json()
        if not r.get("ok"):
            return "收录失败：" + str(r.get("hint") or r.get("detail") or r)
        if r.get("status") == "duplicate":
            return f"这份全文文件已在库里（key={r.get('key')}），未重复收录。"
        out = [f"已收进知识库（key={r.get('key')}）。题录由 AI 自动抽取，**待人工核对**（应用里标「题录待核对」）。"]
        if r.get("building"):
            out.append("建库在后台进行中，稍后可用 localkb_status / deep_status 查进度。")
        if r.get("hint"):
            out.append(str(r["hint"]))
        return "\n".join(out)

    if name == "add_statute":
        if not ensure_up():
            return _up_error()
        payload = {k: args.get(k) for k in (
            "title", "short_title", "issuing_authority", "passed_date", "revision_dates",
            "effective_date", "legal_level", "document_number", "source_url", "fetched_at",
            "version_label", "validity_status", "body_markdown", "summary", "confirm",
            "confirmation_token", "confirm_unofficial") if args.get(k) is not None}
        resp = _HTTP.post(URL + "/statutes/add", json=payload, timeout=300)
        if resp.status_code != 200:
            return f"法规入库失败：{_err_of(resp)}"
        r = resp.json()
        if r.get("requires_confirmation"):
            p = r.get("preview") or {}
            official = "官方白名单" if p.get("official_source") else "非白名单来源"
            summary_quality = p.get("summary_quality") or {}
            summary_line = (f"- 检索摘要：{p.get('summary_chars')} 字，质量检查通过\n"
                            if summary_quality.get("provided") else
                            "- 检索摘要：未提供；确认入库后会计入摘要缺失，可再调用 submit_agent_summaries 补写\n")
            return (f"法规已通过预检，但**尚未落盘**：\n"
                    f"- {p.get('title')}（{p.get('statute_version_label') or '版本未标注'}，{p.get('validity_status')}）\n"
                    f"- 制定机关：{p.get('issuing_authority')}；来源：{p.get('source_host')}（{official}）\n"
                    f"- 条文：{p.get('article_count')} 条，{p.get('first_article')} 至 {p.get('last_article')}\n"
                    f"- 正文 SHA-256：{p.get('body_sha256')}\n"
                    f"{summary_line}"
                    f"请把以上预览交给用户确认。确认后用完全相同的正文和元数据，传 "
                    f"confirm=true、confirmation_token={r.get('confirmation_token')} 再调用；"
                    f"任何字段变化都会令令牌失效。")
        if r.get("status") == "duplicate":
            return (f"该法规版本已存在（key={r.get('key')}），正文哈希一致，未重复写入。\n"
                    f"{r.get('summary_hint') or ''}").strip()
        out = [f"法规已写入独立本地法规库（key={r.get('key')}，状态={r.get('validity_status')}）。"]
        for change in r.get("status_changes") or []:
            cited = change.get("cited_by_wiki") or []
            out.append(f"- 版本状态变化：{change.get('key')} {change.get('old_status') or '未标注'} → "
                       f"{change.get('new_status')}；引用它的 Wiki 页 {len(cited)} 个。")
        if r.get("building"):
            out.append("已开始增量建索引；完成后可按 statute 范围检索并按条读取。")
        elif r.get("queued"):
            out.append("当前有其它构建任务在运行，已自动排队将在本轮结束后自动刷新题录并索引条文。")
        else:
            out.append("当前未启动建索引；请在现有维护任务结束后调用 localkb_build 更新。")
        if r.get("summary_hint"):
            out.append(str(r["summary_hint"]))
        return "\n".join(out)

    # ── 轻量结构化研究矩阵表（.table.json）──
    if name in ("table_create", "table_query", "table_upsert", "table_patch", "table_export"):
        if not ensure_up():
            return _up_error()
        ep_map = {
            "table_create": "/table/create",
            "table_query": "/table/query",
            "table_upsert": "/table/upsert",
            "table_patch": "/table/patch",
            "table_export": "/table/export",
        }
        payload = {k: v for k, v in args.items() if v is not None}
        payload["space"] = _resolve_tool_space(args)
        resp = _HTTP.post(URL + ep_map[name], json=payload, timeout=60)
        if resp.status_code == 409:
            return "表格版本冲突：" + _err_of(resp)
        if resp.status_code != 200:
            return f"{_TOOL_TITLES.get(name, name)}失败：{_err_of(resp)}"
        r = resp.json()
        if name == "table_create":
            act = "新建" if r.get("created") else "更新表结构"
            replay = "（幂等重放）" if r.get("idempotent_replay") else ""
            return (f"已{act}研究表格「{r.get('title')}」（{r.get('n_columns')} 列，{r.get('n_rows')} 行，"
                    f"revision={r.get('revision')}，路径：{r.get('path')}）{replay}。")
        if name == "table_query":
            if "tables" in r:
                tabs = r.get("tables") or []
                if not tabs:
                    return "当前还没有任何 `.table.json` 研究表格；可用 table_create 新建。"
                lines = [f"共有 {r.get('total', len(tabs))} 张研究表格："]
                for t in tabs[:30]:
                    lines.append(f"- 「{t.get('title')}」（{t.get('n_rows')} 行 · {t.get('n_columns')} 列 · rev={t.get('revision')}）{t.get('path')}")
                return "\n".join(lines), r
            cols = r.get("columns") or []
            rows = r.get("rows") or []
            lines = [f"研究表格「{r.get('title')}」（总 {r.get('total_rows')} 行，命中 {r.get('filtered_rows')} 行，本次返回 {len(rows)} 行，revision={r.get('revision')}）："]
            lines.append("列定义：" + " | ".join(f"{c.get('id')}({c.get('type')})" for c in cols))
            for rw in rows[:40]:
                lines.append(f"- [{rw.get('row_id')}] " + json.dumps(rw.get("cells") or {}, ensure_ascii=False))
            return "\n".join(lines), r
        if name == "table_upsert":
            replay = "（幂等重放）" if r.get("idempotent_replay") else ""
            return (f"表格已更新：新增 {r.get('inserted', 0)} 行，覆盖更新 {r.get('updated', 0)} 行，"
                    f"总计 {r.get('total_rows', 0)} 行，新 revision={r.get('revision')}{replay}。")
        if name == "table_patch":
            replay = "（幂等重放）" if r.get("idempotent_replay") else ""
            return (f"表格已局部修补 {r.get('patched_rows', 0)} 行，总计 {r.get('total_rows', 0)} 行，"
                    f"新 revision={r.get('revision')}{replay}。")
        if name == "table_export":
            return (f"已导出表格（{r.get('format')}，{r.get('n_rows', 0)} 行）到：{r.get('path') or r.get('out_path')}。")

    # ── 波次 2B 新增 7 个高凝聚力工具 ──
    if name == "set_page_override":
        if not ensure_up():
            return _up_error()
        act = str(args.get("action") or "set").strip().lower()
        key = str(args.get("key") or "").strip()
        if act == "list":
            resp = _HTTP.get(URL + "/pagemap/overrides", timeout=30)
            if resp.status_code != 200:
                return f"查询页码覆盖失败：{_err_of(resp)}"
            r = resp.json()
            items = r.get("overrides") or []
            if not items:
                return "当前没有人工核准的印刷页码覆盖记录。"
            lines = [f"当前共有 {len(items)} 条人工核准印刷页码覆盖："]
            for it in items:
                lines.append(
                    f"- [{it.get('key') or it.get('stem')}] rule={json.dumps(it.get('rule'), ensure_ascii=False)}"
                    + (f" ｜ 备注：{it.get('note')}" if it.get("note") else "")
                )
            return "\n".join(lines)
        if act == "get":
            if not key:
                return "查询单篇覆盖需要提供 key。"
            resp = _HTTP.get(URL + "/pagemap/overrides", timeout=30)
            if resp.status_code != 200:
                return f"查询页码覆盖失败：{_err_of(resp)}"
            import textutil as _TU
            stem = _TU.safe_name(key)
            hit = next((it for it in (resp.json().get("overrides") or [])
                        if it.get("key") == key or it.get("stem") == stem), None)
            if not hit:
                return f"文献 {key} 当前没有设置人工页码覆盖。"
            return json.dumps(hit, ensure_ascii=False, indent=2)
        if act == "clear":
            if not key:
                return "清除页码覆盖需要提供 key。"
            from urllib.parse import quote as _url_quote
            resp = _HTTP.delete(URL + "/pagemap/override/" + _url_quote(key, safe=""), timeout=30)
            if resp.status_code != 200:
                return f"清除页码覆盖失败：{_err_of(resp)}"
            r = resp.json()
            return (f"已清除文献 {key} 的印刷页码覆盖，恢复自动检测。" if r.get("removed")
                    else f"文献 {key} 本就没有设置印刷页码覆盖。")
        if not key:
            return "设置页码覆盖需要提供 key。"
        page_map = args.get("page_map")
        if not isinstance(page_map, dict) or not page_map:
            return "设置页码覆盖需要非空 page_map 字典（如 {\"1\": 65}、{\"offset\": 64} 或 {\"start_pdf\": 1, \"start_printed\": 65}）。"
        resp = _HTTP.post(URL + "/pagemap/override",
                          json={"key": key, "page_map": page_map, "note": str(args.get("note") or "")},
                          timeout=30)
        if resp.status_code != 200:
            return f"设置页码覆盖失败：{_err_of(resp)}"
        ov = (resp.json() or {}).get("override") or {}
        return (f"已保存文献 {ov.get('key') or key} 的人工核准印刷页码覆盖："
                f"{json.dumps(ov.get('rule') or page_map, ensure_ascii=False)}"
                + (f"（备注：{ov.get('note')}）" if ov.get("note") else "") + "。")

    if name == "render_source_page":
        if not ensure_up():
            return _up_error()
        key = str(args.get("key") or "").strip()
        if not key:
            return "需要 key（PDF 文献标识）。"
        payload = {"key": key, "pdf_page": int(args["pdf_page"]), "dpi": int(args.get("dpi") or 160)}
        resp = _HTTP.post(URL + "/source/render_page", json=payload, timeout=60)
        if resp.status_code != 200:
            return f"渲染 PDF 原页失败：{_err_of(resp)}"
        r = resp.json()
        return (f"已将《{r.get('title') or key}》PDF 第 {r.get('pdf_page')} 页渲染为 PNG 图片（只读，未修改原 PDF）：\n"
                f"- 图片路径：{r.get('path')}\n"
                f"- 分辨率：{r.get('width')}×{r.get('height')} px（dpi={r.get('dpi')}，{r.get('size_bytes')} bytes）")

    if name == "compact_project_memory":
        import space_store as SS
        try:
            src_sid = SS.resolve_space_id(_resolve_tool_space(args), require_exists=True)
        except ValueError as e:
            return f"项目记忆压缩搬迁失败：{e}"
        raw_dst = str(args.get("dst_space") or "").strip()
        dst_sid = src_sid
        if raw_dst:
            try:
                dst_sid = SS.resolve_space_id(raw_dst, require_exists=True)
            except ValueError as e:
                return f"项目记忆压缩搬迁失败：目标空间无效或不存在——{e}"
            fence_err = _compact_cross_space_fence_error(src_sid, dst_sid)
            if fence_err:
                return fence_err
        if not ensure_up():
            return _up_error()
        payload = {
            "source": str(args.get("source") or "core"),
            "target": str(args.get("target") or "log"),
            "entry_snippets": args.get("entry_snippets"),
            "summary_pointer": str(args.get("summary_pointer") or ""),
            "dry_run": bool(args.get("dry_run", False)),
            "src_space": src_sid,
        }
        if raw_dst:
            payload["dst_space"] = dst_sid
        resp = _HTTP.post(URL + "/memory/compact", json=payload, timeout=60)
        if resp.status_code != 200:
            return f"项目记忆压缩搬迁失败：{_err_of(resp)}"
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)

    if name == "audit_draft":
        if not ensure_up():
            return _up_error()
        payload = {
            "path": str(args.get("path") or "").strip(),
            "mode": str(args.get("mode") or "draft"),
            "profile": str(args.get("profile") or "general"),
        }
        if args.get("custom_rules") is not None:
            payload["custom_rules"] = args["custom_rules"]
        resp = _HTTP.post(URL + "/tools/audit_draft", json=payload, timeout=60)
        if resp.status_code != 200:
            return f"文稿体检失败：{_err_of(resp)}"
        r = resp.json()
        status = "✅ 通过" if r.get("ok") else "❌ 未通过"
        adv_total = sum(len(v) for v in (r.get("advisories") or {}).values() if isinstance(v, list))
        summary = (f"文稿体检结果：{status}（mode={r.get('mode')}，profile={r.get('profile')}，"
                   f"硬失败={r.get('hard_fail_total', 0)}，污染命中={r.get('pollution_total', 0)}，"
                   f"体例提示={adv_total}）")
        return summary + "\n" + json.dumps(r, ensure_ascii=False, indent=2)

    if name == "docx_toolkit":
        if not ensure_up():
            return _up_error()
        payload = {k: v for k, v in args.items() if v is not None}
        resp = _HTTP.post(URL + "/tools/docx_kit", json=payload, timeout=180)
        if resp.status_code != 200:
            return f"docx_toolkit 执行失败：{_err_of(resp)}"
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)

    if name == "zotero_live_citations":
        if not ensure_up():
            return _up_error()
        payload = {k: v for k, v in args.items() if v is not None}
        resp = _HTTP.post(URL + "/tools/zotero_fields", json=payload, timeout=180)
        if resp.status_code != 200:
            return f"zotero_live_citations 执行失败：{_err_of(resp)}"
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)

    if name == "list_journal_catalogs":
        if not ensure_up():
            return _up_error()
        params = {}
        if args.get("discipline"):
            params["discipline"] = str(args["discipline"]).strip()
        resp = _HTTP.get(URL + "/grading/catalogs", params=params, timeout=30)
        if resp.status_code != 200:
            return f"查询客观期刊目录失败：{_err_of(resp)}"
        r = resp.json()
        cats = r.get("catalogs") or []
        lines = [
            f"客观期刊目录登记（学科：{r.get('discipline') or '当前默认'}，"
            f"最近核查：{r.get('last_checked') or '未知'}，下次复核：{r.get('next_check') or '未知'}）："
        ]
        for c in cats:
            active_flag = "✓启用" if c.get("active_in_discipline") else "未启用"
            lines.append(
                f"- [{active_flag}] {c.get('name') or c.get('label') or c.get('catalog')}（{c.get('catalog')}）："
                f"版本 {c.get('edition') or '未标注'} ｜ 来源：{c.get('source') or '未知'} ｜ 核查：{c.get('last_checked') or '未知'}"
            )
        return "\n".join(lines)

    if name == "list_spaces":
        import space_store as SS
        spaces = SS.list_spaces(include_archived=bool(args.get("include_archived", False)))
        out = {
            "active_space": _SESSION.get("active_space", "default"),
            "read_spaces": sorted(_SESSION.get("read_spaces") or set()),
            "spaces": spaces,
            "templates": SS.list_templates(),
        }
        return json.dumps(out, ensure_ascii=False, indent=2)

    if name == "create_space":
        import space_store as SS
        res = SS.create_space(
            space_id=str(args.get("space_id") or ""),
            name=str(args.get("name") or ""),
            template=str(args.get("template") or "blank"),
            description=str(args.get("description") or ""),
            strict_isolation=args.get("strict_isolation"),
        )
        return json.dumps({"ok": True, "space": res}, ensure_ascii=False, indent=2)

    if name == "switch_space":
        import space_store as SS
        sid = SS.resolve_space_id(str(args.get("space") or ""), require_exists=True)
        prev = _SESSION.get("active_space", "default")
        _SESSION["active_space"] = sid
        sp = SS.get_space(sid)
        gate_open = sid in (_SESSION.get("read_spaces") or set())
        note = ""
        if sp.get("strict_isolation") and prev != sid and (_SESSION.get("read_spaces") or set()):
            note = "（提示：目标空间为强隔离空间，当前会话此前已载入其他空间记忆；为彻底避免对话上下文串味，建议优先另开全新对话。）"
        res = {
            "ok": True,
            "previous_space": prev,
            "active_space": sid,
            "space": sp,
            "memory_gate_open": gate_open,
            "next_step": (
                "本空间记忆闸门已开，可直接工作。" if gate_open
                else f"请先调用 read_project_memory(space=\"{sid}\") 读取本空间记忆并打开权限闸门。"
            ) + note,
        }
        return json.dumps(res, ensure_ascii=False, indent=2)

    if name == "sync_memory_topic_index":
        import agent_ws as AW
        import space_store as SS
        sid = SS.resolve_space_id(_resolve_tool_space(args), require_exists=True)
        res = AW.sync_topic_index(space_id=sid, dry_run=bool(args.get("dry_run", False)))
        return json.dumps(res, ensure_ascii=False, indent=2)

    if name == "migrate_space_assets":
        import space_store as SS
        res = SS.migrate_assets(
            src_space=str(args.get("src_space") or "default"),
            dst_space=str(args.get("dst_space") or ""),
            memory_snippets=args.get("memory_snippets"),
            memory_target=str(args.get("memory_target") or "core"),
            summary_pointer=str(args.get("summary_pointer") or ""),
            skills=args.get("skills"),
            tools=args.get("tools"),
            tasks=args.get("tasks"),
            outputs=args.get("outputs"),
            create_if_missing=args.get("create_if_missing"),
            allow_locked=bool(args.get("allow_locked", False)),
            allow_shared=bool(args.get("allow_shared", False)),
            dry_run=bool(args.get("dry_run", True)),
            confirm=bool(args.get("confirm", False)),
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    return f"未知工具：{name}"


# ══ resources / prompts 的读取实现 ══
def read_resource(uri):
    if uri == "localkb://browser":
        import dedicated_browser as DB
        return json.dumps(DB.discovery(), ensure_ascii=False, indent=2), "application/json"
    if uri == "localkb://spaces":
        import space_store as SS
        payload = {
            "active_space": _SESSION.get("active_space", "default"),
            "spaces": SS.list_spaces(include_archived=False),
            "templates": SS.list_templates(),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2), "application/json"
    if uri == "localkb://schema":
        return _wiki_schema_text() or "（WIKI.md 尚未生成）", "text/markdown"
    if uri == "localkb://memory" or (uri.startswith("localkb://space/") and uri.endswith("/memory")):
        # 与 read_project_memory 的 core 视图同口径（含工具经验索引与主题清单、两者都不含正文）：
        # 这条是闸门的第二条放行路径，两边口径必须一致，否则「读资源开了闸却没拿到 core」。
        try:
            import agent_ws as AW
            import space_store as SS
            if uri == "localkb://memory":
                sid = str(_SESSION.get("active_space") or "default")
            else:
                raw_sid = uri[len("localkb://space/"):-len("/memory")].strip("/")
                sid = SS.resolve_space_id(raw_sid, require_exists=True)
            if sid == "default":
                AW.ensure_scaffold()
            head, body = _memory_view_text(AW, full=False, space_id=sid)
            if not body.strip():
                return "（项目记忆尚未创建）", "text/markdown"
            return ((head + "\n\n" + body) if head else body), "text/markdown"
        except Exception as e:
            return f"（读项目记忆失败：{e}）", "text/markdown"
    if not ensure_up():
        raise RuntimeError(_LAST_HEALTH_ERROR or "知识库服务启动失败")
    if uri == "localkb://index":
        r = _HTTP.get(URL + "/wiki/list", timeout=30).json()
        return json.dumps(r, ensure_ascii=False, indent=1), "application/json"
    if uri == "localkb://lint":
        r = _HTTP.get(URL + "/wiki/lint", timeout=60).json()
        return json.dumps(r, ensure_ascii=False, indent=1), "application/json"
    if uri.startswith("localkb://page/"):
        pid = uri[len("localkb://page/"):]
        resp = _HTTP.get(URL + "/wiki/page/" + pid, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"无此综合页：{pid}")
        return resp.json().get("markdown", ""), "text/markdown"
    raise RuntimeError(f"未知资源 uri：{uri}")

def _watch_parent():
    """父进程（MCP 客户端，如 Claude Code）消失后自退，避免孤儿 mcp_server 常驻堆积。
    背景（用户 2026-07-16 实测机器上攒了好几个 mcp_server）：正常断开时客户端会关掉 stdin →
    下面的 `for line in sys.stdin` 收到 EOF 自然退出。但 Windows 上父进程被杀/会话关闭而管道没干净关掉时，
    这个 for 会永久阻塞、进程变孤儿。于是补一个「父进程活着→死了」的看门狗兜底。
    ★安全边界（务必守住，别改坏应用招牌功能）：
      · 句柄在启动时（父进程一定还活着，因为是它 spawn 的我）一次性打开，只认这个具体进程——不受 PID 复用影响；
      · 只在 GetExitCodeProcess 明确报「已退出」时才退；打不开句柄就直接放弃守护，退回 stdin-EOF 老行为，绝不误退；
      · Windows 绝不用 os.kill(pid,0) 探测——那是 TerminateProcess 强杀（见 CLAUDE.md §7 / launcher 同款坑）。
    治不了的情形（不夸大）：同一会话内客户端重连、把旧连接丢一边但父进程仍活着——父还在，这里无从判定。"""
    try:
        ppid = os.getppid()
    except Exception:
        return
    if not ppid or ppid <= 0:
        return
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k = ctypes.windll.kernel32
            # 64 位 Windows 的 HANDLE 不能沿用 ctypes 默认 c_int 返回值，否则 OpenProcess
            # 结果会被截断，GetExitCodeProcess 永远失败、守护线程静默失效。
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k.GetExitCodeProcess.restype = wintypes.BOOL
            h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(ppid))
            if not h:
                return   # 开不了父句柄：放弃守护（不误退）
            code = wintypes.DWORD()
            while True:
                time.sleep(5)
                try:
                    ok = k.GetExitCodeProcess(h, ctypes.byref(code))
                    if ok and code.value != STILL_ACTIVE:
                        log("父进程（MCP 客户端）已退出，mcp_server 自退，清掉孤儿进程")
                        os._exit(0)
                except Exception:
                    pass
        except Exception:
            return   # ctypes 出任何岔子都不守护，宁可不退也别误杀
    else:
        while True:
            time.sleep(5)
            try:
                os.kill(int(ppid), 0)   # POSIX 上 sig 0 才是非破坏性探测（与 Windows 相反）
            except ProcessLookupError:
                log("父进程（MCP 客户端）已退出，mcp_server 自退，清掉孤儿进程")
                os._exit(0)
            except Exception:
                pass   # 权限等其它错：视作还活着，不误退

def _compact_cross_space_fence_error(src_sid, dst_sid):
    """校验 compact_project_memory 的跨空间与强隔离安全围栏。"""
    import space_store as SS
    active_sid = SS.resolve_space_id(_SESSION.get("active_space") or "default", require_exists=False)
    try:
        active_meta = SS.get_space(active_sid)
    except ValueError:
        active_meta = {}
    try:
        src_meta = SS.get_space(src_sid)
    except ValueError:
        src_meta = {}
    try:
        dst_meta = SS.get_space(dst_sid)
    except ValueError:
        dst_meta = {}

    if dst_sid == src_sid and dst_sid == active_sid:
        return ""
    if active_meta.get("strict_isolation") and dst_sid != active_sid:
        return (
            f"安全围栏拦截：当前会话位于强隔离空间「{active_sid}」（strict_isolation=true），"
            f"严禁通过 compact_project_memory 向其他空间「{dst_sid}」写入记忆。"
        )
    if src_meta.get("strict_isolation") and dst_sid != src_sid:
        return (
            f"安全围栏拦截：源空间「{src_sid}」为强隔离空间（strict_isolation=true），"
            f"严禁通过 compact_project_memory 向其他空间「{dst_sid}」搬迁写入记忆。"
        )
    if dst_meta.get("strict_isolation") and dst_sid != active_sid:
        return (
            f"安全围栏拦截：目标空间「{dst_sid}」为强隔离空间（strict_isolation=true），"
            f"严禁从当前空间「{active_sid}」跨空间向其写入记忆。"
        )
    active_non_academic = active_meta.get("kb_policy") == "memory_only"
    src_non_academic = src_meta.get("kb_policy") == "memory_only"
    dst_is_academic = (dst_sid == SS.DEFAULT_SPACE_ID) or (dst_meta.get("kb_policy") == "academic_rag")
    if (active_non_academic or src_non_academic) and dst_is_academic:
        return (
            f"安全围栏拦截：当前会话/源空间（active={active_sid}, src={src_sid}）属于非学术空间（memory_only），"
            f"严禁通过 compact_project_memory 向默认学术空间「{dst_sid}」写入记忆。"
        )
    return ""


def main():
    if sys.stdin is None or sys.stdout is None:
        log("启动中止：sys.stdin 或 sys.stdout 为 None（无标准输入输出管道）。"
            "请通过支持 stdio 管道的 MCP 客户端启动 mcp_server.py，勿直接双击运行。")
        return
    import backup_runner
    if backup_runner.active_paperpiggy_restore(C.DATA):
        log("小猪正在原位恢复，暂不启动 MCP；请恢复完成后重新连接。", persist=False)
        return
    log("MCP server 就绪（stdio）")
    threading.Thread(target=_watch_parent, daemon=True).start()
    negotiated_protocol = PROTO
    _SESSION["active_space"] = "default"
    _SESSION["read_spaces"] = set()
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception as e:
                send({"jsonrpc": "2.0", "id": None,
                      "error": {"code": -32700, "message": "Parse error: " + str(e)}})
                continue
            if not isinstance(req, dict):   # 非对象 JSON 行（数组/字符串/数字…）：req.get 会 AttributeError 崩掉整个进程
                send({"jsonrpc": "2.0", "id": None,
                      "error": {"code": -32600, "message": "Invalid Request"}})
                continue
            m, rid = req.get("method"), req.get("id")
            if m == "initialize":
                # 技能不再自动装进 <cwd>/.claude/skills（避免在用户目录里节外生枝多一个文件夹）。
                # 统一以「0_Agent资料库/技能/」的一文件一工作流为落点：任何 AI 助手（含 Claude）先列出并读取匹配文件，
                # initialize 的 instructions 已指向该目录。见 agent_ws.ensure_scaffold 写入的内置与扩展工作流。
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                requested = str(params.get("protocolVersion") or "")
                negotiated_protocol = requested if requested in SUPPORTED_PROTOCOLS else PROTO
                # initialize 里的内联内容只是启动快照，可能截断或在握手后变旧。
                # 每次会话都必须显式完整读取一次对应空间的项目记忆，才开放其余 PaperPiggy 工具。
                _SESSION["active_space"] = "default"
                _SESSION["read_spaces"] = set()
                send({"jsonrpc": "2.0", "id": rid, "result": {
                    "protocolVersion": negotiated_protocol,
                    "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                    # 版本号不再硬编码：唯一事实源是 config.APP_VERSION（发版只改那一处）
                    "serverInfo": {"name": C.MCP_NAME, "version": C.APP_VERSION},
                    "instructions": instructions()}})
            elif m == "tools/list":
                send({"jsonrpc": "2.0", "id": rid,
                      "result": {"tools": tools_for_protocol(negotiated_protocol)}})
            elif m == "tools/call":
                try:
                    params = req.get("params")
                    if not isinstance(params, dict):
                        raise ValueError("params 必须是对象")
                    name = params.get("name")
                    args = params.get("arguments", {})
                    tool_def = next((tool for tool in TOOLS if tool["name"] == name), None)
                    if tool_def is None:
                        raise ValueError("未知工具：" + str(name))
                    if not isinstance(args, dict):
                        raise ValueError("arguments 必须是对象")
                    _validate_json_value(args, tool_def.get("inputSchema") or {}, "arguments")
                    target_space = _resolve_tool_space(args)
                    if name not in _PRE_GATE_TOOLS and target_space not in _SESSION["read_spaces"]:
                        sp_hint = (
                            f"（当前目标空间：{target_space}；请调用 read_project_memory(space=\"{target_space}\")）"
                            if target_space != "default" else ""
                        )
                        send({"jsonrpc": "2.0", "id": rid, "result": {
                            "content": [{"type": "text", "text":
                                         "项目记忆尚未读取。开始任何任务前必须先调用 read_project_memory，"
                                         f"完整读取成功后再重试本工具。Agent 自己的 auto memory 不能替代这一步。{sp_hint}"}],
                            "isError": True,
                        }})
                        continue
                    # Tier 3 红线②：非学术空间严禁写入学术库/综述库，在门禁层直接拦截返回 isError=True
                    import space_store as SS
                    if name in SS.ACADEMIC_WRITE_MCP_TOOLS and not SS.is_academic_write_allowed(target_space):
                        send({"jsonrpc": "2.0", "id": rid, "result": {
                            "content": [{"type": "text", "text": SS.academic_write_block_reason(target_space, name)}],
                            "isError": True,
                        }})
                        continue
                    if name == "compact_project_memory" and str(args.get("dst_space") or "").strip():
                        raw_dst = str(args.get("dst_space") or "").strip()
                        try:
                            dst_sid = SS.resolve_space_id(raw_dst, require_exists=True)
                        except ValueError as e:
                            send({"jsonrpc": "2.0", "id": rid, "result": {
                                "content": [{"type": "text", "text": f"目标空间无效或不存在：{e}"}],
                                "isError": True,
                            }})
                            continue
                        if dst_sid != target_space and dst_sid not in _SESSION["read_spaces"]:
                            send({"jsonrpc": "2.0", "id": rid, "result": {
                                "content": [{"type": "text", "text":
                                             f"目标空间「{dst_sid}」的项目记忆尚未读取。"
                                             f"跨空间搬迁记忆前必须先调用 read_project_memory(space=\"{dst_sid}\")，"
                                             "完整读取成功后再重试。"}],
                                "isError": True,
                            }})
                            continue
                        fence_err = _compact_cross_space_fence_error(target_space, dst_sid)
                        if fence_err:
                            send({"jsonrpc": "2.0", "id": rid, "result": {
                                "content": [{"type": "text", "text": fence_err}],
                                "isError": True,
                            }})
                            continue
                    # 结构化运行日志：唯一工具执行入口，包一层即全覆盖。
                    with TL.step("mcp", name, args) as _s:
                        out = do_tool(name, args)
                        _s.note(chars=len(out[0] if isinstance(out, tuple) else out or ""))
                    text, sc = out if isinstance(out, tuple) else (out, None)
                    if (name == "read_project_memory" and _memory_scope_opens_gate(args)
                            and _project_memory_read_succeeded(text)):
                        resolved_sid = SS.resolve_space_id(target_space, require_exists=False)
                        _SESSION["read_spaces"].add(resolved_sid)
                        if args.get("space"):
                            _SESSION["active_space"] = resolved_sid
                    result = {"content": [{"type": "text", "text": text}]}
                    if negotiated_protocol in STRUCTURED_PROTOCOLS and "outputSchema" in tool_def:
                        structured = sc if isinstance(sc, dict) else _structured_fallback(name, args, text)
                        if isinstance(structured, dict):
                            result["structuredContent"] = structured
                    send({"jsonrpc": "2.0", "id": rid, "result": result})
                except (KeyError, TypeError, ValueError) as e:
                    send({"jsonrpc": "2.0", "id": rid,
                          "error": {"code": -32602, "message": str(e)}})
                except Exception as e:
                    send({"jsonrpc": "2.0", "id": rid,
                          "result": {"content": [{"type": "text", "text": "错误：" + str(e)}], "isError": True}})
            elif m == "resources/list":
                send({"jsonrpc": "2.0", "id": rid, "result": {"resources": RESOURCES}})
            elif m == "resources/templates/list":
                # EN-M4：声明 localkb://page/{id} 与 localkb://space/{space_id}/memory 模板
                send({"jsonrpc": "2.0", "id": rid, "result": {"resourceTemplates": RESOURCE_TEMPLATES}})
            elif m == "resources/read":
                try:
                    uri = req["params"]["uri"]
                    text, mime = read_resource(uri)
                    if uri == "localkb://memory" and _project_memory_read_succeeded(text):
                        _SESSION["read_spaces"].add(str(_SESSION.get("active_space") or "default"))
                    elif uri.startswith("localkb://space/") and uri.endswith("/memory") and _project_memory_read_succeeded(text):
                        import space_store as SS
                        raw_sid = uri[len("localkb://space/"):-len("/memory")].strip("/")
                        sid = SS.resolve_space_id(raw_sid, require_exists=True)
                        _SESSION["read_spaces"].add(sid)
                        _SESSION["active_space"] = sid
                    send({"jsonrpc": "2.0", "id": rid,
                          "result": {"contents": [{"uri": uri, "mimeType": mime, "text": text}]}})
                except Exception as e:
                    send({"jsonrpc": "2.0", "id": rid,
                          "error": {"code": -32602, "message": str(e)}})
            elif m == "prompts/list":
                send({"jsonrpc": "2.0", "id": rid, "result": {"prompts": PROMPTS}})
            elif m == "prompts/get":
                try:
                    pname = req["params"]["name"]
                    text = prompt_text(pname, req["params"].get("arguments", {}))
                    desc = next((p["description"] for p in PROMPTS if p["name"] == pname), pname)
                    send({"jsonrpc": "2.0", "id": rid, "result": {
                        "description": desc,
                        "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}})
                except Exception as e:
                    send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": str(e)}})
            elif m == "ping":
                send({"jsonrpc": "2.0", "id": rid, "result": {}})
            elif m and m.startswith("notifications/"):
                pass  # 通知类无需回复
            elif rid is not None:
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found: " + str(m)}})
    except (BrokenPipeError, OSError, ValueError) as e:
        log(f"MCP stdio 通道中断退出：{e!r}")

if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("MCP server 未捕获致命异常：\n" + traceback.format_exc())
        sys.exit(1)
