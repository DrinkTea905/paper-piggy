# PaperPiggy MCP 接入说明

> ⚠️ **下面的命令是占位示例，请勿照抄！** 里面的 `<你的PaperPiggy目录>` 只是占位符，直接复制会得到错误配置。
> ✅ **正确做法**：打开 PaperPiggy 应用 →「Agent」页，那里有**本机真实路径已填好**的一键接入命令（Claude Code / Codex / 通用 mcp.json 各一份），直接复制即可。本文档只作原理与工具参考。

让 Claude Code / Codex 等 agent **原生调用**本地知识库——不用记命令，直接说「查库里关于 XX 的文献」，agent 自动调用检索工具。

每次新会话开始，Agent 必须先调用一次 `read_project_memory`（默认 `scope="core"`）读取当前活跃空间的项目记忆 **core 视图**；在此之前，MCP 会拒绝其他 PaperPiggy 工具调用（`list_spaces` / `create_space` / `switch_space` 除外，便于先切换或新建非学术空间再读该空间记忆）。调用一次 core 即放行。任务产生新的长期偏好、已定决策、关键进度或事实时，Agent 必须在结束前写回。Agent 自己的 auto memory 可以继续使用，但不能替代这份跨 Agent 共享记忆；写进私有记忆的本项目长期信息也必须同步一份。

**多空间分区隔离**：出厂默认仅保留学术研究空间（`default`），不预置空壳空间；按需通过应用或 `create_space` 新建独立空间（技术工程 / 个人生活 / 独立课题协作 / 空白空间）后，新空间独立落在 `spaces/<空间ID>/`，各自持有独立的 `SPACE.md`、`0_Agent资料库/` 与 `0_Agent交付物/`。进入 `kb_policy="memory_only"` 的非学术空间时，系统自动禁止对学术文献库、综述库、法规库与索引执行任何写操作（只读查阅仍按需可用）。

记忆在 `0_Agent资料库/记忆/` 下**分四区存放，写错地方会被拒绝**：

| 放什么 | 文件 | 写入参数 |
|---|---|---|
| 长期偏好、固定规则、已定决策、各主题一行状态 | `项目记忆.md`（单条 ≤600 字、全文 ≤3 万字） | `append_project_memory(target="core")` |
| 与研究题目无关的作业经验 | `工具经验/<子域>.md`（一子域一文件，首行写「何时该读」） | `target="tools:<子域>"` |
| **某一个研究主题**的结论与待核项 | `主题档案/<主题名>.md` | `target="topic:<主题名>"` |
| 历史流水账 | `变更日志.md` | `target="log"` |

`core` 视图 = `项目记忆.md` 全文 + 工具经验各子域的**索引**（子域名｜何时该读｜体量）+ 主题档案的**清单与状态**，后两者都不含正文。
要哪一份才单独取：`read_project_memory(scope="tools:<子域>")` / `scope="topic:<主题名>"`。
这是刻意的物理隔离：用户要求「旧结论作废、这个题从头再来」时，不取旧档案，它就进不了 Agent 的上下文——靠提示词说「看见了别用」拦不住。
同一道理也适用于作业经验：单向堆积的大文件会把「开工必读」变成「读第一段就开工」，分了子域才谈得上真读。
**一个研究主题只有一个档案、一个作业子域只有一份文件**：新建时会查重，撞了退回既有那份。改主题状态行用 `set_memory_topic_status`。
旧版的单文件 `工具经验.md` 在升级后首次启动时自动按子域拆开，原件备份进 `升级与备份/记忆迁移备份/`，本体换成指路页。

零依赖（纯 stdlib + requests），不需要装 `mcp` 包。

## 提供的工具

<!-- TOOLS:BEGIN 由 gen_mcp_doc.py 生成，勿手改 -->
共 **58 个工具**（31 读 / 27 写）。工具清单与读写分类由 `gen_mcp_doc.py` 从代码生成。

| 工具 | 类型 | 作用 |
|---|---|---|
| `search_localkb(query, topk=8, sort=blend, category?, source_scope=all, include_wiki=True)` | 读 | 检索本地文献知识库（用户自己的 Zotero 库或导入的全文文件夹，支持 PDF、EPUB、DOCX、Markdown、TXT）。返回带期刊等级、原文定位、可回溯引用的结果，用于查找某主题的相关文献、论点或原文段落。发现型检索默认同一篇最多返回2段，不用重复弱段凑满条数，适合先广泛找文献；定向深读与逐页核对请再用 read_source。可先用 localkb_status 了解库内篇数与学科。 |
| `list_kb_categories()` | 读 | 列出本地知识库的自建「知识库分类」及 AI 主题，返回可用于 search_localkb 的 category id。先列分类、再带 category 检索，可把检索聚焦到某一组文献。 |
| `resolve_page(key, pdf_page)` | 读 | 把某篇文献的『PDF 顺序页号』解析成『期刊印刷页码』（读者翻期刊看到的那一页）。写带页级引注时用它把检索命中的 page 换成正确印刷页；标『页码推算』者为连续性推算、请核对。 |
| `build_digest(query, topk=14)` | 写 | 半自动研究助手·能力二：给一个子题，返回并写回一节『带期刊印刷页引注的资料汇编综述』（含覆盖评级 ◎○△▲▽ 与诚实的资料缺口提示）。新页标 🤖 未核验并可被检索；若同页已有人工核验版，则只提交不参与检索的待审修改。 |
| `research_outline(topic)` | 写 | 半自动研究助手·能力一：给研究主题，返回并写回『选题拆解 + 标题参考 + 三级大纲(★核心/☆辅助)』的框架页。论证主线须由学者自定，本工具只做启发。新页标 🤖 未核验；若同页已有人工核验版，则只提交不参与检索的待审修改。 |
| `suggest_new_sources(topic)` | 读 | 半自动研究助手·能力三：给主题，返回『建议新增文献（脚注引文挖掘库内缺失、按被引频次）+ 库内错配（有全文附件未深索）+ 覆盖评估』。只读、不写库。 |
| `check_duplicates(items)` | 读 | 外部题录批量查重：把库外检索到的一批文献题录（标题/作者/年份）交给它，逐条返回『库里已有 / 疑似已有 / 库里没有』。用于补文献时先筛掉重复，再决定下载哪些。只看题名同一性（归一化 + 相似度 + 作者年份旁证），**不是语义检索**——search_localkb 会把同题不同篇判成高相关，拿它查重必然误判。只读、零 LLM、不联网，一次最多 200 条。 |
| `export_disclosure(page_ids)` | 读 | 半自动研究助手·G4：按所选综合页(digest/outline 等的 id)生成《生成式 AI 使用声明》文本（规则拼装、零 LLM），用于论文投稿的 AIGC 合规披露。传入相关 wiki 页 id 列表即可。 |
| `localkb_status()` | 读 | 查看本地知识库索引状态（词法/语义/全文各档就绪情况、已索引篇数）。查【深索】进度请用 deep_status。 |
| `list_workflows(space?)` | 读 | 列出指定空间（默认当前活跃空间）下现有工作流及路径。请求命中工作流时必须先调用，再用 read_workflow 读取全文。 |
| `read_workflow(name, space?)` | 读 | 读取指定工作流全文，并自动附带该工作流登记的参考材料。开始写作、维护或跨学科发散前必须先读匹配工作流并照完成标准执行。 |
| `maintenance_audit(include_all_suggestions=False, space?)` | 读 | 全量维护统一入口：一次盘点模板、索引、全文附件深索/PDF OCR、检索摘要、wiki 待办、记忆健康、凭据/隐私安全告警及多空间跨域漂移，并区分自动处理/需决策/外部阻塞。用户只要提到维护就先调用。 |
| `get_template_upgrade_diff(key)` | 读 | 读取某条 Agent 模板/工作流升级的差异与并发校验 hash，供 Agent 保留用户定制后完成语义合并。 |
| `merge_template_upgrade(key, current_hash, main_hash, merged_text)` | 写 | 提交 Agent 合并后的模板正文；写前校验文件未变化并自动存入集中历史备份。只有真实语义冲突才应先问用户。 |
| `submit_agent_summaries(summaries)` | 写 | 在设置选择“交给 Agent 生成”时，提交你根据 read_source 原文写好的检索摘要；整批质量检查后只重嵌入指定文献。 |
| `resolve_wiki_suggestion(key, status, reason?, related_page_ids?)` | 写 | 记录一条 wiki 建议的真实处理结果。更新/建页后标 updated/created；无需写入或阻塞时必须写理由。 |
| `deep_status()` | 读 | 查看本地库【深索】进度：已深索篇数 / 有全文附件总数 / 队列真实状态 / 摘要有效、异常与缺失数 / 预计剩余时间（ETA）/ 当前在深索或队首的篇。深索前后可随时查，了解深到哪了。 |
| `deep_index(summaries?, batch=15)` | 写 | 深索用户的本地文献库——切块→你自己写检索摘要→带摘要嵌入，一趟完成，不用「先深索再单独补摘要」。用法（循环）：第一次【不带 summaries】调用我 → 我返回 to_summarize（若干篇的 key、标题、正文节选 excerpt）；你为每篇写一段【约150字的中文检索摘要】（概括核心主题/研究方法/主要结论，供语义检索用）；再【带 summaries=[{key, summary}]】调用我 → 我把上一批带着你的摘要嵌入入库、并返回下一批待写摘要；摘要会先过质量检查：过短、乱码、无限重复或失控长文会让整批拒绝写入，并返回具体 key 与原因；修正后重交。如此循环，直到我返回 finished=true 表示全部深索完成。每批默认 15 篇（可用 batch 调整）。若返回 busy=true 说明有其它构建在跑，稍后再调。 |
| `localkb_build(stage=light)` | 写 | 触发本地知识库建库/更新。stage: light(即时词法,秒级) / semantic(语义,分钟级) / deep(全文深索)。加了新文献后用来增量更新。注意：deep 深索大库很慢，且服务端摘要需 API Key——推荐改用 deep_index 让你（Agent）自己写检索摘要，一趟把深索+摘要都做完（无需 API Key、质量可控）。 |
| `save_synthesis(title?, content, sources?, external_sources?)` | 写 | 把一段综合结论回填本地知识库的「综合层」。用 search_localkb 检索后，可把你综合出的结论/文献综述存成一张带引用、可累积、之后能被检索到的综合页（answer 页）——同类问题下次可直接命中该缓存综合，探索开始累积。每个论断请带 [n] 引用，sources 填所依据论文的 key。 |
| `list_wiki(offset=0, limit=100)` | 读 | 列出本地知识库综合层里已存的 wiki 综合页（answer/concept/topic）。动手写综合前先查有没有现成的，避免重复造轮子（先读 index、后写回）。页数多时用 offset 翻页（返回里会注明总页数与当前 offset）。 |
| `get_wiki_page(id, include_pending=False)` | 读 | 取某个 wiki 综合页的正文（markdown）+ 其来源的论文级页码引用；传 include_pending=true 时一并查看待审修改正文与差异。配合 list_wiki：先列后取，复用已有综合而非从零重写。 |
| `read_source(key, from_page=1, to_page=0, max_chars=20000, article?)` | 读 | 读某篇论文的**原文正文**（PDF 按页并附期刊印刷页码；其他格式按章节、段落或行号定位）。检索结果只给 220 字片段；要真正读懂一篇文献、写综述、或核对引注，必须用这个先读原文。key 来自 search_localkb 结果里的 «key:…» 或 list_sources。未深索 / 只有题录 / 扫描件时会明确告知原因与补救办法，不会静默返回空。 |
| `list_sources(deep=all, category?, source_type?, query?, objective_label?, sort=recommend, compact=False, limit=50, offset=0)` | 读 | 列出知识库里的文献题录。支持按关键词 query、客观标签 objective_label、排序 sort、深索与摘要状态 deep 过滤，以及 compact=true 紧凑目录模式（一次最多列出 300 条 key ／ title ／ author ／ year ／ journal）。 |
| `mark_stale(page_id, stale=True, reason?)` | 写 | 把某综合页标记为「已过时」（或清除标记）。当新文献推翻了旧综合、或页内断言不再成立时用。标记后该页在检索里显著降权、界面显示 ⚠ 徽标。这是健康检查(lint)的核心动作：**不要**直接覆盖别人的结论页，而应标脏并写清理由。 |
| `get_backlinks(key?, page_id?)` | 读 | 反查关联。给 key（论文）→ 哪些综合页引用了这篇（新增或更新这篇后，据此判断哪些页要标脏/重生）；给 page_id（综合页）→ 它引用了哪些论文、与哪些页互链、是不是孤儿页。这是 ingest 后「一篇源触及多个 wiki 页」和 lint 的起点。 |
| `update_wiki_page(page_id, kind?, title?, content, sources?, external_sources?, mode=replace, section?, if_revision?, request_id?, links?)` | 写 | 建立或修改一个 wiki 综合页。这是维护 wiki 的主要动作。 kind 可选：answer(问答沉淀) / concept(概念) / topic(主题) / digest(资料汇编) / outline(选题框架) / **entity(实体页：作者、机构、案件、制度)** / **overview(总论页：随全库演进的核心论点)**。 mode='append' 把新内容与来源并入既有页；'replace_section' 只替换指定小节标题（section）下的正文并保留其余小节；'replace' 整体重写，显式传 sources 时会替换旧来源，replace 不传 sources 则保留旧来源。 可选 if_revision（来自 get_wiki_page）做并发保护，可选 request_id 防重试重复写入。 护栏：已冻结（locked）页拒绝 Agent 写入；更新人工核验页时只生成待审修改，核验版和检索结果不变。每个论断带 [n] 引用，sources 填论文 key。 |
| `set_wiki_theme(page_id, theme)` | 写 | 把一个 wiki 综合页固定到指定研究主题。只修改整理元数据，不改正文、引用或人工核验状态；theme 传空串时恢复按来源自动归类。适合把中英文重复标签收束到用户确认的研究主线。 |
| `set_wiki_links(page_id, links, mode=replace)` | 写 | 维护某页的交叉链接（wiki 页之间的边）。**这是把一堆孤立页面变成一张知识图的唯一途径**——没有 links，每一页都是孤儿，lint 会一直报警。只接受已存在的页 id，自动拒绝自链与断链。已核验页的互链修改同样只进入待审稿。 |
| `lint_wiki(min_mentions=2)` | 读 | 综合层健康体检（gist 三大操作之一）。查：孤儿页、已过时页、断链、无来源论文的页、未配 AI 模型时生成的降级页、被反复提及却没有独立页的概念、无效来源 key、重复标题/研究问题。返回问题清单 + 建议动作。定期跑一次，wiki 才不会烂掉。纯读，不改任何东西。 |
| `propose_wiki_updates(key, topk=12)` | 读 | **读完一篇文献后必调**。给论文 key，返回这篇影响了哪些既有 wiki 页、每页该怎么改。 两条线索：① 直接引用它的页（结论可能被推翻）；② 讲同一主题却没引用它的页（该更新却没人知道）。 gist 的经验：一篇源常常触及 10-15 个页。拿到清单后逐页执行 update_wiki_page / mark_stale / set_wiki_links，别只改一页就收工。 |
| `format_citation(key, pdf_page?, position?, locator?, article?, style=footnote)` | 读 | 把一篇文献排成规范引注（脚注格式）。写论文脚注时用：key 来自 search_localkb / list_sources。PDF 用 pdf_page（会换算期刊印刷页码）；其他格式传 position 和 locator（来自 search_localkb 或 read_source）。返回里若有 missing_fields（题录缺字段）或 page_estimated（页码为推算）请提醒用户人工核对。注意：引领词（参见/见/转引自）由作者按引用性质自定，本工具不加。排注前建议先用 read_source 对照原文核对引文与页码。 |
| `get_source_meta(key)` | 读 | 取**单篇**文献的完整题录与状态：按原顺序保留的 creator 角色（作者/编者/译者/机构作者）、年份、真实文献性质、唯一客观标签、四档评价、有无全文附件、主全文格式、是否深索、题录摘要（bibliographic_abstract）与 SAC 检索摘要（retrieval_summary，二者明确分开）、法条时效（statute_status）、以及哪些 wiki 综合页引用了它（cited_by_wiki）。替代『list_sources 翻找 + get_backlinks 反查』两跳——精读一篇前先调它一次拿全貌。 |
| `similar_sources(key, topk=8)` | 读 | 给一篇 key，返回**向量近邻**的相似文献（cosine，非关键词匹配）。精读完一篇后用它扩展检索面——换角度找到 search_localkb 用词召不回的同题文献。需要语义索引（full 模式）且该篇已入向量表；不满足时会明确告知回退办法。 |
| `whats_new(days=7, limit=20)` | 读 | 列出最近 N 天新入库的文献（按入库时间倒序）。回访一个久未碰的库时先调它，了解「上次之后进了什么新东西」。返回的 affected_pages 恒为空数组——逐篇分析太贵，请对关心的新篇配合 propose_wiki_updates / get_wiki_page 深入。 |
| `add_source(path, note?)` | 写 | 把本机一个全文文件收进知识库（支持 PDF、EPUB、DOCX、Markdown、TXT；只加不删，不支持 HTML）。用户在对话里给了本地文件路径、想让它进库时用。题录由 AI 自动抽取、**待人工核对**（应用里会标「题录待核对」）。收录后建库在后台跑，稍后可用 localkb_status / deep_status 查进度。仅 folder（文件夹）模式可用：Zotero 模式会拒绝并提示把全文文件附到 Zotero 条目上。 |
| `add_statute(title, short_title?, issuing_authority, passed_date?, revision_dates?, effective_date?, legal_level?, document_number?, source_url, fetched_at?, version_label?, validity_status=现行有效, body_markdown, summary?, confirm=False, confirmation_token?, confirm_unofficial=False)` | 写 | 把 Agent 从官方网页取得并核对的法律法规/司法解释原文写入独立本地法规库，不修改 Zotero。必须先 confirm=false 预览校验；向用户展示版本、域名、条文范围与哈希并获确认后，再携 confirmation_token 调 confirm=true。非 gov.cn/court.gov.cn/spp.gov.cn 官方域名还必须显式 confirm_unofficial=true。正文必须是保留第X条结构的完整 Markdown，不得提交网页 HTML。可同时提交约150字中文 summary；它会在预检阶段经过与 submit_agent_summaries 相同的质量检查，并在确认入库后随条文一并嵌入。未提交时不会自动生成，入库结果会提示后续补写。 |
| `pending_wiki_updates(offset=0, limit=30)` | 读 | 拉取服务器已算好的「待处理综合页更新」清单——最近深索/新增的文献可能影响哪些既有 wiki 页。深索一批文献后、或想主动维护 wiki 时**先调它**，直接拿到受影响页清单（无需自己对每篇跑 propose_wiki_updates），再逐页处理；有 next_offset 时必须继续翻页，直到全部清零。 |
| `read_project_memory(scope=core, part=1, space?)` | 读 | 读用户的**项目记忆**。它是换任何 AI 助手都共享的本地文件，按四类分区存放：项目记忆.md（长期偏好/固定规则/当前在做/各主题一行状态）、工具经验/<子域>.md（与研究题目无关的作业经验，一子域一文件）、主题档案/<主题名>.md（某一个研究主题的结论与待核项）、变更日志.md（流水账）。**每次任务开工前必须先调用一次本工具**（默认 scope="core"）；在此之前，服务器会拒绝其他 PaperPiggy 工具调用。调用一次 scope="core" 即视为已读、立即放行——**主题档案不读也能开工**，这是刻意的：用户要求「旧结论作废、从头重来」时，不取旧主题档案，它就物理上进不了你的上下文。initialize 只内联启动快照，不能替代本次读取。 |
| `append_project_memory(text?, target=core, status?, request_id?, space?)` | 写 | 把一条长期信息追加进项目记忆。**先想清楚写哪一区**——写错地方会被拒绝，不是提醒： · target="core"（默认）：长期偏好、固定规则、已定决策、各主题一行状态。单条 ≤600 字、全文 ≤3 万字，超了写不进去。 · target="tools:<子域>"：与研究题目无关的作业经验（DOCX 生成链、检索方法、某工具的坑）。判据=换个题目还用得上。**一个作业子域一份文件**，子域名照抄 core 视图里的工具经验索引；新子域会查重。光写 target="tools" 也收，但会落进「未归类」等着维护时分流。 · target="topic:<主题名>"：**某一个研究主题**的结论、材料判断、待核项。一个研究主题只有一个档案——新建时会查重，撞了会被退回既有那份。档案不存在则自动新建并写入状态行。 · target="log"：历史流水账（变更日志.md）。 任务产生新的长期信息时结束前必须调用；若也写入了 Agent 自己的 auto memory，必须把同一实质内容同步到这里。纯追加、不覆盖已有内容。 |
| `set_memory_topic_status(topic, status, reason?, space?)` | 写 | 只改某份**主题档案**首部的状态行，不追加正文（改一行不必重发全文）。状态只能是 进行中 / 已完成 / 已作废；建议一并写 reason，日后回看才知道为什么作废。档案不存在时不会顺手新建——建档案请走 append_project_memory(target="topic:<主题名>")，那条路上有查重闸。 |
| `table_create(path, title?, description?, columns, if_revision?, request_id?, space?)` | 写 | 新建或演进一张结构化研究矩阵表（存为 `0_Agent交付物/` 或 `0_Agent资料库/研究表格/` 下的 `*.table.json`）。适合裁判文书编码、跨国制度对比、修法沿革或文献—证据大表，避免大 Markdown 表格反复整表重写。 |
| `table_query(path?, filters?, sort_by?, desc=False, offset=0, limit=100, space?)` | 读 | 查询研究矩阵表：不传 path 时列出当前全部 `.table.json` 清单与行数/revision；传 path 时返回列定义、当前 revision 与筛选排序后的行。 |
| `table_upsert(path, rows, key_column?, if_revision?, allow_external_keys=False, request_id?, space?)` | 写 | 向研究矩阵表批量新增或按主键列更新若干行（只修改涉及行并自动递增 revision，支持 paper_key 库内文献校验与乐观并发锁）。 |
| `table_patch(path, patches, if_revision?, allow_external_keys=False, request_id?, space?)` | 写 | 按 row_id 精确修补研究矩阵表中的局部单元格（如补全待核样本的少数列）。 |
| `table_export(path, format=csv, out_path?, space?)` | 写 | 把结构化研究矩阵表导出为成品文件：csv（带 UTF-8 BOM 方便 Excel 打开）、docx（自动把 paper_key 展开为作者/题名并生成 Word 标准三线表）或 md。 |
| `set_page_override(action=set, key?, page_map?, note?)` | 写 | 设置、查询或清除某篇 PDF 文献的已核准期刊印刷页码覆盖（持久化写入 pagemap_overrides.json，优先级高于自动检测与网络首发标记）。支持逐页映射（{"1": 65, "2": 66}）、固定偏移（{"offset": 64}）或首页锚定（{"start_pdf": 1, "start_printed": 65}）。 |
| `render_source_page(key, pdf_page, dpi=160)` | 读 | 将知识库中某篇 PDF 的指定顺序页渲染为 PNG 图片，返回本机临时图片路径与像素尺寸，供 Agent 读图核验伪文本层、扫描件、图表或期刊印刷页码。纯只读，绝不修改原 PDF。 |
| `compact_project_memory(source=core, target=log, entry_snippets, summary_pointer=, dry_run=False, space?, dst_space?)` | 写 | 受保护的零丢失项目记忆搬迁与压缩：自动对整个记忆目录做全量备份，再把指定条目从源区搬迁至目标区（如 core → log 或 core → topic:<主题名>），并执行字符与条数守恒校验，绝不静默删字。支持 dry_run=true 先预演。 |
| `audit_draft(path, mode=draft, profile=general, custom_rules?)` | 读 | 运行三层学术文稿体检门控（draft_gate），对本地 .docx / .md / .txt 文稿做只读硬体例与正文污染检查：检测 PaperPiggy 内部 key 与跳页链接泄露、Markdown 残留、DOCX 脚注完整性、占位词/作业过程污染及学科体例红线。绝不修改原稿。 |
| `docx_toolkit(action, inputs?, output_path?, docx_path?, md_path?, src_docx?, out_docx?, template_docx?, pdf_path?, out_dir?, pages?, dpi=150, title?, author?, abstract?, keywords?, note_mode=footnote, run_gate=False, gate_profile=general, author_alias=作者, extra_sensitive_terms?, keep_insertions=True, probe_len=16, with_markup=False, prefer=auto, replacements?, target=body, orig_docx?, tracked_docx?, expected_sha256?)` | 写 | 学术 DOCX 全流程工具箱：支持多章节 Markdown 拼接（assemble）、范本样式体检（inspect）、按范本构建带脚注/尾注稿件（build）、四层双盲匿名深清（anonymize）、英文 Word 排版坑清理（clean_en）、选择性接受修订（accept_revisions）、DOCX 导出 PDF（convert_pdf，Word/WPS COM 优先含僵尸进程清理、失败自动降级纯 ASCII 短路径 LibreOffice）、PDF 关键页渲染为 PNG 供视觉复核（render_pdf）、批注五处彻底清理（strip_comments）、安全写入修订痕迹与原文反向重建防篡改验收（track_changes / verify_track_changes）、错位注码移回标点前（move_note_refs）以及导出 PDF 脚注一致性核验（verify_pdf）。所有写操作均输出至新文件，绝不覆盖原稿。 |
| `zotero_live_citations(action, docx_path?, note_kind=footnote, before_docx?, after_docx?, src_docx?, out_docx?, specs?, mapping?, zotero_api?, require_pref=True, strict_verbatim=True, timeout=30.0, raise_on_active_fields=False)` | 写 | Zotero Word 活引注域操作工具（check / export / diff / insert / convert_footnotes / refresh_http / unify_punctuation / unstick）。【重要约束】只读核对（check / export / diff）与温和解堵卡住的 Zotero 弹窗（unstick）随时可用；写入与刷新类操作（insert / convert_footnotes / refresh_http / unify_punctuation）仅在用户明确点名要求操作 Zotero 活引注域时启用，一律写入新的 out_docx 副本、绝不覆盖原稿；refresh_http 全平台支持直连本机运行中的 Zotero 本体 HTTP 接口刷新引注域。 |
| `list_journal_catalogs(discipline?)` | 读 | 查询当前学科各客观期刊目录（三大刊、CLSCI、CSSCI、SSCI、TSSCI 等）的届期版本、官方来源与检查日期，透明核验期刊评价依据。只读。 |
| `list_spaces(include_archived=False)` | 读 | 列出 PaperPiggy 全部工作空间（含当前会话活跃空间、权限策略 kb_policy、目录路径及 4 套一键新建模板）。可在读取项目记忆前调用。 |
| `create_space(space_id, name, template=blank, description?, strict_isolation?)` | 写 | 按内置模板在 spaces/<space_id>/ 下新建一个独立工作空间（含独立记忆、技能、定时任务与交付物，默认不挂载学术库写入权限）。可在读取项目记忆前调用。 |
| `switch_space(space)` | 读 | 切换当前 MCP 会话的活跃空间（仅影响本会话，不影响并发的其他对话或后台定时任务）。切到新空间后若尚未读取该空间记忆，需调用 read_project_memory(space=...) 开闸。 |
| `sync_memory_topic_index(space?, dry_run=False)` | 写 | Tier 1 安全自动整理：比对磁盘 主题档案/ 与 项目记忆.md 索引行，自动备份后幂等补齐漏登主题（兼容「各主题状态」与「各主题档案」标题），绝不删既有行。 |
| `migrate_space_assets(src_space=default, dst_space, memory_snippets?, memory_target=core, summary_pointer=, skills?, tools?, tasks?, outputs?, create_if_missing?, allow_locked=False, allow_shared=False, dry_run=True, confirm=False)` | 写 | Tier 2 受控跨空间原子搬迁：先以 dry_run=true 出具《空间整理建议单》与共享工具/活跃外部定时任务断链预检（策略A默认保护共享工具并锁定被活跃定时任务硬引用的脚本与交付目录），经用户确认后传 dry_run=false, confirm=true 执行双边快照、双边字符守恒记忆搬迁、SHA-256 核对文件归档与失败双边回滚。 |
<!-- TOOLS:END -->

> **信任模型（读—综合—写回闭环）**：agent 能**写**（建页、改页、建互链、标过时），**不能删**。
> 三道护栏：
> 1. **核验版与待审稿分开**——`page_id` 由标题哈希而来，同标题即同页。Agent 更新已核验页的正文、来源或互链时，只写入独立待审稿，不覆盖正式 Markdown、`index.json` 或检索行；原核验版继续显示和检索。用户可在综述页查看逐行正文差异、来源与互链增删，再接受并核验、先编辑或放弃。人工保存但尚未核验的页仍拒绝 Agent 静默覆盖。
> 2. **强制 provenance**——每页带来源 bibkey + 页码 + 模型 + 时间，可一跳回溯原文核对。
> 3. **检索降权**——新鲜综合页同分让位于原始文献；被 `mark_stale` 标脏的页乘性重罚（×0.3）真正沉到真论文之下，三种 `sort` 下一致生效。未配 AI 模型时生成的「证据清单」根本不入检索表。
>
> 4. **版本历史**——每次写入、人工核验和待审处理都自动记一版（装了 git 就用 git，没装则用 `.history/` 快照）。
>    待审事件与当前核验版会明确区分；已发布版本仍可在综述库里查看和回滚。
>
> 删除只由人在网页端综述阅读弹窗点击「删除此综述」（`DELETE /wiki/page/{id}`，**故意不做成 MCP 工具**）。回滚同理。
> 发现旧页被新文献推翻，正确做法是 `mark_stale` 标脏 + 写清理由，而不是抹掉别人的结论。
>
> **规约自动下发**：agent 连上时 MCP `initialize` 会把 `WIKI.md`（综合层结构约定）连同写回纪律一起下发到 agent 的系统提示里——不需要你手动粘贴，也不必让 agent 自己去读文件。

## Resources（agent 可直接读的资源）
| uri | 内容 |
|---|---|
| `localkb://schema` | `WIKI.md` 全文——综合层的结构约定与写回纪律 |
| `localkb://index` | 所有 wiki 页的清单 |
| `localkb://lint` | 当前的体检报告（孤儿页/过时页/断链/缺失概念页） |
| `localkb://memory` | 当前活跃空间的项目记忆 **core 视图**：项目记忆.md（用户是谁 / 偏好 / 已定决策 / 当前在做）+ 工具经验各子域索引（按需展开）+ 主题档案清单（不含主题正文）——换任何 AI 助手都先读这份接上之前的工作；个人体例偏好另存 `写作与体例偏好.md` |
| `localkb://spaces` | PaperPiggy 全部工作空间清单、当前会话活跃空间、权限策略（`kb_policy`）与 4 套内置空间模板（JSON） |
| `localkb://space/<space_id>/memory` | 指定工作空间的 `SPACE.md` 边界说明与项目记忆 **core 视图**（Resource Template，按 `<space_id>` 直读） |
| `localkb://browser` | 专用浏览器实际连接配置（JSON，含 `startup_page` 与 `allow_agent_launch` 授权状态）；只读发现，不启动、不聚焦，工具与自动化不得写死端口 |
| `localkb://page/<id>` | 某一页的 markdown 正文 |

## Prompts（斜杠命令，把 gist 三大操作变成一句话）
| 命令 | 做什么 |
|---|---|
| `/ingest-source key=<论文key>` | 读原文 → 看它影响哪些页 → 逐页更新 → 建互链 → 更新总论页（gist 的 **Ingest**） |
| `/lint-wiki` | 体检并修复：孤儿页补互链、过时页重写、断链清理（gist 的 **Lint**） |
| `/query-and-file question=<问题>` | 回答问题，并把好答案沉淀回 wiki、接进知识图（gist 的 **Query**） |

在 Claude Code 里输入 `/` 即可看到这三个命令。

> 补充：`localkb://page/{id}` 与 `localkb://space/{space_id}/memory` 现以 **resource template** 声明（MCP `resources/templates/list`），
> 支持该方法的客户端可以直接发现并按 id 读任意综合页或指定空间记忆，不必先调 list_wiki。

## 工作流 / 技能：**无需手动安装**

应用会自己把工作流写到「**0_Agent资料库 › 技能**」文件夹里（Agent 页点「打开技能文件夹」即到），
**一个工作流一个 .md、人类可读**，目前出厂 **11 条核心内置工作流**（覆盖构思、综述、初稿、重写、润色、自审、返修、维护与发散）与 **5 条按需扩展工作流**（仅用户明确点名时启用，绝不自动触发；其中 `使用小猪浏览器.md` 跨所有工作空间共享）。个人体例习惯统一写入独立种子文件 `0_Agent资料库/记忆/写作与体例偏好.md`（升级永不覆盖），减少与出厂工作流的升级冲突；交付主题文件夹实行两层分区（主题根只放终稿与 `README.md`，过程日志、核验表、原件备份与渲染检查图统一归入 `过程材料/`）。

| 文件 | 做什么 |
|---|---|
| `论文初稿（少年司法版）.md` | 先完整精读本题核心文献（检索片段、摘要与 SAC 摘要都不算读过），再照 12 篇三大刊的实测结构搭骨架；骨架完成后先提交逐字标题树，并逐章说明回答什么问题、使用什么材料、得出什么判断，用户没有异议就继续起草全文；读取时自动附带《三大刊结构》台账，批量精读、引证核验与定稿前独立校核默认派子代理，正文各章不派；最终成稿交付经检查的 DOCX |
| `综述（少年司法版）.md` | 组织少年司法的理论谱系、概念演进、竞争模式、证据基础、作者内部修正和未决争议（默认派子代理精读与复核，统筹成文不派） |
| `论文初稿（通用暂用版）.md` | 面向其他领域的论文初稿与施工蓝图：含方法路线诊断、去领域化视野放开、三张材料表与十条禁区，并明确提示“尚未经过其他部门法训练验证” |
| `综述.md` | 处理少年司法以外的一般综述；迭代检索、逐篇深读、区分规范与实证证据，并保留可回溯引注 |
| `维护综述库.md` | 用户提到维护就全量审查模板、索引、深索、摘要、记忆容量与 Wiki；简单事项直接处理，真实决策再询问，复核后全面总结 |
| `跨学科发散与补文献.md` | 打开理论视野、跨学科找框架并按来源分层推荐库外文献 |
| `论文构思与大纲.md` | 收到零散笔记或初步构想时先确认任务边界，定向核验关键前提，交付比较方案与逐章大纲，不擅自续写全文 |
| `重新起草（用户大纲优先）.md` | 任务级覆盖层：用户已定详细大纲时结构指标降为参考；要求推倒重写时走零继承与先核验引证的工序倒置 |
| `论文文字润色.md` | 观点已定后的逐段打磨：默认双版本交付（最小改动书面化 / 逻辑框架优化），跟稿比对改动防旧稿倒灌 |
| `投稿前作者自审.md` | 定稿至外投前的作者视角对抗性自审：干净上下文独立核查＋运行 `audit_draft` 体检门控＋声称与证据一致性核验 |
| `论文外审返修.md` | 外审修回六步闭环：内存只读接受修订审读原稿、选择性处理修订、版式对齐、答复汇总与四层双盲匿名深清 |

另附 **5 条按需扩展工作流**（仅明确点名启用）：`期刊审稿意见.md`（审稿人角色）、`实证统计与学术图表.md`（双轨出版制图与统计核验）、`AI插Zotero引注.md`（全平台直连 Zotero 本体活域引注闭环，严禁在普通写稿时自动启用）、`生成Zotero导入题录.md`（只读预检硬闸＋事务建题录脚本）与 **跨空间共享的 `使用小猪浏览器.md`**（操控已绑定专用浏览器代办网页检索与核验，严守验证码人工交接红线）。`list_workflows` 会按工作流顶部元数据自动发现并分组，新增自建工作流时直接新建 `.md` 即可，无需改动 `说明.md`（若自行维护 `自定义工作流索引.md`，系统也会自动跳过而不覆盖）。

旧版 `写论文与综述.md` 会安全迁入 `综述.md`：未修改的出厂文件自动升级；用户改过的旧文件会改名保留，
供你决定并入通用综述或通用初稿，不会删除或覆盖你的内容。

MCP 一接上，agent 在 `initialize` 时就会收到这个技能目录的路径，自己去读——**你不用复制任何文件夹，
也不用往 `.claude/skills/` 里装东西**。（早期版本发过一个 `skills/localkb-paper` 技能包，已废弃：
它和应用内置的工作流是同一条流水线的两份事实源，只会打架。）

想改成自己的习惯，或新增一条属于你的工作流？直接编辑 / 新建那个 `.md` 就行——让 AI 助手帮你改也可以。
这些工作流都依赖 localkb MCP server，请先按下文完成 MCP 接入。

---

## Claude Code 接入

> 下面路径中的 `<你的PaperPiggy目录>` 是占位符（勿照抄，用 Agent 页的真实命令）。

**方式 A（命令行，推荐）**——在任意 Claude Code 会话里运行：
```
claude mcp add localkb -- "<你的PaperPiggy目录>\python\pythonw.exe" "<你的PaperPiggy目录>\app\mcp_server.py"
```
加 `--scope user` 可让所有项目都能用；不加则只在当前项目。

**方式 B（项目级 `.mcp.json`）**——在工作区根目录建 `.mcp.json`：
```json
{
  "mcpServers": {
    "localkb": {
      "command": "<你的PaperPiggy目录>\\python\\pythonw.exe",
      "args": ["<你的PaperPiggy目录>\\app\\mcp_server.py"]
    }
  }
}
```

加好后：**新开一个 Claude Code 会话** → 输入 `/mcp` 应能看到 `localkb`（工具数见上表）。
之后可以直接对话「帮我查库里关于社会观护的权威文献」，Claude 会自动调用 `search_localkb`。
更进一步，试试 `/ingest-source`：它会读完一篇原文、找出受影响的综述页、逐页更新并建好互链——
这正是 gist 说的「LLM 做掉所有 bookkeeping」。

---

## Codex 接入

编辑 `~/.codex/config.toml`，加（路径同样是占位符，勿照抄，用 Agent 页真实命令）：
```toml
[mcp_servers.localkb]
command = "<你的PaperPiggy目录>\\python\\pythonw.exe"
args = ["<你的PaperPiggy目录>\\app\\mcp_server.py"]
```

---

## T3 Code 全局接入

打开 PaperPiggy 应用 →「Agent」页 → 切换到 **T3 Code（全局）** 选项卡，复制已填好本机真实路径的提示词，在 T3 Code 任意对话窗口（默认或完全权限模式）中发送即可。T3 Code 会调用官方内置工具 `t3_mcp_server_update`（不传 `projectId`）写入全局 MCP 注册表（无需手动编辑 `~/.t3/userdata/settings.json`），新开线程后即可在所有项目、无项目会话以及 Claude / Codex / Antigravity 等所有模型与账号下直接使用。

---

## 说明
- **默认使用 `pythonw.exe`（无终端黑窗）与异常日志**：Windows 下接入命令默认统一使用 `python\pythonw.exe`，避免拉起 MCP 时弹出控制台黑窗；启动失败、无标准输入输出管道或通道中断等异常会自动记录至 `data/logs/mcp_server.log` 便于排查。仅在极少数不支持无窗子进程管道的宿主环境下，再尝试改用同目录 `python.exe`。
- **跨目录全局调用的规则一致性**：MCP 握手 `initialize` 已内置出厂高优先级通用规则（项目记忆闸门、工作流路由、写作不自我设限、收稿先确认、查法条三步顺序与专用浏览器授权口径）。如果你在安装根目录自定义修改了 `AGENTS.md`，MCP 会自动检测并在握手说明与 `read_project_memory(scope="core")` 中提示新会话优先读取，避免在非安装目录会话中丢失个人规则。
- MCP server 是**瘦客户端**：它调用 LocalKB 的 HTTP 服务（127.0.0.1:8770），服务没起会自动拉起（首次加载模型约 30-60s）。
- **同一台机器上并存多份 PaperPiggy 时（正式安装 / 竞赛包 / 演示包），别照抄上面的 `localkb` 和 8770。**
  换过端口的那一份，Agent 页给出的命令会自动变成
  `claude mcp add localkb-<端口> --env LOCALKB_PORT=<端口> -- …` —— server 名与端口一起带上，
  两份才不会互相覆盖，也不会连错后端（mcp_server 是瘦客户端，不带 env 就默认去连 8770 那一份）。
  接上之后，agent 在 `initialize` 里会收到「本次连接的是哪一份库」（名称 / 服务地址 / 数据目录），
  自己认得出该往哪儿读写。**一律复制 Agent 页上的真实命令，不要手改。**
- 中文查询、结果全部 UTF-8，日志走 stderr 不干扰协议。
- 当前正在运行的 Claude Code 会话**无法热加载**新 MCP——配好后要新开会话才生效。
- **非 MCP 生态**（自写脚本、LangChain、别家 agent 框架）可直接调 HTTP：OpenAPI 交互文档在
  <http://127.0.0.1:8770/docs>（服务运行时可开）。
- **CLI 定位**：`localkb.py` 仅覆盖检索/建库/状态三件事，完整能力（读原文、wiki 维护、引注核验等）走 MCP。
- MCP 会按客户端在 `initialize` 中请求的版本协商：支持 `2024-11-05`、`2025-03-26`、
  `2025-06-18` 与 `2025-11-25`。前两版只返回标准文本；后两版为适合程序化处理的工具附带 `structuredContent`、`outputSchema`
  和读写注解。`read_source` 的原文始终只走标准文本通道，避免部分客户端只显示结构化元数据而遮蔽正文。
