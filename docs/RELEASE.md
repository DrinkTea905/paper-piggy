# PaperPiggy 发布与自动更新方案

> 2026-07-13 拟定，2026-07-14 更新（目录重组 + 许可证合规）。
> **2026-07-14 二次更新（发布形态定案，推翻了本文档若干旧结论，以本段为准）**：
>   ① **只发 Inno 安装器，砍掉便携 zip**（§2b 已废止，原因见 installer/paperpiggy.iss §为什么砍掉便携 zip）。
>   ② **用户级安装**（`PrivilegesRequired=lowest`，`{autopf}` → `%LOCALAPPDATA%\Programs`），不弹 UAC；
>      安装向导保留「选择位置」页，用户可装到 `D:\PaperPiggy`。
>   ③ **数据与程序同目录**：安装器带 `portable.txt`，索引/模型/wiki/0_Agent* 全在安装目录内。
>      安装目录不可写时 config.py 自动回退 `%LOCALAPPDATA%\PaperPiggy`。
>   ④ 数据目录由 `LocalKB` 改名为 **`PaperPiggy`**（环境变量 `LOCALKB_*` 不变）。
>
> 基于当前架构（内嵌 python-build-standalone CPython + app/ 纯源码 + pywebview/WebView2
> + 首启下载 onnx 模型 + MinGit）。

---

## 0. 构建环境（先看这里）

### 0.1 构建素材在哪

| 素材 | 位置 | 在 git 里？ | 丢了怎么办 |
|---|---|---|---|
| **Python 运行时 + 全部依赖** | `build/py312/` (~800M) | ❌ | 按 §0.2 重建（**这是唯一不可自动重建的东西**） |
| **MinGit** | `build/assets/MinGit/` (~90M) | ❌ | `python src/fetch_mingit.py` |
| **ONNX 模型** | `build\models\`（仓库内，不进 git） | ❌ | 运行必需的**量化版**（1.13G）。丢了可从已构建的 bundle（`src\dist\LocalKB\models\`）或 GitHub Release `models-v1` 取回。fp32 完整版已于 2026-08-20 清理，重新量化时从 HuggingFace 重下再导出 |
| 源码 | `src/` | ✅ | `git checkout` |

### 0.1b Inno Setup（ISCC）装在**用户级路径** —— 别因 `where ISCC` 查不到就以为出不了安装器

编译安装器 `.exe` 用的 `ISCC.exe` 装在 **`%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe`**
（本机 = `C:\Users\Lsj13\AppData\Local\Programs\Inno Setup 6\`），**不在 `Program Files`**——
本项目一贯走用户级安装（不弹 UAC），Inno Setup 也是这么装的。

⚠️ **踩过（2026-07-15）**：只跑 `where ISCC` 或只翻 `C:\Program Files*` 会查不到它，从而**误判成
「Inno 没装、出不了安装器」**。别下这个结论 —— `installer/build_installer.py` 的 `ISCC_CANDIDATES`
**第一个候选就是这个用户级路径**（见该文件 `ISCC_CANDIDATES`），`build_installer.py` 能自动找到、
正常产出 `PaperPiggy-<ver>-win64.exe`。要确认它到底找没找到，直接跑 build_installer 看日志那行
`编译安装器：<ISCC 路径>` 即可，不要凭 `where` 的空结果臆断。

真没装时才需要装：`winget install JRSoftware.InnoSetup`（默认也落用户级）。构建脚本在找不到
ISCC 时仍会产出 `paper-piggy-app-<ver>.zip`，但这不代表一定可以发布：**只要本版改了
`installer/`、新增运行依赖，或需要照顾尚未补齐依赖的旧用户，缺少完整安装器就是发布 blocker，
禁止创建 Release。** 只有纯 `app/` 代码变化、安装器和依赖均未变化时，才可明确选择 app-only。

⚠️ **又踩过（2026-07-22）**：Codex 的 `shell_environment_policy.include_only` 如果漏掉
`LOCALAPPDATA`，旧脚本会把用户级候选错误拼成当前目录下的 `Programs\...`，明明已安装也误报
“没找到 ISCC”。现在构建脚本会在变量缺失时由 `USERPROFILE\AppData\Local` 回退解析；用户级
Codex 配置仍应保留 `APPDATA` 与 `LOCALAPPDATA`，否则 GitHub CLI 也会找不到原有登录配置。

### 0.1c 原生备份组件随应用发布

后台 VSS 能力使用固定的原生 Inno 组件安装器，普通应用与主安装器仍按用户权限运行。首次配置及从旧后台迁移时，由用户手动确认一次 UAC；完成迁移后的正常官方更新，由独立受保护更新任务验证官方签名并升级后台，不再要求逐次管理员确认。日常应用不整体提权，启动、状态检查和普通备份不自动触发 UAC。

`build_bundle.py` 会先调用 `installer/build_backup_component.py`，从明确的模块清单及最小 Python 标准库构建 `build/backup-component/backup_component.exe` 和配套 `backup_component.json`，再生成 `backup_component.sig.json` 官方签名描述。三者均进入 `app/`，完整安装器与应用内更新 ZIP 携带同一组件。组件只嵌入公开源码、公钥与运行时，不打包任务配置、浏览器登录资料、真实文库或发布私钥。

源模块（包括 `config.py` 的版本）变化后必须重新编译组件。`source_app_files()` 同时检查组件元数据、全部源模块 SHA-256、EXE 哈希及固定公钥签名；缺失、损坏、陈旧、签名清单不符或混入私有验收 revision 都会中止出包。组件版本由 `backup_component_auth.release_component_version(config.APP_VERSION)` 派生；私有测试覆盖版本不能进入正式资产。禁止手工复制旧 EXE 或跳过签名门禁。组件的受保护运行位置独立于应用数据家；换机后重新关联和授权配置，不能把复制应用目录等同于迁移系统计划。

发布私钥仅以当前 Windows 用户的 DPAPI 密文保存于仓库外 `%LOCALAPPDATA%\PaperPiggyRelease\component-key.dpapi`。发布脚本是 `installer/sign_backup_component.py`，公钥固定在 `src/backup_component_trust.py`。首次建立发布信任根须显式运行 `--init-key --public-output <公开资料文件>`，审核公开指纹后写入公钥；已有密钥禁止覆盖或自动重建。日常构建自动签名并验签，已有有效同清单签名直接复用。换发布机前需安排密钥迁移或受旧密钥认证的轮换，不能假定复制 DPAPI 密文后仍能签名。此密钥不是用户 API 密钥，也不进入知识库备份。

⚠️ **私钥“找不到”时先别慌，更别新建（2026-11-21 踩过）**：商店（MSIX）版桌面应用（实测 Codex 桌面版）写 `%LOCALAPPDATA%` 时，Windows 会把文件**重定向**到 `%LOCALAPPDATA%\Packages\<包名>\LocalCache\Local\`。原私钥就是在 Codex 里生成的，实际落在 `…\Packages\OpenAI.Codex_2p2nqsd0c76g0\LocalCache\Local\PaperPiggyRelease\component-key.dpapi`，在 Codex 里看路径一切正常，换到其他工具出包就报“发布私钥文件无效”。现在 `backup_component_auth.find_key_path()` 会依次查环境变量 `PAPERPIGGY_RELEASE_KEY`、标准位置和所有 `Packages\*\LocalCache\Local\` 重定向位置，同一账户的 DPAPI 在这些位置都能解密；`build_bundle.py --key-file` 和签名脚本 `--key-file` 可以显式指定。用 `python installer\sign_backup_component.py --where` 可列出全部查找位置（只看是否存在，不读内容）。`--init-key` 在任何已知位置已有私钥时都会拒绝执行：**新建私钥 = 更换信任根**，已装后台的用户会永久收不到自动更新（已有更新通道固定着旧公钥，`ensure_channel` 不会替换它）。

### 0.2 重建 `build/py312`（唯一不可自动重建的环节）

`build_bundle.py` 完整构建时会把 `build/py312/` 复制为 bundle 的 `python/`，但它**不会下载或重建**
`build/py312/` 本身。因此，换电脑或运行时损坏时仍需先手工重建这份构建素材：

```powershell
# ① 下 python-build-standalone（CPython 3.12，install_only 版）
#    https://github.com/astral-sh/python-build-standalone/releases
#    选 cpython-3.12.x+*-x86_64-pc-windows-msvc-install_only.tar.gz
#    解压后把里面的 python/ 目录放到 build/py312/

# ② 装依赖 —— 一定要用 lock，不要用 requirements.txt
build\py312\python.exe -m pip install -r src\requirements.lock

# ③ 补 VC++ 运行库（❗ 少了这步，干净机上本地模式必崩 WinError 1114）
copy C:\Windows\System32\msvcp140.dll    build\py312\
copy C:\Windows\System32\msvcp140_1.dll  build\py312\
#    要求 ≥14.40。onnxruntime 的导入表同时需要 msvcp140 和 msvcp140_1，
#    而 python-build-standalone 只自带 vcruntime140/_1。
#    site-packages 里那几份救不了：numpy/pyarrow 的副本被 delvewheel 改名成 msvcp140-<hash>.dll。

# ④ 验证
build\py312\python.exe -c "import onnxruntime, lancedb, pypdfium2, rapidocr, cv2, docx; print('OK')"
```

### 0.3 许可证红线

⛔ **不得引入 AGPL / Polyform Noncommercial / SSPL 依赖。**
本项目曾因 `pymupdf4llm` → `pymupdf_layout`(Polyform NC) → `PyMuPDF`(AGPL) 而**无法合法开源发布**，
2026-07 已换成 `pypdfium2`(BSD/Apache) 解决。新增依赖前先扫许可证，见 [THIRD-PARTY-NOTICES.md](../THIRD-PARTY-NOTICES.md)。

---

## 0.9 发布检查单（每次发版逐条打勾）

**代码与指引**
- [ ] `python gen_mcp_doc.py --check` 退出码 0（工具表未漂移）
- [ ] `python check_guides.py` 全绿（指引与代码一致）
- [ ] `python -m unittest discover -s src\tests -t src\tests -p "test_*.py"` 全绿
- [ ] `CHANGELOG.md` 已更新
- [ ] 版本号只改了 `config.APP_VERSION` 一处

**★ 实机启动验收（动了缓存格式 / 启动流程 / 预热逻辑时，这一条不许跳）**
- [ ] 换端口跑一次**完整启动链路**（launcher 拉起后端 + 轮询就绪 + 出窗口），不是只跑 `server.py`：
      ```powershell
      $env:LOCALKB_PORT = '8771'
      & .\build\py312\python.exe .\src\launcher.py
      ```
      用 8771 就不会跟用户常驻的正式版抢 8770（见 CLAUDE.md §3b）。
- [ ] 确认没有弹「后台服务未能启动，已停止等待」，且窗口正常出现
- [ ] **首次启动**（缓存被判失效、要冷算的那次）也要过一遍——这正是最容易炸的一次
- [ ] 冷算期间主线程不能被饿死：`/health` 要能在 launcher 的 2 秒超时内答上

> **为什么单列一条**：2026-08-11 一天内连发 1.1.0 / 1.1.1 / 1.1.2，后两个都在修前一个引入的问题，
> 而**两个 bug 都只有真跑一次完整启动才会暴露**——单元测试、开发环境复现、拿真实题录逐篇比对，
> 当时全都是绿的，因为它们都不走「launcher 用 pythonw 拉起后端再轮询 `/health`」这条路。
> 具体踩的是：① 缓存指纹用 mtime，覆盖安装后必失效 → 每次升级全库重算；
> ② 重算是纯 CPU 紧循环，独占 GIL 42.8 秒，uvicorn 答不上 `/health`，launcher 报「未能启动」。
> 用户连吃两次假报错。**跑测试 ≠ 跑起来。**

**真实 VSS 备份与恢复验收（本功能发布门禁）**
- [ ] 在开发仓库的隔离数据、测试 profile 和独立浏览器端口完成真实同批多卷 VSS 验收；单元测试或 FakeSnapshot 不代替真实快照。不得使用正式安装、真实 Zotero、正式专用浏览器资料或既有备份进行破坏性测试。
- [ ] 持续写入及活动 WAL 下，核对主库、嵌套插件数据库、附件和完整用户配置；备份只能读取快照，不能在源库 checkpoint 或修复。
- [ ] 快照失败、哈希或数据库校验失败、空间不足及取消任务时，不登记成功，不删除旧成功版本，不降级为复制活动数据库。
- [ ] 在小猪未打开的条件下核对后台触发、登录补跑、防重入及长任务跨计划时刻；恢复默认设置与应用升级保留任务关联。
- [ ] 新目录恢复覆盖全部来源；原位恢复核对程序退出与 MCP 断开，交换中断后按日志回滚；恢复期间 launcher、后端与 MCP 的门禁均有效。
- [ ] 浏览器恢复保留端口和同类程序映射；Zotero 恢复保留原自动同步设置及其他 profile 注册。回退件手动清理，旧包和“过时备份”不受自动清理影响。
- [ ] 记录组件 build_id、源码提交、运行命令、测试日志与未覆盖范围；任何未完成项都不得在发布说明中写成已实测。

**构建产物**
- [ ] **`src\dist\LocalKB\models\` 必须是空的** —— 正式版的模型是首启从云端下载的，
      不进安装器。`--slim-models`（竞赛版/自测用）会把 1.1 GB 模型拷进去，而 **`build_bundle.py`
      不会清掉上一次的残留**，两个用途共用同一个 dist 目录，一污染就跨构建带过去。
      判据很直观：**v1.1.8 的安装器是 230 MB**；2026-08-29 因为这条没清，压出了一个
      1 GB 的错包，是拿上一版大小一比才发现的。压之前先 `du -sm src\dist\LocalKB`，
      2 GB 量级就是带了模型。
- [ ] `bundle/python/` 下有 `msvcp140.dll` + `msvcp140_1.dll`（≥14.40）
- [ ] `python-docx` 已装（用于 DOCX 全文解析与深索）
- [ ] `rapidocr` + `cv2` 可导入，并用一页真实扫描 PDF 做过本地 OCR 冒烟测试
- [ ] `models_manifest.json` 存在，且直链可匿名下载（私有仓库的 Release 资产会 404）
- [ ] `app/version.json` 的 sha256 与磁盘文件一致
- [ ] `app/backup_component.exe` 与配套元数据均存在，源码指纹与本次提交一致，完整安装器及 app ZIP 都包含二者
- [ ] `bundle\python\PaperPiggy.exe` 存在、带「论文小猪」版本描述与多尺寸内嵌图标，且构建签名 `.paperpiggy-launcher.sha256` 与当前源码/图标/版本一致
- [ ] bundle 根目录含 `LICENSE` 与 `THIRD-PARTY-NOTICES.md`，安装器也明确安装这两份法律文档
- [ ] 包内**没有** `app/data/`、`app/logs/` 残留
- [ ] 包内**没有** `settings.json` 里的 API 密钥
- [ ] bundle **根目录**没有非空的 `data/`、`0_Agent交付物/`、`0_Agent资料库/`
      （数据与程序同目录之后，自测这个包就会在包根留下真实数据 —— `build_installer.check_bundle()`
      会中止出包并报警，别手贱跳过）
- [ ] 安装器**带** `portable.txt`（由 .iss 从 `installer\portable.txt` 装入 = 数据同目录开关）
- [ ] 安装器是**用户级**的（`PrivilegesRequired=lowest`）—— 与上一条是一套，只改一个必崩
- [ ] `python -m unittest src.tests.test_installer_mcp_preflight -v` 通过：升级前能识别
      Codex / Claude 等客户端持有的 PaperPiggy MCP，且安装器不会自动结束任何进程
- [ ] 若 `installer/` 或运行依赖有改动，**禁止** `--app-only`；必须确认完整安装器实际生成，
      否则本版核心修复没有进入发布资产
- [ ] Release 标签与 `--target` 使用合入默认分支后的**完整 SHA**；不得依赖陈旧的默认分支或预测合并 SHA
- [ ] 只显式上传当前版本的安装器、app ZIP、ZIP SHA256 三项资产；禁止使用 `dist-installer\*`

**干净机验收**（没装 VC++ 2015-2022、没装 WebView2 的全新 Windows）
- [ ] `bundle\python\python.exe -c "import onnxruntime"` 不报 WinError 1114
- [ ] 双击快捷方式弹出**原生窗口**（弹系统浏览器 = WebView2 没装上）
- [ ] 首启向导能下模型（本地模式）/ 能填 key（API 模式）
- [ ] 能建库、能检索、能深索出正文
- [ ] 纯扫描 PDF 能自动 OCR；混合 PDF 只 OCR 空页；原 PDF 的 hash/mtime 均未变化
- [ ] 桌面原生窗口为一体化无边框顶栏（拖动、双击最大化/还原、四边缩放、右上角最小化/最大化/关闭正常，最大化不遮挡任务栏），任务管理器显示为「论文小猪」
- [ ] 关窗后进程干净退出（任务管理器里没有残留 PaperPiggy.exe / pythonw.exe / python.exe）
- [ ] 装到默认位置：数据落**安装目录**的 `data\`（不是 C 盘用户目录）
- [ ] 在向导里改装到 `D:\PaperPiggy`：数据跟着落 `D:\PaperPiggy\data\`
- [ ] 硬把它装进 `C:\Program Files\PaperPiggy`（不可写）：**不崩**，数据回退
      `%LOCALAPPDATA%\PaperPiggy\data`，日志里有 `[config] 安装目录不可写` 提示
- [ ] 覆盖安装新版：`data\`、`0_Agent交付物\`、`0_Agent资料库\` 原样还在
- [ ] 卸载后：上述三个目录**仍在**安装目录里（用户数据不能被卸载带走）

**隐私**
- [ ] `git ls-files | grep -iE "settings\.json|papers\.jsonl|\.key"` 为空

---

## 一句话结论

**不要做单文件 exe（PyInstaller onefile），保持现有目录形态；Windows ~~发 Inno Setup 安装器 + 便携 zip 双形态~~ → 只发 Inno Setup 安装器（用户级 + 数据同目录，便携 zip 已砍，见文首更新）；自更新自写（只换 app/，约 200 行）—— ✅ **已接线**（1.0.x 起）：`server /update/{check,download,status,mirror}` + `launcher.apply_update()` 拉起独立 `updater.py --apply` 换 `app\` 并重启，顶栏 `#up-badge` 提示新版；数据安全保证见 `updater.apply()`（只碰 `app\`）；macOS 目前不打包、只从源码运行（见 [MAC-从源码运行.md](../MAC-从源码运行.md)），暂不买 $99 Apple 开发者账号；大陆分发用 GitHub Release 主源 + 多镜像前缀 + Cloudflare R2 免费第二源。**

---

## 1. 为什么不做 PyInstaller 单文件 exe

- onnxruntime 在 PyInstaller 下的 `DLL load failed` 问题 2025 年仍有新 issue，需要各种 workaround 且不稳定；lancedb/pyarrow 同样有打包断链问题。当前"内嵌 CPython + 源码目录"形态**恰好绕开了全部这些坑**。
- onefile 运行时自解压行为酷似恶意 packer，是杀软误报重灾区（PyInstaller 官方 FAQ 级问题）；`--onedir` 好很多，但那就跟现在的目录形态没区别了，白折腾。
- MSIX 非商店分发必须有受信任证书签名，无证书直接出局。

**结论：现有 bundle 形态就是正确答案，发布层只需要在外面"套壳"。**

## 2. Windows 发布形态（单轨：只发安装器）

### 2a. Inno Setup 安装器（唯一发布形态）
- 对现有目录零侵入：把 bundle 整个打进去，默认装到 `%LOCALAPPDATA%\Programs\PaperPiggy`
  （`PrivilegesRequired=lowest` 之下 `{autopf}` 就解析到这里；**无需管理员权限、不弹 UAC**）。
  安装向导的「选择位置」页**刻意保留** —— 包 800M + 模型 1~2G + 索引若干 G，用户想装 `D:\` 就该让他装。
- **数据与程序同目录**：安装器带 `portable.txt`，索引/模型/wiki/`0_Agent*` 全落在安装目录内。
  知识库资产可随应用目录迁移；Zotero、专用浏览器按各自来源目录核对，后台备份组件和系统计划在新电脑重新配置。卸载重装不丢索引 —— Inno 只删自己装进去的文件。
  兜底：万一用户把它装进 `Program Files`（不可写），`config._writable()` 探测到就回退
  `%LOCALAPPDATA%\PaperPiggy`，不崩。
- 注意事项：安装器**不要命名为 setup.exe**（加重 Defender 盯梢），填全 Publisher/ProductName/版本元数据；加一段检测注册表无 WebView2 时运行 Evergreen Bootstrapper（约 2MB，随包携带）的脚本 —— Win11 出厂预装，Win10 绝大多数已推送但仍有漏网。
- Inno Setup 支持中文向导；MCP/主程序占用检查集中在 `installer/mcp_preflight.iss`，
  `paperpiggy.iss` 只负责安装流程与提示。升级时发现 Codex、Claude 等客户端仍在使用
  PaperPiggy MCP，会在写文件前明确列出占用者并允许重试；安装器不自动结束进程。

### 2b. ~~便携 zip~~ ⛔ 已于 1.0.0 砍掉
数据既然与程序同目录，「删掉旧文件夹、解压新版」—— 便携软件最常规的升级姿势 ——
就会把用户的索引、wiki、API key、写好的论文一次性删光。走安装器升级则不会
（Inno 只覆盖 `app\` 和 `python\`，不碰 `data\`）。所以不再提供供用户解压运行的便携 zip。
`config.py` 里的 `portable.txt` 分支保留（它现在的语义是「数据同目录」，安装器正是靠它），
每版仍会产出只含 `app/` 的 updater 增量包；它只供应用内更新使用，不是便携版。
详见 `installer/paperpiggy.iss` 文件头。

### 2c. 代码签名（决定 SmartScreen 体验）
| 选项 | 2026 现状 | 结论 |
|---|---|---|
| 不签名 | SmartScreen 按单文件 hash 攒信誉，**每发新版清零**；用户要点"更多信息→仍要运行" | 起步可接受，README 写清步骤 |
| Azure Trusted Signing（已更名 Artifact Signing）| $9.99/月，但个人通道仅美/加且暂停新申请 | **中国个人开发者用不了** |
| EV 证书 | $280+/年；2024-08 起 EV **不再有即时信誉**，和 OV 一视同仁 | 性价比已崩，不值 |
| **Certum 开源代码签名证书** | 首年 €69 含读卡器，续期 €29，支持个人身份验证，中国可办 | **要签就选它**：信誉跨版本累积 + 显著降 AV 误报 |

建议：首发裸奔 + 每次发版主动提交 Microsoft 误报申诉页洗白；用户量起来后花 €69 上 Certum。

## 3. 应用自更新（自写，不引框架）

现有架构已为此铺好路：app/（代码）与 data/models/（用户资产）彻底分离，更新=只换 app/。

### 当前实现
1. **版本地基**：唯一版本字面量是 `config.APP_VERSION`（当前值以代码为准，别在文档里抄）；`mcp_server.py` 的 serverInfo 引用 `C.APP_VERSION`；`build_bundle.py` 生成含完整文件清单与 SHA-256 的 `app/version.json`。`check_guides ⑤` 断言版本只此一处。
2. **检查**：设置页和启动时的静默检查请求 GitHub latest release；发现新版后在顶栏与设置页提示，和“知识库自动更新”明确区分。
3. **下载**：下载 app ZIP 与独立 SHA256 文件；缺少官方校验、格式错误或哈希不符时一律停止。ZIP 先解压到暂存目录，再核对 `version.json` 的完整文件集合、逐文件哈希、版本和运行时指纹。
4. **替换**：`launcher._JsApi.apply_update()` 用 `pythonw.exe` 无窗拉起独立 `updater.py --apply`，随后关闭主窗口。updater 在暂存区验证成功后才通过同盘改名交换 `app/`；失败时回滚并再次验证旧版可导入。回滚无法确认时保留全部现场且不自动重启，绝不触碰 `data/`、`models/` 与 `0_Agent*`。
5. **大件**：python/、models/ 极少变。requirements 新增运行组件时，app 增量包只能先更新代码、不能补
   `python/site-packages`；新版会由 `updater.missing_runtime_components()` 检测缺失组件，并在设置页和
   顶栏提示「需完整安装器」，按钮直接打开官方 Release 的安装器。用户只需覆盖安装，**不用先卸载**，
   `data/`、`0_Agent*`、`models/` 均保留。

### 备选：Velopack
当下唯一"活着且官方支持 Python"的完整更新框架（PyPI `velopack` 1.2.0，2026-06）：delta 增量 + 安装器生成 + 更新一条龙，要求目录形态（正好契合）+ 一个 exe 主入口 + 打包机装 .NET SDK。
**取舍**：功能强但引入外部框架和 exe 入口改造；自写方案完全够用且可控。建议先自写，未来包大了再考虑 delta。
（PyUpdater 已死；tufup 是其官方继任但小众且要自管 TUF 密钥；WinSparkle 对 Python 应用收益不大。）

## 4. Mac 版：能做，但分发体验有硬门槛

**技术上无 Mac 也可行**（全部在 GitHub Actions macos runner 上做，公有仓库免费不限量）：
- python-build-standalone 有 aarch64-apple-darwin 版；onnxruntime/lancedb/pyobjc 都有 arm64 wheel。
- pywebview 在 mac 走系统 WKWebView（pyobjc），无需额外运行时（等价 WebView2 但保证预装）。
- 需要补的活：包成 .app（Info.plist）、启动器替换 .bat/.vbs、MinGit 换成检测系统 git（无则 wiki_vcs 自动退回 .history 快照 —— 已有降级路径）、CI 里 `codesign --deep -s -` 做 ad-hoc 签名（Apple Silicon 硬要求，免费）。

**分发门槛（Gatekeeper 2026 现状）**：
- Sequoia (15) 起「右键→打开」绕过**已被移除**；用户必须去 系统设置→隐私与安全性→"仍要打开"。
- Tahoe (26) 还要输管理员密码，未签名+quarantine 的 app 常直接报"已损坏"。
- `xattr -dr com.apple.quarantine` 仍有效，但要用户开 Terminal。
- 体面体验必须 Apple Developer $99/年 + 公证（CI 可全自动）。

**建议**：Windows 版先发；mac 出"实验性"包（CI 产出 + 文档写清放行步骤），找一两个有 Mac 的朋友实测能否启动；等有真实 mac 用户需求再花 $99。

## 5. 大陆分发（下载源架构）

| 层级 | 源 | 成本 | 说明 |
|---|---|---|---|
| 主源 | GitHub Release | $0 | 无限量、海外快；大陆直连常见 50KB/s 量级，不能独用 |
| 加速 | ghproxy 类前缀镜像（如 ghfast.top 等） | $0 | 5-7MB/s，但公益服务会死，**镜像列表本身做成可远程更新的 json** |
| 第二官方源 | **Cloudflare R2 + 自定义域** | $0（10GB 存储+出站流量永久免费） | 大陆不快但稳定合法；够放安装包+全部模型 |
| 按量加速 | 腾讯云 COS | 0.5 元/GB 下行 | 量小=每月几块钱；COS 默认域名无需备案；看下载量再上 |

- jsDelivr 单文件 50MB 上限 + 主域污染史 → 出局；Gitee 单附件 100MB + 新仓库人工审核 → 只配当小文件兜底。
- models_manifest.json 的多镜像机制直接复用到 app.zip / 安装器下载上。

## 6. 当前发布顺序

1. 修改唯一版本源 `config.APP_VERSION`，同步 `CHANGELOG.md`，运行全量测试、`gen_mcp_doc.py --check` 与 `check_guides.py`。
2. 将发布提交合入默认分支，重新取得默认分支的完整 SHA；若合并后的树发生变化，重新测试。
3. 运行 `build_bundle.py` 完整重建 bundle，再运行 `installer/build_installer.py` 生成完整安装器与 app 更新包；只要 `installer/` 或运行依赖有变化就禁止 `--app-only`。
4. 校验安装器、app ZIP、ZIP SHA256 三项资产及 ZIP 内 `version.json` 的逐文件清单，然后用默认分支完整 SHA 创建标签和 GitHub Release，显式上传这三项资产。
5. 发布后核对 latest Release、三个下载链接、文件大小与 SHA256，并确认应用内更新检查能看到新版本。国内镜像仍是后续增强，不得把尚未上线的 R2 写成当前发布步骤。

## 主要来源

- PyInstaller×onnxruntime：onnxruntime#25193、pyinstaller#8083；lancedb#2146/#2202
- SmartScreen 信誉与 EV 变化：MS Learn smartscreen-reputation、advancedinstaller.com
- Artifact Signing（原 Trusted Signing）个人通道限美/加且暂停：MS Learn artifact-signing FAQ
- Certum 开源证书 €69：shop.certum.eu；实操记录 piers.rocks (2025-10)
- Velopack Python 支持：docs.velopack.io/getting-started/python；PyUpdater→tufup：GitHub dennisvang/tufup
- Gatekeeper Sequoia/Tahoe 收紧：mjtsai.com、intego.com、wiki.hacks.guide
- GitHub Actions macOS 公有仓库免费：docs.github.com actions runner pricing
- R2 出站免费：developers.cloudflare.com/r2/pricing；COS 0.5元/GB：cloud.tencent.com
- WebView2 分发：MS Learn webview2 distribution
