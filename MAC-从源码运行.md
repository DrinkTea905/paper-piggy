# 在 macOS 上从源码运行 PaperPiggy

> 面向**技术型个人使用者**（比如帮朋友装一台）。PaperPiggy 目前只正式发布 Windows 安装器；
> macOS 没有打包好的 `.app`，但整套是纯 Python + 本地网页，**从源码直接跑得起来**。
> 本指南不涉及签名/公证/App Store —— 你在自己机器上跑自己的代码，Gatekeeper 不拦。
>
> ⚠️ 这条路是 v1.0.10 起才在代码里做了跨平台适配（数据落点、Zotero 探测、依赖平台标记、
> 进程组等）。用**这一版或更新**的源码。跑不起来的地方请把报错发回来，我们再补 —— 开发者
> 手上没有 Mac，这份是「照着 Windows 版推导 + 代码已适配」的结果，需要你在真机上验一遍。

## 1. 装前提

- **Python 3.12**（`python3 --version` 看一下；没有就用 [python.org](https://www.python.org/downloads/) 或 `brew install python@3.12`）
- **git**（`git --version`；没有会提示装 Xcode Command Line Tools，装上即可 —— 顺带 wiki 版本历史也靠它）
- **Zotero**（可选）：想让它读你的 Zotero 文库就装；只想丢一个装满 PDF、EPUB、DOCX、Markdown 或 TXT 的文件夹进去则不需要

## 2. 拉代码 + 装依赖

```bash
git clone https://github.com/DrinkTea905/paper-piggy.git
cd paper-piggy

python3 -m venv .venv
source .venv/bin/activate
pip install -r src/requirements.txt
```

> `requirements.txt` 已按平台分流：macOS 会自动装 `pyobjc`（桌面窗口要用），
> **跳过** `pythonnet`（那是 Windows 的 WebView2 桥，Mac 上装不了也用不着）。
> 别用 `requirements.lock` —— 那份是 Windows 实机冻结的、含 Windows-only 的包。

## 3. 选引擎（二选一）

首次启动向导里会让你选：

- **SiliconFlow 云端检索**（省事，推荐先用这个）：填写一个 [SiliconFlow（硅基流动）](https://siliconflow.cn) Key，
  嵌入和重排都走已适配的云端模型，**不用下载本地模型**。检索同时依赖这两类专用接口，
  所以不能直接填写 DeepSeek、Kimi、OpenAI 等普通对话 Key；这些厂商可以用于检索摘要或外部 AI Agent（研究问答与写作由接入 MCP 的外部 AI 客户端承担，应用本身不含内置「对话」页）。
  ⚠️ 已适配的检索模型当前免费，但账户余额为 0 时免费模型也可能报 403，建议充 ¥1；以后价格以服务商页面为准。
- **本地模式**：模型跑在你机器上，首启按需下载约 900MB 的 ONNX 模型（解压后约占 1.2GB；`onnxruntime` 有 Mac wheel，
  Apple Silicon / Intel 都支持）。想省下载可以自己把模型放好，然后 `export LOCALKB_MODELS=/路径/models`。

## 4. 跑起来

```bash
# 原生窗口（推荐）
python src/launcher.py

# 或只起后端，浏览器开 http://127.0.0.1:8770
python src/server.py
```

## 5. 你的数据放在哪

从源码直接运行时（仓库根目录不存在分发标记文件 `run_localkb.py` / `portable.txt`），数据默认落在仓库的 `src/` 下：

```
<仓库根>/src/
├─ data/            索引、综述 wiki、收藏夹、期刊分级、检索摘要、设置…
├─ models/          本地检索模式且未设 LOCALKB_MODELS 时，首启下载的模型落这里
├─ 0_Agent交付物/    AI 写的成品
├─ 0_Agent资料库/    AI 的记忆/技能/定时任务
└─ spaces/          按需新建的非学术/独立课题多工作空间（默认不创建）
```

**推荐把数据挪出代码仓库**（避免和源码混在一起，也方便迁移备份）：在启动前显式设置 `LOCALKB_DATA`：

```bash
export LOCALKB_DATA="$HOME/Library/Application Support/PaperPiggy/data"
# 本地检索模式如需指定模型目录：
export LOCALKB_MODELS="$HOME/Library/Application Support/PaperPiggy/models"
```

设置 `LOCALKB_DATA` 后，Agent 工作区（`0_Agent交付物/`、`0_Agent资料库/`、`spaces/`）会自动落在 `LOCALKB_DATA` 的上一级目录（即上述示例里的 `~/Library/Application Support/PaperPiggy/`）。

> ⚠️ **注意区分 `LOCALKB_DATA` 与 `LOCALKB_HOME`**：`LOCALKB_HOME` 和平台默认目录 `~/Library/Application Support/PaperPiggy` 仅在**分发包模式**（上一级目录存在 `run_localkb.py` / `portable.txt` / `python/python.exe`）下生效；**源码态不会读取 `LOCALKB_HOME`**，请用 `LOCALKB_DATA` 指定数据路径，且不要往 git 仓库根目录放 `portable.txt` 或 `run_localkb.py`。

## 6. 跨平台能力边界与 Mac 特有说明

### 跨平台可用（macOS 源码态正常工作）

- **建库与检索全链路**：Zotero（自动探测 macOS Zotero 配置）与文件夹模式、PDF / EPUB / DOCX / Markdown / TXT 文本提取、扫描件本地 RapidOCR、三档渐进索引、本地 ONNX 或 SiliconFlow 云端混合检索、全类型来源与期刊评价、综合层 Wiki（支持系统 `git` 版本历史）；
- **MCP 与 Agent 工作流体系**：全部 MCP 工具与资源、11 条核心工作流 + 5 条按需扩展工作流（不含 Windows 专用浏览器操作细节）、四区项目记忆、多工作空间分区隔离与三层维护体检；
- **学术成稿工具链核心能力**：`draft_gate` 稿件质量体检、`docx_kit` 纯 XML 组装/四层双盲匿名深清/修订与批注手术/脚注标点校正（导出 PDF 时无 Windows COM 会自动回退本机已安装的 LibreOffice）、`zotero_fields` 纯 XML 查域/写入/逐域比对及直连本机运行中 Zotero 的 HTTP 刷新（`refresh_direct_http`）。

### 仅支持 Windows 的功能（macOS 不可用或自动降级）

- **Windows 安装器与无边框桌面壳**：正式版仅发 Windows Inno 安装器（`PaperPiggy-<版本>-win64.exe`）及 `PaperPiggy.exe` 专用启动器；macOS 源码版无应用内「一键升级」，请用 `git pull` 更新（顶栏的「有新版」提示仍会亮，提醒你去拉取源码）；
- **Windows VSS 运行中快照备份与后台计划服务**：`backup_vss.py` / `backup_service.py` 依赖 Windows VSS 与计划任务，仅支持 Windows。Mac 请退出 PaperPiggy 与 Zotero 后，手动完整备份数据目录及 Zotero 目录，不要直接复制活动中的数据库；
- **小猪链接分流器（Browser Router / `piggy_router.exe`）**：依赖 Windows `HKCU` 注册表与原生转发器，仅支持 Windows 10/11；
- **顶栏「打开专用浏览器」及窗口置顶/聚焦助手**：`dedicated_browser.py` 的浏览器自动发现、Windows 窗口句柄置顶与注册表/进程核验目前仅支持 Windows；macOS 请手动打开浏览器；
- **Word / WPS 的 Windows COM 自动化**：`docx_kit.convert_pdf` 的 Word/WPS COM 导出与 `zotero_fields` 的可选 Office COM 刷新 / 阻塞弹窗句柄解堵仅支持 Windows（macOS 导出 PDF 需安装 LibreOffice 走回退路线，Zotero 活域刷新请直接走跨平台的 Zotero 本地 HTTP 接口）。

### Mac 特有待验证项

- **单实例唤起**：Windows 上重复双击会把已开的窗口拉到前台；Mac 上暂时没做，重复 `python src/launcher.py` 会起第二个实例（正常用不太会碰到）。
- **取消整库建索引**：已改成按进程组 `killpg` 杀，能连嵌入子进程一起停 —— 这条**特别帮我验一下**（点「停止」后用「活动监视器」看还有没有残留的 python 进程在跑）。
- **窗口打不开 / 报 pyobjc 相关错**：多半是 `pyobjc` 没装全，试 `pip install pyobjc`（完整元包）再跑。
- **打开文件夹**：交付物与资料库目录在 Mac 上通过 Finder（`open`）打开。

## 7. 接入 AI agent（可选）

应用「🤖 Agent」页会吐出本机真实可用的 `claude mcp add …` 命令（自动用当前 venv 的
python + `src/mcp_server.py`）；工具清单以 Agent 页和 `MCP接入说明.md` 为准。

> ⚠️ **如果你按第 5 节设置了 `LOCALKB_DATA`（或 `LOCALKB_MODELS`）**：Agent 页生成的默认接入命令只会在非默认端口时自动附带 `LOCALKB_PORT`，**不会自动写入 `LOCALKB_DATA` / `LOCALKB_MODELS`**。请把这两个变量写进你的 shell 配置（如 `~/.zshrc`），或在注册 MCP 时显式传入（如 `claude mcp add localkb --env LOCALKB_DATA="$HOME/Library/Application Support/PaperPiggy/data" -- ...` / 在客户端配置 JSON 的 `"env"` 中补上），避免桌面端与 MCP 客户端各自读写不同数据目录。

---

**跑通了或卡住了都告诉开发者** —— 尤其第 6 节那几条 Mac 特有行为，是没有 Mac 真机验证过的。
