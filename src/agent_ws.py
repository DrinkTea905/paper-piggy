# -*- coding: utf-8 -*-
"""
Agent 专属工作区：两个人类可读、留在知识库本地的文件夹——
  0_Agent交付物 (Output)：agent 的成品（论文/资料汇编/周报），每主题一子文件夹。
  0_Agent资料库 (Rely)  ：agent 干活要用的东西（记忆/技能/参考格式/交付模板/定时任务）。
落点（唯一权威是 base_dir()，这段只是它的说明）：
  一律 = C.DATA.parent —— 与 folder / zotero 模式**无关**。
    · 安装器版（数据与程序同目录）→ 安装目录本身，比如 D:\\PaperPiggy\\
    · 安装目录不可写而回退时     → %LOCALAPPDATA%\\PaperPiggy\\
    · 源码开发态                  → 源码目录 src\\
  唯一例外：老用户的受管文件夹里已经有非空的 0_Agent资料库 → 跟着它走（不迁移、不孤儿化）。
  ⚠️ 旧版这里写的是「folder 模式建在受管文件夹内部」—— **那个行为已废止**，
     别照着旧描述推理（folder_source.scan 仍排除 0_Agent* 前缀目录，这一条没变）。
所有子目录/模板【幂等】创建。出厂模板（README/技能/工作流/规约摘要…）会**随版本升级**：
  与某个历史出厂版一字不差（= 用户没改过）→ 静默换成新版；被用户改过 → 原样保留，
  新版集中放进「升级与备份/待合并」。自动恢复件与人工备份集中放进「升级与备份/历史备份」。
  见下方「出厂模板升级器」注释——**绝不覆盖**用户或 agent 写过一个字的文件。
理念：换任何 agent（Claude Code / Codex / …），新 agent 读这两个文件夹 + MCP 接入时下发的指令即可无缝接上。
"""
import sys, hashlib, re, json, difflib, time, os, shutil, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import config as C
import agent_ws_templates as _WT


def base_dir():
    """两个 0_Agent* 文件夹的**稳定**落点。
    历史坑：落点随 folder/zotero 模式漂移——切模式或换受管文件夹，已累积的记忆/技能/定时任务
    会悄悄留在旧位置、新会话读不到，表现为「记忆凭空清零」。修法：
      ① 若任一候选位置已经有内容（资料库目录非空），就跟着它走——绝不让已存的记忆凭空消失、不迁移文件；
      ② 全新安装（无内容）时，一律落到与数据源模式无关的稳定位置 C.DATA.parent
         （%LOCALAPPDATA%\\LocalKB\\），不再默认钻进受管文件夹，从源头消除漂移。"""
    stable = C.DATA.parent
    candidates = [stable]
    try:
        import settings as S
        fd = S.folder_dir()      # 持久化的受管文件夹路径（即便当前非 folder 模式也可能有值=历史落点）
        if fd and Path(fd).exists():
            candidates.append(Path(fd))
    except Exception:
        pass
    for c in candidates:
        try:
            rely = c / C.AGENT_RELY_NAME
            if rely.exists() and any(rely.iterdir()):
                return c         # 已有累积内容：跟着它，避免孤儿化（老 folder 用户的既有内容照旧可用）
        except Exception:
            pass
    return stable                # 全新安装：稳定落点，与 folder/zotero 模式无关


def _norm_space_id(space_id=None):
    raw = str(space_id or "").strip().lower()
    return raw or "default"


def space_base_dir(space_id="default"):
    """按空间解析工作区根目录：default 走原有 base_dir() 原地不变；其他空间走 space_store。"""
    sid = _norm_space_id(space_id)
    if sid == "default":
        return base_dir()
    import space_store as SS
    return SS.space_home_dir(sid)


def output_dir(space_id="default"):      return space_base_dir(space_id) / C.AGENT_OUTPUT_NAME
def rely_dir(space_id="default"):        return space_base_dir(space_id) / C.AGENT_RELY_NAME
def memory_dir(space_id="default"):      return rely_dir(space_id) / "记忆"
def skills_dir(space_id="default"):      return rely_dir(space_id) / "技能"
def tools_dir(space_id="default"):       return rely_dir(space_id) / "工具"
def handbooks_dir(space_id="default"):   return skills_dir(space_id) / "参考手册"
def formats_dir(space_id="default"):     return rely_dir(space_id) / "参考格式"
def templates_dir(space_id="default"):   return rely_dir(space_id) / "交付模板"
def tasks_dir(space_id="default"):       return rely_dir(space_id) / "定时任务"
def maintenance_dir(space_id="default"): return rely_dir(space_id) / "升级与备份"
def pending_dir(space_id="default"):     return maintenance_dir(space_id) / "待合并"
def history_dir(space_id="default"):     return maintenance_dir(space_id) / "历史备份"


def resolve(which, space_id="default"):
    """which=output|rely|skills → 目录 Path（供「打开文件夹」端点）。未知值回资料库根。"""
    fn = {"output": output_dir, "rely": rely_dir, "skills": skills_dir}.get(which, rely_dir)
    return fn(space_id)


# ══ 记忆分区：落点 + 硬约束 ══════════════════════════════════════════
# 这里是记忆四类落点的**唯一事实源**（CLAUDE.md §5）。mcp_server 只负责措辞与分段，
# 绝不另拼一份路径——「两处各算各的」正是历史上启动器与 MCP 认两个数据目录的漂移源。
#
# 为什么要分区（2026-08-13 实测的两笔账，别把它改回单文件）：
#   ① 单文件涨到 669 行 / 77938 字符，超过 MCP 客户端单次返回上限被转存成临时文件，
#      agent 要分四次才读得完；而闸门规定开工必读，这笔开销每次开工都要付。
#   ② 更要命的不是 token：用户要求「推倒重写、旧结论作废、以我的新文件为准」时，
#      旧主题结论仍被闸门强行塞进上下文，agent 无法不看见，实测把既往结论当成了本轮
#      判断依据。靠提示词说「看见了不要用」不可靠——必须物理上读不到。
#
# 所以下面这些上限是**写入时拒绝**，不是劝告。散文里写「保持简短」四个字，
# 换来的就是 669 行；机器拒绝才拦得住。
#   ③ 工具经验按时间单向堆积，同一笔账又付一遍：涨到 1642 行 / 15 万字，而 core 规定带它
#      全文——开工必读的返回体要翻十二段，「必读」就变成了「读不完」。所以它与主题档案同构：
#      分子域文件，core 只带索引（名字｜何时该读｜体量），用得上哪一份才取哪一份。
MEMORY_CORE_NAME = "项目记忆.md"
MEMORY_TOOLS_NAME = "工具经验.md"
MEMORY_LOG_NAME = "变更日志.md"
MEMORY_TOPICS_NAME = "主题档案"
MEMORY_TOOLDOMS_NAME = "工具经验"          # 目录 工具经验/<子域>.md，与同名的 工具经验.md 指路页并存
MEMORY_TOOLDOM_FALLBACK = "未归类"         # target="tools" 没写子域时的落点

# 上限按**字符**算：一行可以写六百字，行数管不住体积，而 core 每次开工都要整份读进上下文。
MEMORY_CORE_MAX_CHARS = 30000    # 项目记忆.md 的硬顶：它是「当前真相」，不是台账
MEMORY_CORE_WARN_CHARS = 24000   # 到这就在返回体里催精简（仍写入）
MEMORY_CORE_SOFT_LINES = 200     # 项目记忆.md 的行数软警戒（超过后温和提醒搬迁瘦身，不拒绝写入）
MEMORY_CORE_MAX_ENTRY = 600      # core 单条上限：一条「已定决策」写不了这么长；长的属于主题档案
MEMORY_TOOLS_MAX_ENTRY = 2000    # 工具经验可以带命令与参数，放宽些，但也不是论文
MEMORY_TOOLDOM_WARN_CHARS = 35000  # 单个工具经验子域的温和拆分提醒线
MEMORY_TOPIC_DUP_RATIO = 0.82    # 查重阈值：一个研究主题一个档案，一个作业子域一个文件
TOPIC_STATUSES = ("进行中", "已完成", "已作废")

MEMORY_TARGETS = ("core", "tools", "log")   # 另有 topic:<名> / tools:<子域>


def memory_file(space_id="default"):    return memory_dir(space_id) / MEMORY_CORE_NAME
def tools_file(space_id="default"):     return memory_dir(space_id) / MEMORY_TOOLS_NAME
def changelog_file(space_id="default"): return memory_dir(space_id) / MEMORY_LOG_NAME
def topics_dir(space_id="default"):     return memory_dir(space_id) / MEMORY_TOPICS_NAME
def tooldoms_dir(space_id="default"):   return memory_dir(space_id) / MEMORY_TOOLDOMS_NAME


# 本地文件名净化：刻意**不**复用 textutil.safe_name —— 那个模块 import jieba，
# 会把词典加载拖进 mcp_server 启动和 --print-hashes 这两条本该很轻的路径。
_FS_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                 *(f"COM{i}" for i in range(1, 10)),
                 *(f"LPT{i}" for i in range(1, 10))}


def topic_filename(name):
    """主题名 → 安全文件名主干（不含 .md）。
    safe_name 不管、而 Windows 上真会咬人的三件事在这里补齐：
      · 结尾的点与空格被 Windows 静默剥掉 → 写进去的名字和 iterdir 读回的名字对不上，
        表现成「刚建的主题立刻找不到」，所以先自己剥；
      · 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）创建会失败或行为诡异 → 加下划线避开；
      · 空串 / `.` / `..` → 落成畸形文件名。
    注意本函数是**有损**的（`A/B` 与 `A_B` 会撞同一个文件），所以档案首行会写原始主题名，
    读取时以真实目录做匹配，不靠「净化后再拼路径」。"""
    stem = _FS_ILLEGAL.sub("_", str(name or "").strip())
    stem = stem.strip().rstrip(" .")
    if len(stem) > 120:
        stem = stem[:112] + "_" + hashlib.md5(str(name).encode("utf-8")).hexdigest()[:8]
    if not stem:
        return "未命名主题"
    if stem.upper() in _WIN_RESERVED or stem.upper().split(".")[0] in _WIN_RESERVED:
        stem = "_" + stem
    return stem


_STATUS_RE = re.compile(r"^\s*状态\s*[:：]\s*(.+?)\s*$")


def _norm_topic(name):
    """主题查重用的归一化：去空白、去常见标点、小写。「少年司法 分流」与「少年司法分流」视为同一主题。"""
    return re.sub(r"[\s\-—_·、,，.。:：;；'\"“”（）()《》〈〉【】\[\]]+", "", str(name or "")).casefold()


def parse_topic_status(text, scan_lines=12):
    """从主题档案首部读状态行。
    缺失记「未标注」而**不是**默认「进行中」——照 定时任务/任务.md 的既有经验（server.py
    C1：没写「启用」字段的是草稿，不得默认成启用）：默认成一个积极状态会让没写全的档案
    伪装成正在推进。"""
    for ln in str(text or "").splitlines()[:scan_lines]:
        m = _STATUS_RE.match(ln)
        if m:
            v = m.group(1).strip()
            return v if v else "未标注"
    return "未标注"


def _topic_display_name(text, fallback):
    """档案首个 `# 标题` 即原始主题名（净化是有损的，所以原名必须落盘）。没有就退回文件名主干。"""
    for ln in str(text or "").splitlines()[:6]:
        if ln.lstrip().startswith("# "):
            v = ln.lstrip()[2:].strip()
            if v:
                return v
    return fallback


def topic_seed(name, status="进行中"):
    """新建主题档案的固定首部。标题行 + 状态行由**产品**写，agent 无从跳过——
    这样「每份主题档案首部都有状态行」是结构保证，不是靠模板提醒。"""
    return (f"# {name}\n\n"
            f"状态: {status}\n\n"
            f"> 本主题的结论、材料判断与待核项。默认**不进**上下文；需要时用\n"
            f"> read_project_memory(scope=\"topic:{name}\") 单独取用。\n"
            f"> 一个研究主题只有这一份档案——别为同一主题另开新档。\n")


def _read(path):
    try:
        return path.read_text(encoding="utf-8") if path.exists() else ""
    except Exception:
        return ""


def _append_text(path, text):
    """纯追加写入。
    刻意不用 read→拼接→write：那是 read-modify-write，而每个 agent 会话各起一个
    mcp_server 进程，进程级锁救不了，并发直接丢更新（与 wiki_store 记过的 index.json
    丢更新同形）。open("a") 让 OS 层保证追加语义。
    newline="\\n" 是必须的：不指定时 Windows 写 CRLF，会把既有 LF 文件搅成混合行尾。
    退避重试照抄 wiki_store._atomic_write 的理由——OneDrive/杀软会短暂独占文件（WinError 5）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    last = None
    for i in range(6):
        try:
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(text)
            return
        except PermissionError as e:
            last = e
            time.sleep(0.04 * (2 ** i))
    raise last


def list_memory_topics(space_id="default"):
    """主题档案清单（不含正文）：[{name, status, chars, lines, modified, file}]，按主题名排序。
    目录不存在返回 []——旧布局（只有单文件）下这就是空清单，调用方据此走兼容分支。"""
    out = []
    d = topics_dir(space_id)
    try:
        if not d.exists():
            return out
        for p in sorted(d.glob("*.md")):
            body = _read(p)
            out.append({
                "name": _topic_display_name(body, p.stem),
                "file": p.name,
                "status": parse_topic_status(body),
                "chars": len(body),
                "lines": len(body.splitlines()),
                "modified": time.strftime("%Y-%m-%d", time.localtime(p.stat().st_mtime)),
            })
    except Exception:
        pass
    return sorted(out, key=lambda x: x["name"])


def _find_archive(d, name):
    """在档案目录 d 里按显示名找文件，返回 Path 或 None。
    以**真实目录**做匹配（精确名 → 净化名 → 归一化名），而不是「净化后拼路径」：
    净化有损，两个不同的名字可能指向同一文件，反过来 agent 手里的原名也可能与文件名不同。"""
    if not d.exists():
        return None
    want_raw = str(name or "").strip()
    want_stem = topic_filename(want_raw)
    want_norm = _norm_topic(want_raw)
    if not want_norm:
        return None
    cands = list(d.glob("*.md"))
    for p in cands:                                   # ① 文件名主干精确命中
        if p.stem == want_raw or p.stem == want_stem:
            return p
    for p in cands:                                   # ② 归一化命中（文件名或档案里的原始标题）
        if _norm_topic(p.stem) == want_norm or _norm_topic(_topic_display_name(_read(p), p.stem)) == want_norm:
            return p
    return None


def find_memory_topic(name, space_id="default"):
    return _find_archive(topics_dir(space_id), name)


def find_memory_tooldom(name, space_id="default"):
    return _find_archive(tooldoms_dir(space_id), name)


def _similar_archives(items, name, ratio=None):
    """与 name 高度相似的既有档案（用于新建前查重）。返回 [显示名]。"""
    want = _norm_topic(name)
    thr = MEMORY_TOPIC_DUP_RATIO if ratio is None else ratio
    hits = []
    if not want:
        return hits
    for it in items:
        other = _norm_topic(it["name"])
        if not other:
            continue
        if other == want or want in other or other in want:
            hits.append(it["name"])
            continue
        m = difflib.SequenceMatcher(None, want, other)
        if m.ratio() >= thr:
            hits.append(it["name"])
            continue
        # 短名几乎整个嵌在长名里也算撞（「DOCX交付」之于「DOCX与PDF交付」）：ratio 用两串总长
        # 做分母，长度一差就掉到阈值以下，而这恰恰是同一个东西被起了两个名字的典型形态。
        short = min(len(want), len(other))
        if short >= 4 and sum(b.size for b in m.get_matching_blocks()) / short >= 0.9:
            hits.append(it["name"])
    return hits


def similar_memory_topics(name, ratio=None, space_id="default"):
    return _similar_archives(list_memory_topics(space_id), name, ratio)


def similar_memory_tooldoms(name, ratio=None, space_id="default"):
    return _similar_archives(list_memory_tooldoms(space_id), name, ratio)


_WHEN_RE = re.compile(r"^\s*何时该读\s*[:：]\s*(.+?)\s*$")


def parse_tooldom_when(text, scan_lines=12):
    """从子域文件首部读「何时该读」。core 视图的索引就靠这一行——没有它，
    agent 面对一张只有文件名的清单，只能靠猜要不要展开，猜错就等于没分区。"""
    for ln in str(text or "").splitlines()[:scan_lines]:
        m = _WHEN_RE.match(ln)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return "未标注"


def tooldom_seed(name, when=""):
    """新建工具经验子域的固定首部。标题行与「何时该读」由**产品**写，agent 无从跳过——
    这样「每份子域都能在 core 索引里说清自己何时该被展开」是结构保证，不是模板提醒。"""
    hint = str(when or "").strip() or "（补一句：什么样的任务该展开这一份）"
    return f"""# {name}

何时该读: {hint}

> 本子域的作业经验：怎么把活干成，不放研究结论。默认**不进**上下文；需要时用
> read_project_memory(scope="tools:{name}") 单独取用。
> 一个作业子域只有这一份文件——别为同一件事另开新档。
"""


def list_memory_tooldoms(space_id="default"):
    """工具经验子域清单（不含正文）：[{name, when, chars, lines, modified, file}]，按名排序。"""
    out = []
    d = tooldoms_dir(space_id)
    try:
        if not d.exists():
            return out
        for p in sorted(d.glob("*.md")):
            body = _read(p)
            out.append({
                "name": _topic_display_name(body, p.stem),
                "file": p.name,
                "when": parse_tooldom_when(body),
                "chars": len(body),
                "lines": len(body.splitlines()),
                "modified": time.strftime("%Y-%m-%d", time.localtime(p.stat().st_mtime)),
            })
    except Exception:
        pass
    return sorted(out, key=lambda x: x["name"])


def read_memory_tooldom(name, space_id="default"):
    """→ (找到?, 显示名, 正文)。"""
    p = find_memory_tooldom(name, space_id=space_id)
    if p is None:
        return False, str(name or "").strip(), ""
    body = _read(p)
    return True, _topic_display_name(body, p.stem), body


def read_memory_section(kind, space_id="default"):
    """kind=core|tools|log → (存在?, 正文)。"""
    p = {"core": memory_file, "tools": tools_file, "log": changelog_file}.get(kind)
    if p is None:
        return False, ""
    f = p(space_id)
    return (f.exists(), _read(f))


def read_memory_topic(name, space_id="default"):
    """→ (找到?, 显示名, 正文)。"""
    p = find_memory_topic(name, space_id=space_id)
    if p is None:
        return False, str(name or "").strip(), ""
    body = _read(p)
    return True, _topic_display_name(body, p.stem), body


def parse_memory_target(target):
    """把 target 串解析成 (kind, 名字)。kind ∈ core|tools|log|topic|tooldom；非法返回 (None, 原串)。
    光秃秃的 tools 仍然合法（老 agent、老文档都这么写），它落进「未归类」子域并被提醒下次写子域
    ——拒绝它只会让一条真经验丢在报错里。"""
    t = str(target or "core").strip()
    if not t:
        return "core", ""
    if t in MEMORY_TARGETS:
        return t, ""
    low = t.casefold()
    for pre in ("topic:", "主题:", "主题："):
        if low.startswith(pre.casefold()):
            return "topic", t[len(pre):].strip()
    for pre in ("tools:", "工具:", "工具："):
        if low.startswith(pre.casefold()):
            n = t[len(pre):].strip()
            return ("tooldom", n) if n else ("tools", "")
    return None, t


def check_core_budget(space_id="default"):
    """项目记忆.md 的体量预算 → (字符数, 是否已满, 是否该催)。保持 3-tuple 签名兼容既有调用方。"""
    n = len(_read(memory_file(space_id)))
    return n, n >= MEMORY_CORE_MAX_CHARS, n >= MEMORY_CORE_WARN_CHARS


def check_core_budget_detail(space_id="default"):
    """项目记忆.md 的完整体量明细（字数硬顶 + 200 行软警戒）。"""
    body = _read(memory_file(space_id))
    chars = len(body)
    lines = len(body.splitlines())
    return {
        "chars": chars,
        "max_chars": MEMORY_CORE_MAX_CHARS,
        "warn_chars": MEMORY_CORE_WARN_CHARS,
        "lines": lines,
        "soft_max_lines": MEMORY_CORE_SOFT_LINES,
        "full": chars >= MEMORY_CORE_MAX_CHARS,
        "warn": chars >= MEMORY_CORE_WARN_CHARS,
        "line_warn": lines > MEMORY_CORE_SOFT_LINES,
    }


def set_topic_status(name, status, reason="", space_id="default"):
    """只改主题档案首部那一行状态，不追加正文。→ (ok, 人话消息)。
    档案不存在时**不**顺手新建：改状态是维护动作，凭空造档案会绕过下面的查重闸。"""
    status = str(status or "").strip()
    if status not in TOPIC_STATUSES:
        return False, f"状态只能是 {' / '.join(TOPIC_STATUSES)}，收到「{status}」。"
    p = find_memory_topic(name, space_id=space_id)
    if p is None:
        names = [x["name"] for x in list_memory_topics(space_id)]
        tip = ("；现有主题：" + "、".join(names)) if names else "；当前还没有任何主题档案"
        return False, f"没有名为「{name}」的主题档案{tip}。"
    body = _read(p)
    stamp = time.strftime("%Y-%m-%d")
    line = f"状态: {status}（{stamp}" + (f"，原因：{reason.strip()}" if str(reason or "").strip() else "") + "）"
    lines = body.splitlines()
    hit = next((i for i, ln in enumerate(lines[:12]) if _STATUS_RE.match(ln)), None)
    if hit is None:
        head = 1 if (lines and lines[0].lstrip().startswith("# ")) else 0
        lines[head:head] = ["", line]
    else:
        lines[hit] = line
    try:
        _atomic_write_text(p, "\n".join(lines).rstrip() + "\n")
    except Exception as e:
        return False, f"写主题档案失败：{e}"
    return True, f"「{_topic_display_name(body, p.stem)}」状态已改为 {status}。"


def _atomic_write_text(path, text):
    """整文件原子改写（复用 atomic_io 唯一临时文件与瞬态锁重试，保持 LF 行尾）。"""
    import atomic_io as AIO
    norm = str(text).replace("\r\n", "\n").replace("\r", "\n")
    AIO.atomic_write_text(Path(path), norm, encoding="utf-8", retries=6)


def _memory_req_path():
    return C.STATE / "agent-memory-requests.json"


def _load_mem_req(request_id):
    rid = str(request_id or "").strip()
    if not rid:
        return None
    p = _memory_req_path()
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        ent = d.get(rid) if isinstance(d, dict) else None
        return dict(ent) if isinstance(ent, dict) else None
    except Exception:
        return None


def _save_mem_req(request_id, msg):
    rid = str(request_id or "").strip()
    if not rid:
        return
    p = _memory_req_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    d[rid] = {"msg": msg, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    if len(d) > 300:
        d = dict(list(d.items())[-300:])
    try:
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def append_memory(target="core", text="", status=None, allow_new_topic=True, request_id="", space_id="default"):
    """记忆写入的唯一入口。→ (ok, 人话消息)。
    这里的每一条拒绝都是**硬约束**，因为散文劝告已经被证伪过一次（单文件涨到 669 行）。"""
    sid = _norm_space_id(space_id)
    rid = str(request_id or "").strip()
    if rid:
        hit = _load_mem_req(rid)
        if hit and hit.get("msg"):
            return True, hit["msg"] + "（幂等重放，未重复写入）"
    kind, name = parse_memory_target(target)
    if kind is None:
        return False, (f"target 只能是 core / tools:<子域> / log / topic:<主题名>，收到「{name}」。"
                       "core=长期偏好与已定决策；tools:<子域>=与题目无关的作业经验；"
                       "topic:<名>=某个研究主题的结论；log=历史流水账。")
    body = str(text or "").strip()
    if kind == "topic":
        ok, msg = _append_topic(name, body, status, allow_new_topic, space_id=sid)
        if ok and rid:
            _save_mem_req(rid, msg)
        return ok, msg
    if status is not None:
        return False, "status 只在 target=\"topic:<主题名>\" 时有意义。"
    if not body:
        return False, "需要 text（要记住的一条内容）。"
    if kind in ("tools", "tooldom"):
        if len(body) > MEMORY_TOOLS_MAX_ENTRY:
            return False, (f"这条 {len(body)} 字，超过工具经验单条上限 {MEMORY_TOOLS_MAX_ENTRY} 字。"
                           "工具经验记「怎么操作」；某个研究主题的实质结论请写 target=\"topic:<主题名>\"。")
        ok, msg = _append_tooldom(name, body, allow_new=allow_new_topic, space_id=sid)
        if ok and rid:
            _save_mem_req(rid, msg)
        return ok, msg
    if kind == "core":
        if len(body) > MEMORY_CORE_MAX_ENTRY:
            return False, (f"这条 {len(body)} 字，超过项目记忆单条上限 {MEMORY_CORE_MAX_ENTRY} 字。"
                           "项目记忆只放「当前真相」（长期偏好 / 固定规则 / 已定决策 / 各主题一行状态）。"
                           "研究主题的结论请写 target=\"topic:<主题名>\"；作业经验写 target=\"tools:<子域>\"；"
                           "过程流水写 target=\"log\"。")
        n, full, warn = check_core_budget(space_id=sid)
        if full:
            return False, (f"项目记忆已 {n} 字，达到上限 {MEMORY_CORE_MAX_CHARS} 字。"
                           "它是「当前真相」不是台账——请先精简（把主题结论移进 主题档案/、"
                           "把历史移进 变更日志.md），或改用 target=\"topic:<名>\" / \"tools:<子域>\" / \"log\"。")
    path = {"core": memory_file, "log": changelog_file}[kind](sid)
    try:
        _ensure_seeded(path, kind)
        _append_text(path, f"\n\n<!-- {time.strftime('%Y-%m-%d')} 由 AI 助手追加 -->\n{body}\n")
    except Exception as e:
        return False, f"写记忆失败：{e}"
    label = {"core": "项目记忆.md", "log": "变更日志.md"}[kind]
    msg = f"已追加进 {label}（{path}）。"
    if kind == "core":
        cd = check_core_budget_detail(space_id=sid)
        if cd["warn"]:
            msg += (f"⚠ 项目记忆已 {cd['chars']} 字（上限 {MEMORY_CORE_MAX_CHARS}）——"
                    "请顺手精简，可用 compact_project_memory 把主题结论移进 主题档案/、历史移进 变更日志.md。")
        elif cd["line_warn"]:
            msg += (f"⚠ 项目记忆已 {cd['lines']} 行（软警戒 {cd['soft_max_lines']} 行）——"
                    "建议适时用 compact_project_memory 将历史流水或已完结主题搬迁归档，保持核心记忆精炼。")
    if rid:
        _save_mem_req(rid, msg)
    return True, msg


def _append_tooldom(name, body, allow_new=True, space_id="default"):
    """工具经验按子域落文件。没写子域的落「未归类」并当场提示——分区只有在写入口就分好，
    才不会又长回一个十五万字的单文件。"""
    sid = _norm_space_id(space_id)
    named = bool(str(name or "").strip())
    name = str(name or "").strip() or MEMORY_TOOLDOM_FALLBACK
    p = find_memory_tooldom(name, space_id=sid)
    if p is None:
        dup = similar_memory_tooldoms(name, space_id=sid)
        if dup:
            return False, (f"已有高度相似的工具经验子域：{'、'.join('「%s」' % d for d in dup)}。"
                           "一个作业子域只有一份文件——请写进既有那份"
                           f"（target=\"tools:{dup[0]}\"）；确实是另一回事就换个区分度更高的名字。")
        if not allow_new:
            return False, f"没有名为「{name}」的工具经验子域，且本次不允许新建。"
        p = tooldoms_dir(sid) / (topic_filename(name) + ".md")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            _write_text_exclusively(p, tooldom_seed(
                name, "尚未归类的零散经验，维护时应分流到合适子域" if name == MEMORY_TOOLDOM_FALLBACK else ""))
        except FileExistsError:
            pass
        except Exception as e:
            return False, f"新建工具经验子域失败：{e}"
    try:
        _append_text(p, f"\n\n<!-- {time.strftime('%Y-%m-%d')} 由 AI 助手追加 -->\n{body}\n")
    except Exception as e:
        return False, f"写记忆失败：{e}"
    msg = f"已追加进 工具经验/{p.name}（{p}）。"
    cur_chars = len(_read(p))
    if cur_chars > MEMORY_TOOLDOM_WARN_CHARS:
        msg += (f"⚠ 「{p.stem}」当前已 {cur_chars} 字——该子域已超过 3.5 万字，建议按更细作业环节拆分"
                "（可使用 compact_project_memory / compact_memory_entries 安全搬迁）。")
    if not named:
        others = "、".join(x["name"] for x in list_memory_tooldoms(sid)
                          if x["name"] != MEMORY_TOOLDOM_FALLBACK)
        msg += (f"⚠ 你没写子域，这条落进了「{MEMORY_TOOLDOM_FALLBACK}」。"
                f"下次写 target=\"tools:<子域>\"" + (f"，现有子域：{others}。" if others else "。"))
    return True, msg


def _non_ws_text(text):
    return re.sub(r"\s+", "", str(text or ""))


def _is_trivial_sep_block(blk):
    """纯 Markdown 分隔线或纯 HTML 注释块不参与零重复误判（它们常在多个条目之间合法重复出现）。"""
    s = str(blk or "").strip()
    if not s:
        return True
    if re.fullmatch(r"[-*_]{3,}", s):
        return True
    if re.fullmatch(r"<!--[\s\S]*?-->", s):
        return True
    return False


def _verify_compaction_integrity(orig_src_text, disk_src_text, disk_dst_text,
                                 moved_blocks, moved_text, pointer_text="",
                                 orig_dst_text=None):
    """代码层强校验搬迁后的双边字符守恒与零重复；任一断言失败抛出 RuntimeError 触发全量回滚。"""
    orig_non_ws = _non_ws_text(orig_src_text)
    moved_non_ws = _non_ws_text(moved_text)
    disk_src_non_ws = _non_ws_text(disk_src_text)
    ptr_non_ws = _non_ws_text(pointer_text)
    if ptr_non_ws:
        if ptr_non_ws not in disk_src_non_ws:
            raise RuntimeError("搬迁校验失败：原位指针未成功写入源文件")
        kept_non_ws = disk_src_non_ws.replace(ptr_non_ws, "", 1)
    else:
        kept_non_ws = disk_src_non_ws
    if len(kept_non_ws) + len(moved_non_ws) != len(orig_non_ws):
        raise RuntimeError(
            f"搬迁字符守恒校验失败：保留({len(kept_non_ws)}) + 移出({len(moved_non_ws)}) != 原文({len(orig_non_ws)})"
        )
    if sorted(kept_non_ws + moved_non_ws) != sorted(orig_non_ws):
        raise RuntimeError("搬迁字符守恒校验失败：非空字符集合与原文不一致")
    disk_dst_non_ws = _non_ws_text(disk_dst_text)
    if moved_non_ws not in disk_dst_non_ws:
        raise RuntimeError("搬迁目标校验失败：移出内容未完整写入目标文件")
    # 双边守恒校验：目标文件原有内容必须零损失（防跨空间或同空间覆盖旧内容）
    if orig_dst_text is not None:
        orig_dst_non_ws = _non_ws_text(orig_dst_text)
        if orig_dst_non_ws and orig_dst_non_ws not in disk_dst_non_ws:
            raise RuntimeError("搬迁目标校验失败：目标文件原有内容未完整保留")
        if len(disk_dst_non_ws) < len(orig_dst_non_ws) + len(moved_non_ws):
            raise RuntimeError(
                f"搬迁目标字符守恒失败：目标现存({len(disk_dst_non_ws)}) < 原目标({len(orig_dst_non_ws)}) + 移入({len(moved_non_ws)})"
            )
    # 零重复校验：按完整块等值比对保留块（跳过纯分隔线/注释块），既拦截实质残余又避免 `---` 等短分隔符误报
    kept_block_sigs = {
        _non_ws_text(seg)
        for seg in re.split(r"\r?\n[ \t]*\r?\n+", disk_src_text)
        if seg.strip() and not _is_trivial_sep_block(seg)
    }
    if ptr_non_ws:
        kept_block_sigs.discard(ptr_non_ws)
    for blk in moved_blocks:
        if _is_trivial_sep_block(blk):
            continue
        blk_non_ws = _non_ws_text(blk)
        if blk_non_ws and blk_non_ws in kept_block_sigs:
            raise RuntimeError("搬迁零重复校验失败：移出条目仍残留于源文件中")


def _restore_memory_from_backup(backup_dir, touched_paths=None, mem_root=None):
    """回滚搬迁涉及的文件（支持指定 mem_root 以实现跨空间双边精确回滚，绝不静默跳过路径）。"""
    mem_root = Path(mem_root) if mem_root is not None else memory_dir()
    if not backup_dir or not Path(backup_dir).is_dir():
        return
    backup_root = Path(backup_dir)

    def _restore_one(src_b, dst_p):
        import atomic_io as AIO
        AIO.atomic_write_bytes(dst_p, src_b.read_bytes(), retries=5)

    if touched_paths:
        for tp in touched_paths:
            rel = Path(tp).resolve().relative_to(mem_root.resolve())
            bp = backup_root / rel
            dst = mem_root / rel
            if bp.is_file():
                _restore_one(bp, dst)
            elif dst.exists():
                dst.unlink()
        return

    backed_rels = set()
    for bp in backup_root.rglob("*"):
        rel = bp.relative_to(backup_root)
        backed_rels.add(rel)
        dst = mem_root / rel
        if bp.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            _restore_one(bp, dst)
    for cur in sorted(mem_root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        rel = cur.relative_to(mem_root)
        if rel not in backed_rels:
            if cur.is_file() or cur.is_symlink():
                cur.unlink()
            elif cur.is_dir():
                try:
                    cur.rmdir()
                except OSError:
                    pass


def compact_memory_entries(source="core", target="log", entry_snippets=None,
                           summary_pointer="", dry_run=False,
                           src_space="default", dst_space=None):
    """受保护的记忆搬迁压缩工具（支持同空间与跨空间双边守恒）：
    整目录备份 → 精确片段匹配提取 → 原子写入 → 双边字符守恒与零重复校验 → 失败双边全量回滚。

    - source 仅支持 "core" 或 "tools:<子域>"
    - target 同空间支持 "log"、"topic:<主题名>" 或 "tools:<新子域>"；跨空间（src_space != dst_space）额外放开 "core"
    - entry_snippets 为精确匹配对应段落/条目块的非空片段列表（0 命中或多命中均拒绝，防误删）
    """
    import space_store as SS
    src_sid = SS.resolve_space_id(src_space, require_exists=True)
    dst_sid = (
        SS.resolve_space_id(dst_space, require_exists=True)
        if dst_space is not None and str(dst_space).strip()
        else src_sid
    )
    cross_space = (src_sid != dst_sid)

    src_kind, src_name = parse_memory_target(source)
    if src_kind == "core":
        src_path = memory_file(src_sid)
    elif src_kind == "tooldom" and src_name:
        src_path = find_memory_tooldom(src_name, space_id=src_sid)
        if src_path is None:
            raise ValueError(f"找不到源工具经验子域「{src_name}」")
    else:
        raise ValueError(f"source 仅支持 core 或 tools:<子域>，收到「{source}」")
    if not src_path.exists():
        raise ValueError(f"源记忆文件不存在：{src_path}")

    dst_kind, dst_name = parse_memory_target(target)
    dst_seed = ""
    if dst_kind == "core" and cross_space:
        dst_path = memory_file(dst_sid)
        dst_seed = _PROJECT_MEMORY
    elif dst_kind == "log":
        dst_path = changelog_file(dst_sid)
        dst_seed = _CHANGELOG
    elif dst_kind == "topic" and dst_name:
        existing_topic = find_memory_topic(dst_name, space_id=dst_sid)
        if existing_topic is not None:
            dst_path = existing_topic
        else:
            dup = similar_memory_topics(dst_name, space_id=dst_sid)
            if dup:
                raise ValueError(
                    f"已有高度相似的主题档案：{'、'.join('「%s」' % d for d in dup)}。"
                    f"请改用既有档案（target=\"topic:{dup[0]}\"），避免拆出重复主题档案。"
                )
            dst_path = topics_dir(dst_sid) / (topic_filename(dst_name) + ".md")
            dst_seed = topic_seed(dst_name, "进行中")
    elif dst_kind == "tooldom" and dst_name:
        existing_dom = find_memory_tooldom(dst_name, space_id=dst_sid)
        if existing_dom is not None:
            dst_path = existing_dom
        else:
            dup = similar_memory_tooldoms(dst_name, space_id=dst_sid)
            if dup:
                raise ValueError(
                    f"已有高度相似的工具经验子域：{'、'.join('「%s」' % d for d in dup)}。"
                    f"请改用既有子域（target=\"tools:{dup[0]}\"），避免拆出重复子域。"
                )
            dst_path = tooldoms_dir(dst_sid) / (topic_filename(dst_name) + ".md")
            known_when = dict((r[0], r[1]) for r in _TOOLDOM_RULES).get(dst_name, "")
            dst_seed = tooldom_seed(
                dst_name,
                "尚未归类的零散经验，维护时应分流到合适子域" if dst_name == MEMORY_TOOLDOM_FALLBACK else known_when,
            )
    else:
        allowed_desc = "core / log / topic:<主题名> / tools:<新子域>" if cross_space else "log / topic:<主题名> / tools:<新子域>"
        raise ValueError(f"target 仅支持 {allowed_desc}，收到「{target}」")

    if src_path.resolve() == dst_path.resolve():
        raise ValueError("source 与 target 不能指向同一文件")

    if not entry_snippets or not isinstance(entry_snippets, (list, tuple)):
        raise ValueError("entry_snippets 必须为非空列表，逐条提供待搬迁块的精确片段")
    snippets = [str(s or "").strip() for s in entry_snippets if str(s or "").strip()]
    if not snippets:
        raise ValueError("entry_snippets 不能全为空白")

    orig_src_text = src_path.read_text(encoding="utf-8")
    orig_dst_text = dst_path.read_text(encoding="utf-8") if dst_path.exists() else ""
    # 无损按空行分块：偶数位是正文块，奇数位是空行分隔符，"".join(parts) == orig_src_text
    parts = re.split(r"(\r?\n[ \t]*\r?\n+)", orig_src_text)
    block_indices = [i for i in range(0, len(parts), 2) if parts[i].strip()]

    # 记录每块在原文中的字符区间，支持跨空行多段条目精确匹配
    block_spans = []
    pos = 0
    for idx, seg in enumerate(parts):
        end = pos + len(seg)
        if idx % 2 == 0 and seg.strip():
            block_spans.append((idx, pos, end))
        pos = end

    matched_set = set()
    for snip in snippets:
        hits = [idx for idx in block_indices if snip in parts[idx]]
        if len(hits) == 1:
            matched_set.add(hits[0])
            continue
        if len(hits) > 1:
            raise ValueError(f"片段在源文件中命中 {len(hits)} 处，不唯一（已拒绝搬迁防误删）：{snip!r}")
        # 单块未命中时，检查是否为跨空行连续多块组成的整段条目
        exact_pos = orig_src_text.find(snip)
        if exact_pos < 0:
            raise ValueError(f"未在源文件中精确找到片段：{snip!r}")
        if orig_src_text.find(snip, exact_pos + 1) >= 0:
            raise ValueError(f"跨段片段在源文件中出现多次，不唯一（已拒绝搬迁防误删）：{snip!r}")
        exact_end = exact_pos + len(snip)
        span_hits = [idx for idx, b0, b1 in block_spans if b1 > exact_pos and b0 < exact_end]
        if not span_hits:
            raise ValueError(f"未定位到片段对应的完整条目块：{snip!r}")
        matched_set.update(span_hits)

    matched_indices = sorted(matched_set)
    # 保护文件顶部一级标题块（兼容前导空行），防止误把 `# 项目记忆` 等文件头搬空
    if matched_indices and block_indices and matched_indices[0] == block_indices[0]:
        first_ln = next((ln.lstrip() for ln in parts[block_indices[0]].splitlines() if ln.strip()), "")
        if first_ln.startswith("# ") and not first_ln.startswith("## "):
            raise ValueError("不允许搬迁文件顶部的标题头（# 标题），请缩小片段范围至具体条目块")

    moved_blocks = [parts[i] for i in matched_indices]
    moved_text = "\n\n".join(b.strip("\r\n") for b in moved_blocks)
    pointer_text = str(summary_pointer or "").strip()

    first_removed = matched_indices[0]
    kept_blocks = []
    pointer_inserted = False
    for idx in block_indices:
        if idx in matched_set:
            if pointer_text and not pointer_inserted and idx == first_removed:
                kept_blocks.append(pointer_text)
                pointer_inserted = True
            continue
        kept_blocks.append(parts[idx].strip("\r\n"))

    new_src_text = ("\n\n".join(b for b in kept_blocks if b) + "\n") if kept_blocks else ""

    # 预写阶段先做一次内存级双边字符守恒与零重复校验
    _verify_compaction_integrity(
        orig_src_text, new_src_text, orig_dst_text + "\n" + moved_text,
        moved_blocks, moved_text, pointer_text, orig_dst_text=orig_dst_text,
    )

    moved_non_ws = _non_ws_text(moved_text)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "src_space": src_sid,
            "dst_space": dst_sid,
            "source": str(src_path),
            "target": str(dst_path),
            "backup_dir": "",
            "moved_count": len(moved_blocks),
            "moved_chars": len(moved_text),
            "moved_non_ws_chars": len(moved_non_ws),
            "source_before_chars": len(orig_src_text),
            "source_after_chars": len(new_src_text),
            "moved_blocks": [b.strip() for b in moved_blocks],
            "summary_pointer": pointer_text,
            "conserved": True,
            "zero_duplicate": True,
        }

    # 1. 双边整目录备份
    backup_parent = maintenance_dir(src_sid) / "记忆迁移备份"
    backup_parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    tag = f"{ts}_compact_{src_sid}_to_{dst_sid}" if cross_space else f"{ts}_compact"
    backup_dir = backup_parent / tag
    if backup_dir.exists():
        backup_dir = backup_parent / f"{tag}_{uuid.uuid4().hex[:6]}"

    src_mem_root = memory_dir(src_sid)
    dst_mem_root = memory_dir(dst_sid)
    if cross_space:
        src_backup = backup_dir / "src_memory"
        dst_backup = backup_dir / "dst_memory"
        shutil.copytree(src_mem_root, src_backup)
        if dst_mem_root.is_dir():
            shutil.copytree(dst_mem_root, dst_backup)
        else:
            dst_backup.mkdir(parents=True, exist_ok=True)
    else:
        src_backup = backup_dir
        dst_backup = backup_dir
        shutil.copytree(src_mem_root, backup_dir)

    # 2. 执行写入 + 落盘后双边强校验；任何异常立即从双边备份完整回滚
    try:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d")
        origin_tag = f"{src_sid}:{source}" if cross_space else source
        append_payload = f"\n\n<!-- {stamp} 由 compact_memory_entries 搬迁自 {origin_tag} -->\n{moved_text}\n"
        if not dst_path.exists():
            init_body = (dst_seed.rstrip() if dst_seed else "") + append_payload
            _atomic_write_text(dst_path, init_body.lstrip("\n"))
        else:
            _append_text(dst_path, append_payload)

        _atomic_write_text(src_path, new_src_text)

        disk_src = src_path.read_text(encoding="utf-8")
        disk_dst = dst_path.read_text(encoding="utf-8")
        _verify_compaction_integrity(
            orig_src_text, disk_src, disk_dst, moved_blocks, moved_text, pointer_text,
            orig_dst_text=orig_dst_text,
        )
    except Exception:
        if cross_space:
            _restore_memory_from_backup(src_backup, touched_paths=[src_path], mem_root=src_mem_root)
            _restore_memory_from_backup(dst_backup, touched_paths=[dst_path], mem_root=dst_mem_root)
        else:
            _restore_memory_from_backup(backup_dir, touched_paths=[src_path, dst_path], mem_root=src_mem_root)
        raise

    return {
        "ok": True,
        "dry_run": False,
        "src_space": src_sid,
        "dst_space": dst_sid,
        "source": str(src_path),
        "target": str(dst_path),
        "backup_dir": str(backup_dir),
        "moved_count": len(moved_blocks),
        "moved_chars": len(moved_text),
        "moved_non_ws_chars": len(moved_non_ws),
        "source_before_chars": len(orig_src_text),
        "source_after_chars": len(disk_src),
        "summary_pointer": pointer_text,
        "conserved": True,
        "zero_duplicate": True,
    }


_TOPIC_SECTION_RE = re.compile(r"(?m)^##\s*各主题(?:状态|档案).*$")
_TOPIC_REF_RE = re.compile(r"主题档案[/\\]([^/`\"')\s\]]+\.md)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_TOPIC_PLACEHOLDER_STEMS = frozenset({
    "主题名", "某主题", "主题", "示例", "示例主题", "topic", "name", "xxx",
})


def _is_topic_placeholder_ref(ref_file):
    """过滤模板引导语与注释中的占位符示例（如 <主题名>.md、主题名.md），避免假阳性孤儿告警。"""
    s = str(ref_file or "").strip()
    if not s:
        return True
    if any(ch in s for ch in "<>{}[]*"):
        return True
    return Path(s).stem.strip().casefold() in _TOPIC_PLACEHOLDER_STEMS


def topic_index_diff(space_id="default"):
    """只读对比磁盘主题档案清单与 项目记忆.md 索引行，返回漏登与孤儿引用清单。"""
    sid = _norm_space_id(space_id)
    topics = list_memory_topics(sid)
    core_text = _read(memory_file(sid))
    core_clean = _HTML_COMMENT_RE.sub("", core_text)
    core_norm = _norm_topic(core_clean)

    missing = []
    for t in topics:
        fname = t["file"]
        stem = Path(fname).stem
        name = t["name"]
        if (
            fname in core_clean
            or name in core_clean
            or stem in core_clean
            or (_norm_topic(name) and _norm_topic(name) in core_norm)
        ):
            continue
        missing.append(t)

    disk_files = {t["file"] for t in topics}
    orphan = []
    seen_orph = set()
    for m in _TOPIC_REF_RE.finditer(core_clean):
        ref_file = m.group(1).strip()
        if (
            ref_file
            and not _is_topic_placeholder_ref(ref_file)
            and ref_file not in disk_files
            and ref_file not in seen_orph
        ):
            seen_orph.add(ref_file)
            orphan.append(ref_file)

    return {
        "space_id": sid,
        "total_topics": len(topics),
        "missing_in_core": missing,
        "orphan_in_core": orphan,
    }


def sync_topic_index(space_id="default", dry_run=False):
    """Tier 1A 安全自动整理：将磁盘上漏登的主题档案行幂等补齐到 项目记忆.md 对应主题节。
    兼容出厂标题 `## 各主题状态` 与用户改写标题 `## 各主题档案`；绝不删除既有行。"""
    sid = _norm_space_id(space_id)
    diff = topic_index_diff(sid)
    missing = diff["missing_in_core"]
    mfile = memory_file(sid)

    add_lines = [
        f"- 【{t['status']}】{t['name']}：详情见 `主题档案/{t['file']}`"
        for t in missing
    ]
    if dry_run or not missing:
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "space_id": sid,
            "added_count": len(add_lines),
            "added_lines": add_lines,
            "orphan_in_core": diff["orphan_in_core"],
            "backup_path": "",
            "memory_file": str(mfile),
        }

    if not mfile.exists():
        _ensure_seeded(mfile, "core")
    orig = mfile.read_text(encoding="utf-8")

    # 写入前先留备份
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = maintenance_dir(sid) / "记忆迁移备份" / f"{ts}_topic_index_sync"
    if bdir.exists():
        bdir = maintenance_dir(sid) / "记忆迁移备份" / f"{ts}_topic_index_sync_{uuid.uuid4().hex[:6]}"
    bdir.mkdir(parents=True, exist_ok=True)
    bpath = bdir / MEMORY_CORE_NAME
    _atomic_write_text(bpath, orig)

    block = "\n".join(add_lines)
    m_sec = _TOPIC_SECTION_RE.search(orig)
    if m_sec:
        next_h2 = re.search(r"(?m)^##\s+", orig[m_sec.end():])
        if next_h2:
            insert_at = m_sec.end() + next_h2.start()
            head = orig[:insert_at].rstrip()
            tail = orig[insert_at:].lstrip("\r\n")
            updated = head + "\n" + block + "\n\n" + tail
        else:
            updated = orig.rstrip() + "\n" + block + "\n"
    else:
        updated = (
            orig.rstrip()
            + "\n\n## 各主题状态（一主题一行，详情在 主题档案/）\n\n"
            + block
            + "\n"
        )

    _atomic_write_text(mfile, updated)
    return {
        "ok": True,
        "dry_run": False,
        "space_id": sid,
        "added_count": len(add_lines),
        "added_lines": add_lines,
        "orphan_in_core": diff["orphan_in_core"],
        "backup_path": str(bpath),
        "memory_file": str(mfile),
    }


def _ensure_seeded(path, kind):
    """文件不存在时补出厂头（旧布局升级上来、或用户删过文件时都会走到）。"""
    if path.exists():
        return
    seed = {"core": _PROJECT_MEMORY, "tools": _TOOLS_NOTE, "log": _CHANGELOG}.get(kind)
    if seed:
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_text_exclusively(path, seed)


def _append_topic(name, body, status, allow_new_topic, space_id="default"):
    sid = _norm_space_id(space_id)
    name = str(name or "").strip()
    if not name:
        return False, "target=\"topic:<主题名>\" 需要主题名，例如 topic:少年司法分流转处。"
    if status is not None and str(status).strip() not in TOPIC_STATUSES:
        return False, f"状态只能是 {' / '.join(TOPIC_STATUSES)}，收到「{status}」。"
    p = find_memory_topic(name, space_id=sid)
    if p is None:
        # ★ 一个研究主题一个档案：新建前查重，撞了就指回既有那份，不许另起炉灶。
        dup = similar_memory_topics(name, space_id=sid)
        if dup:
            return False, (f"已有高度相似的主题档案：{'、'.join('「%s」' % d for d in dup)}。"
                           "一个研究主题只能有一个档案——请写进既有那份"
                           f"（target=\"topic:{dup[0]}\"）；确实是另一个主题就换一个区分度更高的名字。")
        if not allow_new_topic:
            return False, f"没有名为「{name}」的主题档案，且本次不允许新建。"
        p = topics_dir(sid) / (topic_filename(name) + ".md")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            _write_text_exclusively(p, topic_seed(name, str(status or "进行中").strip()))
        except FileExistsError:
            pass
        except Exception as e:
            return False, f"新建主题档案失败：{e}"
        created = True
    else:
        created = False
    restatused = False
    if not created and status is not None:
        ok, msg = set_topic_status(name, str(status).strip(), space_id=sid)
        if not ok:
            return False, msg
        restatused = True
    if body:
        try:
            _append_text(p, f"\n\n<!-- {time.strftime('%Y-%m-%d')} 由 AI 助手追加 -->\n{body}\n")
        except Exception as e:
            return False, f"写主题档案失败：{e}"
    elif not created and not restatused:
        return False, "需要 text（要写进该主题档案的内容），或用 status 只改状态行。"
    if created:
        head = "已新建主题档案"
    elif body:
        head = "已追加进主题档案" + ("（并改了状态行）" if restatused else "")
    else:
        head = "已只改状态行，未追加正文；主题档案"
    return True, f"{head}「{name}」（{p}）。它默认不进上下文，需要时用 scope=\"topic:{name}\" 取用。"


_README_RELY = """# 0_Agent资料库 —— 你的 AI 助手的专属资料库

> 这里放的是「AI 助手干活要用的东西」，不是你的文献本身。它**留在你本机**、**人类可读**；
> 换任何 AI 助手（Claude Code / Codex / …），新助手读这个文件夹就能无缝接上你之前的工作。
> AI 助手会自己维护这里、保持整洁——你随时能进来看它都放了什么。

## 里面有什么

- **记忆/** —— 项目记忆，按四类分开存放（刻意分开，别让记忆膨胀成一锅流水账），另附独立的个人体例偏好文件：
  - `项目记忆.md` —— 「当前定了什么」：长期偏好、固定规则、已定决策、各研究主题一行状态。**单条上限 600 字、软行数警戒 200 行、全文上限 3 万字**，超了用 `compact_project_memory` 安全搬迁瘦身。
  - `写作与体例偏好.md` —— **用户专属个人体例偏好**（标点、注码、破折号、禁用词等个人习惯）；应用升级永不覆盖，优先于出厂默认体例。
  - `工具经验/<子域>.md` —— 与研究题目无关的作业经验（出厂附带六大通用经验基线，按子域分存），**一个作业子域一份文件**，首行写明「何时该读」。换个题目还用得上的才写这。
  - `主题档案/` —— **一个研究主题一个 .md**，装该主题的结论、材料判断、待核项，首部带「状态: 进行中／已完成／已作废」。
  - `变更日志.md` —— 历史流水账（只增不改）。
  任何助手开工前都必须先读取核心视图（`scope="core"`：完整 `项目记忆.md` + `工具经验/` 与 `主题档案/` 的按需索引）；**主题档案与工具子域正文默认按需展开**——
  这样你说「这个题从头再来、旧结论作废」时，旧结论不会硬挤进助手的上下文。
  助手若在自己的 auto memory 等私有位置记下长期信息，也必须把同一实质内容同步进项目记忆。
- **技能/** —— AI 助手的工作流，**一个工作流一个文件**（详见里面的 `说明.md`）。出厂内置 **11 条写作全周期核心工作流**（起草、综述、构思大纲、按用户大纲重起草、文字润色、投稿前作者自审、外审返修、维护综述库、跨学科发散）以及 **5 条按需点名扩展工作流**（`explicit_only`：期刊审稿意见、实证统计与学术图表、AI插Zotero引注、生成Zotero导入题录、以及跨空间共享的使用小猪浏览器）；`参考手册/` 放由主工作流自动附带、但不单独列出的详细材料。
  **任何 AI 助手**（Claude Code / Codex / …）读这个文件夹即可照着干。要加新工作流就**直接新建一个 `.md`**，系统会自动发现，无需手改 `说明.md`（若你自行维护了 `自定义工作流索引.md`，系统会自动跳过而不将其误当成工作流或覆盖）。
- **参考格式/** —— 论文 / 文书的排版范本。出厂已在 `官方空白范本/` 附带 3 套脱敏空白 `.docx`（中文法学脚注版、中文尾注版、审稿意见答复汇总版）及 Zotero 新条目安全事务模板；你也可以把自备范本放进来。
- **工具/** —— 本地只读/离线辅助脚本（`kb.py` 直读桥、`draft_gate.py` 成稿底线门禁），供无 MCP 远程会话或命令行自检复用。
- **交付模板/** —— 交付形态模板（含论文正文、资料汇编、周报与 N 维系统文献检索矩阵）。改这里 = 改 AI 助手给你产出的样子。
- **定时任务/** —— 定时任务的定义（搜什么、多久一次、成果放哪，支持启停与仅手动状态）。换助手也能照着重建。
- **升级与备份/** —— 模板升级产生的待合并版本和历史备份统一放这里（合并完成的纯出厂副本自动归档到 `历史备份/已处理出厂副本/`，含手写批注的旁本自动保留），不再散落在资料库各处。
- **AI写综述遵守的规约.md** —— AI 往综述库写回时必须遵守的规则摘要（原文只读、另存综合、新页标未核验、核验页修改转待审、可删，并说明联网边界）。完整规约由应用维护，见文件内指路。
- **接入外部文献数据库（可选）.md** —— 库里没有、要去外面找文献时怎么办（含 OpenAlex 与知网专用浏览器配合、查重与入库边界）。用不着就跳过，不影响任何功能。
- **接入去AI味写作技能（可选）.md** —— 如需为外部客户端接入第三方去 AI 味润色技能时的本地适配说明与红线边界。用不着就跳过。

## 约定

- 这个文件夹**不会被当成文献索引**（名字以 `0_Agent` 开头的目录已被检索排除）。
- 成品（论文、资料汇编、周报）不放这里，放隔壁 `0_Agent交付物/`（推荐两层分区：主题根目录放终稿与 `README.md`，中间稿/日志/核验表/备份/验收图放同目录 `过程材料/`）。
- **多空间分区**：默认安装只保留本学术研究空间（`default`）；当你按需在应用或通过 `create_space` 新建技术、生活或独立课题空间时，新空间独立落在安装目录下的 `spaces/<空间ID>/`（含独立 `SPACE.md`、`0_Agent资料库/`、`0_Agent交付物/`），与学术空间的记忆和综述库物理隔离，并自动随小猪备份一同保护。
- `升级与备份/历史备份/` 由应用保留，不会自动删除；它不属于当前生效的工作流，也不会被列进技能清单。
- 完整数据保护可点击右上角“备份”，或在“设置 → 数据与维护 → 备份与恢复”配置：小猪与 Zotero 是独立任务，分别选择目的地、周期、时刻和保留数；Zotero 默认保留 2 份。顶栏失败标记可定位任务与原因，打开页面或重试不会清除，同一任务的相应操作成功后才解除，恢复成功不会清除先前的备份失败；后台发生的失败在下次打开小猪时也能看到。按钮只打开管理页面，不能把它当作已开始或已完成备份。新备份由普通 ZIP 和总清单组成，每个 ZIP 实际不超过5GB；大文件片段由小猪恢复时合并。完整恢复须同套全部文件，不能把一个分包当成独立恢复点；保留数按整套计算。旧单 ZIP 支持恢复并计入原保留策略，不因升级重新打包。这里的模板历史不受任务保留策略清理。
"""

_EXTERNAL_DB_NOTE = _WT.EXTERNAL_DB_NOTE


_MAINTENANCE_README = """# 升级与备份

> 这里统一收纳 PaperPiggy 更新 Agent 工作区时产生的维护材料。它们与当前生效的记忆、技能、
> 参考格式、交付模板和定时任务分开，因此主资料区会一直保持清楚、可读。

## 待合并

当你改过一份出厂工作流或说明，而新版又增加了内容，PaperPiggy 会保留你的原文件，并把新版放进
`待合并/`。应用的 Agent 页可以查看差异、复制任务给 Agent 合并，或在备份原文件后采用新版。

这里的文件**不会自动成为当前规则**。当前真正生效的版本仍在原来的 `技能/`、`参考格式/` 等位置。
如果你在待合并文件里写了笔记，后续升级也不会覆盖它；新版会另起一个文件。

## 历史备份

`历史备份/` 按产生原因分为自动升级、人工采用新版、工作流迁移和旧版整理。每次备份使用独立的
日期目录，里面保留原文件名和原有内容。PaperPiggy 不会自动删除这些恢复件。

完整的数据备份可点击右上角“备份”，或使用应用内“设置 → 数据与维护 → 备份与恢复”。按钮只打开管理页面，不自动执行任务或请求管理员授权。任一任务失败时顶栏保留红色标记，点击可定位对应任务和失败记录；打开页面、取消或重试不清除，同一任务的相应操作成功后才解除，恢复成功不会清除先前的备份失败。后台发生的失败，下次打开小猪也会显示。成功但旧版清理失败属于提醒；无法读取状态属于未知，不能据此判断备份成功或失败。新备份由每包不超过5GB的普通 ZIP 与总清单组成；完整恢复需同套全部文件，选择任意分包交由小猪识别和校验。大文件可能保存为片段，由小猪重组，Agent 不得把单个分包解压完成当作完整恢复。保留数量按整套计，旧单 ZIP 仍支持恢复并计入原轮换策略。

小猪备份把当前资料、待合并内容、这里的历史备份以及所有新建空间（`spaces/` 与 `data/spaces_core/`）一起保存，并可包含专用浏览器完整资料（自动跳过可再生的缓存与嵌套外部技能快照备份避免体积膨胀）；Zotero 独立任务按所选数据目录及整个用户配置的现有内容备份，保留插件和关联信息，默认保留 2 份。原本缺失的附件只记入状态摘要，不阻止备份成功；数据库原记录保持不变，恢复不会补出原本不存在的文件。不得为此自动补下载或扩大到所选目录之外。

先选择每个任务的目的地、周期与时刻，完成后台快照组件的首次配置或旧组件的一次性迁移（用户手动管理员确认），再启用自动计划。完成后官方组件通过受保护通道自动校验更新，无需每次升级重复授权；后台检查与 Agent 不得自动触发 UAC。组件更新错误单独显示，可普通权限重试，仍可用的旧后台、原计划和已有备份保留。软件运行期间也可备份，小猪未打开仍能执行，默认登录 Windows 后补跑。快照或校验失败会保留已有成功版本；新包校验并登记成功后才清理本任务超额旧版，不清理现有“过时备份”。

备份包不加密，可能含登录会话、插件配置和所选 API 密钥，请保护存放位置。浏览器资料换机后可能需重新登录，不解密导出密码。旧格式小猪包仍可校验恢复，其范围不含 Zotero 与浏览器登录资料。

恢复先到新目录验证；原位恢复须用户明确确认并自行退出对应程序，不强制结束进程。小猪原位恢复须先断开 MCP，再退出小猪，由后台完成；期间不要重开。当前目录另留回退件，由用户手动清理。Zotero 保持原自动同步设置，后续同步可能重新应用云端修改或删除。浏览器热备恢复后，首次打开可能提示“恢复上次会话”，应请用户在专用窗口自行核对并确认，再检查标签和登录状态；Agent 不代为点击确认。Agent 不得自行覆盖、删除历史或更改同步设置。
"""

_README_OUTPUT = """# 0_Agent交付物 —— AI 助手的成品都在这

> AI 助手替你查库、综述、写作的产出都放这里；**留在你本机**。
> 每个主题一个子文件夹，一条流水线：检索原始材料 → 写作方案 → 初稿 → 资料汇编 → 补全清单。

## 约定

- **每个主题一个子文件夹，实行两层目录分区**（不同主题各放各的，别混在根目录）：
  - **主题根目录**：只放最终成品（如定稿 `.docx` / 最终报告 / 最终数据表）与一份 `README.md`；
  - **`过程材料/` 子目录**：检索发现日志、引证核验表、中间草稿、原件备份（`过程材料/原件备份/`）、PDF/PNG 渲染验收图与排版/清洗脚本一律收纳在此，避免把根目录堆乱。
- 每个主题夹放一个 `README.md`（用途 / 引注规范 / 与其他材料的关系，模板见资料库/交付模板）。
- `定时任务/` 下放定期任务的成果（如少年司法周报：`周报_日期.md` + `重点摘录.md` 累积台账）。
- 引注纪律：论点带页码、优先引权威期刊、库里没有的标「【待核】」、每个方向列 gaps（缺口）。
- **成品只用人类可读引注**：文献 key 仅用于检索、核验和 wiki 的 `sources` 追溯；交给用户的正文、表格、参考文献、README 和维护报告不得出现裸 key。

## 和你的 AI 助手商量清楚

产出前，和你的助手明确你要的**交付形态**：篇幅、引注风格、要不要 .docx、分成几个文件。
模板在隔壁 `0_Agent资料库/交付模板/`，改模板即改产出样子。
"""

_PROJECT_MEMORY = """# 项目记忆 —— 当前真相

> 这里只记「现在定了什么」：长期偏好、固定规则、当前在做什么、各研究主题一行状态。**保持简短**（上限 3 万字，超了写不进去）。
> 这是不同 AI 助手之间唯一共享的项目记忆。任何助手开始任务前必须先完整读取本文件（= `read_project_memory` 的 core 视图）。
> 助手可以另用自己的 auto memory，但凡在那里保存本项目的长期信息，也必须把同一实质内容同步到这里；私有记忆不能替代本文件。
> 任务产生新的长期偏好、已定决策、关键进度或事实时，助手必须在结束前更新这里（你也可以随手改）。

## 记忆目录怎么分（写错地方会被拒绝，不是建议）

| 放什么 | 落点 | 工具参数 |
|---|---|---|
| 长期偏好、固定规则、已定决策、各主题一行状态 | 本文件 `项目记忆.md` | `append_project_memory(target="core")` |
| 与研究题目无关的作业经验（DOCX 生成、检索方法、工具缺陷…） | `工具经验/<子域>.md` | `target="tools:<子域>"` |
| **某一个研究主题**的结论、材料判断、待核项 | `主题档案/<主题名>.md` | `target="topic:<主题名>"` |
| 历史流水账（只增不改） | `变更日志.md` | `target="log"` |

**一个研究主题只有一个档案、一个作业子域只有一份文件**——新建时会查重，撞了会被退回既有那份。
主题档案与工具经验子域**默认不进上下文**，core 视图只给清单与索引；要用时才
`read_project_memory(scope="topic:<主题名>")` / `scope="tools:<子域>"` 单独取。
这是刻意的：旧主题结论不该在你重开一个题目时挤进来，跟本次任务无关的作业经验也一样。

## 关于我 / 我的偏好
<!-- 例：我是法学研究者，主攻少年司法；引注偏好脚注、CLSCI 优先…… -->

## 当前在做
<!-- 例：正在写「涉罪未成年人分流转处」，产出放 0_Agent交付物/分流转处/ -->

## 各主题状态（一主题一行，详情在 主题档案/）
<!-- 例：- 分流转处：进行中，已定五章结构，详见 主题档案/分流转处.md -->

## 已定决策
<!-- 把定下来、不想反复讨论的事记在这，AI 助手就不会每次重新问 -->

## 交付形态约定
<!-- 篇幅 / 引注风格 / 要不要 docx …… -->
"""

_TOOLS_NOTE = """# 工具经验 —— 按子域分开存放

> 与研究题目无关的作业经验（DOCX 生成链与 LibreOffice 调用、工具的已知缺陷与绕法、
> Zotero 题录修正、检索词怎么配……）不堆在本文件里，而是**按子域分文件**：`工具经验/<子域>.md`。
>
> 每份子域首部有一行「何时该读」。开工必读的 core 视图只带这张**索引**（子域名｜何时该读｜体量），
> 正文用 `read_project_memory(scope="tools:<子域>")` 按需取——单向堆积的大文件谁也读不完，
> 读不完的「必读」等于没读。
>
> 写入走 `append_project_memory(target="tools:<子域>")`；没写子域的落 `工具经验/未归类.md`，
> 维护时再分流。判据不变：换一个研究题目还用得上的，才是工具经验；
> 某个研究主题的实质结论属于 `主题档案/<主题名>.md`。
"""

_CHANGELOG = """# 变更日志 —— 历史流水账（只增不改，最新在最上）

> AI 助手把每次重要动作 / 结论追加到这里，供回溯。由 `append_project_memory(target="log")` 追加。
> 当前真相看同目录 `项目记忆.md`，作业经验看 `工具经验/<子域>.md`，某个研究主题的长线笔记看 `主题档案/<主题名>.md`。

<!-- 示例：
## 2026-07-14
- 建立「分流转处」主题，完成 12 维度检索原始材料。
-->
"""

_DELIVERY_TEMPLATE = """# 交付说明书模板

> AI 助手在每个交付主题夹 `0_Agent交付物/<主题>/README.md` 里照此填写三段。

## 用途
<!-- 这份材料是什么、给谁看、要解决什么问题 -->

## 引注规范
<!-- 引注风格：脚注 / 尾注；页码是否已按官方页核对；未核实项标【待核】 -->

## 与其他材料的关系
<!-- 本主题夹里各文件的关系：检索原始材料 → 写作方案 → 初稿 → 资料汇编 → 补全清单 -->
"""

_FORMATS_README = _WT.FORMATS_README


_TASKS_README = """# 定时任务

> 每个任务一个子文件夹，里面放一个 `任务.md`（人类可读、换 AI 助手也能读、照着在自己日程里重建）。
> **PaperPiggy 不负责定时调度**——定时触发由你的 AI 助手在自己的日程里执行；应用只登记、展示、把成果入库。云端检索和 AI 助手是否联网，取决于你的检索引擎与助手配置。

## 任务.md 格式

    ---
    名称: 少年司法周报
    频率: 每周一 08:30
    启用: true
    调度器: claude-code          # 可选：实际排期落在哪（如 Claude Code 的 scheduled-tasks / cron）。换助手照此重建
    上次执行: 2026-07-14         # 可选：AI 每次跑完回写这行——应用据此显示「上次何时跑」，避免「显示启用≠真在跑」
    ---
    搜什么：过去 7 天内中国少年司法领域的新动态（立法政策 / 司法解释与典型案例 / 学术新论文 / 其他）
    输出：写 0_Agent交付物/定时任务/少年司法周报/周报_<日期>.md；要点 append 进同目录 重点摘录.md（最新在最上）
    收尾：把周报要点用 save_synthesis / update_wiki_page 写成/更新综合页(wiki)——时效结论进综合层才能被之后检索复用（这是 wiki 的活水）；
         md 周报本身仅作人类可读台账（放交付物夹即可，不必也无法作为文献进 RAG）；淡季如实标「本周无新增」，不硬凑

## 怎么建

对你的 AI 助手说「帮我建一个每周一早上的少年司法周报定时任务」，它会在这里写好一个 `任务.md`，
并在它自己的日程系统（如 Claude Code 的 scheduled-tasks）里排期。
换了 AI 助手，让新助手读这个文件夹即可照着重建——任务不会因为换助手而丢。
"""

# agent 中立的工作流——**一个工作流一个文件**放进「技能/」。让任何 AI 助手（不止 Claude）读文件夹即得工作流。
# 11 条核心工作流与 4 条按需扩展工作流各自独立，避免一个文件塞多条流程，也方便用户/agent 增删单条工作流。
_SKILLS_README = """# 技能 / 工作流

> 这个文件夹放你和 AI 助手约定的**工作流**。**一个工作流一个文件**（一个 .md）——别把多条工作流塞进同一个文件。
> **添加你自己的工作流时，绝不需要修改本 `说明.md`**——直接在本目录新建一个 `.md` 文件，`list_workflows` 会自动扫描发现。

## 现有工作流

### 十一项核心内置工作流（自动匹配路由）
- `论文初稿（少年司法版）.md` —— 少年司法论文初稿与施工蓝图；先读本题核心文献的完整原文，再照 12 篇三大刊的真实结构搭骨架，标题树连同「每章准备写什么」先给用户看一眼、无异议即续写；最终成稿交付 DOCX，Markdown 不能替代。
- `综述（少年司法版）.md` —— 少年司法证据可回溯综述；默认派子代理精读与复核，按争点组织理论谱系、概念演进、竞争模式、证据基础、作者内部修正和未决争议。
- `论文初稿（通用暂用版）.md` —— 其他领域论文初稿与施工蓝图的暂用流程；**尚未经过其他部门法训练验证**。
- `综述.md` —— 其他领域的一般研究综述与证据地图；默认派子代理精读与复核，按争点与证据能力分层组织。
- `维护综述库.md` —— 只要提到维护就全量审查：模板升级 / 索引深索 / 检索摘要 / wiki 体检 / 记忆分区 / 工作流元数据，简单事项直接处理，最后全面总结。
- `跨学科发散与补文献.md` —— 写作前打开理论视野：把窄题接到法学近学科 / 政治学·心理学等远学科，反向追踪参考文献并按语种分层补齐库外文献。
- `论文构思与大纲.md` —— 正式起草前的选题构思讨论、核心问题提炼、方向比较与建议大纲设计。
- `重新起草（用户大纲优先）.md` —— 覆盖层工作流：用户已定详细大纲时结构指标降为参考；要求推倒重写时启用任务级零继承与工序倒置（先出《引证核验表》）。
- `论文文字润色.md` —— 观点已定后的对话式双版本跟稿润色（仅润色 + 逻辑框架优化，防旧稿倒灌、去 AI 化保真）。
- `投稿前作者自审.md` —— 作者视角的投稿前对抗性自审（实跑 `draft_gate.py` 门控、声称—证据溯源、研究偏倚与逻辑谬误拆弹）。
- `论文外审返修.md` —— 期刊外审意见返回后的完整返修闭环（现状盘点、只读查硬伤、分类处理修订、版式对齐、答复汇总与双盲匿名交付）。

## 按需扩展工作流（仅用户明确点名启用）

以下 5 条属于 `kind: optional`、`activation: explicit_only` 按需扩展工作流——**日常写作、润色、返修或改格式时绝不自动触发，仅在用户明确点名或提出对应专项任务时启用**：

- `期刊审稿意见.md` —— 替编辑部撰写匿名外审评审意见（不得用于给自己的稿子自查）。
- `实证统计与学术图表.md` —— 实证法学与社科论文的双轨出版图表、三线表、数据溯源账单、Mock 隔离与统计检验红线。
- `AI插Zotero引注.md` —— 向 DOCX 插入、转换或刷新 Zotero 活动引注域（严禁在写初稿、改格式、润色或返修时自动启用）。
- `生成Zotero导入题录.md` —— 生成可直接运行的 Zotero 新建或原位修正事务脚本（含只读预检硬闸与回滚脚本）。
- `使用小猪浏览器.md` —— **跨空间共享**：操控已绑定的 PaperPiggy 独立专用浏览器代办网页检索、核验与表单操作（严守动态端口发现与验证码交还人类红线）。

## 自动附带的参考材料与个人偏好层

- 读取 `论文初稿（少年司法版）.md` 时，`read_workflow` 会自动附带
  `参考手册/论文初稿（少年司法版）—三大刊结构.md`：12 篇《中国法学》《法学研究》《中外法学》的
  逐字标题树，含各章实测字数。它是**结构台账**，**不是独立顶层工作流**，也不规定写法。
- **独立个人偏好覆盖层**：`0_Agent资料库/记忆/写作与体例偏好.md` 存放你的个人写作与体例偏好（如注码位于标点前/后、是否使用「参见」、破折号严苛尺度、中西文空格、禁用表达、默认修订署名、是否叠加去 AI 味技能）。该文件属于用户数据种子，**升级永不覆盖、永不产生待合并文件**；未填写项按工作流默认口径执行。
- 旧版《…—成文技艺手册.md》已彻底停用，不再随应用分发。升级到当前版本时，应用会删除资料库中
  由它管理的全部现存副本，包括用户修改件、待合并件和历史备份。
- 仍在使用的参考材料和工作流可以由你定制。升级时用户修改会原样保留，新版集中放进 `升级与备份/待合并/`。

## 想加一条新工作流？
**新建一个 .md 文件**放这里（如「每周判例梳理.md」「读书笔记整理.md」），可选在顶部写轻量 YAML Frontmatter（`kind`、`activation`、`summary`、`triggers`），正文写清三件事：
① 什么时候用；② 分几步、每步用哪个工具做什么；③ 注意事项 / 铁律。
**绝不需要修改 `说明.md`**，`list_workflows` 会自动扫描本目录并展示你新建的工作流（如需自建索引页，可放 `自定义工作流索引.md`，系统会自动跳过不误当作工作流且永不覆盖）。如果你在 `spaces/<空间ID>/` 下新建了独立空间，该空间的专属工作流直接放进 `spaces/<空间ID>/0_Agent资料库/技能/`，`使用小猪浏览器.md` 会自动跨空间共享可见。之后对任何接入的 AI 助手说「照『XXX.md』做」即可。**别往已有文件里塞新流程，各自一个文件。**

## 都能改
这里每个文件都是**默认版**，你可以和 AI 助手一起改成自己的习惯；换任何助手，读到的都是你这份定制版。
（Claude Code / Codex / 任意 MCP 客户端都直接读这些 .md，无需安装。）
"""

_ROOT_AGENTS = _WT.ROOT_AGENTS
_ROOT_CLAUDE = _ROOT_AGENTS.replace("# PaperPiggy Agent 工作入口", "# PaperPiggy Claude 工作入口")

# 11 条核心内置工作流（顶层 _WF_* 常量供 check_guides.py 静态扫描校验）
_WF_JJ_DRAFT = _WT.WF_JJ_DRAFT
_WF_JJ_REVIEW = _WT.WF_JJ_REVIEW
_WF_GENERAL_DRAFT = _WT.WF_GENERAL_DRAFT
_WF_REVIEW = _WT.WF_REVIEW
_WF_WIKI = _WT.WF_WIKI
_WF_DIVERGENCE = _WT.WF_DIVERGENCE
_WF_OUTLINE = _WT.WF_OUTLINE
_WF_REDRAFT = _WT.WF_REDRAFT
_WF_POLISH = _WT.WF_POLISH
_WF_SELF_REVIEW = _WT.WF_SELF_REVIEW
_WF_REVISION = _WT.WF_REVISION

# 5 条按需扩展工作流（不以 _WF_ 开头，避免混入核心内置工作流计数）
_OPT_WF_PEER_REVIEW = _WT.OPT_WF_PEER_REVIEW
_OPT_WF_EMPIRICAL_CHARTS = _WT.OPT_WF_EMPIRICAL_CHARTS
_OPT_WF_ZOTERO_CITE = _WT.OPT_WF_ZOTERO_CITE
_OPT_WF_ZOTERO_IMPORT = _WT.OPT_WF_ZOTERO_IMPORT
_OPT_WF_PIGGY_BROWSER = _WT.OPT_WF_PIGGY_BROWSER

CORE_WORKFLOW_FILES = (
    "论文初稿（少年司法版）.md",
    "综述（少年司法版）.md",
    "论文初稿（通用暂用版）.md",
    "综述.md",
    "维护综述库.md",
    "跨学科发散与补文献.md",
    "论文构思与大纲.md",
    "重新起草（用户大纲优先）.md",
    "论文文字润色.md",
    "投稿前作者自审.md",
    "论文外审返修.md",
)

OPTIONAL_WORKFLOW_FILES = (
    "期刊审稿意见.md",
    "实证统计与学术图表.md",
    "AI插Zotero引注.md",
    "生成Zotero导入题录.md",
    "使用小猪浏览器.md",
)

AUX_WORKFLOW_FILES = (
    "远程会话直读桥（无MCP时）.md",
)

_JJ_DRAFT_STRUCTURE_REF = r"""# 三大刊的结构：12 篇真实论文的逐字标题树

> 《中国法学》《法学研究》《中外法学》《中国社会科学》法学篇，从库内 106 篇里挑出的 12 篇，
> 标题逐字照抄（含序号与标点），后面的字数是各单元的实际篇幅。
> **只给结构，不给写法。** 框架搭好之后，里面怎么写你自己定。

## 先看几个事实（这 12 篇实测）

- **一级单元数**：4、4、4、4、4、5、5、6、6、6、6、6（中位 5）。4 到 6 章，没有更多的。
- **结语章：7 篇有，5 篇没有——两种都行。** 有的都很短（400—1200 字，王颖那篇「余论」约 500 字）；没有的就讲完最后一个问题直接收笔，龙宗智那篇的最后一句仍是一个具体的操作主张。
- **首章：6 篇是「问题的提出」，6 篇直接进实质章**（何挺「研究设计与方法」、陈光中「逮捕与羁押制度改革的中国实践」、董坤「办案期限抑或羁押期限」）。也是两种都行。
- **一级标题几乎全是名词短语**：12 篇约 60 个一级标题里，只有 1 个不是（龙宗智「应当谨慎判断『违背立法原意』」）。判断句一般下沉到二级、三级标题。
- **各章篇幅极不均匀，而且这是判断的结果不是缺陷**：郭烁同一章里一节 350 字、另一节 4500 字；何挺的事实章占全文三分之二、对策章不到六分之一；龙宗智第二章 8300 字、第六章 2500 字。
- **两种值得注意的骨架**：
  - **中心词贯穿、后缀轮换**（汪海燕）：撤回的正当性／对象／理由／证据后果／程序后果——同一个中心词，每章只换后缀。
  - **问题章与对策章逐节对名**（何挺）：适用条件／监督考察／附带条件／撤销 → 适用范围与条件／监督考察／附带条件／配套措施。

---

## 龙宗智《立法原意何处寻》中国法学2021

```
一、应当谨慎判断“违背立法原意”｜约1800字
二、关于法庭驳回对检察人员的回避申请及相关规范｜约8300字
    （一）司法解释中相关“回避”规范的内容及其关联规范｜约1500字
    （二）关于回避理由限缩的合法性与正当性｜约2600字
    （三）是否应当赋予合议庭当庭驳回不属于法定情形回避申请的权力｜约1400字
    （四）法庭是否应当直接驳回对检察人员的回避申请｜约1600字
    （五）对原因的简析及建议｜约1200字
三、关于“有专门知识的人”报告的效力及相关问题｜约3300字
    （一）突破原司法解释，与《刑事诉讼法》相关规范有明显冲突｜约1100字
    （二）确立有专门知识的人作证的证据地位具有实践必要性｜约1200字
    （三）相关规范存在矛盾给司法操作带来难题｜约1000字
四、关于事故调查报告的证据能力｜约3200字
    （一）承认事故调查报告的证据资格与立法和《解释》不协调｜约2000字
    （二）事故调查报告直接确认为诉讼证据有一定的实践弊端｜约900字
五、关于证据未移送的裁判规则｜约3400字
    （一）具体规定及设置理由｜约1200字
    （二）规则的价值与存在的不足｜约2100字
六、关于对质新规｜约2500字
    （一）相关规则的协调以及执行效力问题｜约1500字
    （二）分案条件下共同犯罪及关联犯罪被告人质证问题｜约1000字
```

正文（不含脚注、中英文摘要）合计约22500字。全文无“结语”“余论”一章——第六章讲完对质就收笔，最后一句仍是一个具体的操作主张。

---
```

## 郭烁《羁押人口率：落实少捕慎押的另一个面向》中外法学2024

```
引 言　｜约1150字
一、中外未决羁押治理水平的评价标准比较　｜约8300字
    （一）中国的未决羁押治理水平评价标准　｜约3400字
        1.羁押状态和统计范围的界定　｜约1000字
        2.数据的可获得性　｜约2000字
    （二）域外的未决羁押治理水平评价标准　｜约350字
    （三）哪一种评价标准更科学？　｜约4500字
二、中国每10万人口中未决羁押人数的实证考察　｜约4300字
    （一）2013—2017年一审刑事案件的拘留率　｜约1500字
    （二）2013—2017年不起诉案件与未移送审查起诉案件拘留率　｜约1100字
    （三）2017年后认罪认罚从宽制度广泛适用是否降低了拘留率？　｜约500字
    （四）未决羁押人数及每10万人口中的未决羁押人数估测　｜约800字
三、中外未决羁押治理水平比较及启示　｜约4600字
    （一）中外未决羁押治理水平之比较　｜约1100字
    （二）中外未决羁押治理水平比较后的启示　｜约3500字
        1.刑事拘留制度的改革设想　｜约1500字
        2.改造逮捕制度　｜约1700字
四、结 语　｜约1200字
```

说明：全文正文约 19500 字，另有 4 张表、4 张图与 44 个脚注。第二、三章的二级标题下多不再分三级（第三章的 1./2. 挂在「（二）启示」之下，不是挂在章下）。原刊为竖排全角标点，本文件把 PDF 抽取产生的半角逗号／分号／括号统一还原为全角，「———」还原为破折号「——」，删去两端对齐产生的字间空格；文字一字未改，脚注序号〔n〕原样保留。
```

## 汪海燕《被追诉人认罪认罚的撤回》法学研究2020

```
一、问题的提出｜约2200字
二、撤回认罪认罚的正当性｜约4300字
　（一）允许被追诉人撤回认罪认罚是保障认罪认罚自愿性的内在要求｜约1300字
　（二）允许被追诉人撤回认罪认罚符合无罪推定的要求｜约850字
　（三）允许被追诉人撤回认罪认罚契合诉讼运行规律｜约1000字
　（四）允许被追诉人撤回认罪认罚能够防范制度风险、保障案件质量｜约1150字
三、撤回认罪认罚的对象｜约2600字
四、撤回认罪认罚的理由｜约2700字
　（一）认罪认罚存在瑕疵｜约900字
　（二）情势变更｜约850字
　（三）认罪认罚不被司法机关认可｜约550字
　（四）无因撤回｜约400字
五、撤回认罪认罚的证据后果｜约2400字
六、撤回认罪认罚的程序后果｜约7300字
　（一）侦查阶段｜约450字
　（二）审查起诉阶段｜约1600字
　（三）一审阶段｜约1200字
　（四）二审阶段｜约3400字
　（五）再审阶段｜约650字

> 说明：全篇只有两级标题。三、五两章与"二审阶段"内部虽有"其一/其二"「第一/第二」等序号，
> 但均为段内编号，不是排印标题，故未列入标题树。
```

## 王颖《少年刑事司法基本原则之重构》中国法学2026

```
一、问题的提出｜约3300字
二、少年刑事司法基本原则之重构思路｜约6300字
　（一）少年刑事司法基本原则与少年司法基本原则的适度分离｜约1600字
　（二）少年刑事司法基本原则与特殊预防理论的融合｜约2200字
　（三）少年刑事司法基本原则的相对独立性考量｜约2500字
　　1. 以“教育与矫正”为核心理念｜约1300字
　　2. 刑罚个别化考量｜约600字
　　3. 与我国少年刑事司法实践相契合｜约600字
三、教育原则｜约5400字
　（一）教育原则的基本内涵｜约2000字
　（二）教育原则的基本边界｜约1700字
　（三）教育原则的本土化展开｜约1700字
四、再社会化原则｜约4800字
　（一）再社会化原则的基本内涵｜约1200字
　（二）再社会化原则的本土化展开｜约3600字
五、辅助性原则｜约3800字
　（一）辅助性原则的基本意涵｜约1400字
　（二）辅助性原则的本土化展开｜约2400字
六、余　论｜约500字

（全文正文约 24000 字，印刷页 265—284，六个一级单元，首末章不分节；二级单元最多的是第二章，三级单元只在第二章（三）下出现一次。）
```

## 何挺《附条件不起诉制度实施状况研究》法学研究2019

```
（引言·原文无标题）｜约850字
一、研究设计与方法｜约1750字
　（一）实证研究的开展时间和地区｜约550字
　（二）数据来源与收集方法｜约700字
　（三）本研究的代表性与局限性｜约500字
二、附条件不起诉的总体适用状况｜约1250字
　（一）全国范围总体状况｜约600字
　（二）调查地区总体状况｜约650字
三、附条件不起诉的具体实施状况｜约13400字
　（一）适用条件与影响因素｜约4700字
　　1．罪名｜约700字
　　2．可能判处的刑罚｜约450字
　　3．悔罪表现｜约550字
　　4．各方意见｜约1000字
　　5．未成年人的户籍及与本地的联系｜约500字
　　6．与相对不起诉的选择适用关系｜约650字
　　7．其他因素｜约850字
　（二）监督考察｜约5100字
　　1．考验期的长短与调整｜约1300字
　　2．监督考察的基本方式｜约1150字
　　3．监督考察的各方主体及其参与方式｜约2400字
　　4．监督考察期内的考评及对违规行为的处理｜约250字
　（三）附条件不起诉的附带条件｜约2900字
　　1．附带条件的功能分类｜约450字
　　2．四类附带条件的总体适用情况｜约400字
　　3．四类附带条件的具体适用情况｜约1200字
　　4．存在的问题｜约850字
　（四）附条件不起诉的撤销｜约700字
四、附条件不起诉制度的进一步发展｜约3600字
　（一）附条件不起诉的适用范围与条件｜约1000字
　（二）附条件不起诉的监督考察｜约900字
　（三）附条件不起诉的附带条件｜约850字
　（四）附条件不起诉的配套措施｜约850字

> 结构特征：第三章（问题）与第四章（对策）**逐节对名**——「适用条件与影响因素／监督考察／附带条件／撤销」对上「适用范围与条件／监督考察／附带条件／配套措施」，只有第四项换了名（撤销 → 配套措施），因为撤销一节的结论不是「要改撤销规则」而是「适用率还可以再提高」，对策便顺势移到制度外部的支撑条件上去。第三章占全文约三分之二，第四章不到六分之一——实证型的重心明白无误地压在事实一侧。
```

## 李倩《诉讼分流背景下刑事速裁程序评判 以德国刑事处罚令为参照》中外法学2020

```
一、问题的提出　｜约1400字
二、德国刑事处罚令程序述评　｜约4300字
　（一）处罚令的适用范围　｜约1250字
　（二）处罚令程序中的指定辩护和协商　｜约1500字
　（三）处罚令的法律效力　｜约600字
　（四）处罚令的适用例外　｜约300字
　（五）处罚令作为诉讼分流处置的司法适用　｜约650字（另附表1、表2、表3三张统计表）
三、刑事速裁程序在诉讼分流处置下的评判　｜约6600字
　（一）建立“书面审”速裁模式和认罪协商机制　｜约2900字
　　1．与处罚令程序的对比　｜约1150字
　　2．“书面审”速裁模式的具体建构　｜约1750字
　（二）在轻罪立法体系下构建刑事速裁程序　｜约2200字
　　1．刑事速裁案件的适用范围不宜盲目扩大　｜约950字
　　2．构建轻罪立法体系下的刑事速裁程序　｜约1250字
　（三）建立分层级的值班律师指定辩护制度　｜约1500字
　　1．值班律师制度的反思　｜约700字
　　2．建立分层级值班律师指定辩护制度　｜约800字
四、结　语　｜约700字
```

## 姚建龙《少年司法社会调查程序的立论根基与功能重塑》法学研究2026

```
一、 问题的提出　｜约1800字
二、 社会调查程序的正本清源　｜约6500字
　(一) 历史根基: 与少年司法制度相伴相生　｜约2200字
　(二) 制度根基: 福利模式与刑事模式的共同选择　｜约1900字
　(三) 法理根基: 未成年人特别处遇与刑罚谦抑的应有之义　｜约2400字
　　1. 科学儿童观与罪错观的内在要求　｜约1350字
　　2. 改良派行为人刑法和刑罚介入程序控制的必然选择　｜约1050字
三、 社会调查程序的功能辨析　｜约10800字
　(一) 教育功能的诠释　｜约3600字
　　1. 教育功能的意涵与依据　｜约1200字
　　2. 教育功能的程序面向　｜约1200字
　　3. 教育功能的实体面向　｜约1200字
　(二) 办案功能的否定　｜约2600字
　　1. 办案指向场域而非功能　｜约1300字
　　2. 量刑功能的悖论　｜约1300字
　(三) 鉴别功能的塑造　｜约4600字
　　1. 鉴别功能的意涵与依据　｜约900字
　　2. 鉴别的内容　｜约1300字
　　3. 鉴别的方式　｜约1500字
　　4. 鉴别后的选择　｜约900字
四、 社会调查程序的立法优化　｜约5500字
　(一) 逻辑前提: 社会调查报告的独立定位　｜约1400字
　(二) 核心思路: 教育功能下基于鉴别的程序衔接　｜约1300字
　(三) 立法优化的具体内容　｜约2800字

（全文正文约 24600 字，不含脚注；无引言、无结语，第四章末段兼作收束）
```

## 陈光中、路旸《我国逮捕与羁押制度改革若干问题探讨》中国法学2023

```
（印刷页 5—26，共 22 页。以下逐字照抄，含序号与标点）

```
一、逮捕与羁押制度改革的中国实践　｜约6500字
    （一）规范与理念的发展　｜约2200字
    （二）实践运行状况分析　｜约2200字
        1. 样本及变量选择　｜约800字
        2. 2017 年—2022 年我国人身强制措施适用情况分析　｜约1400字
    （三）主要问题及其原因　｜约2100字
二、审前羁押制度改革的域外镜鉴　｜约6000字
    （一）西方羁押制度改革的理念与原则　｜约2400字
    （二）西方羁押制度改革的制度与技术　｜约3600字
        1. 在降低羁押率的同时，减少被追诉人不出庭的风险　｜约900字
        2. 加强被追诉人在审前阶段的权利保护　｜约1000字
        3. 通过量化工具提升风险评估的准确性　｜约800字
        4. 使用电子监控降低非羁押措施的监管成本　｜约900字
三、深化逮捕与羁押制度改革的基本原则　｜约6100字
    （一）无罪推定原则：审查逮捕准确化，防范逮捕率过快降低造成“两重风险”　｜约2400字
        1. 严格遵循逮捕标准，提高审查逮捕的准确性　｜约1100字
        2. 避免矫枉过正，防范逮捕率过快降低造成“两重风险”　｜约1300字
    （二）比例原则：风险评估数字化，将风险程度与监管措施准确匹配　｜约2000字
        1. 风险评估由主观化向客观化、数字化方向发展　｜约1000字
        2. 通过“风险评估 + 管控措施 + 附带条件”的方式，提升风险控制的准确度　｜约1000字
    （三）保护性原则：羁押决定民主化，建立完整的审前阶段权利保护体系　｜约1700字
        1. 加强社区参与，提升羁押决定与执行中的民主化程度　｜约900字
        2. 进一步完善审前阶段的保护性权利体系　｜约800字
四、深化逮捕与羁押制度改革的方案与技术　｜约5600字
    （一）考核制度：减少硬性考核指标，增加批捕容错空间　｜约1300字
    （二）替代措施：扩大取保适用范围，防止出现变相羁押　｜约1200字
    （三）电子监控：明晰法律性质定位，推动分级分类使用　｜约1200字
    （四）风险评估：设立独立评估机构，精细区分风险类型　｜约1000字
    （五）羁押听证：建立案件过滤机制，增强听证实质效果　｜约900字
五、结 语　｜约700字
```

**结构上值得记的三点**：

1. 四个一级标题不是「问题—原因—对策」的三段式，而是「中国实践（实证）—域外镜鉴—基本原则—方案与技术」。**原则与方案被拆成两章**，第三章每一节的标题都写成「原则：思路」的对子（「无罪推定原则：审查逮捕准确化」），第四章每一节写成「抓手：动作」的对子（「考核制度：减少硬性考核指标」）。同一批建议因此被过了两遍：先在原则层证成，再在技术层落地。
2. 第三章（一）的两个三级标题构成一组自我拉扯：「1. 严格遵循逮捕标准，提高审查逮捕的准确性」与「2. 避免矫枉过正，防范逮捕率过快降低造成“两重风险”」——**在保障人权的原则名下写一节反向刹车**，这是全篇结构上最不常规的一步。
3. 第二章的四个三级标题全部是动词短语（「减少……风险」「加强……保护」「通过……提升」「使用……降低」），没有一个是「××国的××制度」。比较法章的标题本身就在防止写成制度介绍。

---
```

## 亢晶晶《“职权主导型”刑事分案模式研究》中外法学2022

```
一、问题的提出｜约 1050 字
二、“职权主导型”刑事分案模式的具体表现｜约 4550 字
　（一）分案标准的便宜性｜约 700 字
　（二）分案动机的策略性｜约 850 字
　（三）分案过程的职权性｜约 1600 字
　（四）分案审理中对质权的附属性｜约 1300 字
三、“职权主导型”刑事分案模式的形成机理｜约 4400 字
　（一）“服务型”的刑事分案功能定位｜约 1800 字
　（二）“重实体、轻程序”的思维惯性｜约 1000 字
　（三）“配合过度、制约不足”的公检法关系｜约 800 字
　（四）“案卷笔录中心主义”的裁判方式｜约 780 字
四、“职权主导型”刑事分案模式的风险｜约 2850 字
　（一）分案被变相赋予入罪功能｜约 900 字
　（二）前案裁判效力的扩张｜约 1000 字
　（三）后案的审理违背庭审实质化要求｜约 700 字
五、“职权主导型”刑事分案模式的优化｜约 6600 字
　（一）建立刑事分案的层层制约机制｜约 2200 字
　（二）赋予被追诉人分案过程参与权和救济权｜约 1300 字
　（三）保障分案审理中被追诉人的对质权｜约 1600 字
　（四）阻断前案裁判效力在后案的扩张｜约 1600 字
六、结　语｜约 400 字

（全文正文约 19,850 字，不含脚注与英文摘要。全篇一级单元 6 个，首末章零节，
中间四章各分 3—4 节，节以下不再分层，无三级标题。）
```

## 叶小琴《未成年人保护立法的理念与制度体系》中外法学2022

```
一、问题的提出｜约2300字
二、对保护主义的系统性反思｜约5400字
　（一）保护主义法学建构的误区｜约2900字
　（二）保护主义法律体系论的困境｜约2400字
三、未成年人保护立法的多元主义理念｜约4600字
　（一）未成年人保护立法模式与基本功能的关系｜约2100字
　（二）我国未成年人保护立法的三种理念｜约2500字
四、未成年人保护法律的“三根支柱”体系｜约5300字
　（一）支持主义及其立法体系｜约1800字
　（二）矫治主义及其立法体系｜约2100字
　（三）转处主义及其立法体系｜约1400字
五、涉罪未成年人保护刑法立法的具体功能｜约6300字
　（一）“保护区”功能｜约1500字
　（二）“试验田”功能｜约3200字
　（三）“连通器”功能｜约1600字
六、结  论｜约800字
```

## 董坤《刑事诉讼办案期限：功能变迁与诉讼化改造》法学研究2024

```
引 言｜约1300字
一、办案期限抑或羁押期限｜约2400字
二、办案期限的功能变迁｜约3600字
　（一）历史解释的再回溯｜约800字
　（二）“办案期限补充规定”的落脚点仍是办案期限｜约1400字
　（三）通过修改法律逐步确认办案期限的应然功能｜约900字
　（四）小结｜约800字
三、办案期限管理的实践样态和潜在问题｜约4600字
　（一）办案期限管理的实践样态｜约1700字
　（二）办案期限管理的潜在问题｜约2900字
　　1. 外部监督力量缺失易引发暗箱操作｜约1000字
　　2. 当事人在办案期限管理中的参与度和话语权不足｜约700字
　　3. 缺失期限利益的保障机制和救济渠道｜约1300字
四、办案期限管理模式的诉讼化改造｜约6000字
　（一）彻底的诉讼化改造方案暂不可行｜约2300字
　　1. 抛弃办案期限可能加剧诉讼迟延｜约1400字
　　2. 普遍的上诉或申诉救济程序可能制造新的讼累｜约500字
　　3. 缺乏配套制度机制的跟进｜约400字
　（二）渐进性诉讼化改造方案的提出｜约3700字
　　1. 法律上明确分离办案期限和羁押期限｜约350字
　　2. 增加期限延长或调整中当事人的参与度和话语权｜约1100字
　　3. 建立办案期限迟延的救济补偿机制｜约600字
　　4. 完善配套衔接机制｜约900字
　　5. 加强检察机关对办案期限管理的外部监督｜约550字

（注：第一章“一、办案期限抑或羁押期限”通篇不分节，靠“文义解释—体系解释—历史解释”三段推进；第四章“（二）渐进性诉讼化改造方案的提出”在 1—5 之前另有约 900 字不带序号的方案总述。）
```

## 姚建龙《未成年人违警行为的提出与立法辨证》中国法学2022

```
（正文起首有一段无标题引言，约 700 字，未列入下表。印刷页 266—282，共 17 页，正文约 1.75 万字。）

```
一、违警行为概念之提倡与定性　｜约3300字
　　（一）违警行为概念之提倡　｜约1250字
　　（二）违警行为的法律性质　｜约1950字
二、违警行为独立分级的必要性与法律竞合　｜约3900字
　　（一）“严重不良行为”存在的问题　｜约1600字
　　（二）《预防未成年人犯罪法》与《治安管理处罚法》的竞合　｜约2300字
三、保护主义与《预防未成年人犯罪法》的应有立场　｜约4450字
　　（一）少年法中的保护主义　｜约1800字
　　（二）对《预防未成年人犯罪法》的反思　｜约2650字
四、先议权的归属争议与厘定　｜约4300字
　　（一）双行政机关决定模式的检讨　｜约850字
　　（二）先议机关的选择　｜约1700字
　　（三）罪错先议与保护处分措施决定权的一体化　｜约1750字
五、结　语　｜约800字
```

> 注：目次页作“五、结语”，正文标题作“五、结　语”（字间空一格），此处照正文。

---
```
"""

# 已停用手册不再保存正文或加入出厂模板；以下名称只用于升级时执行用户明确选择的彻底清理。
_OBSOLETE_JJ_DRAFT_HANDBOOK_FILENAME = "论文初稿（少年司法版）—成文技艺手册.md"
_OBSOLETE_JJ_DRAFT_HANDBOOK_STATE = "obsolete-jj-draft-handbook-removed-v1"
# v6 起的自动附带材料：12 篇三大刊的逐字标题树，工作流第二节要求动笔前整篇读一遍。
_JJ_DRAFT_COMPANION_KEY = "rely/技能/参考手册/论文初稿（少年司法版）—三大刊结构.md"

# 顶层工作流 → 自动附带材料。键用顶层文件名，值用 _template_specs 的模板键。
# 路径必须在调用时由 _template_specs 懒计算，不能在 import 时缓存绝对路径；
# 隔离测试和用户数据目录切换都依赖 base_dir() 的实时结果。
_WORKFLOW_COMPANION_KEYS = {
    "论文初稿（少年司法版）.md": (_JJ_DRAFT_COMPANION_KEY,),
}


def workflow_companion_specs(workflow_name):
    """返回指定顶层工作流应自动附带的模板规格，顺序稳定。

    返回磁盘实际路径而不是模板正文，调用方必须读取用户当前文件；集中待合并版本
    不能在运行时偷偷替代主手册。
    """
    filename = Path(str(workflow_name or "")).name
    if filename and not filename.endswith(".md"):
        filename += ".md"
    wanted = _WORKFLOW_COMPANION_KEYS.get(filename, ())
    if not wanted:
        return []
    specs = {spec[0]: spec for spec in _template_specs()}
    return [specs[key] for key in wanted if key in specs]


_FRONTMATTER_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---(?:[ \t]*\r?\n|\s*\Z)", re.S)


def _strip_yaml_scalar(raw):
    v = str(raw or "").strip()
    if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
        return v[1:-1].strip()
    return v


def _fallback_workflow_summary(body_text, max_chars=200):
    """无 Frontmatter summary 时，抓取正文首段非标题说明作为摘要。"""
    para = []
    for raw_ln in str(body_text or "").splitlines():
        s = raw_ln.strip()
        if not s:
            if para:
                break
            continue
        if s.startswith("#") or s == "---" or s.startswith("<!--"):
            if para:
                break
            continue
        cleaned = s.lstrip(">").strip()
        if not cleaned:
            if para:
                break
            continue
        para.append(cleaned)
    joined = re.sub(r"\s+", " ", " ".join(para)).strip()
    if len(joined) > max_chars:
        joined = joined[:max_chars - 1].rstrip() + "…"
    return joined


def parse_workflow_frontmatter(text):
    """轻量解析工作流顶部的 YAML Frontmatter（kind / activation / summary / triggers）。

    零外部依赖，兼容 inline 列表（`triggers: [a, b]`）与多行列表（`- item`）。
    无 Frontmatter 时自动抓取首段非标题说明作为 summary；若开头出现 `---` 但未闭合或语法异常，
    通过 `error` 字段上报供维护体检。
    """
    src = str(text or "")
    norm = src.lstrip("\ufeff")
    meta = {
        "kind": "",
        "activation": "",
        "summary": "",
        "triggers": [],
        "has_frontmatter": False,
        "error": "",
    }
    body = norm
    m = _FRONTMATTER_RE.match(norm)
    if m:
        meta["has_frontmatter"] = True
        fm_block = m.group(1)
        body = norm[m.end():]
        cur_list_key = None
        for raw_ln in fm_block.splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("#"):
                continue
            if ln.startswith("- ") and cur_list_key:
                item = _strip_yaml_scalar(ln[2:])
                if cur_list_key == "triggers" and item:
                    meta["triggers"].append(item)
                continue
            cur_list_key = None
            if ":" not in ln:
                meta["error"] = f"Frontmatter 行缺少冒号分隔：{ln[:60]}"
                continue
            k, v = ln.split(":", 1)
            k = k.strip().lower()
            v = v.strip()
            if k in ("kind", "activation", "summary"):
                meta[k] = _strip_yaml_scalar(v)
            elif k == "triggers":
                if not v:
                    cur_list_key = "triggers"
                elif v.startswith("[") and v.endswith("]"):
                    inner = v[1:-1].strip()
                    if inner:
                        meta["triggers"] = [
                            _strip_yaml_scalar(x)
                            for x in re.split(r"[,，]", inner)
                            if _strip_yaml_scalar(x)
                        ]
                else:
                    val = _strip_yaml_scalar(v)
                    if val:
                        meta["triggers"] = [val]
            elif not v:
                cur_list_key = k
    elif re.match(r"^---[ \t]*\r?\n", norm):
        meta["error"] = "顶部 Frontmatter 起始 `---` 未闭合"

    if not meta["summary"]:
        meta["summary"] = _fallback_workflow_summary(body)
    return meta


NON_WORKFLOW_SKILL_FILES = frozenset({"说明.md", "自定义工作流索引.md"})
SHARED_OPTIONAL_WORKFLOW_FILES = ("使用小猪浏览器.md",)


def list_workflows_meta(space_id="default"):
    """扫描指定空间 skills_dir() 下全部 `*.md`（排除 说明.md、自定义工作流索引.md 及历史旁本/备份），返回结构化工作流元数据。

    - default 空间：11 核心内置 → 按需扩展 → 用户自建 → 辅助说明
    - 其他空间：本空间自定义工作流 + 全局共享按需扩展工作流（如 使用小猪浏览器.md）
    """
    sid = _norm_space_id(space_id)
    if sid == "default":
        ensure_scaffold()
    sdir = skills_dir(sid)
    core_order = {fn: i for i, fn in enumerate(CORE_WORKFLOW_FILES)}
    opt_order = {fn: i for i, fn in enumerate(OPTIONAL_WORKFLOW_FILES)}
    aux_order = {fn: i for i, fn in enumerate(AUX_WORKFLOW_FILES)}

    def _build_entry(p, *, shared_from_default=False):
        txt = _read(p)
        fm = parse_workflow_frontmatter(txt)
        body = _FRONTMATTER_RE.sub("", txt.lstrip("\ufeff"))
        m_h1 = re.search(r"(?m)^#\s+(?:工作流[：:]\s*)?(.+?)\s*$", body)
        title = m_h1.group(1).strip() if m_h1 else p.stem

        is_builtin = (sid == "default") and (p.name in core_order)
        is_optional = (p.name in opt_order) or shared_from_default
        is_aux = (sid == "default") and (p.name in aux_order)
        is_custom = not (is_builtin or is_optional or is_aux)

        kind = fm["kind"] or (
            "builtin" if is_builtin else (
                "optional" if is_optional else (
                    "auxiliary" if is_aux else "custom"
                )
            )
        )
        activation = fm["activation"] or (
            "explicit_only" if (is_optional or kind == "optional") else (
                "fallback" if is_aux else "auto_match"
            )
        )
        return {
            "filename": p.name,
            "stem": p.stem,
            "name": title,
            "path": str(p),
            "kind": kind,
            "activation": activation,
            "summary": fm["summary"],
            "triggers": list(fm["triggers"]),
            "is_builtin": is_builtin,
            "is_optional": is_optional,
            "is_custom": is_custom,
            "space_id": "shared" if shared_from_default else sid,
        }

    builtin, optional, custom, auxiliary = [], [], [], []
    seen_names = set()
    if sdir.exists():
        for p in sdir.glob("*.md"):
            if not p.is_file():
                continue
            if p.name in NON_WORKFLOW_SKILL_FILES or ".new" in p.stem or ".user-backup-" in p.stem:
                continue
            entry = _build_entry(p)
            seen_names.add(p.name)
            if entry["is_builtin"]:
                builtin.append(entry)
            elif entry["is_optional"]:
                optional.append(entry)
            elif sid == "default" and p.name in aux_order:
                auxiliary.append(entry)
            else:
                custom.append(entry)

    # 非默认空间附加全局共享工作流（如 使用小猪浏览器.md），避免重复复制维护
    if sid != "default":
        default_sdir = skills_dir("default")
        for fn in SHARED_OPTIONAL_WORKFLOW_FILES:
            if fn in seen_names:
                continue
            sp = default_sdir / fn
            if sp.is_file():
                optional.append(_build_entry(sp, shared_from_default=True))
                seen_names.add(fn)

    builtin.sort(key=lambda x: core_order.get(x["filename"], 999))
    optional.sort(key=lambda x: opt_order.get(x["filename"], 999))
    custom.sort(key=lambda x: x["filename"])
    auxiliary.sort(key=lambda x: aux_order.get(x["filename"], 999))
    return {
        "space_id": sid,
        "workflows": builtin + optional + custom + auxiliary,
        "builtin": builtin,
        "optional": optional,
        "custom": custom,
    }


def _rules_summary_text():
    """「AI 写综述遵守的规约」通俗摘要——放资料库供人类一眼看懂 AI 被约束成什么样；
       完整权威规约仍是引擎维护的 data/wiki/WIKI.md（每个接入的 agent 接入时自动收到全文）。"""
    try:
        wiki_md = str(C.WIKI_SCHEMA_MD)
    except Exception:
        wiki_md = "（应用数据目录）/wiki/WIKI.md"
    return f"""# AI 写综述遵守的规约（摘要）

> 这是 AI 助手往你的「综述库(wiki)」写回内容时**必须遵守的规则**的通俗摘要。
> 完整、权威的规约由应用维护，真身在：`{wiki_md}`
> （每个接入的 AI 助手在连接时都会自动收到这份完整规约，无论用 Claude Code 还是别的助手。）

## 五条核心（你的安全底线）

1. **原文只读 + 另存综合**：AI 不直接修改原始文献或 Zotero，把综合结论**另存**成综述页。只有你明确要求并通过工具安全闸时，它才能添加来源、建库或深索，从而更新 PaperPiggy 索引。
2. **新页标「🤖 未核验」**：AI 新写的综述页带未核验标记，检索时会被降权——你一眼看得出哪些尚未复核。
3. **核验版与待审稿分开**：AI 更新你核验过的页时，只提交一份不参与检索的待审修改；原核验版继续显示和检索。你可在应用里查看正文、来源和互链差异，再接受并核验、先编辑或放弃。发现旧结论被新文献推翻时，AI 仍应先标「过时」并写明理由。
4. **可一键删**：任何 AI 写的综述页，你都能在「📖 综述库」页一键删除。
5. **看清联网边界**：原始文献与综述文件保存在本机；本地检索不会上传待检索文本。选择云端检索或使用外部 AI 助手时，完成对应任务所需的文本会发送给你配置的服务。

## 想看完整规约？
打开上面那个路径的 `WIKI.md`；或在「🤖 Agent」页的教程第 8 章「权限与安全」里一键复制它的完整路径。
"""


# ═══════════════ 出厂模板升级器 ═══════════════════════════════════════════════
# 历史坑（这条链最后一环长期是断的）：老 _write_if_absent 只在**文件不存在**时写。于是我们每改进一次
# 出厂模板（工作流 / README / 规约摘要），**所有已经跑过一次的机器——包括开发机自己——永远收不到新版**：
# 「改功能 → 同步指引给 agent」在最后一步默默失效，用户手里还是老指引。
# 修法（照抄本项目已验证的范式：wiki_store._FACTORY_HASHES + 下面的 _LEGACY_WF_HASHES）：
# 为每个出厂模板记住**历次出厂版**的 normalized-sha1（去掉所有空白后算），然后
#   · 文件不存在                                   → 直接写（等同旧 _write_if_absent）；
#   · 文件 hash ∈ 名单（= 某个历史出厂版，用户一个字没改）→ **静默升级**到新版；
#   · 文件 hash 不在名单（= 用户/agent 改过）        → **保留用户的文件**，把新版集中放进待合并区并提示合并。
# 不能靠「含有某几个特征串」判断出厂原样——用户在文件末尾追加自己的规矩后特征串依然都在，那样会覆盖掉他写的东西。
#
# 【维护方式：改完模板文本后必做】跑一次
#     build\py312\python.exe src\agent_ws.py --print-hashes
# 把打出来的新 hash 追加进下面 _FACTORY_HASHES 对应条目（**旧 hash 一个都别删**——删了老用户的出厂原样
# 文件就会被误判成「用户改过」，白白多出一堆待合并文件）。当前这一版的 hash 已经在名单里，所以下次改模板时
# 它自动就成了「历史出厂版」，老机器照样能静默升级。

# 机器相关的可变片段掩码：规约摘要里内嵌了 WIKI.md 的**绝对路径**（因机而异），不抹掉就没法把 hash 写死。
# 只匹配反引号包起来、以 WIKI.md 结尾的片段——生成端与读入端一致地抹成占位符，比较才成立。
_MASK_WIKI_PATH = re.compile(r"`[^`\n]*WIKI\.md`")


def _norm_hash(text, mask=None):
    """normalized-sha1：（可选先抹掉机器相关片段，再）去掉**所有空白**算 sha1。
       算法必须与 wiki_store._norm_hash 保持一致——改算法 = 名单里所有历史 hash 当场作废。"""
    t = text or ""
    if mask is not None:
        t = mask.sub("«VAR»", t)
    return hashlib.sha1(re.sub(r"\s+", "", t).encode("utf-8")).hexdigest()


def _exact_hash(text, mask=None):
    """保留 Markdown 空白语义的出厂指纹；只统一 CRLF / CR 为 LF。

    工作流的缩进、行尾双空格和空行都可能改变含义。任何覆盖、删除、并发校验和“已是当前版”判断
    必须使用本指纹。旧 normalized hash 继续保留，只用于识别历史版本来源，不能单独授权破坏性动作。
    """
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if mask is not None:
        t = mask.sub("«VAR»", t)
    return hashlib.sha1(t.encode("utf-8")).hexdigest()


# 各出厂模板的**历史** normalized-sha1 名单（新版往对应集合里 add，旧的永不删）。
_FACTORY_HASHES = {
    "rely/技能/远程会话直读桥（无MCP时）.md": {"a4fab7f59c51c159aec9b88d32cdaebe344814fe",   # 2026-09-08 首版
                                                 "e47af5e08eb0ee40b8e73521db976651411d00e7"},   # 2026-12-14 移除 kb.py quote
    "rely/工具/kb.py":                    {"3219fa5fb854ccfbc9115d8437571da2852727e8",   # 2026-09-08 词法召回+API 精排
                                           "021e3ba3df14e11b62a6322c86f7dc0214da3abd",
                                           "fa0d72611ca17b78fb1bff622fa1ae502e2f0d20",
                                           "22972935aa96e6a3098197384828ff061ec3625e",
                                           "1b335ce3e040735c59c121dd44575e9442e8758c",   # 2026-12-06 中阿数字等价+防条例外误切
                                           "fdde34553ddc10ed8d1c6babb78a1ae819ae4274",   # 2026-12-14 移除 quote 子命令
                                           "306c9eecacf7fecf7b09665f248e1b0d9dbd8636"},  # 2026-12-22 v1.6.0 多空间 --space / spaces
    "rely/工具/draft_gate.py":            {"8256c796d81097536161451259076330d4c75233",
                                           "67901caebdd7dc99fcf4e7a52959dadffc699f1e",   # 2026-12-06 英文弯撇号/法律修订年份/en-journal隔离修复
                                           "a538dbf84f36f891a491f82050e9a875c8f4f231",   # 2026-12-22 v1.6.0 谚文/软性对冲提醒/forbid_hangul/skip_title_len
                                           "a60d6f159db62459308dfe4b6370cb6c9a67f33f"},  # 2026-12-25 加固更新
    "home/AGENTS.md":                     {"b0d3287a85db180a4095849223d2bf4ce19517f3",   # 2026-09-08 远程会话闸门
                                            "903219e637563515cc0b85eb50229352784c4e66",   # 2026-08-20 v6 工作流上线
                                            "4484e95570ece0386e0734797a7ccd487fc464cc",
                                             "e50c7cafd16ca2c6e8ba88b6b607465605e65af5",
                                            "f1441b3010fd1f86b0062e76760233d8a71bb50b",
                                            "db394a944698d6d3dcef8cc0699a7463c1c68de4",
                                            "c6fbc5f1bca2f5ba6ea1ac11e80389e70980c834",   # 2026-08-10 自建骨架＋子代理分工
                                            "35ff785250b8963550ca03dad5580e2c80146abb",   # 2026-08-13 记忆分区闸门
                                            "9377e9e53fb9885e15681bfac8bd64dd2d1b56cb",   # 2026-09-02 工具经验按子域分区
                                            "8535232ce0b01f60c5decd64770ea001cb41c188",
                                            "c96035138b906f340f578958ff74f64838c6edde",   # 2026-12-05 11核心+4按需工作流与单源入口
                                            "23e94c641bce79961d5a595780037915d96d8a78",
                                            "d618db2998bb60201bc8e692efd43c0eb22df97f",   # 2026-12-06 对齐专用浏览器设置文案
                                            "dd7e8646c8e8ddae695e04e710c4c2ec1ffb544f",   # 2026-12-22 v1.6.0 多空间+过程材料+小猪浏览器
    },
    "home/CLAUDE.md":                     {"59f57afc8b801a6b286597ce1434fd3e38f39b7a",   # 2026-09-08 远程会话闸门
                                            "959ea188788c2fd5ea974fa8ff0b581b8d2811c6",   # 2026-08-20 v6 工作流上线
                                            "4e7fc7f0d4ba2a199e11897b8c7fdc5c286cab04",
                                             "d7d13de421a115ad0eab0b3ae72b1097155dd053",
                                            "779426078d1d3180f5e4bc981366ecba00c9c38b",
                                            "854430041085e33f28ae80db7b175d202586ff61",
                                            "1a48521824986471499c18f320515ddc76129974",   # 2026-08-10 自建骨架＋子代理分工
                                            "a7f290f76c89d465b434152322491cb66394acdf",   # 2026-08-13 记忆分区闸门
                                            "3ca15a86d1268e79823e2f5cb2c643feb2e58611",   # 2026-09-02 工具经验按子域分区
                                            "fa7073e390d7cddda417b20bb24f602e575bc757",
                                            "921b36998b48f34ae5d8ad7088c27399b44dd75b",   # 2026-12-05 单源派生 CLAUDE.md
                                            "5b06a01dd425dd33851f8f052216ac53f0c0c3e5",
                                            "5d0c7ad230029375e74cda236fe77e1922fc1cec",   # 2026-12-06 对齐专用浏览器设置文案
                                            "b99eb5ed7ba8ade89593957de7c767f5bf20289d",   # 2026-12-22 v1.6.0 多空间+过程材料+小猪浏览器
    },
    "output/README.md":                 {"0e59bde65651fba0a5bd3a54f45484ea1864ed5e",
                                             "58902f982ad4222627b011e0ee0dc3bc9c82537d",   # v2 成品禁止裸 key
                                             "bfc752dead604715c630e1eb11e9226bf7ab19f1"},  # v3 过程材料两层分区
    "rely/README.md":                   {"8597457c03352140af5ae8d89c706b8a2f9a9258", "b53c6a509e936515641ee291b5c0bd3e3af0a76d", "2afc1e1ef2c34ffd208324704ad67f87616e1d86", "a7963918daa2a2a88a04fe10b64c32b87481c883", "8a596c19896e457c57437faa0d759049a319f16c",
                                             "8dbd1492154e409deef7db6b05ae28205f5e2edd",   # 2026-08-29 外部数据库接入说明
                                             "b31c3884a02e6f21429f92856dea6b8bd4b3d23f",
                                             "d4345590a32767766515e21a9e376503efcefef2",
                                              "994f3370bdee7a172fe538f09f49f60e08039457",
                                              "459f767e0b9861a5413d12a516017fb8474d6860",
                                              "a554e6c0d7244c2701ce0c83076029541fdf7152",
                                              "2201243125fbc85c144b42e3d7886b742dc9f1ce",   # v7 项目记忆强制闸门
                                              "a9a0fbf625e8e8d92b390d2f9944cd2dee9d8fb2",   # v8 记忆四分区
                                              "0edc373dfa74961ea7f66e17ecf15c276bb29ac7",   # 2026-09-02 工具经验按子域分区
                                             "2f8fca78b06dbc9b8776ef47541083ebf198c052",
                                             "f8484093112fa1b978a4046f7b262fc123d162ea",   # 2026-12-06 v1.5 完整资料库说明
                                             "51e87feb742fc446d952ece644062781b0894371"},  # 2026-12-22 v1.6.0 多空间+5扩展+6工具种子
    "rely/升级与备份/说明.md":          {"69aa1b951cf1993a55b473dd2c3b71b8a31ace12", "56c186648af5f4313a052ac2ed2ba1c1f8ea0d0e", "c4d654d3e8700ec19525d0067fd85205a04340ee", "8649594957720e75a0565269ca93d640e647dda1", "cc966d2d9fd4dc098cc64ebf044308f349b71807", "efc52a1336613c0c481b5628ab14dd16a5e99885", "67fccf854e72f8029bbf24fe7c831c51aa030121", "a2c6dd7d34fe37f6d12bb769501417fd8dd77591", "83e5941c2f4076bdc119c354399e826e2a7c79f6"},
    "rely/记忆/项目记忆.md":            {"3c8387860ad95913a602b87b9447bc80bf5a7403",
                                             "1777cb6d1c2e0d764d138cf8dc51ea02a4ad75d8",   # v2 项目记忆强制闸门
                                             "c42a75c9539a179b0fb92e2461368b8254f01c08",   # v3 记忆四分区
                                             "1fc3d75e76c51a0d19f69c44ea1f52d49568ec05"},   # 2026-09-02 工具经验按子域分区
    "rely/记忆/工具经验.md":            {"d326325e7c7df3d92f03d82fe6e99e9f3aa95c86",   # v1 2026-08-13 新增分区
                                             "ced11f8b3f51666bd0bd364967987c4a0b2c8855"},   # 2026-09-02 工具经验按子域分区
    "rely/记忆/变更日志.md":            {"4d9a267ca46f94ff7d257c8c7b9ac486ec15f1fc",   # v1 2026-07-14
                                             "286d0967f7c9adb33e298a4cef3c6eaef427fa4d",   # v2 指向四分区
                                             "55427411d77871234127df308fd78e73e425a697"},   # 2026-09-02 工具经验按子域分区
    "rely/记忆/写作与体例偏好.md":      {"0f7d1f7201a7affb57db90ee7b535b8db19946e2"},   # 2026-12-05 个人偏好覆盖层种子
    "rely/记忆/工具经验/DOCX与PDF交付.md":        {"10dc504c2bf1e34f4eceb89010730ec04fcd8809"},   # 2026-12-22 v1.6.0 新增工具经验种子
    "rely/记忆/工具经验/页码与引注核验.md":       {"832fcdb333688294de0cac39f63ce2349bf14f81",
                                                     "ad442a5c83f07079ae60e590c2a3135f6994e3f5"},   # 2026-12-14 移除 locate_quote 改用 read_source
    "rely/记忆/工具经验/法条与法源核对.md":       {"1631b67be97bcc7652290e8dc835a18f6ece4a93"},
    "rely/记忆/工具经验/子代理与任务调度.md":     {"eefa68b9cd6dc0c12aaa66187c925d5f3f09e3e6"},
    "rely/记忆/工具经验/实证数据与文书提取.md":   {"580e618bdb350a76e07ad90371e8d9a95a3bba64"},
    "rely/记忆/工具经验/DOCX版式修改与脚注手术.md": {"9899d5d686c0498acfed3970f7934f8e0df0734a"},
    "rely/交付模板/交付说明书模板.md":  {"ad22abdf9bfa208e19f761c42e4ddcceb93031a2"},   # v1 2026-07-14
    "rely/交付模板/N维度检索汇总模板.md": {"3125f12deb8d60265b171e0f3cc9f847717b4783"},  # 2026-12-05 N维度检索汇总模板
    "rely/参考格式/说明.md":            {"6613758c89cf04441a5dd11b75f23912e5092fd0",   # v1 2026-07-14
                                         "0ef71520419166342f34ddf73e95855267ed03a8",
                                         "175f24eb9c48bf424c1a1163d9404a812e2b3548"},   # 2026-12-06 列出3套官方空白范本
    "rely/参考格式/zotero-create-items-template.js": {"a9d32c3e91899e30f3d06b23a088438b37f58254"},
    "rely/定时任务/说明.md":            {"3a3e8897533e902d48eaa21c20bd1d9143dcd2e8",
                                             "5006ec14550e234e40d9d2fd575c57a1d0b058f9"},   # v2 调度与联网边界
    "rely/技能/说明.md":                {"1a5f6069767bb8e7e1939509d6027c49b69319e7",   # 2026-08-20 v6 工作流上线
                                            "de19ded63470c2c7975a19eb0f012f14214b62a7",
                                             "33f52df5011ac84f49139577c2f67eaa162513c0",
                                             "9d6fda0eb3f9c2f2287035f4af10dcaf431aa585",
                                             "39483ed6b1244c2c7432cbdbc1b0a8e4ede5b442",
                                              "3a020266b1dcc65a1384323a01dccc21c7633eac",
                                              "399d9c21475aba81a83b1ef0b9257ff686bb0999",
                                             "a11b31ba048a4bfa658759f0184b08f1df69b323",
                                             "7242faccc204aed97cc53cd6120fca7c5b267107",
                                             "914c157f91df1c91bb28637e8e17939d4f7afae2",
                                             "a662d0579c349748c190cf0cbb1c52512b174813",
                                             "6d0a6079b101b850d153929c82e6e693fe11104f",   # 2026-12-05 11核心+4按需+个人偏好层
                                             "000285e68812b91418e8c5ef577a73e4797ef921",   # 2026-12-22 v1.6.0 5按需扩展+多空间+自定义索引
    },   # 历史版本均保留；当前版明确彻底移除停用手册
    "rely/技能/写论文与综述.md":        {"5027f5d8e6c6837907e5ddbc294de7b2f10d5de3",
                                             "ee9f25dc732f19acc62a95094b9159669ef74326",
                                             "04951705502b6cced56dca9cca145ec64e01a876",
                                             "6f1c82b020fad509e00b8bf956f88d34d5e81429",
                                             "35f90edf1c4dfbf899f82c9036efb6acca685e2b",
                                             "7ef669e2afd43e55a97a0091bbcdcab908aa6f5e",
                                             "e428cd8eef744cde51f4097a0d3b4b5929db39bd",
                                             "12151bfb320db1cd52fb91bb0fa1580e900c736e"},   # v8 主题归类与成品引注
    "rely/技能/论文初稿（少年司法版）.md": {"4a375d4525583e618d4785c718e720e0881afbc5",   # 2026-08-21 引号规则去掉台湾地区例外 + 示例改真全角
                                            "645ca9fa2dd53dd4e9d15bdfeeb7611ccf2ef9ae",   # 2026-08-21 v6 新增「施工蓝图」交付形态
                                            "1ec4ac1b05d298a9293151cf296e6aa93227e6d2",   # 2026-08-20 v6 工作流上线
                                            "b2bc7584dba5803a7da155d875d503110a391841",
                                             "30e0d1af2a9fe9bfb8f50cdf0bcf3933fe2a86ec",
                                             "f5899bca17fdb867fa0f8eb961b3002df23ac696",
                                             "b5cc328f23e1a82aaec6f98c5e00ded5f94cec92",
                                             "b432f520692d71409a73b1edb57253da003e902d",
                                             "50ec30045e0b8f5c8943f637eafc5ec1669d3be1",
                                            "56414e3014d44267496a98f2208e677e9bf1981c",
                                            "702ebfbb07e64de5cf809cedefd766b88fcd4c36",   # 2026-08-10 准入自检＋自建骨架＋子代理分工
                                            "85e8f24e9163f24d053b2140ba8c7c8fff596726",   # 2026-08-10 选型前侦查＋骨架卡③内容简述
                                            "26afecd7add403be0ad2137c5ad0999cb12d8331",   # 2026-08-10 检索发现日志
                                            "9b120594096acab1e1599f0d1339be8d3e884c76",   # 2026-08-10 自审：五处分工＋未答复也不派
                                            "bd12c62cfa1d31796f00a093a4b2a4b935b80489",   # 2026-08-13 记忆分区：按主题取档案
                                            "c317a0886bc90a9bc6299b74726a477545e5ea3a",   # 2026-12-05 Frontmatter+十条禁区+偏好层
                                            "dd79064511c82b447bb6ec67aa9eefb30dddb560",   # 2026-12-22 v1.6.0 过程材料分区+docx_toolkit
    },
    _JJ_DRAFT_COMPANION_KEY:            {"ba936abdef5792648ebaf41d312858ae08517626"},   # 2026-08-20 v6 工作流上线
    "rely/技能/综述（少年司法版）.md":     {"102ff6bed6f77feef770d3cd774a5d10b0f6a1bc", "67416c20a8e18100417c381b3c367fa3e8e56251",
                                             "03fc842fbe92f766fca610b43f994a00fc7ca2f3",
                                             "78813da32536db7a4400d2e4673958825bfe2fa2",
                                             "909eb2daed265f857763f0370c59fa2021ad9217",
                                             "179bba9478bdef5b3cf49d2230058430b173784a",
                                             "1238ce0b8978fb058ea2febc08a2165707e84435",
                                             "b6bc79bd22213d6a13e7a1c5bbf8ad61bb9228ff",   # v7 未答复也不派
                                             "50addedae1216391f9af1e12b1008f4170ed0bf2",   # v8 记忆分区：按主题取档案
                                             "83301c8ff8df57d595d8085e6332435a85bd8b95",
                                             "f100dad3c5ee6019d953ba1690c77779f64dae1d",   # 2026-12-05 Frontmatter+默认派子代理
                                             "c6e102554ba49dcdd321880040a280d932930b58"},  # 2026-12-22 v1.6.0 过程材料分区
    "rely/技能/论文初稿（通用暂用版）.md": {"0470c2dce26aeb631786c2c4b49d278b093b918d", "acce553594c4fe91963856b5a838b3cfbb5e1289",
                                             "0530522f7424fd5319f31ae47f6e796eb2b81b4c",
                                             "394e745f16d50345d99951325ad246a68305fdac",
                                             "e7966c9df8eba5b1a081ee5abba7eaaa4f993785",
                                             "7e41f47414f6ee73c121be9c1f3debdff5a78430",
                                             "e97b549bde099424db3955fd0ad1b01b0f5e4c10",
        "1058f411420ad8342f13f02e3b48aaefcadd458e",   # 2026-08-13 记忆分区：按主题取档案
                                             "b3b1c19f33e612ae905b6f6b0af65229a92a09de",   # v7 未答复也不派
                                             "308cb243b8a49e05228ed99ffe7a9066bfd7d2d3",
                                             "1009cee2c81504daadb504fdd86c6436744d4afa",   # 2026-12-05 Frontmatter+通用版同步
                                             "7329235cba11bb3785d14df4e2509ef9ebbc4599",   # 2026-12-14 移除 verify_claim/locate_quote
                                             "a1049e3c0ffd913d0139890c3ae21d2e6a0c20bb"},  # 2026-12-22 v1.6.0 过程材料分区+docx_toolkit
    "rely/技能/综述.md":                   {"34a620fa4dd852e8fd6f44144603f781ac1270e8", "5b9a828cdf7ed37087d236615d6f486194610ed1",
                                             "5df136580f83f5840a7c5d24cb9e45793963d70d",
                                             "a1c20dd73d0f71a65167f0544937050d1d9d746a",
        "fa5902cc2adc0a7e4f142353cf13f928b6646690",   # 2026-08-13 记忆分区：按主题取档案
                                             "99eb1068c9b65cc9bd6937fbad7dbbec808105e6",
                                             "2673d0aac1437069bc6e195cbd48a77283824339",   # v5 未答复也不派
                                             "a08f8cd1115f5f8c0d80b4e3e8f940b67ca8f55b",
                                             "a663e396933ef670c0b9e135d63f7bd493fc2949",   # 2026-12-05 Frontmatter+默认派子代理
                                             "931b2d1f91c30b4e85954c6c1208fd63ff5de9d7",   # 2026-12-14 移除 verify_claim/locate_quote
                                             "219aa49ec528bc4a34947df2b095dd4c56a12528"},  # 2026-12-22 v1.6.0 过程材料分区
    "rely/技能/维护综述库.md":          {"ada886d3bf34277de35f6530a02874efcffaac92",
                                             "25646a2433e3a913d32803e3bf895f062424bba2",
                                             "8fd036b38a135c0a7e4e930e3a6b3a3cc74c22b8",
                                             "e32747b30fa5bb155b1756f6280407cc503a1a43",
        "9c114123b56aab2270c0acb17124ec41b383eac0",   # 2026-08-13 记忆分区：写回按落点分流
                                             "5b888af8252c80be37bf708001f6043edc284bc7",
                                             "0f634960b09378940467eb5cbc2a551f3b3c985b",   # v5 维护主题归类与成品引注
                                             "203ea66b14077258413eeede2d19fb4ea4ae7da0",   # 2026-09-02 工具经验按子域分区
                                             "facbf437106b118bb11a99df3cac7f5c0fe4dbc4",
                                             "eee18697aa5e5da56b9ec2ffab03c544763043b6",   # 2026-12-06 引入 compact_project_memory
                                             "34978aadc44387b652f43d3c2b1095b7825abdfb"},  # 2026-12-22 v1.6.0 7b多空间三层自整理+安全体检
    "rely/技能/跨学科发散与补文献.md":  {"5dc99c7cd7cac23354e6915eee406e6b47e42a8e",
                                             "31bdc59679d88640ed0d0dcfbb6c925792329a77",   # 2026-08-29 按语种路由：外文元数据库 / 中文全文库
                                             "82638e95b18d9a1ed33da80d42dfe9b676814548",   # 2026-08-29 外部数据库接入说明
                                             "737a2bfbb061fb18671be71dde8fb6a6fcd558d3",   # 2026-08-29 补文献前先 check_duplicates 查重
                                             "5aa2171c342492cae321f3ae68764baa3402c867",
                                             "f0cc893989e6a04f3983c12a35a55974a9883b42",
        "83ab560d8422e868a4391fa6dc24d2855c4cbd37",   # 2026-08-13 记忆分区：按主题取档案
                                             "9d11e6c36bbf7fb7d87a780648024f77834eda2e",
                                             "65eebc4e0bac45cb51c968d6e00540281fdc23e5",
                                             "d10b7e4a057592aede311a20f69e58bf462b8a28",
                                             "3e4dc3dcd90ab59f7d95ebebb799d7d63a2467ef",
                                             "c4df1b1d216e65247c8cd4121df3cfd75608681f",   # v8 按四研究工作流分流
                                             "9118b48b0049c41c6b90d99a25fb26892d1f2226",   # 2026-12-05 Frontmatter+更新
                                             "763ab0ace0e741352fe365a1bf35d30577d70f38",   # 2026-12-14 移除 verify_claim
                                             "28761ce186d6c4c84ecb9fbc8209c3bb2b7a6596"},  # 2026-12-22 v1.6.0 过程材料分区
    "rely/技能/论文构思与大纲.md":        {"28fc0f3f23a80cd3a944b3034c220f9349af55fd",
                                           "5a6d1f5728d3007b653854b853ee9e8f32cf20e0"},
    "rely/技能/重新起草（用户大纲优先）.md": {"d68933129d5af882b76a9d3d850e77e094b560be",
                                              "5c238b2a4d71d7764c1ddb41eea7d4cd1b2ecc37"},
    "rely/技能/论文文字润色.md":          {"b8aeccdc7c5445f8f0b5e141827aa45d1e8e3f64",
                                           "01627308da7ecae88ef1c7955ec38b44e4d4bedb"},
    "rely/技能/投稿前作者自审.md":        {"ca461a766f71e9d3311b92de0ff7c46fbc98ced2",
                                           "d672506db43e121b18d8ed89c58b6db872006b45"},
    "rely/技能/论文外审返修.md":          {"9e43d8978a240d7da086389d4d6f8207e7dad750",
                                           "c12e4a83379d68544196ec107e51e70dd9670985",
                                           "59bf971f079009760e4ecc2953193e45d493c20d"},
    "rely/技能/期刊审稿意见.md":          {"13f1ed2192e0d05a7094056b6efe5cd1197f1911",
                                           "55c0fb70f35b89f20723c53a1688d120ca93771b"},
    "rely/技能/实证统计与学术图表.md":    {"57ae620110bf2590dc90f226dd97bfe4ccefae13",
                                           "8a8344df9d7e4c655ced785073e72077f6371589"},
    "rely/技能/AI插Zotero引注.md":        {"74facb80610530d57503f6bca9b6c7fee3478ff5",
                                           "749720ddf43ac0aeaff6a640a3fd88f5b73599fc",
                                           "1f4a0dd21d6da354c21d6316f55c5f627654f1f4"},
    "rely/技能/生成Zotero导入题录.md":    {"c035529d9ed294fa6c9f034038c4bd51a690c7e4",
                                           "ca44bd9c162e4496d260cb20e06dc0998d5b560a"},
    "rely/技能/使用小猪浏览器.md":        {"e695d81b107f61d879128372ecdb0736579af660"},   # 2026-12-22 v1.6.0 新增跨空间共享工作流
    "rely/接入外部文献数据库（可选）.md": {"3ee0936061c2f2559174b242cb9f15853b4397ab", "7da73b131e16420d9a6a293157491e11c9684891",
                                             "c147e5bb128ecf57d431ae28384261f3c2b52ab5",
                                             "75bbf672ad2433f7cf16b246e3a954b436876ba6",
                                             "c7a361e45fbde338e0433933005c752170b0e001",
                                             "61d37628db84fa4b833de4a06492d8756da0f8b1",   # 2026-08-29 外部数据库接入说明
                                             "34c3a8a2a6f361e900bf497f21aa11b61d66dd2e",
                                             "8e289da8f80fc80dacd189a9349f814b7268d479"},   # 2026-12-06 对齐专用浏览器设置文案
    "rely/接入去AI味写作技能（可选）.md": {"81b6c6a3eb80bfb0d2440d792650b31d958df631"},
    "rely/AI写综述遵守的规约.md":       {"0e792f4d4c0b698d187d59623f835b76d6056d7d",
                                             "c5d41ca5ba5c44774e38d8b20bbe59695cc1459e",
                                             "b48b2a9ee2e5dae23557d6587a22fcbab10161d2"},   # v3 待审稿安全边界
}

# 工作流与脚本历史出厂正文的 exact-sha1：破坏性升级只认这里，不再仅凭“去所有空白”的旧指纹。
# 既有工作流的值从 git 历史正文复算；本轮新增工作流与脚本保留每次已登记的出厂候选指纹，旧值不删。
_WORKFLOW_FACTORY_EXACT_HASHES = {
    # kb.py / draft_gate.py / zotero-create-items-template.js 属于代码脚本，缩进与空行都有语义，必须 exact 校验。
    "rely/工具/kb.py": {"574098ef7779da96465a400bfccafb6908fbf7d0",                        # 2026-09-08
                       "109dccf385639bcbce050028ce14d19518b85a6b",
                       "6907d8dae5603e89ad7a02b2dd062524305c74c3",
                       "86998d89fd563ee674d974faedffcefcd44ec94c",
                       "3093cecb56ef77e6e30af5d236520fac84088312",                        # 2026-12-06
                       "6a3c3f5e9e85ca42f4d37f2d42ddac1918609652",                        # 2026-12-14 移除 quote 子命令
                       "e0b3106fb02d0609e7b52ff0ca6444ca8109a5f8"},                       # 2026-12-22 v1.6.0
    "rely/工具/draft_gate.py": {"4882debf893e9f13004bb8f0b775b7a04d4391ab",
                                "d0e65de86f7f5db95c6409dcd1b3ae73e9859435",
                                "3db5ad5f3ab858e85749caf7ed0e949e43ff7e2c",
                                "05bfd72879dd1a4bd7f1a2a64b84b93d89ff46f8"},
    "rely/参考格式/zotero-create-items-template.js": {"c1091b03fb2a7c4ed0ddd2f7883cca966bface9e"},
    "rely/技能/远程会话直读桥（无MCP时）.md": {"26e1e8402fe448a86b73bda9d1fcb55f1ec6c67c",  # 2026-09-08
                                                 "9b2ca872ffb1ac0897473ec1f70db8687131a3da"},  # 2026-12-14 移除 kb.py quote
    "rely/技能/论文初稿（少年司法版）.md": {
        "1c5e3856bdcf6929c022d88b63b5ae0eef397568",   # 2026-08-21 引号规则去掉台湾地区例外 + 示例改真全角
        "c56b37b96aacefa194f661bfd6696501fc00d929",   # 2026-08-21 v6 新增「施工蓝图」交付形态
        "0f08c995a6890e63a64f6582ea54b2dba45797f5",   # 2026-08-20 v6 工作流上线
        "cef90fa0caa5ecc9a114594f0aa4b42906127e74",
        "14bbdb70138279391a48afc0576af3db07d1b29a",
        "f5e2bf5cc65a74bb2b29f500df9dd8317394d81c",
        "e336347153dbda35844c8914422fe02912999ac2",
                                            "b922f2a46938ffffc55860fb5cdb30c60141a412",
                                            "7d05687e60b73c791c3da2f18788acb606f8ea98",
                                            "250fe8eba750efeec3272de4e04d47ef695ce433",
                                            "23fc14043766fee49bbcdf8cfc681ef6f4340512",
                                            "4778bf897e9259f7a5a0b20da04b8bb5214dd4b9",
                                            "abd881eec875fda78df33f6b88341f33d1c0c9a8",   # 2026-08-13 记忆分区：按主题取档案
        "7a34c723ac158f77ff895581f72f120d74c1dc9c",   # 2026-12-05
        "7f651a80ec5d1946b8f177768ca3713915b6da4b",   # 2026-12-22 v1.6.0
    },
    _JJ_DRAFT_COMPANION_KEY: {
        "5909b9a8b32a1b8eb3e9c202e249166e19802e96",   # 2026-08-20 v6 工作流上线
    },
    "rely/技能/综述（少年司法版）.md": {"c267d9fdd1783e2c18032c9f7f1e6bee13626dcf",
        "0fdc017f9a124b3e0080c143faa96317b34a7ac0",
        "a935caeda73581e18af7e489448c9bf7dd333ca2",
        "114ece83ed7a094b7065ddcce4219e22583333f3",
        "cff7d7df9bf8dcbc78174b24345d859aff545be0",
        "34e7b89d9a45088712c1cab150d86053b008a43e",
        "086b6dc05039c88f757ae51d21362751e1230aa4",   # 2026-08-13 记忆分区：按主题取档案
        "e2d6a6eb5c76ca0a07dbe8148a7984f4f8c986ea",
        "af8d44197e7f3622ab59b5bf401d5cba73dec2f1",   # 2026-12-05
        "e1af8dc25e9716e5302f936659711e2085bb8f5a",   # 2026-12-22 v1.6.0
    },
    "rely/技能/论文初稿（通用暂用版）.md": {"a37a7d04502635ea974bea5d0baf463d82ef7670",
        "05c18647c0a711310ef8f62078c5a36f7c2fab34",
        "4e4cb78af23872cc2287431519ed73d783e7c589",
        "95fc0f1b2a33457037bf182179eee3f6d302a2ae",
        "bee4f14ddcb7447565a5b8a404dbe73bfeea0415",
        "285c2fb598822f72364f9728a0c8805102eb8a9f",
        "d7550fa18a8a1307e25395cc611a99dc9e129686",
        "6bd8305c4b8a145a36070cfb62025034bebfaf80",   # 2026-08-13 记忆分区：按主题取档案
        "0c5d78be4c705ff6ca2b4bdbbbd4a24274454783",
        "aaf399e11a4cdbd0c6a583510922c3014893c689",   # 2026-12-05
        "930f81b822ed43604258385cee721bc579024f11",   # 2026-12-14 移除 verify_claim/locate_quote
        "dd13812b1393f6509d8b6b859074a439674d81b1",   # 2026-12-22 v1.6.0
    },
    "rely/技能/综述.md": {"135d4a6b5195ee88c0af501c8151389994b0ad13",
        "19d8d07b6822e5920ecd73a9c34e4c8913947700",
        "a20d9a6d3c08ca3285fa1356ebda27e6d69bfd6a",
        "7effe1a12b0304a3272a99c0bdaedf04ce69a91b",
        "49b8f588f081da0e88cadff88999f21072e89066",
        "539ecd43c52ee54a8b0ca36325ff82c8d0e9d0b7",   # 2026-08-13 记忆分区：按主题取档案
        "29ade9e6eb96462e41f75edd8491a4108b5d3476",
        "daef3614cf3456cc26857204a2db218100de5104",   # 2026-12-05
        "0c8dd944b9588ba92314d9754772276fabb9f483",   # 2026-12-14 移除 verify_claim/locate_quote
        "50b615b37868eb8c17b3f49514fc4172aee24604",   # 2026-12-22 v1.6.0
    },
    "rely/技能/维护综述库.md": {
        "06f8d02417c02b5ce885c0e76fc645a5b78fb8f4",
        "425fa4c8b9c8698aa035ba134f1efa5b7611d5ad",
        "61f0c5dad98a19187f76d0acec14ab75d6ef33de",
        "42269c82a699624e52560c3085dadde6f75bbd1b",
        "94bdefa8c0bb07b729c751eb4c4dcf3881410480",
        "6ba9a21b2bbd223c83e6a8bfec8aeae318b5b3af",   # 2026-08-13 记忆分区：写回按落点分流
        "a44d7ca97c564b3c1f507f489ab67245f3770838",   # 2026-09-02 工具经验按子域分区
        "7e9ea07bf640b3eff8c4ece4d2c57befa43e4264",   # 2026-12-05
        "64a99097ee9b7273ba1e73069db452a8f762e0d2",   # 2026-12-06
        "808181852aed9c2f4dfa700b9ee7b5ac983d987d",   # 2026-12-22 v1.6.0
    },
    "rely/技能/跨学科发散与补文献.md": {
        "6edb19366d284a4ffc6bad63a5c506b337d6526f",   # 2026-08-29 按语种路由：外文元数据库 / 中文全文库
        "7d7dcc3c499690a5a022e74fb5015bddef3028f8",   # 2026-08-29 外部数据库接入说明
        "f767b684f0d6d1b232f75ba3a584f49939366ab6",   # 2026-08-29 补文献前先 check_duplicates 查重
        "849a752f1553be909a124066c67e6c378e82e91b",
        "83aef592b31b1a8dedf7dd7113329f98ecc948db",
        "2a91b1846718a3dd8f91786d568fed2b84449695",
        "af8b159974feb9dea18c54f2c45a81f192ce3a81",
        "b01cc6419811181981381532fbcff39eb001a42a",
        "99df608855b75ee4ee740b7304cf665663ca6f3c",
        "a59f9be921895e7554d93dfc067870865e21a7ff",
        "644e2508b6ddc70c07a34bc75e731b06d5094f5b",
        "21783d86c1cedb83de9e66c3422d28c0e93cad19",   # 2026-08-13 记忆分区：按主题取档案
        "5e2c18930d495572878c9e8d8079a142f306a93c",   # 2026-12-05
        "1812b5f60bf74b425ca53ac7748cdac461b629a5",   # 2026-12-14 移除 verify_claim
        "e8328626ec39cc7f01f5dde9351245268a58900f",   # 2026-12-22 v1.6.0
    },
    "rely/技能/论文构思与大纲.md":        {"802a61c94f3dbd50dd7be74ff778d69fd805823e",
                                           "762b6636da8432066818fa57855ded5570954bcb"},
    "rely/技能/重新起草（用户大纲优先）.md": {"6ef62ffbc67ba842d4cb1819857ea61130dc5da2",
                                              "a46bcdec812afef7ea98129eccfd670b6469b09a"},
    "rely/技能/论文文字润色.md":          {"111ef1637688febb37c963a050c3d01a4a380153",
                                           "d0d6e8b797ec94b7b1dd3656b84c3ec06f295e09"},
    "rely/技能/投稿前作者自审.md":        {"f4236fc42d4c897978e64c83a69733d6018ee21a",
                                           "33fc8efdf98eee9a28c7db685333a58803eae6ff"},
    "rely/技能/论文外审返修.md":          {"bea4e00f7ea6aba4b7dde6b31c0d89386346901f",
                                           "2e6787dee8f1aec05e10cc2fe846768e5d2218ea",
                                           "eddb807a882160adfd1cabc55e954236099d6073"},
    "rely/技能/期刊审稿意见.md":          {"23a2974c1102aba0d3e205b0029a42413f79e6b5",
                                           "f5f78316fc55eb4197775e30b6f86b92d6ac61df"},
    "rely/技能/实证统计与学术图表.md":    {"8e8881d7344000c60fb50501da5b537387008d1b",
                                           "e924f1dfd819204f9fc608fa91eedb9aa5e84fc5"},
    "rely/技能/AI插Zotero引注.md":        {"67beac5dcf13f8a057cd371ede40cd4ebabcb803",
                                           "246b628747a93b02bece9ee0a929c3572b61d800",
                                           "e94d2e585f4b8a9cd522aa081572857ab38a414b"},
    "rely/技能/生成Zotero导入题录.md":    {"aa61280a53d2a824860dafe4a85e9330a1e71373",
                                           "f2e106ca13cb304fe8c7868d715bbb0e0cd7fa47"},
    "rely/技能/使用小猪浏览器.md":        {"3de793f5ab5185fdd50e0fb76042f1e996f0f962"},
}


def _template_hash(key, text, mask=None):
    """工作流保留空白语义；其他历史模板沿用既有 normalized 指纹。"""
    return _exact_hash(text, mask) if key in _WORKFLOW_FACTORY_EXACT_HASHES else _norm_hash(text, mask)


def _factory_hashes_for(key):
    """返回真正可授权静默覆盖的历史指纹集合。"""
    return _WORKFLOW_FACTORY_EXACT_HASHES.get(key, _FACTORY_HASHES.get(key, set()))


def home_docs_dir():
    """AGENTS.md / CLAUDE.md 的落点——跟着启动入口 run_localkb.py 走。

       安装器版的入口在安装目录根，规约也放根：用户打开安装目录就看得到，
       Claude Code / Codex 把它当工作目录时还会自动读进去。
       绿色包（竞赛包/演示包）把入口收进了「其他\」，根目录是刻意清爽的，
       这两份便跟着过去——那里接上 MCP 时 instructions 会下发同样的规约，
       不靠文件被自动读，所以搬走不丢东西。
       备份照样带上：backup.CORE_IN_HOME 里登记了「其他」这个根。
    """
    base = base_dir()
    if (base / "run_localkb.py").exists():
        return base
    alt = base / "其他"
    if (alt / "run_localkb.py").exists():
        return alt
    return base


_REMOTE_BRIDGE_GUIDE = r"""# 远程会话直读桥（无 MCP 时）

## 触发条件

**当前会话里没有 `localkb` 的任何工具时，一律用这条。** 典型场景是 Claude 的 Cowork／远程会话：
会话跑在与 Windows 宿主隔离的 Linux 侧，只把安装目录挂载进来读。`claude mcp add localkb …`
配的是本机 Claude Code 的 MCP，跟远程会话是两套东西，配了也不会出现在那边。

判据只有一条：**手上有没有 `read_project_memory` / `search_localkb` 这些工具。**
有就走正常的 MCP 路径，本条不用读；没有就照本条执行，不要因为「连不上知识库」停下来问用户。

两条已经堵死、不必再试的路：

- **起 MCP 服务器**——`mcp_server.py` 要用 `python\pythonw.exe`（Windows 可执行文件），远程侧是 Linux，起不来。
- **打 daemon 的 HTTP**——daemon 绑在宿主的 `127.0.0.1:8770`，远程侧没有到宿主的路由，全部 `ConnectionRefused`。
  远程侧**有**外网（精排就靠它），但那对连宿主没用。

## 开工前检查

工作目录是挂载进来的安装目录，一般在 `~/mnt/<安装目录名>`（不确定先 `ls ~/mnt`）。
下文一律以 `~/mnt/PaperPiggy` 为例，换成你实际看到的那个。

### 第 0 步：一条命令接上（**新会话的第一件事，不要跳**）

```bash
python3 ~/mnt/PaperPiggy/0_Agent资料库/工具/kb.py boot
```

一次做完三件事：接上知识库、报库内状态、输出**项目记忆 core 视图**——**跑过即满足项目记忆闸门**。
core 分段输出（每段 15000 字，与应用 `read_project_memory` 同口径），按结尾提示 `--part 2` 往下读完。

**零安装**：jieba 借应用自带的那份（版本与建库时一致，法律词典口径同源），BM25 用 numpy 直算库里
现成的索引，精排走标准库 HTTP，**不需要 pip 装任何包**。
`python3 kb.py doctor` 报每个依赖从哪来、索引在不在、精排通不通（含一次真实往返自检）。

## 用户决策点

- **精排不通时要不要继续**：`doctor` 报精排不可用（不是 API 模式、没配 Key、余额为 0），检索会自动回退纯词法
  并在每次结果里打警告。这时可以照常干活，但名次质量下降，**须在报告里说明**；要不要先去应用里配好，问用户。
- **写回记忆**：`kb.py memory --append` 是桥唯一的写操作。产生了长期信息就照写，不必问；
  但**新建主题档案**桥不代劳（查重闸在应用侧），档案不存在会直接报错——此时先确认是不是同题的另一个名字。

## 分步做法

### 第 1 步：记忆的其余取法

```bash
python3 kb.py memory core --part 2        # core 往下读
python3 kb.py memory topics               # 只看主题清单与状态
python3 kb.py memory "topic:核准追诉"      # 取某一份主题档案正文（默认不取；用户说旧结论作废时不许取）
python3 kb.py memory "tools:页码与引注核验"  # 取某一个工具经验子域
```

### 第 2 步：检索与读原文

```bash
python3 kb.py search "低龄未成年人核准追诉" -k 12          # 发现型检索，每篇最多 2 段
python3 kb.py search "保护处分" -k 8 --sort tier          # 按期刊等级排
python3 kb.py search "先议" --scope meta                  # 只搜题录（题名＋摘要）
python3 kb.py search "分流" --key I59T6HU6,KRTHAULJ       # 只在指定几篇内搜
python3 kb.py search "……" --pool 400                     # 加深候选池（更全，API 往返更多）
python3 kb.py search "……" --no-rerank                    # 跳过精排，只看纯词法名次

python3 kb.py read I59T6HU6 --from 3 --to 6              # 读原文，PDF 逐页并附期刊印刷页码
python3 kb.py read STAT-7524D91BD031E4 --article 第二百七十八条
python3 kb.py meta KRTHAULJ                              # 完整题录 ＋ 深索状态 ＋ 被哪些综合页引用
python3 kb.py sources --q 姚建龙                          # 按作者/题名/刊名列题录
```

### 第 3 步：引注与核验

```bash
python3 kb.py cite I59T6HU6 --page 3                     # 出脚注（自动把 PDF 顺序页换成印刷页）
python3 kb.py page I59T6HU6 3                            # 只做页码换算，带 conf/quality
```

### 第 4 步：法条与综合层

```bash
python3 kb.py statutes                                   # 按条入库的法规清单
python3 kb.py statutes "刑事诉讼法" --article 第二百七十八条
python3 kb.py wiki list
python3 kb.py wiki get concept-bao-huchufen-yu-shaonianchengxu
```

### 第 5 步：收工写记忆

```bash
python3 kb.py memory --target core  --append "……"        # 长期偏好／固定规则／已定决策
python3 kb.py memory --target "tools:<子域>" --append "……"  # 与题目无关的作业经验
python3 kb.py memory --target "topic:核准追诉" --append "……"
python3 kb.py memory --target log   --append "……"        # 流水账
```

## 铁律

1. **只读。** 桥不建库、不写 wiki、不改综合页、不动 `data/` 下任何文件。唯一的写操作是
   `memory --append`，落点是 `0_Agent资料库/记忆/` 下的纯文本，与应用索引无耦合。
   要建页改页，等回到有 MCP 的会话，或让用户在应用里做。
2. **召回是词法的，没有向量召回——这一条必须写进交付。** 桥用库里现成的词法索引、应用自己的
   jieba 法律词典与同义词扩展召回，再调应用同一个 reranker 精排、同一条公式加期刊权重，所以
   **名次与应用高度接近**；但 dense 那一路要读向量库，远程侧装不动，**字面不沾、语义相近的文献仍可能漏掉**。
   所以：靠它**发现**文献可以，靠它断言「库里没有 X」不行——换几组词再搜，或用 `--scope meta`
   与 `sources --q` 从题录侧兜一遍。凡研究报告用到桥的检索结果，在分工说明里写清本轮走的是直读桥。
3. **主题档案默认不取。** `memory core` 只给清单；用户说「旧结论作废、重新来」时，一次 `topic:` 都不许调。
4. **`memory --target "topic:<名>"` 不代建新档案。** 一个研究主题只有一个档案，查重闸在应用侧，
   桥不绕过它：档案不存在就报错退出，请先确认是不是同题的另一个名字。
5. **不要写进 `data/`，也不要在挂载目录里留临时文件。** 远程侧删不掉挂载目录里的文件
   （`rm` 报 `Operation not permitted`），中间产物一律放远程 shell 自己的 `$HOME` 或 `/tmp`。
6. **法条仍走《查法条闸门》三步。** 第 ① 步「库内」在这里就是 `kb.py statutes` / `kb.py read --article`；
   库内没有再走 `chineselaw` MCP——但**远程会话里通常也没有那个 MCP**，那就直接告诉用户，
   再走联网路径找官方原文并双来源交叉验证。
7. **写作类工作流照旧全额生效。** 本条只解决「拿不到数据」，不改任何研究与体例规则：
   论文初稿、综述、重新起草那几条该读还得读（在远程侧直接 `cat 0_Agent资料库/技能/<文件名>.md`，
   `list_workflows`／`read_workflow` 在那边没有）。

## 完成标准

- 开工第一条命令就是 `kb.py boot`，并在报告里写明已读记忆 core。
- 每一处进正文的引证，都用 `kb.py read` 读过该页原文；
  页码用 `kb.py cite`／`kb.py page` 换算，标「页码推算」的逐条人工核对。
- 报告里写明本轮走的是直读桥、无向量召回，以及精排是否可用。
- 产生长期信息的，收工前 `kb.py memory --append` 写回对应分区。

## 最终报告

除各工作流本身要求的内容外，另写明三项：① 本轮取数走直读桥（无向量召回），精排可用与否；
② 检索用过哪些查询词、各自命中什么（有《检索发现日志》要求的照记）；③ 写回了哪几条记忆、落在哪个分区。
"""


def _kb_bridge_source():
    """直读桥 kb.py 的出厂正文＝应用模块目录里的那份源码（分发包在 app/，开发仓库在 src/）。
       它是**代码**不是文案：真源在 kb.py 自身，这里只负责把它铺进资料库，绝不另存一份副本
       ——两处各写各的正是「改了源码忘同步」那类幽灵 bug 的温床。
       读不到就返回 None，调用方跳过这条 spec（宁可不铺，也不铺一个空文件覆盖用户的）。"""
    try:
        return (Path(__file__).resolve().parent / "kb.py").read_text(encoding="utf-8")
    except Exception:
        return None


def _draft_gate_source():
    """学术稿件质量门控 draft_gate.py 的出厂正文＝应用模块目录里的源码真源。"""
    try:
        return (Path(__file__).resolve().parent / "draft_gate.py").read_text(encoding="utf-8")
    except Exception:
        return None


def _template_specs():
    """全部出厂模板的清单：(名单键, 落点, 当前文本, 掩码, 是否「用户数据种子」)。
       ensure_scaffold 与 --print-hashes 共用这一份，防止两边漂移（漏算 hash = 老用户平白多出待合并文件）。
       seed=True 的文件是**给用户/agent 自主填写的数据种子**（项目记忆 / 工具经验 / 变更日志 / 写作与体例偏好 / 5 份工具经验方法论种子）：
       出厂原样时照样升级（没有用户内容可丢），但一旦被写过或老用户已有内容就**安静保留**、永不覆盖也不塞待合并文件。"""
    specs = [
        ("home/AGENTS.md",                    home_docs_dir() / "AGENTS.md",                    _ROOT_AGENTS,                None, False),
        ("home/CLAUDE.md",                    home_docs_dir() / "CLAUDE.md",                    _ROOT_CLAUDE,                None, False),
        ("output/README.md",                  output_dir() / "README.md",                       _README_OUTPUT,              None, False),
        ("rely/README.md",                    rely_dir() / "README.md",                         _README_RELY,                None, False),
        ("rely/升级与备份/说明.md",           maintenance_dir() / "说明.md",                    _MAINTENANCE_README,         None, False),
        ("rely/记忆/项目记忆.md",             memory_file(),                                    _PROJECT_MEMORY,             None, True),
        ("rely/记忆/工具经验.md",             tools_file(),                                     _TOOLS_NOTE,                 None, True),
        ("rely/记忆/变更日志.md",             changelog_file(),                                 _CHANGELOG,                  None, True),
        ("rely/记忆/写作与体例偏好.md",       memory_dir() / "写作与体例偏好.md",               _WT.USER_PREFS_SEED,         None, True),
        ("rely/交付模板/交付说明书模板.md",   templates_dir() / "交付说明书模板.md",            _DELIVERY_TEMPLATE,          None, False),
        ("rely/交付模板/N维度检索汇总模板.md", templates_dir() / "N维度检索汇总模板.md",        _WT.N_DIM_RETRIEVAL_TEMPLATE, None, False),
        ("rely/参考格式/说明.md",             formats_dir() / "说明.md",                        _FORMATS_README,             None, False),
        ("rely/参考格式/zotero-create-items-template.js",
                                              formats_dir() / "zotero-create-items-template.js", _WT.ZOTERO_JS_TEMPLATE,     None, False),
        ("rely/定时任务/说明.md",             tasks_dir() / "说明.md",                          _TASKS_README,               None, False),
        ("rely/技能/说明.md",                 skills_dir() / "说明.md",                         _SKILLS_README,              None, False),
        # 11 条核心内置工作流（字面量写法与 check_guides.py 正则对齐）
        ("rely/技能/论文初稿（少年司法版）.md", skills_dir() / "论文初稿（少年司法版）.md", _WF_JJ_DRAFT,       None, False),
        (_JJ_DRAFT_COMPANION_KEY,               handbooks_dir() / "论文初稿（少年司法版）—三大刊结构.md",
                                                _JJ_DRAFT_STRUCTURE_REF,                                        None, False),
        ("rely/技能/综述（少年司法版）.md",     skills_dir() / "综述（少年司法版）.md",     _WF_JJ_REVIEW,      None, False),
        ("rely/技能/论文初稿（通用暂用版）.md", skills_dir() / "论文初稿（通用暂用版）.md", _WF_GENERAL_DRAFT,  None, False),
        ("rely/技能/综述.md",                   skills_dir() / "综述.md",                   _WF_REVIEW,         None, False),
        ("rely/技能/维护综述库.md",             skills_dir() / "维护综述库.md",             _WF_WIKI,           None, False),
        ("rely/技能/跨学科发散与补文献.md",     skills_dir() / "跨学科发散与补文献.md",     _WF_DIVERGENCE,     None, False),
        ("rely/技能/论文构思与大纲.md",         skills_dir() / "论文构思与大纲.md",         _WF_OUTLINE,        None, False),
        ("rely/技能/重新起草（用户大纲优先）.md", skills_dir() / "重新起草（用户大纲优先）.md", _WF_REDRAFT,    None, False),
        ("rely/技能/论文文字润色.md",           skills_dir() / "论文文字润色.md",           _WF_POLISH,         None, False),
        ("rely/技能/投稿前作者自审.md",         skills_dir() / "投稿前作者自审.md",         _WF_SELF_REVIEW,    None, False),
        ("rely/技能/论文外审返修.md",           skills_dir() / "论文外审返修.md",           _WF_REVISION,       None, False),
        # 5 条按需扩展工作流（仅用户明确点名启用，登记 normalized + exact 指纹）
        ("rely/技能/期刊审稿意见.md",           skills_dir() / "期刊审稿意见.md",           _OPT_WF_PEER_REVIEW,     None, False),
        ("rely/技能/实证统计与学术图表.md",     skills_dir() / "实证统计与学术图表.md",     _OPT_WF_EMPIRICAL_CHARTS, None, False),
        ("rely/技能/AI插Zotero引注.md",         skills_dir() / "AI插Zotero引注.md",         _OPT_WF_ZOTERO_CITE,     None, False),
        ("rely/技能/生成Zotero导入题录.md",     skills_dir() / "生成Zotero导入题录.md",     _OPT_WF_ZOTERO_IMPORT,   None, False),
        ("rely/技能/使用小猪浏览器.md",         skills_dir() / "使用小猪浏览器.md",         _OPT_WF_PIGGY_BROWSER,   None, False),
        ("rely/接入外部文献数据库（可选）.md",  rely_dir() / "接入外部文献数据库（可选）.md", _EXTERNAL_DB_NOTE,       None, False),
        ("rely/接入去AI味写作技能（可选）.md",  rely_dir() / "接入去AI味写作技能（可选）.md", _WT.HUMANIZER_ADAPT_GUIDE, None, False),
        ("rely/AI写综述遵守的规约.md",          rely_dir() / "AI写综述遵守的规约.md",       _rules_summary_text(), _MASK_WIKI_PATH, False),
        ("rely/技能/远程会话直读桥（无MCP时）.md", skills_dir() / "远程会话直读桥（无MCP时）.md",
                                                _REMOTE_BRIDGE_GUIDE,                                           None, False),
    ]
    # 5 份出厂工具经验方法论种子（seed=True：仅文件不存在时生成，绝不覆盖老用户既有子域，也不产生待合并）
    for dom_name, dom_body in _WT.TOOLDOM_SEEDS.items():
        specs.append((f"rely/记忆/工具经验/{dom_name}.md", tooldoms_dir() / f"{dom_name}.md", dom_body, None, True))
    kb = _kb_bridge_source()
    if kb:
        specs.append(("rely/工具/kb.py", tools_dir() / "kb.py", kb, None, False))
    dg = _draft_gate_source()
    if dg:
        specs.append(("rely/工具/draft_gate.py", tools_dir() / "draft_gate.py", dg, None, False))
    return specs


_UPDATE_STATE = "agent-template-updates.json"
_LEGACY_UPDATE_STATE = ".paperpiggy-template-updates.json"
_HIGHEST_APP_VERSION_KEY = "_highest_app_version"
_STALE_VERSION_WARNED = set()


def _parse_version_tuple(ver):
    parts = re.findall(r"\d+", str(ver or ""))
    return tuple(int(p) for p in parts[:4]) if parts else ()


def _state_path():
    """标准安装使用固定状态名；旧外置工作区各自隔离，测试替换 base_dir 时也不会串状态。"""
    try:
        current_base = base_dir().resolve()
        stable_base = C.DATA.parent.resolve()
    except Exception:
        current_base, stable_base = base_dir(), C.DATA.parent
    if current_base == stable_base:
        return C.STATE / _UPDATE_STATE
    token = hashlib.sha1(str(current_base).casefold().encode("utf-8")).hexdigest()[:12]
    return C.STATE / f"agent-template-updates-{token}.json"


def _load_update_state():
    try:
        d = json.loads(_state_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_update_state(d):
    """升级提醒状态属于应用元数据；放进 data/state，不再污染人类资料区。"""
    import atomic_io as AIO
    AIO.atomic_write_json(_state_path(), d, indent=2)


def _workspace_parts_for_key(key, path):
    """把模板键翻译成人类可读的原位置层级，用于待合并和历史备份。"""
    raw = str(key or "")
    if raw.startswith("rely/"):
        parts = Path(raw[5:]).parts
    elif raw.startswith("output/"):
        parts = (C.AGENT_OUTPUT_NAME, *Path(raw[7:]).parts)
    elif raw.startswith("home/"):
        parts = ("安装目录", *Path(raw[5:]).parts)
    else:
        parts = ("其他", path.name)
    return tuple(parts) or (path.name,)


def _is_in_workspace(path):
    try:
        Path(path).relative_to(base_dir())
        return True
    except ValueError:
        return False


def _workspace_parts_for_path(path, clean_name=None):
    """为旧版散落文件恢复原位置层级；只在已知 Agent 工作区内取相对路径。"""
    path = Path(path)
    roots = (
        (rely_dir(), ()),
        (output_dir(), (C.AGENT_OUTPUT_NAME,)),
        (base_dir(), ("安装目录",)),
    )
    for root, prefix in roots:
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        parts = list(prefix + rel.parts)
        if clean_name:
            parts[-1] = clean_name
        return tuple(parts)
    return (clean_name or path.name,)


def _numbered_path(base, index):
    if index == 1:
        return base
    return base.with_name(f"{base.stem}.{index}{base.suffix}")


def _pending_candidates(key, path):
    inside = _is_in_workspace(path)
    root = pending_dir() if inside else path.parent / "升级与备份" / "待合并"
    parts = list(_workspace_parts_for_key(key, path) if inside else (path.name,))
    filename = parts.pop()
    source = Path(filename)
    base = root.joinpath(*parts, source.stem + ".新版待合并" + source.suffix)
    return [_numbered_path(base, i) for i in range(1, 100)]


def _history_event_dir(category):
    """独占创建一次历史事件目录；时间可读，短随机串只用于并发消歧。"""
    root = history_dir() / category
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    for _ in range(100):
        event = root / f"{stamp}_{uuid.uuid4().hex[:8]}"
        try:
            event.mkdir()
            return event
        except FileExistsError:
            continue
    raise FileExistsError(f"无法在「{category}」中分配历史备份目录")


def _history_path(category, key, path):
    if _is_in_workspace(path):
        event = _history_event_dir(category)
        parts = _workspace_parts_for_key(key, path)
    else:
        root = path.parent / "升级与备份" / "历史备份" / category
        root.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        for _ in range(100):
            event = root / f"{stamp}_{uuid.uuid4().hex[:8]}"
            try:
                event.mkdir()
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError(f"无法在「{category}」中分配历史备份目录")
        parts = (path.name,)
    target = event.joinpath(*parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _legacy_sidecar_paths(path):
    return [path.with_name(path.stem + ".new" + path.suffix)] + [
        path.with_name(f"{path.stem}.new.{i}{path.suffix}") for i in range(2, 100)]


def _current_sidecar(key, path, current_text, mask=None):
    """找出内容等于当前出厂版的待合并文件；用户改过的旧件不会被误认。"""
    wanted = _template_hash(key, current_text, mask)
    for p in _pending_candidates(key, path):
        try:
            if p.exists() and _template_hash(key, p.read_text(encoding="utf-8"), mask) == wanted:
                return p
        except Exception:
            continue
    return None


def upgrade_status(include_ignored=False):
    """返回用户可见的出厂模板升级状态；只把可合并的指引/工作流列为待办。"""
    ensure_scaffold()
    state = _load_update_state()
    items = []
    for key, path, text, mask, seed in _template_specs():
        if seed:
            continue
        cur_h = _template_hash(key, text, mask)
        try:
            main_h = _template_hash(key, path.read_text(encoding="utf-8"), mask)
        except Exception:
            main_h = ""
        if main_h == cur_h:
            status, sidecar = "current", None
        else:
            sidecar = _current_sidecar(key, path, text, mask)
            status = "pending" if sidecar else "customized"
            if state.get(key) == cur_h:
                status = "ignored"
        if status == "current" or (status == "ignored" and not include_ignored):
            continue
        label = path.name
        if key.startswith("rely/技能/参考手册/"):
            label = "伴随手册 · " + path.stem
        elif key.startswith("rely/技能/"):
            label = "工作流 · " + path.stem
        elif key == "rely/README.md":
            label = "专属资料库说明"
        elif key == "output/README.md":
            label = "交付物说明"
        items.append({
            "kind": "agent", "key": key, "label": label, "status": status,
            "main_path": str(path), "new_path": str(sidecar or ""),
            "current_hash": cur_h, "main_hash": main_h,
        })
    return {"pending_count": sum(x["status"] == "pending" for x in items), "items": items}


class _MergeResult(dict):
    """兼容 dict（backup / diff_summary / archived_pending / kept_user_sidecars）与 Path(res) 用法。"""

    def __fspath__(self):
        return str(self.get("backup") or "")


class _DiffResult(dict):
    """兼容 dict（diff / factory_delta_diff / previous_factory_hash）与 `substr in template_diff(key)` 用法。"""

    def __contains__(self, item):
        if super().__contains__(item):
            return True
        if isinstance(item, str) and item in (self.get("diff") or ""):
            return True
        return False

    def __str__(self):
        return str(self.get("diff") or "")


def _is_known_factory_copy(key, text, mask=None, current_text=None):
    """判断一份待合并旁本是否纯属历史或当前出厂原文（用户未在其中手写笔记）。"""
    if current_text is not None and _template_hash(key, text, mask) == _template_hash(key, current_text, mask):
        return True
    if key in _WORKFLOW_FACTORY_EXACT_HASHES:
        return _exact_hash(text, mask) in _WORKFLOW_FACTORY_EXACT_HASHES.get(key, set())
    return _norm_hash(text, mask) in _FACTORY_HASHES.get(key, set())


def _archive_resolved_pending(key, path, *, current_text=None, mask=None):
    """将已结案 key 在 pending_dir() 下的纯出厂旁本原子归档到 历史备份/已处理出厂副本/；
    凡含用户手写笔记的旁本原样保留并记录到 kept_user_sidecars，绝不删除或覆盖。"""
    archived = []
    kept_user_sidecars = []
    archive_errors = []
    if current_text is None and mask is None:
        spec = next((x for x in _template_specs() if x[0] == key), None)
        if spec:
            current_text, mask = spec[2], spec[3]

    existing = [p for p in _pending_candidates(key, path) if p.is_file()]
    if not existing:
        return {"archived": archived, "kept_user_sidecars": kept_user_sidecars, "archive_errors": archive_errors}

    raw_safe = topic_filename(str(key).replace("/", "_").replace(".", "_"))
    key_hash = hashlib.sha1(str(key).encode("utf-8")).hexdigest()[:6]
    safe_key = f"{raw_safe[:42]}_{key_hash}" if len(raw_safe) > 48 else raw_safe
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    base_root = (
        history_dir() / "已处理出厂副本"
        if _is_in_workspace(path)
        else path.parent / "升级与备份" / "历史备份" / "已处理出厂副本"
    )
    event_dir = None

    for cand in existing:
        try:
            txt = cand.read_text(encoding="utf-8")
        except Exception as e:
            archive_errors.append(f"{cand}: {e}")
            continue
        if not _is_known_factory_copy(key, txt, mask=mask, current_text=current_text):
            kept_user_sidecars.append(str(cand))
            continue
        try:
            if event_dir is None:
                base_root.mkdir(parents=True, exist_ok=True)
                target_dir = base_root / f"{stamp}_{safe_key}"
                if target_dir.exists():
                    target_dir = base_root / f"{stamp}_{uuid.uuid4().hex[:6]}_{safe_key}"
                target_dir.mkdir(parents=True, exist_ok=True)
                event_dir = target_dir
            dst = event_dir / cand.name
            if dst.exists():
                dst = _numbered_path(dst, 2)
            cand.rename(dst)
            archived.append(str(dst))
        except Exception as e:
            archive_errors.append(f"{cand}: {e}")
    return {"archived": archived, "kept_user_sidecars": kept_user_sidecars, "archive_errors": archive_errors}


def _archive_already_resolved_pending():
    """启动/脚手架自愈清理：对状态表已处理或主文件已是最新版的 key，一次性归档残留的纯出厂旧旁本；
    同时将已从 _template_specs() 退休但确属已知历史出厂哈希的孤儿待合并副本移入历史归档。
    绝不动仍处待合并状态的 key 的副本，也绝不动用户改过一字的旁本。"""
    state = _load_update_state()
    total_archived = 0
    total_kept = 0
    active_pending_files = set()
    for key, path, text, mask, seed in _template_specs():
        if seed:
            continue
        cur_h = _template_hash(key, text, mask)
        try:
            main_h = _template_hash(key, path.read_text(encoding="utf-8"), mask) if path.exists() else ""
        except Exception:
            main_h = ""
        resolved = (main_h == cur_h) or (state.get(key) == cur_h)
        if not resolved:
            for cand in _pending_candidates(key, path):
                active_pending_files.add(str(cand))
            continue
        res = _archive_resolved_pending(key, path, current_text=text, mask=mask)
        total_archived += len(res["archived"])
        total_kept += len(res["kept_user_sidecars"])

    # 额外归档已退休的孤儿出厂待合并副本（只认 `.新版待合并` 命名且命中历史出厂精确指纹，
    # 绝不误动「你的旧版」保留件、仅改动空白语义的工作流文件或含手写笔记的旁本）
    pdir = pending_dir()
    if pdir.is_dir():
        active_spec_keys = {k for k, *_ in _template_specs()}
        retired_norm = set()
        for k, hs in _FACTORY_HASHES.items():
            if k not in active_spec_keys and k not in _WORKFLOW_FACTORY_EXACT_HASHES and not k.startswith("rely/技能/"):
                retired_norm.update(hs)
        retired_exact = set()
        for k, hs in _WORKFLOW_FACTORY_EXACT_HASHES.items():
            if k not in active_spec_keys:
                retired_exact.update(hs)
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        orphan_dir = None
        for p in sorted(pdir.rglob("*")):
            if not p.is_file() or str(p) in active_pending_files:
                continue
            if ".新版待合并" not in p.name:
                continue
            try:
                txt = p.read_text(encoding="utf-8")
            except Exception:
                continue
            rel_parts = p.relative_to(pdir).parts
            is_wf_or_code = (len(rel_parts) >= 1 and rel_parts[0] in ("技能", "工具")) or p.suffix.lower() in (".py", ".js")
            matched = (
                (_exact_hash(txt) in retired_exact)
                if is_wf_or_code
                else (_exact_hash(txt) in retired_exact or _norm_hash(txt) in retired_norm)
            )
            if matched:
                try:
                    if orphan_dir is None:
                        orphan_dir = history_dir() / "已处理出厂副本" / f"{stamp}_retired_orphan"
                        orphan_dir.mkdir(parents=True, exist_ok=True)
                    dst = orphan_dir / p.name
                    if dst.exists():
                        dst = _numbered_path(dst, 2)
                    p.rename(dst)
                    total_archived += 1
                except Exception:
                    pass
    return {"archived": total_archived, "kept_user_sidecars": total_kept}


def _find_previous_factory_text(key, path, prev_hash, mask=None):
    """在历史备份与已处理出厂副本中按哈希反查上次已处理的出厂原文，用于 3-way 增量 diff。"""
    if not prev_hash:
        return ""
    search_roots = []
    if _is_in_workspace(path):
        search_roots.extend([
            history_dir() / "已处理出厂副本",
            history_dir() / "自动升级",
            history_dir() / "人工采用新版",
            history_dir() / "合并前原件",
            pending_dir(),
        ])
    else:
        base_h = path.parent / "升级与备份" / "历史备份"
        search_roots.extend([
            base_h / "已处理出厂副本",
            base_h / "自动升级",
            path.parent / "升级与备份" / "待合并",
        ])
    stem = path.stem
    suffix = path.suffix
    for root in search_roots:
        if not root.is_dir():
            continue
        try:
            cands = sorted(
                (p for p in root.rglob(f"*{suffix}") if p.is_file() and stem in p.stem),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except Exception:
            continue
        for cand in cands:
            try:
                txt = cand.read_text(encoding="utf-8")
                if _template_hash(key, txt, mask) == prev_hash:
                    return txt
            except Exception:
                continue
    return ""


def template_diff(key):
    spec = next((x for x in _template_specs() if x[0] == key and not x[4]), None)
    if not spec:
        raise KeyError("不支持的模板")
    _key, path, text, mask, _seed = spec
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    main_diff = "".join(difflib.unified_diff(
        old.splitlines(True), text.splitlines(True),
        fromfile=f"你的版本/{path.name}", tofile=f"新版出厂/{path.name}", n=3)) or "（只有空白差异）"

    state = _load_update_state()
    prev_hash = str(state.get(key) or "")
    cur_h = _template_hash(key, text, mask)
    factory_delta_diff = ""
    if prev_hash and prev_hash != cur_h:
        prev_text = _find_previous_factory_text(key, path, prev_hash, mask=mask)
        if prev_text:
            factory_delta_diff = "".join(difflib.unified_diff(
                prev_text.splitlines(True), text.splitlines(True),
                fromfile=f"上次出厂版/{path.name}", tofile=f"新版出厂/{path.name}", n=3,
            )) or "（只有空白差异）"

    return _DiffResult({
        "diff": main_diff,
        "factory_delta_diff": factory_delta_diff,
        "previous_factory_hash": prev_hash,
    })


def acknowledge_update(key, current_hash):
    spec = next((x for x in _template_specs() if x[0] == key and not x[4]), None)
    if not spec or _template_hash(key, spec[2], spec[3]) != current_hash:
        raise ValueError("这条升级提醒已经过期，请刷新后再试")
    _key, path, text, mask, _seed = spec
    d = _load_update_state()
    d[key] = current_hash
    _save_update_state(d)
    arch = _archive_resolved_pending(key, path, current_text=text, mask=mask)
    return {
        "archived_pending": arch["archived"],
        "kept_user_sidecars": arch["kept_user_sidecars"],
    }


def replace_with_factory(key, current_hash):
    """采用新版前先集中保存用户备份，并安全归档已结案的纯出厂待合并副本（不删用户手写旁本）。"""
    spec = next((x for x in _template_specs() if x[0] == key and not x[4]), None)
    if not spec:
        raise KeyError("不支持的模板")
    _key, path, text, mask, _seed = spec
    if _template_hash(key, text, mask) != current_hash:
        raise ValueError("新版已变化，请刷新后再试")
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if path.exists():
        backup = _history_path("人工采用新版", key, path)
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    _atomic_write_text(path, text)
    d = _load_update_state()
    d.pop(key, None)
    _save_update_state(d)
    arch = _archive_resolved_pending(key, path, current_text=text, mask=mask)
    return _MergeResult({
        "backup": str(backup or ""),
        "archived_pending": arch["archived"],
        "kept_user_sidecars": arch["kept_user_sidecars"],
    })


def merge_template(key, current_hash, main_hash, merged_text):
    """写入 Agent 合并后的模板；写前校验主文件没被并发改动，始终留「合并前原件」备份，
    自动保持原文件尾换行，并安全归档纯出厂待合并副本（用户手写笔记旁本原样保留）。
    """
    spec = next((x for x in _template_specs() if x[0] == key and not x[4]), None)
    if not spec:
        raise KeyError("不支持的模板")
    _key, path, text, mask, _seed = spec
    if _template_hash(key, text, mask) != current_hash:
        raise ValueError("新版已变化，请刷新差异后再合并")
    if not isinstance(merged_text, str) or not merged_text.strip():
        raise ValueError("合并后的内容不能为空")
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if _template_hash(key, old, mask) != main_hash:
        raise ValueError("你的文件在读取差异后又发生了变化，请重新读取再合并")
    if old.endswith("\n") and not merged_text.endswith("\n"):
        merged_text = merged_text + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = _history_path("合并前原件", key, path)
    backup.write_text(old, encoding="utf-8", newline="\n")
    _atomic_write_text(path, merged_text)
    d = _load_update_state()
    d[key] = current_hash
    _save_update_state(d)
    arch = _archive_resolved_pending(key, path, current_text=text, mask=mask)
    diff_lines = list(difflib.unified_diff(
        old.splitlines(True), merged_text.splitlines(True),
        fromfile=f"合并前/{path.name}", tofile=f"合并后/{path.name}", n=2,
    ))
    diff_summary = "".join(diff_lines) if diff_lines else "（无正文差异）"
    if len(diff_summary) > 12000:
        diff_summary = diff_summary[:12000] + "\n…（差异较长，已截断显示前 12000 字）"
    return _MergeResult({
        "backup": str(backup),
        "diff_summary": diff_summary,
        "archived_pending": arch["archived"],
        "kept_user_sidecars": arch["kept_user_sidecars"],
    })


def _write_text_exclusively(path, text):
    """仅在目标仍不存在时创建文本文件；并发创建的用户文件必须获胜。"""
    try:
        with path.open("x", encoding="utf-8") as f:
            f.write(text)
        return True
    except FileExistsError:
        return False


def _automatic_upgrade_backup_path(key, path):
    """为自动模板升级分配集中、唯一且与主资料区隔离的恢复路径。"""
    return _history_path("自动升级", key, path)


def _restore_upgrade_backup_if_missing(path, backup):
    """升级中断时恢复主路径；并发出现的文件获胜，恢复动作绝不覆盖它。"""
    if path.exists():
        return True
    try:
        # 同目录硬链接是原子的：目标已被并发创建时只会报 EEXIST，不会覆盖。
        os.link(backup, path)
        return True
    except FileExistsError:
        return True
    except OSError:
        pass
    if os.name == "nt":
        try:
            # Windows 的 os.rename 不覆盖既有目标；适用于不支持硬链接的 FAT/exFAT。
            os.rename(backup, path)
            return True
        except FileExistsError:
            return True
        except OSError:
            pass
    try:
        # 非 Windows 或原子回移不可用时，最后退回“读取备份 + 独占创建”。
        return _write_text_exclusively(
            path, backup.read_text(encoding="utf-8")) or path.exists()
    except Exception:
        return path.exists()


def _capture_workflow_for_migration(path, category="工作流迁移"):
    """把待迁移路径原子移进集中恢复目录，且永不复用一个既有目标。

    不能继续使用 ``exists() -> rename()`` 选择可读保留名：POSIX 的 rename 会覆盖并发创建的
    同名目标。这里先独占创建一个集中恢复目录，再把源文件移入其中。恢复目录不会被工作流的
    顶层 ``*.md`` 列表读到，也会永久保留，以承接编辑器在改名后才落下的迟到保存。
    """
    recovery_dir = _history_event_dir(category)
    captured = recovery_dir.joinpath(*_workspace_parts_for_path(path))
    captured.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.rename(captured)
    except Exception:
        try:
            parent = captured.parent
            while True:
                parent.rmdir()
                if parent == recovery_dir:
                    break
                parent = parent.parent
        except Exception:
            pass
        raise
    return captured


def _restore_migration_capture_if_missing(original, captured):
    """迁移失败时恢复原路径；并发出现的原路径获胜，恢复绝不覆盖它。"""
    if original.exists():
        return True
    try:
        # 同目录硬链接既能独占创建，也能让后续经旧句柄写入 captured 的内容同步到恢复路径。
        os.link(captured, original)
        return True
    except FileExistsError:
        return True
    except OSError:
        pass
    try:
        return _write_text_exclusively(
            original, captured.read_text(encoding="utf-8")) or original.exists()
    except Exception:
        return original.exists()


def _preserve_migration_capture(original, captured, candidate_for_index):
    """把已捕获工作流显式保留到首个空闲名字；任何并发目标都不得被覆盖。

    优先使用硬链接，因而编辑器若仍握着改名前的文件句柄，其迟到保存会同时出现在显式保留件；
    不支持硬链接的文件系统则用 ``open('x')`` 独占复制。无论哪条路径，私有恢复件都不删除。
    返回显式保留路径；失败时尽力恢复原路径并返回 ``None``。
    """
    for index in range(1, 100):
        keep = candidate_for_index(index)
        try:
            keep.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            _restore_migration_capture_if_missing(original, captured)
            return None
        try:
            os.link(captured, keep)
            return keep
        except FileExistsError:
            continue
        except OSError:
            pass
        try:
            text = captured.read_text(encoding="utf-8")
            if _write_text_exclusively(keep, text):
                return keep
        except FileExistsError:
            continue
        except Exception:
            _restore_migration_capture_if_missing(original, captured)
            return None
    _restore_migration_capture_if_missing(original, captured)
    return None


def _fork_current_template(key, path, current_text, hash_fn, cur_h):
    """把当前出厂版写入集中待合并区；任何已存在文件都只读、绝不原地更新。"""
    for newp in _pending_candidates(key, path):
        try:
            existing = newp.read_text(encoding="utf-8")
        except FileNotFoundError:
            newp.parent.mkdir(parents=True, exist_ok=True)
            if not _write_text_exclusively(newp, current_text):
                continue
            print(f"[agent_ws] 「{path.name}」你改过，已原样保留；新版出厂模板集中放在「{newp}」，"
                  "可在 Agent 页对照合并", file=sys.stderr, flush=True)
            return "forked"
        except Exception:
            continue
        if hash_fn(existing) == cur_h:
            return "kept"                                  # 当前版旁本已经存在
        # 即使它仍是某个历史出厂旁本，也可能在本次读取后被用户保存；绝不原地更新。
    return "kept"                                          # 攒满旁本时不再刷文件


def _ensure_template(path, current_text, factory_hashes, mask=None, seed=False, key=None, resolved_hash=None):
    """出厂模板的幂等落盘 + 升级。返回 created|current|upgraded|kept|forked|error（仅供测试/日志，调用方可忽略）。

    绝不丢用户内容：
    - 历史出厂主文件先原子移到「升级与备份/历史备份/自动升级」，再独占创建新版；校验后并发保存的
      内容会留在主文件或该备份中，不再对已存在路径直接 write_text。
    - 任何已存在的待合并文件都只读；需要新版时递增创建，绝不原地更新。
    - 当前出厂版若已由用户合并或忽略结案（resolved_hash == cur_h），直接返回 kept，绝不反复重抄待合并副本。
    （历史 bug：主文件和旁本都曾在“读取校验通过”后直接写回；检查与写入之间仍可能撞上用户保存。）"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if _write_text_exclusively(path, current_text):
            return "created"
        old = path.read_text(encoding="utf-8")
        hash_fn = (lambda value: _template_hash(key, value, mask)) if key else (
            lambda value: _norm_hash(value, mask))
        cur_h, old_h = hash_fn(current_text), hash_fn(old)
        if old_h == cur_h:
            return "current"                                   # 已是最新：一个字节都别写
        already_resolved = bool(resolved_hash and resolved_hash == cur_h)
        if old_h in factory_hashes:
            # 不能在“读出厂版 → 直接写新版”之间留下竞态窗口。先把现有名字原子让给
            # 一个不会进入工作流列表的恢复备份，再用独占创建写新版；备份不自动删除，
            # 因为某些编辑器可能仍握着旧文件句柄，并在改名后才把用户内容写进去。
            backup = _automatic_upgrade_backup_path(key, path)
            try:
                path.rename(backup)
            except (FileNotFoundError, FileExistsError, PermissionError, OSError):
                # 路径可能已被用户/另一进程改写、移走或锁住。此时不碰主文件，只另存新版。
                try:
                    if hash_fn(path.read_text(encoding="utf-8")) == cur_h:
                        return "current"
                except Exception:
                    if _write_text_exclusively(path, current_text):
                        return "upgraded"
                if seed or already_resolved:
                    return "kept"
                return _fork_current_template(key, path, current_text, hash_fn, cur_h)

            try:
                moved = backup.read_text(encoding="utf-8")
                moved_h = hash_fn(moved)
                if moved_h != old_h:
                    # 用户恰好在初次校验后、改名完成前保存：把其内容优先恢复为主文件。
                    restored = _write_text_exclusively(path, moved)
                    if not restored:
                        # 另一升级进程可能已放入当前出厂版；若仍能原子移走，就给用户内容让位。
                        try:
                            live_h = hash_fn(path.read_text(encoding="utf-8"))
                        except Exception:
                            live_h = None
                        if live_h == cur_h:
                            live_backup = _automatic_upgrade_backup_path(key, path)
                            try:
                                path.rename(live_backup)
                            except (FileNotFoundError, FileExistsError, PermissionError, OSError):
                                pass
                            else:
                                _write_text_exclusively(path, moved)
                    if seed or already_resolved:
                        return "kept"
                    return _fork_current_template(key, path, current_text, hash_fn, cur_h)

                if _write_text_exclusively(path, current_text):
                    return "upgraded"
                # 并发创建者获胜：若它已放入当前版，升级已完成；否则保留它并另存新版。
                try:
                    if hash_fn(path.read_text(encoding="utf-8")) == cur_h:
                        return "upgraded"
                except Exception:
                    pass
                if seed or already_resolved:
                    return "kept"
                return _fork_current_template(key, path, current_text, hash_fn, cur_h)
            except Exception:
                # 改名已经成功，后续读取/创建失败时必须先恢复主路径；备份仍保留供人工恢复。
                _restore_upgrade_backup_if_missing(path, backup)
                return "error"
        if seed or already_resolved:
            return "kept"                                      # 用户数据种子或已结案当前出厂版：安静走开

        # 用户改过主文件 → 保留主文件，新版出厂模板集中放进待合并区。
        # 待合并文件也可能被用户直接编辑；无论它像不像历史出厂版，都不再原地更新。
        return _fork_current_template(key, path, current_text, hash_fn, cur_h)
    except Exception:
        return "error"                                         # 落模板绝不阻断主流程


def _migrate_legacy_update_state():
    """把资料库根的内部 JSON 移到 data/state；已有新状态时合并且保留旧件。"""
    legacy = rely_dir() / _LEGACY_UPDATE_STATE
    if not legacy.is_file():
        return "absent"
    target = _state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        try:
            legacy.rename(target)
            return "moved"
        except OSError:
            # 旧外置工作区可能与 data/state 分处两个盘符，跨盘 rename 不可用。
            try:
                text = legacy.read_text(encoding="utf-8")
                if not _write_text_exclusively(target, text):
                    return "error"
                _capture_workflow_for_migration(legacy, "旧版整理")
                return "copied"
            except Exception:
                return "error"
    try:
        old = json.loads(legacy.read_text(encoding="utf-8"))
        current = json.loads(target.read_text(encoding="utf-8"))
        merged = old if isinstance(old, dict) else {}
        if isinstance(current, dict):
            merged.update(current)
        _save_update_state(merged)
        archive = _history_event_dir("旧版整理") / _LEGACY_UPDATE_STATE
        legacy.rename(archive)
        return "merged"
    except Exception:
        return "error"


def _migrate_legacy_sidecars():
    """把散落在主文件旁的 .new 旁本安全移入集中待合并区。"""
    moved = 0
    for key, path, _text, _mask, seed in _template_specs():
        if seed:
            continue
        for legacy in _legacy_sidecar_paths(path):
            if not legacy.is_file():
                continue
            captured = None
            try:
                captured = _capture_workflow_for_migration(legacy, "旧版整理")
                kept = _preserve_migration_capture(
                    legacy, captured,
                    lambda i, candidates=_pending_candidates(key, path): candidates[i - 1],
                )
                if kept is not None:
                    moved += 1
            except Exception:
                if captured is not None:
                    _restore_migration_capture_if_missing(legacy, captured)
    return moved


def _clean_legacy_backup_name(path):
    suffix = path.suffix
    stem = path.name[:-len(suffix)] if suffix else path.name
    clean = stem.split(".user-backup-", 1)[0]
    return clean + suffix


def _migrate_legacy_backup_files():
    """把旧版散落的 user-backup 文件原子移入按原因分类的历史备份。"""
    found = []
    for _key, path, _text, _mask, _seed in _template_specs():
        try:
            found.extend(
                p for p in path.parent.glob(f"{path.stem}.user-backup-*{path.suffix}")
                if p.is_file())
        except Exception:
            continue
    moved = 0
    for source in dict.fromkeys(found):
        category = "自动升级" if ".user-backup-auto-upgrade-" in source.name else "人工采用新版"
        try:
            target = _history_event_dir(category).joinpath(
                *_workspace_parts_for_path(source, _clean_legacy_backup_name(source)))
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            moved += 1
        except Exception:
            continue
    return moved


def _migrate_legacy_recovery_dirs():
    """把技能目录里的隐藏迁移恢复目录整体移入集中历史区。"""
    moved = 0
    try:
        sources = list(skills_dir().glob(".agent-ws-migration-backup-*"))
    except Exception:
        sources = []
    for source in sources:
        if not source.is_dir():
            continue
        try:
            target = _history_event_dir("工作流迁移") / "旧版恢复目录"
            source.rename(target)
            moved += 1
        except Exception:
            continue
    return moved


def _migrate_legacy_preserved_workflows():
    """旧版已生成的“请并入”文件属于待办，不再伪装成当前工作流。"""
    patterns = (
        "工作流(*请并入对应新文件)*.md",
        "写论文与综述(*请并入综述或通用初稿)*.md",
    )
    moved = 0
    for pattern in patterns:
        for source in list(skills_dir().glob(pattern)):
            captured = None
            try:
                captured = _capture_workflow_for_migration(source, "旧版整理")
                base = pending_dir() / "技能" / source.name
                kept = _preserve_migration_capture(
                    source, captured, lambda i, base=base: _numbered_path(base, i))
                if kept is not None:
                    moved += 1
            except Exception:
                if captured is not None:
                    _restore_migration_capture_if_missing(source, captured)
    return moved


def _migrate_legacy_maintenance_layout():
    """一次性清理旧版技术文件；逐项失败不阻断主流程，也绝不删除唯一副本。"""
    return {
        "state": _migrate_legacy_update_state(),
        "sidecars": _migrate_legacy_sidecars(),
        "backups": _migrate_legacy_backup_files(),
        "recovery_dirs": _migrate_legacy_recovery_dirs(),
        "preserved_workflows": _migrate_legacy_preserved_workflows(),
    }


# 更早的 技能/工作流.md 只有 normalized 指纹，没有可复算的精确历史正文。
# 因而这里只用于给保留件命名，绝不再据此删除：无法证明空白也一字未改，就选择多留一份。
_LEGACY_WF_HASHES = {
    "58418033f3f47a30830ed73c3c96ac9768b34ada",   # v1（无「可自定义」头）
    "1e99b26c49277780ecd8f6aa4b6584a49abdc027",   # v2（有「可自定义」头）
}


def _migrate_legacy_workflow():
    """旧版把「写论文」和「维护 wiki」两条流程塞在一个 技能/工作流.md 里。现拆成一文件一工作流。
       因缺少保留空白的历史指纹，任何旧文件都改名保留，请用户按需并入；永不静默删除。"""
    captured = None
    try:
        old = skills_dir() / "工作流.md"
        if not old.exists():
            return "absent"
        # 先把源路径原子移入私有恢复目录。之后无论显式保留件创建成功与否，均不再 unlink 源路径；
        # 编辑器迟到保存会落在恢复件，原路径被并发重建时也由用户文件获胜。
        captured = _capture_workflow_for_migration(old)
        txt = captured.read_text(encoding="utf-8")
        label = "旧出厂参考" if _norm_hash(txt) in _LEGACY_WF_HASHES else "你改过的"
        keep = _preserve_migration_capture(
            old,
            captured,
            lambda i: _numbered_path(
                pending_dir() / "技能" / f"工作流（{label}，待并入对应新文件）.md", i),
        )
        if keep is None:
            return "error"
        print(f"[agent_ws] 旧 技能/工作流.md 已原样放入待合并区「{keep}」，"
              f"迁移恢复件在「{captured}」；请按需并入对应新工作流",
              file=sys.stderr, flush=True)
        return "preserved"
    except Exception:
        if captured is not None:
            _restore_migration_capture_if_missing(old, captured)
        return "error"


_LEGACY_COMBINED_PAPER_HASHES = set(
    _FACTORY_HASHES["rely/技能/写论文与综述.md"]
)

# 从 git 历史中逐版提取旧 _WF_PAPER 正文后计算；保留缩进、行尾空格和空行，仅统一换行符。
_LEGACY_COMBINED_PAPER_EXACT_HASHES = {
    "a66372e9ea318878438511bc1fbb29fcc0a72e84",
    "b008ca6fb7111fa5a0c6514e6c9d1c95cb77f854",
    "35aceb8efff9e97a6b5d4521e7b20b8dfe083823",
    "0de9a729de4e7948f1a6222ba1b13df43fd7266f",
    "8c36ea9487624a315e6e1c136a623167aa75c798",
    "035e79339e240262cd01522585f5613d1ad7a6e6",
    "6d65e7cd0a6ae8d6d118727ebc04e12e033007ec",
    "1fde4ecc14ece667a55c7b7b07b96407ddb2e8d7",
}


def _migrate_combined_paper_workflow():
    """把旧「写论文与综述.md」安全迁入新的通用「综述.md」。

    历史出厂原样（必须命中保留空白的 exact 指纹）：
    - 目标不存在时独占写入新的通用综述，再移除旧入口；私有恢复件继续保留。
    - 目标已经存在时只移除旧入口，既有目标和私有恢复件均不覆盖。

    用户改过：
    - 无论目标是否存在，都独占生成明确的保留件并留下私有恢复件；绝不覆盖、删除或误判。
    """
    def preserve(original, captured):
        keep = _preserve_migration_capture(
            original,
            captured,
            lambda i: _numbered_path(
                pending_dir() / "技能" / "写论文与综述（你的旧版，待并入综述或通用初稿）.md", i),
        )
        if keep is None:
            return "error"
        print(f"[agent_ws] 你改过的「写论文与综述.md」已原样放入待合并区「{keep}」；"
              f"迁移恢复件在「{captured}」",
              file=sys.stderr, flush=True)
        return "custom_preserved"

    captured = None
    try:
        old = skills_dir() / "写论文与综述.md"
        if not old.exists():
            return "absent"
        target = skills_dir() / "综述.md"
        old_text = old.read_text(encoding="utf-8")
        old_exact = _exact_hash(old_text)
        # 捕获先于任何删除式操作。即使编辑器在上面的校验刚结束后才保存，内容也会被原子移入
        # 私有恢复件；该恢复件永不删除，且不会出现在顶层工作流列表。
        captured = _capture_workflow_for_migration(old)
        try:
            captured_exact = _exact_hash(captured.read_text(encoding="utf-8"))
        except Exception:
            _restore_migration_capture_if_missing(old, captured)
            return "error"
        if old_exact in _LEGACY_COMBINED_PAPER_EXACT_HASHES:
            if captured_exact != old_exact:
                return preserve(old, captured)
            if target.exists() and not target.is_file():
                return preserve(old, captured)
            if target.exists():
                print(f"[agent_ws] 已将旧出厂「写论文与综述.md」移出顶层；现使用「综述.md」。"
                      f"恢复件保留在「{captured}」",
                      file=sys.stderr, flush=True)
                return "factory_removed"
            if not _write_text_exclusively(target, _WF_REVIEW):
                if not target.is_file():
                    return preserve(old, captured)
                print(f"[agent_ws] 迁移期间已出现「综述.md」；已保留该文件。"
                      f"旧工作流恢复件保留在「{captured}」",
                      file=sys.stderr, flush=True)
                return "factory_removed"
            print(f"[agent_ws] 旧出厂「写论文与综述.md」已安全迁入「综述.md」；"
                  f"恢复件保留在「{captured}」",
                  file=sys.stderr, flush=True)
            return "factory_renamed"

        return preserve(old, captured)
    except Exception:
        if captured is not None:
            _restore_migration_capture_if_missing(old, captured)
        return "error"


def _is_obsolete_jj_draft_handbook_copy(name):
    """只匹配应用曾管理过的手册主件、旧旁本、待合并件和历史备份。"""
    p = Path(name)
    if p.suffix.lower() != ".md":
        return False
    stem = p.stem
    base = Path(_OBSOLETE_JJ_DRAFT_HANDBOOK_FILENAME).stem
    if stem == base or stem.startswith(base + ".user-backup-"):
        return True
    for suffix in (".new", ".新版待合并"):
        if stem == base + suffix:
            return True
        prefix = base + suffix + "."
        if stem.startswith(prefix) and stem[len(prefix):].isdigit():
            return True
    return False


def _remove_obsolete_jj_draft_handbook():
    """一次性删除停用手册的全部应用管理副本，包括用户修改件。

    这是用户明确选择的破坏性迁移。清理范围严格限制在 ``0_Agent资料库``；成功后写入状态，
    避免用户日后主动新建同名文件时仍被每次启动反复删除。任一删除失败都不写完成标记，下次重试。
    """
    state = _load_update_state()
    if state.get(_OBSOLETE_JJ_DRAFT_HANDBOOK_STATE):
        return {"status": "already_done", "removed": 0, "failed": []}

    root = rely_dir()
    removed, failed = [], []
    try:
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            safe_dirs = []
            for dirname in dirnames:
                candidate = Path(dirpath) / dirname
                is_junction = getattr(candidate, "is_junction", lambda: False)()
                if not candidate.is_symlink() and not is_junction:
                    safe_dirs.append(dirname)
            dirnames[:] = safe_dirs
            for filename in filenames:
                if not _is_obsolete_jj_draft_handbook_copy(filename):
                    continue
                target = Path(dirpath) / filename
                try:
                    target.unlink()
                    removed.append(str(target.relative_to(root)))
                except Exception:
                    failed.append(str(target.relative_to(root)))
    except Exception:
        failed.append("<扫描失败>")

    if not failed:
        state[_OBSOLETE_JJ_DRAFT_HANDBOOK_STATE] = {
            "completed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "removed": len(removed),
        }
        try:
            _save_update_state(state)
        except Exception:
            failed.append("<状态写入失败>")

    status = "partial" if removed and failed else ("removed" if removed else ("failed" if failed else "absent"))
    if removed:
        print(f"[agent_ws] 已按用户选择删除停用的成文技艺手册及其副本：{len(removed)} 份",
              file=sys.stderr, flush=True)
    return {"status": status, "removed": len(removed), "failed": failed}


# 归类规则（11 个通用学术子域）：(子域名, 何时该读, 关键词)。命中数最高者胜，全零落「未归类」。
_TOOLDOM_RULES = (
    ("DOCX与PDF交付", "生成 DOCX/PDF 成稿、跑 LibreOffice 转换、转图目视验收、管理封面与目录时读",
     ("soffice", "libreoffice", "--convert-to", "转 pdf", "导出 pdf", "pandoc", "python-docx",
      "docx", "pdftoppm", "poppler", "dpi", "封面", "目录更新", "范本", "zipfile")),
    ("DOCX版式修改与脚注手术", "修改既有 Word 论文版式、保护 Zotero 活动域、处理中文 Word 英文投稿坑、双盲匿名清理或安全读取/编辑修订痕迹时读",
     ("styles.xml", "footnotes.xml", "document.xml", "fldchar", "instrtext", "zotero_pref",
      "活动域", "注码", "rstyle", "vertalign", "docgrid", "首行缩进", "弯引号", "匿名深清",
      "双盲", "脚注手术", "版式修改", "word/")),
    ("修订痕迹与批注", "读取带修订痕迹稿件、用 XML 写入修订与批注、或验收修订重建保真度时读",
     ("w:ins", "w:del", "deltext", "修订痕迹", "批注", "comments.xml", "commentsextended",
      "track changes", "审阅模式", "接受修订", "wdexportdocumentwithmarkup")),
    ("页码与引注核验", "写引注、换算印刷页码、调试 CSL 样式、回原文溯源或核验可疑页码时读",
     ("印刷页", "页码", "换算", "official_pages", "locate_quote", "页脚", "页眉", "抽印本",
      "csl", "citeproc", "转引", "同前注", "引注", "题录格式", "文章编号", "ocr")),
    ("法条与法源核对", "核对法条条号、确认现行有效版本与施行时点、上中外官方法源站点抓取逐字原文时读",
     ("刑事诉讼法", "条号", "第二百", "少年法", "e-gov", "法令", "flk.npc", "法规", "法条",
      "處理法", "现行法", "修正", "施行", "law.moj", "legislation.gov")),
    ("外部检索与站点", "配检索词、跑 WebFetch、上外部数据库或中文站点检索查重时读",
     ("webfetch", "检索词", "search_localkb", "站点", "url", "openalex", "知网", "cnki",
      "http", "api", "查重", "召回", "检索式", "crossref")),
    ("域外文献取数", "检索或获取英美德日欧及国际组织判例、法规、外文数据库全文与星页码时读",
     ("westlaw", "lexis", "heinonline", "beck-online", "juris", "j-stage", "cinii", "eur-lex",
      "ohchr", "unodc", "cornell lii", "harvard cap", "gesetze", "域外", "外文全文", "星页码")),
    ("审稿与投稿", "撰写期刊审稿意见、处理外审返修、准备答复信、调整目标期刊风格与投稿检查时读",
     ("审稿", "外审", "投稿", "返修", "退修", "编辑部", "审稿意见", "答复信", "response letter",
      "匿名稿", "双盲审稿", "期刊风格")),
    ("实证数据与文书提取", "做统计口径评估、结构变迁趋势检验、裁判文书批量编码或实证数据核对时读",
     ("裁判文书", "批量编码", "统计口径", "kappa", "openpyxl", "excel", "增量分解", "趋势检验",
      "占比", "分母", "主文", "量刑情节", "回归", "三线表")),
    ("子代理与任务调度", "派子代理、拆批量精读/核验/校核任务、排查批量任务失联或做多轮改稿复核时读",
     ("子代理", "派单", "失联", "任务书", "jsonl", "分段落盘", "接棒", "独立校核", "并发", "多轮复核")),
    ("知识库工具与题录", "用 PaperPiggy 自身的工具、修 Zotero 题录、判断库内条目可信度时读",
     ("read_source", "zotero", "题录", "journal_tier", "深索", "入库", "localkb", "wiki",
      "综合页", "sac", "条目题名", "bm25", "lancedb")),
)

_TOOLDOM_ENTRY_RE = re.compile(r"^\s*(?:<!--\s*\d{4}-\d{2}-\d{2}\b|##\s+\S)")


def _split_tools_entries(text):
    """把旧的单文件工具经验切成条目：以「<!-- 日期 … -->」或二级标题为界。
    首个边界之前的内容是文件头（出厂说明），不进条目。"""
    entries, cur = [], None
    for ln in str(text or "").splitlines():
        if _TOOLDOM_ENTRY_RE.match(ln):
            if cur is not None:
                entries.append("\n".join(cur).strip())
            cur = [ln]
        elif cur is not None:
            cur.append(ln)
    if cur is not None:
        entries.append("\n".join(cur).strip())
    return [e for e in entries if e]


def _classify_tools_entry(text):
    """条目 → 子域名。命中数最高者胜；全零落「未归类」。"""
    low = str(text or "").casefold()
    best, best_n = MEMORY_TOOLDOM_FALLBACK, 0
    for name, _when, kws in _TOOLDOM_RULES:
        n = sum(low.count(k) for k in kws)
        if n > best_n:
            best, best_n = name, n
    return best


def _tooldom_when(name):
    for n, when, _kws in _TOOLDOM_RULES:
        if n == name:
            return when
    return "尚未归类的零散经验，维护时应分流到合适子域"


def _is_factory_tooldom_seed(path):
    """判断 工具经验/<name>.md 是否仍为未改动的出厂方法论种子（不含用户/迁移条目）。"""
    seed_body = _WT.TOOLDOM_SEEDS.get(path.stem)
    if not seed_body:
        return False
    key = f"rely/记忆/工具经验/{path.stem}.md"
    txt = _read(path)
    h = _norm_hash(txt)
    return h == _norm_hash(seed_body) or h in _FACTORY_HASHES.get(key, set())


def _migrate_tools_memory_to_domains():
    """把单文件《工具经验.md》拆成 `工具经验/<子域>.md`，原文一字不改地搬。

    只在「旧文件有实质内容 且 子域目录还没有任何非种子 .md」时跑一次；迁移后原文件被换成指路页，
    实质内容判定即为否，天然幂等。原件另存进 升级与备份/记忆迁移备份/，不删。
    任一子域写失败就把本次已写的回滚、原文件原样留着——宁可不迁移，也不能拆一半。
    """
    try:
        src = tools_file()
        dst = tooldoms_dir()
        if dst.exists() and any(not _is_factory_tooldom_seed(p) for p in dst.glob("*.md")):
            return {"status": "already_done", "moved": 0}
        raw = _read(src)
        entries = _split_tools_entries(raw)
        if not entries:
            return {"status": "nothing_to_move", "moved": 0}
        buckets = {}
        for e in entries:
            buckets.setdefault(_classify_tools_entry(e), []).append(e)
        written = []
        prior_seeds = {}
        try:
            dst.mkdir(parents=True, exist_ok=True)
            for name, items in sorted(buckets.items()):
                f = dst / (topic_filename(name) + ".md")
                if f.exists() and _is_factory_tooldom_seed(f):
                    old_seed = _read(f)
                    prior_seeds[f] = old_seed
                    body = old_seed.rstrip() + "\n\n" + "\n\n".join(items) + "\n"
                else:
                    body = tooldom_seed(name, _tooldom_when(name)) + "\n" + "\n\n".join(items) + "\n"
                _atomic_write_text(f, body)
                written.append(f)
        except Exception as e:
            for f in written:
                try:
                    if f in prior_seeds:
                        _atomic_write_text(f, prior_seeds[f])
                    else:
                        f.unlink()
                except Exception:
                    pass
            return {"status": "failed", "moved": 0, "error": str(e)}
        try:
            backup = maintenance_dir() / "记忆迁移备份" / (
                time.strftime("%Y%m%d-%H%M%S") + "_工具经验分区前")
            backup.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(backup / MEMORY_TOOLS_NAME, raw)
        except Exception:
            pass
        try:
            _atomic_write_text(src, _TOOLS_NOTE)
        except Exception:
            pass
        return {"status": "migrated", "moved": len(entries),
                "domains": {k: len(v) for k, v in sorted(buckets.items())}}
    except Exception as e:
        return {"status": "failed", "moved": 0, "error": str(e)}


def _seed_blank_docx_templates():
    """将 src/templates/blank_*.docx 官方脱敏空白范本铺入 参考格式/官方空白范本（仅不存在时复制，绝不覆盖用户改过的副本）。"""
    src_dir = Path(__file__).resolve().parent / "templates"
    if not src_dir.is_dir():
        return {"copied": 0, "skipped": 0}
    dst_dir = formats_dir() / "官方空白范本"
    copied, skipped = 0, 0
    try:
        sources = sorted(src_dir.glob("blank_*.docx"))
        if not sources:
            return {"copied": 0, "skipped": 0}
        dst_dir.mkdir(parents=True, exist_ok=True)
        for sp in sources:
            if not sp.is_file():
                continue
            dp = dst_dir / sp.name
            if dp.exists():
                skipped += 1
                continue
            try:
                data = sp.read_bytes()
                with dp.open("xb") as f:
                    f.write(data)
                copied += 1
            except FileExistsError:
                skipped += 1
            except Exception:
                continue
    except Exception:
        pass
    return {"copied": copied, "skipped": skipped}


def _remove_obsolete_catalog_check_task():
    """删除曾误放进用户资料库的开发维护任务。

    该任务从未接入调度器，也不属于用户产品。用户已明确要求删除全部副本，因此不再按模板
    hash 区分是否编辑；删除范围固定为这一个精确命名的任务目录，不触碰其他定时任务。
    """
    try:
        obsolete = tasks_dir() / "文献目录半年检查"
        if obsolete.is_dir():
            shutil.rmtree(obsolete)
            print("[agent_ws] 已移除不应面向用户的「文献目录半年检查」开发任务", file=sys.stderr, flush=True)
        elif obsolete.exists():
            obsolete.unlink()
    except Exception:
        pass


def ensure_scaffold():
    """幂等创建两个文件夹的骨架 + README + 记忆/模板/工作流。可反复调用（server/mcp 每次启动、多处端点都调）；
       异常吞掉不阻断主流程。出厂模板走 _ensure_template：没改过的**跟着版本升级**、改过的原样保留（见上面注释）。
       若工作区已由更高版本同步过，低版本残余进程（如未重启的旧 MCP 客户端）直接跳过模板写入，防止倒灌旧版待合并副本。
       返回 {名单键: 动作} 供测试/排查；正常调用方忽略即可。"""
    acts = {}
    try:
        pre_state = _load_update_state()
        cur_ver = str(getattr(C, "APP_VERSION", "") or "").strip()
        rec_ver = str(pre_state.get(_HIGHEST_APP_VERSION_KEY) or "").strip()
        cur_vt = _parse_version_tuple(cur_ver)
        rec_vt = _parse_version_tuple(rec_ver)
        if cur_vt and rec_vt and cur_vt < rec_vt:
            warn_key = (str(_state_path()), cur_ver, rec_ver)
            if warn_key not in _STALE_VERSION_WARNED:
                _STALE_VERSION_WARNED.add(warn_key)
                print(
                    f"[agent_ws] 当前进程版本 v{cur_ver} 低于工作区已同步版本 v{rec_ver}，"
                    "跳过模板同步以防倒灌旧版待合并副本（请重启旧客户端）",
                    file=sys.stderr, flush=True,
                )
            return {"_skipped_stale_version": f"{cur_ver} < {rec_ver}"}

        for d in (output_dir(), output_dir() / "定时任务", rely_dir(),
                  memory_dir(), topics_dir(), tooldoms_dir(),
                  skills_dir(), handbooks_dir(), formats_dir(), templates_dir(), tasks_dir(),
                  tools_dir(),
                  maintenance_dir(), pending_dir(), history_dir()):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
        # 顺序要紧：先把旧版散落的状态、旁本和恢复件集中收纳，再迁移旧工作流与工具经验，最后铺新模板与空白范本并自愈归档已结案旁本。
        acts["migration/升级与备份布局"] = _migrate_legacy_maintenance_layout()
        _migrate_legacy_workflow()
        acts["migration/写论文与综述.md"] = _migrate_combined_paper_workflow()
        acts["migration/移除停用成文技艺手册"] = _remove_obsolete_jj_draft_handbook()
        acts["migration/工具经验分区"] = _migrate_tools_memory_to_domains()
        _remove_obsolete_catalog_check_task()
        update_state = _load_update_state()
        for key, path, text, mask, seed in _template_specs():
            acts[key] = _ensure_template(
                path, text, _factory_hashes_for(key), mask, seed,
                key=key, resolved_hash=update_state.get(key))
        acts["templates/官方空白范本"] = _seed_blank_docx_templates()
        acts["migration/已结案待合并归档"] = _archive_already_resolved_pending()
        if cur_vt:
            latest_state = _load_update_state()
            latest_rec_vt = _parse_version_tuple(latest_state.get(_HIGHEST_APP_VERSION_KEY))
            if not latest_rec_vt or cur_vt > latest_rec_vt:
                latest_state[_HIGHEST_APP_VERSION_KEY] = cur_ver
                _save_update_state(latest_state)
    except Exception:
        pass
    return acts


def custom_root_entry_info():
    """检测安装根入口 AGENTS.md（回退 CLAUDE.md）是否被用户自定义修改。

    跨目录全局连接（如 T3 Code 全局模式、其他项目目录或无项目会话）不会自动加载安装目录根下的
    AGENTS.md / CLAUDE.md。通过与出厂模板及历史出厂指纹比对，只在用户确实改写过时触发读取提醒，
    不打扰未定制的普通用户。纯只读，不修改任何文件。
    """
    base = home_docs_dir()
    for key, filename, factory_text in (
        ("home/AGENTS.md", "AGENTS.md", _ROOT_AGENTS),
        ("home/CLAUDE.md", "CLAUDE.md", _ROOT_CLAUDE),
    ):
        p = base / filename
        if not p.is_file():
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return {"path": str(p), "exists": True, "customized": False}
        if not raw.strip():
            return {"path": str(p), "exists": True, "customized": False}
        h = _template_hash(key, raw)
        known = set(_factory_hashes_for(key))
        known.add(_template_hash(key, factory_text))
        return {"path": str(p), "exists": True, "customized": h not in known}
    return {"path": str(base / "AGENTS.md"), "exists": False, "customized": False}


def paths_info(space_id="default"):
    """给前端/agent 用的路径清单（Agent 页展示 + MCP 指令下发）。"""
    sid = _norm_space_id(space_id)
    info = {
        "space_id": sid,
        "output_dir": str(output_dir(sid)),
        "rely_dir": str(rely_dir(sid)),
        # memory_file 这个键名保持不变：server.py 的 /agent/mcp-config 与前端 agent_memory_file 依赖它。
        # 记忆拆成四类后，另外四个键才是完整落点——别再从 memory_file 拼路径推别的文件。
        "memory_file": str(memory_file(sid)),
        "memory_dir": str(memory_dir(sid)),
        "memory_tools_file": str(tools_file(sid)),
        "memory_tooldoms_dir": str(tooldoms_dir(sid)),
        "memory_topics_dir": str(topics_dir(sid)),
        "memory_changelog_file": str(changelog_file(sid)),
        "skills_dir": str(skills_dir(sid)),
        "tools_dir": str(tools_dir(sid)),
        "handbooks_dir": str(handbooks_dir(sid)),
        "formats_dir": str(formats_dir(sid)),
        "templates_dir": str(templates_dir(sid)),
        "tasks_dir": str(tasks_dir(sid)),
        "maintenance_dir": str(maintenance_dir(sid)),
        "pending_dir": str(pending_dir(sid)),
        "history_dir": str(history_dir(sid)),
        "agents_file": str(home_docs_dir() / "AGENTS.md"),
        "claude_file": str(home_docs_dir() / "CLAUDE.md"),
    }
    if sid != "default":
        info["space_guide_file"] = str(rely_dir(sid) / "SPACE.md")
    return info


if __name__ == "__main__":
    # 维护用：改完任一出厂模板文本后跑
    #     build\py312\python.exe src\agent_ws.py --print-hashes
    # normalized hash 追加进 _FACTORY_HASHES；工作流还必须把 exact hash 追加进
    # _WORKFLOW_FACTORY_EXACT_HASHES。两张表的旧值都别删。
    # 只读不写：不落任何文件、不碰 0_Agent* 工作区。
    if "--print-hashes" in sys.argv:
        print("# 当前出厂模板的 normalized-sha1（追加进 _FACTORY_HASHES，旧 hash 一个都别删）")
        for key, _path, text, mask, _seed in _template_specs():
            h = _norm_hash(text, mask)
            hit = h in _FACTORY_HASHES.get(key, set())
            print(f'    "{key}":{" " * max(1, 36 - len(key.encode("utf-8")))}{{"{h}"}},'
                  f'   # {"名单里已有" if hit else "★ 新版：请追加"}')
        print("\n# 工作流与脚本当前 exact-sha1（追加进 _WORKFLOW_FACTORY_EXACT_HASHES）")
        _exact_extra = {
            "rely/工具/kb.py",
            "rely/工具/draft_gate.py",
            "rely/参考格式/zotero-create-items-template.js",
        }
        for key, _path, text, mask, _seed in _template_specs():
            need_exact = (
                (key.startswith("rely/技能/") and key != "rely/技能/说明.md")
                or key in _exact_extra
                or key in _WORKFLOW_FACTORY_EXACT_HASHES
            )
            if not need_exact:
                continue
            h = _exact_hash(text, mask)
            hit = h in _WORKFLOW_FACTORY_EXACT_HASHES.get(key, set())
            print(f'    "{key}":{" " * max(1, 36 - len(key.encode("utf-8")))}{{"{h}"}},'
                  f'   # {"名单里已有" if hit else "★ 新版：请追加"}')
    else:
        print("用法: python agent_ws.py --print-hashes", file=sys.stderr)
