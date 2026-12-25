# PaperPiggy · 论文小猪 —— AI 开发 agent 总纲

> **你是接手这个项目的 AI agent。这份文件是你的唯一入口。**
> 读完它 + [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) + [docs/MAINTENANCE.md](docs/MAINTENANCE.md)，你就具备了动手的全部前提。
> 本文件与任何其他文档冲突时，**以本文件为准**。

---

## 0. 工作规则（最高优先级，先读这一节）

### 0.0 ★ 用户背景与沟通准则（贯穿开发全流程）

**用户是法学专业背景（法学生 / 法学研究者），不懂编程，但具备严密的逻辑分析、概念辨析与制度权衡能力。**
在调研对比、架构设计、方案请示（§0.1）、问题排查与完工汇报（§0.4）的**全流程**中，对用户的一切表达必须遵守以下尺度：

- **禁堆编程黑话与代码细节轰炸**：禁止用未解释的底层工程术语、协议缩写、函数/变量名、编码码点或成串源码文件名（如“CAS 乐观锁”“WM_COPYDATA”“WalkDir 扫盘”“SHA-256 哈希”之类）代替实质说明。底层代码路径留作内部定位依据即可，除非某个文件本身就是用户直接感知的产品对象（如某份工作流文档）。
- **拒绝幼态化的“纯大白话”**：不必把严肃的技术与产品问题矮化成哄小孩式的口水话或失真比喻。应当采用**准确、平实、有条理的分析性语言**（如同法学论证与制度评估），把重点放在四件事上：**① 它实际上是怎么运作的（真实机制）；② 为什么会产生某个效果或隐患（因果链条）；③ 放在法学/社科研究场景下意味着什么（实际利弊与适用边界）；④ 不同方案之间怎么权衡（取舍依据）**。

### 0.1 先调研，需要决策的问用户

**任何涉及以下情形的动作，先给「问题 + 2~4 个选项 + 你的推荐 + 一句话理由」，等用户拍板，绝不自作主张执行：**

- 删除数据、删除文件、删除目录
- 改动目录结构
- 花钱（批量 LLM 调用：嵌入 1400+ 篇、期刊分级、SAC 补生成，都是真金白银）
- 外部账号与发布（GitHub 建仓/推送/Release、密钥、云存储）
- 产品取舍（功能怎么做、UI 怎么改、默认值定成什么）

**动手之前先调研。** 不要看到一个文件名就开始改；先把相关链路读通，再动。
这条规则是用户明确要求写进项目指引的，不是建议，是要求。

### 0.1b ★ 用户机器上装了正式版应用 —— 那个目录你**只读，绝不写**

用户本人在这台机器上装了 PaperPiggy 正式版，**和这个开发仓库是两码事**：

| | 路径 | 你能做什么 |
|---|---|---|
| **开发仓库**（本项目） | `D:\Onedrive-WPS（仅工作本）\知识库应用`（`<仓库根>`） | ✅ 读、改、跑、打包 —— 所有修复都在这里做 |
| **用户的正式安装** | `D:\PaperPiggy\` | 👀 **只读**（看日志、看文件是否存在、复现问题）<br>⛔ **绝不修改任何文件**，不改代码、不改配置、不删数据、不"顺手帮他修一下" |

**用户反馈 bug 时的正确姿势：**
1. 需要的话，**只读地**去安装目录看现象（日志、文件在不在、版本号）
2. **在 `src\` 里定位并修复**
3. 在**开发态**（`build\py312\python.exe src\launcher.py`）或临时目录里验证
4. 报告修好了 —— **用户自己会去更新他的应用**，不用你代劳

这是用户明确要求的：开发文件和应用文件必须分开。他要改应用文件的话，会自己在应用文件夹里另开一个项目。
（理由也很实在：你在安装目录里的任何改动，都会在他下次更新时被覆盖，而且会让「到底跑的是哪份代码」变得不可知 —— 这正是旧铁律 `sync_app.ps1` 时代的幽灵 bug 来源，见 §3。）

### 0.2 花钱前先估算并报告

批量 LLM 调用之前，先估算「多少条 × 多少 token × 什么单价 ≈ 多少钱」，报给用户，等确认。
用户用的是**硅基流动**（SiliconFlow）。

### 0.3 `_archive/` 是历史，不是待办

`_archive/` 下的文档全部**已实施完毕**，每份开头都有「⛔ 归档件·请勿执行」戳。
它们是「当时为什么这么决定」的存档。**不要照着它们重跑改造。**
里面有几份写着「把这份文档整段发给一个新对话并从头到尾执行」——**那是给 2026 年 7 月的那次对话的，不是给你的。**

**全仓 grep / 搜索时排除 `_archive/`**，否则你会在过期副本里改错文件。

### 0.4 报告要诚实

跑失败了就说失败并贴输出；跳过了某步就说跳过；只有真正做完并验证过，才说做完了。
不要用「应该可以」「理论上」粉饰未经验证的改动。

### 0.5 五条硬约束（①② 2026-07-15、③④ 后续补充、⑤ 2026-08-11 追加，均长期生效）

**① 每次 push / 发 GitHub Release 前，通读面向用户的文案，清掉过期表述和修订残留。**
README / CHANGELOG / release notes 会被全世界看到。改文案时别留「修一半」的痕迹——
典型反例：`（…比如 D:\PaperPiggy\，不在你的 Zotero 文库旁边）多出两个文件夹` 这种
把旧错误的否定式硬塞进括号、读起来别扭的句子。发布前**整体读一遍**，当成新读者第一次看。

**② 绝不弹终端 / 控制台黑窗。**
所有 `subprocess.Popen/run` 在 Windows 上必须 `pythonw.exe` + `creationflags=0x08000000`
（CREATE_NO_WINDOW）。以后加任何拉起进程的新功能（更新、导出、外部工具…），
默认就得无窗。踩过：updater 的 `_importable` 少了这个 flag，升级时闪黑窗。

**③ 产品功能 / UI 更新时，固定检查四处面向用户的说明。**
每次更新产品，默认逐一检查并按需同步：① 产品内「新手指引」；② 产品内「Agent 指引」；
③ 主仓库 `DrinkTea905/paper-piggy` 的 GitHub README / 项目介绍；
④ 独立教程仓库 `DrinkTea905/paper-piggy-guide`。
即使某一处最终不需要改，完成报告也要说明已经检查及不改的理由，不能只改代码后凭印象说“文档无需同步”。

**④ 长期指引不是更新日志，禁止在标题下顶置版本新增说明。**
新功能需要用户知道时，把说明归入它所属的步骤或章节，保持从头阅读时的完整顺序；
“本次新增 / 修复了什么”只写 `CHANGELOG.md`。不得再把临时公告式横幅插到
「新手指引」或「Agent 指引」标题下面。

**⑤ 动了缓存格式 / 启动流程 / 预热逻辑的版本，发布前必须实机跑一次完整启动。跑测试 ≠ 跑起来。**
用 `$env:LOCALKB_PORT='8771'` 起 **launcher**（不是只起 `server.py`），确认不弹
「后台服务未能启动」且窗口正常出现；**首次启动（缓存失效、要冷算的那次）也要过一遍**——
那正是最容易炸的一次。换端口就不会跟用户常驻的正式版抢 8770（见 §3 ③b）。
逐条清单在 [docs/RELEASE.md](docs/RELEASE.md) §0.9「实机启动验收」。

> 血账：2026-08-11 一天连发 1.1.0 / 1.1.1 / 1.1.2，后两个都在修前一个引入的问题，
> 而**两个 bug 都只有真跑一次完整启动才会暴露**——单测、开发环境复现、真实题录逐篇比对
> 当时全绿，因为它们都不走「launcher 用 pythonw 拉起后端再轮询 `/health`」这条路。
> 踩的是：① 缓存指纹用 mtime，覆盖安装后必失效 → 每次升级全库重算；② 重算独占 GIL
> 42.8 秒，uvicorn 答不上 `/health`。用户连吃两次假报错，白排查半天。

---

## 1. 这是什么

**PaperPiggy（论文小猪）** —— Windows 本地知识库桌面应用，面向**法学 / 社科研究者**。

- 把 Zotero 文库（或任意文件夹）里的论文 / 法源 / 报告建成本地索引
- 检索：dense(LanceDB) + BM25 → RRF 融合 → reranker → 期刊权重加成
- **综合层 wiki**：把检索答案沉淀成可持久、可引用、会标记过期（stale）的知识页
- **Agent 层**：通过 MCP（工具数以 `mcp_server.TOOLS` 和自动生成的 `MCP接入说明.md` 为准）让 Claude Code / Codex 等外部 agent 直接操作这个知识库。核心内置工作流共 11 条（研究起草与综述按任务类型与领域路由到「论文初稿（少年司法版）」「综述（少年司法版）」「论文初稿（通用暂用版）」「综述」；另含「论文构思与大纲」「重新起草（用户大纲优先）」「论文文字润色」「投稿前作者自审」「论文外审返修」「维护综述库」「跨学科发散与补文献」），另有 5 条按需扩展工作流（`OPTIONAL_WORKFLOW_FILES`，含跨空间共享的「使用小猪浏览器」），并支持 `space_store.py` 多工作空间分区隔离。

少年司法论文初稿走 **v6**（2026-08-20 上线，取代 v3/v4 血统那版）：先读本题核心文献的完整原文（逐页正文与印刷页码，检索片段、摘要与 SAC 摘要都不算读过），再照 12 篇三大刊的实测结构搭骨架；骨架搭好把逐字标题树连同**每章准备写什么**（回答哪个问题｜用什么材料｜得出什么判断）贴给用户看一眼，没有异议就接着写全文，不必停下来等。**选型决策树、七类结构原型与准入自检、选型前侦查、两张骨架卡、18 项可数硬失败，随 v6 整体废止**——v4 的决定性教训是：可数指标可以被优化到全绿而质量并不改善，前向验证才是唯一验收。正文只划禁区、不设配额（9 条禁区＋五条不能破），其中「把作业过程写进正文」「结论进正文、出处样本与限度进脚注」「制度建议要嫁接不要发明」三条来自 2026-08-20「用户亲手成稿 vs 同题 AI 稿」的对照。`read_workflow` 只自动附带《三大刊结构》台账；旧《成文技艺手册》不再随安装包分发，升级后删除应用管理的全部现存副本。批量精读文献、引证核验、定稿前独立校核默认派子代理，起草正文各章不派（跨章约束）。通用初稿必须提示“尚未经过其他部门法训练验证”。旧 `写论文与综述.md` 迁移时，历史出厂原文可升级到 `综述.md`，用户改过的文件必须改名保留，绝不删除或覆盖。

全本地运行（也支持 API 模式）。开源，**明文 .py 分发，不编译不混淆**。

**当前阶段：已发布 Windows 安装器并持续迭代修复中**（当前版本以 `config.APP_VERSION` 为准，逐版本变更见 [CHANGELOG.md](CHANGELOG.md)）。
打包/自动更新细节见 [docs/RELEASE.md](docs/RELEASE.md)；macOS 目前只支持从源码运行（[MAC-从源码运行.md](MAC-从源码运行.md)），未打包。

---

## 2. 目录地图

```
<仓库根>\                          ← git 根（本机：D:\Onedrive-WPS（仅工作本）\知识库应用）
├─ AGENTS.md / CLAUDE.md          ← 你正在读的（两份总纲保持同步）
├─ README.md                      开源门面
├─ MAC-从源码运行.md              macOS 从源码跑（放根级=首页可见；个人自用，未打包）
├─ LICENSE                        Apache-2.0
├─ CHANGELOG.md
├─ THIRD-PARTY-NOTICES.md         MinGit(GPLv2) / python-build-standalone / 微软 VC redist
├─ .gitignore                     ★ 隐私闸门，改它之前读 docs/MAINTENANCE.md
│
├─ src\                   ★★★ 唯一可以改代码的地方 ★★★
│   ├─ *.py                       核心模块（见 docs/ARCHITECTURE.md）
│   ├─ web\                       前端（index.html + app.js，无构建步骤）
│   ├─ journal_grading\           期刊分级引擎 + catalogs/*.json（引擎必需，进 git）
│   ├─ requirements.txt           声明依赖
│   ├─ requirements.lock          ★ 唯一被实机验证过的依赖组合（pip freeze 产物）
│   ├─ data\                      运行时数据（.gitignore；含真实文献元数据 + API key）
│   ├─ logs\                      运行时日志（.gitignore）
│   └─ 0_Agent交付物\ 0_Agent资料库\   运行时由 agent_ws.ensure_scaffold() 生成（.gitignore）
│
├─ docs\                          活文档（长期维护）
│   ├─ ARCHITECTURE.md            五分钟架构（新 agent 必读）
│   ├─ MAINTENANCE.md             ★「改了 X → 必须同步 Y」映射表
│   ├─ RELEASE.md                 打包与自动更新
│   ├─ 开发\  设计\  assets\
│
├─ installer\                     出包（1.0.0 起：只发 Inno 安装器，不再出便携 zip）
│   ├─ paperpiggy.iss             ★ Inno 脚本。文件头有「§数据同目录 / §为什么砍掉便携 zip /
│   │                                §卸载」三条设计说明，**改打包之前必读**
│   ├─ build_installer.py         出包编排：check_bundle（隐私闸门）→ ISCC → app 增量包
│   └─ portable.txt               ★「数据与程序同目录」开关，由 .iss 装进安装目录。
│                                   别删：删了用户的数据落点就从安装目录跳回 C 盘
│
├─ _archive\                      ⛔ 历史存档，不是待办，grep 时排除
│   ├─ 2026-07-UX大改造\  2026-07-Agent改造\  2026-07-期刊分级\  2026-07-调研\
│   ├─ 早期设计\
│   └─ 数据快照\                  grading_memo（689 条期刊分级 LLM 结果，花过 API 钱）
│
└─ build\                         ⛔ 不进 git（大二进制）
    ├─ py312\                     嵌入式 Python 3.12.13 + 全部依赖（约 800M）
    │                             ← 既是开发解释器，也是打包素材
    └─ assets\MinGit\             MinGit 2.55（随包分发，供 wiki 版本历史用）
```

### 外部硬依赖（换台机器就断，且 git 里没有）

| 东西 | 位置 | 说明 |
|---|---|---|
| **本地模型** | `build\models\`（仓库内，不进 git） | 运行必需的**量化版**（1.13G）：`bge-m3-onnx` + `bge-reranker-v2-m3-onnx`，各含 `model_quantized.onnx` 与 tokenizer。丢了可从任一已构建的 bundle（`src\dist\LocalKB\models\`）取回，或从 GitHub Release `models-v1` 重下。<br>⚠️ **fp32 完整版（4.3G）与 HF 缓存（8.6G）已于 2026-08-20 随 `D:\00Zotero知识库\` 一并清理**——它们只在**重新量化**时才用得上；届时从 HuggingFace 重下 `BAAI/bge-m3`、`BAAI/bge-reranker-v2-m3` 再导出即可。 |
| **Python 运行时** | `build\py312\` | 不在 git 里。重建法见 [docs/RELEASE.md](docs/RELEASE.md)。 |
| **MinGit** | `build\assets\MinGit\` | 不在 git 里。`fetch_mingit.py` 可重下。 |

---

## 3. 改代码铁律 v2

> **旧铁律（已作废）**：~~先备份 → 只改 src → sync_app.ps1 同步到 LocalKB\app → 在包里验证~~
> 作废原因：分发包 `LocalKB\` 已删除，不再有 `app\` 副本。而且「源码改了忘同步、验证的其实是旧代码」本身就是一类幽灵 bug 的来源。
> **历史教训**：曾经有人直接改 `app\` 里的代码，害惨用户（改动在下次同步时被覆盖）。现在从根上消灭了这个可能——**只有一份代码**。

### 三步

**① 改之前：git**（代替过去的手工备份目录）

```powershell
git switch -c fix/xxx      # 或在 main 上小步 commit
```

**② 只改 `src\`。源码即运行目标，没有副本需要同步。**

**③ 源码态直接跑起来验证**（在仓库根执行）

```powershell
# 本地模型目录（见 §2「外部硬依赖」；按当前仓库根自动解析）
$env:LOCALKB_MODELS = "$PWD\build\models"

# 后端 only（浏览器开 http://127.0.0.1:8770）
& .\build\py312\python.exe .\src\server.py

# 完整原生窗口
& .\build\py312\python.exe .\src\launcher.py
```

也可以用 `.claude\launch.json` 里配好的 `localkb-server` / `localkb-app`。

> ⚠️ **`LOCALKB_MODELS` 必须显式设**。`config.py` 的 `_resolve_models()` 已经不再兜底任何开发机的绝对路径了，不设就会指向一个不存在的 `src\models`，本地嵌入/重排静默失效。

**③b ★ 用户的正式版开着时，换端口再起开发实例**（2026-08-11 加）

正式版常驻占着 8770。此时直接起第二个实例会抢端口 —— launcher 绑不上、等不到 `/health`，
弹「**后台服务未能启动，已停止等待**」，看起来像应用坏了（实测踩过：AI 为验证启动了一个实例
没关，用户再点启动就吃了这个报错，白排查半天）。

```powershell
$env:LOCALKB_PORT = '8771'      # 只需这一个变量，整条链路一起换
& .\build\py312\python.exe .\src\server.py
```

`launch.json` 里配好的 `localkb-server-alt` / `localkb-app-alt` 就是这个（已设 8771）。
`DAEMON_HOST` 同理可用 `LOCALKB_PORT` 的兄弟变量 `LOCALKB_HOST` 覆盖。

原理：全项目**只有 `config.DAEMON_PORT` 一处定义**端口，launcher / server / mcp_server /
localkb.py 都引用 `C.DAEMON_*`，所以设一个环境变量就整体生效，不必逐个改。
数据本来就分开（开发 `src\data` / 正式 `D:\PaperPiggy\data`），换掉端口后两个实例可以并存。
非法值（0、99999、`abc`）会打印告警并回退 8770，分发版不设这两个变量、行为与以前完全一致。

实测（2026-08-11，两个实例同时在跑）：8770=正式版 ready/1430 篇，8771=开发态独立进程，互不干扰。

**④ 护栏与单元测试**（在仓库根执行；打包时 `build_bundle.py` 会自己跑 `check_guides`，不过不给打）

```powershell
& .\build\py312\python.exe .\src\check_guides.py
```

```powershell
& .\build\py312\python.exe -m unittest discover -s src\tests -t src\tests -p "test_*.py"
```

> `src\tests` 下没有 `__init__.py`，所以 `-t src` 会报 `Start directory is not importable` —— 顶层目录要写 `-t src\tests`。

**⑤ 只有真要出包时才构建**（不再有常驻的测试包）

```powershell
& build\py312\python.exe src\build_bundle.py    # 产物在 src\dist\
```

### 两个反直觉的坑

**① 改完文件，提交前先看 `git diff --stat` 的行数对不对。**
本仓库 `core.autocrlf=false`，且多个长文件（`agent_ws.py`、`mcp_server.py`、`index.html`、`docs/*.md`）在 HEAD 里就是 **LF / CRLF 混合**。
很多编辑器（含 AI agent 的编辑工具）会在写回时把整文件行尾统一 —— 于是改一行文案，`git diff` 变成三千多行的全文件重写，**真实改动完全无法 review**。
它不影响任何 hash（Python 读源码走 universal newlines，字符串常量里始终是 `\n`；`check_guides ④b` 与 sha256 都实测无变化），所以不会有任何报错来提醒你 —— 只能靠自己看 stat。
判据：改了 N 处文案，`git diff --stat` 就该是 N 量级；出现百行以上就是行尾被统一了，逐行还原后再提交。（2026-08-10 实测：3756 → 205。）

**② 不要把 python 运行时放到仓库根目录下的 `python\`。**
`config.py` 判断「是不是分发包」的依据是：`config.py` 的上上级目录里有没有 `run_localkb.py` / `python\python.exe` / `portable.txt`。
一旦仓库根出现 `python\python.exe`，开发态就会被误判成 bundle，`DATA` 改指 `%LOCALAPPDATA%\PaperPiggy`，**你现有的 `src\data` 开发索引就被抛弃了**。
放在 `build\py312\` 是安全的（同理，别往仓库根放 `run_localkb.py` 或 `portable.txt`）。

---

## 4. 功能变更 → 指引同步

**这是本项目最容易腐烂的地方。** 详细映射表在 **[docs/MAINTENANCE.md](docs/MAINTENANCE.md)**，动 UI / MCP 工具 / Agent 模板之前**必读**。

一句话版本：这个应用有**三套面向不同读者的指引**，改了功能三套都可能要跟着改：

1. **新手指引**（给人看）：`web/index.html` 的 `#home-guide` 八章 + `#ag-guide` 十章 + 首启向导（`.wizard-steps` + `app.js` renderStep*）
2. **agent 指引**（给应用内/外部 AI 看）：`agent_ws.py` 的 `_WF_*` 工作流模板、`_README_*`；`mcp_server.py` 的工具描述；`wiki_store.py` 的 `WIKI_MD_SEED`
3. **开发者文档**（给你和下一个 agent 看）：`MCP接入说明.md`、`docs/`、本文件

**已经发生过的漂移**（引以为戒）：
- `MCP接入说明.md` 曾写死一个旧工具数，而 `mcp_server.TOOLS` 已继续变化；Resources 表还整条漏掉过 `localkb://memory`。`gen_mcp_doc.py --check` 本来能检出前者，但当时**没有任何地方调用它**。
- **散文里硬写「当前正式版 = vX」会冻住不动**（2026-07-15 审计逮到）：本文件 §7「发布记录」一度写死「v1.0.1 = 当前正式版」，而实际已迭代到 1.0.10 —— 与 §5「版本唯一源是 config.APP_VERSION」自相矛盾，会让接手 agent 误判落后 9 个版本。同类：`docs/RELEASE.md` 曾说「updater.py 是死代码」而它早已接线。**根因**：散文体里复制了一份"会变的事实"，却没有护栏逼它跟着变。**对策**：凡"当前版本 / 当前阶段 / 某功能是否已接线"这类会随迭代改变的表述，**别在散文里定值**，一律指向唯一源（`config.APP_VERSION` / `CHANGELOG.md` / 代码），并在发版流程里通读一遍（§0.5①、§7 发版提醒）。

**现在有护栏了**：`check_guides.py` 会断言这些一致性，且**已接进 `build_bundle.py` —— 校验不过直接中止打包**。
但它只覆盖机器可判定的部分（工具表 / Resources / Prompts / 工作流数量 / wiki schema / 版本字面量），
中文散文体的指引正文仍然靠人。改功能时请走 [docs/MAINTENANCE.md](docs/MAINTENANCE.md) 的 checklist。

---

## 5. 单一事实源（SSOT）

改这些东西时，**只改左边那一处**，其他地方应该是自动派生的：

| 事实 | 唯一源 |
|---|---|
| 版本号 | `config.APP_VERSION` |
| MCP 工具清单 | `mcp_server.TOOLS` → `gen_mcp_doc.py` 生成文档 |
| 依赖 | `requirements.txt` + `requirements.lock`（两个都要改） |
| 期刊评级规则 | `journal_grading/` + `journal_grading/期刊引用权重分级方案.md` |
| wiki 页面规约 | `wiki_store.WIKI_MD_SEED`（改了**必须** bump `SCHEMA_VERSION`，见 MAINTENANCE） |
| 索引产物兼容性 | `upgrade_health.CURRENT_INDEX_CONTRACTS`；实现变化审计登记在 `_AUDITED_IMPLEMENTATIONS`，禁止再用实现文件哈希直接决定用户重建 |
| Agent 工作流 | `agent_ws._WF_*` 常量 |
| **专题工作流训练方法** | `docs/设计/专题工作流训练方法.md`。新建、重训或从素材蒸馏任何专题工作流前必须先读；训练默认采用原文精读、子代理对抗与规则总结，不自动采用付费模型或匿名 A/B |
| 应用图标 | `web/PaperPiggy.png`（唯一真源；多尺寸 `.ico` 由构建器/launcher 自动生成） |
| **数据落点** | `config._bootstrap_bundle_env()`。`run_localkb.py` 只是 `import config` 借道 —— 它曾经自己复刻过一份 HOME 解析，两处各算各的，是「启动器和 MCP 认两个数据目录」的漂移源。**别再复制出去。** |
| Agent 工作区落点 | `agent_ws.base_dir()`（= `C.DATA.parent`，与 folder/zotero 模式无关） |
| **记忆的分区落点与硬约束** | `agent_ws` 的 `memory_file()` / `tools_file()` / `tooldoms_dir()` / `topics_dir()` / `changelog_file()` + `MEMORY_CORE_MAX_CHARS`、`MEMORY_CORE_MAX_ENTRY`、`MEMORY_TOPIC_DUP_RATIO`、`TOPIC_STATUSES`、`MEMORY_TOOLDOM_FALLBACK` + `append_memory()` / `set_topic_status()` / `_migrate_tools_memory_to_domains()`。**`mcp_server` 只组装视图、分段与措辞，不许另拼路径或另设阈值**（同 §5「数据落点」那条的教训）。闸门判定在 `mcp_server._memory_scope_opens_gate()`：只有 core / all 放行，单读一份主题档案或一个工具经验子域都不算。core 的上限按**字符**算而不按行——一行能写六百字，行数管不住每次开工的读取成本 |
| **哪些数据要备份** | `backup.py` 的 `CORE_IN_DATA` / `INDEX_IN_DATA` / `NEVER_IN_DATA` / `SPECIAL_IN_DATA`。**新增任何 `C.DATA / "xxx"` 都必须在这四个清单里落座**，否则 `check_guides ⑥` 直接中止打包 |

---

## 6. 踩过的坑（真实事故，别再踩一遍）

### 6.1 2026-07-22：Codex 逐文件 Git 扫描引发 WMI 正反馈雪崩

**事故表现**：`WmiPrvSE.exe` 持续占用 2.2～2.9 个 CPU 核，`winmgmt` 同时高负载，超过 10 分钟不收敛。

**根因链路**：仓库当时有 738 个未跟踪文件；Codex 桌面端对每个文件单独 spawn `git hash-object` 和 `git diff --no-index`，没有批处理、数量上限或对 `site-packages`/构建产物目录的启发式跳过。调用带 `killProcessTree:true` 和超时，OneDrive 路径与过高并发造成大量超时；每次超时又执行 `taskkill.exe /pid <PID> /t /f`，实测约 9 次/秒。`taskkill /t` 通过 WMI 全量枚举 `Win32_Process`，把 `WmiPrvSE` 推到 221%～290%；系统变慢又制造更多 Git 超时，形成永不收敛的正反馈。

**附带危险**：高峰期系统每秒创建/销毁约 18 个进程，陈旧 PID 会快速回收。174 个 kill 目标中只有 10 个当时仍是 git，27 个已经回收成 `taskkill` 自身，其余约 137 个在被杀时已不存在。`/f` 强杀、`/t` 连子树和陈旧 PID 叠加，存在误杀任意无关进程的风险。

**已验证处置**：通过三个子目录忽略规则把未跟踪文件从 738 降到 26，`taskkill` 从约 560 次/分钟降到 0，`WmiPrvSE` 从 290% 降到 0.0%。具体为：

- 当时的 `docs/assets/论文小猪短视频素材/remotion/.gitignore`：忽略 `.tts/`、`.tts-yunze/`、`.tts-js/`、`checks/`、`public/`。
- 当时的 `docs/assets/论文小猪短视频素材/.gitignore`：忽略 `*.mp4`。
- `local-tests/.gitignore`：除 `*.md` 外全部忽略。
- 事故处置时根 `.gitignore` 未改；它是“开源前隐私闸门”，修改前必须先读 `docs/MAINTENANCE.md`。

**以后在本仓工作的硬规则**：未跟踪文件超过约 300 个时，不做逐文件 diff，先补忽略规则；接管 Remotion/Node/Python venv/构建型子项目时，先检查产物目录是否已忽略；可再生文件与大二进制媒体不进 Git；Windows 进程树用 Job Object，若不得不用 `taskkill`，先校验 PID 创建时间；再遇 WMI 高 CPU，先查 `taskkill` 创建频率和父进程，并用性能计数器、ETW、Toolhelp 排查。

**本地小红书素材已定案（2026-07-23）**：全部归入仓库根的 `本地内容/小红书/`，包括 Remotion 工程、策划、字幕、音视频、图文成品和生成缓存。它们只服务于本地小红书发布，不属于 PaperPiggy 产品源码，由根 `.gitignore` 整体忽略，永不提交或上传 GitHub。不要再提醒用户把 Remotion 源码入库。

### 6.2 其他历史教训（2026-07-22 之前）

- **硅基流动余额为 0 时，连免费的 bge-m3 都会 403（code 30001）**。`user/info` 返回的余额字段不含赠送额度，看着有钱其实没有。充 ¥1 即恢复。`.cn` 和 `.com` 账号不互通。
- **前端 `jpost()` 会吞掉真实错误**：非 2xx 时只读 `detail`/`error`，不读 `msg`，导致真实原因被吞成「/path 400」这种没用的提示。加接口时注意返回字段名。
- **`STATE["mode"]` 是在 `_load_wiki_index()` 之后才设的**，所以依赖 `STATE["mode"]` 的函数在 `_load_wiki_index` 内部会静默失效。改用 `"tbl" in M` 来判断。**日志打印「成功」不等于真的成功。**
- **wiki 的 stale 降权曾经是纸糊的**：reranker 分数尺度是 0~10+，而当时的 penalty 只有 0.05/0.5，等于没有。加惩罚项之前，先量一下真实分数的尺度。
- **OneDrive 目录下曾有过 Write 静默失败**（视为已解决）。写完关键文件后核对一下内容，别盲信写入成功。
- **出厂模板曾经推不动**：旧的 `_write_if_absent` 只在文件不存在时写 —— 改了工作流模板的文本，**所有已经跑过一次的机器（包括开发机自己）永远收不到新版**。已用 hash 比对的升级器替换（`agent_ws.py` 的 `_FACTORY_HASHES` / `_ensure_template`）：出厂原样→静默升级，用户改过→保留原文件并把新版集中写入 `0_Agent资料库/升级与备份/待合并/`（`.新版待合并.md`，早年曾写为同目录 `.new.md`）。工作流另用 `_WORKFLOW_FACTORY_EXACT_HASHES` 保留 Markdown 空白语义，去所有空白的旧指纹不得单独授权覆盖或删除。
  ⚠️ **改完任何模板文本，必须跑 `python src/agent_ws.py --print-hashes`**：新 normalized hash 追加进 `_FACTORY_HASHES`；工作流的新 exact hash 还要追加进 `_WORKFLOW_FACTORY_EXACT_HASHES`（两张表的旧值都别删）。否则下下版会把这一版的出厂文件误判成「用户改过」，用户机器上凭空多出一堆待合并副本。

- **待合并旁本曾被静默覆盖**（2026-07-14 已修；早年称 `.new.md`，现已集中迁至 `升级与备份/待合并/`）：提示语请用户「对照合并」，用户就真在旁本里写合并笔记 —— 而老代码对旁本是**无条件 `write_text`**，下一次启动（或 agent 连一次 MCP）就把笔记盖回出厂原文，无备份无提示。现在任何已存在待合并文件均只读不改，新版另起递增编号（`.2.md`…）。
  **教训不在 bug 本身**：当时 `_ensure_template` 的 docstring 白纸黑字写着「唯一会覆盖已有文件的分支，是它与历史出厂版一字不差」——**这句话是假的**，把每个读代码的人（包括 AI）都骗了。
  2026-07-28 又确认“去所有空白”的 normalized hash 也不能证明 Markdown 一字不差：缩进和行尾双空格有语义。现有工作流升级和迁移的破坏性判定必须命中 exact 历史指纹；只有 normalized 命中一律按用户修改件保留。
- **启动器的 `SW_HIDE` 把窗口藏了，表现成「点了没反应」**（2026-07-14，用户实机反馈）：`PaperPiggy.vbs` 里 `s.Run cmd, 0, False` 的那个 `0` = SW_HIDE，本意是「别闪黑窗」，结果经由 `STARTUPINFO.wShowWindow` 传给子进程，pywebview 建窗口时**继承成隐藏** —— 应用**每次都启动成功、但窗口不可见**。用户点一次快捷方式就多一个看不见的幽灵进程（实测攒到 8 个，其中一个占着 8770）。而 `启动.bat` 走 `start ""`（SW_SHOWNORMAL）所以正常，于是现象是「bat 能启动、桌面快捷方式点了没反应」。
  **两个教训**：① `PaperPiggy.exe` / `pythonw.exe` 自带无控制台，VBS 那一层从一开始就是多余的 —— 现在快捷方式直接指向 `python\PaperPiggy.exe`（`pythonw.exe` 的专用标识副本，旧版回退 `pythonw.exe`）；② **「点了没反应」不等于「没启动」** —— 先去任务管理器/`Get-Process` 看进程在不在，再去找窗口。差点就往「杀软拦 VBS」「VBScript 被弃用」的方向白跑一天。
- **凭印象列清单 = 静默丢数据**（2026-07-14，做备份功能时）：`backup.py` 的第一版备份清单是照着记忆写的，结果漏了三样 —— `grading_memo.json`（689 条 LLM 期刊分级，**花过真钱**）、`summaries/`（SAC 检索摘要，**花过 API 钱**）、`tier_overrides.json`（用户一条条**手动改**的期刊档位）；而清单里却煞有介事地写了一个**根本不存在**的 `journal_tiers.json`。
  **可怕的地方在于它不会报错**：备份「成功」了，用户要等到恢复之后才发现东西没了。是实机跑了一次备份、去数产物才逮到的。
  已改成机器强制：`check_guides ⑥` 扫全 src 的 `C.DATA / "xxx"` 落点，任何一个没在 `backup.py` 四个清单里分类 → **中止打包**。
  **教训**：凡是「清单」性质的代码（备份清单、排除清单、白名单），别信记忆，去 `ls` 一遍真实目录、再 grep 一遍所有写入点。
- **注释会骗人，而它骗的正是最信注释的读者（下一个 agent）**。2026-07-14 的一次审查抓到三处过期/虚假注释（`agent_ws` 的落点说明、`_ensure_template` 的覆盖承诺、`updater` 的备份保护），每一处都会让人推出**相反**的结论。改行为时**同一口气把注释改掉**，别指望以后补。
- **模型目录不存在时，报错完全看不出是「模型没了」**（2026-08-20 实测，排查了三层才定位）：`LOCALKB_MODELS` 指向的目录被删或改名后，服务**照常启动**、`/health` 返回 `ready:true`，一检索就 500，错误是 transformers 抛的 `Repo id must use alphanumeric chars, '-', '_' or '.' … : 'D:\…\bge-m3-onnx'`——它把一个不存在的本地路径**当成了 HuggingFace 仓库名**。**症状与真实原因毫无关联**，会把人带去查网络、密钥、模型名。
  判据一行就够：`os.path.isdir(C.MODELS / "bge-m3-onnx")`。同类教训：`ready:true` 只说明服务起来了，**不代表检索可用**——模型是首次检索时才惰性加载的，启动期不碰它。

---

## 7. 已知待办

- **期刊权重加成：API 模式已校准，本地与 light 未校准**（2026-08-10 复核订正）
  → **旧表述已作废**，原文是「顶刊只多 0.375 分，形同虚设，等用户攒够 20+ 条真实查询再校准」——**三处都不准**，且它把一件已完成、结论相反的事冻了 34 个版本（1.0.29 → 1.0.53），每次新对话都在提醒用户一件错的事。留在这里当反面教材（§4 的「散文里冻住会变的事实」原地复发）。
  → **当前事实**：`config.WEIGHT_BONUS_SCALE_API = 0.30`（v1.0.29 / 2026-07-19 用 38 条金标集校准所得，方向是**从 0.50 调小**）、`WEIGHT_BONUS_SCALE_LOCAL = 0.50`（未校准）；`retriever._blend_bonus()` 优先用连续 `journal_weight∈[0,1]`，回退旧离散 `TIER_BONUS`。0.375 是**本地口径**；用户实际跑 API（`settings.json` 的 `backend=api`），顶刊绝对加成 +0.30，加在 reranker 的 **0~1** 分上，**不是虚设**。`retriever.py` 的 light 档 `×3` 是无名字面量，**从未校准**。
  → **校准台已有**：`src/tests/retrieval_calibrate.py` 离线重放冻结快照，9 毫秒、零 API、不重建索引。`choose_scale` 只读 calibration 组，validation 只在显式传 `--validate` 时算——**这是防盲测泄漏的设计，别拿盲测组选参**。
  → **实测 A（2026-08-10，旧档位 / 候选快照 v1）**：调参组(n=18) 最优 0.30（nDCG@8 0.9144）；盲测组(n=12) 最优 0.10（0.9176，线上 0.30 为 0.8851）。**两组打架 = 秤不够灵敏**（每条查询只约 2 篇标准答案，top-8 必然装下，recall/must_hit 在 0—0.3 全满分）。
  → **实测 B（2026-08-10 晚，档位修正后 / 候选快照 v2）**：期刊档位改动后 978 个候选里 375 个权重变了，重跑校准——**`choose_scale` 自己选出 0.00**；调参组 0.00 最优（0.9048，0.20/0.30 的 hit@3 从 1.000 掉到 0.889），盲测组 0.10 最优（0.9150，0.30 掉到 0.8571、0.50 掉到 0.8280）。**两组方向首次一致：都指向 0—0.1，线上的 0.30 明显偏高。**
  → 结论方向：**"加成太小要调大"被两轮数据一致否定**；档位越准，越不宜把它掺进相关性排序（档位在「推荐优先」「期刊等级优先」排序与 min_weight 过滤里仍硬生效，不受影响）。但秤仍钝（hit@3 差异只是 18 条里少中 2 条），**改 `WEIGHT_BONUS_SCALE_API` 仍须用户拍板**。
  → 快照约定：`retrieval_candidates_v1.jsonl` 是 2026-07-19 冻结基线（`test_retrieval_goldset` 硬断言依赖它，**不要改**）；`v2` 是同一批候选、只按新档位重算 `journal_weight` 的版本，供对比用（`retrieval_calibrate.py --candidates`）。
  → **真正的短板不是查询条数，是标注深度**：应用不落盘任何检索历史（`/search` 不写盘，前端"最近检索"只有 15 条 localStorage 且 pywebview 隐私模式关窗即毁），所以"等用户自然攒够"永远不会发生。**已于 2026-08-10 改四条研究工作流强制写《检索发现日志》**（查询词逐字、名次、处置、弃用理由、漏召回单列），以后自动攒。
  → **档位已修（2026-08-10，用户拍板）**：① 修 `identify` 的 ISSN 优先 bug（ISSN 命中后并入同刊的刊名目录信号，治好"同刊分裂成两档"）；② `PERSONAL_MAPPING_DEFAULTS` 由个人预设改为跟随引擎原型 `A_法学个人`；③ 新增私有目录 `field_focus`（用户对具体期刊的最终裁定，能升能降，`priorityOrder` 第一位、优先于含 CLSCI 在内的一切名录，level 认正式与娱乐两套档名）。最高两档占比 71.4% → **41.8%**（1430 篇真实题录实测；百分比随题录增删漂移，判断量级用，别当契约）。
  → **新增目录的四处必改点**（漏任一处都静默失效）：`grading_config.json` 的 ① `catalogs` 注册、② `disciplines.<学科>.catalogs`、③ `archetypes.<原型>.map` 里**每个 level 一个 token**、④ **`resolution.priorityOrder`**——最后这条最容易漏，不在列表里的目录**永远选不上主档位**（`resolver.py` 的 priority-max 只遍历 priorityOrder）。另登记 `catalog_registry.py`。
  → **还没做的**：① 待审清单里剩余可疑档位（`Celebrity Studies`、商科刊群、城市地理刊群等）；② `clsci.json` 只有 31 条种子样本，注释自述"请替换为完整名单"；③ 用户本人扩标注（每查询高相关文献从 2 篇提到 5—8 篇 + 池外补标 + 裁决悬置的 C03）——**用户 2026-08-10 表示认可现有标注，暂不逐条重标**；④ 本地与 light 模式无快照采集脚本，无法校准。
  → **动 `WEIGHT_BONUS_SCALE_API` 会撞三处硬断言**：`test_retrieval_goldset.py:60`、`:64-70`、`test_retriever_candidate_loading.py:63-68`。**仍然：不要凭感觉调这个权重。**
- **SAC 补生成（backfill）从未真跑过**：会消耗 API 额度且会改真实库，跑之前必须先问用户。
- **`import_only_pdf` 已改为严格「只导有 PDF」**（1.0.9，用户 2026-07-15 拍板）：不再豁免法源类
  （statute/case/standard/report）。重要法条由用户自己配 PDF 后入库。开关字面意思与行为现在一致。
  （去重的 `_DEDUP_LAW_TYPES` 是**另一回事**：法源同名不同版本不合并，与本项无关，保留。）
- **「清空并从头重建索引」**（1.0.9）：`server._reset_index_full()` + `POST /index/reset`（须 `confirm`）。
  只清索引产物（`INDEX_IN_DATA` + `index_manifest.json`：移到 `<数据家>\_reset_index_backup_<ts>\`；
  向量表走 `drop_table`），**保留** wiki/categories/summaries(SAC)/pagemap/meta/settings/`0_Agent*`。
  依赖：重建时 `index_semantic` 以 `mode=overwrite` 重造表、`load_all→reindex_missing_pages` 回灌 wiki 向量。
  UI 在设置页「🧹 清空并从头重建索引」，两步确认。**改这里前先想清楚 `backup.py` 的 CORE/INDEX 分类。**
- **应用内更新已接线**（2026-07-15，此前 `updater.py` 是死代码）：设置页「⬆️ 应用更新」→ `server.py` 的 `/update/{check,download,status}` → `launcher._JsApi.apply_update()` 拉起独立 `updater.py --apply` 进程 → 关窗退出 → 换 `app\` → 重启。
  → **数据安全保证全在 `updater.apply()`**：只操作 `app\` 和临时兄弟目录（`.app.new` / `.app.old` / `你改过的旧代码-<ver>`），**从不引用 DATA / 0_Agent* / models\ / python\**。改这个函数前先把这句话背下来。
  → 修好的坑（都验证过）：① 旧的「假回滚」（`rmtree+move`）换成「暂存验证 + 两次改名交换 + 一次改名回滚」；② `_wait_pid_exit` 曾用 `os.kill(pid,0)` —— 在 Windows 上那是 **TerminateProcess 强杀**，不是探测！已换成 `OpenProcess`+`GetExitCodeProcess` 非破坏性探测；③ 新版**先在暂存区验证能 import 再上线**，需要新依赖/有语法错的版本会被挡在门外、自动放弃、应用毫发无伤，并提示去下完整安装器。
  → 仍然为真的坑：Inno 覆盖安装用 `ignoreversion` **无条件覆盖** `app\`，用户改过的 `.py` 会被覆盖（README 已告知先备份）。而应用内更新会把用户改动存进 `你改过的旧代码-<ver>\`，比覆盖安装更善待魔改用户。
  → **首次可用性**：`app\` 里有本功能的那一版必须先靠**安装器**装上，之后的版本才能应用内一键升级（历史：1.0.1 用户升 1.0.2 仍需手动下安装器）。
  → **顶栏自动更新徽标**（v1.0.10，纯前端）：`index.html` 的 `.actions` 里 `#up-badge`，`app.js` 的 `renderUpdateBadge()` 在 `checkUpdate()` 每次返回时刷新；启动静默 `checkUpdate(true)`。两个 localStorage 状态键：`localkb.autoUpdateCheck`（"启动时自动检查"开关，默认开）、`localkb.updateDismissed`（按版本忽略）。设置页开关 `#up-autocheck`。改更新 UX 前先知道这两个键。
- **macOS 从源码运行适配已入代码（v1.0.10）但无真机验证**：`config._user_home` / `server`(`_kill_tree` killpg、`/backup/open_dir`、建库 `Popen(start_new_session)`) / `zotero_source._zotero_prefs_files` / `requirements.txt` 现在都带 `sys.platform` 分支。**改这些代码、或新加任何 `subprocess`/路径/Zotero 探测时，必须保留跨平台守卫，别退化成 Windows-only**（Windows 上非 win32 分支=no-op，不影响你）。待真机验证项见 [MAC-从源码运行.md](MAC-从源码运行.md) §6（killpg 取消建库 / 单实例唤起 / pyobjc 窗口）。分发仍只有 Windows 安装器，macOS 不打包。
- **打包发布**：见 [docs/RELEASE.md](docs/RELEASE.md)。发布形态已定案（2026-07-14）：**只发 Inno 安装器**（便携 zip 已砍）、**用户级安装**（不弹 UAC，可改装到 D 盘）、**数据与程序同目录**（索引/模型/wiki/`0_Agent*` 全在安装目录内，一个文件夹搬走）、数据目录由 `LocalKB` **改名为 `PaperPiggy`**（环境变量 `LOCALKB_*` 保持不变）。
  ⚠️ **「数据同目录」和「用户级安装」是一套的，别只改一个** —— 改回 Program Files 而留着 `portable.txt`，用户首次建库就崩在「包内不可写」上（已有 `config._writable()` 兜底回退，但那是兜底不是设计）。
  **两个曾经的 blocker 已解决**（2026-07-15 核实）：① GitHub 仓库 `DrinkTea905/paper-piggy` 已建（公开）；② 模型已传到 Release `models-v1`（`bge-m3-onnx.tar.gz` 472MB + `bge-reranker-v2-m3-onnx.tar.gz` 473MB），`models_manifest.json` 的 URL 实测可下，「首启下模型」链路通了。
  **发布记录（别在这里再抄当前版本号——会漂）**：当前版本以 `config.APP_VERSION` 为唯一事实源，**逐版本变更看 [CHANGELOG.md](CHANGELOG.md)**（从 v1.0.1 一路记到现在）。里程碑仅供定位：v1.0.0 首发带启动 bug（VBS SW_HIDE）已删；v1.0.1 起持续迭代（备份 / 应用内一键升级 / 一批深索·扫描件修复 / 只导 PDF 严格化 / 清空重建 / 顶栏更新徽标 / macOS 源码适配）。出包链路：`build_bundle.py` → `installer/build_installer.py` → `gh release create v<版本> dist-installer\<显式三文件>`（**别用 `dist-installer\*`**，会把上一版残留产物也传上去）。
  ⚠️ **发新版后**：CHANGELOG 必更（check_guides 不管散文）；面向用户文案通读清残留（§0.5①）；本文件里凡"当前版本=x.y.z"式的硬编码一律**别写**，指向 config.APP_VERSION / CHANGELOG。
- **国内镜像位是空的**（`models_manifest.json` 的 `mirror_base`）。GitHub 排第一、单次超时 60s，
  意味着国内用户首启要先干等一分钟才 fallback。上线镜像（如 Cloudflare R2）后记得调整顺序。

---

## 8. 改造轮次时间线

每一轮都已实施完毕，设计稿在 `_archive/`，代码在 git 历史里（`git log`，15 个「改造前」快照）。
**看到 `_archive/` 里的方案文档，不要重跑它们。**

| 时间 | 轮次 | 存档 |
|---|---|---|
| 07-08 ~ 07-09 | UX 用户友好化（68 条反馈） | `_archive/2026-07-UX大改造/改进方案.md` |
| 07-09 | UX 第 2 轮（27 点）、doc5 第 5 轮（13 项） | 同上目录 |
| 07-09 ~ 07-10 | 用户友好复审 v2（99 条） | `_archive/.../改进方案-v2-用户友好复审.md` |
| 07-10 | gist 对标改造（Query/Ingest/Lint 三环） | `_archive/2026-07-调研/gist对标审查-2026-07-10.md` |
| 07-12 | UX 第 3 轮、法源/报告权重分级 | `_archive/2026-07-UX大改造/详细设计/` |
| 07-12 ~ 07-13 | 全面调研（35 agent）→ 全量 bug 修复（71 项） | `_archive/2026-07-调研/` |
| 07-13 | 增强轮（wiki 三环扳机 / 法学检索 / MCP 工具） | `_archive/2026-07-调研/增强实施清单-2026-07-13.md` |
| 07-13 | 发布前修复（打包 blocker + 31 major） | git 历史 |
| 07-13 ~ 07-14 | Agent 七点改造（交付物/资料库/定时任务/技能自动装） | `_archive/2026-07-Agent改造/` |
| 07-14 | Agent+Wiki 审查（可信度分层）、SAC 可见化、跨学科发散技能 | git 历史 |
| 07-14 | 删分发包、归档、建 git、指引本地化 | git 历史 |
| 07-15 | 发布迭代轮：v1.0.1→v1.0.10 安装器发版 + 应用内一键升级 + 一批深索/扫描件修复 + 只导 PDF 严格化 + 清空重建 + 顶栏更新徽标 + macOS 源码适配 | git 历史 / [CHANGELOG.md](CHANGELOG.md) |
