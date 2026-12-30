// 本地知识库 · 前端逻辑（原生 JS，零依赖，离线）
(function () {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => document.querySelectorAll(s);

  function ic(name, cls) {
    return typeof window !== "undefined" && typeof window.ppIcon === "function"
      ? window.ppIcon(name, cls || "")
      : "";
  }

  // 应用内对话框：替代浏览器原生确认/提示框（原生框会突兀地显示本地服务地址）。
  // 多处异步任务可能同时报错，所以统一排队，避免后一条覆盖前一条；队列清空后恢复原焦点。
  const _uiDialogQueue = [];
  let _uiDialogActive = false, _uiDialogRestore = null;

  function _drainUiDialogs() {
    if (_uiDialogActive || !_uiDialogQueue.length) return;
    _uiDialogActive = true;
    const task = _uiDialogQueue.shift();
    const { message, opts, notice, resolve } = task;
    const m = $("#confirm-modal"), ok = $("#confirm-ok"), cancel = $("#confirm-cancel");
    if (!m || !ok || !cancel) {
      _uiDialogActive = false;
      resolve(notice);
      queueMicrotask(_drainUiDialogs);
      return;
    }
    $("#confirm-title").textContent = opts.title || (notice ? "提示" : "请确认");
    $("#confirm-msg").textContent = message || "";
    ok.textContent = opts.okText || "确定";
    cancel.textContent = opts.cancelText || "取消";
    ok.className = opts.danger ? "danger-btn" : "";
    cancel.hidden = notice;
    m.setAttribute("role", "dialog");
    m.setAttribute("aria-modal", "true");
    m.hidden = false;
    let finished = false;
    const done = (v) => {
      if (finished) return;
      finished = true;
      m.hidden = true;
      cancel.hidden = false;
      ok.className = "";
      ok.removeEventListener("click", onOk);
      cancel.removeEventListener("click", onCancel);
      m.removeEventListener("mousedown", onBackdrop);
      document.removeEventListener("keydown", onKey, true);
      _uiDialogActive = false;
      resolve(v);
      if (_uiDialogQueue.length) {
        queueMicrotask(_drainUiDialogs);
      } else {
        const target = _uiDialogRestore;
        _uiDialogRestore = null;
        if (target && target.isConnected && !target.disabled) setTimeout(() => target.focus(), 0);
      }
    };
    const onOk = () => done(true);
    const onCancel = () => done(false);
    const onBackdrop = (e) => { if (e.target === m) done(notice); };
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); if (typeof e.stopImmediatePropagation === "function") e.stopImmediatePropagation(); done(notice); }
      else if (e.key === "Enter") {
        e.preventDefault(); e.stopPropagation();
        if (notice) done(true);
        else {
          const ae = document.activeElement;
          done(ae === cancel ? false : ae === ok ? true : !opts.danger);
        }
      } else if (e.key === "Tab") {
        const focusable = notice ? [ok] : [cancel, ok];
        const i = focusable.indexOf(document.activeElement);
        e.preventDefault();
        focusable[(i + (e.shiftKey ? -1 : 1) + focusable.length) % focusable.length].focus();
      }
    };
    ok.addEventListener("click", onOk);
    cancel.addEventListener("click", onCancel);
    m.addEventListener("mousedown", onBackdrop);
    document.addEventListener("keydown", onKey, true);
    // 危险操作默认聚焦「取消」，防止手快连敲 Enter 误删；普通提示只有确定按钮。
    setTimeout(() => (notice ? ok : opts.danger ? cancel : ok).focus(), 0);
  }

  function _uiDialog(message, opts, notice) {
    return new Promise((resolve) => {
      if (!_uiDialogActive && !_uiDialogQueue.length) _uiDialogRestore = document.activeElement;
      _uiDialogQueue.push({ message, opts: opts || {}, notice, resolve });
      _drainUiDialogs();
    });
  }

  function uiConfirm(message, opts = {}) { return _uiDialog(message, opts, false); }
  function uiNotice(message, opts = {}) { return _uiDialog(message, opts, true); }

  // 前端错误自动上报到后端 logs/errors.log（方便测试时反馈问题）
  const reportErr = (msg, ctx) => {
    try {
      fetch("/log", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ level: "error", msg: String(msg || ""), ctx: ctx || "" }) });
    } catch (_) {}
  };
  window.addEventListener("error", (e) =>
    reportErr((e.message || "") + " @ " + (e.filename || "") + ":" + (e.lineno || ""), "window.onerror"));
  window.addEventListener("unhandledrejection", (e) =>
    reportErr((e.reason && (e.reason.stack || e.reason.message)) || e.reason, "unhandledrejection"));

  // 与后端 llm.py 对齐的服务商预设
  const PROVIDERS = {
    deepseek:    { base: "https://api.deepseek.com/v1",          model: "deepseek-chat",   keyurl: "https://platform.deepseek.com/api_keys" },
    siliconflow: { base: "https://api.siliconflow.cn/v1",        model: "Qwen/Qwen3-8B",   keyurl: "https://cloud.siliconflow.cn/account/ak" },
    kimi:        { base: "https://api.moonshot.cn/v1",           model: "moonshot-v1-32k",         keyurl: "https://platform.moonshot.cn/console/api-keys" },
    zhipu:       { base: "https://open.bigmodel.cn/api/paas/v4", model: "glm-4-plus",              keyurl: "https://bigmodel.cn/usercenter/proj-mgmt/apikeys" },
    openai:      { base: "https://api.openai.com/v1",            model: "gpt-4o",                  keyurl: "https://platform.openai.com/api-keys" },
    custom:      { base: "",                                     model: "",                        keyurl: "" },
  };
  const PROVIDER_NAMES = { deepseek: "DeepSeek", siliconflow: "硅基流动", kimi: "Kimi(月之暗面)", zhipu: "智谱AI", openai: "OpenAI", custom: "自定义(OpenAI兼容)" };
  // rank → 语义色令牌（数字越小越权威；随主题与明暗模式自动重绘）
  const TIER_COLOR = {
    0: "var(--tier-auth)",
    1: "var(--tier-top)",
    2: "var(--tier-core)",
    3: "var(--tier-core)",
    4: "var(--tier-normal)",
    5: "var(--tier-normal)",
    6: "var(--tier-normal)",
  };
  // 甜甜圈/柱状用的语义调色板
  const PALETTE = [
    "var(--accent)", "var(--ok)", "var(--info)", "var(--purple)", "var(--warn)",
    "var(--tier-auth)", "var(--tier-top)", "var(--tier-core)", "var(--muted)", "var(--graph-concept)",
  ];

  const esc = (s) => (s || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const num = (n) => (n == null ? "0" : Number(n).toLocaleString("zh-CN"));
  const hasFulltext = (x) => !!(x && (x.has_fulltext != null ? x.has_fulltext : x.has_pdf));
  const withFulltext = (x) => Number((x && (x.with_fulltext != null ? x.with_fulltext : x.with_pdf)) || 0);
  const noFulltext = (x) => Number((x && (x.no_fulltext != null ? x.no_fulltext : x.no_pdf)) || 0);
  const fulltextLabel = (x) => ({ pdf: "PDF", epub: "EPUB", docx: "DOCX", markdown: "Markdown", txt: "TXT" }[
    String((x && x.fulltext_format) || "").toLowerCase()
  ] || "全文");

  // 全局浮层提示（右下角，自动消失）——用于跨页通知（如深索完成），不依赖当前所在 tab
  let _toastTimer = null;
  function flashToast(msg) {
    let el = $("#ui-toast");
    if (!el) { el = document.createElement("div"); el.id = "ui-toast"; el.className = "ui-toast"; document.body.appendChild(el); }
    el.textContent = msg; el.classList.add("show");
    clearTimeout(_toastTimer);
    _toastTimer = setTimeout(() => el.classList.remove("show"), 4000);
  }

  // BF11：jget 也要读后端人话（detail/error/msg），之前只修了 jpost，jget 仍吞成「/path 500」
  async function jget(url) {
    const r = await fetch(url);
    if (!r.ok) {
      let j = null; try { j = await r.json(); } catch (e) {}
      throw new Error((j && (j.detail || j.error || j.msg)) || (url + " " + r.status));
    }
    return r.json();
  }
  async function jpost(url, body) {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    let j = null; try { j = await r.json(); } catch (e) {}
    // A7：后端把「人话」错误常放在 msg（如「请先完全退出 Zotero」）——一并读取，别再吞成「/path 400」
    if (!r.ok) throw new Error((j && (j.detail || j.error || j.msg)) || (url + " " + r.status));
    return j;
  }
  // BF12：PATCH/DELETE 等任意方法的统一封装——错误解析同 jpost，别再用裸 fetch 静默吞掉 4xx 原因
  async function jsend(url, method, body) {
    const r = await fetch(url, { method, headers: { "Content-Type": "application/json" },
      body: body != null ? JSON.stringify(body) : undefined });
    let j = null; try { j = await r.json(); } catch (e) {}
    if (!r.ok) throw new Error((j && (j.detail || j.error || j.msg)) || (url + " " + r.status));
    return j;
  }

  // R14：localStorage 可能被写坏，JSON.parse 无兜底会连锁抛错。统一走 safeParse。
  const safeParse = (s, fb) => { try { const v = JSON.parse(s); return v == null ? fb : v; } catch (e) { return fb; } };

  // K3（副本#4/#5）：已填 key 用掩码「••••••1234」显示，让用户一眼知道填过了；后端只回末4位，绝不回明文
  const maskKey = (last4) => (last4 ? "••••••" + String(last4) : "");

  // 内联输入弹层（替代浏览器 prompt() 的终端风格弹框）。返回 Promise<string|null>。
  function askText(title, defaultVal, placeholder) {
    return new Promise((resolve) => {
      const ov = document.createElement("div");
      ov.className = "ask-overlay";
      ov.innerHTML =
        `<div class="ask-box"><div class="ask-title">${esc(title || "请输入")}</div>` +
        `<input class="ask-input" type="text" value="${esc(defaultVal || "")}" placeholder="${esc(placeholder || "")}" />` +
        `<div class="ask-btns"><button class="ghost ask-cancel">取消</button><button class="primary-btn ask-ok">确定</button></div></div>`;
      document.body.appendChild(ov);
      const inp = ov.querySelector(".ask-input");
      inp.focus(); inp.select();
      const done = (v) => { ov.remove(); resolve(v); };
      ov.querySelector(".ask-ok").addEventListener("click", () => done(inp.value.trim() || null));
      ov.querySelector(".ask-cancel").addEventListener("click", () => done(null));
      ov.addEventListener("click", (e) => { if (e.target === ov) done(null); });
      inp.addEventListener("keydown", (e) => { if (e.key === "Enter") done(inp.value.trim() || null); if (e.key === "Escape") done(null); });
    });
  }

  // ── 数据源（zotero | folder）全局态：未加载前保守当 zotero，避免误隐藏/误挂拖拽 ──
  const APP = { source: "zotero", folderDir: "", metaReady: false, srcLoaded: false };
  async function ensureSource() {
    if (APP.srcLoaded) return APP.source;
    try {
      const d = await jget("/setup/detect");
      APP.source = d.source === "folder" ? "folder" : "zotero";
      APP.folderDir = d.folder_dir || ""; APP.metaReady = !!d.meta_ready;
      APP.importOnlyPdf = !!d.import_only_pdf;
    } catch (e) { /* 保守留 zotero */ }
    APP.srcLoaded = true;
    applySourceCopy();
    return APP.source;
  }
  // 文件夹模式下把 Zotero 字样替换成文件夹措辞（纯文案 patch）
  function applySourceCopy() {
    if (APP.source !== "folder") return;
    const sub = document.querySelector(".wizard-sub");
    if (sub) sub.textContent = "把文件夹里的全文文件建成可检索、可供 Agent 精读的本地知识库。支持 PDF、EPUB、DOCX、Markdown、TXT，核心数据保存在本机。";
    const bt = $("#btn-build");
    if (bt) bt.title = "放入新全文文件后，点击即可在后台增量更新，也可以直接拖入窗口入库。如需定时自动更新，可在「设置」中开启。";
  }

  // ── 顶栏状态 pill（读 /health：mode=null|light|full）+ 常驻进度条（读 /index/status）──
  let lastIdxStatus = null;
  let wasDeepBusy = false;
  let wasBackfilling = false;   // 追踪「生成检索摘要」后台任务，结束时刷新列表/徽标
  let lastDeepDone = -1, lastExtractSig = "";   // 深索/提取状态变化 → 非破坏式刷新浏览徽标
  let lastRev = null;   // 库修订号（/health.rev，分域 lib/wiki/agent）：某域变了=该域有改动，静默刷当前可见页（连点都不用）
  async function poll() {
    const s = $("#status");
    let h = null, st = null;
    try { h = await jget("/health"); } catch (e) {}
    try { st = await jget("/index/status"); } catch (e) {}
    // BF14：/health 失败早退时清掉 wasDeepBusy，防止后端重启后误弹一次「深索完成」
    if (!h) { s.textContent = "服务未连接"; s.className = "status err"; hideProgress(); wasDeepBusy = false; return; }
    // 库修订感知（连点都不用）：库/综述/交付物任一变化 → 静默刷「真变了的那一域对应的可见页」，
    // 捕捉「外部 MCP agent 改库/写综述、纯新增入库」这类 /index/status 无信号、原本要手点🔄或重开才见的变化。
    // 分域比对：只刷真变了的那一域的可见页，避免跨域误刷（如浏览页看列表时 agent 写综述把列表刷跳）。
    const rev = h.rev;
    if (rev) {
      if (lastRev) {
        if (rev.lib !== lastRev.lib) {          // 入库 / 去重 → 库总览、浏览、Agent 深索卡
          if (dashLoaded && !$("#panel-dashboard").hidden) loadDashboard("silent");
          if (browseLoaded && !$("#panel-browse").hidden) refreshBrowse();
          if (agentLoaded && !$("#panel-agent").hidden) loadAgentDeep();
        }
        if (rev.wiki !== lastRev.wiki) {        // 综述写回（agent/用户）→ 综述库、库总览体检角标
          if (wikiLoaded && !$("#panel-wiki").hidden) loadWikiList("silent");
          if (dashLoaded && !$("#panel-dashboard").hidden) loadDashboard("silent");
        }
        if (rev.agent !== lastRev.agent) {      // 交付物 / 定时任务新增 → Agent 页两张卡
          if (agentLoaded && !$("#panel-agent").hidden) { loadAgentTasks(); loadAgentOutputs(); }
        }
      }
      lastRev = rev;
    }
    // 顶栏状态统一用「已深索 x/y 篇」口径（F47）：y=有PDF可深索的篇数，x=已深索数。
    // 全应用只保留「已深索/未深索」一套说法，去掉「词法就绪/全文就绪」等黑话。
    const papers = h.papers != null ? h.papers : h.n;
    const stage = st ? (st.stage || "") : "";
    renderBackupRuntime(h.backup);
    if (h.backup && h.backup.running) {
      const p = h.backup.total ? ` ${num(h.backup.done || 0)}/${num(h.backup.total)}` : "";
      s.textContent = (h.backup.stage || "后台备份中") + p + "…";
      s.title = h.backup.kind === "restore"
        ? "正在恢复数据；为保护完整性，恢复不能中途停止。"
        : "备份正在后台执行；可到「设置 → 数据与维护 → 备份与恢复」查看或停止。";
      s.className = "status warn";
    }
    else if (h.building) {
      s.textContent = (stage === "deep") ? "深索中…" : (stage === "folder") ? "读取题录中…" : "索引中…";
      s.title = "知识库维护任务正在运行。";
      s.className = "status warn";
    }
    else if (!h.mode) { s.textContent = "未建库"; s.title = "知识库尚未建立。"; s.className = "status warn"; }
    else {
      const withPdf = withFulltext(st);
      const deep = st ? (st.deep_done || 0) : 0;
      if (withPdf > 0) {
        s.textContent = `已深索 ${num(deep)}/${num(withPdf)} 篇`;
        s.title = `共 ${num(papers)} 篇文献；${num(withPdf)} 篇有全文附件可深索，已深索 ${num(deep)} 篇（可精读并回溯原文位置）` + sacText(st);
      } else {
        s.textContent = `已索引 ${num(papers)} 篇`;
        s.title = `${num(papers)} 篇题录可检索（暂无全文附件可深索）`;
      }
      s.className = "status ok";
    }
    // 进度条：语义嵌入未完 / 深索进行中时常驻，完成自动消失
    if (st) {
      lastIdxStatus = st;
      updateProgress(st);
      // 深索从「进行中」跳到「结束」的那一刻，静默刷新一次库总览，让进度卡反映最新结果
      const deepBusyNow = st.building && st.stage === "deep";
      if (wasDeepBusy && !deepBusyNow) {
        if (dashLoaded) loadDashboard("silent");
        // B4：若正在「浏览」页且已加载，静默刷新列表与分类，否则卡片仍显示「未深索」误导重复触发
        if (browseLoaded && !$("#panel-browse").hidden) { loadPapers(); loadKbCats(); }
        if (agentLoaded && !$("#panel-agent").hidden) loadAgentDeep();   // Agent 页深索卡同步（与 dashboard/browse 对称）
        // BF14+：结束≠成功。**只有拿到 rc===0 的阳性证据才报完成**；rc 非0/未知(null)一律按「中断」。
        // （深索失败后 rc 会被紧接着的其它构建重置成 null/0——后端已加排空守卫防覆写，这里再兜一层：
        //   宁可提示用户去核验，也绝不谎报「已入库」。）
        if (st.cancelled) flashToast("已停止深索，已完成部分已保存。");
        else if (st.rc === 0) flashToast("深索完成，相关文献已可精读到页码。");
        else flashToast("深索已中断，已完成部分已保存，原因见深索详情面板。");
      }
      wasDeepBusy = deepBusyNow;
      // 深索或 PDF 提取分类变化时，非破坏式刷新浏览徽标。
      const _dn = st.deep_done || 0;
      const _extractSig = JSON.stringify(st.extract_status_counts || { legacy: st.deep_no_text || 0 });
      if (_dn !== lastDeepDone || _extractSig !== lastExtractSig) {
        if (browseLoaded && !$("#panel-browse").hidden) refreshBrowseDeepState();
        if (agentLoaded && !$("#panel-agent").hidden) loadAgentDeep();   // Agent 页深索/摘要计数同步
      }
      lastDeepDone = _dn; lastExtractSig = _extractSig;
      // 「生成检索摘要」（第②步）后台任务结束→刷新库总览与浏览列表，让 sac 数字/徽标更新
      const bfNow = !!(st.sac_backfill && st.sac_backfill.running);
      if (wasBackfilling && !bfNow) {
        if (dashLoaded) loadDashboard("silent");
        if (browseLoaded && !$("#panel-browse").hidden) { loadPapers(); loadKbCats(); }
        if (agentLoaded && !$("#panel-agent").hidden) loadAgentDeep();   // Agent 页检索摘要计数同步
        const bmsg = st.sac_backfill && st.sac_backfill.msg;
        if (bmsg) flashToast(bmsg);
      }
      wasBackfilling = bfNow;
    } else { hideProgress(); wasDeepBusy = false; wasBackfilling = false; }   // BF14：status 拉不到时清标记，恢复后不凭旧标记补发迟到 toast
  }
  poll();
  setInterval(() => { if (document.hidden) return; poll(); }, 4000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });

  // 启动遮罩看门狗：后端读取库目录与轻量句柄期间盖住尚不可用的主界面。
  // 盖住 #boot 直到 /health.loading 变 false（后端加载完 / 或本就空库快速返回），再淡出。每 1s 查一次（比 4s 主轮询灵敏）。
  function bootWatch() {
    const el = document.getElementById("boot"); if (!el) return;
    const t0 = Date.now();
    let serverSeen = false;   // /health 至少应答过一次 = 已连上后端
    // 秒数计时独立走客户端 setInterval；即使模型初始化期间 /health 暂时未应答，计时也不会停住。
    const timer = setInterval(() => {
      const sec = Math.round((Date.now() - t0) / 1000);
      const msg = document.getElementById("boot-msg");
      if (msg) msg.textContent = serverSeen
        ? `正在读取知识库目录… 已 ${sec}s`
        : `正在连接本地服务… 已 ${sec}s`;
    }, 1000);
    const done = () => { clearInterval(timer); el.classList.add("gone"); setTimeout(() => { el.hidden = true; }, 500); };
    const tick = async () => {   // 只负责探测「加载完没」，与上面的计时解耦
      let h = null;
      try { h = await jget("/health"); } catch (e) {}
      if (h) serverSeen = true;
      if (h && !h.loading) { done(); if (!uiPrefsLoaded) initUiPrefs(); return; }   // 加载完（loading=false，含未建库/空库快速返回）→ 撤遮罩
      setTimeout(tick, 1000);
    };
    tick();
  }
  bootWatch();

  // 启动时静默检查新版本（默认开，可在 设置→应用→应用更新 关闭）。延后 2.5s 让首屏先加载完；
  // 服务端 10 分钟缓存 + updater 自带重试；失败静默（不弹错），只在有新版时点亮右上角徽标。
  if (localStorage.getItem("localkb.autoUpdateCheck") !== "0") {
    setTimeout(() => { try { checkUpdate(true); } catch (e) {} }, 2500);
  }

  // ── 检索摘要（SAC）覆盖：在每个「深索进度」旁并显「其中 M 篇有检索摘要」+ 补生成入口 ──
  // st 需含 deep_done / sac_done / sac_invalid / sac_missing / sac_backfill。
  // 异常摘要不计完成；只在用户点修复/补生成时才重写并重嵌入。
  function sacFrag(st) {
    if (!st) return "";
    const deep = st.deep_done || 0, sac = st.sac_done || 0;
    const invalid = st.sac_invalid || 0, missing = st.sac_missing == null ? Math.max(0, deep - sac - invalid) : st.sac_missing;
    if (deep <= 0) return "";
    const bf = st.sac_backfill || {};
    const gap = Math.max(0, deep - sac);
    let s = ` · <b>② 检索摘要</b>：已配 <b>${num(sac)}</b>/${num(deep)} 篇`;
    if (bf.running) {
      s += ` <span class="sac-bf-run">${ic("summary")} ${esc(bf.phase || "生成中")} ${num(bf.done || 0)}/${num(bf.total || 0)}…</span>`;
    } else if (gap > 0) {
      const detail = [invalid ? `${num(invalid)} 篇摘要异常` : "", missing ? `${num(missing)} 篇缺失` : ""].filter(Boolean).join("，");
      s += ` <span class="sac-gap">（${detail}，不计完成）</span>`
        + ` <a class="sac-bf-btn" data-act="sac-backfill" role="button" tabindex="0" title="修复异常摘要、补全缺失摘要并重新嵌入。按设置中的自动生成来源处理，只影响这些文献，可在后台运行。">${ic("summary")} 修复 / 补全摘要</a>`;
    } else {
      s += ` ${ic("check")}`;
    }
    return s;
  }
  // 纯文本版（供顶栏 tooltip 等不能放 HTML 的地方）
  function sacText(st) {
    if (!st) return "";
    const deep = st.deep_done || 0, sac = st.sac_done || 0, invalid = st.sac_invalid || 0;
    if (deep <= 0) return "";
    const gap = Math.max(0, deep - sac);
    return `；② 检索摘要有效 ${num(sac)}/${num(deep)} 篇`
      + (invalid > 0 ? `，${num(invalid)} 篇异常` : "")
      + (gap - invalid > 0 ? `，${num(gap - invalid)} 篇缺失` : "");
  }
  let _sacBfBusy = false;
  async function startSacBackfill() {
    if (_sacBfBusy) return;
    const ok = await uiConfirm(
      "将修复未通过质量检查的摘要，为缺失摘要的已深索文献补全摘要，并重新嵌入这些篇目（重新嵌入后才对检索生效）。过程使用「设置 → 建库 → 检索摘要」中选定的自动生成来源，仅处理这些篇目，不影响其余文献，可在后台运行。",
      { title: "修复 / 补全检索摘要？", okText: "开始处理" });
    if (!ok) return;
    _sacBfBusy = true;
    try {
      const r = await jpost("/index/sac_backfill", {});
      if (r && r.ok === false) {
        flashToast(r.msg || (r.need_key ? "请先配置用于自动生成摘要的 AI 服务。" : r.busy ? "已有维护任务在运行，请稍后再试。" : "无法开始补全摘要。"));
      } else if (r && r.started === false) {
        flashToast(r.msg || "无需补全摘要。");
      } else {
        flashToast(`已开始为 ${num((r && r.total) || 0)} 篇生成检索摘要，进度见「检索摘要」。`);
        poll();
      }
    } catch (e) { flashToast("启动生成失败：" + (e.message || e)); }
    finally { _sacBfBusy = false; }
  }
  // 事件委托：任意「🧬 生成检索摘要」入口（多处渲染，用委托免去逐处重复绑定）
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest('[data-act="sac-backfill"]');
    if (b) { e.preventDefault(); startSacBackfill(); }
  });
  // 🔄 手动刷新（委托）：库总览 / 综述库 / 浏览页的整体刷新按钮 —— 不用重开应用即可看到后台或外部 agent 的改动。
  //   （深索/SAC 进度已由 4s 轮询自动走字；这里给「轮询看不见」的变化——纯新增入库、agent 写综述——一个手动出口。）
  document.addEventListener("click", async (e) => {
    const b = e.target.closest && e.target.closest('[data-act^="refresh-"]');
    if (!b) return;
    e.preventDefault();
    if (b.dataset.busy) return;
    const fn = { "refresh-dash": () => loadDashboard("silent"),
                 "refresh-wiki": () => loadWikiList("silent"),
                 "refresh-browse": () => refreshBrowse() }[b.dataset.act];
    if (!fn) return;
    b.dataset.busy = "1"; const oldHtml = b.innerHTML; b.textContent = "刷新中…";
    try { await fn(); b.textContent = "已刷新"; }
    catch (_) { b.textContent = "刷新失败"; }
    setTimeout(() => { b.innerHTML = oldHtml; delete b.dataset.busy; }, 1200);
  });

  // 只读查看某篇的检索摘要（点卡上「摘要有效」）
  async function openSummaryView(key, title) {
    const m = $("#summary-modal"); if (!m) return;
    $("#summary-title").innerHTML = `${ic("summary")} ${esc(title || "检索摘要")}`;
    $("#summary-body").textContent = "读取中…";
    m.hidden = false;
    try {
      const r = await jget("/summary?key=" + encodeURIComponent(key));
      $("#summary-body").textContent = (r && r.has_summary) ? r.summary
        : (r && r.summary_invalid ? `这篇摘要未通过质量检查：${r.summary_error || "内容异常"}。点击卡片上的「摘要异常」即可修复。`
          : "这篇还没有检索摘要，点击卡片上的「摘要缺失」即可生成。");
    } catch (e) { $("#summary-body").textContent = "读取失败：" + (e.message || e); }
  }
  { // 摘要弹窗关闭：按钮 / 点遮罩 / Esc
    const m = $("#summary-modal");
    const close = () => { if (m) m.hidden = true; };
    const cb = $("#summary-close"); if (cb) cb.addEventListener("click", close);
    if (m) m.addEventListener("mousedown", (e) => { if (e.target === m) close(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && m && !m.hidden) close(); });
  }
  // 为某一篇生成检索摘要（点卡上「摘要缺失」）——第②步的单篇版
  async function genSummaryOne(key, badge) {
    const repairing = !!(badge && badge.classList.contains("invalid"));
    const ok = await uiConfirm(
      `将按设置中选定的自动生成来源${repairing ? "重新生成" : "生成"}约 150 字检索摘要，并重新嵌入这一篇以提升语义检索命中率。任务可在后台运行。`,
      { title: repairing ? "修复这篇的异常摘要？" : "为这篇生成检索摘要？", okText: repairing ? "修复" : "生成" });
    if (!ok) return;
    const originalHtml = badge ? badge.innerHTML : `${ic("summary")} 摘要缺失`;
    const restore = () => { if (badge) { badge.innerHTML = originalHtml; badge.style.pointerEvents = ""; } };
    if (badge) { badge.innerHTML = `${ic("clock")} 生成中…`; badge.style.pointerEvents = "none"; }
    try {
      const r = await jpost("/index/sac_backfill", { keys: [key] });
      if (r && r.ok === false) {
        flashToast(r.msg || (r.need_key ? "请先配置用于自动生成摘要的 AI 服务。" : "已有任务在运行，请稍后再试。")); restore();
      } else if (r && r.started === false) {
        flashToast(r.msg || "这篇已有检索摘要。"); restore();
      } else {
        flashToast("已开始为这篇生成检索摘要，完成后自动刷新。"); poll();
      }
    } catch (e) { flashToast("启动失败：" + (e.message || e)); restore(); }
  }

  // ── S 档语义 / F 档深索 进度条 ──
  function hideProgress() { $("#idx-progress").hidden = true; }
  // F7：用近一段进度速率估算剩余时间（约剩 N 分）。key 用于区分深索/语义两条进度，切换时重置。
  let _eta = { key: "", done: 0, t: 0 };
  function estimateEta(key, done, total) {
    const now = Date.now();
    if (_eta.key !== key) { _eta = { key, done, t: now }; return ""; }
    const dDone = done - _eta.done, dt = (now - _eta.t) / 1000;
    if (dt < 8) return "";                       // 采样窗口太短，先不显示，避免抖动
    const rate = dDone / dt;                      // 篇/秒
    _eta = { key, done, t: now };
    if (rate <= 0) return "";
    const remain = Math.max(0, total - done);
    const sec = remain / rate;
    if (sec < 45) return "约剩不到 1 分钟";
    const min = Math.round(sec / 60);
    return min > 90 ? "约剩 " + Math.round(min / 60) + " 小时" : "约剩 " + min + " 分钟";
  }
  function extractCounts(st) {
    const c = (st && st.extract_status_counts) || {};
    const hasStructured = Object.keys(c).length > 0;
    const missing = (c.missing_pdf || 0) + (c.missing_file || 0);
    const invalid = (c.invalid_pdf || 0) + (c.invalid_file || 0);
    const failed = c.ocr_failed || 0, pending = c.ocr_pending || 0;
    return { missing, invalid, failed, pending,
      blocked: hasStructured ? missing + invalid + failed : ((st && st.deep_no_text) || 0) };
  }
  function extractCountsText(st) {
    const x = extractCounts(st), bits = [];
    if (x.pending) bits.push(`${num(x.pending)} 篇待/正在本地 OCR`);
    if (x.missing) bits.push(`${num(x.missing)} 篇附件缺失`);
    if (x.invalid) bits.push(`${num(x.invalid)} 篇全文附件无法读取`);
    if (x.failed) bits.push(`${num(x.failed)} 篇 OCR 未识别`);
    return bits.join("，");
  }
  function extractState(r) { return ((r && r.extract_status) || {}).status || ""; }
  function extractBlocked(r) {
    const s = extractState(r);
    return r && (r.no_text || s === "missing_pdf" || s === "invalid_pdf" || s === "missing_file" || s === "invalid_file" || s === "ocr_failed");
  }
  function updateProgress(st) {
    const bar = $("#idx-progress");
    const papers = st.papers || 0, meta = st.meta_done || 0;
    const withPdf = withFulltext(st), deep = st.deep_done || 0;
    const stage = st.stage || "";
    // F4：仅 building 且 stage==="deep" 才算「深索中」（增量更新 all / 队列空时不误报）
    const deepBusy = st.building && stage === "deep";
    const semanticPending = papers > 0 && meta < papers;
    const qPending = st.queue_pending || 0;   // F10：自动深索队列积压（加入分类触发）
    let done, total, txt;
    // F4：只在 stage==="deep" 时才叫「深索中」——增量更新(stage=all)/队列空闲时不再误报「深索中 0%」
    if (deepBusy) {
      // 深索（把有全文附件的文献拆成可检索的小段）
      const blocked = extractCounts(st).blocked;
      if (withPdf > 0 && (deep + blocked) >= withPdf) {
        // 可处理正文已嵌完，其余是明确的附件/OCR失败终态；整库深索还有最后一步：
        // 重建 bm25 检索索引 + 印刷页码映射（20 多万块，分词+建索引要好几分钟）。
        // 这期间深索计数已到顶，若仍显示「深索中 1388/1398 · 99%」会让人误以为卡死——
        // 明确告诉用户在收尾（用户 2026-07-15 反馈「卡在 99% 不动」，实为此阶段）。
        done = 1; total = 1;
        txt = `深索已完成，正在重建检索索引（收尾中，请稍候）`;
      } else {
        done = deep; total = withPdf || 1;
        const eta = estimateEta("deep", deep, withPdf || 0);
        txt = `深索中… ${num(deep)}/${num(withPdf)}` + (qPending ? ` · 另 ${num(qPending)} 篇排队` : "") + (eta ? ` · ${eta}` : "");
      }
    } else if (semanticPending && st.building) {
      // 语义层提质（**正在跑**才画动进度条）
      done = meta; total = papers || 1;
      txt = `正在提升检索质量… ${num(meta)}/${num(papers)}`;
    } else if (semanticPending) {
      // meta<papers 但没有构建在跑 = 上次语义嵌入中途崩了/被中断，进度冻结在此。
      // 不再画会动的假进度条（否则永远卡着谎报「正在提升」）；给静态诚实提示 + 续跑入口。
      const pct = Math.max(0, Math.min(100, Math.round((meta / (papers || 1)) * 100)));
      $("#idx-progress-fill").style.width = pct + "%";
      $("#idx-progress-txt").textContent =
        `语义索引尚未建完 ${num(meta)}/${num(papers)}（上次中断）· 点击顶栏「手动更新知识库」继续`;
      bar.hidden = false; return;
    } else if (qPending > 0) {
      // 有文献排队等待深索、但深索尚未开跑（防抖窗口 / 等其它构建让出锁）
      $("#idx-progress-fill").style.width = "100%";
      $("#idx-progress-txt").textContent = `${num(qPending)} 篇排队等待深索…`;
      bar.hidden = false; return;
    } else {
      hideProgress(); return;
    }
    const pct = Math.max(0, Math.min(100, Math.round((done / total) * 100)));
    $("#idx-progress-fill").style.width = pct + "%";
    $("#idx-progress-txt").textContent = `${txt} · ${pct}%`;
    bar.hidden = false;
  }

  // ── K1（副本#9）：深索详情面板——轮询 /index/queue，暂停/继续 /index/deep/pause ──
  const DP = { open: false, iv: null, paused: false };
  function _etaText(sec) {
    if (sec == null || sec <= 0) return "";
    if (sec < 45) return "约剩不到 1 分钟";
    const min = Math.round(sec / 60);
    return min > 90 ? "约剩 " + Math.round(min / 60) + " 小时" : "约剩 " + min + " 分钟";
  }
  async function deepPanelPoll() {
    if (!DP.open) return;
    try {
      const q = await jget("/index/queue");
      DP.paused = !!q.paused;
      const deep = q.deep_done || 0, withPdf = withFulltext(q);
      const pending = q.pending || 0, inflight = q.in_flight || 0;
      const building = !!q.building, stage = q.stage || "";
      const xc = extractCounts(q);
      const undeep = Math.max(0, withPdf - deep - xc.blocked);
      // BF31：整库深索以后端 /index/queue 的 bulk 字段为准（队列批次也可能瞬时 inflight=0，旧推断会误报「整库」）；
      // 旧后端没有 bulk 字段（undefined）时回退旧推断，保持兼容
      const bulkDeep = building && stage === "deep" &&
        (q.bulk === true || (q.bulk === undefined && inflight === 0 && pending === 0));
      const queueActive = inflight > 0 || pending > 0;
      // F4：分「整库深索中 / 队列进行中 / 空闲」三态，空闲不再假显示「深索中」，无可暂停对象时藏起暂停按钮
      let stat, eta = _etaText(q.eta_seconds), listEmpty;
      if (bulkDeep) {
        if (withPdf > 0 && (deep + xc.blocked) >= withPdf) {
          // 可处理正文已嵌完——整库深索进入最后的「重建检索索引」阶段。
          // 别再显示冻住的 1388/1398，明说在收尾（同 updateProgress 的处理）。
          stat = `正文提取已完成，正在重建检索索引与页码映射（耗时约数分钟），请稍候…`;
          listEmpty = "正在重建检索索引，完成后整库深索即结束";
        } else {
          stat = `正在整库深索：已深索 <b>${num(deep)}</b> / ${num(withPdf)} 篇`;
          listEmpty = "正在整库深索，当前批次完成后会自动继续下一批";
        }
      } else if (queueActive) {
        // BF31：点明队列态只深索用户点选/排队的那些，别让人误以为在整库深索
        stat = `已深索 <b>${num(deep)}</b> / ${num(withPdf)} 篇 · 队列剩余 <b>${num(pending)}</b> 篇`
          + (inflight ? ` · 正在处理 ${num(inflight)} 篇` : "")
          + `（仅处理你勾选或排队的文献）`;
        listEmpty = DP.paused ? "已暂停，暂无正在深索的文献" : "暂无正在深索的文献";
      } else {
        stat = `深索队列已空 · ` + (undeep > 0
          ? `待深索 <b>${num(undeep)}</b> 篇（可在「文献」页勾选后深索）`
          : `全部全文附件已深索 ${ic("check")}`);
        const issueText = extractCountsText(q);
        if (issueText) stat += ` · ${issueText}`;
        if (xc.blocked > 0) stat += ` · <a href="#" id="dp-retry-nt" title="修复全文附件后，清除失败状态与旧产物以便重试">${ic("refresh")} 重试 ${num(xc.blocked)} 篇提取失败文献</a>`;
        listEmpty = "暂无正在深索的文献"; eta = "";
      }
      $("#dp-stat").innerHTML = stat + sacFrag(q);
      const rnt = $("#dp-retry-nt");
      if (rnt) rnt.addEventListener("click", async (ev) => {
        ev.preventDefault();
        if (!(await uiConfirm("将清除附件缺失、无法读取或 OCR 未识别文献的失败记录与旧提取产物，不会改动原文件。请先确认附件已修复，之后可在「文献」页重新深索。", { title: "重试全文提取失败文献？", okText: "清除并可重试" }))) return;
        try { const r = await jpost("/index/retry_no_text", {}); flashToast(r.msg || `已清除 ${num(r.cleared || 0)} 篇。`); deepPanelPoll(); }
        catch (e) { flashToast("重试失败：" + (e.message || e)); }
      });
      // F4b：队列专属 UI（暂停/继续、「正在深索」列表、已暂停文案）只在真·队列态出现。
      // 整库深索(bulkDeep)走 subprocess、不是队列，即使 /index/queue 瞬时 inflight>0 也不显示队列件，
      // 否则会与「整库深索进行中」并排冒出「暂停 + 队列items/暂无」→ 三态混显（用户 2026-07-15 反馈）。
      const queueUI = queueActive && !bulkDeep;
      $("#dp-eta").textContent = (queueUI && DP.paused)
        ? "已暂停（当前批次完成后停止，剩余队列会保留）"
        : (eta || "");
      const itemsH = $(".dp-items-h"), itemsUl = $("#dp-items");
      if (queueUI) {
        if (itemsH) itemsH.hidden = false;
        if (itemsUl) {
          const items = q.items || [];
          itemsUl.hidden = false;
          itemsUl.innerHTML = items.length
            ? items.map((it) => `<li title="${esc(it.title || it.key || "")}">${esc(it.title || it.key || "（未命名）")}</li>`).join("")
            : `<li class="dp-empty">${listEmpty}</li>`;
        }
      } else {
        // 整库深索 / 空闲：队列列表不适用，连「正在深索」标题一起藏，面板只留 stat(+eta)(+停止整库)
        if (itemsH) itemsH.hidden = true;
        if (itemsUl) { itemsUl.hidden = true; itemsUl.innerHTML = ""; }
      }
      const btn = $("#dp-pause");
      // 仅真·队列态显示暂停/继续；整库与空闲都藏（整库用下面的「停止整库深索」#dp-cancel）
      if (btn) { btn.hidden = !queueUI; btn.textContent = DP.paused ? "继续" : "暂停"; btn.classList.toggle("primary-btn", DP.paused); btn.classList.toggle("ghost", !DP.paused); }
      // 整库深索走 subprocess、不进队列，「暂停」对它无效——给它一个真正的「停止」（终止子进程）
      const cb = $("#dp-cancel");
      if (cb) cb.hidden = !bulkDeep;
    } catch (e) {
      $("#dp-stat").textContent = "读取失败：" + e.message;
    }
  }
  function openDeepPanel() {
    const p = $("#deep-panel"); if (!p) return;
    DP.open = true; p.hidden = false;
    $("#dp-msg").textContent = "";
    deepPanelPoll();
    if (DP.iv) clearInterval(DP.iv);
    DP.iv = setInterval(() => { if (document.hidden) return; deepPanelPoll(); }, 3000);
  }
  function closeDeepPanel() {
    const p = $("#deep-panel"); if (p) p.hidden = true;
    DP.open = false;
    if (DP.iv) { clearInterval(DP.iv); DP.iv = null; }
  }
  function toggleDeepPanel() { DP.open ? closeDeepPanel() : openDeepPanel(); }
  { // 顶栏进度条点击 → 展开/收起深索详情
    const idxp = $("#idx-progress");
    if (idxp) idxp.addEventListener("click", toggleDeepPanel);
    const cl = $("#deep-panel-close"); if (cl) cl.addEventListener("click", closeDeepPanel);
    const pb = $("#dp-pause");
    if (pb) pb.addEventListener("click", async () => {
      pb.disabled = true; $("#dp-msg").textContent = "";
      try {
        const r = await jpost("/index/deep/pause", { paused: !DP.paused });
        DP.paused = !!(r && r.paused);
        $("#dp-msg").textContent = DP.paused ? "已暂停。" : "已继续。";
        deepPanelPoll();
      } catch (e) { $("#dp-msg").textContent = "操作失败：" + e.message; }
      finally { pb.disabled = false; }
    });
    // 停止整库深索：终止子进程。深索是增量的，已完成的篇不会白跑。
    const cb = $("#dp-cancel");
    if (cb) cb.addEventListener("click", async () => {
      if (!(await uiConfirm("已深索完成的文献都会保留，不会丢失。之后可随时继续处理剩余文献。",
            { title: "停止整库深索？", okText: "停止", danger: true }))) return;
      cb.disabled = true; $("#dp-msg").textContent = "正在停止…";
      try {
        await jpost("/build/cancel", {});
        $("#dp-msg").textContent = "已停止，已完成部分已保存，可随时继续。";
        deepPanelPoll();
      } catch (e) { $("#dp-msg").textContent = "停止失败：" + e.message; }
      finally { cb.disabled = false; }
    });
    // 点面板外部关闭（不含进度条本身，避免点进度条时刚开又被关）
    document.addEventListener("click", (e) => {
      if (!DP.open) return;
      const p = $("#deep-panel"), idx = $("#idx-progress");
      if (p && !p.contains(e.target) && idx && !idx.contains(e.target) && !e.target.closest(".dash-deep-detail")) closeDeepPanel();
    });
  }

  // ── tab 切换（泛化：按 data-panel 显隐）──
  // loaded 标志只在「加载成功」后由 loadDashboard/loadBrowse 自己置位；
  // 加载失败则保持 false，切走再切回会自动重试（旧版加载前就置 true，失败后只能刷新整页）。
  let dashLoaded = false, browseLoaded = false, wikiLoaded = false, agentLoaded = false;
  const AGENT_OUTPUT_COLLAPSED_COUNT = 5;
  let agentOutputs = [];
  let agentOutputsExpanded = null;
  let agentSkills = [];
  let agentSkillsExpanded = true;
  let agentHiddenWorkflows = [];
  let agentWorkflowGroups = [];
  let agentUngroupedCollapsed = false;
  let agentSkillsHiddenOpen = false;
  let _wfHideSeq = 0;
  let _wfGroupSeq = 0;
  let _wfDragFilename = "";
  let _wfSuppressClickUntil = 0;
  let _wfGroupModalDraft = [];
  let _wfGroupModalActiveId = "";
  let _wfGroupModalFilter = "";
  const BRAND_GUIDE_TIP_KEY = "localkb.brandGuideTipSeen";
  let brandGuideTipSeen = null; // null=未同步, true=已看过(跨更新永不再弹), false=后端明确未看过
  let uiPrefsLoaded = false;
  let agentTasks = [];
  let agentTasksUnrecognized = [];
  let agentTasksExpanded = false;
  let agentSpaces = [];
  let agentSpaceTemplates = [];
  let agentActiveSpace = "default";
  let agentTasksAllSpaces = false;
  let _spaceModalSelectedTpl = "tech";
  $$(".tab").forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab)));
  const VALID_TABS = new Set(["dashboard", "browse", "agent", "wiki"]);
  // 顶栏页签可拖动排序（用户自定义顺序，存 localStorage，跨会话保留）
  (function wireTabReorder() {
    const nav = document.querySelector("nav.tabs"); if (!nav) return;
    const KEY = "localkb.taborder";
    const tabsOf = () => Array.from(nav.querySelectorAll(".tab"));
    // 恢复已保存的顺序（静默剔除已移除的旧页签如 chat；未在名单里的新页签保持在末尾、原相对顺序）
    try {
      const saved = JSON.parse(localStorage.getItem(KEY) || "null");
      if (Array.isArray(saved) && saved.length) {
        const cleaned = saved.filter((id) => VALID_TABS.has(id));
        const by = {}; tabsOf().forEach((t) => (by[t.dataset.tab] = t));
        cleaned.forEach((id) => { if (by[id]) { nav.appendChild(by[id]); delete by[id]; } });
        if (cleaned.length !== saved.length) {
          localStorage.setItem(KEY, JSON.stringify(tabsOf().map((t) => t.dataset.tab)));
        }
      }
    } catch (e) {}
    const save = () => { try { localStorage.setItem(KEY, JSON.stringify(tabsOf().map((t) => t.dataset.tab))); } catch (e) {} };
    tabsOf().forEach((t) => t.setAttribute("draggable", "true"));
    let drag = null;
    nav.addEventListener("dragstart", (e) => {
      const t = e.target.closest(".tab"); if (!t) return;
      drag = t; t.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      try { e.dataTransfer.setData("text/plain", t.dataset.tab); } catch (_) {}
    });
    nav.addEventListener("dragover", (e) => {
      if (!drag) return; e.preventDefault(); e.dataTransfer.dropEffect = "move";
      const after = (() => {                       // 找光标右侧最近的页签，插到它前面
        let best = { off: -Infinity, el: null };
        tabsOf().filter((t) => t !== drag).forEach((el) => {
          const box = el.getBoundingClientRect();
          const off = e.clientX - box.left - box.width / 2;
          if (off < 0 && off > best.off) best = { off, el };
        });
        return best.el;
      })();
      if (after == null) nav.appendChild(drag);
      else if (after !== drag) nav.insertBefore(drag, after);
    });
    nav.addEventListener("drop", (e) => e.preventDefault());
    nav.addEventListener("dragend", () => { if (drag) { drag.classList.remove("dragging"); drag = null; save(); } });
  })();
  // 通用 tab 切换（顶栏 tab 与代码内跳转共用；已移除或未知 tab 静默回落到 dashboard）
  function switchTab(tab) {
    const target = VALID_TABS.has(tab) ? tab : "dashboard";
    $$(".tab").forEach((x) => x.classList.toggle("active", x.dataset.tab === target));
    $$(".panel").forEach((p) => { p.hidden = p.dataset.panel !== target; });
    syncHomeGuideTrigger(target);
    // R12：离开浏览页时清掉「生成主题」的轮询，避免后台卡住时无限轮询
    if (target !== "browse" && BR && BR.topicIv) { clearInterval(BR.topicIv); BR.topicIv = null; }
    if (target === "dashboard") loadDashboard(dashLoaded ? "silent" : "loud");
    if (target === "browse" && !browseLoaded) loadBrowse();
    if (target === "wiki") loadWikiList(wikiLoaded ? "silent" : "loud");
    if (target === "agent" && !agentLoaded) loadAgentConfig();
  }
  // 浏览与全文检索共用「文献」页。题录查找走 /papers，本地即时；全文模式复用 /search。
  let LIBRARY_MODE = "metadata";
  const METADATA_SEARCH_DELAY_MS = 300;
  let metadataSearchTimer = null;
  let metadataComposing = false;
  function browseScopeCategory() {
    if (!BR || !BR.scope || BR.scope.type === "all") return null;
    if (BR.scope.type === "topic") return `topic:${BR.scope.id}`;
    if (BR.scope.type === "zotero") return `zotero:${BR.scope.id}`;
    return BR.scope.id || null;
  }
  function syncMetadataSort(queryChanged) {
    const q = (BR.query || "").trim(), sel = $("#bl-sort");
    const match = sel && sel.querySelector('option[value="match"]');
    if (match) match.hidden = !q;
    if (q && queryChanged && BR.sort === "ingested") BR.sort = "match";
    if (!q && BR.sort === "match") BR.sort = "ingested";
    if (sel) sel.value = BR.sort;
  }
  function runMetadataSearch(options = {}) {
    clearTimeout(metadataSearchTimer);
    metadataSearchTimer = null;
    const q = $("#q").value.trim(), changed = q !== BR.query;
    if (!changed) return;
    BR.query = q;
    syncMetadataSort(changed);
    if (browseLoaded) loadPapers({ quiet: !!options.quiet });
  }
  function scheduleMetadataSearch() {
    if (LIBRARY_MODE !== "metadata" || metadataComposing) return;
    clearTimeout(metadataSearchTimer);
    const q = $("#q").value.trim();
    if (!q || q === BR.query) {
      if (q !== BR.query) runMetadataSearch({ quiet: true });
      return;
    }
    metadataSearchTimer = setTimeout(() => runMetadataSearch({ quiet: true }), METADATA_SEARCH_DELAY_MS);
  }
  function setLibrarySearchMode(mode, run) {
    LIBRARY_MODE = mode === "semantic" ? "semantic" : "metadata";
    const semantic = LIBRARY_MODE === "semantic";
    const modeSel = $("#lib-search-mode"); if (modeSel) modeSel.value = LIBRARY_MODE;
    const controls = $("#lib-semantic-controls"); if (controls) controls.hidden = !semantic;
    const searchbar = document.querySelector(".library-searchbar"); if (searchbar) searchbar.dataset.mode = LIBRARY_MODE;
    const browseView = $("#browse-view"); if (browseView) browseView.hidden = semantic;
    const semanticView = $("#semantic-view"); if (semanticView) semanticView.hidden = !semantic;
    const q = $("#q"), go = $("#go");
    if (q) q.placeholder = semantic
      ? "输入研究问题，检索相关文献与原文片段"
      : "按题名、作者、期刊、年份、DOI 或 ISBN 查找";
    if (go) { go.hidden = !semantic; go.textContent = "检索全文"; }
    if (run === false) return;
    if (semantic) {
      if ($("#s-msg")) $("#s-msg").textContent = q && q.value.trim()
        ? "已切换到全文检索；点击「检索全文」或按 Enter 开始。"
        : "输入研究问题，点击「检索全文」或按 Enter 开始。";
    } else runMetadataSearch();
  }
  function runLibrarySearch() {
    if (LIBRARY_MODE === "semantic") doSearch();
    else runMetadataSearch();
  }
  // 「找相似」本地实词提取（F58，止血版）：不再把整句标题灌进检索，
  // 而是在中文虚词/标点处切开、去停用词、取前几个实词短语作为查询。向量近邻版放后续波次。
  const STOP_WORDS = new Set("研究 分析 探讨 问题 影响 视角 视域 语境 背景 我国 关于 及其 兼论 试论 浅析 述评 反思 论纲 综述 制度 机制 路径 模式 体系 完善 构建 反思".split(/\s+/));
  function extractKeywords(title) {
    if (!title) return "";
    const cleaned = title.replace(/[《》「」“”‘’（）()\[\]【】{}·—\-,，.。;；:：!！?？、\/\\|"']/g, " ");
    // 在常见中文虚词处切开（无分词器时的近似），再按空白切
    const parts = cleaned
      .split(/[的了和与及或在是对中于以为把被让向从到并兼之其如何什么怎样一种一个]+|\s+/)
      .map((s) => s.trim())
      .filter(Boolean);
    const terms = parts.filter((s) => s.length >= 2 && !STOP_WORDS.has(s));
    const pick = (terms.length ? terms : parts).slice(0, 3);
    return pick.join(" ") || title;
  }
  // 供浏览页点标题「找相似」回退用：先请求后端抽核心检索词，失败退回本地实词提取
  async function switchToSearch(q) {
    switchTab("browse");
    setLibrarySearchMode("semantic", false);
    $("#q").value = "正在提取关键词…"; $("#go").disabled = true;
    let kw = "";
    try {
      const r = await jpost("/similar/keywords", { title: q });
      kw = (r && r.keywords) || "";
    } catch (e) {}
    if (!kw) kw = extractKeywords(q);        // 退化本地抽词
    $("#go").disabled = false;
    $("#q").value = kw; doSearch();
  }
  // C4/F6：真·向量找相似。先试 GET /similar/{key}（full 模式下用已存向量取近邻，结果结构同 /search，复用 resultCard）；
  // ok:false（light 模式 / 取不到向量）时无损回退到既有抽词法 switchToSearch。
  async function findSimilar(key, title) {
    if (!key) { switchToSearch(title || ""); return; }
    switchTab("browse");
    setLibrarySearchMode("semantic", false);
    // UX7：不再把「与「XX」相似」这种伪查询塞进 #q（用户会误当成自己的检索词）——#q 保持原输入，
    // 相似态改由 #s-msg 的提示条表达，点「清除」即回到普通检索
    const tShort = (title || "").slice(0, 24) + ((title || "").length > 24 ? "…" : "");
    // BF13：找相似占用检索序号——既作废在途的旧 doSearch，自己的响应也要判序
    // （连点两篇文献标题会并发两个 /similar，后返回者不能覆盖最后点击的那篇）
    const myseq = ++SR.reqSeq;
    $("#go").disabled = true; $("#results").innerHTML = ""; $("#s-msg").textContent = "查找相似文献中…";
    _clearSentinel();
    SR.raw = []; SR.all = []; SR.shown = 0; SR.facet = { deep: false, tier: "", year: "" };
    const fb = $("#s-facets"); if (fb) { fb.hidden = true; fb.innerHTML = ""; }
    try {
      const r = await jget("/similar/" + encodeURIComponent(key) + "?topk=8");
      if (myseq !== SR.reqSeq) return;   // 已有更新的检索/找相似，丢弃本响应
      if (r && r.ok) {
        SR.raw = r.results || []; SR.all = SR.raw.slice();
        $("#go").disabled = false;
        if (!SR.raw.length) { $("#s-msg").textContent = "没有找到相似文献。"; return; }
        // UX11：黑话「向量近邻」→「按内容相似」
        $("#s-msg").innerHTML = `正在显示与《${esc(tShort)}》相似的 ${SR.raw.length} 篇文献（按内容相似） · <a class="ag-link" id="s-sim-clear">清除</a>`;
        const clr = $("#s-sim-clear");
        if (clr) clr.addEventListener("click", () => {
          _clearSentinel(); SR.raw = []; SR.all = []; SR.shown = 0;
          $("#results").innerHTML = ""; $("#s-msg").textContent = "";
          if ($("#q").value.trim()) doSearch();   // 原输入还在就直接恢复用户自己的检索
        });
        _mountResults(); renderFacets();
        return;
      }
    } catch (e) { /* 落到抽词回退 */ }
    if (myseq !== SR.reqSeq) return;   // BF13：过期请求不触发回退，也不动 #go
    $("#go").disabled = false;
    switchToSearch(title || "");   // 回退：无向量则用抽词法（保证无回退风险）
  }

  // ══════════════════════════════════════════
  //  检索
  // ══════════════════════════════════════════
  // 普通页面只显示一个客观标签；四档评价留给排序、tooltip、库总览和改档菜单。
  const BAND_ORDER = ["authority", "top", "core", "normal"];
  const BAND_STANDARD = { authority: "权威", top: "顶级", core: "核心", normal: "普通" };
  const BAND_COLOR = {
    authority: "var(--tier-auth)",
    top: "var(--tier-top)",
    core: "var(--tier-core)",
    normal: "var(--tier-normal)",
  };
  const LEGACY_BAND = { "权威":"authority", "准权威":"top", "顶级":"top", "核心":"core",
                        "次核心":"core", "一般":"normal", "普通":"normal", "待确认":"normal", "未知":"normal" };
  const DISC = { id: "", name: "", bandNames: Object.assign({}, BAND_STANDARD), notice: "" };
  function absorbBandNames(data) {
    if (!data) return;
    let src = data.band_names || data.tier_names || data.bandNames || null;
    if (!src && Array.isArray(data.bands)) {
      src = {}; data.bands.forEach((x) => { if (x && x.band) src[x.band] = x.band_name || x.name || x.standard_band_name; });
    }
    if (src) BAND_ORDER.forEach((b) => { if (src[b]) DISC.bandNames[b] = String(src[b]); });
    const minw = $("#minw");
    if (minw) Array.from(minw.options).forEach((o) => {
      const b = o.dataset.band;
      if (b) o.textContent = b === "authority" ? `只看${DISC.bandNames[b]}` : `${DISC.bandNames[b]}及以上`;
    });
  }
  function bandOf(r) {
    if (r && BAND_ORDER.includes(r.band)) return r.band;
    const code = (r && (r.weight_tier_code || r.internal_tier || r.tier)) || "";
    if (code === "T1") return "authority";
    if (code === "T1b") return "top";
    if (code === "T2" || code === "T3") return "core";
    return LEGACY_BAND[(r && (r.band_name || r.weight_tier || r.journal_tier)) || ""] || "normal";
  }
  function bandDisplay(r) { return (r && (r.band_name || r.standard_band_name || r.weight_tier)) || DISC.bandNames[bandOf(r)] || BAND_STANDARD[bandOf(r)]; }
  function objectiveLabel(r) { return (r && (r.objective_label_display || r.objective_label || r.source_label || r.journal_tier || r.source_type_name)) || "来源"; }
  function bandAlias(shown, standard) {
    return shown && standard && shown !== standard ? `${shown}（${standard}）` : (shown || standard || "普通");
  }
  function badgeColor(nameOrBand) {
    const b = BAND_ORDER.includes(nameOrBand) ? nameOrBand : (LEGACY_BAND[nameOrBand] || "normal");
    return BAND_COLOR[b];
  }
  function gradingTip(r) {
    const shown = bandDisplay(r), standard = (r && r.standard_band_name) || BAND_STANDARD[bandOf(r)];
    return `${objectiveLabel(r)} · 当前评价：${bandAlias(shown, standard)} · ${r && (r.manual || r.weight_src === "manual") ? "手动改档" : "自动评定"}`;
  }
  // 客观标签可点击打开四档菜单；手动改档只增加轻量 ✎，不改标签文字。
  function tierBadge(r) {
    if (r.is_wiki) return "";
    const label = objectiveLabel(r);
    const manual = !!r.manual || r.weight_src === "manual";
    const clickable = !!r.key && !r.is_wiki;
    const tip = gradingTip(r) + (clickable ? "。点击可手动改档；客观标签不会被改写" : "");
    const currentBand = bandOf(r), currentName = bandDisplay(r), currentStandard = r.standard_band_name || BAND_STANDARD[currentBand];
    const autoBand = r.auto_band || currentBand, autoName = r.auto_band_name || DISC.bandNames[autoBand] || BAND_STANDARD[autoBand];
    const autoStandard = r.auto_standard_band_name || BAND_STANDARD[autoBand];
    const dk = clickable ? ` data-key="${esc(r.key)}"` : "";
    const gradingData = clickable ? ` data-band-name="${esc(currentName)}" data-standard-band-name="${esc(currentStandard)}" data-auto-band="${esc(autoBand)}" data-auto-band-name="${esc(autoName)}" data-auto-standard-band-name="${esc(autoStandard)}" data-manual="${manual ? "1" : "0"}"` : "";
    return `<span class="badge tier-badge objective-badge${clickable ? " tb-click" : ""}" data-band="${esc(currentBand)}"${dk}${gradingData} title="${esc(tip)}">${esc(label)}${manual ? " ✎" : ""}</span>`;
  }
  function closeTierMenu() { const old = document.getElementById("tier-menu"); if (old) old.remove(); }
  function openTierMenu(badge) {
    closeTierMenu();
    const key = badge.dataset.key;
    if (!key) return;
    const label = badge.textContent.replace(/\s*✎\s*$/, "");
    const currentBand = badge.dataset.band || "normal";
    const currentName = badge.dataset.bandName || DISC.bandNames[currentBand] || BAND_STANDARD[currentBand];
    const currentStandard = badge.dataset.standardBandName || BAND_STANDARD[currentBand];
    const autoBand = badge.dataset.autoBand || currentBand;
    const autoName = badge.dataset.autoBandName || DISC.bandNames[autoBand] || BAND_STANDARD[autoBand];
    const autoStandard = badge.dataset.autoStandardBandName || BAND_STANDARD[autoBand];
    const manual = badge.dataset.manual === "1";
    const m = document.createElement("div");
    m.id = "tier-menu";
    const bandButtons = BAND_ORDER.map((b) => {
      const shown = DISC.bandNames[b] || BAND_STANDARD[b];
      const selected = b === currentBand;
      return `<button data-tier="${b}" class="${selected ? "selected" : ""}" aria-pressed="${selected ? "true" : "false"}"><span>${selected ? ic("check") : ""}</span>${esc(bandAlias(shown, BAND_STANDARD[b]))}</button>`;
    }).join("");
    const restore = manual ? `<button data-tier="" class="tm-restore">↺ 恢复自动：${esc(bandAlias(autoName, autoStandard))}</button>` : "";
    m.innerHTML = `<div class="tm-head"><b>${esc(label)}</b><span>当前评价：${esc(bandAlias(currentName, currentStandard))} · ${manual ? "手动改档" : "自动评定"}</span>${manual ? `<small>自动规则：${esc(bandAlias(autoName, autoStandard))}</small>` : ""}</div>${bandButtons}${restore}`;
    document.body.appendChild(m);
    const rc = badge.getBoundingClientRect();
    m.style.left = Math.max(8, Math.min(rc.left, window.innerWidth - m.offsetWidth - 8)) + "px";
    m.style.top = Math.max(8, Math.min(rc.bottom + 4, window.innerHeight - m.offsetHeight - 8)) + "px";
    m.addEventListener("click", async (e) => {
      const b = e.target.closest("button[data-tier]");
      if (!b) return;
      e.stopPropagation();
      try {
        const res = await jpost("/paper/tier", { key, tier: b.dataset.tier || null });
        const g = res.effective || {};
        const isManual = g.manual != null ? !!g.manual : !!res.override;
        // 同键徽标全部更新（同文献可能有多张卡），并回写内存行数据——
        // 否则 facet 收窄/重渲染会用旧数据把徽标打回原档（对抗审查 #9/#12/#13）。
        document.querySelectorAll(`.tier-badge[data-key="${CSS.escape(key)}"]`).forEach((el) => {
          el.textContent = objectiveLabel(g) + (isManual ? " ✎" : "");
          el.title = gradingTip(Object.assign({}, g, { manual: isManual })) + "。点击可手动改档；客观标签不会被改写";
          const band = g.band || "normal", auto = g.auto_band || band;
          el.dataset.band = band;
          el.dataset.bandName = g.band_name || DISC.bandNames[band] || BAND_STANDARD[band];
          el.dataset.standardBandName = g.standard_band_name || BAND_STANDARD[band];
          el.dataset.autoBand = auto;
          el.dataset.autoBandName = g.auto_band_name || DISC.bandNames[auto] || BAND_STANDARD[auto];
          el.dataset.autoStandardBandName = g.auto_standard_band_name || BAND_STANDARD[auto];
          el.dataset.manual = isManual ? "1" : "0";
        });
        const patch = (row) => {
          if (!row || row.key !== key) return;
          ["objective_label", "objective_label_display", "band", "band_name", "standard_band_name", "auto_band", "auto_band_name", "auto_standard_band_name", "source_type", "source_type_name"].forEach((k) => {
            if (g[k] != null) row[k] = g[k];
          });
          row.weight_tier = g.band_name || g.cn || row.weight_tier || "";
          row.weight_tier_code = g.internal_tier || g.tier || null;
          row.weight = (g.weight != null) ? g.weight : row.weight;
          row.journal_weight = (g.weight != null) ? g.weight : null;
          row.weight_needs_review = false;
          row.manual = isManual;
          row.weight_src = isManual ? "manual" : (g.src || null);
        };
        (SR.raw || []).forEach(patch); (SR.all || []).forEach(patch);
        ((typeof BR !== "undefined" && BR.papers) || []).forEach(patch);
      } catch (err) { flashToast("改档失败：" + err.message); }   // UX10：应用内浮层替代浏览器灰框 alert
      closeTierMenu();
    });
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest(".tier-badge.tb-click");
    if (b) { e.stopPropagation(); e.preventDefault(); openTierMenu(b); return; }
    if (!e.target.closest("#tier-menu")) closeTierMenu();
  });
  // 「⚡深索/＋分类」等控件 stopPropagation 会拦掉上面的冒泡关闭——捕获阶段兜底；
  // 滚动/Escape 也关闭，防 fixed 定位的菜单脱锚残留（对抗审查 #10/#11）。
  document.addEventListener("click", (e) => {
    if (!document.getElementById("tier-menu")) return;
    if (e.target.closest("#tier-menu") || e.target.closest(".tier-badge.tb-click")) return;
    closeTierMenu();
  }, true);
  document.addEventListener("scroll", closeTierMenu, true);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeTierMenu(); });
  // 次徽标已废弃：权威度数值已收进 tierBadge 的 tooltip（redundant-tier-weight-badge）。保留空实现兼容旧调用点。
  function weightBadge(r) { return ""; }
  function extractFailureBadge(r) {
    const s = extractState(r), rec = (r && r.extract_status) || {};
    if (s === "missing_pdf" || s === "missing_file") return `<span class="tag nopdf" title="记录里的全文附件已不在磁盘上；请先在 Zotero 中修复路径">${ic("file-x")} 附件缺失</span>`;
    if (s === "invalid_pdf" || s === "invalid_file") return `<span class="tag nopdf" title="全文附件无法读取，可能损坏、未同步完整、格式异常或被占用">${ic("alert-triangle")} 附件无法读取</span>`;
    if (s === "ocr_failed") return `<span class="tag nopdf" title="本地 OCR 已运行，但没有识别出有效文字；可检查 PDF 后重试">${ic("alert-triangle")} OCR未识别</span>`;
    if (!s && r && r.no_text) return `<span class="tag nopdf" title="旧版提取失败记录；更新状态后会显示具体原因">${ic("alert-triangle")} 正文提取失败</span>`;
    if (rec.empty_pages > 0 && (s === "ok_native" || s === "ok_ocr"))
      return `<span class="tag review" title="正文已入索引，但仍有 ${num(rec.empty_pages)} 页未识别">${ic("alert-triangle")} ${num(rec.empty_pages)}页未识别</span>`;
    return "";
  }
  function depthTag(r) {
    if (r.is_wiki) return "";                       // wiki 行用专属徽标（wikiBadge），不显示深度标
    const failure = extractFailureBadge(r);
    if (extractBlocked(r)) return failure;
    if (r.depth === "full") return `<span class="tag full">${ic("file-text")} ${esc(fulltextLabel(r))} · 已深索</span>` + failure + (r.has_summary ? `<span class="tag sac" title="已生成并通过质量检查，检索更容易命中这篇">${ic("summary")} 摘要有效</span>` : "");
    // F12：有 PDF 的未深索命中→可点击深索；无 PDF 的纯题录不给深索入口（避免点了无效）
    if (hasFulltext(r)) {
      const pending = extractState(r) === "ocr_pending";
      return `<span class="tag abstract deep-one" data-key="${esc(r.key || "")}" role="button" tabindex="0" title="${pending ? "点击继续深索并在本地运行 OCR，不会上传或改写原 PDF" : "点击深索这篇文献，把全文拆成可检索片段并支持回溯原文位置"}"><span class="lbl-idle">${pending ? `${ic("scan-text")} 待本地OCR` : `${ic("file")} ${esc(fulltextLabel(r))} · 未深索`}</span><span class="lbl-hover">${ic("zap")} ${pending ? "开始OCR" : "深索该篇"}</span></span>`;
    }
    return `<span class="tag nopdf" title="无受支持全文附件，只有题录（题名·作者·年份·期刊）">${ic("file-x")} 无全文 / 仅题录</span>`;
  }
  // 综合层徽标：命中的是"已存综合"页（可能已过时；来源可展开回溯到论文页码）。
  // agent 经 MCP 写回、未核验的页标 agent 图标，方便一眼锁定该复看/剔除的对象；人自己保存的标编辑图标。
  function wikiBadge(r) {
    if (!r.is_wiki) return "";
    if (r.verified_at) {
      return `<span class="tag wiki" title="已人工核验，可在综述页改回未核验">${ic("shield-check")} 综述页·已核验</span>`;
    }
    return r.by_agent
      ? `<span class="tag wiki agent" title="由 Agent 写回，尚未人工核验；可点击「不保存」删除">${ic("agent")} 综述页·未核验</span>`
      : `<span class="tag wiki" title="本地综述页，尚未人工核验">${ic("edit")} 综述页·未核验</span>`;
  }
  // EN-F5：法条时效徽标——retriever 输出侧按 papers.jsonl 现算的 statute_status（""|已修订|已废止）。
  // 引已废止/已修订的法条是硬伤，红/橙醒目提示；样式对齐既有 tier 徽标（.badge）
  function statuteBadge(r) {
    const s = r.statute_status || "";
    if (s !== "已修订" && s !== "已废止") return "";
    const cls = s === "已废止" ? "revoked" : "revised";
    return `<span class="badge statute-badge ${cls}" title="该法条${s}，注意核对现行有效版本">${s}</span>`;
  }
  // 共用的一行元信息（检索卡与浏览卡合用；作者深色、期刊斜体、页码强调色由 CSS 承担）
  function metaRow(o) {
    const bits = [];
    const who = (o.author || "").split(";")[0].trim();
    const editor = (o.editors || "").split(";")[0].trim();
    if (who) bits.push(`<span class="m-author">${esc(who)}</span>`);
    else if (editor) bits.push(`<span class="m-author">${esc(editor)}（编）</span>`);
    if (o.year) bits.push(`<span class="m-year">${esc(String(o.year))}</span>`);
    if (o.journal) bits.push(`<span class="m-journal">${esc(o.journal)}</span>`);
    if (o.official_pages) bits.push(`<span class="pg">第 ${esc(o.official_pages)} 页</span>`);
    return bits.length ? `<div class="card-meta">${bits.join('<span class="dot-sep">·</span>')}</div>` : "";
  }
  function resultCard(r, i) {
    const div = document.createElement("div");
    div.className = "card";
    // 主行只留标题（F32）；作者/年份/期刊/页码统一进 metaRow；score 黑话不再显示
    const discard = r.is_wiki ? `<button class="ghost2 wiki-discard" title="删除这页本地综述及其索引，不影响文献库">${ic("trash")} 不保存</button>` : "";
    const gotoWiki = r.is_wiki ? `<button class="ghost2 wiki-goto" title="在综述库查看这条综述">${ic("book-open")} 在综述库打开</button>` : "";
    const rawCtx = (r.context || "").trim();
    const hasCtx = rawCtx && rawCtx !== (r.text || "").trim();
    const ctxTitleBits = [];
    if (r.official_pages) ctxTitleBits.push("第 " + esc(r.official_pages) + " 页");
    if (r.heading) ctxTitleBits.push(esc(r.heading));
    const ctxHead = `${ic("book-open")} 该片段所在整段原文` + (ctxTitleBits.length ? " · " + ctxTitleBits.join(" · ") : "");
    // C2：深索结果（有 key、非 wiki）可一键打开原文 PDF 核对页码
    const openPdf = (!r.is_wiki && r.key && r.depth === "full") ? `<button class="ghost2 open-pdf" title="用系统默认阅读器打开这篇的原文文件">${ic("file-text")} 打开原文</button>` : "";
    div.innerHTML =
      `<div class="card-head"><span class="idx">#${i}</span>${wikiBadge(r)}${tierBadge(r)}${statuteBadge(r)}${weightBadge(r)}${depthTag(r)}</div>` +   // EN-F5：检索卡带法条时效徽标
      `<div class="cite">${esc(r.title || r.citation || "")}</div>` +
      metaRow(r) +
      `<div class="snippet">${esc((r.text || "").trim())}</div>` +
      `<div class="card-btns">` +
        (hasCtx ? `<button class="ghost2 ctx-toggle">查看原文上下文</button>` : "") + openPdf + gotoWiki + discard +
      `</div>` +
      (hasCtx ? `<div class="ctx hidden"><div class="ctx-h">${ctxHead}</div><div class="ctx-body">${esc(rawCtx)}</div></div>` : "");
    const btn = div.querySelector(".ctx-toggle"), ctx = div.querySelector(".ctx");
    if (btn && ctx) btn.addEventListener("click", () => { const h = ctx.classList.toggle("hidden"); btn.textContent = h ? "查看原文上下文" : "收起原文"; });
    const gbtn = div.querySelector(".wiki-goto");
    if (gbtn) gbtn.addEventListener("click", () => { switchTab("wiki"); openWikiPage(r.key); });
    const dbtn = div.querySelector(".wiki-discard");
    if (dbtn) dbtn.addEventListener("click", () => discardWiki(r.key, () => {
      div.remove();
      // BF15：同时从 SR.raw 与 SR.all 剔除该行（参照改档 patch 同步两数组的先例）——
      // 否则 facet 收窄/重渲染会用内存旧数据把已删的综述卡复活
      const drop = (arr) => (arr || []).filter((x) => !(x.is_wiki && x.key === r.key));
      SR.raw = drop(SR.raw); SR.all = drop(SR.all);
    }, dbtn));
    const obtn = div.querySelector(".open-pdf");
    if (obtn) obtn.addEventListener("click", () => openPdfByKey(r.key, obtn));
    // F12：检索结果里的「未深索」徽标可点击单篇深索
    const rdb = div.querySelector(".deep-one");
    if (rdb) {
      const fire = (e) => { e.stopPropagation(); deepOneFromBadge(r.key, rdb); };
      rdb.addEventListener("click", fire);
      rdb.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fire(e); } });
    }
    return div;
  }
  // ── 打开原文 PDF（C2）/ 引文与 BibTeX（D3/F1）辅助 ──
  async function openPdfByKey(key, btn) {
    if (!key) return;
    const oldHtml = btn ? btn.innerHTML : null;
    if (btn) { btn.disabled = true; btn.textContent = "打开中…"; }
    try {
      const r = await jpost("/open_source", { key });
      if (!r || !r.ok) flashToast("打不开原文：" + ((r && r.msg) || "未找到全文附件"));
    } catch (e) { flashToast("打不开原文：" + (e.message || e)); }
    finally { if (btn) { btn.disabled = false; if (oldHtml != null) btn.innerHTML = oldHtml; } }
  }
  // 通用复制（clipboard + execCommand 兜底），复制成功时闪一下按钮文字（缓存原始标签防双击锁定）
  async function copyText(txt, btn) {
    if (btn && btn.dataset.lblHtml == null) btn.dataset.lblHtml = btn.innerHTML;
    const oldHtml = btn ? btn.dataset.lblHtml : null;
    const ok = () => {
      if (!btn) return;
      if (btn._copyTimer) clearTimeout(btn._copyTimer);
      btn.textContent = "已复制";
      btn._copyTimer = setTimeout(() => {
        if (oldHtml != null) btn.innerHTML = oldHtml;
        btn._copyTimer = null;
      }, 1500);
    };
    try { await navigator.clipboard.writeText(txt); ok(); return; } catch (e) {}
    const ta = document.createElement("textarea"); ta.value = txt; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.focus(); ta.select();
    try { document.execCommand("copy"); ok(); } catch (_) { if (btn) btn.textContent = "复制失败"; }
    document.body.removeChild(ta);
  }
  // 无限滚动：一次取较大批(重排只跑一次、顺序最稳)，先渲染 10 条，滚到底再追加（原#30/副本#24）
  // raw=后端原始命中；all=facet 过滤后当前展示集（F5）。facet=当前选中的二次筛选。
  // reqSeq：BF13 检索请求序号守卫（同浏览页 BR.reqSeq 的 B5），防快速连发时旧响应覆盖新检索
  const SR = { raw: [], all: [], shown: 0, observer: null, page: 10, facet: { deep: false, band: "", year: "" }, reqSeq: 0 };
  function _renderMoreResults() {
    const end = Math.min(SR.shown + SR.page, SR.all.length);
    for (let i = SR.shown; i < end; i++) $("#results").appendChild(resultCard(SR.all[i], i + 1));
    SR.shown = end;
    const sentinel = $("#s-sentinel");
    if (sentinel) sentinel.hidden = SR.shown >= SR.all.length;
  }
  // R9：每次重渲染先清掉旧哨兵与旧 observer，避免泄漏出多个 #s-sentinel（ID 重复、分页操作到错误的哨兵）
  function _clearSentinel() {
    if (SR.observer) { SR.observer.disconnect(); SR.observer = null; }
    const old = $("#s-sentinel"); if (old) old.remove();
  }
  function _mountResults() {
    $("#results").innerHTML = ""; SR.shown = 0;
    _clearSentinel();
    if (!SR.all.length) return;
    _renderMoreResults();
    const sentinel = document.createElement("div");
    sentinel.id = "s-sentinel"; sentinel.className = "s-sentinel";
    sentinel.hidden = SR.shown >= SR.all.length;
    $("#results").after(sentinel);
    SR.observer = new IntersectionObserver((es) => {
      if (es[0].isIntersecting && SR.shown < SR.all.length) _renderMoreResults();
    }, { rootMargin: "200px" });
    SR.observer.observe(sentinel);
  }
  // F5：基于 SR.raw 前端二次筛选（仅已深索 / 来源评价 / 年份），即时收窄，无需重查后端
  function applyFacets() {
    const f = SR.facet;
    SR.all = SR.raw.filter((r) => {
      if (f.deep && r.depth !== "full") return false;
      if (f.band && bandOf(r) !== f.band) return false;
      if (f.year && String(r.year || "") !== f.year) return false;
      return true;
    });
    _mountResults();
  }
  function renderFacets() {
    const box = $("#s-facets"); if (!box) return;
    if (!SR.raw.length) { box.hidden = true; box.innerHTML = ""; return; }
    const bands = {}, years = {}; let deepN = 0;
    SR.raw.forEach((r) => {
      if (r.depth === "full") deepN++;
      const b = bandOf(r); bands[b] = (bands[b] || 0) + 1;
      const y = String(r.year || ""); if (y) years[y] = (years[y] || 0) + 1;
    });
    const f = SR.facet;
    let html = "";
    if (deepN && deepN < SR.raw.length) html += `<span class="facet-chip${f.deep ? " on" : ""}" data-fk="deep">${ic("file-text")} 仅已深索 (${deepN})</span>`;
    BAND_ORDER.forEach((b) => {
      if (bands[b] && Object.keys(bands).length > 1) html += `<span class="facet-chip${f.band === b ? " on" : ""}" data-fk="band" data-fv="${b}">${esc(DISC.bandNames[b] || BAND_STANDARD[b])} (${bands[b]})</span>`;
    });
    Object.keys(years).sort((a, b) => b.localeCompare(a)).slice(0, 6).forEach((y) => {
      html += `<span class="facet-chip${f.year === y ? " on" : ""}" data-fk="year" data-fv="${esc(y)}">${esc(y)} (${years[y]})</span>`;
    });
    box.innerHTML = html ? (`<span class="facet-lbl">收窄：</span>` + html) : "";
    box.hidden = !html;
    box.querySelectorAll(".facet-chip").forEach((c) => c.addEventListener("click", () => {
      const k = c.dataset.fk, v = c.dataset.fv || "";
      if (k === "deep") f.deep = !f.deep;
      else f[k] = (f[k] === v) ? "" : v;   // 再点同一个＝取消
      renderFacets(); applyFacets();
    }));
  }
  async function doSearch() {
    const q = $("#q").value.trim(); if (!q) return;
    const myseq = ++SR.reqSeq;   // BF13：请求序号守卫，过期响应不写结果/历史、不提前解禁按钮
    $("#go").disabled = true; $("#results").innerHTML = ""; $("#s-msg").textContent = "检索中…";
    _clearSentinel();
    SR.raw = []; SR.all = []; SR.shown = 0; SR.facet = { deep: false, band: "", year: "" };
    const box = $("#s-facets"); if (box) { box.hidden = true; box.innerHTML = ""; }
    try {
      const cat = browseScopeCategory() || "";
      const TOPK = 50;   // search-hard-cap：由 20 提到 50
      const res = await jpost("/search", { query: q, topk: TOPK, sort: $("#sort").value,
        min_weight: parseFloat($("#minw") && $("#minw").value) || 0, category: cat || null });
      if (myseq !== SR.reqSeq) return;   // BF13：已有更新的检索发出，丢弃这次陈旧响应
      if (res.error) { $("#s-msg").textContent = res.error; return; }
      SR.raw = res.results || []; SR.all = SR.raw.slice();
      // T4：不再泄漏「词法模式」黑话；深索后可精读到页码
      const modeTip = res.mode === "light" ? " · 快速检索（深索后可精读到页码）" : "";
      const capTip = SR.raw.length >= TOPK ? `（已达上限 ${TOPK} 条，可加关键词或缩小范围）` : "";
      $("#s-msg").textContent = `命中 ${SR.raw.length} 条 · ${res.took_ms != null ? res.took_ms : "?"}ms${modeTip}${capTip}`;
      if (!SR.raw.length) {
        // UX14：限定了分类且 0 命中——点明「只搜了这个分类」，给一键切回全库重搜的出口
        if (cat) {
          const catName = (BR.scope && BR.scope.name) || "当前分类";
          $("#s-msg").innerHTML = `当前仅在『${esc(catName)}』内检索，无结果 · <a class="ag-link" id="s-cat-clear">切回全部文献</a>`;
          const cc = $("#s-cat-clear");
          if (cc) cc.addEventListener("click", () => applyScope("all", null, "全部", null, true));
        } else { $("#s-msg").textContent += "（没有命中结果，可更换关键词或放宽条件）"; }
        return;
      }
      _mountResults();
      renderFacets();
      pushSearchHistory(q);   // F4
    } catch (e) {
      if (myseq !== SR.reqSeq) return;   // BF13：陈旧请求的失败同样不写界面
      $("#s-msg").textContent = "检索失败：" + e.message;
    }
    finally { if (myseq === SR.reqSeq) $("#go").disabled = false; }   // BF13：只有最新请求才解禁按钮
  }
  $("#go").addEventListener("click", runLibrarySearch);
  $("#q").addEventListener("input", scheduleMetadataSearch);
  $("#q").addEventListener("compositionstart", () => {
    metadataComposing = true;
    clearTimeout(metadataSearchTimer);
  });
  $("#q").addEventListener("compositionend", () => {
    metadataComposing = false;
    scheduleMetadataSearch();
  });
  // Enter：题录查找立即采用当前输入；全文检索仍明确提交，避免输入研究问题时不断触发重检索。
  $("#q").addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || $("#go").disabled) return;
    e.preventDefault();
    runLibrarySearch();
  });
  $("#lib-search-mode").addEventListener("change", (e) => setLibrarySearchMode(e.target.value));

  // ── F4：检索历史（localStorage 最近 15 条，可点 chip）──
  function pushSearchHistory(q) {
    if (!q) return;
    let h = safeParse(localStorage.getItem("localkb.searchHist"), []);
    if (!Array.isArray(h)) h = [];
    h = h.filter((x) => x !== q); h.unshift(q); h = h.slice(0, 15);
    localStorage.setItem("localkb.searchHist", JSON.stringify(h));
    renderSearchHistory();
  }
  function renderSearchHistory() {
    const box = $("#s-history"); if (!box) return;
    const h = safeParse(localStorage.getItem("localkb.searchHist"), []);
    if (!Array.isArray(h) || !h.length) { box.hidden = true; box.innerHTML = ""; return; }
    box.innerHTML = `<span class="s-chips-lbl">${ic("clock")} 最近检索：</span>` +
      h.map((q) => `<span class="s-chip" data-q="${esc(q)}">${esc(q)}</span>`).join("") +
      `<span class="s-chip s-chip-clear">清空</span>`;
    box.hidden = false;
    // BF13：检索进行中（按钮禁用）时 chip 不抢跑，与 #q 的 Enter 行为一致
    box.querySelectorAll(".s-chip[data-q]").forEach((c) => c.addEventListener("click", () => { if ($("#go").disabled) return; $("#q").value = c.dataset.q; doSearch(); }));
    const clr = box.querySelector(".s-chip-clear");
    if (clr) clr.addEventListener("click", () => { localStorage.removeItem("localkb.searchHist"); renderSearchHistory(); });
  }
  // ── F9：新手示例检索词（可点 chip）──
  const EXAMPLE_QUERIES = ["认罪认罚从宽对司法信任的影响", "社会观护制度", "程序正义与结果正义", "数据合规的法律责任"];
  let EXAMPLES_DYN = null;   // UX13：由 /stats 最近入库标题动态生成的示例词（拿不到退静态）
  function renderExamples() {
    const box = $("#s-examples"); if (!box) return;
    const qs = (EXAMPLES_DYN && EXAMPLES_DYN.length) ? EXAMPLES_DYN : EXAMPLE_QUERIES;
    box.innerHTML = `<span class="s-chips-lbl">试试：</span>` +
      qs.map((q) => `<span class="s-chip" data-q="${esc(q)}">${esc(q)}</span>`).join("");
    box.hidden = false;
    // BF13：检索进行中不抢跑
    box.querySelectorAll(".s-chip").forEach((c) => c.addEventListener("click", () => { if ($("#go").disabled) return; $("#q").value = c.dataset.q; doSearch(); }));
  }
  // UX13：示例词优先贴合本库——复用 loadDashboard 已拉到的 /stats（不多打接口），
  // 取最近入库前 4 条标题的前 8–12 字作为示例 chip
  function updateExamplesFromStats(d) {
    const rec = (d && d.recent) || [];
    const qs = rec.slice(0, 4)
      .map((r) => String(r.title || "").replace(/[《》「」“”"']/g, "").trim().slice(0, 12))
      .filter((s) => s.length >= 4);
    if (qs.length) { EXAMPLES_DYN = qs; renderExamples(); }
  }
  renderExamples(); renderSearchHistory();

  // ══════════════════════════════════════════
  //  库总览（仪表盘）—— 全部手绘 SVG/CSS
  // ══════════════════════════════════════════
  function donutSVG(items, size) {
    // items: [{label, n, color}]
    const total = items.reduce((a, b) => a + b.n, 0) || 1;
    const R = 16, C = 2 * Math.PI * R, cx = 21, cy = 21;
    let off = 0, segs = "";
    items.forEach((it) => {
      const frac = it.n / total, len = frac * C;
      segs += `<circle cx="${cx}" cy="${cy}" r="${R}" fill="none" stroke="${it.color}" stroke-width="7"
        stroke-dasharray="${len.toFixed(2)} ${(C - len).toFixed(2)}" stroke-dashoffset="${(-off).toFixed(2)}"
        transform="rotate(-90 ${cx} ${cy})"><title>${esc(it.label)}: ${it.n}</title></circle>`;
      off += len;
    });
    return `<svg viewBox="0 0 42 42" width="${size}" height="${size}">${segs}
      <text x="21" y="20" text-anchor="middle" font-size="6.5" font-weight="700" fill="currentColor" class="donut-total">${num(total)}</text>
      <text x="21" y="26" text-anchor="middle" font-size="3.2" fill="currentColor" class="donut-unit">篇</text></svg>`;
  }
  function donutCard(title, sub, items) {
    const legend = items.map((it) =>
      `<div class="row"><i style="background:${it.color}"></i><span class="lbl">${esc(it.label)}</span><span class="val">${num(it.n)}</span></div>`
    ).join("");
    return `<div class="dcard"><h4>${esc(title)}</h4>${sub ? `<p class="dcard-sub">${esc(sub)}</p>` : ""}
      <div class="donut-wrap">${donutSVG(items, 120)}<div class="donut-legend">${legend}</div></div></div>`;
  }
  function hbar(label, n, max, color, showDot) {
    const w = Math.max(2, Math.round((n / (max || 1)) * 100));
    const dot = showDot ? `<span class="dot" style="background:${color}"></span>` : "";
    return `<div class="hbar">${dot}<span class="lbl" title="${esc(label)}">${esc(label)}</span>
      <span class="track"><span class="fill" style="width:${w}%;background:${color}"></span></span>
      <span class="val">${num(n)}</span></div>`;
  }

  // 年份柱状图（SVG rect）
  function yearBarsSVG(by_year) {
    if (!by_year || !by_year.length) return "<p class='dcard-sub'>暂无数据</p>";
    // 「未标注」放最后；其余按年份升序（后端已升序，但保险起见）
    const labeled = by_year.filter((d) => d.year !== "未标注").slice().sort((a, b) => String(a.year).localeCompare(String(b.year)));
    const unlabeled = by_year.filter((d) => d.year === "未标注");
    const data = labeled.concat(unlabeled);
    const W = 640, H = 200, padB = 26, padL = 4, padT = 8, padR = 4;
    const iw = W - padL - padR, ih = H - padB - padT;
    const max = Math.max.apply(null, data.map((d) => d.n)) || 1;
    const bw = iw / data.length;
    let bars = "", labels = "";
    data.forEach((d, i) => {
      const bh = Math.max(1, (d.n / max) * ih);
      const x = padL + i * bw, y = padT + ih - bh;
      const isUn = d.year === "未标注";
      const col = isUn ? "var(--line-strong)" : "var(--accent)";
      bars += `<rect x="${(x + bw * 0.14).toFixed(1)}" y="${y.toFixed(1)}" width="${(bw * 0.72).toFixed(1)}" height="${bh.toFixed(1)}" rx="1.5" fill="${col}"><title>${esc(String(d.year))}：${d.n} 篇</title></rect>`;
      // 稀疏标注 x 轴（每约 5 个 + 未标注）
      const showLbl = isUn || i % 5 === 0 || i === data.length - 1;
      if (showLbl) {
        const lx = x + bw / 2;
        labels += `<text x="${lx.toFixed(1)}" y="${H - 8}" text-anchor="middle" font-size="9" fill="var(--muted)"${isUn ? ' font-weight="600"' : ""}>${esc(String(d.year))}</text>`;
      }
    });
    return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%;height:200px">
      <line x1="${padL}" y1="${padT + ih}" x2="${W - padR}" y2="${padT + ih}" stroke="var(--line)" stroke-width="1"/>
      ${bars}${labels}</svg>`;
  }

  // 覆盖：堆叠横条（有全文附件 / 无全文附件）+ 无摘要标注
  function coverageCard(cov) {
    const total = cov.total || 0;
    const withPdf = withFulltext(cov), noPdf = noFulltext(cov), noAbs = cov.no_abstract || 0, metaIdx = cov.meta_indexed || 0;
    const pw = total ? (withPdf / total) * 100 : 0;
    const stacked = `<svg viewBox="0 0 100 8" preserveAspectRatio="none" style="width:100%;height:16px;border-radius:8px">
      <rect x="0" y="0" width="${pw.toFixed(2)}" height="8" fill="var(--ok)"><title>有全文附件：${withPdf} 篇</title></rect>
      <rect x="${pw.toFixed(2)}" y="0" width="${(100 - pw).toFixed(2)}" height="8" fill="var(--line-strong)"><title>无全文附件：${noPdf} 篇</title></rect></svg>`;
    return `<div class="dcard span2"><h4>入库覆盖</h4>
      <p class="dcard-sub">题录已索引 ${num(metaIdx)} 篇；有全文附件的可深索并回溯原文位置</p>
      <div class="cov-nums">
        <div class="n"><b>${num(total)}</b><span>总篇数</span></div>
        <div class="n"><b style="color:var(--ok)">${num(withPdf)}</b><span>有全文附件</span></div>
        <div class="n"><b style="color:var(--muted)">${num(noPdf)}</b><span>无全文附件</span></div>
        <div class="n"><b style="color:var(--warn)">${num(noAbs)}</b><span>无摘要</span></div>
      </div>
      ${stacked}
      <div class="cov-legend">
        <span><i style="background:var(--ok)"></i>有全文 ${total ? Math.round(withPdf / total * 100) : 0}%</span>
        <span><i style="background:var(--line-strong)"></i>无全文 ${total ? Math.round(noPdf / total * 100) : 0}%</span>
        <span><i style="background:var(--warn)"></i>无摘要 ${num(noAbs)} 篇（仅题录）</span>
      </div></div>`;
  }

  // 旧缓存可能仍是六档；展示层无损折叠为四档。
  function mergeProvisionalTier(by) {
    const counts = { authority: 0, top: 0, core: 0, normal: 0 };
    (by || []).forEach((x) => { counts[x.band || LEGACY_BAND[x.tier] || "normal"] += Number(x.n || x.count || 0); });
    return BAND_ORDER.map((band) => ({ band, tier: DISC.bandNames[band] || BAND_STANDARD[band], n: counts[band] }));
  }
  // 「最近入库」的「展开更多」→ 跳「浏览」并按入库时间排序
  function _goBrowseRecent() {
    BR.sort = "ingested"; BR.query = ""; BR.deepFilter = ""; BR.sourceType = ""; BR.objectiveLabel = "";
    setLibrarySearchMode("metadata", false);
    const q = $("#q"); if (q) q.value = "";
    const bs = $("#bl-sort"); if (bs) bs.value = "ingested";
    const df = $("#bl-deep-filter"); if (df) df.value = "";
    const tf = $("#bl-type-filter"); if (tf) tf.value = "";
    const firstBrowse = !browseLoaded;
    switchTab("browse");
    if (!firstBrowse) selectCollection(null, "全部", null);
  }
  function tierCard(by_tier) {
    by_tier = mergeProvisionalTier(by_tier);
    if (!by_tier || !by_tier.length) return "";
    const max = Math.max.apply(null, by_tier.map((d) => d.n)) || 1;
    const rows = by_tier.map((d) => hbar(d.tier, d.n, max, badgeColor(d.band), true)).join("");
    return `<div class="dcard"><h4>四档来源评价</h4>
      <p class="dcard-sub">按当前锁定学科评定；普通页面仍只显示客观标签</p>${rows}</div>`;
  }

  function journalCard(by_journal) {
    if (!by_journal || !by_journal.length) return "";
    const max = Math.max.apply(null, by_journal.map((d) => d.n)) || 1;
    const rows = by_journal.map((d) => hbar(d.journal, d.n, max, badgeColor(d.tier), true)).join("");
    return `<div class="dcard span2 jlist"><h4>高频期刊 Top ${by_journal.length}</h4>
      <p class="dcard-sub">带来源评价色点（按当前学科）</p>${rows}</div>`;
  }
  // 旧扁平刊名→颜色（保留作 grading 预热中/引擎 down 的兜底；新口径优先走 WT_COLOR）
  const TIER_RANK_BY_NAME = {
    "CLSCI": 0, "台湾核心": 0, "外文顶级法评": 0,
    "外文权威": 1,
    "CSSCI": 2, "台湾一般": 2,
    "CSSCI扩展": 3,
    "外文一般": 4, "普刊": 4,
    "法源": 1, "官方报告": 2,   // source_rules 建库期标签的旧版颜色兜底
    "报纸": 5, "未知": 6,
  };
  function tierNameColor(name) {
    const r = TIER_RANK_BY_NAME[name];
    return TIER_COLOR[r != null ? r : 6];
  }

  // 最近入库与评价分布共用一张「文库概况」卡；每条带三态深索按钮。
  function recentSection(recent) {
    if (!recent || !recent.length) return `<section class="ov-recent"><div class="ov-panel-head"><h5>最近入库</h5></div><p class="hint">暂无</p></section>`;
    const row = (r) => {
      const t = (r.title || "").slice(0, 52) + ((r.title || "").length > 52 ? "…" : "");
      let btn;
      if (r.deep) btn = `<span class="rc-tag done">已深索</span>`;
      else if (hasFulltext(r)) btn = `<button class="rc-deep" data-key="${esc(r.key || "")}">深索</button>`;
      else btn = `<span class="rc-tag nopdf" title="无全文附件，无法深索">无全文</span>`;
      return `<li><div class="rc-main"><div class="rt">${esc(t)}</div><div class="rd">${esc(r.ingested_at || "")}</div></div>${btn}</li>`;
    };
    const head = recent.slice(0, 3).map(row).join("");
    return `<section class="ov-recent"><div class="ov-panel-head"><h5>最近入库</h5><button class="rc-expand" id="rc-expand">查看全部</button></div>
      <ul class="recent-list">${head}</ul></section>`;
  }

  function rowsOf(value, keyName) {
    if (Array.isArray(value)) return value;
    if (value && typeof value === "object") return Object.keys(value).map((k) => {
      const v = value[k]; return (v && typeof v === "object") ? Object.assign({ [keyName]: k }, v) : { [keyName]: k, n: v };
    });
    return [];
  }
  function gradingBandRows(d, go) {
    absorbBandNames(go);
    let raw = rowsOf(go.bands || go.by_band || go.band_counts, "band");
    if (!raw.length) raw = mergeProvisionalTier(d.by_tier || []);
    const map = {};
    raw.forEach((x) => {
      const band = x.band || LEGACY_BAND[x.tier] || "normal";
      map[band] = { band, n: Number(x.n != null ? x.n : (x.count || 0)), ratio: x.ratio,
                    weight: x.weight, band_name: x.band_name || x.name || x.tier };
      if (map[band].band_name) DISC.bandNames[band] = map[band].band_name;
    });
    absorbBandNames({ band_names: DISC.bandNames });
    const total = Number(go.total || Object.values(map).reduce((s, x) => s + x.n, 0) || ((d.coverage || {}).meta_indexed) || 0);
    return BAND_ORDER.map((band) => Object.assign({ band, n: 0, ratio: 0, weight: null }, map[band] || {}, {
      band_name: (map[band] && map[band].band_name) || DISC.bandNames[band] || BAND_STANDARD[band], total,
    }));
  }
  function gradingMappings(go) { return rowsOf(go.mappings || go.mapping_rows || go.mapping, "mapping_id"); }
  function gradingBreakdown(go, kind) {
    if (kind === "type") return rowsOf(go.source_types || go.by_source_type || go.type_counts, "source_type");
    return rowsOf(go.objective_labels || go.by_objective_label || go.label_counts || go.labels, "objective_label");
  }
  function gradingOverviewCard(d) {
    const go = d.grading_overview || {};
    const bands = gradingBandRows(d, go);
    const bandRows = bands.map((x) => {
      const pct = x.ratio != null ? Math.round(Number(x.ratio) * (Number(x.ratio) <= 1 ? 100 : 1)) : (x.total ? Math.round(x.n / x.total * 100) : 0);
      return `<div class="ov-band-row"><span class="ov-band-dot" style="background:${BAND_COLOR[x.band]}"></span>` +
        `<span class="ov-band-name">${esc(x.band_name)}</span><span class="ov-band-track"><i style="width:${Math.max(0, Math.min(100, pct))}%;background:${BAND_COLOR[x.band]}"></i></span>` +
        `<b>${num(x.n)}</b><small>${pct}%</small></div>`;
    }).join("");
    const typeRows = gradingBreakdown(go, "type");
    const labelRows = gradingBreakdown(go, "label");
    const labelLimit = 12;
    const breakdown = (typeRows.length || labelRows.length) ? `<div class="dcard span2 ov-breakdown">
      <div class="ov-break-head"><div class="ov-break-title"><h4>文献构成</h4><div class="ov-break-tabs" role="tablist"><button class="active" data-break-kind="type" role="tab" aria-selected="true">按文献性质</button><button data-break-kind="label" role="tab" aria-selected="false">按客观标签</button></div></div><small>点击项目查看文献</small></div>
      <div class="ov-break-panel active" data-break-panel="type"><div class="ov-chips">${typeRows.map((x) => {
        const type = x.source_type || x.id || x.key || "", name = x.source_type_name || x.name || x.label || type || "其他";
        const body = `${esc(name)} <b>${num(x.n != null ? x.n : x.count || 0)}</b>`;
        return type ? `<button class="ov-chip ov-type-chip" data-source-type="${esc(type)}" data-source-name="${esc(name)}">${body}</button>`
          : `<span class="ov-chip">${body}</span>`;
      }).join("") || `<span class="hint">暂无统计</span>`}</div></div>
      <div class="ov-break-panel" data-break-panel="label"><div class="ov-chips">${labelRows.map((x, i) => {
        const label = x.objective_label || x.label || x.name || "来源";
        const shown = x.objective_label_display || label;
        return `<button class="ov-chip ov-label-chip${i >= labelLimit ? " ov-chip-extra" : ""}" data-objective-label="${esc(label)}">${esc(shown)} <b>${num(x.n != null ? x.n : x.count || 0)}</b></button>`;
      }).join("") || `<span class="hint">暂无统计</span>`}${labelRows.length > labelLimit ? `<button class="ov-break-more" data-extra-count="${labelRows.length - labelLimit}">展开其余 ${num(labelRows.length - labelLimit)} 项</button>` : ""}</div></div></div>` : "";
    const mappings = gradingMappings(go);
    const customized = mappings.filter((x) => x.customized);
    const customCount = customized.length;
    const mappingRows = (rows) => rows.map((x) => {
        const id = x.mapping_id || x.id || x.key || "", band = x.band || LEGACY_BAND[x.band_name || x.tier] || "normal";
        const defaultBand = x.default_band || band;
        const defaultName = x.default_band_name || DISC.bandNames[defaultBand] || BAND_STANDARD[defaultBand];
        const title = x.objective_label || x.source_type_name || x.label || x.name || id;
        const detail = x.description || x.rule || x.source || "";
        const select = x.editable ? `<select class="ov-map-select" data-mapping-id="${esc(id)}" data-default-band="${esc(defaultBand)}" data-saved-value="${esc(band)}" data-update-url="${esc(x.update_url || "/grading/mapping")}">` +
          BAND_ORDER.map((b) => `<option value="${b}"${b === band ? " selected" : ""}>${esc(DISC.bandNames[b] || BAND_STANDARD[b])}</option>`).join("") + `</select>`
          : `<span class="ov-map-band" style="color:${BAND_COLOR[band]}">${esc(x.band_name || DISC.bandNames[band] || BAND_STANDARD[band])}</span>`;
        return `<div class="ov-map-row${x.customized ? " customized" : ""}"><div><b>${esc(title)}</b>${x.customized ? `<small>默认：${esc(defaultName)}</small>` : (detail ? `<small>${esc(detail)}</small>` : "")}</div>${select}</div>`;
      }).join("");
    const customRows = customized.map((x) => {
      const id = x.mapping_id || x.id || x.key || "", band = x.band || "normal", defaultBand = x.default_band || "normal";
      const title = x.objective_label || x.source_type_name || x.label || x.name || id;
      const currentName = x.band_name || DISC.bandNames[band] || BAND_STANDARD[band];
      const defaultName = x.default_band_name || DISC.bandNames[defaultBand] || BAND_STANDARD[defaultBand];
      return `<div class="ov-custom-row"><div><b>${esc(title)}</b><small>当前：${esc(currentName)} · 默认：${esc(defaultName)}</small></div><button class="ov-map-reset" data-mapping-id="${esc(id)}">恢复此项</button></div>`;
    }).join("");
    const catalogMappings = mappings.filter((x) => String(x.mapping_id || x.id || "").startsWith("label:"));
    const natureMappings = mappings.filter((x) => !String(x.mapping_id || x.id || "").startsWith("label:"));
    const mappingCard = mappings.length ? `<details class="dcard span2 ov-mapping"><summary><span><b>评价规则</b><small>当前：${esc(DISC.name || "当前学科")} · ${customCount ? `<mark>${num(customCount)} 项已修改</mark>` : "使用当前预设"}</small></span><em>展开调整</em></summary>
      <div class="ov-mapping-body"><div class="ov-map-intro"><span>调整后评价、总览和检索排序会即时更新；无需重建索引，客观标签不变。</span>${customCount ? `<button id="ov-map-reset-all">恢复全部默认</button>` : ""}</div>
      ${customCount ? `<h5 class="ov-custom-title">已修改（${num(customCount)}）</h5><div class="ov-map-custom">${customRows}</div>` : ""}
      <h5>期刊与目录</h5><div class="ov-map-table">${mappingRows(catalogMappings)}</div>
      <h5>其他文献性质</h5><div class="ov-map-table">${mappingRows(natureMappings)}</div>
      <div class="ov-map-msg hint" aria-live="polite"></div></div></details>` : "";
    const editions = Array.isArray(go.catalog_editions) ? go.catalog_editions : [];
    const catSummary = (go.catalog_summary && typeof go.catalog_summary === "object") ? go.catalog_summary : {};
    let catalogsFooter = "";
    if (editions.length) {
      const sorted = editions.slice().sort((a, b) => {
        const aOn = a && a.active_in_discipline === false ? 1 : 0;
        const bOn = b && b.active_in_discipline === false ? 1 : 0;
        return aOn - bOn;
      });
      const catMetaBits = [
        `共 ${num(editions.length)} 份`,
        catSummary.last_checked ? `最近核查 ${catSummary.last_checked}` : "",
        catSummary.frequency ? `${catSummary.frequency}复查` : "",
      ].filter(Boolean).join(" · ");
      const catRows = sorted.map((c) => {
        const cname = c.name || c.catalog || "未命名目录";
        const edition = c.edition || c.catalog_version || c.upstream_version || "—";
        const countTxt = c.count != null ? `${num(c.count)} 刊` : "—";
        const checkedTxt = c.last_checked || "—";
        const inactive = c.active_in_discipline === false;
        const tags = [];
        if (c.overridden) tags.push(`<span class="ov-cat-tag is-over">本地覆盖</span>`);
        if (c.private && !c.overridden) tags.push(`<span class="ov-cat-tag is-private">本地偏好</span>`);
        if (inactive) tags.push(`<span class="ov-cat-tag is-inactive">其他学科</span>`);
        const tip = [c.source ? `来源：${c.source}` : "", c.note || ""].filter(Boolean).join(" · ");
        return `<div class="ov-cat-row${inactive ? " is-inactive" : ""}"${tip ? ` title="${esc(tip)}"` : ""}>`
          + `<div class="ov-cat-name"><b>${esc(cname)}</b>${tags.join("")}</div>`
          + `<span class="ov-cat-edition">${esc(edition)}</span>`
          + `<span class="ov-cat-count">${esc(countTxt)}</span>`
          + `<span class="ov-cat-checked">核查 ${esc(checkedTxt)}</span>`
          + `</div>`;
      }).join("");
      catalogsFooter = `<details class="ov-catalogs"><summary><span><b>查看当前客观目录届期与核查日期</b>${catMetaBits ? `<small>${esc(catMetaBits)}</small>` : ""}</span><em>展开</em></summary>`
        + `<div class="ov-catalogs-body"><div class="ov-cat-list">${catRows}</div></div></details>`;
    }
    return { bandRows, breakdown, mappingCard, catalogsFooter };
  }

  // 概览卡：四档来源评价 + 全类型/目录明细。
  function overviewCard(d) {
    const cov = d.coverage || {};
    const zh = (d.by_lang || []).find((x) => /中/.test(x.lang)) || {};
    const wai = (d.by_lang || []).find((x) => /外/.test(x.lang)) || {};
    const compose = `<div class="ov-compose">
      <span><b>${num(cov.meta_indexed)}</b>总篇</span>
      <span><b>${num(withFulltext(cov))}</b>有全文附件</span>
      ${zh.n ? `<span><b>${num(zh.n)}</b>中文</span>` : ""}
      ${wai.n ? `<span><b>${num(wai.n)}</b>外文</span>` : ""}
    </div>`;
    // F3：显示当前锁定学科（中文名）+ 修改入口
    const go = d.grading_overview || {};
    DISC.id = go.discipline || d.grading_discipline || DISC.id;
    DISC.name = go.discipline_name || d.grading_discipline_name || d.grading_discipline || DISC.name || "法学";
    DISC.notice = go.notice || go.discipline_notice || d.grading_notice || DISC.notice || "";
    const discName = DISC.name;
    const discLine = `<div class="ov-disc"><span>当前学科：<b>${esc(discName)}</b> · <a id="ov-change-disc" class="dh-link">修改</a></span>${DISC.notice ? `<small>${esc(DISC.notice)}</small>` : ""}</div>`;
    const detail = gradingOverviewCard(d);
    let distBody = detail.bandRows;
    if (d.grading_pending) {
      distBody = `<p class="ov-dist-pending">分级分布计算中，请稍候…</p>`;
    }
    return `<div class="dcard span2 ov-library"><div class="ov-library-head"><div><h4>文库概况</h4>${compose}</div>${discLine}</div>
      <div class="ov-library-grid"><section class="ov-rating"><div class="ov-panel-head"><h5>评价分布</h5><small>按当前学科计算</small></div>${distBody}</section>${recentSection(d.recent)}</div>${detail.catalogsFooter || ""}</div>` +
      detail.breakdown + detail.mappingCard;
  }

  // 底部：横板四步示意图（替代原密排功能点文字；一页显示、自适应宽度）
  function agentGuideCard() {
    const step = (cls, badge, emoji, title, desc) =>
      `<div class="step ${cls}"><span class="ht-badge">${badge}</span><div class="step-top"></div>
        <div class="st-emoji">${emoji}</div><div class="st-title">${title}</div>
        <div class="st-desc">${desc}</div></div>`;
    const arrow = `<div class="arrow"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h13M13 6l6 6-6 6"/></svg></div>`;
    return `<div class="howto">
      <div class="ht-head">
        <img class="ht-mascot ht-mascot-light" src="/static/PaperPiggy.png" alt="PaperPiggy">
        <img class="ht-mascot ht-mascot-dark" src="/static/PaperPiggy-battle.png" alt="PaperPiggy">
        <div class="ht-head-txt">
          <div class="ht-h">四步用 Agent 驱动你的<span class="hl">本地知识库</span></div>
          <div class="ht-sub">你定研究问题与标准，Agent 负责检索、精读、核验与维护</div>
        </div>
        <button class="primary-btn ht-cta" id="dg-go">查看 Agent 接入方法 →</button>
      </div>
      <div class="flow">
        ${step("s1", "1", ic("database"), "完成基础建库", "连接 <b>Zotero</b> 或全文文件夹，建立题录与语义索引。")}
        ${arrow}
        ${step("s2", "2", ic("agent"), "连接 Agent", "在 Agent 页复制本机接入命令，把知识库接入 <b>Claude Code / Codex</b>。")}
        ${arrow}
        ${step("s3", "3", ic("search"), "布置研究任务", "先分<b>初稿 / 综述</b>，再按<b>少年司法 / 其他领域</b>走对应工作流。少年司法初稿会先精读核心文献原文，再参照三大刊实测结构列标题树与各章写作计划；你无异议就继续起草全文。批量精读、引证核验与定稿校核默认派子代理，正文各章不派。")}
        ${arrow}
        ${step("s4", "4", ic("wiki"), "沉淀研究成果", "成品存入<b>交付物</b>，可复用结论写入<b>综述库</b>。Agent 每次开工先读项目记忆，产生新的长期偏好或结论后再写回；各研究主题与作业经验分档存放，互不混用。")}
      </div>
      <div class="ht-foot"><span class="pig">🐷</span> PaperPiggy 管好文献和索引，剩下的研究流程交给 Agent</div>
    </div>`;
  }

  // 库总览·新手指引：只在库总览页启用左上角小猪；提示气泡以后端持久化状态为准，点过「知道了」跨更新永不再弹。
  function localBrandGuideTipSeen() {
    try { return localStorage.getItem(BRAND_GUIDE_TIP_KEY) === "1"; } catch (_) { return false; }
  }
  function syncBrandGuideTipVisibility(tab) {
    const tip = $("#brand-guide-tip"), opener = $("#brand-guide");
    if (!tip) return;
    const curTab = tab || $(".tab.active")?.dataset.tab || "dashboard";
    const canShow = curTab === "dashboard"
      && (!opener || opener.getAttribute("aria-disabled") !== "true")
      && brandGuideTipSeen === false
      && !localBrandGuideTipSeen();
    tip.hidden = !canShow;
  }
  function dismissBrandGuideTip() {
    brandGuideTipSeen = true;
    const tip = $("#brand-guide-tip");
    if (tip) tip.hidden = true;
    try { localStorage.setItem(BRAND_GUIDE_TIP_KEY, "1"); } catch (_) {}
    jpost("/setup/ui_prefs", { brand_guide_tip_seen: true }).catch(() => {});
  }
  async function fetchUiPrefs() {
    try {
      const r = await jget("/setup/ui_prefs");
      if (r && typeof r === "object") return r;
    } catch (_) {}
    try {
      const st = await jget("/setup/status");
      if (st && st.ui && typeof st.ui === "object") return st.ui;
    } catch (_) {}
    return null;
  }
  async function initUiPrefs() {
    const prefs = await fetchUiPrefs();
    if (!prefs) {
      syncBrandGuideTipVisibility();
      return;
    }
    uiPrefsLoaded = true;
    if (Array.isArray(prefs.hidden_workflows) && !agentLoaded) {
      agentHiddenWorkflows = Array.from(new Set(prefs.hidden_workflows.filter((x) => typeof x === "string" && x.trim())));
    }
    if (Array.isArray(prefs.workflow_groups) && !agentLoaded) {
      agentWorkflowGroups = normalizeWorkflowGroups(prefs.workflow_groups);
    }
    const localSeen = localBrandGuideTipSeen();
    if (brandGuideTipSeen === true) {
      if (prefs.brand_guide_tip_seen !== true) {
        jpost("/setup/ui_prefs", { brand_guide_tip_seen: true }).catch(() => {});
      }
    } else if (prefs.brand_guide_tip_seen === true) {
      brandGuideTipSeen = true;
      try { localStorage.setItem(BRAND_GUIDE_TIP_KEY, "1"); } catch (_) {}
    } else if (localSeen) {
      // 老用户平滑迁移：本地已看过而后端尚未记录时，静默回写到 data/settings.json，从此跨更新永久记住。
      brandGuideTipSeen = true;
      jpost("/setup/ui_prefs", { brand_guide_tip_seen: true }).catch(() => {});
    } else if (prefs.brand_guide_tip_seen === false) {
      brandGuideTipSeen = false;
    }
    syncBrandGuideTipVisibility();
  }
  function openHomeGuide() {
    const g = $("#home-guide"); if (!g) return;
    const vis = $("#hg-visual");
    if (vis && !vis.dataset.filled) {           // 首次打开时填四步可视化并接线其 CTA
      vis.innerHTML = agentGuideCard();
      vis.dataset.filled = "1";
      const go = $("#dg-go"); if (go) go.addEventListener("click", () => { closeHomeGuide(); switchTab("agent"); });
    }
    g.hidden = false;
    const body = g.querySelector(".ag-guide-body"); if (body) body.scrollTop = 0;
  }
  function closeHomeGuide() { const g = $("#home-guide"); if (g) g.hidden = true; }
  function syncHomeGuideTrigger(tab) {
    const opener = $("#brand-guide");
    if (!opener) return;
    const active = tab === "dashboard";
    opener.classList.toggle("is-inactive", !active);
    opener.setAttribute("aria-disabled", active ? "false" : "true");
    opener.setAttribute("aria-label", active ? "打开新手指引" : "PaperPiggy");
    opener.title = active ? "打开新手指引" : "";
    syncBrandGuideTipVisibility(tab);
  }
  (function wireHomeGuide() {
    const opener = $("#brand-guide"), tip = $("#brand-guide-tip"), tipClose = $("#brand-guide-tip-close");
    if (tip) tip.hidden = true; // 读取后端持久化状态前始终保持隐藏，绝不闪出
    if (opener) opener.addEventListener("click", () => {
      if (opener.getAttribute("aria-disabled") === "true") return;
      dismissBrandGuideTip(); openHomeGuide();
    });
    if (tipClose) tipClose.addEventListener("click", dismissBrandGuideTip);
    syncHomeGuideTrigger($(".tab.active")?.dataset.tab || "dashboard");
    const c = $("#home-guide-close"); if (c) c.addEventListener("click", closeHomeGuide);
    const t2a = $("#hg-to-agent"); if (t2a) t2a.addEventListener("click", () => { closeHomeGuide(); switchTab("agent"); });
    document.addEventListener("keydown", (e) => { const g = $("#home-guide"); if (e.key === "Escape" && g && !g.hidden) closeHomeGuide(); });
  })();

  // 全文深索进度卡（读 /index/status；点击跳到浏览 tab 的「仅题录」筛选）
  function deepProgressCard(st) {
    if (!st) return "";
    const withPdf = withFulltext(st), deep = st.deep_done || 0;
    if (withPdf <= 0) {
      return `<div class="dcard span2 deep-prog">
        <h4>深索进度</h4>
        <p class="dcard-sub">把全文附件拆成可检索片段后，回答与综述可回溯到页码、章节、段落或行号</p>
        <div class="hbar deep-prog-bar"><span class="track"><span class="fill" style="width:0%;background:var(--ok)"></span></span><span class="val">0%</span></div>
        <p class="deep-prog-txt">暂无可深索文献</p></div>`;
    }
    const xc = extractCounts(st), blocked = xc.blocked;
    const processed = Math.min(withPdf, deep + blocked);
    const rawPct = (processed / withPdf) * 100;
    const barPct = processed > 0 ? Math.max(3, Math.round(rawPct)) : 0;   // 有成果就留一条可见的进度条，避免 2/1443 显示 0%
    const pctLabel = (processed > 0 && rawPct < 1) ? "<1%" : Math.round(rawPct) + "%";
    const remain = Math.max(0, withPdf - deep - blocked);
    const clickable = remain > 0;
    const bar = `<span class="track"><span class="fill" style="width:${barPct}%;background:var(--ok)"></span></span>`;
    const txt = (remain > 0
      ? `已深索 <b>${num(deep)}</b> / 有全文附件 ${num(withPdf)} 篇，还有 ${num(remain)} 篇可深索`
      : (blocked > 0
          ? `已深索 <b>${num(deep)}</b> / 有全文附件 ${num(withPdf)} 篇；可处理正文已完成（${extractCountsText(st)}）`
          : `已深索 <b>${num(deep)}</b> / 有全文附件 ${num(withPdf)} 篇，已全部深索完成 ${ic("check")}`)) + sacFrag(st);
    // 查看「已深索了哪些」（跳到浏览的「已深索」筛选）。整卡可点→浏览挑未深索去深索。
    const seeLink = deep > 0 ? `<span class="deep-prog-see" id="deep-prog-see">查看已深索 ${num(deep)} 篇 →</span>` : "";
    return `<div class="dcard span2 deep-prog${clickable ? " clickable" : ""}"${clickable ? ' id="deep-prog-card"' : ""}>
      <h4>深索进度</h4>
      <p class="dcard-sub">只有<b>深索过</b>的文献才能精读原文、定位页码和跨篇综合；未深索文献仅支持题录检索。</p>
      <div class="hbar deep-prog-bar">${bar}<span class="val">${pctLabel}</span></div>
      <p class="deep-prog-txt">${txt}${seeLink}</p></div>`;
  }

  function _goDeepBrowse(filter) {
    BR.deepFilter = filter; BR.sourceType = ""; BR.objectiveLabel = ""; BR.query = ""; BR.sort = "recommend";
    setLibrarySearchMode("metadata", false);
    const q = $("#q"); if (q) q.value = "";
    const df = $("#bl-deep-filter"); if (df) df.value = filter;
    const tf = $("#bl-type-filter"); if (tf) tf.value = "";
    const bs = $("#bl-sort"); if (bs) bs.value = "recommend";
    const firstBrowse = !browseLoaded;
    switchTab("browse");
    if (!firstBrowse) selectCollection(null, "全部", null, true);
  }
  function renderDashboard(d, status) {
    const cov = d.coverage || {};
    const health = d.health || {};
    const st = status || {};
    const withPdf = withFulltext(st), deep = st.deep_done || 0;
    const xc = extractCounts(st), blocked = xc.blocked;
    const remain = Math.max(0, withPdf - deep - blocked);
    const processed = Math.min(withPdf, deep + blocked);
    const rawPct = withPdf ? (processed / withPdf) * 100 : 0;
    const barPct = processed > 0 ? Math.max(3, Math.round(rawPct)) : 0;
    const pctLabel = withPdf === 0 ? "—" : (processed > 0 && rawPct < 1 ? "<1%" : Math.round(rawPct) + "%");
    // 第②步 检索摘要 的进度（分母＝已深索数，摘要只对已深索的篇有意义）
    const sac = st.sac_done || 0;
    const sacInvalid = st.sac_invalid || 0;
    const sacMissing = st.sac_missing == null ? Math.max(0, deep - sac - sacInvalid) : st.sac_missing;
    const sacRawPct = deep > 0 ? (sac / deep) * 100 : 0;
    const sacBarPct = sac > 0 ? Math.max(3, Math.round(sacRawPct)) : 0;
    const sacPctLabel = deep === 0 ? "—" : (sac > 0 && sacRawPct < 1 ? "<1%" : Math.round(sacRawPct) + "%");
    const sacGap = Math.max(0, deep - sac);
    const bf = st.sac_backfill || {};
    // 概览条（深色）：一句话 + 数字 + 知识库建设两步（① 深索 / ② 检索摘要），各一条独立进度条
    const header = `<div class="dash-hero">
      <div class="dh-left">
        <div class="dh-title">${esc(health.one_liner || "知识库总览")}</div>
        <div class="dh-sub">题录 ${num(cov.meta_indexed)} 篇 · 有全文附件 ${num(withFulltext(cov))} 篇 · 已深索 ${num(cov.deep_indexed)} 篇</div>
        <button class="dash-refresh" data-act="refresh-dash" title="刷新统计进度与最近入库；后台任务推进或外部 Agent 修改文库后，点击即可看到最新状态。">${ic("refresh")} 刷新</button>
      </div>
      <div class="dh-deep">
        <div class="dh-step">
          <div class="dh-deep-h"><b>① 深索</b><span>${pctLabel}</span></div>
          <div class="hbar dh-bar"><span class="track"><span class="fill" style="width:${barPct}%;background:var(--ok)"></span></span></div>
          <div class="dh-deep-txt">${withPdf === 0 ? "暂无可深索文献。" : (remain > 0
              ? `全文拆成可检索片段后可回溯原文位置。已深索 <b>${num(deep)}</b>/${num(withPdf)} 篇，待深索 ${num(remain)} 篇。`
               : (blocked > 0
                   ? `可处理正文已完成 ${ic("check")}，其余待处理：${extractCountsText(st)}。修复附件后可在「深索详情」重试；PDF OCR 在本地运行。`
                  : `全部全文附件已深索 ${ic("check")}`))}
            ${deep > 0 ? `<a class="dh-link" id="dash-see-deep">查看已深索 ${num(deep)} 篇 →</a>` : ""}
            ${remain > 0 ? `<a class="dh-link" id="dash-go-deep">深索全部未深索文献 →</a>` : ""}
            ${withPdf > 0 ? `<a class="dh-link dash-deep-detail" id="dash-deep-detail">深索详情 / 暂停 →</a>` : ""}</div>
        </div>
        <div class="dh-step">
          <div class="dh-deep-h"><b>② 检索摘要</b><span>${sacPctLabel}</span></div>
          <div class="hbar dh-bar"><span class="track"><span class="fill" style="width:${sacBarPct}%;background:var(--info)"></span></span></div>
          <div class="dh-deep-txt">${deep === 0
              ? "先完成 ① 深索，再为文献生成检索摘要。"
              : (bf.running
                  ? `<span class="sac-bf-run">${ic("summary")} ${esc(bf.phase || "生成中")} ${num(bf.done || 0)}/${num(bf.total || 0)}…</span>`
                  : (sacGap > 0
                       ? `有效摘要 <b>${num(sac)}</b>/${num(deep)} 篇（${[sacInvalid ? `<b>${num(sacInvalid)}</b> 篇异常` : "", sacMissing ? `<b>${num(sacMissing)}</b> 篇缺失` : ""].filter(Boolean).join("，")}）。异常摘要不计完成，修复并重新嵌入后才生效。 <a class="sac-bf-btn" data-act="sac-backfill" role="button" tabindex="0" title="修复异常摘要、补全缺失摘要并重新嵌入。按设置中的自动生成来源处理，只影响这些文献，可在后台运行。">${ic("summary")} 修复 / 补全摘要</a>`
                       : `全部摘要已通过质量检查 ${ic("check")}`))}</div>
        </div>
        ${(remain > 0 || sacGap > 0) ? `<div class="dh-deep-note">① 深索把全文拆成可检索片段，支持精读、定位原文和跨篇综合；② 检索摘要为每篇补充主题摘要作为检索前缀，提升命中率。两步均可在后台运行，不影响当前操作。</div>` : ""}
      </div></div>`;
    // EN-F1：综述库体检角标——/stats 带 wiki_lint（后端读 data/state/wiki_lint.json；没有该键=没体检过，不显示）。
    // gist 点名 drift（综述与库脱节）是头号失败模式——有待理顺项时在首页给一条显眼入口，点击直达体检面板
    const wl = d.wiki_lint || null;
    const lintLine = (wl && wl.issues > 0)
      ? `<div class="dash-lint" id="dash-lint" role="button" tabindex="0" title="上次体检：${esc(wl.checked_at || "未知时间")}。点击前往综述库查看体检详情">${ic("stethoscope")} 综述库有 <b>${num(wl.issues)}</b> 处待整理（孤立页、过时页或断链等）→</div>`
      : "";
    $("#dash").innerHTML = header + lintLine
      + `<div class="dash-grid dash-2col">${overviewCard(d)}</div>`;
    // 事件
    const seeD = $("#dash-see-deep"); if (seeD) seeD.addEventListener("click", () => _goDeepBrowse("yes"));
    const goD = $("#dash-go-deep"); if (goD) goD.addEventListener("click", async () => {
      goD.textContent = "正在开始全量深索…";
      try { const r = await jpost("/index/deep", { scope: "all" });
        if (r && r.ok === false) { goD.textContent = "已有任务在运行，请稍后再试"; }
        else { poll(); goD.textContent = "已开始后台深索，进度见顶部"; }
      } catch (e) { goD.textContent = "启动失败：" + (e.message || e); }
    });
    const ddD = $("#dash-deep-detail"); if (ddD) ddD.addEventListener("click", openDeepPanel);   // K1：库总览深索卡 → 深索详情面板
    // EN-F1：点体检角标 → 切到综述库并自动展开体检面板（runLint 是开关式：仅在收起时调，避免把已开的面板反手关掉）
    const dlint = $("#dash-lint");
    if (dlint) {
      const goLint = () => {
        switchTab("wiki");
        const lp = $("#wk-lint-panel");
        if (lp && lp.hidden) runLint();
      };
      dlint.addEventListener("click", goLint);
      dlint.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); goLint(); } });
    }
    const chD = $("#ov-change-disc"); if (chD) chD.addEventListener("click", (e) => { e.preventDefault(); openSettings("sec-discipline"); });  // F3：修改学科
    $$(".ov-break-tabs button").forEach((tab) => tab.addEventListener("click", () => {
      const kind = tab.dataset.breakKind;
      $$(".ov-break-tabs button").forEach((x) => { const on = x === tab; x.classList.toggle("active", on); x.setAttribute("aria-selected", on ? "true" : "false"); });
      $$(".ov-break-panel").forEach((x) => x.classList.toggle("active", x.dataset.breakPanel === kind));
    }));
    $$(".ov-break-more").forEach((b) => b.addEventListener("click", () => {
      const chips = b.closest(".ov-chips"), expanded = chips.classList.toggle("expanded");
      b.textContent = expanded ? "收起" : `展开其余 ${b.dataset.extraCount || ""} 项`;
    }));
    $$(".ov-type-chip").forEach((b) => b.addEventListener("click", () => {
      BR.sourceType = b.dataset.sourceType || ""; BR.objectiveLabel = ""; BR.query = "";
      setLibrarySearchMode("metadata", false);
      const q = $("#q"); if (q) q.value = "";
      const ts = $("#bl-type-filter"); if (ts) ts.value = BR.sourceType;
      BR.scope = { type: "all", id: null, name: b.dataset.sourceName || "全部" };
      switchTab("browse");
      if (browseLoaded) applyScope("all", null, b.dataset.sourceName || "全部", null, true);
    }));
    $$(".ov-label-chip").forEach((b) => b.addEventListener("click", () => {
      BR.objectiveLabel = b.dataset.objectiveLabel || ""; BR.sourceType = ""; BR.query = "";
      setLibrarySearchMode("metadata", false);
      const q = $("#q"); if (q) q.value = "";
      const ts = $("#bl-type-filter"); if (ts) ts.value = "";
      BR.scope = { type: "all", id: null, name: "全部" };
      switchTab("browse");
      if (browseLoaded) applyScope("all", null, "全部", null, true);
    }));
    $$(".ov-map-select").forEach((sel) => sel.addEventListener("change", async () => {
      const old = sel.dataset.savedValue || "";
      const msg = sel.closest(".ov-mapping")?.querySelector(".ov-map-msg");
      sel.disabled = true; if (msg) msg.textContent = "正在保存映射…";
      try {
        await jpost(sel.dataset.updateUrl || "/grading/mapping", { mapping_id: sel.dataset.mappingId, band: sel.value });
        sel.dataset.savedValue = sel.value;
        if (msg) msg.textContent = "评价与检索排序已更新，无需重建索引；客观标签保持不变。";
        if (browseLoaded) loadPapers();
        setTimeout(() => loadDashboard("silent"), 300);
      } catch (e) {
        if (old) sel.value = old;
        if (msg) msg.textContent = "保存失败：" + (e.message || e);
      } finally { sel.disabled = false; }
    }));
    $$(".ov-map-reset").forEach((b) => b.addEventListener("click", async () => {
      const msg = b.closest(".ov-mapping")?.querySelector(".ov-map-msg");
      b.disabled = true; if (msg) msg.textContent = "正在恢复默认…";
      try {
        await jpost("/grading/mapping", { mapping_id: b.dataset.mappingId, band: null });
        if (browseLoaded) loadPapers();
        await loadDashboard("silent");
        flashToast("已恢复这一项的默认评价；无需重建索引。");
      } catch (e) {
        if (msg) msg.textContent = "恢复失败：" + (e.message || e);
        b.disabled = false;
      }
    }));
    const resetAll = $("#ov-map-reset-all");
    if (resetAll) resetAll.addEventListener("click", async () => {
      const ok = await uiConfirm("将恢复当前学科的全部出厂评价规则。单篇手动改档、客观标签和索引都不会改变。", {
        title: "恢复全部默认评价", okText: "恢复全部默认", danger: true,
      });
      if (!ok) return;
      resetAll.disabled = true;
      try {
        await jpost("/grading/mapping/reset", {});
        if (browseLoaded) loadPapers();
        await loadDashboard("silent");
        flashToast("当前学科已恢复全部默认评价；无需重建索引。");
      } catch (e) {
        resetAll.disabled = false;
        const msg = resetAll.closest(".ov-mapping")?.querySelector(".ov-map-msg");
        if (msg) msg.textContent = "恢复失败：" + (e.message || e);
      }
    });
    const exp = $("#rc-expand"); if (exp) exp.addEventListener("click", _goBrowseRecent);
    // R10：库总览「最近入库」的深索按钮自己 try/finally 恢复文字并用浮层反馈（不写进隐藏的浏览页 #bl-msg）
    $$(".rc-deep").forEach((b) => b.addEventListener("click", async () => {
      const old = b.textContent; b.disabled = true; b.textContent = "…";
      try {
        const r = await jpost("/index/deep", { scope: "keys:" + b.dataset.key });
        if (r && r.ok === false) { flashToast("已有任务在运行，请稍后再试。"); }
        else { localStorage.removeItem("localkb.deepDismissed"); flashToast("已开始后台深索这篇文献，进度见顶部。"); poll(); }
      } catch (e) { flashToast("启动深索失败：" + (e.message || e)); }
      finally { b.disabled = false; b.textContent = old; }
    }));
  }

  async function loadDashboard(mode) {
    if (mode !== "silent") $("#dash").innerHTML = `<div class="dash-loading">加载库统计中…</div>`;
    try {
      // 并发拉统计 + 深索状态（status 失败不阻断仪表盘）
      const [d, status] = await Promise.all([
        jget("/stats"),
        jget("/index/status").catch(() => null),
      ]);
      if (d && (!d.grading_overview || !Array.isArray(d.grading_overview.catalog_editions))) {
        const catRes = await jget("/grading/catalogs").catch(() => null);
        if (catRes && Array.isArray(catRes.catalogs)) {
          d.grading_overview = Object.assign({}, d.grading_overview || {}, {
            catalog_editions: catRes.catalogs,
            catalog_summary: {
              frequency: catRes.frequency || "",
              last_checked: catRes.last_checked || "",
              next_check: catRes.next_check || "",
              due: catRes.due || 0,
            },
          });
        }
      }
      renderDashboard(d, status);
      updateExamplesFromStats(d);   // UX13：顺手用最近入库标题刷新检索示例词（复用本次 /stats，不另打接口）
      dashLoaded = true;   // 仅加载成功才置位；失败保持 false，切回自动重试
    } catch (e) {
      $("#dash").innerHTML = `<div class="dash-loading">统计加载失败：${esc(e.message)}<br>请先完成基础建库后再查看</div>`;
    }
  }

  // ══════════════════════════════════════════
  //  浏览（左树 + 右列表 + 选择性深索）
  // ══════════════════════════════════════════
  // scope 统一左树选择态（type: all|zotero|topic|kbcat），取代旧的 collection/topic 两两互清。
  const BR = { scope: { type: "all", id: null, name: "全部" },
               query: "", deepFilter: "", sourceType: "", objectiveLabel: "", sort: "ingested", papers: [], selected: new Set(),
               cats: [], reqSeq: 0, topicIv: null, total: 0 };   // cats：缓存 /kb/categories；reqSeq：B5 守卫；topicIv：R12 主题轮询句柄；total：W1 分页总数

  // 左侧收藏夹树（递归渲染，默认折叠，只展开有子节点的第一层由用户点开）
  function treeNodeEl(node, depth) {
    const wrap = document.createElement("div");
    wrap.className = "bt-node";
    const hasKids = node.children && node.children.length;
    const row = document.createElement("div");
    row.className = "bt-row";
    row.style.paddingLeft = (8 + depth * 14) + "px";
    row.dataset.path = node.path;
    // 双数字「已深索/总数」：总数用 count_deep（该夹+子孙的题录合计），已深索用后端实时算的 count_indexed。
    // 旧版只显示已深索数 → 新库首次满屏 0 像空库，是最劝退的首因。
    const tot = node.count_deep || 0, ind = node.count_indexed || 0;
    row.innerHTML =
      `<span class="bt-caret ${hasKids ? "" : "leaf"}">${hasKids ? "▸" : ""}</span>` +
      `<span class="bt-nm" title="${esc(node.name)}">${esc(node.name)}</span>` +
      `<span class="bt-cnt" title="已深索 ${num(ind)} / 共 ${num(tot)} 篇">${num(ind)}/${num(tot)}</span>`;
    wrap.appendChild(row);
    let kidsBox = null;
    if (hasKids) {
      kidsBox = document.createElement("div");
      kidsBox.className = "bt-kids"; kidsBox.hidden = true;
      node.children.forEach((c) => kidsBox.appendChild(treeNodeEl(c, depth + 1)));
      wrap.appendChild(kidsBox);
    }
    const caret = row.querySelector(".bt-caret");
    // 点箭头：仅展开/折叠；点名字：选中该收藏夹加载文献
    caret.addEventListener("click", (e) => {
      e.stopPropagation();
      if (!hasKids) return;
      kidsBox.hidden = !kidsBox.hidden;
      caret.textContent = kidsBox.hidden ? "▸" : "▾";
      caret.classList.toggle("open", !kidsBox.hidden);
    });
    row.addEventListener("click", () => selectCollection(node.path, node.name, row));
    return wrap;
  }

  // 换收藏夹/主题时默认把文献筛选清回「全部」，否则上次的 OCR/摘要等筛选会继续收窄新范围，
  // 让人误以为该收藏夹/主题只有那几篇。库总览的「查看已深索/去深索」入口用 keepFilter 保留筛选。
  function resetDeepFilter() {
    BR.deepFilter = "";
    const df = $("#bl-deep-filter"); if (df) df.value = "";
  }

  // 统一切换左树范围：设 scope、清筛选（除非 keep）、统一高亮、加载文献。
  function applyScope(type, id, name, rowEl, keep) {
    BR.scope = { type, id, name: name || "全部" };
    if (!keep) resetDeepFilter();
    $("#bt-all").classList.toggle("active", type === "all");
    $$("#bt-tree .bt-row").forEach((r) => r.classList.remove("active"));
    $$("#bt-topics .bt-topic").forEach((c) => c.classList.remove("active"));
    $$("#bt-kbcats .kbcat").forEach((c) => c.classList.remove("active"));
    if (rowEl && type !== "all") rowEl.classList.add("active");
    if (LIBRARY_MODE === "semantic") {
      if ($("#q").value.trim()) doSearch();
      else $("#s-msg").textContent = `当前范围：${BR.scope.name}。输入研究问题开始检索。`;
    } else loadPapers();
  }
  // 薄封装（保留原签名，兼容既有调用点）：收藏夹 / AI 主题 / 知识库分类
  function selectCollection(path, name, rowEl, keepFilter) {
    applyScope(path ? "zotero" : "all", path, name || "全部", rowEl, keepFilter);
  }
  function selectTopic(id, name, chipEl) { applyScope("topic", id, name, chipEl); }
  function selectKbCat(id, name, el) { applyScope("kbcat", id, name, el); }

  async function loadTopics() {
    const box = $("#bt-topics");
    try {
      const d = await jget("/topics");
      const topics = d.topics || [];
      box.innerHTML = "";
      if (!topics.length) {
        // 空态区分：无索引→引导去检索引擎；已索引→引导点「生成主题」
        const st = lastIdxStatus || {};
        const hasVec = st.mode === "full";
        box.innerHTML = hasVec
          ? `<div class="bt-hint">暂无 AI 主题。点击上方「${ic("refresh")} 生成主题」自动归类文献。</div>`
          : `<div class="bt-hint">AI 主题按语义向量自动归类文献，需先建立语义或深索索引。
             <a class="ag-link" id="bt-topics-goengine">前往「设置 → 检索 → 检索引擎」</a></div>`;
        const g = $("#bt-topics-goengine"); if (g) g.addEventListener("click", () => openSettings("sec-engine"));
        return;
      }
      topics.forEach((t) => {
        const chip = document.createElement("span");
        chip.className = "bt-topic";
        chip.title = t.name;
        chip.innerHTML = `<span class="tp-nm">${esc(t.name)}</span><span class="tp-cnt" title="已深索/总篇数">${num(t.deep || 0)}/${num(t.size)}</span>`;
        chip.addEventListener("click", () => {
          // 再点已选中的主题 → 取消，回到全库
          if (BR.scope.type === "topic" && BR.scope.id === t.id) { selectCollection(null, "全部", null); return; }
          selectTopic(t.id, t.name, chip);
        });
        box.appendChild(chip);
      });
    } catch (e) {
      box.innerHTML = `<div class="bt-loading">主题加载失败：${esc(e.message)}</div>`;
    }
  }

  async function loadBrowse() {
    const src = await ensureSource();
    loadTopics(); // AI/知识库分类：两模式都要
    loadKbCats(); // 知识库分类（用户自建）
    // 副本#8：「全部文献」后显示总篇数（原为收藏夹数「N 夹」），两种数据源模式都设
    jget("/health").then((h) => {
      const n = h && (h.papers != null ? h.papers : h.n);
      // F10：全部文献显示 已深索/总数（与图例「数字＝已深索/总篇数」一致）
      $("#bt-all-cnt").textContent = n != null ? (num(h.deep || 0) + "/" + num(n) + " 篇") : "";
    }).catch(() => {});
    const zsec = $("#bt-zotero-sec");
    if (src === "folder") {
      // 文件夹模式：整块隐藏 Zotero 分类区，不请求 /categories
      if (zsec) zsec.hidden = true;
      browseLoaded = true;
      loadPapers();
      return;
    }
    if (zsec) zsec.hidden = false;
    try {
      const d = await jget("/categories");
      const box = $("#bt-tree"); box.innerHTML = "";
      (d.tree || []).forEach((n) => box.appendChild(treeNodeEl(n, 0)));
      if (!(d.tree || []).length) box.innerHTML = `<div class="bt-loading">（无收藏夹）</div>`;
      // 仅导入有 PDF 时提示：分类篇数为 Zotero 原始数量，无 PDF 的未进库
      if (APP.importOnlyPdf && !$("#bt-onlypdf-note")) {
        const note = document.createElement("div");
        note.id = "bt-onlypdf-note"; note.className = "bt-hint";
        note.textContent = "已开启「只导入有全文附件」：下方分类篇数为 Zotero 原始计数，不含全文附件的纯题录未入库。";
        box.parentNode.insertBefore(note, box);
      }
      browseLoaded = true;   // 仅收藏夹加载成功才置位；失败保持 false，切回自动重试
    } catch (e) {
      $("#bt-tree").innerHTML = `<div class="bt-loading">收藏夹加载失败：${esc(e.message)}</div>`;
    }
    loadPapers(); // 默认加载全库推荐
  }

  // 🔄 文献页整体刷新：重取左树/总数/主题/知识库分类 + 按当前范围重拉列表。
  //   覆盖「纯新增入库 / 外部 agent 建库」这类后台轮询扳机（深索/SAC 计数）照不到、原本要切页或重开才刷的场景。
  //   刻意不置 browseLoaded=false（不整页重建，保留当前范围/选择），只重取会 stale 的那几块。
  async function refreshBrowse() {
    loadTopics();
    loadKbCats();
    jget("/health").then((h) => {
      const n = h && (h.papers != null ? h.papers : h.n);
      $("#bt-all-cnt").textContent = n != null ? (num(h.deep || 0) + "/" + num(n) + " 篇") : "";
    }).catch(() => {});
    try {
      const src = await ensureSource();
      if (src !== "folder") {
        const d = await jget("/categories");
        const box = $("#bt-tree");
        if (box) {
          box.innerHTML = "";
          (d.tree || []).forEach((n) => box.appendChild(treeNodeEl(n, 0)));
          if (!(d.tree || []).length) box.innerHTML = `<div class="bt-loading">（无收藏夹）</div>`;
        }
      }
    } catch (e) { /* 左树刷新失败不阻断列表刷新 */ }
    await loadPapers();   // 按当前 BR.scope 重拉列表
  }

  // ── F10：知识库分类（自建）左树区渲染 + CRUD + 右键加入 ──
  function toast(msg) { const el = $("#bl-msg"); if (el) el.textContent = msg; }
  async function loadKbCats() {
    try {
      const d = await jget("/kb/categories");
      BR.cats = d.categories || [];
      const box = $("#bt-kbcats"); if (!box) return;
      box.innerHTML = "";
      BR.cats.forEach((c) => {
        const el = document.createElement("div");
        el.className = "kbcat";
        if (BR.scope.type === "kbcat" && BR.scope.id === c.id) el.classList.add("active");
        el.innerHTML =
          `<span class="kbcat-nm" title="${esc(c.name)}">${esc(c.name)}</span>` +
          `<span class="kbcat-cnt" title="已深索 ${num(c.deep_count)} / 共 ${num(c.count)}${c.pending ? "；" + num(c.pending) + " 篇排队深索中" : ""}">` +
            `${num(c.deep_count)}/${num(c.count)}${c.pending ? ` ${ic("clock")}${num(c.pending)}` : ""}</span>` +
          `<button class="kbcat-menu" title="重命名 / 删除" aria-label="重命名或删除">${ic("more-horizontal")}</button>`;
        el.addEventListener("click", (e) => {
          if (e.target.closest(".kbcat-menu")) return;
          selectKbCat(c.id, c.name, el);
        });
        el.querySelector(".kbcat-menu").addEventListener("click", (e) => {
          e.stopPropagation(); openKbCatMenu(c, e.currentTarget);
        });
        // 拖拽落点：把文献卡拖到此分类上即加入
        el.addEventListener("dragover", (e) => {
          if ((e.dataTransfer.types || []).includes("application/x-kb-keys")) { e.preventDefault(); el.classList.add("drop-hi"); }
        });
        el.addEventListener("dragleave", () => el.classList.remove("drop-hi"));
        el.addEventListener("drop", (e) => {
          e.preventDefault(); el.classList.remove("drop-hi");
          try {
            const keys = JSON.parse(e.dataTransfer.getData("application/x-kb-keys") || "[]");
            if (keys.length) addKeysToCat(c.id, keys);
          } catch (_) {}
        });
        box.appendChild(el);
      });
    } catch (e) { const b = $("#bt-kbcats"); if (b) b.innerHTML = `<div class="bt-loading">分类加载失败：${esc(e.message)}</div>`; }
  }
  // 分类的「重命名 / 删除」小菜单（复用 #ctx-menu 浮层）
  function openKbCatMenu(c, anchor) {
    const m = $("#ctx-menu"); if (!m) return;
    const r = anchor.getBoundingClientRect();
    m.innerHTML =
      `<div class="ctx-h">${esc(c.name)}</div>` +
      `<div class="ctx-item ctx-agent">${ic("agent")} 复制「让 Agent 处理本分类」的话</div>` +
      `<div class="ctx-item ctx-rename">${ic("edit")} 重命名</div>` +
      `<div class="ctx-item danger ctx-del">${ic("trash")} 删除分类</div>`;
    m.style.left = Math.min(r.left, window.innerWidth - 220) + "px"; m.style.top = (r.bottom + 2) + "px"; m.hidden = false;
    m.querySelector(".ctx-agent").addEventListener("click", async () => {
      m.hidden = true;
      // 生成一段可直接发给 Claude Code / Codex 的话，让 agent 限定在本分类工作
      const prompt2 = `请用 localkb 的 search_localkb 工具，将 category 设为「${c.id}」，检索并综述我知识库中「${c.name}」分类下的文献（这组文献已在 PaperPiggy 中筛选并深索）；每个论点标注原文页码，最后调用 build_digest 存成带印刷页引注的资料汇编。`;
      try { await navigator.clipboard.writeText(prompt2); toast(`已复制发送给 Agent 的提示语（分类「${c.name}」），直接粘贴到 Claude Code 或 Codex 即可。`); }
      catch (e) {
        const ta = document.createElement("textarea"); ta.value = prompt2; ta.style.position = "fixed"; ta.style.opacity = "0";
        document.body.appendChild(ta); ta.select(); try { document.execCommand("copy"); toast("已复制发送给 Agent 的提示语。"); } catch (_) { toast("复制失败，请手动选中"); } document.body.removeChild(ta);
      }
    });
    m.querySelector(".ctx-rename").addEventListener("click", async () => {
      m.hidden = true;
      const name = await askText("重命名分类", c.name); if (!name) return;
      // BF12：裸 fetch 对 4xx 不抛错，重名/非法名会被静默吞掉——改走 jsend 读后端人话，成功才刷新
      try { await jsend("/kb/categories/" + encodeURIComponent(c.id), "PATCH", { name }); loadKbCats(); }
      catch (e) { toast("重命名失败：" + e.message); }
    });
    m.querySelector(".ctx-del").addEventListener("click", async () => {
      m.hidden = true;
      if (!(await uiConfirm("只删除这个分类清单，不会删除文献，也不会撤销已完成的深索。",
            { title: `删除分类「${c.name}」？`, okText: "删除", danger: true }))) return;
      try {
        // BF12：同重命名——jsend 抛出真实失败原因，成功才切范围/刷新列表
        await jsend("/kb/categories/" + encodeURIComponent(c.id), "DELETE");
        if (BR.scope.type === "kbcat" && BR.scope.id === c.id) selectCollection(null, "全部", null);
        loadKbCats();
      } catch (e) { toast("删除失败：" + e.message); }
    });
  }
  // 右键「加入分类▸」菜单
  function openAddToCatMenu(keys, x, y) {
    const m = $("#ctx-menu"); if (!m) return;
    m.innerHTML =
      `<div class="ctx-h">加入分类（${keys.length} 篇）</div>` +
      BR.cats.map((c) => `<div class="ctx-item" data-id="${esc(c.id)}">${ic("folder")} ${esc(c.name)}</div>`).join("") +
      `<div class="ctx-item ctx-new">${ic("folder-plus")} 新建分类…</div>`;
    m.style.left = Math.min(x, window.innerWidth - 200) + "px"; m.style.top = Math.min(y, window.innerHeight - 60) + "px"; m.hidden = false;
    m.querySelectorAll(".ctx-item[data-id]").forEach((it) =>
      it.addEventListener("click", () => addKeysToCat(it.dataset.id, keys)));
    m.querySelector(".ctx-new").addEventListener("click", async () => {
      const name = await askText("新分类名称", "", "如：认罪认罚从宽"); if (!name) return;
      try {
        const r = await jpost("/kb/categories", { name });
        if (r.ok) { await loadKbCats(); addKeysToCat(r.id, keys); }
      } catch (e) { toast("新建分类失败：" + e.message); }
    });
  }
  async function addKeysToCat(cid, keys) {
    $("#ctx-menu").hidden = true;
    try {
      const r = await jpost(`/kb/categories/${encodeURIComponent(cid)}/members`, { keys });
      const bits = [`已加入 ${num((r.added || []).length)} 篇`];
      if (r.queued) bits.push(`其中 ${num(r.queued)} 篇有全文附件，已加入深索队列`);
      if ((r.no_pdf || []).length) bits.push(`${num(r.no_pdf.length)} 篇无全文附件，仅保留题录`);
      if ((r.already_deep || []).length) bits.push(`${num(r.already_deep.length)} 篇此前已深索`);
      if ((r.already || []).length) bits.push(`${num(r.already.length)} 篇已在当前分类中`);
      toast(bits.join("；") + "。");
      loadKbCats();
      if (r.queued) poll();   // 让顶栏进度接管
    } catch (e) { toast("加入分类失败：" + e.message); }
  }
  // ── 左树交互：新建分类 / 收起两区 / 点标题看全部已深索 / 生成AI主题 ──
  (function wireBrowseChrome() {
    const b = $("#bt-kbcat-new");
    if (b) b.addEventListener("click", async () => {
      const name = await askText("新分类名称", "", "如：认罪认罚从宽"); if (!name) return;
      try { const r = await jpost("/kb/categories", { name }); if (r.ok) loadKbCats(); }
      catch (e) { toast("新建分类失败：" + e.message); }
    });
    // 手动分类默认展开；AI 分类与 Zotero 分类默认收起。用户调整后记住选择。
    const applyCollapse = () => {
      const st = safeParse(localStorage.getItem("localkb.btCollapse"), {});
      const defaults = { kbc: false, topics: true, zot: true };
      // 各分区约定：#bt-{sec}-body（topics / kbc / zot）——按 caret 的 data-sec 统一收放
      $$(".bt-caret2").forEach((c) => {
        const body = $("#bt-" + c.dataset.sec + "-body");
        const collapsed = st[c.dataset.sec] == null ? !!defaults[c.dataset.sec] : !!st[c.dataset.sec];
        if (body) body.hidden = collapsed;
        c.textContent = collapsed ? "▸" : "▾";
      });
    };
    $$(".bt-caret2").forEach((c) => c.addEventListener("click", (e) => {
      e.stopPropagation();
      const st = safeParse(localStorage.getItem("localkb.btCollapse"), {});
      const defaults = { kbc: false, topics: true, zot: true };
      const collapsed = st[c.dataset.sec] == null ? !!defaults[c.dataset.sec] : !!st[c.dataset.sec];
      st[c.dataset.sec] = !collapsed;
      localStorage.setItem("localkb.btCollapse", JSON.stringify(st));
      applyCollapse();
    }));
    applyCollapse();
    // 点「知识库分类（已深索）」标题 → 显示全部已深索文献
    const kbcTitle = $("#bt-kbc-title");
    if (kbcTitle) kbcTitle.addEventListener("click", () => {
      BR.deepFilter = "yes";
      const df = $("#bl-deep-filter"); if (df) df.value = "yes";
      applyScope("all", null, "全部已深索", null, true);
    });
    // 「🔄 生成主题」→ 后台 AI 聚类归类已深索文献
    const gen = $("#bt-topics-gen");
    if (gen) gen.addEventListener("click", async () => {
      if (BR.topicIv) { clearInterval(BR.topicIv); BR.topicIv = null; }   // R12：先清上一次泄漏的轮询
      gen.disabled = true; const old = gen.innerHTML; gen.innerHTML = `${ic("refresh")} 归类中…`;
      const restore = () => { gen.disabled = false; gen.innerHTML = old; };
      try {
        const r = await jpost("/topics/rebuild", {});
        if (!r.ok) { toast(r.msg || "无法生成主题"); restore(); return; }
        // 轮询完成：加最大次数上限（约 5 分钟），iv 存模块级变量便于离开时清理
        let tries = 0;
        BR.topicIv = setInterval(async () => {
          if (++tries > 120) { clearInterval(BR.topicIv); BR.topicIv = null; restore(); toast("生成主题超时，请稍后重试。"); return; }
          try {
            const s = await jget("/topics/status");
            if (!s.running) { clearInterval(BR.topicIv); BR.topicIv = null; restore(); loadTopics(); toast("AI 主题已更新。"); }
          } catch (e) { clearInterval(BR.topicIv); BR.topicIv = null; restore(); }
        }, 2500);
      } catch (e) { toast("生成主题失败：" + e.message); restore(); }
    });
    // 全局点击关闭浮层菜单
    document.addEventListener("click", (e) => {
      const m = $("#ctx-menu");
      if (m && !m.hidden && !m.contains(e.target)) m.hidden = true;
    });
  })();

  // ══════════════════════════════════════════
  //  综合层（Phase 1）：综合页查看、核验、编辑与体检
  // ══════════════════════════════════════════
  function stripFm(md) {
    const m = (md || "").match(/^---[\s\S]*?\n---\n?/);   // 去掉 YAML frontmatter，只留正文
    return m ? md.slice(m[0].length).trim() : (md || "");
  }
  // 零依赖极简 Markdown 渲染：先整体 esc() 防 XSS，再在已转义文本上套基本块级/行内标签（wiki-body-raw-markdown）
  function mdToHtml(md) {
    const src = stripFm(md);
    // EN-F4：行内代码占位符——NUL 字符不可能出现在 esc 后的文本里；用 fromCharCode
    // 构造避免源码里出现裸 NUL 字节（编辑器/差异工具会被它坑）
    const CODE_PH = String.fromCharCode(0);
    const CODE_PH_RE = new RegExp(CODE_PH + "([0-9]+)" + CODE_PH, "g");
    const inline = (t) => {
      let s = esc(t);
      // EN-F4：行内代码先摘走成占位符——`[[x]]` 在 <code> 里必须原样展示不能变链接，
      // bold/italic 也不该动到代码内容（占位符用 NUL 字符，esc 后的文本里不会出现）
      const codes = [];
      s = s.replace(/`([^`]+)`/g, (mm, c) => { codes.push(c); return CODE_PH + (codes.length - 1) + CODE_PH; });
      // EN-F4：[[page-id]] / [[page-id|显示文字]] → 页内链接。整段文本已先 esc()，id/文字里的
      // 引号尖括号都已成实体，放进 data-wk 属性是安全的；mdToHtml 输出走 innerHTML、不能挂
      // 内联 onclick，改用 data-wk + #wiki-body 上的事件委托（见 wireWikiModal）。
      // 放在 bold/italic 之前：[[**x**]] 这类 id 不能把 <b> 标签带进属性值；
      // label 量词用 *（允许 [[x|]] 空文字，与后端 lint 正则口径一致，空则退回显示 id）
      s = s.replace(/\[\[([^\[\]|]+?)(?:\|([^\[\]]*?))?\]\]/g,
        (mm, id, label) => `<a class="wk-link" data-wk="${id.trim()}" title="打开综述页：${id.trim()}">${(label || id).trim()}</a>`);
      s = s.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
        .replace(/(^|[^*])\*([^*]+)\*/g, "$1<i>$2</i>");
      return s.replace(CODE_PH_RE, (mm, i) => `<code>${codes[+i]}</code>`);
    };
    const lines = src.split(/\r?\n/);
    let html = "", listType = "", inCode = false, code = "";
    const closeList = () => { if (listType) { html += "</" + listType + ">"; listType = ""; } };
    for (const raw of lines) {
      if (/^```/.test(raw)) {
        if (inCode) { html += `<pre class="wk-code">${esc(code)}</pre>`; code = ""; inCode = false; }
        else { closeList(); inCode = true; }
        continue;
      }
      if (inCode) { code += raw + "\n"; continue; }
      let m;
      if ((m = raw.match(/^(#{1,6})\s+(.*)$/))) { closeList(); const lv = m[1].length; html += `<h${lv}>${inline(m[2])}</h${lv}>`; }
      else if ((m = raw.match(/^\s*[-*+]\s+(.*)$/))) { if (listType !== "ul") { closeList(); html += "<ul>"; listType = "ul"; } html += `<li>${inline(m[1])}</li>`; }
      else if ((m = raw.match(/^\s*\d+\.\s+(.*)$/))) { if (listType !== "ol") { closeList(); html += "<ol>"; listType = "ol"; } html += `<li>${inline(m[1])}</li>`; }
      else if (/^\s*$/.test(raw)) { closeList(); }
      else { closeList(); html += `<p>${inline(raw)}</p>`; }
    }
    closeList();
    if (inCode) html += `<pre class="wk-code">${esc(code)}</pre>`;
    return html;
  }
  function setWikiEditMode(editing) {
    const editor = $("#wiki-editor");
    if (editor) editor.hidden = !editing;
    ["#wiki-body", "#wiki-sources", "#wiki-links"].forEach((sel) => {
      const el = $(sel); if (el) el.hidden = !!editing;
    });
    const toc = $("#wiki-toc");
    if (editing && toc) toc.hidden = true;
    else if (!editing) renderWikiToc();
    const edit = $("#wiki-edit");
    const hist = $("#wiki-hist");
    if (edit) edit.hidden = !!editing || edit.dataset.disabled === "1";
    if (hist) hist.hidden = !!editing;
  }

  let activeWikiPage = null;
  let activeWikiReview = null;

  function reviewChangeList(label, added, removed) {
    const plus = (added || []).map((x) => `＋ ${x}`).join("\n");
    const minus = (removed || []).map((x) => `－ ${x}`).join("\n");
    return `<div class="wiki-review-fact"><b>${esc(label)}</b>${esc([plus, minus].filter(Boolean).join("\n") || "没有变化")}</div>`;
  }

  async function openWikiReview(pageId) {
    const panel = $("#wiki-review-panel");
    if (!panel || !pageId) return;
    panel.hidden = false;
    $("#wiki-review-meta").textContent = "正在读取差异…";
    $("#wiki-review-facts").innerHTML = "";
    $("#wiki-review-diff").textContent = "";
    try {
      const r = await jget("/wiki/review/" + encodeURIComponent(pageId));
      activeWikiReview = r;
      $("#wiki-review-meta").textContent =
        `核验版：${(r.verified_at || "未知时间").replace("T", " ").slice(0, 19)} · ` +
        `待审版：${(r.pending_generated_at || "未知时间").replace("T", " ").slice(0, 19)} · ` +
        `模型：${r.pending_generated_by || "未知"}`;
      const titleChange = r.title_before === r.title_after
        ? "没有变化" : `原：${r.title_before || "（无标题）"}\n新：${r.title_after || "（无标题）"}`;
      $("#wiki-review-facts").innerHTML =
        `<div class="wiki-review-fact"><b>标题</b>${esc(titleChange)}</div>` +
        reviewChangeList("参考来源", r.sources_added, r.sources_removed) +
        reviewChangeList("综述互链", r.links_added, r.links_removed);
      $("#wiki-review-diff").textContent = r.body_diff || "（正文没有文字差异）";
    } catch (e) {
      $("#wiki-review-meta").textContent = "读取差异失败：" + (e.message || e);
    }
  }

  async function finishWikiReview(action) {
    const p = activeWikiPage;
    if (!p || !p.id) return;
    const accepting = action === "accept";
    const prompt = accepting
      ? ["接受后，待审稿会替换当前核验版，并立即成为新的已核验版本。", { title: "接受这次 Agent 修改？", okText: "接受并核验" }]
      : ["待审稿会被丢弃；当前核验版和检索内容保持不变。", { title: "放弃这次 Agent 修改？", okText: "放弃修改", danger: true }];
    if (!(await uiConfirm(prompt[0], prompt[1]))) return;
    const btn = $(accepting ? "#wiki-review-accept" : "#wiki-review-discard");
    if (btn) btn.disabled = true;
    try {
      await jpost(`/wiki/review/${encodeURIComponent(p.id)}/${action}`, {});
      activeWikiReview = null;
      await loadWikiList("silent");
      renderWiki(await jget("/wiki/page/" + encodeURIComponent(p.id)));
      flashToast(accepting ? "待审修改已接受，并成为新的核验版。" : "待审修改已放弃，核验版没有变化。");
    } catch (e) {
      flashToast((accepting ? "接受" : "放弃") + "待审修改失败：" + (e.message || e));
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function renderWiki(p) {
    activeWikiPage = p;
    activeWikiReview = null;
    setWikiEditMode(false);
    $("#wiki-title").textContent = p.title || "综述页";
    const stale = p.stale ? " · 可能已过时" : "";
    const lockMeta = p.locked ? " · 已冻结" : "";
    // 降级页不显示「模型 fallback(no-key)」这种黑话——它对读者毫无意义，还让人以为是正常综述
    const themeMeta = p.theme ? ` · ${p.theme}` : "";
    $("#wiki-meta").textContent = p.degraded
      ? `基于 ${(p.sources || []).length} 篇 · 生成于 ${(p.generated_at || "").slice(0, 10)}${themeMeta}${lockMeta}${stale}`
      : `本地综述 · 基于 ${(p.sources || []).length} 篇 · 生成于 ${(p.generated_at || "").slice(0, 10)}${themeMeta} · 模型 ${p.generated_by || "未知"}${lockMeta}${stale}`;
    // 人工核验支持双向切换；人工正文编辑保存后也会落 verified_at。
    const flag = $("#wiki-flag");
    const lockBadge = p.locked
      ? `<span class="wk-flag locked" title="已冻结：禁止 AI 助手修改本页正文、互链或过时状态">${ic("lock")} 已冻结</span>` : "";
    const staleBadge = p.stale
      ? `<span class="wk-flag stale" title="有新论文可能影响此综述，建议让 Agent 读取新增文献后更新">${ic("alert-circle")} 可能已过时</span>` : "";
    if (flag) {
      flag.innerHTML = (p.degraded
        ? `<span class="wk-flag degraded" title="${esc(p.degraded_reason || "")}">${ic("alert-triangle")} 证据清单（非 AI 综述）</span>`
        : p.pending_review
        ? `<span class="wk-flag pending" title="Agent 的修改尚未发布；当前仍是人工核验版"><span class="status-dot" aria-hidden="true"></span>有待审修改</span>` +
          `<span class="wk-flag ok" title="当前显示和检索的是已于 ${esc(p.verified_at || "")} 人工核验的版本"><span class="status-dot" aria-hidden="true"></span>核验版仍生效</span>`
        : p.verified_at
        ? `<span class="wk-flag ok" title="已于 ${esc(p.verified_at)} 人工核验"><span class="status-dot" aria-hidden="true"></span>已核验</span>` +
          `<button id="wiki-verify" class="ghost2b wiki-verify" data-verified="1" title="撤销这一页的人工核验状态">改回未核验</button>`
        : `<span class="wk-flag${p.by_agent ? " agent" : ""}" title="${p.by_agent ? "agent 写回、未经人工核验，请核对来源原文" : "尚未人工核验"}"><span class="status-dot" aria-hidden="true"></span>未核验</span>` +
          `<button id="wiki-verify" class="ghost2b wiki-verify" data-verified="0" title="确认内容与来源无误后，把这一页标为已人工核验">标为已核验</button>`)
        + lockBadge + staleBadge;
      const verifyBtn = $("#wiki-verify");
      if (verifyBtn) verifyBtn.addEventListener("click", async () => {
        const nextVerified = verifyBtn.dataset.verified !== "1";
        verifyBtn.disabled = true;
        verifyBtn.textContent = nextVerified ? "标记中…" : "撤销中…";
        try {
          const r = await jpost("/wiki/verify", { page_id: p.id, verified: nextVerified });
          (WK.pages || []).forEach((pg) => {
            if (pg.id === p.id) pg.verified_at = (r && r.verified_at) || "";
          });
          if (wikiLoaded) renderWikiList();
          renderWiki(await jget("/wiki/page/" + encodeURIComponent(p.id)));
        } catch (e) {
          verifyBtn.disabled = false;
          verifyBtn.textContent = nextVerified ? "标为已核验" : "改回未核验";
          flashToast((nextVerified ? "标记" : "撤销") + "核验失败：" + (e.message || e));
        }
      });
    }
    const reviewBanner = $("#wiki-review-banner");
    const reviewPanel = $("#wiki-review-panel");
    if (reviewBanner) {
      reviewBanner.hidden = !p.pending_review;
      const summary = $("#wiki-review-summary");
      if (summary && p.pending_review) {
        const when = (p.pending_generated_at || "").replace("T", " ").slice(0, 16);
        summary.textContent = `${when ? when + " " : ""}提交；当前显示和检索的仍是你核验过的版本。`;
      }
    }
    if (reviewPanel) reviewPanel.hidden = true;
    // 降级页在正文顶部挂一条醒目横幅，说明它为什么不是综述、怎么交给 Agent 补救
    const degradedReason = (p.degraded_reason || "").replace(/。+$/, "");
    const banner = p.degraded
      ? `<div class="wk-degraded-banner">${ic("alert-triangle")} <b>这不是 AI 综述。</b>${degradedReason ? esc(degradedReason) + "。" : ""}` +
        `<br>请让 Agent 读取原始文献后重写这一页；本页在修复前不参与检索。</div>`
      : "";
    // 旧版存量降级页的斜体尾注里仍写着「模型 fallback(no-key)」这类黑话（新页已不再这样写）。
    // 顶部横幅已把话说清楚，这里只在显示层隐去那一行，不改盘上的 .md。
    const mdSrc = p.degraded
      ? p.markdown.replace(/^\*（[^\n]*(?:fallback\(|no-key|no-hits)[^\n]*）\*\s*$/gm, "")
      : p.markdown;
    $("#wiki-body").innerHTML = banner + mdToHtml(mdSrc);   // 极简 md 渲染（已转义防 XSS）
    renderWikiToc();
    // 参考来源：按 source key 由后端带回统一评价；前端不再从 citation 猜目录或类型。
    // 所以主操作是「📄 打开原文」（直接开 PDF），不是跳去「找相似」。
    const compositionText = (() => {
      const c = p.source_composition;
      if (typeof c === "string") return c;
      const rows = rowsOf(c, "objective_label");
      if (rows.length) return rows.map((x) => `${x.objective_label || x.label || x.name || "来源"} ${num(x.n != null ? x.n : x.count || 0)}`).join(" · ");
      const counts = {};
      (p.sources || []).forEach((s) => { const k = objectiveLabel(s); counts[k] = (counts[k] || 0) + 1; });
      return Object.keys(counts).map((k) => `${k} ${num(counts[k])}`).join(" · ");
    })();
    $("#wiki-sources").innerHTML = (p.sources || []).length
      ? `<div class="ws-h"><span>参考来源</span>${compositionText ? `<small>${esc(compositionText)}</small>` : ""}</div>` +
        p.sources.map((s, i) =>
          `<div class="ws-item" data-key="${esc(s.key || "")}" data-cite="${esc(s.citation || "")}">` +
            `<span class="ws-grade"><span class="badge objective-badge" data-band="${esc(bandOf(s))}">${esc(objectiveLabel(s))}</span>` +
              `<span class="ws-band" title="${esc(gradingTip(s))}">${esc(bandDisplay(s))}${s.manual ? " · 手动" : ""}</span></span>` +
            `<span class="ws-txt">[${i + 1}] ${esc(s.citation || s.key)}</span>` +
            `<span class="ws-btns">` +
              (s.key ? `<button class="ghost2 ws-pdf" title="用系统阅读器打开这篇原文文件">${ic("external-link")} 打开原文</button>` : "") +
              (s.key ? `<button class="ghost2 ws-sim" title="在库里找与这篇相似的文献">${ic("search")} 找相似</button>` : "") +
            `</span>` +
          `</div>`).join("")
      : "";
    $("#wiki-sources").querySelectorAll(".ws-item").forEach((el) => {
      const k = el.dataset.key, c = el.dataset.cite;
      const pdf = el.querySelector(".ws-pdf");
      if (pdf) pdf.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        pdf.disabled = true;
        try {
          const r = await jpost("/open_source", { key: k });
          // UX10：非阻断性失败用浮层提示，不再弹浏览器灰框 alert
          if (r && r.ok === false) flashToast(r.msg || "打开失败：这篇可能没有全文附件。");
        } catch (e) { flashToast("打开原文失败：" + (e.message || e)); }
        finally { pdf.disabled = false; }
      });
      const sim = el.querySelector(".ws-sim");
      if (sim) sim.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        if (!(await requestCloseWikiModal())) return;
        if (k) findSimilar(k, c); else switchToSearch(c || "");
      });
    });
    renderWikiLinks(p);
    $("#wiki-hist").dataset.id = p.id;
    $("#wiki-discard").dataset.id = p.id;
    const lockBtn = $("#wiki-lock");
    if (lockBtn) {
      const locked = !!p.locked;
      lockBtn.dataset.id = p.id;
      lockBtn.dataset.locked = locked ? "1" : "0";
      lockBtn.classList.toggle("is-locked", locked);
      lockBtn.innerHTML = `${ic(locked ? "unlock" : "lock")} ${locked ? "解除冻结" : "冻结保护"}`;
      lockBtn.title = locked
        ? "当前已冻结保护，点击解除后允许 AI 助手修改或提交待审稿"
        : "冻结后禁止 AI 助手修改本页正文、互链或过时状态";
    }
    $("#wiki-history").hidden = true;
    const editBtn = $("#wiki-edit");
    if (editBtn) {
      editBtn.dataset.id = p.id;
      editBtn.dataset.disabled = p.degraded ? "1" : "0";
      editBtn.hidden = !!p.degraded;
      editBtn.innerHTML = `${ic("edit")} ${p.pending_review ? "编辑待审稿" : "编辑正文"}`;
      editBtn.title = p.pending_review
        ? "先修改 Agent 待审正文；保存后发布并核验"
        : "直接修改这一页的正文；保存后视为已核验";
    }
    const editHint = $("#wiki-edit-hint");
    if (editHint) editHint.textContent = p.pending_review
      ? "当前编辑的是 Agent 待审稿。保存后会发布这份修改，并成为新的已核验版本；标题、来源和系统记录由 PaperPiggy 自动维护。"
      : "可编辑正文 Markdown；标题、参考来源和系统记录由 PaperPiggy 自动维护。保存后直接视为已核验。";
    $("#wiki-modal").hidden = false;
  }
  function renderWikiToc() {
    const body = $("#wiki-body"), toc = $("#wiki-toc"); if (!body || !toc) return;
    const headings = [...body.querySelectorAll("h2, h3")];
    if (headings.length < 2) { toc.hidden = true; toc.innerHTML = ""; return; }
    headings.forEach((h, i) => { h.id = `wiki-section-${i}`; });
    toc.innerHTML = `<div class="wiki-toc-h">本页目录</div>` + headings.map((h, i) =>
      `<button class="wiki-toc-link lv-${h.tagName.toLowerCase()}" data-target="wiki-section-${i}">${esc(h.textContent || "")}</button>`).join("");
    toc.hidden = false;
    toc.querySelectorAll(".wiki-toc-link").forEach((b) => b.addEventListener("click", () => {
      const h = body.querySelector("#" + b.dataset.target); if (h) h.scrollIntoView({ behavior: "smooth", block: "start" });
    }));
  }
  // 互链（本页链出）与反向链接（哪些页链到本页）——把孤立的页面走成一张图。
  // 这是 karpathy 用 Obsidian graph view 看的东西，这里长在应用自己的界面里。
  async function renderWikiLinks(p) {
    const box = $("#wiki-links");
    if (!box) return;
    box.innerHTML = "";
    let bl = null;
    try { bl = await jget("/wiki/backlinks?page_id=" + encodeURIComponent(p.id)); } catch (e) { /* 静默：互链是增强，不是主功能 */ }
    const out = (bl && bl.links_out) || [];
    const inn = (bl && bl.links_in) || [];
    if (!out.length && !inn.length) {
      box.innerHTML = `<div class="wl-empty">${ic("link")} 本页尚未与其他综述页互链（孤立页）。
        可让 Agent 调用 <code>set_wiki_links</code> 建立关联。</div>`;
      return;
    }
    const chip = (x) => `<button class="wl-chip" data-id="${esc(x.id)}" title="打开这一页">${esc(x.title || x.id)}</button>`;
    let html = "";
    if (out.length) html += `<div class="wl-row"><span class="wl-h">${ic("link")} 本页链向</span>${out.map(chip).join("")}</div>`;
    if (inn.length) html += `<div class="wl-row"><span class="wl-h">${ic("arrow-left")} 被这些页引用</span>${inn.map(chip).join("")}</div>`;
    box.innerHTML = html;
    box.querySelectorAll(".wl-chip").forEach((el) =>
      el.addEventListener("click", () => openWikiPage(el.dataset.id)));   // 顺着链走，像真的 wiki
  }

  // 版本历史 + 回滚。有 git 用 git，没 git 用快照——用户不必知道区别。
  async function toggleWikiHistory(id) {
    const box = $("#wiki-history");
    if (!box) return;
    if (!box.hidden) { box.hidden = true; return; }
    box.hidden = false;
    box.innerHTML = `<div class="wh-loading">读取修改历史…</div>`;
    try {
      const h = await jget("/wiki/history/" + encodeURIComponent(id));
      const vs = h.versions || [];
      if (!vs.length) { box.innerHTML = `<div class="wh-loading">还没有历史版本。</div>`; return; }
      const fmt = (ts) => new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
      const currentIndex = vs.findIndex((v) => !v.pending);
      box.innerHTML = `<div class="wh-h">修改历史（${vs.length} 版）</div>` +
        vs.map((v, i) =>
          `<div class="wh-item">
             <span class="wh-ts">${esc(fmt(v.ts))}</span>
             <span class="wh-msg">${esc(v.message || "（无说明）")}</span>
             ${v.pending ? `<span class="wk-flag pending">待审记录</span>`
                       : i === currentIndex ? `<span class="wh-cur">当前核验版</span>`
                       : `<button class="ghost2 wh-restore" data-rev="${esc(v.rev)}">回滚到这一版</button>`}
           </div>`).join("");
      box.querySelectorAll(".wh-restore").forEach((el) => el.addEventListener("click", async () => {
        if (!(await uiConfirm("当前版本会先保存为历史快照，之后随时可以恢复。",
              { title: "回滚到这一版？", okText: "回滚" }))) return;
        el.disabled = true; el.textContent = "回滚中…";
        try {
          await jpost("/wiki/restore/" + encodeURIComponent(id), { rev: el.dataset.rev });
          await openWikiPage(id);
          if (wikiLoaded) loadWikiList("silent");
        } catch (e) { flashToast("回滚失败：" + (e.message || e)); el.disabled = false; el.textContent = "回滚到这一版"; }   // UX10
      }));
    } catch (e) {
      box.innerHTML = `<div class="wh-loading">读取历史失败：${esc(e.message || e)}</div>`;
    }
  }

  (function wireWikiEditor() {
    const edit = $("#wiki-edit"), editText = $("#wiki-edit-text");
    const editSave = $("#wiki-edit-save"), editCancel = $("#wiki-edit-cancel");
    if (edit) edit.addEventListener("click", async () => {
      const id = edit.dataset.id;
      if (!id || !editText) return;
      edit.disabled = true;
      try {
        const r = await jget("/wiki/edit/" + encodeURIComponent(id));
        editText.value = (r && r.content) || "";
        editText.dataset.original = editText.value;
        setWikiEditMode(true);
        editText.focus();
      } catch (e) {
        flashToast("读取可编辑正文失败：" + (e.message || e));
      } finally { edit.disabled = false; }
    });
    if (editCancel) editCancel.addEventListener("click", async () => {
      if (!(await confirmDiscardWikiEdit({
        message: "综述正文有尚未保存的修改。取消编辑会丢失这些内容。",
        title: "放弃未保存的修改？",
        okText: "放弃修改",
        cancelText: "继续编辑",
      }))) return;
      if (editText) editText.value = editText.dataset.original || "";
      setWikiEditMode(false);
    });
    if (editSave) editSave.addEventListener("click", async () => {
      const id = edit && edit.dataset.id;
      const rawValue = editText ? editText.value : "";
      const content = rawValue.trim();
      if (!id || !content) { flashToast("正文不能为空。"); return; }
      editSave.disabled = true;
      const old = editSave.textContent;
      editSave.textContent = "保存中…";
      try {
        const r = await jpost("/wiki/edit/" + encodeURIComponent(id), { content });
        if (editText) editText.dataset.original = rawValue;
        if (wikiLoaded) await loadWikiList("silent");
        renderWiki(await jget("/wiki/page/" + encodeURIComponent(id)));
        flashToast("正文已保存，并标为已核验。");
      } catch (e) {
        flashToast("保存正文失败：" + (e.message || e));
      } finally {
        editSave.disabled = false;
        editSave.textContent = old;
      }
    });
  })();

  async function openWikiPage(id) {
    const modal = $("#wiki-modal");
    if (modal && !modal.hidden && hasUnsavedWikiEdit()) {
      const discard = await confirmDiscardWikiEdit({
        message: "当前综述正文有尚未保存的修改。切换页面会丢失这些内容。",
        title: "放弃未保存的修改并切换？",
        okText: "放弃并切换",
        cancelText: "继续编辑",
      });
      if (!discard) return;
      const editText = $("#wiki-edit-text");
      if (editText && editText.dataset.original != null) editText.value = editText.dataset.original;
      setWikiEditMode(false);
    }
    try { renderWiki(await jget("/wiki/page/" + encodeURIComponent(id))); }
    catch (e) { flashToast("打开综述页失败：" + (e.message || e)); }   // UX10
  }
  // 删除指定本地综述页（文件+索引+检索行），不影响文献库。
  async function discardWiki(id, onDone, btn) {
    if (!id) return;
    if (!(await uiConfirm("删除后只移除这一页综述及其索引，不影响原始文献库。", { title: "删除这页综述？", okText: "删除", danger: true }))) return;
    const old = btn ? btn.innerHTML : null;
    if (btn) { btn.disabled = true; btn.innerHTML = `${ic("trash")} 删除中…`; }
    try {
      // BF11：删除失败时读后端 detail/error/msg 的人话原因，不再只报「HTTP 4xx」
      await jsend("/wiki/page/" + encodeURIComponent(id), "DELETE");
      if (onDone) onDone();
    } catch (e) { flashToast("删除失败：" + (e.message || e)); }   // UX10
    finally { if (btn) { btn.disabled = false; if (old != null) btn.innerHTML = old; } }
  }
  function hasUnsavedWikiEdit() {
    const editor = $("#wiki-editor");
    const editText = $("#wiki-edit-text");
    if (!editor || editor.hidden || !editText) return false;
    const orig = editText.dataset.original != null ? editText.dataset.original : "";
    return editText.value !== orig;
  }
  let _wikiCloseConfirming = false;
  async function confirmDiscardWikiEdit(opts = {}) {
    if (!hasUnsavedWikiEdit()) return true;
    if (_wikiCloseConfirming) return false;
    _wikiCloseConfirming = true;
    try {
      return !!(await uiConfirm(
        opts.message || "综述正文有尚未保存的修改。直接关闭会丢失这些内容。",
        {
          title: opts.title || "放弃未保存的修改？",
          okText: opts.okText || "放弃并关闭",
          cancelText: opts.cancelText || "继续编辑",
          danger: true,
        }
      ));
    } finally {
      _wikiCloseConfirming = false;
    }
  }
  async function requestCloseWikiModal() {
    const modal = $("#wiki-modal");
    if (!modal || modal.hidden) return true;
    if (!(await confirmDiscardWikiEdit())) return false;
    const editText = $("#wiki-edit-text");
    if (editText && editText.dataset.original != null) editText.value = editText.dataset.original;
    setWikiEditMode(false);
    modal.hidden = true;
    return true;
  }
  (function wireWikiModal() {
    const close = $("#wiki-close"); if (close) close.addEventListener("click", () => { requestCloseWikiModal(); });
    const lockBtn = $("#wiki-lock");
    if (lockBtn) lockBtn.addEventListener("click", async () => {
      const id = lockBtn.dataset.id; if (!id || lockBtn.disabled) return;
      const nextLocked = lockBtn.dataset.locked !== "1";
      lockBtn.disabled = true;
      try {
        await jpost("/wiki/lock/" + encodeURIComponent(id), { locked: nextLocked });
        if (wikiLoaded) await loadWikiList("silent");
        renderWiki(await jget("/wiki/page/" + encodeURIComponent(id)));
        flashToast(nextLocked ? "已冻结保护，禁止 AI 助手改动本页。" : "已解除冻结保护。");
      } catch (e) { flashToast("切换冻结状态失败：" + (e.message || e)); }
      finally { lockBtn.disabled = false; }
    });
    const reviewOpen = $("#wiki-review-open");
    if (reviewOpen) reviewOpen.addEventListener("click", () => openWikiReview(activeWikiPage && activeWikiPage.id));
    const reviewClose = $("#wiki-review-close");
    if (reviewClose) reviewClose.addEventListener("click", () => { $("#wiki-review-panel").hidden = true; });
    const reviewAccept = $("#wiki-review-accept");
    if (reviewAccept) reviewAccept.addEventListener("click", () => finishWikiReview("accept"));
    const reviewDiscard = $("#wiki-review-discard");
    if (reviewDiscard) reviewDiscard.addEventListener("click", () => finishWikiReview("discard"));
    const reviewEdit = $("#wiki-review-edit");
    if (reviewEdit) reviewEdit.addEventListener("click", () => {
      $("#wiki-review-panel").hidden = true;
      const edit = $("#wiki-edit"); if (edit) edit.click();
    });
    // EN-F4：正文 wikilink 点击委托——mdToHtml 输出走 innerHTML，不能挂内联 onclick；
    // 委托挂在常驻容器 #wiki-body 上，正文每次重渲染也不用重挂
    const wb = $("#wiki-body");
    if (wb) wb.addEventListener("click", (e) => {
      const a = e.target.closest("a.wk-link[data-wk]");
      if (a) { e.preventDefault(); openWikiPage(a.dataset.wk); }
    });
    const disc = $("#wiki-discard");
    if (disc) disc.addEventListener("click", () => discardWiki(disc.dataset.id,
      () => {
        $("#wiki-modal").hidden = true;
        if (wikiLoaded) loadWikiList("silent");        // 从 wiki 页删的，刷新列表
        if ($("#q").value.trim()) doSearch();          // 从检索删的，刷新检索（保留原行为）
      }, disc));
  })();

  // ══════════════════════════════════════════
  //  wiki 页（综合页书架）：列出 /wiki/list + 主题整理 + 打开/核验/删除；写作交给 Agent
  // ══════════════════════════════════════════
  let WK = { kind: "", agentOnly: false, pages: [], themes: [], theme: "", search: "", sort: "new", reqSeq: 0 };
  async function loadWikiList(mode) {
    const box = $("#wk-list");
    const myseq = ++WK.reqSeq;
    loadWikiSuggestions();   // EN-F2：每次进综述库都刷新建议横幅（fire-and-forget，失败静默）
    if (mode !== "silent") box.innerHTML = `<div class="wk-loading">加载综述页中…</div>`;
    try {
      const [d, td] = await Promise.all([jget("/wiki/list"), jget("/wiki/themes")]);
      if (myseq !== WK.reqSeq) return;
      WK.pages = d.pages || [];
      WK.themes = td.themes || [];
      if (WK.theme && !WK.themes.some((x) => x.name === WK.theme)) WK.theme = "";
      renderWikiThemes();
      renderWikiList();
      if (GV.on) drawGraph();      // 关系图开着时（删页/回滚/新建后）同步重画
      wikiLoaded = true;   // 成功才置位，失败保持 false 便于切回重试
    } catch (e) {
      if (myseq !== WK.reqSeq) return;
      box.innerHTML = `<div class="wk-loading">加载失败：${esc(e.message)}</div>`;
    }
  }
  const WK_KIND = {
    answer: "问答沉淀", concept: "概念综述", topic: "主题综述",
    digest: "资料汇编", outline: "选题框架",
    entity: "实体页", overview: "总论页",
  };
  const WK_KIND_ICON = {
    answer: "chat", concept: "sparkles", topic: "folder",
    digest: "book-open", outline: "compass",
    entity: "user", overview: "layers",
  };
  function renderWikiThemes() {
    const box = $("#wk-themes"); if (!box) return;
    const rows = [{ name: "", label: "全部综述", count: WK.pages.length, source: "all" }, ...WK.themes.map((x) => ({ ...x, label: x.name }))];
    box.innerHTML = rows.map((t) =>
      `<button class="wk-theme${WK.theme === t.name ? " active" : ""}" data-theme="${esc(t.name)}">` +
        `<span class="wk-theme-ic">${t.source === "manual" ? ic("bookmark") : (t.source === "all" ? ic("layers") : ic("sparkles"))}</span>` +
        `<span class="wk-theme-name">${esc(t.label)}</span><span class="wk-theme-count">${num(t.count)}</span></button>`).join("");
    box.querySelectorAll(".wk-theme").forEach((el) => el.addEventListener("click", () => {
      WK.theme = el.dataset.theme || ""; renderWikiThemes(); renderWikiList();
    }));
    const selected = WK.themes.find((x) => x.name === WK.theme);
    const actions = $("#wk-theme-actions");
    if (actions) {
      actions.innerHTML = selected && selected.custom
        ? `<button class="ghost2b" data-theme-act="rename">重命名</button><button class="ghost2b danger" data-theme-act="delete">删除主题</button>` : "";
      const rn = actions.querySelector('[data-theme-act="rename"]'); if (rn) rn.addEventListener("click", renameWikiTheme);
      const del = actions.querySelector('[data-theme-act="delete"]'); if (del) del.addEventListener("click", deleteWikiTheme);
    }
  }
  function renderWikiList() {
    const box = $("#wk-list");
    let list = [...WK.pages];
    if (WK.theme) list = list.filter((p) => (p.theme || "未分类") === WK.theme);
    if (WK.kind) list = list.filter((p) => (p.kind || "answer") === WK.kind);
    // 「只看需核验」既包括从未核验的页，也包括已有核验版、但 Agent 新交了待审修改的页。
    if (WK.agentOnly) list = list.filter((p) => !p.degraded && (!p.verified_at || p.pending_review));
    if (WK.search) {
      const q = WK.search.toLocaleLowerCase("zh-CN");
      list = list.filter((p) => (p.title || "").toLocaleLowerCase("zh-CN").includes(q));
    }
    if (WK.sort === "title") list.sort((a, b) => (a.title || "").localeCompare(b.title || "", "zh-CN"));
    else if (WK.sort === "sources") list.sort((a, b) => Number(b.n_sources || 0) - Number(a.n_sources || 0));
    else list.sort((a, b) => String(b.generated_at || "").localeCompare(String(a.generated_at || "")));
    const heading = $("#wk-current-theme"); if (heading) heading.textContent = WK.theme || "全部综述";
    const count = $("#wk-count"); if (count) count.textContent = `共 ${list.length} 页`;
    if (!WK.pages.length) {
      box.innerHTML = `<div class="wk-empty">
        <div class="wk-empty-ic">${ic("wiki")}</div>
        <div class="wk-empty-h">还没有综述页</div>
        <div class="wk-empty-s">让 Agent 阅读文献并写回带来源的综述后，页面会出现在这里，方便你分类、阅读与核验。</div></div>`;
      return;
    }
    if (!list.length) { box.innerHTML = `<div class="wk-empty">当前筛选下没有综述页。</div>`; return; }
    box.innerHTML = "";
    list.forEach((p) => box.appendChild(wikiCard(p)));
  }
  function wikiCard(p) {
    const div = document.createElement("div");
    div.className = "wk-card" + (p.stale ? " stale" : "") + (p.degraded ? " degraded" : "");
    const kindKey = p.kind || "answer";
    const kind = WK_KIND[kindKey] || kindKey;
    const kindIc = WK_KIND_ICON[kindKey] ? ic(WK_KIND_ICON[kindKey]) + " " : "";
    const prov = p.degraded
      ? `<span class="wk-flag degraded" title="${esc(p.degraded_reason || "")}">${ic("alert-triangle")} 证据清单（非 AI 综述）</span>`
      : p.pending_review
      ? `<span class="wk-flag pending" title="Agent 的修改等待你查看；当前核验版仍在检索"><span class="status-dot" aria-hidden="true"></span>有待审修改</span>`
      : p.verified_at
      ? `<span class="wk-flag ok" title="已于 ${esc(p.verified_at)} 人工核验"><span class="status-dot" aria-hidden="true"></span>已核验</span>`
      : `<span class="wk-flag${p.by_agent ? " agent" : ""}" title="${p.by_agent ? "agent 写回、未经人工核验" : "尚未人工核验"}"><span class="status-dot" aria-hidden="true"></span>未核验</span>`;
    const locked = p.locked ? `<span class="wk-flag locked" title="已冻结：禁止 AI 助手修改正文、互链或过时状态">${ic("lock")} 已冻结</span>` : "";
    const stale = p.stale ? `<span class="wk-flag stale" title="有新论文可能影响此综述，建议让 Agent 读取新增文献后更新">${ic("alert-circle")} 可能已过时</span>` : "";
    // 整卡可点即打开；整理主题与删除收进「…」，让列表优先服务阅读。
    div.className += " wk-card-click";
    const themeOptions = [`<option value="">自动归类</option>`, ...WK.themes.map((t) =>
      `<option value="${esc(t.name)}"${p.theme_source === "manual" && p.theme === t.name ? " selected" : ""}>${esc(t.name)}</option>`)].join("");
    div.innerHTML =
      `<div class="wk-card-main"><div class="wk-card-head"><span class="wk-badge k-${esc(kindKey)}">${kindIc}${esc(kind)}</span>` +
        `<span class="wk-title">${esc(p.title || "(无标题)")}</span></div>` +
      `<div class="wk-card-meta"><span>${p.theme_source === "manual" ? ic("bookmark") : ic("sparkles")} ${esc(p.theme || "未分类")}</span>` +
        `<span>基于 ${num(p.n_sources)} 篇</span><span>${esc((p.generated_at || "").slice(0, 10) || "未知日期")}</span></div></div>` +
      `<span class="wk-card-status">${prov}${locked}${stale}</span>` +
      `<button class="wk-card-more" title="整理或删除" aria-label="整理或删除">${ic("more-horizontal")}</button>` +
      `<div class="wk-card-pop" hidden><label>固定到主题<select class="wk-card-theme">${themeOptions}</select></label>` +
        `<button class="wk-card-del">删除这条综述</button></div>`;
    div.addEventListener("click", () => openWikiPage(p.id));
    div.setAttribute("role", "button");
    div.setAttribute("tabindex", "0");
    div.addEventListener("keydown", (e) => { if (e.key === "Enter") openWikiPage(p.id); });
    const more = div.querySelector(".wk-card-more"), pop = div.querySelector(".wk-card-pop");
    more.addEventListener("click", (e) => { e.stopPropagation(); pop.hidden = !pop.hidden; });
    pop.addEventListener("click", (e) => e.stopPropagation());
    div.querySelector(".wk-card-theme").addEventListener("change", async (e) => {
      e.stopPropagation();
      try { await jpost("/wiki/page/" + encodeURIComponent(p.id) + "/theme", { name: e.target.value }); await loadWikiList("silent"); }
      catch (err) { flashToast("整理主题失败：" + (err.message || err)); }
    });
    div.querySelector(".wk-card-del").addEventListener("click", (e) => {
      e.stopPropagation();
      discardWiki(p.id, () => loadWikiList("silent"), e.currentTarget);
    });
    return div;
  }
  async function createWikiTheme() {
    const name = await askText("新建研究主题", "", "例如：少年司法"); if (!name) return;
    try { await jpost("/wiki/themes", { name }); WK.theme = name; await loadWikiList("silent"); }
    catch (e) { flashToast("新建主题失败：" + (e.message || e)); }
  }
  async function renameWikiTheme() {
    if (!WK.theme) return;
    const name = await askText("重命名主题", WK.theme, "主题名称"); if (!name || name === WK.theme) return;
    try { await jpost("/wiki/themes/rename", { old_name: WK.theme, new_name: name }); WK.theme = name; await loadWikiList("silent"); }
    catch (e) { flashToast("重命名失败：" + (e.message || e)); }
  }
  async function deleteWikiTheme() {
    if (!WK.theme) return;
    if (!(await uiConfirm("主题里的综述不会被删除，它们会恢复自动归类。", { title: `删除“${WK.theme}”主题？`, okText: "删除主题", danger: true }))) return;
    try { await jsend("/wiki/themes/" + encodeURIComponent(WK.theme), "DELETE"); WK.theme = ""; await loadWikiList("silent"); }
    catch (e) { flashToast("删除主题失败：" + (e.message || e)); }
  }
  // ── EN-F2：建议横幅——新深索的文献可能影响已有综述页（Ingest 环：喂了新料，提醒回头更新综述）──
  const WSUG = { items: [], open: false, reqSeq: 0 };   // open：列表是否展开（跨刷新保持用户的展开选择）
  async function loadWikiSuggestions() {
    const box = $("#wk-suggest"); if (!box) return;
    const myseq = ++WSUG.reqSeq;
    // 建议是增强功能：拉不到（旧后端/接口未就绪）就当没有，绝不打断综述库主流程
    try {
      const d = await jget("/wiki/suggestions");
      if (myseq !== WSUG.reqSeq) return;
      WSUG.items = d.items || [];
    }
    catch (e) {
      if (myseq !== WSUG.reqSeq) return;
      WSUG.items = [];
    }
    renderWikiSuggestions();
  }
  function renderWikiSuggestions() {
    const box = $("#wk-suggest"); if (!box) return;
    const items = WSUG.items;
    if (!items.length) { box.hidden = true; box.innerHTML = ""; return; }
    const row = (it) => {
      // 受影响页 chips：点击直接打开该综述页复核；「忽略」= dismiss 后端记录，之后不再提示这篇
      // new_page 只是新主题候选：维护 Agent 读原文后可建页、并入已有页或记录无需写入。
      let mid;
      if (it.kind === "new_page") {
        mid = `<span class="wsg-newpage" title="${esc(it.hint || "维护 Agent 会读原文后判断建页、并入或无需写入")}">${ic("sparkles")} 新主题候选</span>`;
      } else {
        const chips = (it.pages || []).map((p) =>
          `<button class="wl-chip wsg-pg" data-id="${esc(p.id)}" title="打开这页综述复核">${esc(p.title || p.id)}</button>`).join("");
        mid = `<span class="wsg-pages">${chips}</span>`;
      }
      return `<div class="wsg-row">
        <span class="wsg-doc" title="${esc(it.title || it.key)}">${ic("file-text")} ${esc(it.title || it.key)}</span>
        ${mid}
        <button class="ghost2b wsg-dismiss" data-key="${esc(it.key)}" title="不再为这篇提示">忽略</button>
      </div>`;
    };
    box.innerHTML =
      `<div class="wsg-head" role="button" tabindex="0">${ic("inbox")} <b>${num(items.length)}</b> 篇新深索文献待审阅，可让 Agent 统一评估并逐条处理` +
        `<span class="wsg-caret">${WSUG.open ? `收起 ${ic("chevron-up")}` : `展开查看 ${ic("chevron-down")}`}</span></div>` +
      `<div class="wsg-body"${WSUG.open ? "" : " hidden"}>${items.map(row).join("")}</div>`;
    box.hidden = false;
    const head = box.querySelector(".wsg-head");
    const toggle = () => { WSUG.open = !WSUG.open; renderWikiSuggestions(); };
    head.addEventListener("click", toggle);
    head.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); } });
    box.querySelectorAll(".wsg-pg").forEach((b) =>
      b.addEventListener("click", (e) => { e.stopPropagation(); openWikiPage(b.dataset.id); }));
    box.querySelectorAll(".wsg-dismiss").forEach((b) => b.addEventListener("click", async (e) => {
      e.stopPropagation(); b.disabled = true;
      try {
        await jpost("/wiki/suggestions/dismiss", { key: b.dataset.key });
        WSUG.items = WSUG.items.filter((x) => x.key !== b.dataset.key);   // 本地同步剔除，空了整条横幅消失
        renderWikiSuggestions();
      } catch (err) { b.disabled = false; flashToast("忽略失败：" + (err.message || err)); }
    }));
  }

  // ── EN-F3：时间线——综述库演化史（/wiki/timeline：git log 解析优先，退 .history 快照目录）──
  // 动作文案后端已是中文（「agent写入 concept 页」「人修订正文(append)」…），直接展示；
  // 仅剥掉 by_agent 判定用的「agent/人」前缀（🤖/👤 图标已承担这份信息，不重复念）
  async function openTimeline() {
    const m = $("#wk-tl-modal"), list = $("#wk-tl-list"), src = $("#wk-tl-src");
    if (!m || !list) return;
    m.hidden = false;
    src.textContent = "";
    list.innerHTML = `<div class="wh-loading">读取时间线…</div>`;
    try {
      const d = await jget("/wiki/timeline?limit=100");
      const evs = d.events || [];
      if (!evs.length) {
        list.innerHTML = `<div class="wh-loading">暂无变动记录。生成或修改综述页后，这里会按时间顺序记录每次更新。</div>`;
        return;
      }
      src.textContent = (d.source === "git" ? "来自 git 版本历史" : "来自本地快照记录") + ` · 最近 ${num(evs.length)} 条`;
      list.innerHTML = evs.map((ev) => {
        // 🤖=Agent 写回 / 👤=你本人（应用内操作）——一眼锁定该复核的机器改动
        const who = ev.by_agent
          ? `<span class="tl-who" title="由 Agent 写回">${ic("agent")}</span>`
          : `<span class="tl-who" title="你本人 / 应用内操作">${ic("user")}</span>`;
        const act = (ev.action || "").replace(/^(agent|人)/, "");
        // 系统提交（git 初始化 / WIKI.md 升级）没有页 id——不渲染空链接 chip
        const pg = ev.page_id
          ? `<button class="wl-chip tl-pg" data-id="${esc(ev.page_id)}" title="打开这页综述">${esc(ev.page_id)}</button>`
          : "";
        return `<div class="tl-item">
          <span class="tl-time">${esc(ev.time || "")}</span>${who}
          <span class="tl-act">${esc(act)}</span>
          ${pg}
        </div>`;
      }).join("");
      // 点页链接：关时间线、开该综述页（已删除的页会由 openWikiPage 的失败浮层兜底提示）
      list.querySelectorAll(".tl-pg").forEach((b) => b.addEventListener("click", () => {
        m.hidden = true; openWikiPage(b.dataset.id);
      }));
    } catch (e) {
      list.innerHTML = `<div class="wh-loading">读取时间线失败：${esc(e.message || e)}</div>`;
    }
  }

  // ── 体检（lint）：孤立 / 过时 / 断链 / 来源 / 降级 / 缺失概念 / 重复外壳 ──
  const LINT_LABEL = { orphan: "孤立页（暂无互链）", stale: "已标记过时", broken_link: "失效互链",
                       body_broken_link: "正文断链（指向不存在的页）",   // EN-F4：正文 [[wikilink]] 的断链
                       no_sources: "缺少来源文献", degraded: "未完成综述（仅原文片段）",
                       missing_concept: "高频提及但尚无独立页的概念",
                       invalid_source: "来源编号无效",
                       source_replaced: "来源原文附件已更换",
                       duplicate_scaffold: "重复标题或研究问题" };
  // 体检建议的平实分析版（给法学研究者看；后端 suggestions 带工具名是给 agent 的，这里不用）
  const LINT_FIX = {
    orphan: (n) => `有 ${n} 页尚未与其他综述建立互链。可让 Agent 补充相关关联；若本就属于独立主题，保留现状即可。`,
    stale: (n) => `有 ${n} 页标记为「可能过时」。结合新入库文献让 Agent 修订后，可清除过时标记。`,
    broken_link: (n) => `有 ${n} 条互链指向已删除的页面，点击无法跳转。让 Agent 清理这些失效关联即可。`,
    // EN-F4：正文里 [[双方括号链接]] 的断链，与上面的元数据关联断链分开说
    body_broken_link: (n) => `有 ${n} 处正文链接指向不存在的页面。可让 Agent 修正目标链接，或补写对应页面。`,
    no_sources: (n) => `有 ${n} 页未标注参考来源。无出处的综述难以核验，建议让 Agent 补齐来源或直接删除。`,
    degraded: (n) => `有 ${n} 页是在未配置 AI 模型时生成的，目前仅为原文片段清单而非正式综述。请让 Agent 读原文后重写。`,
    missing_concept: (n, items) => `部分概念在多页中反复出现但尚无独立页（如${(items || []).slice(0, 3).map((x) => "「" + x.concept + "」").join("、")}），可让 Agent 分别建立概念页方便查阅。`,
    invalid_source: (n) => `有 ${n} 个来源编号在当前文献库中找不到，通常是抄录有误。请让 Agent 按候选编号回查原文后修正，不要凭猜测替换。`,
    source_replaced: (n) => `有 ${n} 条引用对应的底层原文附件在综述生成后被替换并重新提取过，页码或段落可能变动。建议核对新版原文后再修订对应小节。`,
    duplicate_scaffold: (n) => `有 ${n} 页重复写入了标题或研究问题。让 Agent 保留一份正文结构后重写即可。`,
  };
  async function runLint() {
    const box = $("#wk-lint-panel"), btn = $("#wk-lint");
    if (!box) return;
    if (!box.hidden) { box.hidden = true; return; }
    box.hidden = false;
    box.innerHTML = `<div class="wh-loading">正在体检…</div>`;
    if (btn) btn.disabled = true;
    try {
      const r = await jget("/wiki/lint");
      const why = `<div class="lint-why">${ic("book-open")} <b>定期检查的作用：</b>随着新文献持续入库，已有综述可能过时或彼此脱节。体检会集中查出孤立页、过时页、失效链接、来源缺失或错误，以及重复的标题和研究问题，便于你和 Agent 集中整理。</div>`;
      if (r.healthy) {
        box.innerHTML = why + `<div class="lint-ok">${ic("check-circle")} 当前综述库状态正常：共 ${r.n_pages} 页，无孤立页、过时页与断链，来源完整且无重复结构。</div>`;
        return;
      }
      let html = why + `<div class="lint-h">${ic("stethoscope")} 体检结果：共 ${r.n_pages} 页，发现 <b>${r.n_issues}</b> 处待整理项</div>`;
      for (const [k, items] of Object.entries(r.issues || {})) {
        if (!items.length) continue;
        html += `<div class="lint-grp"><div class="lint-grp-h">${esc(LINT_LABEL[k] || k)}（${items.length}）</div><div class="lint-items">`;
        html += items.slice(0, 10).map((x) => {
          // EN-F4：body_broken_link 结构同 broken_link（page_id/title/dangling），chip 点开出问题的那页
          if (k === "broken_link" || k === "body_broken_link") return `<span class="lint-chip" data-id="${esc(x.page_id)}">${esc(x.title || x.page_id)} → ${esc(x.dangling)}</span>`;
          if (k === "missing_concept") return `<span class="lint-chip plain">${esc(x.concept)}（被 ${x.mentioned_in} 页提及）</span>`;
          if (k === "invalid_source") return `<span class="lint-chip" data-id="${esc(x.id)}">${esc(x.title || x.id)} → ${esc(x.key)}${(x.suggestions || []).length ? `（可能是 ${esc(x.suggestions.join("、"))}）` : ""}</span>`;
          return `<span class="lint-chip" data-id="${esc(x.id)}">${esc(x.title || x.id)}</span>`;
        }).join("");
        if (items.length > 10) html += `<span class="lint-chip plain">…… 还有 ${items.length - 10} 个</span>`;
        html += `</div></div>`;
      }
      // 平实处理建议（前端按问题类型生成，不用后端带工具名的版本）
      const fixes = [];
      for (const [k, items] of Object.entries(r.issues || {})) {
        if (items.length && LINT_FIX[k]) fixes.push(LINT_FIX[k](items.length, items));
      }
      html += `<div class="lint-sug"><b>处理建议：</b><ul>` +
        fixes.map((s) => `<li>${esc(s)}</li>`).join("") + `</ul>` +
        `<div class="lint-tip">${ic("info")} 在「Agent」页接好 AI 助手后，直接发送「<b>帮我整理一下综述库</b>」，由它统一补链、修订和清理即可。</div></div>`;
      box.innerHTML = html;
      box.querySelectorAll(".lint-chip[data-id]").forEach((el) =>
        el.addEventListener("click", () => openWikiPage(el.dataset.id)));
    } catch (e) {
      box.innerHTML = `<div class="wh-loading">体检失败：${esc(e.message || e)}</div>`;
    } finally { if (btn) btn.disabled = false; }
  }

  // ── 关系图：节点=综述页，边=互链。纯手写力导向，无外部依赖，替代 Obsidian graph view ──
  const GRAPH_COLOR = {
    answer: "var(--graph-answer)",
    concept: "var(--graph-concept)",
    topic: "var(--warn)",
    digest: "var(--purple)",
    outline: "var(--accent)",
    entity: "var(--graph-entity)",
    overview: "var(--graph-overview)",
  };
  let GV = { on: false, raf: 0, repaint: null };

  async function toggleGraph() {
    GV.on = !GV.on;
    $("#wk-list").hidden = GV.on;
    $("#wk-graph").hidden = !GV.on;
    $("#wk-view").innerHTML = GV.on ? `${ic("list")} 返回列表` : `${ic("network")} 关系图`;
    if (GV.on) await drawGraph();
    else {
      if (GV.raf) { cancelAnimationFrame(GV.raf); GV.raf = 0; }
      GV.repaint = null;
    }
  }

  async function drawGraph() {
    const svg = $("#wk-graph-svg"), empty = $("#wk-graph-empty"), stat = $("#wk-graph-stat");
    let g;
    try { g = await jget("/wiki/graph"); }
    catch (e) { stat.textContent = "读取关系图失败：" + (e.message || e); return; }

    const nodes = g.nodes || [], edges = g.edges || [];
    if (!nodes.length) {
      svg.innerHTML = ""; empty.hidden = false; GV.repaint = null;
      empty.innerHTML = `<div class="wk-empty-ic">${ic("network")}</div><div class="wk-empty-h">还没有综述页</div>
        <div class="wk-empty-s">已有综述页后，页面之间的互链会在这里连成关系图。</div>`;
      stat.textContent = ""; return;
    }
    empty.hidden = true;
    stat.innerHTML = `${nodes.length} 页 · ${edges.length} 条互链` +
      (g.n_orphan ? ` · <b class="gs-orphan">${g.n_orphan} 个孤立页</b>（暂无连线）` : ` · 无孤立页 ${ic("check")}`);

    const W = svg.clientWidth || 900, H = Math.max(380, Math.min(560, 120 + nodes.length * 26));
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.style.height = H + "px";

    // 初始位置：环形铺开（比随机更稳，避免每次打开图都长得不一样）
    const N = nodes.length, R = Math.min(W, H) * 0.34;
    nodes.forEach((n, i) => {
      const a = (i / N) * Math.PI * 2;
      n.x = W / 2 + R * Math.cos(a); n.y = H / 2 + R * Math.sin(a); n.vx = n.vy = 0;
    });
    const idx = Object.fromEntries(nodes.map((n, i) => [n.id, i]));
    const links = edges.map((e) => ({ s: idx[e.source], t: idx[e.target] })).filter((l) => l.s != null && l.t != null);

    // 力导向：斥力 + 弹簧 + 向心力。迭代若干帧后停下（不做成永动，省电）。
    let step = 0;
    const tick = () => {
      for (let iter = 0; iter < 2; iter++) {
        for (let i = 0; i < N; i++) {
          const a = nodes[i];
          for (let j = i + 1; j < N; j++) {
            const b = nodes[j];
            let dx = b.x - a.x, dy = b.y - a.y, d2 = dx * dx + dy * dy || 0.01;
            if (d2 > 90000) continue;
            const f = 1400 / d2, d = Math.sqrt(d2);
            const ux = dx / d * f, uy = dy / d * f;
            a.vx -= ux; a.vy -= uy; b.vx += ux; b.vy += uy;
          }
          a.vx += (W / 2 - a.x) * 0.0016; a.vy += (H / 2 - a.y) * 0.0016;
        }
        for (const l of links) {
          const a = nodes[l.s], b = nodes[l.t];
          const dx = b.x - a.x, dy = b.y - a.y, d = Math.hypot(dx, dy) || 0.01;
          const f = (d - 110) * 0.012, ux = dx / d * f, uy = dy / d * f;
          a.vx += ux; a.vy += uy; b.vx -= ux; b.vy -= uy;
        }
        for (const n of nodes) {
          n.vx *= 0.82; n.vy *= 0.82;
          n.x = Math.max(30, Math.min(W - 30, n.x + n.vx));
          n.y = Math.max(24, Math.min(H - 24, n.y + n.vy));
        }
      }
      paint();
      if (++step < 140) GV.raf = requestAnimationFrame(tick);
      else GV.raf = 0;
    };

    const paint = () => {
      const eHtml = links.map((l) =>
        `<line x1="${nodes[l.s].x.toFixed(1)}" y1="${nodes[l.s].y.toFixed(1)}" x2="${nodes[l.t].x.toFixed(1)}" y2="${nodes[l.t].y.toFixed(1)}" class="gv-edge"/>`).join("");
      const nHtml = nodes.map((n) => {
        const r = 6 + Math.min(7, n.degree * 1.6);
        const cls = "gv-node" + (n.orphan ? " orphan" : "") + (n.stale ? " stale" : "");
        const fill = n.orphan ? "var(--graph-orphan)" : (GRAPH_COLOR[n.kind] || "var(--graph-orphan)");
        const label = (n.title || n.id).slice(0, 14);
        return `<g class="${cls}" data-id="${esc(n.id)}" tabindex="0" role="button" aria-label="${esc(n.title || n.id)}">
            <title>${esc(n.title || n.id)}（${esc(WK_KIND[n.kind] || n.kind)}·${n.n_sources} 篇来源${n.orphan ? "·孤儿页" : ""}${n.stale ? "·已过时" : ""}）</title>
            <circle cx="${n.x.toFixed(1)}" cy="${n.y.toFixed(1)}" r="${r}" fill="${fill}"/>
            <text x="${n.x.toFixed(1)}" y="${(n.y + r + 11).toFixed(1)}" text-anchor="middle" class="gv-label">${esc(label)}</text>
          </g>`;
      }).join("");
      svg.innerHTML = eHtml + nHtml;
      svg.querySelectorAll(".gv-node").forEach((el) => {
        const open = () => openWikiPage(el.dataset.id);
        el.addEventListener("click", open);
        el.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
      });
    };

    GV.repaint = paint;
    if (GV.raf) cancelAnimationFrame(GV.raf);
    step = 0; tick();
  }

  (function wireWikiPage() {
    const kind = $("#wk-kind"); if (kind) kind.addEventListener("change", () => { WK.kind = kind.value; renderWikiList(); });
    const search = $("#wk-search"); if (search) search.addEventListener("input", () => { WK.search = search.value.trim(); renderWikiList(); });
    const sort = $("#wk-sort"); if (sort) sort.addEventListener("change", () => { WK.sort = sort.value; renderWikiList(); });
    const ag = $("#wk-agent"); if (ag) ag.addEventListener("change", () => { WK.agentOnly = ag.checked; renderWikiList(); });
    const nt = $("#wk-theme-new"); if (nt) nt.addEventListener("click", createWikiTheme);
    const closeWikiMore = () => { const more = document.querySelector(".wk-more"); if (more) more.open = false; };
    const lint = $("#wk-lint"); if (lint) lint.addEventListener("click", () => { closeWikiMore(); runLint(); });
    // EN-F3：时间线按钮 + 弹层关闭（Esc/遮罩关闭统一走 W2 的通用弹窗处理，见「W2」段）
    const tl = $("#wk-timeline"); if (tl) tl.addEventListener("click", () => { closeWikiMore(); openTimeline(); });
    const tlc = $("#wk-tl-close"); if (tlc) tlc.addEventListener("click", () => ($("#wk-tl-modal").hidden = true));
    const view = $("#wk-view"); if (view) view.addEventListener("click", toggleGraph);
    const hist = $("#wiki-hist"); if (hist) hist.addEventListener("click", () => toggleWikiHistory(hist.dataset.id));
  })();

  // ══════════════════════════════════════════
  //  Agent 页：MCP 接入引导（本机真实命令 + 工具表 + prompt 示例 + 深索现状）
  // ══════════════════════════════════════════
  let AG = { cfg: null };
  const AG_TOOLS = [
        ["“查库里关于 XX 的文献”", "search_localkb", "在你的文库里做混合检索，返回带统一来源评价、页码、可回溯引用的结果"],
    ["“库里现在有多少、索引到哪了”", "localkb_status", "看索引各档进度、篇数，以及已存了多少综合页"],
    ["“把库更新一下 / 深索一下”", "localkb_build", "触发建库或深索（加了新文献后增量更新）"],
    ["“把这个综述存进库”", "save_synthesis", "把 AI 综合出的结论写回成一页带引用的 wiki，下次能被检索命中"],
    ["“库里有没有现成的综述”", "list_wiki", "列出已有综述页，避免重复编写"],
    ["“打开那页综述给我看”", "get_wiki_page", "取某页综合的正文 + 来源页码引用"],
    ["“记住我偏好脚注 / 这个项目定了 XX”", "append_project_memory", "把偏好与已定决策写入项目记忆；研究主题结论与通用作业经验分档存放，切换助手后可直接衔接"],
    ["“这个题结论作废了 / 已经写完了”", "set_memory_topic_status", "把某个研究主题的档案标成进行中 / 已完成 / 已作废，作废的旧结论下次不会再被拿来用"],
    ["“看看有哪些综述该更新了”", "pending_wiki_updates", "查看新入库文献影响了哪些已有综述页，逐页判断标记过时或重写"],
    ["“从论文脚注里挖我缺了哪些核心文献”", "suggest_new_sources", "结合正文与法学页底脚注深挖库外高频引用文献，按期刊层级排序并附出处页码链接"],
    ["“建一张实证样本/制度对照研究表格并导出”", "table_create", "增量维护多行研究矩阵表（样本编码/修法沿革/文献矩阵），并导出 CSV 或 Word 三线表"],
    ["“体检这篇论文并组装可投稿的 Word 稿件”", "audit_draft", "按统一稿件体检门控核对引注、禁用表达与版式结构，配合 docx_toolkit 组装学术 DOCX 并按需执行双盲匿名深清"],
    ["“帮我核对并覆盖这篇 PDF 的印刷页码”", "set_page_override", "核准 PDF 物理页码与期刊或专著印刷页码的偏移，让检索定位与脚注直接对应真实印刷页码"],
    ["“新建一个技术/生活/独立课题工作空间并切换进去”", "create_space", "在 spaces/<空间ID>/ 下按模板建立物理隔离的独立记忆与交付区，非学术空间默认禁止写入学术库与综述库"],
    ["“整理跨空间混放记忆并做凭据隐私安全体检”", "migrate_space_assets", "自动补齐主题档案索引、只读扫描记忆高危凭证并脱敏预警，跨空间搬迁前先出建议单确认后双边原子执行"],
  ];
  const AG_PROMPTS = [
    "请用「论文初稿（少年司法版）」研究监督考察条件控制；先完整精读本题核心文献，再参照《三大刊结构》台账搭骨架。把逐字标题树连同每章要回答的问题、使用的材料和准备得出的判断给我看一眼，我没有异议就继续写全文。",
    "请用「综述（少年司法版）」梳理社会观护的理论谱系、制度模式、证据基础和未决争议，每个论断带原文页码。",
    "请用「论文初稿（通用暂用版）」研究自动化行政中的说明理由义务；同时提醒我这套流程尚未经过其他部门法训练验证。",
    "请用「综述」工作流整理库内关于认罪认罚从宽与司法信任的研究，区分规范观点与实证证据。",
    "维护我的知识库和综述主题归类；安全事项直接处理，需要研究判断的集中说明。",
    "帮我把这个题跨学科发散一下，列出需要补充的理论与文献。",
  ];
  function renderAgentCmds() {
    const d = AG.cfg; if (!d) return;
    const su = $("#ag-scope-user");
    $("#ag-claude").textContent = (su && su.checked) ? d.claude_cmd_user : d.claude_cmd;
    $("#ag-codex").textContent = d.codex_toml;
    const t3 = $("#ag-t3"); if (t3) t3.textContent = d.t3_prompt || "";
    $("#ag-json").textContent = d.mcp_json;
    // server 名不写死：换过端口的实例叫 localkb-<端口>，用户要在 /mcp 里认的是这个名字
    const mn = $("#ag-mcp-name"); if (mn && d.mcp_name) mn.textContent = d.mcp_name;
  }
  function renderAgentTools() {
    $("#ag-tools").innerHTML = AG_TOOLS.map(
      ([say, tool, desc]) => `<tr><td>${esc(say)}</td><td>${esc(desc)}</td></tr>`).join("");
    // 工具数用后端真实值，别用下面这张示例表的行数（只列了几个代表性的）
    const n = (AG.cfg && AG.cfg.tool_count) || AG_TOOLS.length;
    const tc = $("#ag-tool-count"); if (tc) tc.textContent = `（${n} 个工具）`;
  }
  function renderAgentPrompts() {
    $("#ag-prompts").innerHTML = AG_PROMPTS.map((p) => `<li>${esc(p)}</li>`).join("");
  }
  async function loadAgentDeep() {
    try {
      const st = await jget("/index/status");
      const withPdf = withFulltext(st), deep = st.deep_done || 0, xc = extractCounts(st);
      const pct = withPdf ? Math.round((Math.min(withPdf, deep + xc.blocked) / withPdf) * 100) : 0;
      $("#ag-deep").innerHTML = withPdf
        ? `已深索 <b>${num(deep)}</b> / 有全文附件 ${num(withPdf)} 篇（${pct}%）。` +
          ((deep + xc.blocked) < withPdf ? ` <a class="ag-link" id="ag-godeep">去「文献」页深索更多 →</a>`
            : (xc.blocked > 0 ? ` 可处理正文已完成 ${ic("check")}（${extractCountsText(st)}）` : ` 已全部深索完成 ${ic("check")}`)) + sacFrag(st)
        : `暂无可深索文献（当前库内尚无受支持的全文附件，或尚未完成建库）。`;
      const g = $("#ag-godeep");
      if (g) g.addEventListener("click", () => switchTab("browse"));
    } catch (e) { $("#ag-deep").textContent = "读取深索进度失败：" + e.message; }
  }
  function renderUpgradeHealth(h) {
    const box = $("#ag-upgrade"), list = $("#ag-upgrade-items"), health = $("#ag-upgrade-health");
    if (!box || !list || !health) return;
    AG.upgrade = h || { template_items: [] };
    const items = AG.upgrade.template_items || [];
    const pendingItems = items.map((x, i) => ({ ...x, _upgradeIndex: i }))
      .filter((x) => x.status === "pending" || x.status === "customized");
    // 本地模型是否安装是用户可自行选择的运行方式，不作为应用更新后的待处理提醒。
    const system = [["索引", AG.upgrade.index], ["运行环境", AG.upgrade.runtime]];
    const warnings = system.filter(([, x]) => x && ["stale", "missing", "unknown"].includes(x.state));
    const lightIndexOnly = !pendingItems.length && warnings.length === 1 && warnings[0][0] === "索引"
      && Array.isArray((warnings[0][1] || {}).changed) && warnings[0][1].changed.join(",") === "light";
    const singleSystemDetail = !pendingItems.length && warnings.length === 1
      ? (warnings[0][1].detail || "") : "";
    box.hidden = AG.upgradeDismissed || (!pendingItems.length && !warnings.length);
    if (box.hidden) return;
    const n = pendingItems.length;
    $("#ag-upgrade-title").textContent = n ? `${n} 项用户内容有新版待合并`
      : (lightIndexOnly ? "题录分类规则需要更新" : "应用更新后有项目需要留意");
    $("#ag-upgrade-sub").textContent = n
      ? "你的自定义版本未被覆盖。建议先查看差异并复制给 Agent 合并，也可以备份后直接采用新版。"
      : (lightIndexOnly ? (warnings[0][1].detail || "手动更新一次知识库即可，无需清空或重新深索。")
        : (singleSystemDetail || "应用已更新，下面的配套内容仍需人工处理。"));
    list.innerHTML = pendingItems.map((x) =>
      `<div class="ag-upgrade-item" data-upgrade-i="${x._upgradeIndex}">` +
      `<div class="agu-name">${esc(x.label)}${x.status === "customized" ? "（待合并文件写入失败）" : ""}</div>` +
      `<div class="agu-actions">` +
      `<button data-uact="diff">查看差异</button><button data-uact="agent">复制给 Agent 合并</button>` +
      `<button data-uact="ack">本版不再提醒</button><button class="agu-use" data-uact="replace">备份后采用新版</button>` +
      `</div><div class="agu-path">你的文件：${esc(x.main_path)}${x.new_path ? `<br>待合并新版：${esc(x.new_path)}` : ""}</div></div>`
    ).join("");
    // 正常状态不占警告卡；这里只显示确实需要处理的项目。
    health.innerHTML = warnings.map(([name, x]) => {
      const tip = x.action ? `；建议：${x.action}` : "";
      const action = name === "索引" && x.action === "手动更新知识库" && !x.full_rebuild
        ? `<button class="agu-health-action" data-uhealth="index">手动更新知识库</button>` : "";
      const detail = x.detail ? `；${x.detail}` : "";
      return `<div class="agu-health-line"><span class="agu-health warn" title="${esc((x.label || "") + detail + tip)}">${esc(name)}：${esc(x.label || "未知")}</span>${action}</div>`;
    }).join("");
    const refreshIndex = health.querySelector('[data-uhealth="index"]');
    if (refreshIndex) refreshIndex.addEventListener("click", doManualUpdate);
  }
  async function refreshUpgradeHealth() {
    AG.upgradeDismissed = false;
    const h = await jget("/upgrade/health");
    renderUpgradeHealth(h);
    return h;
  }
  function mergePrompt(x) {
    return `请帮我安全合并 PaperPiggy 的一项出厂内容升级。\n\n` +
      `我的版本：${x.main_path}\n待合并新版：${x.new_path || "（请以应用当前出厂版为准）"}\n\n` +
      `要求：1. 先读取并比较两个文件；2. 保留我的个性化规则、措辞和项目习惯；` +
      `3. 把新版新增且不冲突的要求合并进我的版本；4. 合并完成后请直接调用 merge_template_upgrade 写回（系统会自动把已处理的纯出厂副本归档到“历史备份/已处理出厂副本”，保留含手写批注的文件，不删历史备份）；` +
      `5. 遇到冲突先向我说明清楚，由我决定；6. 完成后说明保留了什么、新增了什么。`;
  }
  async function handleUpgradeAction(btn) {
    const row = btn.closest("[data-upgrade-i]");
    const x = AG.upgrade && (AG.upgrade.template_items || [])[Number(row && row.dataset.upgradeI)];
    if (!x) return;
    const act = btn.dataset.uact;
    if (act === "diff") {
      const d = await jget(`/upgrade/diff?kind=${encodeURIComponent(x.kind)}&key=${encodeURIComponent(x.key)}`);
      $("#upgrade-diff-title").textContent = `${x.label} · 版本差异`;
      $("#upgrade-diff-body").textContent = d.diff || "没有文字差异";
      $("#upgrade-diff-modal").hidden = false;
      return;
    }
    if (act === "agent") { await copyText(mergePrompt(x), btn); return; }
    if (act === "ack") {
      if (!(await uiConfirm("这不会改动你的主文件；纯出厂待合并副本将自动归档到“升级与备份/历史备份/已处理出厂副本”（含手写批注的旁本会保留），只对当前这个新版停止提醒。以后出厂内容再次更新，还会重新提醒。",
        { title: `本版不再提醒「${x.label}」？`, okText: "不再提醒" }))) return;
      await jpost("/upgrade/ack", { kind:x.kind, key:x.key, current_hash:x.current_hash });
      await refreshUpgradeHealth(); return;
    }
    if (act === "replace") {
      if (!(await uiConfirm("你的当前文件会先保存到“升级与备份/历史备份”，然后主文件改成最新版；纯出厂待合并副本会自动归档到“历史备份/已处理出厂副本”，不会删除任何历史备份或手写批注。",
        { title: `采用新版「${x.label}」？`, okText: "备份后采用新版", danger:true }))) return;
      const r = await jpost("/upgrade/replace", { kind:x.kind, key:x.key, current_hash:x.current_hash, confirm:"replace_with_factory" });
      await uiNotice(r.backup ? `已采用新版。你的原版本备份在：\n${r.backup}` : "已采用新版。", { title:"处理完成" });
      await refreshUpgradeHealth();
    }
  }
  async function loadAgentConfig() {
    try {
      const d = await jget("/agent/mcp-config");
      AG.cfg = d;
      $("#ag-run").classList.toggle("ok", !!d.server_running);
      // agent-status-dot-always-green：绿点只代表本地库服务在线，不代表 MCP 已接好
      // 端口可由 LOCALKB_PORT 覆盖（开发态换端口用），所以显示实际地址而不是写死 8770
      $("#ag-run-txt").textContent = d.server_running
        ? `本地库服务在线（不代表 MCP 已接好）· ${location.host}` : "本地库服务未就绪";
      renderAgentCmds();
      $("#ag-schema").textContent = d.wiki_schema_md || "";
      // Agent 专属文件夹路径（📦 交付物 / 📚 资料库）——后端算好本机绝对路径直接展示
      const op = $("#ag-output-path"); if (op) op.textContent = d.agent_output_dir || "（首次接入后生成）";
      const rp = $("#ag-rely-path"); if (rp) rp.textContent = d.agent_rely_dir || "（首次接入后生成）";
      renderUpgradeHealth(d.upgrade_health || {});
      agentLoaded = true;   // 成功才置位
    } catch (e) {
      $("#ag-run-txt").textContent = "读取接入信息失败：" + e.message;
    }
    renderAgentTools();     // 静态表，无需等网络
    renderAgentPrompts();
    loadAgentDeep();        // 复用 /index/status
    await loadAgentSpaces(); // 🗂️ 多工作空间分区栏
    loadAgentOutputs();     // 📦 交付物（按当前选中空间）
    loadAgentSkills();      // 🛠️ 技能（工作流）（按当前选中空间）
    loadAgentTasks();       // ⏰ 定时任务（按当前选中空间或跨空间汇总）
  }
  function _curSpaceObj() {
    return agentSpaces.find((s) => s.id === agentActiveSpace) || agentSpaces[0] || null;
  }
  function _applySpaceFolderPaths() {
    const sp = _curSpaceObj();
    const op = $("#ag-output-path");
    const rp = $("#ag-rely-path");
    const badge = $("#ag-space-badge");
    const grpBtn = $("#ag-skills-groups-btn");
    if (sp && sp.paths) {
      if (op) op.textContent = sp.paths.output_dir || "";
      if (rp) rp.textContent = sp.paths.rely_dir || "";
    }
    if (badge) {
      if (sp && sp.id !== "default") {
        badge.hidden = false;
        badge.textContent = sp.strict_isolation
          ? "强隔离独立空间（不写入学术库与综述库）"
          : "独立工作区（不写入学术库与综述库）";
      } else {
        badge.hidden = true;
        badge.textContent = "";
      }
    }
    if (grpBtn) grpBtn.hidden = (agentActiveSpace !== "default");
    if (agentActiveSpace !== "default") {
      const hidToggle = $("#ag-skills-hidden-toggle"); if (hidToggle) hidToggle.hidden = true;
      const hidWrap = $("#ag-skills-hidden-wrap"); if (hidWrap) hidWrap.hidden = true;
      closeWorkflowGroupsModal();
    }
  }
  function renderAgentSpaces() {
    const box = $("#ag-spaces-pills");
    if (!box) return;
    const allWrap = $("#ag-spaces-alltasks-wrap");
    if (allWrap) allWrap.hidden = agentSpaces.length <= 1;
    if (!agentSpaces.length) {
      box.innerHTML = `<button class="ag-space-pill active" type="button" data-space="default">学术研究</button>`;
      _applySpaceFolderPaths();
      return;
    }
    box.innerHTML = agentSpaces.map((sp) => {
      const act = sp.id === agentActiveSpace ? " active" : "";
      const tip = `${sp.name}（${sp.id}）· ${sp.description || ""}`;
      return `<button class="ag-space-pill${act}" type="button" data-space="${esc(sp.id)}" title="${esc(tip)}">${esc(sp.name || sp.id)}</button>`;
    }).join("");
    box.querySelectorAll(".ag-space-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextId = btn.dataset.space || "default";
        if (nextId === agentActiveSpace) return;
        agentActiveSpace = nextId;
        agentOutputsExpanded = null;
        renderAgentSpaces();
        loadAgentOutputs();
        loadAgentSkills();
        loadAgentTasks();
      });
    });
    _applySpaceFolderPaths();
  }
  async function loadAgentSpaces() {
    try {
      const d = await jget("/spaces");
      agentSpaces = (d && Array.isArray(d.spaces)) ? d.spaces : [];
      agentSpaceTemplates = (d && Array.isArray(d.templates)) ? d.templates : [];
      if (!agentSpaces.some((s) => s.id === agentActiveSpace)) {
        agentActiveSpace = "default";
      }
    } catch (_) {
      agentSpaces = [];
      agentSpaceTemplates = [];
      agentActiveSpace = "default";
    }
    renderAgentSpaces();
  }
  function renderSpaceTemplatePicker() {
    const grid = $("#space-tpl-grid");
    if (!grid) return;
    const list = agentSpaceTemplates.length ? agentSpaceTemplates : [
      { id: "tech", suggested_slug: "tech", name: "技术与工程", description: "工具调试、自动化脚本、软件与设备配置" },
      { id: "life", suggested_slug: "life", name: "个人生活与财务", description: "个人理财追踪、日常消费、手账与行政代办" },
      { id: "topic", suggested_slug: "topic", name: "独立课题 / 协作（强隔离）", description: "独立研究项目、代管课题或强隔离工作区" },
      { id: "blank", suggested_slug: "custom", name: "通用空白空间", description: "自定义用途的干净四区记忆工作区" },
    ];
    grid.innerHTML = list.map((tpl) => {
      const active = tpl.id === _spaceModalSelectedTpl ? " active" : "";
      return `<button type="button" class="space-tpl-card${active}" data-tpl="${esc(tpl.id)}">`
        + `<b>${esc(tpl.name)}</b><small>${esc(tpl.description || "")}</small></button>`;
    }).join("");
    grid.querySelectorAll(".space-tpl-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        _spaceModalSelectedTpl = btn.dataset.tpl || "blank";
        const tpl = list.find((x) => x.id === _spaceModalSelectedTpl);
        if (tpl) {
          const nInp = $("#space-name-inp"), idInp = $("#space-id-inp"), dInp = $("#space-desc-inp");
          if (nInp) nInp.value = tpl.name || "";
          if (idInp) idInp.value = tpl.suggested_slug || "";
          if (dInp) dInp.value = tpl.description || "";
        }
        renderSpaceTemplatePicker();
      });
    });
  }
  function openCreateSpaceModal() {
    const m = $("#space-create-modal");
    if (!m) return;
    const errEl = $("#space-create-err");
    if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
    _spaceModalSelectedTpl = "tech";
    renderSpaceTemplatePicker();
    const first = agentSpaceTemplates.find((x) => x.id === _spaceModalSelectedTpl) || agentSpaceTemplates[0];
    const nInp = $("#space-name-inp"), idInp = $("#space-id-inp"), dInp = $("#space-desc-inp");
    if (first) {
      if (nInp) nInp.value = first.name || "";
      if (idInp) idInp.value = first.suggested_slug || "";
      if (dInp) dInp.value = first.description || "";
    }
    m.hidden = false;
    if (nInp) nInp.focus();
  }
  function closeCreateSpaceModal() {
    const m = $("#space-create-modal");
    if (m) m.hidden = true;
  }
  async function submitCreateSpace() {
    const nInp = $("#space-name-inp"), idInp = $("#space-id-inp"), dInp = $("#space-desc-inp");
    const errEl = $("#space-create-err"), btn = $("#space-create-submit");
    const name = (nInp && nInp.value || "").trim();
    const space_id = (idInp && idInp.value || "").trim().toLowerCase();
    const description = (dInp && dInp.value || "").trim();
    const showErr = (msg) => {
      if (errEl) { errEl.textContent = msg; errEl.hidden = false; }
      else flashToast(msg);
    };
    if (!name) { showErr("请填写空间中文名。"); return; }
    if (!space_id) { showErr("请填写目录英文代号（如 life / tech）。"); return; }
    if (btn) btn.disabled = true;
    try {
      const r = await jpost("/spaces", { space_id, name, template: _spaceModalSelectedTpl, description });
      if (!r || r.ok === false) {
        showErr((r && (r.detail || r.msg)) || "创建空间失败");
        return;
      }
      closeCreateSpaceModal();
      agentActiveSpace = (r.space && r.space.id) || space_id;
      agentOutputsExpanded = null;
      await loadAgentSpaces();
      loadAgentOutputs();
      loadAgentSkills();
      loadAgentTasks();
      flashToast(`已新建工作空间「${name}」（spaces/${agentActiveSpace}/）`);
    } catch (e) {
      showErr(e.message || String(e));
    } finally {
      if (btn) btn.disabled = false;
    }
  }
  function syncAgentExpandSection(toggle, box, expanded) {
    const isExp = !!expanded;
    if (toggle) {
      toggle.hidden = false;
      toggle.setAttribute("aria-expanded", String(isExp));
      toggle.textContent = isExp ? "收起 ⌃" : "展开 ⌄";
    }
    if (box) {
      box.hidden = !isExp;
    }
    return isExp;
  }
  // C4：交付物——读 /agent/outputs（扫「交付物/*」子文件夹），保持最近修改在前。
  //     超过五项默认显示第一排（五项），可点「展开 ⌄」显示全部；不超过五项可点「收起 ⌃ / 展开 ⌄」折叠整区。
  async function openAgentFolder(which, btn) {
    const oldHtml = btn && btn.innerHTML;
    try {
      const r = await jpost("/agent/open_folder", { which, space: agentActiveSpace });
      if (r && r.ok === false) throw new Error(r.msg || "打开失败");
      if (btn) { btn.textContent = "已在文件管理器打开"; setTimeout(() => (btn.innerHTML = oldHtml), 1600); }
    } catch (e) {
      if (btn) { btn.textContent = "打开失败：" + (e.message || e); setTimeout(() => (btn.innerHTML = oldHtml), 2200); }
      else flashToast("打开文件夹失败：" + (e.message || e));
    }
  }
  async function openAgentOutput(name, card) {
    if (!name || (card && card.getAttribute("aria-busy") === "true")) return;
    if (card) { card.setAttribute("aria-busy", "true"); card.classList.add("opening"); }
    try {
      const r = await jpost("/agent/open_output", { name, space: agentActiveSpace });
      if (r && r.ok === false) throw new Error(r.msg || "打开失败");
    } catch (e) {
      flashToast("打开交付物失败：" + (e.message || e));
    } finally {
      if (card) { card.removeAttribute("aria-busy"); card.classList.remove("opening"); }
    }
  }
  function renderAgentOutputs() {
    const box = $("#ag-outputs"); if (!box) return;
    const toggle = $("#ag-outputs-toggle");
    const empty = (msg) => { box.innerHTML = `<div class="ag-outputs-empty">${msg}</div>`; };
    if (agentOutputsExpanded === null) {
      agentOutputsExpanded = agentOutputs.length <= AGENT_OUTPUT_COLLAPSED_COUNT;
    }
    if (toggle) {
      toggle.hidden = agentOutputs.length === 0;
      toggle.setAttribute("aria-expanded", String(agentOutputs.length > 0 && !!agentOutputsExpanded));
      toggle.textContent = agentOutputsExpanded ? "收起 ⌃" : "展开 ⌄";
    }
    box.hidden = agentOutputs.length > 0 && agentOutputs.length <= AGENT_OUTPUT_COLLAPSED_COUNT && !agentOutputsExpanded;
    if (!agentOutputs.length) {
      empty(`暂无交付物。Agent 将论文、资料汇编或周报写入「交付物」目录后，点击右上角 <b>${ic("refresh")} 刷新</b> 即可显示。`);
      return;
    }
    const items = agentOutputsExpanded
      ? agentOutputs
      : agentOutputs.slice(0, AGENT_OUTPUT_COLLAPSED_COUNT);
    box.innerHTML = items.map((o) => {
      const fileCount = o.file_count != null ? o.file_count : (o.n_files || 0);
      const subdirCount = o.subdir_count || 0;
      const counts = o.name === "定时任务"
        ? [`${subdirCount} 个任务文件夹`, `${fileCount} 个成果文件（含子文件夹）`]
        : [`${fileCount} 个文件${subdirCount ? "（含子文件夹）" : ""}`,
           subdirCount ? `${subdirCount} 个子文件夹` : null];
      const stats = [...counts, o.has_readme ? "含说明" : null]
        .filter(Boolean).map((x) => `<span>${x}</span>`).join(`<i class="ag-sep">·</i>`);
      return `<div class="ag-output-item" role="button" tabindex="0" data-output="${esc(o.name)}" title="打开这个交付物">`
        + `<div class="ag-output-name"><span class="ag-output-ico">${ic("folder")}</span><span>${esc(o.name)}</span></div>`
        + `<div class="ag-output-meta"><span>${o.mtime ? esc(o.mtime) : "日期未知"}</span></div>`
        + `<div class="ag-output-stats">${stats}</div></div>`;
    }).join("");
    box.querySelectorAll(".ag-output-item").forEach((card) => {
      const open = () => openAgentOutput(card.dataset.output, card);
      card.addEventListener("click", open);
      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); }
      });
    });
  }
  async function loadAgentOutputs() {
    const box = $("#ag-outputs"); if (!box) return;
    const empty = (msg) => { box.innerHTML = `<div class="ag-outputs-empty">${msg}</div>`; };
    try {
      const d = await jget(`/agent/outputs?limit=0&space=${encodeURIComponent(agentActiveSpace)}`);
      agentOutputs = (d && d.outputs) || [];
      renderAgentOutputs();
    } catch (e) {
      agentOutputs = [];
      const toggle = $("#ag-outputs-toggle"); if (toggle) toggle.hidden = true;
      box.hidden = false;
      empty(`暂时无法读取交付物列表（本地服务可能尚未就绪），稍后点击 <b>${ic("refresh")} 刷新</b> 重试。`);
    }
  }
  // 技能（工作流）：读 /agent/workflows（扫「资料库/技能/*.md」），默认展开；
  // 点卡片复制名称、点「打开文件」打开 .md、支持自定义分区域展示与拖拽归组（不移动磁盘文件）。
  function normalizeWorkflowGroups(raw) {
    if (!Array.isArray(raw)) return [];
    const seenIds = new Set();
    const seenWfs = new Set();
    const out = [];
    let autoIdx = 1;
    for (const item of raw) {
      if (!item || typeof item !== "object") continue;
      const name = String(item.name || "").trim().slice(0, 40);
      if (!name) continue;
      let gid = String(item.id || "").trim();
      if (!gid || !/^[A-Za-z0-9_-]{1,64}$/.test(gid) || seenIds.has(gid)) {
        do { gid = "grp_" + (autoIdx++); } while (seenIds.has(gid));
      }
      seenIds.add(gid);
      const wfs = [];
      for (const wf of (Array.isArray(item.workflows) ? item.workflows : [])) {
        const fn = typeof wf === "string" ? wf.trim() : "";
        if (!fn || seenWfs.has(fn)) continue;
        seenWfs.add(fn);
        wfs.push(fn);
      }
      out.push({ id: gid, name, workflows: wfs, collapsed: !!item.collapsed });
    }
    return out;
  }
  function cloneWorkflowGroups(groups) {
    return (groups || []).map((g) => ({
      id: g.id,
      name: g.name,
      workflows: Array.isArray(g.workflows) ? g.workflows.slice() : [],
      collapsed: !!g.collapsed,
    }));
  }
  async function copyAgentWorkflowName(label, card) {
    const txt = String(label || "").trim();
    if (!txt) return;
    const markCopied = () => {
      if (!card) return;
      if (card._copyTimer) clearTimeout(card._copyTimer);
      card.classList.add("is-copied");
      card._copyTimer = setTimeout(() => {
        card.classList.remove("is-copied");
        card._copyTimer = null;
      }, 1200);
    };
    try {
      await navigator.clipboard.writeText(txt);
      markCopied();
      return;
    } catch (_) {}
    const ta = document.createElement("textarea");
    ta.value = txt; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.focus(); ta.select();
    try {
      if (document.execCommand("copy")) markCopied();
      else flashToast("复制失败，请手动复制：" + txt);
    } catch (_) {
      flashToast("复制失败，请手动复制：" + txt);
    }
    document.body.removeChild(ta);
  }
  async function openAgentWorkflow(filename, card) {
    if (!filename || (card && card.getAttribute("aria-busy") === "true")) return;
    if (card) { card.setAttribute("aria-busy", "true"); card.classList.add("opening"); }
    try {
      const r = await jpost("/agent/open_workflow", { filename, space: agentActiveSpace });
      if (r && r.ok === false) throw new Error(r.detail || r.msg || "打开失败");
    } catch (e) {
      flashToast("打开工作流文件失败：" + (e.message || e));
    } finally {
      if (card) { card.removeAttribute("aria-busy"); card.classList.remove("opening"); }
    }
  }
  async function saveHiddenWorkflows(nextHidden) {
    if (agentActiveSpace !== "default") return;
    const cleaned = Array.from(new Set((nextHidden || []).filter((x) => typeof x === "string" && x.trim())));
    const prev = agentHiddenWorkflows.slice();
    const seq = ++_wfHideSeq;
    agentHiddenWorkflows = cleaned;
    renderAgentSkills();
    try {
      const r = await jpost("/setup/ui_prefs", { hidden_workflows: cleaned });
      if (seq !== _wfHideSeq || agentActiveSpace !== "default") return;
      if (r && r.ui && Array.isArray(r.ui.hidden_workflows)) {
        agentHiddenWorkflows = Array.from(new Set(r.ui.hidden_workflows.filter((x) => typeof x === "string" && x.trim())));
        renderAgentSkills();
      }
    } catch (e) {
      if (seq !== _wfHideSeq || agentActiveSpace !== "default") return;
      agentHiddenWorkflows = prev;
      renderAgentSkills();
      flashToast("保存工作流隐藏设置失败：" + (e.message || e));
    }
  }
  async function saveWorkflowGroups(nextGroups) {
    if (agentActiveSpace !== "default") return false;
    const cleaned = normalizeWorkflowGroups(nextGroups);
    const prev = cloneWorkflowGroups(agentWorkflowGroups);
    const seq = ++_wfGroupSeq;
    agentWorkflowGroups = cleaned;
    renderAgentSkills();
    try {
      const r = await jpost("/setup/ui_prefs", { workflow_groups: cleaned });
      if (seq !== _wfGroupSeq || agentActiveSpace !== "default") return true;
      if (r && r.ok === false) throw new Error(r.detail || r.msg || "保存失败");
      if (r && r.ui && Array.isArray(r.ui.workflow_groups)) {
        agentWorkflowGroups = normalizeWorkflowGroups(r.ui.workflow_groups);
        renderAgentSkills();
      }
      return true;
    } catch (e) {
      if (seq !== _wfGroupSeq || agentActiveSpace !== "default") return false;
      agentWorkflowGroups = prev;
      renderAgentSkills();
      flashToast("保存工作流分组失败：" + (e.message || e));
      return false;
    }
  }
  function skillTileLabel(s) {
    return (s && (s.stem || String(s.filename || "").replace(/\.md$/i, "") || s.name)) || "";
  }
  function renderAgentSkills() {
    const box = $("#ag-skills"); if (!box) return;
    const body = $("#ag-skills-body") || box;
    const toggle = $("#ag-skills-toggle");
    const groupsBtn = $("#ag-skills-groups-btn");
    const hiddenToggle = $("#ag-skills-hidden-toggle");
    const hiddenWrap = $("#ag-skills-hidden-wrap");
    const hiddenBox = $("#ag-skills-hidden");
    syncAgentExpandSection(toggle, body, agentSkillsExpanded);
    if (groupsBtn) {
      const gc = agentWorkflowGroups.length;
      groupsBtn.classList.toggle("has-groups", gc > 0);
      groupsBtn.innerHTML = `${ic("layers")} ${gc > 0 ? `分组管理 (${gc})` : "分组管理"}`;
    }
    if (!agentSkills.length) {
      box.className = "ag-outputs ag-skills-grid";
      if (hiddenToggle) hiddenToggle.hidden = true;
      if (hiddenWrap) hiddenWrap.hidden = true;
      box.innerHTML = `<div class="ag-outputs-empty">尚未检测到工作流文件。接入 AI 助手或点击右上角 <b>${ic("refresh")} 刷新</b> 初始化 <code>0_Agent资料库/技能/</code> 后即可查看。</div>`;
      return;
    }
    const allowHide = (agentActiveSpace === "default");
    const useGroups = allowHide && agentWorkflowGroups.length > 0;
    const hiddenSet = allowHide ? new Set(agentHiddenWorkflows) : new Set();
    const visible = allowHide ? agentSkills.filter((s) => !hiddenSet.has(s.filename)) : agentSkills.slice();
    const hiddenList = allowHide ? agentSkills.filter((s) => hiddenSet.has(s.filename)) : [];
    if (!hiddenList.length) agentSkillsHiddenOpen = false;
    if (hiddenToggle) {
      hiddenToggle.hidden = !allowHide || hiddenList.length === 0;
      const drawerShowing = !!(allowHide && agentSkillsHiddenOpen && agentSkillsExpanded && hiddenList.length > 0);
      hiddenToggle.setAttribute("aria-expanded", String(drawerShowing));
      hiddenToggle.innerHTML = drawerShowing
        ? "收起隐藏"
        : `${ic("eye-off")} 已隐藏 ${hiddenList.length} 项`;
      hiddenToggle.title = drawerShowing ? "收起已隐藏的工作流列表" : "查看或恢复已隐藏的工作流";
    }
    const tileTip = (s) => {
      const opt = (s.activation === "explicit_only" || s.is_optional) ? "按需扩展（仅点名启用）" : "";
      const head = [skillTileLabel(s), opt, s.summary].filter(Boolean).join(" — ");
      return head ? `${head}（点击卡片复制名称）` : "点击卡片复制工作流名称";
    };
    const renderTile = (s, { isHidden = false, draggable = false } = {}) => {
      const label = skillTileLabel(s);
      const dragAttr = draggable ? ' draggable="true"' : "";
      const cls = isHidden ? "ag-output-item ag-skill-tile is-hidden-tile" : "ag-output-item ag-skill-tile";
      const actions = isHidden
        ? `<button class="ag-skill-open" type="button" data-open-wf="${esc(s.filename)}" title="打开工作流文件">打开文件</button>`
          + (allowHide ? `<button class="ag-skill-unhide" type="button" data-unhide-wf="${esc(s.filename)}" title="恢复到上方技能列表">取消隐藏</button>` : "")
        : `<button class="ag-skill-open" type="button" data-open-wf="${esc(s.filename)}" title="打开工作流文件">打开文件</button>`
          + (allowHide ? `<button class="ag-skill-hide" type="button" data-hide-wf="${esc(s.filename)}" title="从此列表隐藏（不删文件，随时可恢复）" aria-label="隐藏工作流 ${esc(label)}">${ic("eye-off")}</button>` : "");
      return `<div class="${cls}" role="button" tabindex="0"${dragAttr} data-wf="${esc(s.filename)}" data-copy-name="${esc(label)}" title="${esc(tileTip(s))}">`
        + `<div class="ag-output-name"><span class="ag-output-ico">${ic("file-text")}</span><span>${esc(label)}</span></div>`
        + `<div class="ag-skill-actions">${actions}</div>`
        + `<span class="ag-skill-copied-badge" aria-hidden="true">已复制</span>`
        + `</div>`;
    };
    if (!visible.length) {
      box.className = "ag-outputs ag-skills-grid";
      box.innerHTML = `<div class="ag-outputs-empty ag-skills-all-hidden">`
        + `<span>当前已隐藏全部 ${num(agentSkills.length)} 个工作流（不删除文件，也不影响 AI 按规则读取）。</span>`
        + `<button type="button" class="ag-skills-inline-act" data-skills-act="toggle-hidden">${agentSkillsHiddenOpen ? "收起隐藏列表" : "展开已隐藏"}</button>`
        + (allowHide ? `<button type="button" class="ag-skills-inline-act is-primary" data-skills-act="restore-all">全部恢复</button>` : "")
        + `</div>`;
      box.querySelectorAll(".ag-skills-inline-act").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (btn.dataset.skillsAct === "restore-all") {
            if (agentActiveSpace !== "default") return;
            agentSkillsHiddenOpen = false;
            saveHiddenWorkflows([]);
          } else {
            agentSkillsHiddenOpen = !agentSkillsHiddenOpen;
            renderAgentSkills();
          }
        });
      });
    } else if (!useGroups) {
      box.className = "ag-outputs ag-skills-grid";
      box.innerHTML = visible.map((s) => renderTile(s)).join("");
    } else {
      box.className = "ag-skills-groups-wrap";
      const visibleByFn = new Map(visible.map((s) => [s.filename, s]));
      const assigned = new Set();
      const blocks = [];
      for (const grp of agentWorkflowGroups) {
        const items = [];
        for (const fn of grp.workflows) {
          const s = visibleByFn.get(fn);
          if (s) {
            items.push(s);
            assigned.add(fn);
          }
        }
        const collapsed = !!grp.collapsed;
        const bodyHtml = items.length
          ? items.map((s) => renderTile(s, { draggable: true })).join("")
          : `<div class="ag-skill-group-empty">暂无技能，可直接拖拽卡片到此区域，或点右侧「编辑」批量分配。</div>`;
        blocks.push(
          `<div class="ag-skill-group${collapsed ? " is-collapsed" : ""}" data-group-id="${esc(grp.id)}">`
          + `<div class="ag-skill-group-head">`
          + `<button type="button" class="ag-skill-group-toggle" data-toggle-group="${esc(grp.id)}" aria-expanded="${String(!collapsed)}">`
          + `<span class="ag-skill-group-chev" aria-hidden="true">${collapsed ? "▸" : "▾"}</span>`
          + `<span class="ag-skill-group-name">${esc(grp.name)}</span>`
          + `<span class="ag-skill-group-cnt">${items.length}</span>`
          + `</button>`
          + `<button type="button" class="ag-skill-group-edit" data-edit-group="${esc(grp.id)}" title="管理该区域的技能">编辑</button>`
          + `</div>`
          + `<div class="ag-outputs ag-skills-grid" data-group-grid="${esc(grp.id)}"${collapsed ? " hidden" : ""}>${bodyHtml}</div>`
          + `</div>`
        );
      }
      const ungrouped = visible.filter((s) => !assigned.has(s.filename));
      const ugCollapsed = ungrouped.length > 0 ? !!agentUngroupedCollapsed : false;
      const ugBody = ungrouped.length
        ? ungrouped.map((s) => renderTile(s, { draggable: true })).join("")
        : `<div class="ag-skill-group-empty">拖到这里可移出自定义分组，回到「未分组」。</div>`;
      blocks.push(
        `<div class="ag-skill-group is-ungrouped${ungrouped.length === 0 ? " is-drag-only" : ""}${ugCollapsed ? " is-collapsed" : ""}" data-group-id="__ungrouped__">`
        + `<div class="ag-skill-group-head">`
        + `<button type="button" class="ag-skill-group-toggle" data-toggle-group="__ungrouped__" aria-expanded="${String(!ugCollapsed)}">`
        + `<span class="ag-skill-group-chev" aria-hidden="true">${ugCollapsed ? "▸" : "▾"}</span>`
        + `<span class="ag-skill-group-name">未分组</span>`
        + `<span class="ag-skill-group-cnt">${ungrouped.length}</span>`
        + `</button>`
        + `</div>`
        + `<div class="ag-outputs ag-skills-grid" data-group-grid="__ungrouped__"${ugCollapsed ? " hidden" : ""}>${ugBody}</div>`
        + `</div>`
      );
      box.innerHTML = blocks.join("");
    }
    if (hiddenWrap && hiddenBox) {
      hiddenWrap.hidden = !(hiddenList.length > 0 && agentSkillsHiddenOpen);
      if (!hiddenWrap.hidden) {
        hiddenBox.innerHTML = hiddenList.map((s) => renderTile(s, { isHidden: true })).join("");
      } else {
        hiddenBox.innerHTML = "";
      }
    }
    const wireTiles = (root) => {
      if (!root) return;
      root.querySelectorAll(".ag-skill-open").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const fn = btn.dataset.openWf;
          const card = btn.closest(".ag-skill-tile");
          if (fn) openAgentWorkflow(fn, card);
        });
        btn.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") e.stopPropagation();
        });
      });
      root.querySelectorAll(".ag-skill-hide").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          if (agentActiveSpace !== "default") return;
          const fn = btn.dataset.hideWf;
          if (!fn) return;
          const next = agentHiddenWorkflows.includes(fn) ? agentHiddenWorkflows.slice() : agentHiddenWorkflows.concat([fn]);
          saveHiddenWorkflows(next);
        });
        btn.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") e.stopPropagation();
        });
      });
      root.querySelectorAll(".ag-skill-unhide").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          if (agentActiveSpace !== "default") return;
          const fn = btn.dataset.unhideWf;
          if (!fn) return;
          saveHiddenWorkflows(agentHiddenWorkflows.filter((x) => x !== fn));
        });
        btn.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") e.stopPropagation();
        });
      });
      root.querySelectorAll(".ag-skill-tile").forEach((card) => {
        const doCopy = () => {
          if (Date.now() < _wfSuppressClickUntil) return;
          copyAgentWorkflowName(card.dataset.copyName || "", card);
        };
        card.addEventListener("click", (e) => {
          if (e.target && e.target.closest(".ag-skill-actions")) return;
          doCopy();
        });
        card.addEventListener("keydown", (e) => {
          if (e.target && e.target.closest(".ag-skill-actions")) return;
          if (e.key === "Enter" || e.key === " ") { e.preventDefault(); doCopy(); }
        });
      });
    };
    const wireGroups = (root) => {
      if (!root || !useGroups) return;
      root.querySelectorAll(".ag-skill-group-toggle").forEach((btn) => {
        btn.addEventListener("click", () => {
          const gid = btn.dataset.toggleGroup;
          if (!gid) return;
          if (gid === "__ungrouped__") {
            agentUngroupedCollapsed = !agentUngroupedCollapsed;
            renderAgentSkills();
            return;
          }
          const next = cloneWorkflowGroups(agentWorkflowGroups).map((g) =>
            g.id === gid ? Object.assign({}, g, { collapsed: !g.collapsed }) : g
          );
          saveWorkflowGroups(next);
        });
      });
      root.querySelectorAll(".ag-skill-group-edit").forEach((btn) => {
        btn.addEventListener("click", () => {
          openWorkflowGroupsModal(btn.dataset.editGroup || "");
        });
      });
      const clearDropMarks = () => {
        root.querySelectorAll(".is-drop-target").forEach((el) => el.classList.remove("is-drop-target"));
        root.querySelectorAll(".is-drop-before").forEach((el) => el.classList.remove("is-drop-before"));
      };
      const moveWorkflowToGroup = (fn, targetGroupId, beforeFilename) => {
        if (!fn) return;
        const next = cloneWorkflowGroups(agentWorkflowGroups);
        for (const g of next) {
          g.workflows = g.workflows.filter((x) => x !== fn);
        }
        if (targetGroupId && targetGroupId !== "__ungrouped__") {
          const dest = next.find((g) => g.id === targetGroupId);
          if (dest) {
            dest.collapsed = false;
            if (beforeFilename && beforeFilename !== fn) {
              const idx = dest.workflows.indexOf(beforeFilename);
              if (idx >= 0) dest.workflows.splice(idx, 0, fn);
              else dest.workflows.push(fn);
            } else {
              dest.workflows.push(fn);
            }
          }
        }
        saveWorkflowGroups(next);
      };
      root.querySelectorAll('.ag-skill-tile[draggable="true"]').forEach((card) => {
        card.addEventListener("dragstart", (e) => {
          const fn = card.dataset.wf || "";
          if (!fn) return;
          _wfDragFilename = fn;
          root.classList.add("is-dragging");
          card.classList.add("is-dragging-card");
          if (e.dataTransfer) {
            e.dataTransfer.effectAllowed = "move";
            try { e.dataTransfer.setData("text/plain", fn); } catch (_) {}
          }
        });
        card.addEventListener("dragend", () => {
          _wfDragFilename = "";
          _wfSuppressClickUntil = Date.now() + 180;
          root.classList.remove("is-dragging");
          card.classList.remove("is-dragging-card");
          clearDropMarks();
        });
        card.addEventListener("dragover", (e) => {
          if (!_wfDragFilename || _wfDragFilename === card.dataset.wf) return;
          const grpEl = card.closest(".ag-skill-group");
          if (!grpEl) return;
          e.preventDefault();
          e.stopPropagation();
          clearDropMarks();
          grpEl.classList.add("is-drop-target");
          if (grpEl.dataset.groupId !== "__ungrouped__") {
            card.classList.add("is-drop-before");
          }
        });
        card.addEventListener("drop", (e) => {
          const fn = _wfDragFilename || (e.dataTransfer && e.dataTransfer.getData("text/plain")) || "";
          const grpEl = card.closest(".ag-skill-group");
          if (!fn || !grpEl) return;
          e.preventDefault();
          e.stopPropagation();
          _wfDragFilename = "";
          _wfSuppressClickUntil = Date.now() + 180;
          root.classList.remove("is-dragging");
          clearDropMarks();
          moveWorkflowToGroup(fn, grpEl.dataset.groupId, card.dataset.wf);
        });
      });
      root.querySelectorAll(".ag-skill-group").forEach((grpEl) => {
        grpEl.addEventListener("dragover", (e) => {
          if (!_wfDragFilename) return;
          e.preventDefault();
          clearDropMarks();
          grpEl.classList.add("is-drop-target");
        });
        grpEl.addEventListener("dragleave", (e) => {
          if (!grpEl.contains(e.relatedTarget)) {
            grpEl.classList.remove("is-drop-target");
          }
        });
        grpEl.addEventListener("drop", (e) => {
          const fn = _wfDragFilename || (e.dataTransfer && e.dataTransfer.getData("text/plain")) || "";
          if (!fn) return;
          e.preventDefault();
          _wfDragFilename = "";
          _wfSuppressClickUntil = Date.now() + 180;
          root.classList.remove("is-dragging");
          clearDropMarks();
          moveWorkflowToGroup(fn, grpEl.dataset.groupId, "");
        });
      });
    };
    wireTiles(box);
    wireGroups(box);
    wireTiles(hiddenBox);
  }
  function _wfGenGroupId() {
    const used = new Set(_wfGroupModalDraft.map((g) => g.id));
    let n = _wfGroupModalDraft.length + 1;
    while (used.has("grp_" + n)) n += 1;
    return "grp_" + n;
  }
  function renderWorkflowGroupsModal() {
    const listEl = $("#wf-groups-list");
    const edEl = $("#wf-groups-editor");
    if (!listEl || !edEl) return;
    if (!_wfGroupModalDraft.some((g) => g.id === _wfGroupModalActiveId)) {
      _wfGroupModalActiveId = _wfGroupModalDraft.length ? _wfGroupModalDraft[0].id : "";
    }
    if (!_wfGroupModalDraft.length) {
      listEl.innerHTML = `<div class="wf-groups-empty">尚未创建任何分组。<br>在上方输入区域名称（如「论文写作」「日常工具」）点击「新建分组」即可开始分块。</div>`;
    } else {
      listEl.innerHTML = _wfGroupModalDraft.map((g, idx) => {
        const active = g.id === _wfGroupModalActiveId ? " is-active" : "";
        return `<div class="wf-group-row${active}" data-sel-gid="${esc(g.id)}">`
          + `<div class="wf-group-row-title"><span class="wf-group-row-name">${esc(g.name)}</span><span class="wf-group-row-cnt">${g.workflows.length}</span></div>`
          + `<div class="wf-group-row-acts">`
          + `<button type="button" data-move-gid="${esc(g.id)}" data-dir="-1" title="上移"${idx === 0 ? " disabled" : ""}>↑</button>`
          + `<button type="button" data-move-gid="${esc(g.id)}" data-dir="1" title="下移"${idx === _wfGroupModalDraft.length - 1 ? " disabled" : ""}>↓</button>`
          + `<button type="button" class="is-danger" data-del-gid="${esc(g.id)}" title="删除此分组（不删文件）">✕</button>`
          + `</div></div>`;
      }).join("");
      listEl.querySelectorAll(".wf-group-row").forEach((row) => {
        row.addEventListener("click", (e) => {
          if (e.target && e.target.closest(".wf-group-row-acts")) return;
          _wfGroupModalActiveId = row.dataset.selGid || "";
          renderWorkflowGroupsModal();
        });
      });
      listEl.querySelectorAll("[data-move-gid]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const gid = btn.dataset.moveGid;
          const dir = Number(btn.dataset.dir || 0);
          const idx = _wfGroupModalDraft.findIndex((g) => g.id === gid);
          const nextIdx = idx + dir;
          if (idx < 0 || nextIdx < 0 || nextIdx >= _wfGroupModalDraft.length) return;
          const [moved] = _wfGroupModalDraft.splice(idx, 1);
          _wfGroupModalDraft.splice(nextIdx, 0, moved);
          renderWorkflowGroupsModal();
        });
      });
      listEl.querySelectorAll("[data-del-gid]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const gid = btn.dataset.delGid;
          _wfGroupModalDraft = _wfGroupModalDraft.filter((g) => g.id !== gid);
          if (_wfGroupModalActiveId === gid) {
            _wfGroupModalActiveId = _wfGroupModalDraft.length ? _wfGroupModalDraft[0].id : "";
          }
          renderWorkflowGroupsModal();
        });
      });
    }
    const active = _wfGroupModalDraft.find((g) => g.id === _wfGroupModalActiveId);
    if (!active) {
      edEl.innerHTML = `<div class="wf-groups-empty">请先在左侧新建或选择一个分组，再勾选归入该区域的技能。</div>`;
      return;
    }
    const ownerMap = new Map();
    for (const g of _wfGroupModalDraft) {
      for (const fn of g.workflows) ownerMap.set(fn, g);
    }
    const hiddenSet = new Set(agentHiddenWorkflows);
    const kw = String(_wfGroupModalFilter || "").trim().toLowerCase();
    const filtered = agentSkills.filter((s) => {
      if (!kw) return true;
      const label = skillTileLabel(s).toLowerCase();
      return label.includes(kw) || String(s.filename || "").toLowerCase().includes(kw);
    });
    const gridHtml = filtered.length
      ? filtered.map((s) => {
          const fn = s.filename;
          const label = skillTileLabel(s);
          const owner = ownerMap.get(fn);
          const checked = !!(owner && owner.id === active.id);
          const otherTag = (owner && owner.id !== active.id)
            ? `<span class="wf-pick-tag" title="当前在「${esc(owner.name)}」，勾选后将移入本组">${esc(owner.name)}</span>`
            : "";
          const hidTag = hiddenSet.has(fn) ? `<span class="wf-pick-tag is-hidden">已隐藏</span>` : "";
          return `<label class="wf-pick-item${checked ? " is-checked" : ""}" title="${esc(label)}">`
            + `<input type="checkbox" data-pick-wf="${esc(fn)}"${checked ? " checked" : ""}>`
            + `<span class="wf-pick-name">${esc(label)}</span>${otherTag}${hidTag}`
            + `</label>`;
        }).join("")
      : `<div class="wf-groups-empty" style="grid-column:1/-1">没有匹配「${esc(_wfGroupModalFilter)}」的工作流。</div>`;
    edEl.innerHTML = `<div class="wf-editor-head">`
      + `<input id="wf-editor-rename" class="wf-editor-rename" type="text" maxlength="40" value="${esc(active.name)}" placeholder="分组名称">`
      + `<input id="wf-editor-filter" class="wf-editor-filter" type="search" value="${esc(_wfGroupModalFilter)}" placeholder="筛选技能名称…">`
      + `</div>`
      + `<div class="wf-editor-meta">`
      + `<span>已选 <b>${active.workflows.length}</b> 项（一技能归一组；勾选已在其他组的技能会自动移入本组）</span>`
      + `<button type="button" class="wf-editor-clear" id="wf-editor-clear"${active.workflows.length ? "" : " disabled"}>清空本组</button>`
      + `</div>`
      + `<div class="wf-editor-grid">${gridHtml}</div>`;
    const renameInp = $("#wf-editor-rename");
    if (renameInp) {
      renameInp.addEventListener("input", () => {
        active.name = renameInp.value;
        const rowName = listEl.querySelector(`.wf-group-row[data-sel-gid="${CSS.escape(active.id)}"] .wf-group-row-name`);
        if (rowName) rowName.textContent = renameInp.value.trim() || "（未命名分组）";
      });
    }
    const filterInp = $("#wf-editor-filter");
    if (filterInp) {
      filterInp.addEventListener("input", () => {
        const pos = filterInp.selectionStart;
        _wfGroupModalFilter = filterInp.value;
        renderWorkflowGroupsModal();
        const nextInp = $("#wf-editor-filter");
        if (nextInp) { nextInp.focus(); try { nextInp.setSelectionRange(pos, pos); } catch (_) {} }
      });
    }
    const clearBtn = $("#wf-editor-clear");
    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        active.workflows = [];
        renderWorkflowGroupsModal();
      });
    }
    edEl.querySelectorAll('input[data-pick-wf]').forEach((cb) => {
      cb.addEventListener("change", () => {
        const fn = cb.dataset.pickWf;
        if (!fn) return;
        for (const g of _wfGroupModalDraft) {
          g.workflows = g.workflows.filter((x) => x !== fn);
        }
        if (cb.checked) active.workflows.push(fn);
        renderWorkflowGroupsModal();
      });
    });
  }
  function openWorkflowGroupsModal(focusGroupId = "") {
    if (agentActiveSpace !== "default") return;
    const m = $("#wf-groups-modal"); if (!m) return;
    _wfGroupModalDraft = cloneWorkflowGroups(agentWorkflowGroups);
    _wfGroupModalActiveId = focusGroupId || (_wfGroupModalDraft.length ? _wfGroupModalDraft[0].id : "");
    _wfGroupModalFilter = "";
    const addInp = $("#wf-group-new-name");
    if (addInp) addInp.value = "";
    renderWorkflowGroupsModal();
    m.hidden = false;
    if (addInp && !_wfGroupModalDraft.length) addInp.focus();
  }
  function closeWorkflowGroupsModal() {
    const m = $("#wf-groups-modal"); if (m) m.hidden = true;
  }
  async function loadAgentSkills() {
    const box = $("#ag-skills"); if (!box) return;
    const body = $("#ag-skills-body") || box;
    const reqSpace = agentActiveSpace;
    try {
      const d = await jget(`/agent/workflows?space=${encodeURIComponent(agentActiveSpace)}`);
      if (reqSpace !== agentActiveSpace) return;
      agentSkills = (d && d.workflows) || [];
      if (reqSpace === "default") {
        if (d && Array.isArray(d.hidden_workflows)) {
          agentHiddenWorkflows = Array.from(new Set(d.hidden_workflows.filter((x) => typeof x === "string" && x.trim())));
        }
        if (d && Array.isArray(d.workflow_groups)) {
          agentWorkflowGroups = normalizeWorkflowGroups(d.workflow_groups);
        }
      } else {
        agentSkillsHiddenOpen = false;
        closeWorkflowGroupsModal();
      }
      renderAgentSkills();
    } catch (e) {
      if (reqSpace !== agentActiveSpace) return;
      agentSkills = [];
      syncAgentExpandSection($("#ag-skills-toggle"), body, agentSkillsExpanded);
      const hiddenToggle = $("#ag-skills-hidden-toggle"); if (hiddenToggle) hiddenToggle.hidden = true;
      const hiddenWrap = $("#ag-skills-hidden-wrap"); if (hiddenWrap) hiddenWrap.hidden = true;
      box.innerHTML = `<div class="ag-outputs-empty">暂时无法读取工作流列表（本地服务可能尚未就绪），稍后点击 <b>${ic("refresh")} 刷新</b> 重试。</div>`;
    }
  }
  function renderAgentTasks() {
    const box = $("#ag-tasks"); if (!box) return;
    const toggle = $("#ag-tasks-toggle");
    const diagnostic = () => {
      if (!agentTasksUnrecognized.length) return "";
      const missing = agentTasksUnrecognized.filter((x) => x.reason === "missing_task_file").length;
      const failed = agentTasksUnrecognized.filter((x) => x.reason === "read_error").length;
      const names = agentTasksUnrecognized.map((x) => esc(x.name || "未命名目录")).join("、");
      const reasons = [missing ? `${missing} 个缺少「任务.md」` : "", failed ? `${failed} 个读取失败` : ""]
        .filter(Boolean).join("，");
      return `<div class="ag-task-diagnostic"><span>发现 ${agentTasksUnrecognized.length} 个未识别任务目录（${reasons}）：${names}</span>`
        + `<button class="ag-open-taskdir" type="button">打开定时任务文件夹</button></div>`;
    };
    const wireDiagnostic = () => {
      const b = box.querySelector(".ag-open-taskdir");
      if (b) b.addEventListener("click", () => openAgentFolder("tasks", b));
    };
    syncAgentExpandSection(toggle, box, agentTasksExpanded);
    if (!agentTasks.length) {
      box.innerHTML = agentTasksUnrecognized.length
        ? diagnostic()
        : `<div class="ag-tasks-empty">暂无定时任务。如需 AI 助手定期整理文献或动态，可直接对它说「<b>帮我建一个每周一早上的少年司法周报定时任务</b>」；`
          + `它会把任务定义写入 <code>资料库/定时任务/</code>，并在自身日程中排期。</div>`;
      wireDiagnostic();
      return;
    }
    box.innerHTML = agentTasks.map((t) => {
      const isManualOnly = t.manual_only === true;
      const isDraft = !isManualOnly && t.has_enabled === false;
      const isPaused = !isManualOnly && !isDraft && t.enabled === false;
      const off = (isPaused || isDraft) ? " off" : "";
      const b = [];
      if (t.freq && !(isManualOnly && /仅手动|手动/.test(String(t.freq)))) b.push(`<span class="ag-task-freq">${esc(t.freq)}</span>`);
      if (isManualOnly) b.push(`<span class="ag-task-freq is-manual" title="仅在你主动下达指令时运行，不自动排期">仅手动运行</span>`);
      else if (isDraft) b.push(`<span class="ag-task-freq is-draft">草稿·未确认启用</span>`);
      else if (isPaused) b.push(`<span class="ag-task-freq is-off">已暂停</span>`);
      const execStatus = String(t.exec_status || "").toLowerCase();
      const execNote = String(t.exec_note || "").trim();
      const execTip = [t.exec_status_raw, execNote].filter(Boolean).join("：");
      if (execStatus === "done") {
        b.push(`<span class="ag-task-freq is-done" title="${esc(execTip || "上次运行已完成")}">已完成</span>`);
      } else if (execStatus === "partial") {
        b.push(`<span class="ag-task-freq is-partial" title="${esc(execTip || "本次运行存在检索缺口")}">有检索缺口</span>`);
      } else if (execStatus === "failed") {
        b.push(`<span class="ag-task-freq is-failed" title="${esc(execTip || "上次运行执行失败")}">执行失败</span>`);
      }
      const lastRun = String(t.last_run || "").trim();
      const actualRun = String(t.actual_run_at || "").trim();
      if (lastRun) {
        const diffRun = !!(actualRun && actualRun !== lastRun);
        b.push(`<span class="ag-task-freq is-ran" title="${diffRun ? "上次完整完成该任务的时间" : "AI 上次执行该任务的时间"}">${diffRun ? "上次完成" : "上次执行"} ${esc(lastRun)}</span>`);
        if (diffRun) {
          b.push(`<span class="ag-task-freq is-actual" title="最近一次实际运行该任务的时间">最近运行 ${esc(actualRun)}</span>`);
        }
      } else if (actualRun) {
        b.push(`<span class="ag-task-freq is-actual" title="最近一次实际运行该任务的时间">最近运行 ${esc(actualRun)}</span>`);
      } else if (!isDraft && !isPaused && !isManualOnly) {
        b.push(`<span class="ag-task-freq is-pending" title="任务已启用，但尚无执行记录；请确认 AI 助手已在自身日程中排期">尚无执行记录</span>`);
      }
      const noteBlock = (execNote && (execStatus === "partial" || execStatus === "failed"))
        ? `<div class="ag-task-note is-${esc(execStatus)}">${esc(execStatus === "partial" ? "缺口说明：" : "失败原因：")}${esc(execNote)}</div>`
        : "";
      const spTag = (agentTasksAllSpaces && t.space_name)
        ? `<span class="ag-task-freq">${esc(t.space_name)}</span>` : "";
      return `<div class="ag-task-item${off}"><span class="ag-task-name">${esc(t.name || "未命名任务")}</span>`
        + spTag + b.join("")
        + `<span class="ag-task-desc">${esc(t.desc || "")}</span>${noteBlock}</div>`;
    }).join("") + diagnostic();
    wireDiagnostic();
  }
  // ⏰ 定时任务：读后端 /agent/tasks（支持单空间与跨空间汇总）。默认折叠成标题栏。
  async function loadAgentTasks() {
    const box = $("#ag-tasks"); if (!box) return;
    try {
      const qs = agentTasksAllSpaces
        ? "all_spaces=true"
        : `space=${encodeURIComponent(agentActiveSpace)}`;
      const d = await jget(`/agent/tasks?${qs}`);
      agentTasks = (d && d.tasks) || [];
      agentTasksUnrecognized = (d && d.unrecognized) || [];
      renderAgentTasks();
    } catch (e) {
      agentTasks = [];
      agentTasksUnrecognized = [];
      syncAgentExpandSection($("#ag-tasks-toggle"), box, agentTasksExpanded);
      // 端点尚未就绪（旧后端）或读失败：显示引导而非报错
      box.innerHTML = `<div class="ag-tasks-empty">暂无定时任务。对 AI 助手说「帮我建一个每周定时任务」即可，`
        + `任务定义会保存在 <code>资料库/定时任务/</code>。</div>`;
    }
  }
  async function loadAgentDoctor() {
    const panel = $("#ag-doctor-panel"), btn = $("#ag-doctor-btn");
    if (!panel || !btn) return;
    if (!panel.hidden) { panel.hidden = true; return; }
    btn.disabled = true;
    const oldHtml = btn.innerHTML;
    btn.textContent = "自检中…";
    try {
      const d = await jget("/agent/doctor");
      const badge = { ok: "正常", warn: "留意", error: "异常" };
      const rows = (d.checks || []).map((c) =>
        `<div class="ag-doc-row ${esc(c.status || "warn")}">`
        + `<span class="ag-doc-pill">${esc(badge[c.status] || "状态")}</span>`
        + `<span class="ag-doc-lbl">${esc(c.label || "")}</span>`
        + `<span class="ag-doc-det">${esc(c.detail || "")}</span>`
        + `</div>`).join("");
      panel.innerHTML = `<div class="ag-doc-head"><b>${ic("stethoscope")} 运行环境只读自检</b>`
        + `<span>检查时间 ${esc(d.checked_at || "")} · 不修改任何文件与配置</span>`
        + `<button class="ghost sm ag-doc-close" type="button">收起</button></div>`
        + `<div class="ag-doc-rows">${rows}</div>`;
      panel.querySelector(".ag-doc-close").addEventListener("click", () => { panel.hidden = true; });
      panel.hidden = false;
    } catch (e) {
      flashToast("环境自检失败：" + (e.message || e));
    } finally {
      btn.disabled = false;
      btn.innerHTML = oldHtml;
    }
  }
  (function wireAgentPage() {
    const su = $("#ag-scope-user"); if (su) su.addEventListener("change", renderAgentCmds);
    $$(".ag-t").forEach((t) => t.addEventListener("click", () => {
      $$(".ag-t").forEach((x) => x.classList.toggle("active", x === t));
      const k = t.dataset.agtab;
      $$(".ag-pane").forEach((p) => { p.hidden = p.dataset.agpane !== k; });
    }));
    $$(".ag-copy").forEach((b) => b.addEventListener("click", async () => {
      const el = $("#" + b.dataset.copy);
      const txt = (el && el.textContent) || "";
      // EN-F6：恢复文案改为快照按钮原始文字（首次点击时存 data-lbl）——新增「📋 复制路径」等
      // 不同文案的复制按钮不用再逐个写死；连点两次也不会把「已复制 ✓」误存成原文案
      if (!b.dataset.lblHtml) b.dataset.lblHtml = b.innerHTML;
      const revert = b.dataset.lblHtml;
      try { await navigator.clipboard.writeText(txt); b.textContent = "已复制"; }
      catch (_) {
        const ta = document.createElement("textarea");
        ta.value = txt; ta.style.position = "fixed"; ta.style.opacity = "0";
        document.body.appendChild(ta); ta.focus(); ta.select();
        try { document.execCommand("copy"); b.textContent = "已复制"; }
        catch (__) { b.textContent = "复制失败，请手动选中"; }
        document.body.removeChild(ta);
      }
      setTimeout(() => (b.innerHTML = revert), 1500);
    }));
    // 📂 打开文件夹（交付物/资料库/技能）——复用后端 /agent/open_folder
    $$(".ag-openbtn").forEach((b) => b.addEventListener("click", () => openAgentFolder(b.dataset.open, b)));
    const osk = $("#ag-open-skills");
    if (osk) osk.addEventListener("click", () => openAgentFolder("skills", null));
    const spNewBtn = $("#ag-space-new");
    if (spNewBtn) spNewBtn.addEventListener("click", openCreateSpaceModal);
    const spCancel = $("#space-create-cancel");
    if (spCancel) spCancel.addEventListener("click", closeCreateSpaceModal);
    const spSubmit = $("#space-create-submit");
    if (spSubmit) spSubmit.addEventListener("click", submitCreateSpace);
    const spModal = $("#space-create-modal");
    if (spModal) spModal.addEventListener("click", (e) => { if (e.target === spModal) closeCreateSpaceModal(); });
    const spAllTasks = $("#ag-spaces-alltasks");
    if (spAllTasks) spAllTasks.addEventListener("change", () => {
      agentTasksAllSpaces = !!spAllTasks.checked;
      loadAgentTasks();
    });
    const outputToggle = $("#ag-outputs-toggle");
    if (outputToggle) outputToggle.addEventListener("click", () => {
      if (!agentOutputs.length) return;
      agentOutputsExpanded = !agentOutputsExpanded;
      renderAgentOutputs();
    });
    const skillsToggle = $("#ag-skills-toggle");
    if (skillsToggle) skillsToggle.addEventListener("click", () => {
      agentSkillsExpanded = !agentSkillsExpanded;
      renderAgentSkills();
    });
    const skillsGroupsBtn = $("#ag-skills-groups-btn");
    if (skillsGroupsBtn) skillsGroupsBtn.addEventListener("click", () => openWorkflowGroupsModal(""));
    const wfgModal = $("#wf-groups-modal");
    const wfgAddInp = $("#wf-group-new-name");
    const wfgAddBtn = $("#wf-group-add-btn");
    const addDraftGroup = () => {
      if (!wfgAddInp) return;
      const name = wfgAddInp.value.trim();
      if (!name) {
        flashToast("请先输入分组名称");
        wfgAddInp.focus();
        return;
      }
      if (_wfGroupModalDraft.length >= 50) {
        flashToast("最多支持创建 50 个分组");
        return;
      }
      const gid = _wfGenGroupId();
      _wfGroupModalDraft.push({ id: gid, name: name.slice(0, 40), workflows: [], collapsed: false });
      _wfGroupModalActiveId = gid;
      wfgAddInp.value = "";
      renderWorkflowGroupsModal();
    };
    if (wfgAddBtn) wfgAddBtn.addEventListener("click", addDraftGroup);
    if (wfgAddInp) wfgAddInp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); addDraftGroup(); }
    });
    const wfgCancel = $("#wf-groups-cancel");
    if (wfgCancel) wfgCancel.addEventListener("click", closeWorkflowGroupsModal);
    const wfgSave = $("#wf-groups-save");
    if (wfgSave) wfgSave.addEventListener("click", async () => {
      const invalid = _wfGroupModalDraft.find((g) => !String(g.name || "").trim());
      if (invalid) {
        _wfGroupModalActiveId = invalid.id;
        renderWorkflowGroupsModal();
        flashToast("存在空名称的分组，请填写名称或删除该分组");
        const r = $("#wf-editor-rename"); if (r) r.focus();
        return;
      }
      wfgSave.disabled = true;
      try {
        const ok = await saveWorkflowGroups(_wfGroupModalDraft);
        if (ok) closeWorkflowGroupsModal();
      } finally {
        wfgSave.disabled = false;
      }
    });
    if (wfgModal) wfgModal.addEventListener("mousedown", (e) => { if (e.target === wfgModal) closeWorkflowGroupsModal(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && wfgModal && !wfgModal.hidden) closeWorkflowGroupsModal(); });
    const skillsHiddenToggle = $("#ag-skills-hidden-toggle");
    if (skillsHiddenToggle) skillsHiddenToggle.addEventListener("click", () => {
      if (agentActiveSpace !== "default") return;
      if (!agentSkillsExpanded) {
        agentSkillsExpanded = true;
        agentSkillsHiddenOpen = true;
      } else {
        agentSkillsHiddenOpen = !agentSkillsHiddenOpen;
      }
      renderAgentSkills();
    });
    const skillsRestoreAll = $("#ag-skills-restore-all");
    if (skillsRestoreAll) skillsRestoreAll.addEventListener("click", () => {
      if (agentActiveSpace !== "default") return;
      agentSkillsHiddenOpen = false;
      saveHiddenWorkflows([]);
    });
    const tasksToggle = $("#ag-tasks-toggle");
    if (tasksToggle) tasksToggle.addEventListener("click", () => {
      agentTasksExpanded = !agentTasksExpanded;
      renderAgentTasks();
    });
    const doctorBtn = $("#ag-doctor-btn");
    if (doctorBtn) doctorBtn.addEventListener("click", loadAgentDoctor);
    // 🔄 刷新：技能 / 定时任务 / 交付物首次加载后被 agentLoaded 门控锁住，切页不再重拉；
    //   这几个按钮直接重新扫盘，让「新建工作流 / 新建任务 / 新写交付物」不必重启应用即可看到。
    function wireRefresh(id, loader) {
      const b = $("#" + id); if (!b) return;
      b.addEventListener("click", async () => {
        if (b.disabled) return;
        if (!b.dataset.lblHtml) b.dataset.lblHtml = b.innerHTML;
        b.disabled = true; b.textContent = "刷新中…";
        try { await loader(); b.textContent = "已刷新"; }
        catch (_) { b.textContent = "刷新失败"; }
        setTimeout(() => { b.innerHTML = b.dataset.lblHtml; b.disabled = false; }, 1200);
      });
    }
    wireRefresh("ag-tasks-refresh", loadAgentTasks);
    wireRefresh("ag-skills-refresh", loadAgentSkills);
    wireRefresh("ag-outputs-refresh", loadAgentOutputs);
    wireRefresh("ag-upgrade-refresh", refreshUpgradeHealth);
    const upbox = $("#ag-upgrade");
    const upDismiss = $("#ag-upgrade-dismiss");
    if (upDismiss) upDismiss.addEventListener("click", () => {
      AG.upgradeDismissed = true;
      if (upbox) upbox.hidden = true;
    });
    if (upbox) upbox.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-uact]");
      if (b) handleUpgradeAction(b).catch((err) => uiNotice("处理失败：" + (err.message || err), { title:"升级处理失败" }));
    });
    const diffm = $("#upgrade-diff-modal"), diffc = $("#upgrade-diff-close");
    const closeDiff = () => { if (diffm) diffm.hidden = true; };
    if (diffc) diffc.addEventListener("click", closeDiff);
    if (diffm) diffm.addEventListener("mousedown", (e) => { if (e.target === diffm) closeDiff(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && diffm && !diffm.hidden) closeDiff(); });
    // 🧭 全屏教程浮层：开 / 关（Esc 也可关）
    const guide = $("#ag-guide"), gopen = $("#ag-guide-open"), gclose = $("#ag-guide-close");
    const showGuide = (v) => { if (guide) { guide.hidden = !v; if (v) guide.querySelector(".ag-guide-body").scrollTop = 0; } };
    if (gopen) gopen.addEventListener("click", () => showGuide(true));
    if (gclose) gclose.addEventListener("click", () => showGuide(false));
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && guide && !guide.hidden) showGuide(false); });
  })();

  // 已深索的卡：有效 / 异常 / 缺失。异常与缺失都由用户点后才生成。
  function sacBadge(p) {
    if (!p.deep) return "";
    if (p.summary_invalid) {
      return `<span class="tag sac none invalid" role="button" tabindex="0" title="摘要未通过质量检查：${esc(p.summary_error || "内容异常")}。点此修复并重嵌入这一篇">${ic("alert-triangle")} 摘要异常</span>`;
    }
    return p.has_summary
      ? `<span class="tag sac has" role="button" tabindex="0" title="点击查看这篇的检索摘要">${ic("summary")} 摘要有效</span>`
      : `<span class="tag sac none" role="button" tabindex="0" title="点击按设置中的自动生成来源补全检索摘要，并重新嵌入这篇文献；可在后台运行">${ic("summary")} 摘要缺失</span>`;
  }
  function deepBadge(p) {
    const failure = extractFailureBadge(p);
    if (extractBlocked(p)) return failure;
    if (p.deep) return `<span class="tag full">${ic("file-text")} ${esc(fulltextLabel(p))} · 已深索</span>` + failure + sacBadge(p);
    // F11：有 PDF 的未深索徽标可点击深索（hover 变「深索该篇」）
    if (hasFulltext(p)) {
      const pending = extractState(p) === "ocr_pending";
      return `<span class="tag abstract deep-one" data-key="${esc(p.key)}" role="button" tabindex="0" title="${pending ? "点击继续深索并在本地运行 OCR，不会上传或改写原 PDF" : "点击深索这篇文献，将在后台排队处理"}"><span class="lbl-idle">${pending ? `${ic("scan-text")} 待本地OCR` : `${ic("file")} ${esc(fulltextLabel(p))} · 未深索`}</span><span class="lbl-hover">${ic("zap")} ${pending ? "开始OCR" : "深索该篇"}</span></span>`;
    }
    return `<span class="tag nopdf" title="无受支持全文附件，只有题录（题名·作者·年份·期刊）">${ic("file-x")} 无全文 / 仅题录</span>`;  // T5：与「未深索」区分
  }
  // 文件夹模式：AI 抽的题录待人工核对
  function reviewBadge(p) {
    return p.needs_review ? `<span class="tag review" title="这条题录由 AI 从正文提取，可能存在误差；正式引用前建议核对题名、年份与期刊">${ic("edit")} 待核对</span>` : "";
  }
  function paperCard(p) {
    const div = document.createElement("div");
    div.className = "bcard";
    div.dataset.key = p.key;   // 供深索推进时按 key 定位、非破坏式刷新徽标（refreshBrowseDeepState）
    // F13：勾选与「可深索」解耦——所有卡片都可勾选（供加分类/导引文/多选拖拽），深索时再各自过滤
    const checked = BR.selected.has(p.key) ? "checked" : "";
    div.innerHTML =
      `<label class="bcard-cb"><input type="checkbox" ${checked} data-key="${esc(p.key)}"/></label>` +
      `<div class="bcard-body">` +
        `<div class="bcard-head">${tierBadge(p)}${statuteBadge(p)}${deepBadge(p)}${reviewBadge(p)}` +   // EN-F5：浏览卡带法条时效徽标
          // UX4：直接开原文 PDF（复用检索卡的 /open_pdf 通道）；无 PDF 禁用。标题点击仍保持「找相似」不动
          `<button class="bcard-open" title="${hasFulltext(p) ? `用系统阅读器打开这篇的 ${fulltextLabel(p)} 原文` : "无全文附件，无法打开原文"}"${hasFulltext(p) ? "" : " disabled"}>${ic("external-link")} 打开</button>` +
          `<button class="bcard-addcat" title="加入「手动分类」">${ic("plus")} 分类</button></div>` +   // D1：可见入口
        `<div class="bcard-title" title="点标题：查找相似文献">${esc(p.title || "(无标题)")}</div>` +
        metaRow(p) +
      `</div>`;
    const cb = div.querySelector("input[type=checkbox]");
    cb.addEventListener("change", () => {
      if (cb.checked) BR.selected.add(p.key); else BR.selected.delete(p.key);
      refreshSelUI();
    });
    // F11：卡上「未深索」徽标可点击单篇深索（stopPropagation 防冒泡到标题/右键）
    const bdb = div.querySelector(".deep-one");
    if (bdb) {
      const fire = (e) => { e.stopPropagation(); deepOneFromBadge(p.key, bdb); };
      bdb.addEventListener("click", fire);
      bdb.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fire(e); } });
    }
    // 检索摘要徽标：🧬摘要有效→点开只读查看；⚪摘要缺失→点→为这篇生成（第②步）
    const sacHas = div.querySelector(".tag.sac.has");
    if (sacHas) {
      const fire = (e) => { e.stopPropagation(); openSummaryView(p.key, p.title || ""); };
      sacHas.addEventListener("click", fire);
      sacHas.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fire(e); } });
    }
    const sacNone = div.querySelector(".tag.sac.none");
    if (sacNone) {
      const fire = (e) => { e.stopPropagation(); genSummaryOne(p.key, sacNone); };
      sacNone.addEventListener("click", fire);
      sacNone.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fire(e); } });
    }
    div.querySelector(".bcard-title").addEventListener("click", () => findSimilar(p.key, p.title || ""));
    // UX4：「📄 打开」——系统阅读器打开原文（stopPropagation 防触发标题/右键行为）
    const ob = div.querySelector(".bcard-open");
    if (ob && hasFulltext(p)) ob.addEventListener("click", (e) => { e.stopPropagation(); openPdfByKey(p.key, ob); });
    // D1：卡片上的「＋分类」按钮——右击的多选集优先，否则只这一篇
    const ac = div.querySelector(".bcard-addcat");
    if (ac) ac.addEventListener("click", (e) => {
      e.stopPropagation();
      const keys = (BR.selected.has(p.key) && BR.selected.size) ? [...BR.selected] : [p.key];
      const rect = ac.getBoundingClientRect();
      openAddToCatMenu(keys, rect.left, rect.bottom + 2);
    });
    // 右键「加入分类▸」：若右击的卡片在多选集里则操作整个多选集，否则只操作这一篇
    div.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      const keys = (BR.selected.has(p.key) && BR.selected.size) ? [...BR.selected] : [p.key];
      openAddToCatMenu(keys, e.clientX, e.clientY);
    });
    // 拖拽入分类（副本#21）：拖动这张卡（或整个多选集）到左树某分类上即加入
    div.draggable = true;
    div.addEventListener("dragstart", (e) => {
      const keys = (BR.selected.has(p.key) && BR.selected.size) ? [...BR.selected] : [p.key];
      e.dataTransfer.setData("application/x-kb-keys", JSON.stringify(keys));
      e.dataTransfer.effectAllowed = "copy";
      div.classList.add("dragging");
    });
    div.addEventListener("dragend", () => div.classList.remove("dragging"));
    return div;
  }

  function refreshSelUI() {
    const n = BR.selected.size;
    // 待本地 OCR 可以进入深索；只排除附件缺失、坏 PDF、OCR 已失败的终态。
    const deepN = BR.papers.filter((p) => BR.selected.has(p.key) && hasFulltext(p) && !p.deep && !extractBlocked(p)).length;
    $("#bl-sel-n").textContent = num(deepN);
    $("#bl-deep-sel").disabled = deepN === 0;
    const _a = $("#bl-addcat"); if (_a) _a.disabled = n === 0;
    // 全选框状态：所有卡片均可勾选，故以当前列表全部为分母
    const allSel = BR.papers.length > 0 && BR.papers.every((p) => BR.selected.has(p.key));
    const box = $("#bl-selall");
    box.checked = allSel;
    box.indeterminate = n > 0 && !allSel;
  }

  function renderBrowseFilterCounts(counts) {
    const sel = $("#bl-deep-filter"); if (!sel || !counts) return;
    Array.from(sel.options).forEach((opt) => {
      const base = opt.dataset.label || opt.textContent.replace(/（[\d,]+）$/, "");
      const key = opt.value || "all";
      opt.dataset.label = base;
      opt.textContent = counts[key] == null ? base : `${base}（${num(counts[key])}）`;
    });
  }
  function renderBrowseTypeCounts(counts) {
    const sel = $("#bl-type-filter"); if (!sel || !counts) return;
    Array.from(sel.options).forEach((opt) => {
      const base = opt.dataset.label || opt.textContent.replace(/（[\d,]+）$/, "");
      const key = opt.value || "all";
      opt.dataset.label = base;
      opt.textContent = counts[key] == null ? base : `${base}（${num(counts[key])}）`;
    });
  }
  function renderBrowseLabelCounts(counts) {
    const sel = $("#bl-label-filter"); if (!sel) return;
    const current = BR.objectiveLabel || "";
    const rows = Object.entries(counts || {}).sort((a, b) => Number(b[1] || 0) - Number(a[1] || 0) || a[0].localeCompare(b[0], "zh-CN"));
    sel.innerHTML = `<option value="">客观标签</option>` + rows.map(([label, count]) =>
      `<option value="${esc(label)}">${esc(label)}（${num(count)}）</option>`).join("");
    if (current && !rows.some(([label]) => label === current)) {
      const opt = document.createElement("option"); opt.value = current; opt.textContent = `${current}（0）`; sel.appendChild(opt);
    }
    sel.value = current;
  }

  function renderBrowseActiveFilters() {
    const box = $("#bl-active-filters"); if (!box) return;
    const chips = [];
    if (BR.objectiveLabel) chips.push(`<span>客观标签：<b>${esc(BR.objectiveLabel)}</b><button type="button" data-clear-filter="objective" aria-label="清除客观标签筛选">×</button></span>`);
    box.innerHTML = chips.join("");
    box.hidden = !chips.length;
  }

  async function loadPapers(options = {}) {
    const quiet = !!options.quiet;
    const myseq = ++BR.reqSeq;   // B5：请求序号守卫，防止快速切换时旧响应覆盖新选择
    $("#bl-name").textContent = BR.scope.name;
    if (quiet) {
      $("#bl-msg").textContent = "查找中…";
    } else {
      $("#bl-list").innerHTML = ""; $("#bl-msg").textContent = "加载中…";
      BR.selected.clear(); refreshSelUI();
    }
    renderBrowseActiveFilters();
    const om = $("#bl-more"); if (om) om.remove();   // W1：换范围/重载时清掉旧「加载更多」按钮
    try {
      const params = new URLSearchParams({ sort: BR.sort, limit: "300", offset: "0" });
      const s = BR.scope;
      if (s.type === "topic") params.set("topic", s.id);
      else if (s.type === "zotero") params.set("collection", s.id);
      else if (s.type === "kbcat") params.set("category", s.id);
      // 文献状态筛选（深索 / OCR / 检索摘要，与左侧范围叠加）
      if (BR.deepFilter) params.set("deep", BR.deepFilter);
      if (BR.sourceType) params.set("source_type", BR.sourceType);
      if (BR.objectiveLabel) params.set("objective_label", BR.objectiveLabel);
      if (BR.query) params.set("query", BR.query);
      const d = await jget("/papers?" + params.toString());
      if (myseq !== BR.reqSeq) return;   // B5：已有更新的请求发出，丢弃这次陈旧响应
      renderBrowseFilterCounts(d.filter_counts || {});
      renderBrowseTypeCounts(d.source_type_counts || d.type_counts || {});
      renderBrowseLabelCounts(d.objective_label_counts || {});
      // 自动查找期间保留旧列表，直到最新结果完整返回；此刻再一次性替换，避免每敲一个字闪空白。
      if (quiet) {
        $("#bl-list").innerHTML = "";
        BR.selected.clear();
      }
      BR.papers = d.papers || [];
      // W1：「（显示前 300）」这种死数字标签取消——分页由底部「加载更多」承担
      BR.total = d.total != null ? d.total : BR.papers.length;
      $("#bl-count").textContent = `· 共 ${num(BR.total)} 篇`;
      if (BR.papers.length) { $("#bl-msg").innerHTML = ""; }
      else if (s.type === "topic") { $("#bl-msg").textContent = "该主题暂无文献。"; }
      else if (s.type === "kbcat") {
        // empty-cat-hint-deadlock：给出可操作路径 + 跳转按钮，而非死胡同
        $("#bl-msg").innerHTML = `该分类暂无文献。可先回到「全部文献」，勾选后点击「＋ 加入分类」，或右键 / 拖拽文献卡到左侧分类。<a class="ag-link" id="bl-go-all">查看全部文献</a>`;
        const g = $("#bl-go-all"); if (g) g.addEventListener("click", () => selectCollection(null, "全部", null));
      } else if (BR.query || BR.deepFilter || BR.sourceType || BR.objectiveLabel) {
        const bits = [];
        if (BR.query) bits.push(`题录：${BR.query}`);
        if (BR.sourceType) bits.push($("#bl-type-filter").selectedOptions[0]?.dataset.label || "当前文献类型");
        if (BR.deepFilter) bits.push($("#bl-deep-filter").selectedOptions[0]?.dataset.label || "当前状态");
        if (BR.objectiveLabel) bits.push(`客观标签：${BR.objectiveLabel}`);
        $("#bl-msg").textContent = `没有符合「${bits.join(" · ")}」的文献。`;
      } else { $("#bl-msg").textContent = "该分类暂无文献。"; }
      const frag = document.createDocumentFragment();
      BR.papers.forEach((p) => frag.appendChild(paperCard(p)));
      $("#bl-list").appendChild(frag);
      refreshSelUI();
      renderLoadMore();   // W1：还有没显示的就给「加载更多」
    } catch (e) {
      if (myseq !== BR.reqSeq) return;
      $("#bl-msg").textContent = (quiet ? "查找失败（已保留原列表）：" : "加载失败：") + e.message;
    }
  }

  // 深索/提取状态推进期间，只更新已渲染卡片的状态徽标——不动勾选、滚动、分页。
  // 这个 staleness（用户 2026-07-15 反馈）。后端 /papers 是实时算的，这里只是让前端跟上。
  async function refreshBrowseDeepState() {
    if (!browseLoaded || $("#panel-browse").hidden || !BR.papers.length) return;
    if ($("#bl-list .bcard.dragging")) return;   // 有卡正在拖拽 → 本轮跳过（拖拽<1s，下轮进度变化会再刷）
    const myseq = BR.reqSeq;                       // 不自增：换范围/排序会 bump reqSeq，本次结果作废
    try {
      const params = new URLSearchParams({ sort: BR.sort, limit: String(BR.papers.length), offset: "0" });
      const s = BR.scope;
      if (s.type === "topic") params.set("topic", s.id);
      else if (s.type === "zotero") params.set("collection", s.id);
      else if (s.type === "kbcat") params.set("category", s.id);
      if (BR.deepFilter) params.set("deep", BR.deepFilter);
      if (BR.sourceType) params.set("source_type", BR.sourceType);
      if (BR.objectiveLabel) params.set("objective_label", BR.objectiveLabel);
      if (BR.query) params.set("query", BR.query);
      const d = await jget("/papers?" + params.toString());
      if (myseq !== BR.reqSeq) return;             // 期间用户切了范围/排序 → 丢弃
      const fresh = new Map((d.papers || []).map((x) => [x.key, x]));
      BR.papers.forEach((p) => {
        const f = fresh.get(p.key);
        if (!f) return;
        if (p.no_text === f.no_text && p.deep === f.deep && p.has_summary === f.has_summary
            && p.summary_invalid === f.summary_invalid && p.summary_error === f.summary_error
            && JSON.stringify(p.extract_status || {}) === JSON.stringify(f.extract_status || {})) return;
        p.no_text = f.no_text; p.deep = f.deep; p.has_summary = f.has_summary;
        p.summary_invalid = f.summary_invalid; p.summary_error = f.summary_error;
        p.extract_status = f.extract_status || {};
        const old = $(`#bl-list .bcard[data-key="${CSS.escape(p.key)}"]`);
        if (old) old.replaceWith(paperCard(p));    // 整卡重建：勾选态按 BR.selected 重算、事件重绑
      });
      refreshSelUI();                              // 深索候选随提取状态变化，需重算
    } catch (e) { /* 静默：后台刷新，不打扰用户 */ }
  }

  // ── W1：浏览页分页——「加载更多」追加下一页（不清勾选、不重置滚动位置）──
  function renderLoadMore() {
    const old = $("#bl-more"); if (old) old.remove();
    if (!(BR.papers.length < (BR.total || 0))) return;
    const btn = document.createElement("button");
    btn.id = "bl-more"; btn.className = "bl-more ghost2b";
    btn.textContent = `加载更多（已显示 ${num(BR.papers.length)} / 共 ${num(BR.total)} 篇）`;
    btn.addEventListener("click", () => loadMorePapers(btn));
    // 放在滚动列表内部末尾（.bl-list 是滚动容器），滚到底自然看到；loadPapers 清空列表时会一并清掉
    $("#bl-list").appendChild(btn);
  }
  async function loadMorePapers(btn) {
    const myseq = ++BR.reqSeq;   // 与 loadPapers 共用守卫：期间换了范围/排序就丢弃本次追加
    if (btn) { btn.disabled = true; btn.textContent = "加载中…"; }
    try {
      const params = new URLSearchParams({ sort: BR.sort, limit: "300", offset: String(BR.papers.length) });
      const s = BR.scope;
      if (s.type === "topic") params.set("topic", s.id);
      else if (s.type === "zotero") params.set("collection", s.id);
      else if (s.type === "kbcat") params.set("category", s.id);
      if (BR.deepFilter) params.set("deep", BR.deepFilter);
      if (BR.sourceType) params.set("source_type", BR.sourceType);
      if (BR.objectiveLabel) params.set("objective_label", BR.objectiveLabel);
      if (BR.query) params.set("query", BR.query);
      const d = await jget("/papers?" + params.toString());
      if (myseq !== BR.reqSeq) return;
      // W1：recommend/year 排序在两次请求间可能因深索完成/改档而重排——按 key 去重防重复卡片（漏条无法前端补救，可接受）
      const seen = new Set(BR.papers.map((p) => p.key));
      const more = (d.papers || []).filter((p) => !seen.has(p.key));
      if (d.total != null) BR.total = d.total;
      BR.papers = BR.papers.concat(more);
      const frag = document.createDocumentFragment();
      more.forEach((p) => frag.appendChild(paperCard(p)));
      $("#bl-list").appendChild(frag);
      $("#bl-count").textContent = `· 共 ${num(BR.total)} 篇`;
      refreshSelUI();
      renderLoadMore();
    } catch (e) {
      if (myseq !== BR.reqSeq) return;
      if (btn) { btn.disabled = false; btn.textContent = "加载失败，点此重试"; }
    }
  }

  // 触发对一批 key 的深索
  async function deepIndexKeys(keys, btn) {
    if (!keys.length) { $("#bl-msg").textContent = "没有可深索的文献（需要包含受支持的全文附件且尚未深索）。"; return; }
    if (btn) btn.disabled = true;
    try {
      // C7：手动深索走持久队列，撞锁自动排队；后端返回 {ok:true,queued:n}
      const r = await jpost("/index/deep", { scope: "keys:" + keys.join(",") });
      if (r && r.ok === false) { $("#bl-msg").textContent = "已有任务在运行，请稍后再试。"; return; }
      localStorage.removeItem("localkb.deepDismissed");
      const n = (r && r.queued != null) ? r.queued : keys.length;
      $("#bl-msg").textContent = `已开始后台深索 ${num(n)} 篇，进度见顶部。`;
      poll(); // 让顶栏进度条接管
    } catch (e) {
      $("#bl-msg").textContent = "启动深索失败：" + e.message;
    } finally {
      if (btn) btn.disabled = false;
      refreshSelUI();
    }
  }

  // F11/F12：点「未深索」徽标 → 单篇后台深索（走持久队列，撞锁/多篇自动排队接续，不卡住）
  async function deepOneFromBadge(key, badge) {
    if (!key || badge.classList.contains("deep-pending")) return;
    const idle = badge.querySelector(".lbl-idle"), hov = badge.querySelector(".lbl-hover");
    const oldIdle = idle ? idle.innerHTML : "", oldHov = hov ? hov.innerHTML : "";
    const setLbl = (html) => { if (idle) idle.innerHTML = html; if (hov) hov.innerHTML = html; };
    const reset = () => {
      badge.classList.remove("deep-pending"); badge.style.pointerEvents = "";
      if (idle) idle.innerHTML = oldIdle || `${ic("file")} 未深索`;
      if (hov) hov.innerHTML = oldHov || `${ic("zap")} 深索该篇`;
    };
    badge.classList.add("deep-pending"); badge.style.pointerEvents = "none"; setLbl(`${ic("clock")} 已入队`);
    try {
      const r = await jpost("/index/deep", { scope: "keys:" + key });
      if (r && r.ok === false) { flashToast("已有任务在运行，请稍后再试。"); reset(); return; }
      if (r && r.queued === 0) { flashToast("这篇文献已在深索队列中，或全文附件当前不可读，未新增任务。"); reset(); }
      else { localStorage.removeItem("localkb.deepDismissed"); flashToast("已开始后台深索这篇文献，进度见顶部。"); poll(); }
    } catch (e) { flashToast("启动深索失败：" + (e.message || e)); reset(); }
  }

  // 全选 / 取消（所有卡片均可勾选：深索按钮只对未深索有 PDF 的生效，加分类/引文对全部选中生效）
  $("#bl-selall").addEventListener("change", () => {
    const on = $("#bl-selall").checked;
    if (on) BR.papers.forEach((p) => BR.selected.add(p.key));
    else BR.papers.forEach((p) => BR.selected.delete(p.key));
    // 同步 DOM 上的勾选框
    $$("#bl-list input[type=checkbox]").forEach((cb) => { cb.checked = on; });
    refreshSelUI();
  });
  $("#bl-sort").addEventListener("change", () => { BR.sort = $("#bl-sort").value; loadPapers(); });
  $("#bl-deep-filter").addEventListener("change", () => { BR.deepFilter = $("#bl-deep-filter").value; loadPapers(); });
  $("#bl-type-filter").addEventListener("change", () => { BR.sourceType = $("#bl-type-filter").value; loadPapers(); });
  $("#bl-label-filter").addEventListener("change", () => { BR.objectiveLabel = $("#bl-label-filter").value; loadPapers(); });
  $("#bl-active-filters").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-clear-filter]");
    if (!b) return;
    if (b.dataset.clearFilter === "objective") BR.objectiveLabel = "";
    loadPapers();
  });
  $("#bl-deep-sel").addEventListener("click", () => {
    const keys = BR.papers.filter((p) => BR.selected.has(p.key) && hasFulltext(p) && !p.deep && !extractBlocked(p)).map((p) => p.key);
    deepIndexKeys(keys, $("#bl-deep-sel"));
  });
  // D1：工具栏「＋ 加入分类」——对当前勾选集打开加入分类菜单
  const _blAdd = $("#bl-addcat");
  if (_blAdd) _blAdd.addEventListener("click", (e) => {
    if (!BR.selected.size) return;
    e.stopPropagation();   // 否则冒泡到 document 的关闭浮层处理器会立刻关掉刚打开的菜单
    const rect = _blAdd.getBoundingClientRect();
    openAddToCatMenu([...BR.selected], rect.left, rect.bottom + 2);
  });
  // 「深索推荐 Top 10」按钮已移除（F19：年份排序时名不副实，且与选中深索重复）
  $("#bt-all").addEventListener("click", () => selectCollection(null, "全部", null));

  // ══════════════════════════════════════════
  //  设置
  // ══════════════════════════════════════════
  const SETTINGS_PANE_KEY = "localkb.settingsPane";
  function showSettingsPane(name, targetId) {
    const panes = $$(".settings-pane"), buttons = $$(".settings-nav-btn");
    if (!Array.from(panes).some((p) => p.dataset.settingsPane === name)) name = "search";
    panes.forEach((p) => (p.hidden = p.dataset.settingsPane !== name));
    buttons.forEach((b) => {
      const active = b.dataset.settingsPane === name;
      b.classList.toggle("active", active);
      b.setAttribute("aria-current", active ? "page" : "false");
    });
    try { localStorage.setItem(SETTINGS_PANE_KEY, name); } catch (_) {}
    const wrap = $(".settings-pane-wrap"); if (wrap) wrap.scrollTop = 0;
    if (targetId) requestAnimationFrame(() => {
      const target = $("#" + targetId);
      if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }
  function settingsPaneForTarget(targetId) {
    const target = targetId && $("#" + targetId);
    const pane = target && target.closest(".settings-pane");
    return pane ? pane.dataset.settingsPane : "";
  }
  $$(".settings-nav-btn").forEach((b) => b.addEventListener("click", () => showSettingsPane(b.dataset.settingsPane)));

  function openSettings(targetId, options) {
    if (typeof targetId !== "string") targetId = "";  // 允许直接作为 click 监听器使用
    const wasHidden = $("#settings-modal").hidden;
    $("#settings-modal").hidden = false;
    let pane = settingsPaneForTarget(targetId);
    if (!pane) { try { pane = localStorage.getItem(SETTINGS_PANE_KEY) || "search"; } catch (_) { pane = "search"; } }
    showSettingsPane(pane, targetId);
    applyAppearance();
    loadSac();    // 进入设置面板即拉取 SAC 当前状态并回填
    loadEngine(); // 同时回填检索引擎当前后端/是否已设 key
      loadDiscipline(); // 回填来源评价学科下拉
    loadAutoUpdate(); // 回填自动更新开关/间隔
    loadRetrievalMemory(); // 回填检索组件的空闲释放时间与当前状态
    loadOnlyPdf();    // 回填「只导入有全文附件」开关（旧函数名保留兼容）
    if (!(options && options.skipBackupLoad)) loadBackup(); // 顶栏备份入口自行按编辑状态决定是否刷新。
    checkUpdate(true); // 静默查一次新版（用缓存、失败不吭声），有新版才显示升级面板
    loadMirror();     // 回填国内镜像地址
    loadBrowserOptions(); // 回填专用浏览器启动主页与后台拉起开关
    if (wasHidden) browserRouterRulesDirty = false;
    loadBrowserRouterStatus(); // 回填小猪链接分流器状态
  }

  // ── 自动更新（按天 + 指定时刻 + 补跑；即改即存）──
  function _auDaysLabel(d) { return d === 1 ? "每天" : `每 ${d} 天`; }
  async function loadAutoUpdate() {
    const en = $("#au-enabled"); if (!en) return;
    const dd = $("#au-days"), tm = $("#au-time"), cu = $("#au-catchup");
    try {
      const s = await jget("/setup/auto_update");
      en.checked = !!s.enabled;
      if (dd) dd.value = String(Math.min(30, Math.max(1, s.interval_days || 1)));
      if (tm) tm.value = s.at_time || "07:00";
      if (cu) cu.checked = s.catch_up_on_launch !== false;
      // 删除同步：folder 模式给一个默认关的开关（防误删临时挪走的 PDF）；zotero 模式露出手动「清理已删除」按钮
      const note = $("#au-del-note"), pb = $("#au-purge"), dsRow = $("#au-delsync-row"), ds = $("#au-delsync");
      if (s.source === "folder") {
        if (dsRow) dsRow.hidden = false;
        if (ds) ds.checked = !!s.delete_sync;
        if (note) note.textContent = s.delete_sync
          ? "已开启删除同步：从文件夹移除的全文文件，下次更新时会同步清出索引。"
          : "未开启删除同步：从文件夹移除的全文文件仍保留在索引中（防误删）；如需同步清理请勾选上方选项。";
        if (pb) pb.hidden = true;
      } else {
        if (dsRow) dsRow.hidden = true;
        if (note) note.textContent = "删除同步：在 Zotero 中删除的文献不会自动移出索引，可在此手动清理。";
        if (pb) pb.hidden = false;
      }
    } catch (e) {}
  }
  async function saveAutoUpdate(confirmDeleteSync = false) {
    const en = $("#au-enabled"), dd = $("#au-days"), tm = $("#au-time"), cu = $("#au-catchup"), ds = $("#au-delsync"), msg = $("#au-msg");
    let days = parseInt(dd && dd.value, 10); if (!(days >= 1 && days <= 30)) days = 1;
    if (dd) dd.value = String(days);
    const at = (tm && /^\d{1,2}:\d{2}$/.test(tm.value)) ? tm.value : "07:00";
    try {
      await jpost("/setup/auto_update", { enabled: en.checked, interval_days: days, at_time: at, catch_up_on_launch: !!(cu && cu.checked), delete_sync: !!(ds && ds.checked), confirm_delete_sync: !!(confirmDeleteSync && ds && ds.checked) });
      if (msg) msg.textContent = en.checked
        ? `已开启：${_auDaysLabel(days)} ${at} 检查新增文献并自动增量更新${(cu && cu.checked) ? "；若错过时间，将在下次打开应用时补跑" : ""}。`
        : "已关闭：仅在点击顶栏「手动更新知识库」时更新。";
    } catch (e) { if (msg) msg.textContent = "保存失败：" + e.message; }
  }
  (function wireAutoUpdate() {
    const en = $("#au-enabled"), dd = $("#au-days"), tm = $("#au-time"), cu = $("#au-catchup"), ds = $("#au-delsync"), pb = $("#au-purge");
    if (en) en.addEventListener("change", saveAutoUpdate);
    if (dd) dd.addEventListener("change", saveAutoUpdate);
    if (tm) tm.addEventListener("change", saveAutoUpdate);
    if (cu) cu.addEventListener("change", saveAutoUpdate);
    if (ds) ds.addEventListener("change", async () => {
      if (ds.checked) {
        const ok = await uiConfirm(
          "开启后，来源里删除的文献会在知识库更新时一并从 PaperPiggy 索引中清除。原始文件和 Zotero 不受影响。",
          { title: "开启删除同步？", okText: "开启删除同步", danger: true }
        );
        if (!ok) { ds.checked = false; return; }
      }
      await saveAutoUpdate(!!ds.checked); loadAutoUpdate();
    });
    if (pb) pb.addEventListener("click", async () => {
      const note = $("#au-del-note"); const lbl = pb.innerHTML;
      pb.disabled = true; pb.innerHTML = `${ic("broom")} 检查中…`;
      try {
        const preview = await jpost("/setup/purge_deleted", { preview: true });
        const count = Number(preview.removed ?? preview.count ?? preview.would_remove ?? 0);
        if (!count) {
          if (note) note.textContent = preview.msg || "没有需要清理的已删除文献。";
          return;
        }
        const ok = await uiConfirm(
          `将从 PaperPiggy 索引中清理 ${num(count)} 篇已不在来源里的文献及其索引产物。原始文件和 Zotero 不受影响。`,
          { title: `确认清理 ${num(count)} 篇文献？`, okText: "确认清理", danger: true }
        );
        if (!ok) return;
        pb.innerHTML = `${ic("broom")} 清理中…`;
        const r = await jpost("/setup/purge_deleted", { confirm: true });
        if (note) note.textContent = (r && r.msg) || "已清理。";
      } catch (e) { if (note) note.textContent = "清理失败：" + (e.message || e); }
      finally { pb.disabled = false; pb.innerHTML = lbl; }
    });
  })();

  // ── 检索内存：首次检索加载，空闲 N 分钟后自动释放（0=始终保留）──
  function renderRetrievalMemory(s, saved = false) {
    const msg = $("#ret-mem-msg"); if (!msg || !s) return;
    const mins = Number(s.idle_unload_min || 0);
    let state = "";
    if (s.loading) state = "正在为当前检索加载组件…";
    else if (s.active > 0) state = `当前有 ${s.active} 个检索请求运行中，不会中途释放。`;
    else if (!s.loaded) state = "当前已释放，内存占用较低；下次检索时会自动重新加载。";
    else if (mins === 0) state = "当前已加载并将常驻内存，下次检索无需重新准备。";
    else {
      const remain = Math.max(0, Number(s.remaining_s || 0));
      const wait = remain >= 60 ? `约 ${Math.max(1, Math.ceil(remain / 60))} 分钟` : "不到 1 分钟";
      state = `当前已加载；若无新检索，${wait}后自动释放。`;
    }
    msg.className = "hint";
    msg.textContent = (saved ? "已保存。" : "") + state + " 释放内存不会删除文献或索引。";
  }
  async function loadRetrievalMemory() {
    const sel = $("#ret-idle-min"); if (!sel) return;
    try {
      const s = await jget("/setup/retrieval_memory");
      const val = String(Number(s.idle_unload_min || 0));
      if (![...sel.options].some(o => o.value === val)) sel.add(new Option(`${val} 分钟`, val));
      sel.value = val;
      renderRetrievalMemory(s);
    } catch (e) {
      const msg = $("#ret-mem-msg"); if (msg) msg.textContent = "读取内存设置失败：" + e.message;
    }
  }
  (function wireRetrievalMemory() {
    const sel = $("#ret-idle-min"); if (!sel) return;
    sel.addEventListener("change", async () => {
      const msg = $("#ret-mem-msg"); if (msg) msg.textContent = "保存中…";
      try {
        const s = await jpost("/setup/retrieval_memory", { idle_unload_min: Number(sel.value) });
        renderRetrievalMemory(s, true);
      } catch (e) { if (msg) msg.textContent = "保存失败：" + e.message; }
    });
  })();

  // 只导入有全文附件（Zotero 模式）：旧设置键保留，改后需点「手动更新知识库」重建题录索引
  async function loadOnlyPdf() {
    const cb = $("#set-onlypdf"); if (!cb) return;
    try { const d = await jget("/setup/detect"); cb.checked = !!d.import_only_pdf; } catch (e) {}
  }
  (function wireOnlyPdf() {
    const cb = $("#set-onlypdf"); if (!cb) return;
    cb.addEventListener("change", async () => {
      const msg = $("#onlypdf-msg");
      try {
        await jpost("/setup/import_only_pdf", { only_pdf: cb.checked });
        if (msg) msg.textContent = (cb.checked
          ? "已设为仅导入含全文附件的文献。"
          : "已允许导入不含全文附件的纯题录。") + "点击顶栏「手动更新知识库」重建题录索引后生效。";
      } catch (e) { if (msg) msg.textContent = "保存失败：" + e.message; }
    });
  })();
  // 重新查看引导：关设置、按当前状态重开首启向导
  (function wireRewizard() {
    const b = $("#set-rewizard"); if (!b) return;
    b.addEventListener("click", async () => {
      $("#settings-modal").hidden = true;
      try {
        const d = await jget("/setup/detect");
        WZ.detect = d;
        if (d.backend === "api" || d.backend === "local") WZ.backend = d.backend;
      } catch (e) {}
      $("#wizard").hidden = false;
      renderStep1();
    });
  })();

  function applyDisciplineMeta(s, id) {
    const meta = (s.disciplines || []).find((d) => d.id === id) || {};
    DISC.id = id || s.current || DISC.id;
    DISC.name = meta.name || s.current_name || DISC.name;
    DISC.notice = meta.notice || meta.description || s.notice || s.discipline_notice || "";
    absorbBandNames(meta); absorbBandNames(s);
    const note = $("#disc-note");
    if (note) note.textContent = DISC.notice || "普通页面只显示客观标签；四档评价用于排序、总览、手动改档和研究工作流。";
  }
  // ── 来源评价学科：整库锁定；娱乐学科的显示名和说明完全由后端元数据下发 ──
  async function loadDiscipline() {
    const sel = $("#disc-select"); if (!sel) return;
    try {
      const s = await jget("/setup/discipline");
      // 名称直接用后端 name（个人档已含「（开发者增强，欢迎试用）」）——不再前端追加，避免「（个人增强）（个人增强）」双重（F64）
      sel.innerHTML = (s.disciplines || []).map(d =>
        `<option value="${esc(d.id)}">${esc(d.name)}</option>`).join("");
      if (s.current) sel.value = s.current;
      applyDisciplineMeta(s, s.current || sel.value);
      $("#disc-msg").textContent = "";
    } catch (e) {
      $("#disc-msg").textContent = "加载失败：" + e.message;
    }
  }
  // 切学科后刷新库总览/浏览的分级口径。分级分布是后台预热的（首次冷算 20+s），
  // 故先立即刷一次（可能仍 pending），再轮询 grading_pending 就绪后自动补刷。
  function refreshAfterDiscipline() {
    if (dashLoaded) loadDashboard("silent");
    if (browseLoaded) loadPapers();
    let tries = 0;
    const iv = setInterval(async () => {
      tries++;
      try {
        const s = await jget("/stats");
        if (!s.grading_pending || tries > 20) {
          clearInterval(iv);
          if (dashLoaded) loadDashboard("silent");
          if (browseLoaded) loadPapers();
        }
      } catch (e) { clearInterval(iv); }
    }, 2000);
  }
  // 学科下拉即改即存（F65 去掉「保存学科」按钮）：onChange 直接 POST，下次检索生效
  const _dsel = $("#disc-select");
  if (_dsel) _dsel.addEventListener("change", async () => {
    const sel = $("#disc-select"), msg = $("#disc-msg");
    try {
      const picked = sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].text : sel.value;
      const r = await jpost("/setup/discipline", { discipline: sel.value });
      await loadDiscipline();
      msg.textContent = "已切换：" + (DISC.name || picked || r.current) + "（检索即时生效；四档分布后台重算后自动刷新）";
      refreshAfterDiscipline();
    } catch (e) { msg.textContent = "保存失败：" + e.message; }
  });
  $("#btn-settings").addEventListener("click", openSettings);
  $("#set-close").addEventListener("click", () => $("#settings-modal").hidden = true);

  // W2：设置 / wiki 详情 / 入库进度三个弹窗补 Esc 与点遮罩关闭（参照 uiConfirm 的 onBackdrop/onKey 写法）。
  // 只是收起视图，后台任务（入库/构建）不中断；确认框开着时让 uiConfirm 自己吃掉 Esc，不连带关底下的弹窗。
  // EN-F3：时间线弹层 #wk-tl-modal 一并纳入（它可能叠在 wiki 详情之上，Esc 列表里放最前、先关最上层）
  ["#settings-modal", "#wiki-modal", "#ingest-modal", "#wk-tl-modal"].forEach((sel) => {
    const m = $(sel);
    if (m) m.addEventListener("mousedown", (e) => {
      if (e.target !== m) return;
      if (sel === "#wiki-modal") { requestCloseWikiModal(); return; }
      m.hidden = true;
    });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    // uiConfirm 在捕获阶段已 preventDefault 并自行关闭——此时确认框 hidden 已翻真，
    // 必须靠 defaultPrevented 识别「这次 Esc 已被确认框消费」，否则会连带关掉底下的弹窗
    if (e.defaultPrevented) return;
    const cm = $("#confirm-modal"); if (cm && !cm.hidden) return;
    for (const sel of ["#wk-tl-modal", "#ingest-modal", "#wiki-modal", "#settings-modal"]) {   // EN-F3：时间线在最上层先关
      const m = $(sel);
      if (m && !m.hidden) {
        if (sel === "#wiki-modal") { requestCloseWikiModal(); return; }
        m.hidden = true;
        return;
      }   // 一次只关最上层一个
    }
  });

  // ── F8：外观（6 套配色 / 明暗模式 / 字号）——存 localStorage，冷启动即应用。跟随系统时解析成具体 light/dark 写到 data-theme ──
  function getThemes() {
    return (typeof window !== "undefined" && Array.isArray(window.PP_THEMES) && window.PP_THEMES.length)
      ? window.PP_THEMES
      : [];
  }
  function resolvePalette(raw) {
    const fallback = (typeof window !== "undefined" && window.PP_DEFAULT_PALETTE) || "terracotta";
    const themes = getThemes();
    if (!themes.length) return raw || fallback;
    return themes.some((t) => t.id === raw) ? raw : fallback;
  }
  function renderPaletteGrid(activePalette, resolvedTheme) {
    const grid = $("#ui-palette-grid");
    if (!grid) return;
    const themes = getThemes();
    if (!themes.length) return;
    const mode = resolvedTheme === "dark" ? "dark" : "light";
    grid.setAttribute("role", "radiogroup");
    const cards = grid.querySelectorAll(".palette-card[data-palette-pick]");
    if (cards.length !== themes.length) {
      grid.innerHTML = themes.map((t) => {
        const active = t.id === activePalette;
        const tones = (t[mode] && t[mode].length >= 3) ? t[mode] : (t.light || []);
        const badge = t.badge ? `<span class="pal-badge">${esc(t.badge)}</span>` : "";
        return `<button type="button" class="palette-card${active ? " is-active active" : ""}" role="radio" aria-checked="${active ? "true" : "false"}" data-palette-pick="${esc(t.id)}">` +
          `<span class="pal-preview" aria-hidden="true">` +
            `<span class="pal-sw" style="background:${esc(tones[0] || "")}"></span>` +
            `<span class="pal-sw" style="background:${esc(tones[1] || "")}"></span>` +
            `<span class="pal-sw" style="background:${esc(tones[2] || "")}"></span>` +
          `</span>` +
          `<span class="pal-check" aria-hidden="true">${ic("check", "ui-ic-xs")}</span>` +
          `<span class="pal-head"><span class="pal-name">${esc(t.name)}</span>${badge}</span>` +
          `<span class="pal-desc">${esc(t.desc || "")}</span>` +
        `</button>`;
      }).join("");
      return;
    }
    const byId = new Map(themes.map((t) => [t.id, t]));
    cards.forEach((card) => {
      const t = byId.get(card.dataset.palettePick);
      if (!t) return;
      const active = t.id === activePalette;
      const tones = (t[mode] && t[mode].length >= 3) ? t[mode] : (t.light || []);
      card.classList.toggle("is-active", active);
      card.classList.toggle("active", active);
      card.setAttribute("aria-checked", active ? "true" : "false");
      const swatches = card.querySelectorAll(".pal-preview .pal-sw");
      for (let i = 0; i < 3; i++) {
        if (swatches[i] && tones[i]) swatches[i].style.background = tones[i];
      }
    });
  }
  function refreshThemeDependentVisuals() {
    if (GV && GV.on && $("#wk-graph") && !$("#wk-graph").hidden) {
      if (typeof GV.repaint === "function") GV.repaint();
      else drawGraph();
    }
  }
  function applyAppearance() {
    const raw = safeParse(localStorage.getItem("localkb.ui"), {});
    const a = raw && typeof raw === "object" ? raw : {};
    const pref = (a.theme === "light" || a.theme === "dark" || a.theme === "system") ? a.theme : "system";
    const fs = (a.fontsize === "small" || a.fontsize === "normal" || a.fontsize === "large" || a.fontsize === "xlarge") ? a.fontsize : "normal";
    const palette = resolvePalette(a.palette);
    const sysDark = !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
    const theme = pref === "system" ? (sysDark ? "dark" : "light") : pref;
    const root = document.documentElement;
    root.setAttribute("data-palette", palette);
    root.setAttribute("data-theme", theme);
    root.setAttribute("data-fontsize", fs);
    const ts = $("#ui-theme"); if (ts) ts.value = pref;   // 下拉显示用户选择（system/light/dark），非解析值
    const fsel = $("#ui-fontsize"); if (fsel) fsel.value = fs;
    $$(".theme-mode-seg [data-theme-pref]").forEach((btn) => {
      const on = btn.dataset.themePref === pref;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
    });
    renderPaletteGrid(palette, theme);
    const quick = $("#theme-quick-toggle");
    if (quick) {
      quick.dataset.theme = theme;
      const next = theme === "dark" ? "明亮" : "夜间";
      quick.setAttribute("aria-label", `切换到${next}模式`);
      quick.title = `切换到${next}模式`;
    }
    syncDesktopWindowTheme(theme);
  }
  function saveAppearance() {
    const a = safeParse(localStorage.getItem("localkb.ui"), {});
    const ts = $("#ui-theme"), fsel = $("#ui-fontsize");
    if (ts) a.theme = ts.value;
    if (fsel) a.fontsize = fsel.value;
    a.palette = resolvePalette(a.palette);
    localStorage.setItem("localkb.ui", JSON.stringify(a));
    applyAppearance();
    refreshThemeDependentVisuals();
  }
  function selectPalette(id) {
    const a = safeParse(localStorage.getItem("localkb.ui"), {});
    a.palette = resolvePalette(id);
    localStorage.setItem("localkb.ui", JSON.stringify(a));
    applyAppearance();
    refreshThemeDependentVisuals();
  }
  function selectThemePref(pref) {
    if (pref !== "system" && pref !== "light" && pref !== "dark") return;
    const a = safeParse(localStorage.getItem("localkb.ui"), {});
    a.theme = pref;
    a.palette = resolvePalette(a.palette);
    localStorage.setItem("localkb.ui", JSON.stringify(a));
    applyAppearance();
    refreshThemeDependentVisuals();
  }
  { const ts = $("#ui-theme"); if (ts) ts.addEventListener("change", saveAppearance);
    const fsel = $("#ui-fontsize"); if (fsel) fsel.addEventListener("change", saveAppearance);
    const pgrid = $("#ui-palette-grid");
    if (pgrid) {
      pgrid.addEventListener("click", (e) => {
        const card = e.target.closest && e.target.closest("[data-palette-pick]");
        if (card) selectPalette(card.dataset.palettePick);
      });
    }
    $$(".theme-mode-seg [data-theme-pref]").forEach((btn) => {
      btn.addEventListener("click", () => selectThemePref(btn.dataset.themePref));
    });
    const quick = $("#theme-quick-toggle"); if (quick) quick.addEventListener("click", () => {
      const a = safeParse(localStorage.getItem("localkb.ui"), {});
      a.theme = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      a.palette = resolvePalette(a.palette);
      localStorage.setItem("localkb.ui", JSON.stringify(a));
      applyAppearance();
      refreshThemeDependentVisuals();
    });
    // 跟随系统时，系统主题变化即时重解析
    if (window.matchMedia) { try { window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
      const a = safeParse(localStorage.getItem("localkb.ui"), {});
      if ((a.theme || "system") === "system") { applyAppearance(); refreshThemeDependentVisuals(); }
    }); } catch (e) {} } }
  applyAppearance();

  // ── 两类独立备份任务：配置、持久状态与恢复 ──────────────────
  const _bkSize = (b) => b >= 1e9 ? (b / 1e9).toFixed(2) + " GB"
                       : b >= 1e6 ? (b / 1e6).toFixed(1) + " MB"
                       : Math.max(1, Math.round((b || 0) / 1e3)) + " KB";
  const BK2 = { kind: "paperpiggy", config: null, jobs: {}, states: {}, dirty: false,
    loading: false, polling: false, installing: false, legacyBusy: false, saving: false, waitingExit: false, epoch: 0, restore: null };
  const bk2Name = (kind) => kind === "zotero" ? "Zotero 完整备份" : "小猪备份";
  const bk2Error = (e) => (e && (e.message || e.detail || e.error || e.msg)) || String(e || "操作未完成");
  const bk2Message = (value) => { const el = $("#bk2-msg"); if (el) el.textContent = value || ""; };
  const bk2Current = () => BK2.jobs[BK2.kind] || {};
  const bk2Warnings = value => Array.isArray(value) ? value.map(String).join("；") : value ? String(value) : "";
  const bk2When = value => typeof value === "number" ? new Date(value * (value < 1e12 ? 1000 : 1)).toLocaleString("zh-CN")
    : String(value || "").replace(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$/, "$1 $2");
  function bk2CoverageSummary(value) {
    const m = value && (value.manifest || value), metadata = m && m.metadata;
    const coverage = value && value.source_coverage || metadata && metadata.source_coverage;
    if (!coverage || coverage.schema !== 1 || coverage.kind !== "zotero"
      || !Number.isInteger(coverage.existing) || coverage.existing < 0
      || !Number.isInteger(coverage.missing) || coverage.missing < 0) return "";
    return "按来源原样备份；现存附件 " + num(coverage.existing) + "，原未在来源中 " + num(coverage.missing)
      + (Number.isInteger(coverage.linked) && coverage.linked > 0 ? "，目录外链接 " + num(coverage.linked) + "（未额外纳入）" : "")
      + "。恢复不会补出原本不存在的文件。";
  }
  function bk2Ready() {
    const s = (BK2.config && BK2.config.service) || {};
    if (s.multipart_update_required) return false;
    if (typeof s.can_run === "boolean") return s.can_run;
    return !!s.installed && s.ready !== false && !s.pending && !s.installing && !s.needs_update && !s.error;
  }
  function bk2UpdatePending(service) {
    const s = service || {}, update = s.auto_update || {};
    return !!(s.pending || s.installing || update.pending || ["pending", "deferred", "updating"].includes(update.state));
  }
  function bk2MultipartUpdateMessage(service) {
    const s = service || {}, update = s.auto_update || {};
    return update.error || update.state === "failed"
      ? "后台分包支持更新未完成：" + (update.error || "更新失败。") + " 请点击“重试后台更新”，无需管理员确认。"
      : s.multipart_update_message || "后台正在自动更新分包支持，完成后再开始备份，无需管理员确认。";
  }
  function bk2Native() {
    const api = window.pywebview && window.pywebview.api;
    $$(".bk2-pick").forEach(b => b.hidden = !(api && api.pick_folder));
  }
  function bk2Dirty() {
    BK2.dirty = true;
    const el = $("#bk2-dirty"); if (el) el.textContent = "有未保存的修改";
  }
  function bk2Roots(info) {
    const m = info.manifest || info, roots = m.roots || info.roots || [];
    if (Array.isArray(roots)) return roots.map((r, i) => typeof r === "string" ? { id: r, source: "" } : Object.assign({ id: String(i) }, r));
    return Object.entries(roots).map(([id, r]) => typeof r === "string" ? { id, source: r } : Object.assign({ id }, r));
  }
  function bk2RootName(id) {
    return ({ zotero_data: "Zotero 数据目录", zotero_profile: "Zotero 用户配置",
      zotero_registry: "Zotero 配置关联", browser: "专用浏览器资料",
      paperpiggy_data: "小猪数据", paperpiggy_home: "小猪工作区",
      data: "小猪数据", home: "小猪工作区" })[id] || id;
  }
  function bk2ServiceView() {
    const s = (BK2.config && BK2.config.service) || {}, ready = bk2Ready();
    const automatic = !!s.auto_update_supported, update = s.auto_update || {};
    const pending = bk2UpdatePending(s), updateError = update.error || (update.state === "failed" ? s.error || "更新未完成。" : "");
    const migration = !!s.migration_required || !!(s.installed && s.needs_update && !automatic);
    let title, detail;
    if (automatic) {
      title = pending ? (ready ? "后台可用，组件正在自动更新" : "后台组件正在自动更新")
        : updateError ? (ready ? "后台可用，组件更新未完成" : "后台组件更新未完成")
        : ready ? "后台备份已就绪" : "后台备份需要处理";
      detail = pending ? (update.state === "deferred" ? "正在等待当前任务完成，再更新后台组件。" : "正在通过受保护通道处理官方组件更新。")
        + (ready ? "现有后台仍可备份，已保存的计划保持运行；无需再次管理员确认。" : "更新完成前请稍候，无需管理员确认。")
        : updateError ? "组件更新错误：" + updateError + (ready ? " 现有后台仍可备份，计划和已有成功备份保留；可普通权限重试。" : " 可普通权限重试，已有备份保留。")
        : s.error || "运行中备份使用同批卷快照，小猪未打开也能执行并在登录后补跑。官方后台组件自动更新，无需重复管理员确认。";
    } else {
      title = BK2.installing || pending ? "等待一次性配置完成" : migration ? "后台组件需要一次性迁移" : s.error ? "后台备份需要处理" : ready ? "后台备份已就绪" : "尚未配置后台备份";
      detail = s.error || (migration ? "请手动完成一次性迁移（管理员确认）。原任务、来源和备份继续保留；完成后官方后台更新无需重复授权。"
        : ready ? "当前后台可用。后续需要时完成一次性迁移，再由受保护通道自动更新。"
        : "首次配置需要你手动确认一次 Windows 管理员授权；后台检查不会自动弹出 UAC，普通应用不整体提权。");
    }
    if (automatic && s.multipart_update_required) {
      title = updateError ? "后台分包支持更新未完成" : "等待后台分包支持更新";
      detail = bk2MultipartUpdateMessage(s) + (update.state === "deferred" ? " 正在等待已有任务完成。" : "");
    }
    $("#bk2-service-title").textContent = title;
    $("#bk2-service-detail").textContent = detail;
    const button = $("#bk2-install");
    button.disabled = BK2.installing || pending;
    button.textContent = button.disabled ? (automatic ? "正在更新…" : "正在配置…")
      : automatic ? (updateError ? "重试后台更新" : "检查后台更新")
      : migration ? "完成一次性迁移（管理员确认）" : ready ? "检查后台备份配置" : "首次配置后台备份（管理员确认）";
    if (s.multipart_update_required) $("#bk2-create").disabled = true;
    $("#bk2-create").title = s.multipart_update_required ? bk2MultipartUpdateMessage(s) : "";
  }
  function bk2RenderForm() {
    const j = bk2Current(), discovered = (BK2.config && BK2.config.discovered) || {};
    const z = discovered.zotero || {}, browser = discovered.browser || {};
    const notice = $("#bk2-machine-notice");
    notice.textContent = (BK2.config && BK2.config.notice) || "";
    notice.hidden = !notice.textContent;
    $$("#sec-backup [data-bk-kind]").forEach(b => {
      b.setAttribute("aria-selected", String(b.dataset.bkKind === BK2.kind));
      b.tabIndex = b.dataset.bkKind === BK2.kind ? 0 : -1;
    });
    $("#bk2-editor").setAttribute("aria-labelledby", "bk2-tab-" + BK2.kind);
    $("#bk2-zotero-sources").hidden = BK2.kind !== "zotero";
    $("#bk2-paperpiggy-options").hidden = BK2.kind !== "paperpiggy";
    $("#bk2-scope").textContent = BK2.kind === "zotero"
      ? "按所选目录现状保存全部现有数据、用户配置、插件与关联。原本缺失的附件记入摘要但不阻止备份，恢复不补出不存在的文件；运行期间也能备份，不会强制退出 Zotero。"
      : "保存知识库、综述、Agent 资料和成果；可包含索引、API 密钥及已关联专用浏览器资料。不会顺带收集其他日常浏览器。";
    $("#bk2-browser-source").textContent = browser.user_data_dir
      ? "专用浏览器来源：" + browser.user_data_dir
      : "尚未取得专用浏览器关联；需要包含浏览器资料时，请先用顶栏按钮建立关联。";
    for (const kind of ["paperpiggy", "zotero"]) {
      const job = BK2.jobs[kind] || {};
      $("#bk2-summary-" + kind).textContent = (job.enabled ? "自动备份开启" : "自动备份关闭")
        + (job.destination ? " · 已选位置" : " · 尚未选择位置");
    }
    bk2ServiceView(); bk2Native(); bk2HeaderIssueView();
    if (BK2.dirty) return;
    const source = j.sources || {};
    $("#bk2-destination").value = j.destination || "";
    $("#bk2-data-dir").value = source.data_dir || source.zotero_data_dir || z.data_dir || "";
    $("#bk2-profile-dir").value = source.profile_dir || source.zotero_profile_dir || z.profile_dir || "";
    $("#bk2-days").value = j.every_days || 7;
    $("#bk2-time").value = j.at_time || "07:00";
    $("#bk2-keep").value = j.keep || (BK2.kind === "zotero" ? 2 : 3);
    $("#bk2-enabled").checked = !!j.enabled;
    $("#bk2-catch-up").checked = j.catch_up !== false;
    $("#bk2-with-index").checked = !!j.include_index;
    $("#bk2-with-key").checked = !!j.include_key;
    $("#bk2-with-browser").checked = j.include_browser !== false;
    $("#bk2-dirty").textContent = "";
  }
  function bk2StatusView(raw, kind) {
    const s = (raw && (raw.status || raw)) || {};
    BK2.states[kind] = s;
    if (kind !== BK2.kind) return;
    const job = bk2Current(), running = !!(s.running || s.pending || s.queued);
    const warning = !s.warning_dismissed && s.result && (s.result.warning || s.result.cleanup_warning || bk2Warnings(s.result.cleanup_errors) || bk2Warnings(s.result.warnings));
    const box = $("#bk-runtime"), title = $("#bk-runtime-title"), detail = $("#bk-runtime-detail");
    box.className = "bk-runtime" + (running ? " running" : s.error || warning ? " warn" : s.result ? " ok" : "");
    const stages = { queued: "等待后台执行", snapshot: "正在创建一致快照", copying: "正在读取快照",
      writing: "正在打包", validating: "正在校验", verifying: "正在校验", pruning: "正在整理本任务旧版本",
      restoring: "正在恢复", success: "上次备份成功", failed: "上次备份未完成" };
    title.textContent = running ? stages[s.stage] || s.message || (typeof s.stage === "string" && /[^\x00-\x7f]/.test(s.stage) ? s.stage : "后台备份处理中")
      : s.state === "cancelled" ? "上次备份已停止" : s.error ? "上次任务未完成" : warning ? (s.operation === "restore" ? "恢复完成，请查看注意事项" : "备份成功，有需处理事项")
      : s.result && s.result.cancelled ? "上次备份已停止" : job.enabled ? "自动备份已开启" : "自动备份已关闭";
    const progress = s.total ? " · " + num(s.done || 0) + "/" + num(s.total) + " 个文件" : "";
    const last = s.last_success || job.last_success || job.last_at || "";
    detail.textContent = bk2CleanText(s.error || warning)
      || (running ? (s.pending || s.queued ? "任务已登记，等待后台执行。" : "正在处理" + progress)
      : (s.next_at || job.next_at ? "下次：" + bk2When(s.next_at || job.next_at) + " · " : "")
        + (last ? "上次成功：" + bk2When(last) : "还没有成功备份。"));
    const coverage = bk2CoverageSummary(s);
    if (coverage && !running && !s.error && s.operation === "backup"
      && (s.state === "success" || s.state === "success_with_warning")) detail.textContent += "\n" + coverage;
    $("#bk2-create").disabled = running || BK2.legacyBusy || (BK2.installing && !bk2Ready()) || BK2.saving || BK2.waitingExit
      || !!(BK2.config && BK2.config.service && BK2.config.service.multipart_update_required);
    $("#bk2-save").disabled = running || BK2.saving || BK2.waitingExit;
    const retireBtn = $("#bk2-retire-stale"); if (retireBtn) retireBtn.disabled = running || BK2.saving || BK2.waitingExit;
    $("#bk2-cancel").hidden = !running || s.cancellable === false || s.operation === "restore";
    $("#bk2-cancel").disabled = !!s.cancel_requested;
    const history = bk2HistoryRows(s.history || s.attempts || job.history || []);
    $("#bk2-history").innerHTML = history.length ? history.map(h => {
      const when = h.finished_at || h.created_at || h.created || h.at || h.started_at || "";
      const label = ({ success: "成功", success_with_warning: "成功，有需处理事项", failed: "失败", cancelled: "已停止", running: "进行中",
        queued: "等待执行", started: "已开始", interrupted: "意外中断", cleanup_failed: "备份成功，清理失败" })[h.status || h.state] || h.message || h.reason || "任务记录";
      return "<div class=\"bk2-history-item\"><b>" + esc(bk2When(when)) + " · " + esc(label)
        + "</b><span>" + esc(bk2HistoryDetail(h)) + "</span></div>";
    }).join("") : "暂无任务记录。";
  }
  // 任务记录只讲「上次成功以来」的事：成功之前的失败已被后来的成功盖过，不再展示；
  // 「已开始」只是过程标记（进度在上方状态框），同一次失败被登记两遍的也合并。原始记录不删。
  const BK2_OK = new Set(["success", "success_with_warning", "cleanup_failed"]);
  function bk2HistoryRows(history) {
    const rows = [];
    for (const h of [...(Array.isArray(history) ? history : [])].reverse()) {
      const state = h && (h.status || h.state);
      if (!h || state === "started") continue;
      const prev = rows[rows.length - 1];
      if (prev && (prev.status || prev.state) === state && (prev.error || "") === (h.error || "")
        && (prev.at || prev.finished_at || "") === (h.at || h.finished_at || "")) continue;
      rows.push(h);
      if (BK2_OK.has(state) || rows.length >= 20) break;
    }
    return rows;
  }
  // Python 把 OSError 路径以 repr 形式拼进错误（'\\\\?\\D:\\…'）；只在引号内还原成人能读的路径。
  const bk2CleanText = (value) => String(value || "").replace(/'([^'\n]*\\\\[^'\n]*)'/g, (_, p) => "'"
    + p.replace(/\\\\/g, "\\").replace(/^\\\\\?\\UNC\\/, "\\\\").replace(/^\\\\\?\\/, "") + "'");
  function bk2HistoryDetail(h) {
    const r = h.result || {};
    const issue = h.error || h.reason || h.warning || bk2Warnings(h.warnings)
      || r.cleanup_warning || bk2Warnings(r.cleanup_errors) || bk2Warnings(r.warnings);
    if (issue) return bk2CleanText(issue);
    const size = r.total_size || r.size;
    if (BK2_OK.has(h.status || h.state) && (size || r.part_count)) {
      return (r.part_count > 1 ? r.part_count + " 个 ZIP，" : "") + (size ? "共 " + _bkSize(size) : "")
        + (r.file_count ? "，" + num(r.file_count) + " 个文件" : "");
    }
    return String(r.path || h.path || "");
  }
  // /health 仍可能报告旧版备份恢复；只用来防止并发，不覆盖新任务状态。
  function renderBackupRuntime(state) {
    BK2.legacyBusy = !!(state && state.running);
    const current = BK2.states[BK2.kind]; if (current) bk2StatusView(current, BK2.kind);
  }
  async function loadBackup() {
    if (!$("#bk2-editor") || BK2.loading) return;
    BK2.loading = true;
    const epoch = ++BK2.epoch;
    try {
      const config = await jget("/backup2/config");
      if (epoch !== BK2.epoch) return;
      if (config.ok === false) throw new Error(config.error || config.detail || "无法读取备份配置");
      BK2.config = config;
      const jobs = Array.isArray(config.jobs) ? config.jobs : Object.values(config.jobs || {});
      BK2.jobs = {};
      jobs.forEach(j => BK2.jobs[j.kind] = j);
      bk2RenderForm();
      const kind = BK2.kind, state = await jget("/backup2/status?kind=" + kind);
      bk2StatusView(state, kind);
      await Promise.all([renderBk2List(kind), renderLegacyBackups()]);
    } catch (e) { bk2Message("读取备份设置失败：" + bk2Error(e)); }
    finally { BK2.loading = false; }
  }
  async function saveBk2() {
    if (BK2.saving) return false;
    const kind = BK2.kind, destination = $("#bk2-destination").value.trim(), enabled = $("#bk2-enabled").checked;
    const days = Number($("#bk2-days").value), keep = Number($("#bk2-keep").value), at = $("#bk2-time").value;
    if (!Number.isInteger(days) || days < 1 || days > 365 || !Number.isInteger(keep) || keep < 1 || keep > 100 || !/^([01]\d|2[0-3]):[0-5]\d$/.test(at)) {
      bk2Message("请填写有效的间隔天数、时刻和保留份数。"); return false;
    }
    if (enabled && (!destination || !bk2Ready())) {
      const service = (BK2.config && BK2.config.service) || {};
      bk2Message(!destination ? "请先选择备份位置，再开启自动备份。" : service.multipart_update_required
        ? bk2MultipartUpdateMessage(service) : "请先完成后台备份配置，再开启自动备份。"); return false;
    }
    const patch = { destination, enabled, every_days: days, at_time: at, catch_up: $("#bk2-catch-up").checked, keep };
    if (kind === "zotero") {
      patch.sources = { data_dir: $("#bk2-data-dir").value.trim(), profile_dir: $("#bk2-profile-dir").value.trim() };
      if (enabled && (!patch.sources.data_dir || !patch.sources.profile_dir)) {
        bk2Message("请先确认 Zotero 数据目录与用户配置目录。"); return false;
      }
    } else {
      patch.include_index = $("#bk2-with-index").checked;
      patch.include_key = $("#bk2-with-key").checked;
      patch.include_browser = $("#bk2-with-browser").checked;
    }
    BK2.saving = true; const epoch = ++BK2.epoch;
    const controls = [...$("#bk2-editor").querySelectorAll("input, select, button"), ...$$("#sec-backup [data-bk-kind]")];
    const disabled = controls.map(el => el.disabled); controls.forEach(el => el.disabled = true);
    try {
      const r = await jpost("/backup2/config", { kind, patch });
      if (!r || r.ok === false) throw new Error((r && (r.detail || r.error || r.msg)) || "保存失败");
      const config = await jget("/backup2/config");
      if (epoch !== BK2.epoch) return false;
      BK2.config = config; BK2.jobs = {};
      (Array.isArray(config.jobs) ? config.jobs : Object.values(config.jobs || {})).forEach(j => BK2.jobs[j.kind] = j);
      BK2.dirty = false; bk2RenderForm();
      await renderBk2List(kind);
      bk2Message("已保存" + bk2Name(kind) + "设置。" + (enabled ? "计划由后台执行，小猪无需保持打开。" : ""));
      return true;
    } catch (e) { bk2Message("保存失败：" + bk2Error(e)); return false; }
    finally {
      BK2.saving = false; controls.forEach((el, i) => el.disabled = disabled[i]);
      if (BK2.states[BK2.kind]) bk2StatusView(BK2.states[BK2.kind], BK2.kind);
    }
  }
  const bk2FileName = value => String(value || "").split(/[\\/]/).pop();
  const bk2Multipart = value => !!(value && (Number(value.archive_format) === 3 || value.index_path));
  function bk2PackageSummary(value) {
    const size = value.total_size != null ? value.total_size : value.size;
    const total = typeof size === "number" && Number.isFinite(size) && size >= 0 ? "总计 " + _bkSize(size) : "";
    return bk2Multipart(value) ? [total, (value.part_count || (value.parts || []).length) + " 个 ZIP", "每包不超过5GB"].filter(Boolean).join(" · ")
      : [total, "旧格式单 ZIP"].filter(Boolean).join(" · ");
  }
  function bk2PackageFiles(value, verified) {
    if (!bk2Multipart(value)) return "";
    const parts = Array.isArray(value.parts) ? value.parts : [];
    const index = value.index || (value.index_path ? { path: value.index_path, size: value.index_size } : null);
    const rows = parts.map((part, i) => ({ ...part, label: "第" + (i + 1) + "包" }));
    if (index) rows.push({ ...index, label: "总清单" });
    return "<details class=\"bk2-package-files\"><summary>查看整套文件（搬移时请全部带上）</summary><ul>"
      + rows.map(part => "<li><b>" + esc(part.label) + "</b> <span>" + esc(part.name || bk2FileName(part.path)) + "</span>"
        + (typeof part.size === "number" ? " <span>" + esc(_bkSize(part.size)) + "</span>" : "")
        + " <span class=\"" + (part.available === false ? "danger-text" : "hint") + "\">"
        + esc(part.available === false ? part.problem || "无法读取" : verified ? "已校验" : "在原位置，待校验") + "</span></li>").join("")
      + "</ul></details>";
  }
  async function renderBk2List(kind) {
    const r = await jget("/backup2/list?kind=" + kind);
    if (kind !== BK2.kind) return;
    if (r.ok === false) throw new Error(r.error || r.detail || "无法读取备份记录");
    const items = r.items || [];
    $("#bk2-list").innerHTML = items.length ? items.map(it => {
      const m = it.manifest || it, browser = it.has_browser != null ? it.has_browser : m.has_browser || m.includes_browser || m.include_browser;
      const title = it.created_at || it.created || m.created_at || m.created || it.mtime || it.name || "备份";
      const tags = kind === "zotero" ? ["Zotero 完整资料"] : [m.includes_index || m.include_index ? "含索引" : "知识库资产", browser ? "含专用浏览器资料" : "不含浏览器资料"];
      if (m.has_api_key || m.include_key) tags.push("含 API 密钥");
      const unavailable = it.cleanup_pending ? "旧版清理未完成，不作为可恢复版本"
        : it.available === false ? (bk2Multipart(it) ? "整套不完整或文件已变化，不能恢复" : "文件不在原位置或已变化，不能恢复")
        : it.broken ? "无法校验，不能恢复" : "";
      return "<div class=\"bk-item\"><div><b>" + esc(bk2When(title)) + "</b> · " + esc(bk2PackageSummary(it))
        + "<p class=\"hint\">" + tags.map(esc).join(" · ") + (unavailable ? " · " + esc(unavailable) : "") + "</p>"
        + (it.missing_files && it.missing_files.length ? "<p class=\"danger-text\">缺少：" + it.missing_files.map(esc).join("、") + "</p>" : "")
        + bk2PackageFiles(it, false) + "</div>"
        + (it.broken ? "" : "<button class=\"ghost bk2-inspect\" type=\"button\"" + (it.available === false ? " disabled" : "") + " data-path=\"" + esc(String(it.path || "")) + "\">校验与恢复…</button>") + "</div>";
    }).join("") : "<p class=\"hint\">本任务还没有成功备份。其他任务和历史目录不会被自动纳入清理。</p>";
    $("#bk2-list").querySelectorAll(".bk2-inspect").forEach(b => b.addEventListener("click", () => inspectBk2(b.dataset.path)));
  }
  async function renderLegacyBackups() {
    try {
      const r = await jget("/backup/list");
      const items = r.items || [];
      $("#bk2-legacy-list").innerHTML = items.length ? items.map(it => {
        const m = it.manifest || {};
        return "<div class=\"bk-item\"><div><b>" + esc(String(m.created_at || m.created || it.mtime || it.name || "旧版备份"))
          + "</b> · " + esc(_bkSize(it.size || 0)) + "<p class=\"hint\">旧格式 · 不含 Zotero 与浏览器登录资料"
          + (m.includes_index ? " · 含索引" : "") + (m.has_api_key ? " · 含 API 密钥" : "") + "</p></div>"
          + (it.broken ? "<span class=\"danger-text\">文件已损坏，不能恢复</span>"
          : "<button class=\"ghost bk2-legacy-restore\" type=\"button\" data-path=\"" + esc(String(it.path || "")) + "\">查看旧包恢复…</button>") + "</div>";
      }).join("") : "<p class=\"hint\">当前位置没有旧格式小猪备份。</p>";
      $("#bk2-legacy-list").querySelectorAll(".bk2-legacy-restore").forEach(b => b.addEventListener("click", () => restoreLegacyBackup(b.dataset.path)));
    } catch (e) { $("#bk2-legacy-list").textContent = "无法读取旧包：" + bk2Error(e); }
  }
  function bk2Marker(s) {
    return JSON.stringify([s.request_id, s.operation_id, s.task_id, s.updated_at, s.last_attempt, s.finished_at,
      s.result && (s.result.created_at || s.result.created || s.result.path || s.result.destination), s.error]);
  }
  async function waitBk2(kind, start, baseline) {
    const wanted = start.request_id || start.operation_id || start.task_id;
    let observed = !!(start.running || start.pending || start.queued);
    for (let i = 0; i < 7200; i++) {
      await new Promise(resolve => setTimeout(resolve, 1000));
      let raw; try { raw = await jget("/backup2/status?kind=" + kind); } catch (_) { continue; }
      const s = raw.status || raw, current = s.request_id || s.operation_id || s.task_id;
      const matches = wanted && current && String(wanted) === String(current);
      if (s.running || s.pending || s.queued) observed = true;
      bk2StatusView(s, kind);
      if (s.running || s.pending || s.queued || (wanted && current && !matches)) continue;
      if (!observed && !matches && bk2Marker(s) === baseline) continue;
      if (s.error && s.state !== "cancelled") throw new Error(s.error);
      if (!s.result && !s.completed && !s.finished_at && !s.last_success) continue;
      await renderBk2List(BK2.kind);
      return Object.assign({}, s.result || s, { cancelled: s.state === "cancelled" || !!(s.result && s.result.cancelled) });
    }
    bk2Message("任务仍可能在后台执行，请稍后查看任务记录；不要重复发起。");
    return null;
  }
  async function createBk2() {
    const kind = BK2.kind;
    if (!bk2Ready()) {
      const service = (BK2.config && BK2.config.service) || {};
      await uiNotice(service.multipart_update_required ? bk2MultipartUpdateMessage(service)
        : "请先配置后台备份，待状态显示“已就绪”后再开始。", {
        title: service.multipart_update_required ? "等待后台分包支持更新" : "后台备份尚未就绪" }); return;
    }
    if (BK2.dirty && !(await saveBk2())) return;
    if (!bk2Current().destination) { bk2Message("请先选择备份位置并保存设置。"); return; }
    if (kind === "paperpiggy" && $("#bk2-with-key").checked && !(await uiConfirm("这份备份将包含 API 密钥。备份文件不加密，请保护保存位置。", { title: "包含 API 密钥？", okText: "包含并备份", danger: true }))) return;
    $("#bk2-create").disabled = true;
    const baseline = bk2Marker(BK2.states[kind] || {});
    try {
      const r = await jpost("/backup2/create", { kind, include_index: $("#bk2-with-index").checked,
        include_key: $("#bk2-with-key").checked, include_browser: $("#bk2-with-browser").checked });
      if (!r || r.ok === false) throw new Error((r && (r.error || r.msg)) || "任务未能登记");
      bk2Message("备份任务已登记，正在等待后台执行与校验。");
      const result = await waitBk2(kind, r, baseline);
      if (result && kind === BK2.kind) bk2Message(result.cancelled ? "备份已停止，已有成功版本保持不变。"
        : "整套备份已完成并通过校验。" + (bk2Multipart(result) ? " " + bk2PackageSummary(result) + "。请保留全部分包与总清单。" : "")
        + (result.path ? " 位置：" + result.path : "")
        + (bk2CoverageSummary(BK2.states[kind]) ? "\n" + bk2CoverageSummary(BK2.states[kind]) : "")
        + ((result.warning || bk2Warnings(result.warnings)) ? " 注意：" + (result.warning || bk2Warnings(result.warnings)) : ""));
    } catch (e) { bk2Message("备份未完成：" + bk2Error(e)); }
    finally { const s = BK2.states[BK2.kind] || {}; $("#bk2-create").disabled = !!(s.running || s.pending || s.queued); }
  }
  async function inspectBk2(path) {
    if (!path) { bk2Message("请填写备份文件的完整路径。"); return; }
    BK2.restore = null;
    $("#bk2-restore").hidden = true;
    try {
      const info = await jpost("/backup2/inspect", { path });
      if (!info || info.ok === false) throw new Error((info && (info.error || info.detail)) || "备份不可用");
      if (info.legacy || Number((info.manifest || {}).format) === 1) { await restoreLegacyBackup(path); return; }
      const m = info.manifest || info;
      BK2.restore = { path, info, kind: m.kind || info.kind || BK2.kind };
      $("#bk2-restore-info").textContent = bk2Name(BK2.restore.kind) + " · " + bk2When(m.created_at || m.created || "") + "\n" + path
        + (bk2Multipart(info) ? "\n" + bk2PackageSummary(info) + "。已校验同一套的全部文件；恢复时会自动合并大文件片段。" : "")
        + (bk2CoverageSummary(info) ? "\n" + bk2CoverageSummary(info) : "");
      $("#bk2-restore-files").innerHTML = bk2PackageFiles(info, true);
      $("#bk2-restore-warnings").textContent = bk2Warnings(info.warnings || m.warnings);
      $("#bk2-restore-mode").value = "new";
      $("#bk2-restore-destination").value = "";
      const roots = bk2Roots(info);
      const browser = (m.metadata && m.metadata.browser) || {};
      const hasBrowser = roots.some(root => root.id === "browser");
      $("#bk2-browser-remap").hidden = !hasBrowser;
      $("#bk2-restore-browser-executable").value = browser.executable || "";
      BK2.restore.hasBrowser = hasBrowser;
      $("#bk2-targets").innerHTML = roots.map(root => "<label>" + esc(bk2RootName(root.id))
        + "<input class=\"bk2-root-target\" data-root=\"" + esc(String(root.id)) + "\" value=\""
        + esc(String(root.original_source || root.source || "")) + "\" autocomplete=\"off\" /></label>").join("");
      $("#bk2-restore").hidden = false;
      bk2RestoreMode();
      $("#bk2-restore").scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (e) { await uiNotice("备份校验未通过：" + bk2Error(e), { title: "无法恢复备份" }); }
  }
  function bk2RestoreMode() {
    const inPlace = $("#bk2-restore-mode").value === "in_place";
    $("#bk2-new-target").hidden = inPlace;
    $("#bk2-in-place-targets").hidden = !inPlace;
    $("#bk2-restore-start").textContent = inPlace ? "确认位置后恢复…" : "开始新目录恢复与验证";
    $("#bk2-restore-start").classList.toggle("danger", inPlace);
  }
  async function bk2HandleRestoreExit(r) {
    if (!r.requires_exit) return false;
    BK2.waitingExit = true;
    bk2StatusView(BK2.states[BK2.kind] || {}, BK2.kind);
    $("#bk2-restore-start").disabled = true;
    $("#bk2-restore-start").textContent = "已排队，等待退出小猪";
    bk2Message("恢复已校验并排队，正在等待小猪及 MCP 连接退出；尚未替换资料。");
    const api = window.pywebview && window.pywebview.api;
    await uiNotice("备份已校验并排队。请先断开使用这份小猪的 MCP 连接。"
      + "\n\n退出小猪后，后台组件才会开始替换数据。恢复期间不要重新打开小猪；完成后再打开查看结果。"
      + (api && api.close_for_backup_restore ? "\n\n点击确定后将关闭当前小猪窗口。"
      : "\n\n请手动完全退出小猪。仅关闭浏览器标签不等于退出小猪后台服务。"),
      { title: "退出小猪后完成恢复" });
    if (api && api.close_for_backup_restore) {
      try {
        const closed = await api.close_for_backup_restore();
        if (closed && closed.ok === false) await uiNotice(closed.error || closed.message || "未能自动退出，请手动完全退出小猪及 MCP 连接。", { title: "等待退出" });
      } catch (_) {
        bk2Message("恢复已排队；若窗口仍在，请手动完全退出小猪及 MCP 连接。");
      }
    }
    return true;
  }
  async function startBk2Restore() {
    const selected = BK2.restore; if (!selected) return;
    const mode = $("#bk2-restore-mode").value, destination = $("#bk2-restore-destination").value.trim(), targets = {};
    const browserExecutable = $("#bk2-restore-browser-executable").value.trim();
    if (selected.hasBrowser && !browserExecutable) {
      bk2Message("请填写本机已安装的同类浏览器程序路径，以便恢复浏览器关联。"); return;
    }
    if (mode === "new" && !destination) { bk2Message("请为恢复结果选择一个新的空目录。"); return; }
    $("#bk2-targets").querySelectorAll(".bk2-root-target").forEach(el => targets[el.dataset.root] = el.value.trim());
    if (mode === "in_place" && (!Object.keys(targets).length || Object.values(targets).some(v => !v))) {
      await uiNotice("请逐项填写并核对恢复位置。无法确认目标时，请先恢复到新目录。", { title: "恢复位置未确认" }); return;
    }
    const summary = mode === "in_place"
      ? "将先校验备份，再替换以下位置：\n" + Object.entries(targets).map(([id, value]) => bk2RootName(id) + "：" + value).join("\n")
        + "\n\n请先自行退出对应的 Zotero 或专用浏览器。恢复小猪数据还会关闭当前小猪窗口，并等待 MCP 连接退出，再由后台组件替换资料。当前目录会另留回退件，不自动清理。Zotero 保持原自动同步设置，后续同步可能重新应用云端修改。"
      : "将恢复到空目录：\n" + destination + "\n\n现有使用中的数据不会被覆盖；完成后请先核对资料和恢复报告。";
    if (!(await uiConfirm(summary, { title: mode === "in_place" ? "确认原位恢复？" : "恢复到新目录？",
      okText: mode === "in_place" ? "确认位置并恢复" : "恢复与验证", danger: mode === "in_place" }))) return;
    const kind = selected.kind, baseline = bk2Marker(BK2.states[kind] || {});
    $("#bk2-restore-start").disabled = true;
    try {
      const r = await jpost("/backup2/restore", { path: selected.path, mode, destination, targets, browser_executable: browserExecutable, confirm: true, kind });
      if (!r || r.ok === false) throw new Error((r && (r.error || r.detail)) || "恢复未能开始");
      if (await bk2HandleRestoreExit(r)) return;
      bk2Message("恢复任务已登记；恢复期间不能中途停止。");
      const result = await waitBk2(kind, r, baseline);
      if (result) {
        const place = result.destination || result.path || destination;
        const rollback = result.rollback_dirs || [];
        const rollbackPaths = (Array.isArray(rollback) ? rollback : Object.values(rollback)).map(v => typeof v === "string" ? v : v.path || "").filter(Boolean);
        await uiNotice((mode === "new" ? "已恢复到新目录并完成校验。" : "原位恢复已完成。")
          + (place ? "\n\n位置：" + place : "") + (result.message || result.msg ? "\n\n" + (result.message || result.msg) : "")
          + (rollbackPaths.length ? "\n\n回退目录：\n" + rollbackPaths.join("\n") : "")
          + (bk2Warnings(result.warnings) ? "\n\n注意：" + bk2Warnings(result.warnings) : "")
          + "\n\n" + (mode === "new" ? "请核对恢复报告；不要直接覆盖正在使用的资料。" : "回退件由你手动清理。恢复小猪数据后请重新打开小猪；网站可能需要重新登录。"),
          { title: "恢复完成" });
      }
    } catch (e) { await uiNotice("恢复未完成：" + bk2Error(e), { title: "恢复未完成" }); }
    finally { $("#bk2-restore-start").disabled = BK2.waitingExit; }
  }
  async function restoreLegacyBackup(path) {
    try {
      const info = await jpost("/backup/inspect", { path });
      if (!info.ok) throw new Error(info.error || info.err || "旧包不可用");
      if (!(await uiConfirm("这是旧格式小猪备份，不包含 Zotero 与浏览器登录资料。\n\n备份时间："
        + bk2When((info.manifest || {}).created_at || (info.manifest || {}).created || "未知") + "\n" + bk2Warnings(info.warnings)
        + "\n\n旧格式恢复会替换当前小猪资料，现有资料会先另留回退目录。请先断开使用这份小猪的 MCP 连接；确认后需退出小猪，后台组件完成恢复后再重新打开。",
        { title: "从旧包恢复小猪？", okText: "确认恢复旧包", danger: true }))) return;
      const r = await jpost("/backup2/restore", { kind: "paperpiggy", path, mode: "in_place", confirm: true });
      if (!r.ok) throw new Error(r.error || r.msg || "恢复未能开始");
      if (await bk2HandleRestoreExit(r)) return;
      bk2Message("旧包恢复已登记，请等待后台完成。");
      const result = await waitBk2("paperpiggy", r, bk2Marker(BK2.states.paperpiggy || {}));
      if (result) await uiNotice("旧包恢复完成。请重新打开小猪。原资料回退目录请核对后自行清理。", { title: "恢复完成" });
    } catch (e) { await uiNotice("旧包恢复未完成：" + bk2Error(e), { title: "恢复未完成" }); }
  }
  async function installBk2Service() {
    if (BK2.installing) return;
    BK2.installing = true; bk2ServiceView();
    let automatic = false;
    try {
      const fresh = await jget("/backup2/config");
      if (!fresh || fresh.ok === false) throw new Error(fresh && fresh.error || "无法核对后台配置");
      BK2.config = fresh;
      const service = fresh.service || {}, update = service.auto_update || {};
      automatic = !!service.auto_update_supported;
      if (bk2Ready() && !service.needs_update && !service.migration_required && !update.error && update.state !== "failed") {
        bk2Message("后台备份已就绪，无需再次管理员授权。"); return;
      }
      let r;
      if (automatic) {
        r = await jpost("/backup2/component/update", {});
      } else {
        const api = window.pywebview && window.pywebview.api;
        if (!api || !api.install_backup_service) {
          await uiNotice("首次配置或一次性迁移需要在 PaperPiggy 原生窗口中手动确认；当前窗口没有管理员授权入口。", { title: "需要原生应用窗口" }); return;
        }
        r = await api.install_backup_service();
      }
      if (!r || r.ok === false || r.cancelled) throw new Error(r && (r.error || r.message) || "后台配置未完成");
      if (r.service) BK2.config = Object.assign({}, BK2.config, { service: r.service });
      bk2Message(automatic ? "后台更新已登记，正在普通权限等待完成；不会弹出管理员授权窗口。" : "已请求一次 Windows 管理员确认，正在核对一次性配置结果。");
      for (let i = 0; i < 60; i++) {
        await new Promise(resolve => setTimeout(resolve, 1500));
        const config = await jget("/backup2/config");
        if (!config || config.ok === false) throw new Error(config && config.error || "无法核对后台配置");
        BK2.config = config; bk2ServiceView();
        const s = config.service || {}, u = s.auto_update || {};
        if (u.error || u.state === "failed") throw new Error(u.error || "官方组件更新未完成");
        if (bk2Ready() && !s.migration_required && !s.needs_update && !bk2UpdatePending(s)) {
          bk2Message("后台备份已就绪。此后官方后台更新无需重复管理员确认，原任务与备份保持保留。"); return;
        }
        if (s.error && !bk2Ready()) throw new Error(s.error);
      }
      bk2Message("后台配置仍在处理中，请稍后刷新。" + (bk2Ready() ? "现有后台仍可备份，已保存的计划继续运行。" : "已有备份保持保留。"));
    } catch (e) {
      bk2Message((automatic ? "后台更新未完成：" : "一次性配置未完成：") + bk2Error(e)
        + (bk2Ready() ? " 现有后台仍可备份，计划和已有成功备份保持保留。" : ""));
    } finally {
      BK2.installing = false; bk2ServiceView();
      if (BK2.states[BK2.kind]) bk2StatusView(BK2.states[BK2.kind], BK2.kind);
    }
  }
  // 顶栏只读摘要：不探测来源、不扫描备份包、不触发后台安装或备份。
  const BK_HEADER = { jobs: [], error: "", known: false, loading: false, opening: false, seen: new Set() };
  function bk2HeaderIssueView() {
    const box = $("#bk2-header-issue"); if (!box) return;
    const job = BK_HEADER.jobs.find(j => j.kind === BK2.kind), issue = job && job.issue;
    box.hidden = !issue;
    box.className = "bk2-header-issue" + (issue && issue.level === "failed" ? " failed" : "");
    box.textContent = issue ? bk2Name(job.kind) + " · "
      + (issue.level === "failed" ? "尚未解决的任务失败" : "有需留意事项")
      + (issue.at ? "（" + bk2When(issue.at) + "）" : "") + "：" + issue.message
      + (job.running ? " 当前任务正在重试或处理中，完成后会重新核对结果。" : " 请查看下方任务记录与失败原因。") : "";
    const actions = $("#bk2-header-issue-actions");
    if (actions) actions.hidden = !(issue && issue.level === "warning" && !job.running);
  }
  function bk2HeaderView() {
    const button = $("#btn-backup"), badge = $("#backup-header-badge"); if (!button || !badge) return;
    const failed = BK_HEADER.jobs.filter(j => j.issue && j.issue.level === "failed");
    const running = BK_HEADER.jobs.filter(j => j.running);
    const warnings = BK_HEADER.jobs.filter(j => j.issue && j.issue.level === "warning");
    const state = failed.length ? "failed" : BK_HEADER.error ? "unknown" : running.length ? "running" : warnings.length ? "warning" : "idle";
    const labels = { failed: "失败", unknown: "状态未知", running: "进行中", warning: "需留意", idle: "" };
    button.dataset.backupState = state;
    badge.textContent = labels[state]; badge.hidden = !labels[state];
    const lines = ["打开备份与恢复；可选择小猪或 Zotero 任务并立即备份。"];
    if (BK_HEADER.error) lines.push((BK_HEADER.known ? "当前状态读取失败，已保留上次已知结果：" : "当前状态读取失败：") + BK_HEADER.error);
    else if (!BK_HEADER.known) lines.push("正在读取备份状态…");
    else if (!BK_HEADER.jobs.length) lines.push("尚未配置本机备份任务。");
    BK_HEADER.jobs.forEach(j => {
      let detail = j.running ? (j.operation === "restore" ? "恢复进行中" : "任务进行中")
        : !j.configured ? "尚未选择备份位置" : j.enabled ? "自动备份已开启" : "自动备份已关闭";
      if (j.issue) detail += "；" + (j.issue.level === "failed" ? "任务失败：" : "需留意：") + j.issue.message;
      if (j.last_success) detail += "；上次成功：" + bk2When(j.last_success);
      lines.push(bk2Name(j.kind) + "：" + detail);
    });
    button.title = lines.join("\n");
    button.setAttribute("aria-label", "备份" + (labels[state] ? "，" + labels[state] : "") + "，打开备份与恢复");
    bk2HeaderIssueView();
    if (!document.hidden) {
      const fresh = failed.filter(j => !BK_HEADER.seen.has(j.kind + ":" + j.issue.id));
      if (fresh.length) {
        fresh.forEach(j => BK_HEADER.seen.add(j.kind + ":" + j.issue.id));
        flashToast(fresh.map(j => bk2Name(j.kind) + "失败：" + String(j.issue.message).slice(0, 100)).join("；")
          + "。点右上角“备份”查看原因；已有成功备份保留。");
      }
    }
  }
  async function refreshBackupHeader() {
    if (document.hidden || BK_HEADER.loading) return;
    BK_HEADER.loading = true;
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch("/backup2/summary", { signal: controller.signal, cache: "no-store" });
      const data = await response.json();
      if (!response.ok || !data || data.ok !== true || !Array.isArray(data.jobs)
          || data.jobs.some(j => !j || !["paperpiggy", "zotero"].includes(j.kind)))
        throw new Error(data && (data.error || data.detail || data.msg) || "无法读取备份摘要");
      BK_HEADER.jobs = data.jobs; BK_HEADER.error = ""; BK_HEADER.known = true;
    } catch (e) {
      BK_HEADER.error = e && e.name === "AbortError" ? "读取超时，稍后自动重试。" : bk2Error(e);
    } finally {
      clearTimeout(timeout); BK_HEADER.loading = false; bk2HeaderView();
    }
  }
  async function openBackupHeader() {
    if (BK_HEADER.opening) return;
    BK_HEADER.opening = true;
    try {
      if (BK2.saving) {
        openSettings("sec-backup", { skipBackupLoad: true });
        flashToast("正在保存备份设置，请完成后再切换任务。"); return;
      }
      const target = BK_HEADER.jobs.find(j => j.issue && j.issue.level === "failed")
        || BK_HEADER.jobs.find(j => j.running) || BK_HEADER.jobs.find(j => j.issue);
      const kind = target && target.kind;
      if (kind && kind !== BK2.kind && BK2.dirty) {
        const discard = await uiConfirm("本任务有未保存的修改。切换备份任务会放弃这些修改。", {
          title: "切换备份任务？", okText: "放弃修改并切换" });
        if (!discard) { openSettings("sec-backup", { skipBackupLoad: true }); return; }
        BK2.dirty = false;
      }
      if (kind && kind !== BK2.kind) { BK2.kind = kind; $("#bk2-restore").hidden = true; }
      openSettings("sec-backup", { skipBackupLoad: true });
      if (!BK2.dirty) await loadBackup();
      if (target && target.issue) {
        const history = $(".bk2-history"); if (history) history.open = true;
      }
      bk2HeaderIssueView();
      refreshBackupHeader();
    } finally { BK_HEADER.opening = false; }
  }
  function wireBackupHeader() {
    const button = $("#btn-backup"); if (!button) return;
    button.addEventListener("click", openBackupHeader);
    bk2HeaderView(); refreshBackupHeader();
    setInterval(() => { if (document.hidden) return; refreshBackupHeader(); }, 20000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshBackupHeader(); });
  }
  function wireBackup2() {
    $$("#sec-backup input, #sec-backup select").forEach(el => {
      if (el.id !== "bk2-import-path" && !el.id.startsWith("bk2-restore") && !el.classList.contains("bk2-root-target")) el.addEventListener("change", bk2Dirty);
    });
    $$("#sec-backup [data-bk-kind]").forEach(b => b.addEventListener("click", async () => {
      if (BK2.saving || b.dataset.bkKind === BK2.kind) return;
      if (BK2.dirty && !(await uiConfirm("本任务有未保存的修改。切换会放弃这些修改。", { title: "切换备份任务？", okText: "放弃修改并切换" }))) return;
      const kind = b.dataset.bkKind; BK2.kind = kind; BK2.dirty = false; $("#bk2-restore").hidden = true;
      bk2Message(""); bk2RenderForm();
      try { bk2StatusView(await jget("/backup2/status?kind=" + kind), kind); await renderBk2List(kind); }
      catch (e) { bk2Message(bk2Error(e)); }
    }));
    const tabs = Array.from($$("#sec-backup [data-bk-kind]"));
    tabs.forEach((b, index) => b.addEventListener("keydown", e => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
      e.preventDefault(); const next = e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1
        : (index + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
      tabs[next].click(); tabs[next].focus();
    }));
    $$(".bk2-pick").forEach(b => b.addEventListener("click", async () => {
      const api = window.pywebview && window.pywebview.api; if (!api || !api.pick_folder) return;
      try {
        const dir = await api.pick_folder();
        if (dir) { $("#" + b.dataset.pickTarget).value = dir; if (!b.dataset.pickTarget.startsWith("bk2-restore")) bk2Dirty(); }
      } catch (e) { bk2Message("选择目录未完成：" + bk2Error(e)); }
    }));
    $("#bk2-save").addEventListener("click", saveBk2);
    $("#bk2-create").addEventListener("click", createBk2);
    $("#bk2-refresh").addEventListener("click", loadBackup);
    const dismissWarningBtn = $("#bk2-dismiss-warning");
    if (dismissWarningBtn) dismissWarningBtn.addEventListener("click", async () => {
      try {
        const r = await jpost("/backup2/dismiss_warning", { kind: BK2.kind });
        if (r.ok === false) throw new Error(r.error || r.msg || "无法清除提醒");
        bk2Message(r.cleared ? "已清除本次提醒；完整历史记录仍保留在下方可查。" : (r.msg || "当前没有需要清除的提醒。"));
        await loadBackup();
        await refreshBackupHeader();
      } catch (e) { bk2Message(bk2Error(e)); }
    });
    const doRetireStale = async () => {
      const ok = await uiConfirm(
        "只整理当前任务台账中“文件已被手动删除”或“属于更换前旧备份目录”的失效记录，使其不再反复弹出清理提醒。\n\n此操作绝不删除硬盘上的任何备份文件。",
        { title: "整理失效的旧备份记录？", okText: "开始整理" });
      if (!ok) return;
      try {
        const r = await jpost("/backup2/retire_stale", { kind: BK2.kind });
        if (r.ok === false) throw new Error(r.error || r.msg || "整理失败");
        bk2Message(r.retired
          ? `已整理 ${r.retired} 条失效旧记录${r.warning_cleared ? "并清除本次提醒" : ""}（未删除硬盘上的任何备份文件）。`
          : "当前台账中没有需要整理的失效旧记录。");
        await loadBackup();
        await refreshBackupHeader();
      } catch (e) { bk2Message(bk2Error(e)); }
    };
    const retireBtn = $("#bk2-retire-stale"); if (retireBtn) retireBtn.addEventListener("click", doRetireStale);
    const retireTopBtn = $("#bk2-retire-stale-top"); if (retireTopBtn) retireTopBtn.addEventListener("click", doRetireStale);
    $("#bk2-install").addEventListener("click", installBk2Service);
    $("#bk2-open").addEventListener("click", async () => {
      try { const r = await jpost("/backup2/open_dir", { kind: BK2.kind }); if (r.ok === false) throw new Error(r.error || r.msg); }
      catch (e) { await uiNotice(bk2Error(e), { title: "无法打开备份文件夹" }); }
    });
    $("#bk2-cancel").addEventListener("click", async () => {
      try { const r = await jpost("/backup2/cancel", { kind: BK2.kind }); bk2Message(r.ok === false ? r.error || r.msg : "已请求停止；已有成功备份保持不变。"); }
      catch (e) { bk2Message(bk2Error(e)); }
    });
    $("#bk2-import-inspect").addEventListener("click", () => inspectBk2($("#bk2-import-path").value.trim()));
    $("#bk2-restore-mode").addEventListener("change", bk2RestoreMode);
    $("#bk2-restore-start").addEventListener("click", startBk2Restore);
    $("#bk2-restore-close").addEventListener("click", () => $("#bk2-restore").hidden = true);
    window.addEventListener("pywebviewready", bk2Native);
    setInterval(async () => {
      if ((typeof document !== "undefined" && document.hidden) || BK2.polling || !BK2.config || $("#settings-modal").hidden) return;
      BK2.polling = true; const kind = BK2.kind;
      try {
        bk2StatusView(await jget("/backup2/status?kind=" + kind), kind);
        const service = BK2.config.service || {}, update = service.auto_update || {};
        if (bk2UpdatePending(service) || BK2.installing || service.needs_update && service.auto_update_supported && update.state !== "failed") {
          const config = await jget("/backup2/config");
          if (config && config.ok !== false) { BK2.config = config; bk2ServiceView(); }
        }
      } catch (_) {} finally { BK2.polling = false; }
    }, 2500);
  }
  wireBackup2();
  wireBackupHeader();

  {
    // 🧹 清空并从头重建索引（两步确认；destructive）
    const rbOpen = $("#rb-open"), rbConfirm = $("#rb-confirm"),
          rbCancel = $("#rb-cancel"), rbGo = $("#rb-go"), rbMsg = $("#rb-msg");
    if (rbOpen) rbOpen.addEventListener("click", () => {
      if (rbConfirm) rbConfirm.hidden = false;
      rbOpen.hidden = true; if (rbMsg) rbMsg.textContent = "";
    });
    if (rbCancel) rbCancel.addEventListener("click", () => {
      if (rbConfirm) rbConfirm.hidden = true;
      if (rbOpen) rbOpen.hidden = false;
    });
    if (rbGo) rbGo.addEventListener("click", async () => {
      rbGo.disabled = true; const old = rbGo.textContent; rbGo.textContent = "清空中…";
      try {
        const r = await jpost("/index/reset", { confirm: true });
        if (r && r.busy) {
          if (rbMsg) rbMsg.textContent = "注意：" + (r.msg || "正在建索引，请稍后再试");
        } else if (r && r.ok) {
          if (rbConfirm) rbConfirm.hidden = true;
          if (rbMsg) { rbMsg.textContent = "已清空。" + (r.msg || ""); }
          flashToast("索引已清空。点击顶栏「手动更新知识库」重建基础索引后，再按需深索。");
          // 刷新顶栏/首页，反映「未建库/待重建」
          poll(); if (dashLoaded) loadDashboard("silent");
        } else {
          if (rbMsg) rbMsg.textContent = "清空失败：" + ((r && r.msg) || "未知错误");
        }
      } catch (e) {
        if (rbMsg) rbMsg.textContent = "清空失败：" + e.message;
      } finally {
        rbGo.disabled = false; rbGo.textContent = old;
        if (rbOpen && rbConfirm && rbConfirm.hidden) rbOpen.hidden = false;
      }
    });
  }

  // ── 应用更新（版本升级）────────────────────────────────
  // 只换 app\，数据不动（server /update/* + launcher 桥 apply_update）。
  // 顶栏右上角「有新版」徽标：有更新且未按该版本忽略时显示。按版本记忆——发更新版本时自动重现。
  function renderUpdateBadge(r) {
    const b = $("#up-badge"); if (!b) return;
    const dismissed = localStorage.getItem("localkb.updateDismissed");
    if (r && r.ok && (r.has_update || r.needs_full_installer) && r.latest
        && (r.needs_full_installer || dismissed !== r.latest)) {
      b.innerHTML = r.needs_full_installer
        ? `${ic("download")} 需完整安装器`
        : `${ic("update")} 有新版 ${esc(r.latest)}`;
      b.title = r.needs_full_installer
        ? "当前安装缺少新版所需运行组件，点击查看并下载完整安装器（覆盖安装不删数据）"
        : `发现新版本 ${r.latest}，点击查看并升级`;
      b.dataset.latest = r.latest;
      b.hidden = false;
    } else {
      b.hidden = true;
    }
  }

  async function checkUpdate(quiet) {
    const msg = $("#up-msg"), panel = $("#up-panel");
    if (!msg) return null;
    if (!quiet) msg.textContent = "检查中…";
    try {
      const r = await jget("/update/check" + (quiet ? "" : "?force=1"));
      if (!r.ok || r.error) {
        if (!quiet) msg.textContent = "检查失败：" + (r.error || "未知错误") + "（请检查网络连接后重试）";
        renderUpdateBadge(null);   // 检查失败不亮徽标
        return r;
      }
      if (r.has_update || r.needs_full_installer) {
        msg.textContent = "";
        const apply = $("#up-apply");
        if (r.needs_full_installer) {
          const missing = (r.missing_runtime || []).join("、") || "新增运行组件";
          $("#up-ver").innerHTML = r.has_update
            ? `当前 <b>${esc(r.current)}</b> → 新版 <b>${esc(r.latest)}</b> 需要使用完整安装器更新（缺少：${esc(missing)}）。<br>直接覆盖安装即可，<b>不用卸载</b>；索引、综述、设置和 Agent 文件都会保留。`
            : `当前程序代码已是 <b>${esc(r.current)}</b>，但缺少 ${esc(missing)}。请重新运行完整安装器补齐；<b>不用卸载</b>，用户数据不会被覆盖。`;
          apply.dataset.mode = "installer";
          apply.innerHTML = `${ic("download")} 下载完整安装器`;
          apply.disabled = !r.installer_url;
          $("#up-apply-msg").textContent = r.installer_url ? "" : "该版本暂未提供完整安装器，请稍后再检查";
        } else {
          $("#up-ver").innerHTML = `当前 <b>${esc(r.current)}</b> → 有新版 <b>${esc(r.latest)}</b>`;
          apply.dataset.mode = "app";
          apply.innerHTML = `${ic("update")} 下载并升级`;
          apply.disabled = false;
          $("#up-apply-msg").textContent = "";
        }
        if (r.notes) { $("#up-notes").textContent = r.notes; $("#up-notes-wrap").hidden = false; }
        panel.hidden = false;
      } else {
        if (!quiet) msg.textContent = `已是最新版（${r.current}）。`;
        panel.hidden = true;
      }
      renderUpdateBadge(r);        // 顶栏徽标随每次检查刷新（设置页打开 / 手动检查 / 启动静默检查都会走到）
      return r;
    } catch (e) { if (!quiet) msg.textContent = "检查失败：" + e; renderUpdateBadge(null); return null; }
  }

  async function doUpdate() {
    const btn = $("#up-apply"), msg = $("#up-apply-msg");
    if (btn.dataset.mode === "installer") {
      btn.disabled = true; msg.textContent = "正在打开官方下载…";
      try {
        const r = await jpost("/update/open_installer", {});
        msg.textContent = r.ok ? "已在默认浏览器开始下载。下载后直接覆盖安装到原 PaperPiggy 目录即可，不用卸载，用户数据会完整保留。" : "打开失败";
      } catch (e) { msg.textContent = "打开失败：" + (e.message || e); }
      finally { btn.disabled = false; }
      return;
    }
    const bridge = window.pywebview && window.pywebview.api && window.pywebview.api.apply_update;
    if (!bridge) { msg.textContent = "请在 PaperPiggy 应用窗口里升级（浏览器模式不支持）。"; return; }
    if (!(await uiConfirm("将下载新版程序，关闭当前窗口并在替换完成后自动重启。\n\n" +
                 "索引、综述、Agent 交付物和来源评价数据均不受影响。",
                 { title: "开始升级？", okText: "下载并升级" }))) return;
    btn.disabled = true;
    msg.textContent = "下载中…";
    try {
      const d = await jpost("/update/download", {});
      if (!d.ok) { msg.textContent = d.error || "下载失败"; btn.disabled = false; return; }
      let zip = null;
      for (let i = 0; i < 600; i++) {
        await new Promise(r => setTimeout(r, 700));
        const s = await jget("/update/status");
        if (s.error) { msg.textContent = "下载失败：" + s.error; btn.disabled = false; return; }
        if (!s.downloading) { zip = s.zip; break; }
        const pct = s.total ? Math.floor(s.done / s.total * 100) : 0;
        msg.textContent = `下载中… ${pct}%`;
      }
      if (!zip) { msg.textContent = "下载未完成"; btn.disabled = false; return; }
      msg.textContent = "即将关闭并升级…";
      const r = await window.pywebview.api.apply_update(zip);
      if (r && r.ok) {
        msg.textContent = "正在安装更新，窗口即将关闭并自动重启…";
      } else {
        msg.textContent = (r && r.error) || "升级启动失败";
        btn.disabled = false;
      }
    } catch (e) { msg.textContent = "升级失败：" + e; btn.disabled = false; }
  }

  async function loadMirror() {
    const el = $("#up-mirror"); if (!el) return;
    try { const r = await jget("/update/mirror"); el.value = r.mirror_base || ""; } catch (e) {}
  }
  async function saveMirror() {
    const el = $("#up-mirror"), msg = $("#up-mirror-msg"); if (!el) return;
    try {
      const r = await jpost("/update/mirror", { mirror_base: el.value.trim() });
      if (msg) msg.textContent = r.ok ? (r.mirror_base ? "已保存镜像地址" : "已清空（只走 GitHub）") : "保存失败";
    } catch (e) { if (msg) msg.textContent = "保存失败：" + e; }
  }

  { const c = $("#up-check"); if (c) c.addEventListener("click", () => checkUpdate(false));
    const a = $("#up-apply"); if (a) a.addEventListener("click", doUpdate);
    const m = $("#up-mirror"); if (m) m.addEventListener("change", saveMirror);
    // 顶栏「有新版」徽标：左键→进设置更新区一步升级；右键→忽略此版本（发更新版本时自动重现）
    const ub = $("#up-badge");
    if (ub) {
      ub.addEventListener("click", () => openSettings("sec-update"));
      ub.addEventListener("contextmenu", (e) => {
        e.preventDefault();
        if (ub.dataset.latest) localStorage.setItem("localkb.updateDismissed", ub.dataset.latest);
        ub.hidden = true;
      });
    }
    // 「启动时自动检查新版本」开关（纯客户端偏好，存 localStorage；默认开）
    const ac = $("#up-autocheck");
    if (ac) {
      ac.checked = localStorage.getItem("localkb.autoUpdateCheck") !== "0";
      ac.addEventListener("change", () => {
        localStorage.setItem("localkb.autoUpdateCheck", ac.checked ? "1" : "0");
        if (!ac.checked) { const b = $("#up-badge"); if (b) b.hidden = true; }  // 关掉即隐藏当前徽标
      });
    }
  }

  // 恢复默认设置：清后端 settings 与本机偏好（外观配色回默认 terracotta），回填面板
  const _reset = $("#set-reset");
  if (_reset) _reset.addEventListener("click", async () => {
    if (!(await uiConfirm("将重置检索引擎为本地模式、来源评价学科为法学、检索内存释放时间为 10 分钟、外观恢复默认配色，并清空已保存的 API 密钥。已有文献索引不受影响。",
          { title: "恢复默认设置？", okText: "恢复默认", danger: true }))) return;
    try {
      await jpost("/setup/reset", {});
      try {
        localStorage.removeItem("localkb.cfg");
        localStorage.removeItem("localkb.ui");
      } catch (_) {}
      applyAppearance();
      refreshThemeDependentVisuals();
      loadEngine(); loadSac(); loadDiscipline(); loadRetrievalMemory();
      poll();
      flashToast("已恢复默认设置。");   // UX10：成功/失败都走应用内浮层
    } catch (e) { flashToast("恢复默认失败：" + (e.message || e)); }
  });

  // ── 专用浏览器设置：启动主页 + 允许 AI 助手后台静默拉起（默认关闭）──
  async function loadBrowserOptions() {
    const inp = $("#br-startup-page"), saveBtn = $("#br-startup-save"), clearBtn = $("#br-startup-clear");
    const allowCb = $("#br-allow-agent"), statusEl = $("#br-cfg-status"), msgEl = $("#br-opt-msg");
    if (!inp || !allowCb) return;
    if (msgEl) msgEl.textContent = "";
    try {
      const cfg = await jget("/browser/config");
      const unconfigured = cfg && cfg.configured === false;
      inp.value = (cfg && cfg.startup_page) || "";
      allowCb.checked = !!(cfg && cfg.allow_agent_launch);
      inp.disabled = unconfigured;
      if (saveBtn) saveBtn.disabled = unconfigured;
      if (clearBtn) clearBtn.disabled = unconfigured;
      allowCb.disabled = unconfigured;
      if (statusEl) {
        if (unconfigured) {
          statusEl.textContent = "尚未关联专用浏览器。请先点击顶栏「打开专用浏览器」完成首次绑定，再配置以下选项。";
        } else if (cfg && cfg.configured) {
          const exe = String(cfg.executable || "").toLowerCase().includes("msedge") ? "Edge" : "Chrome";
          const portTxt = cfg.port ? `端口 ${cfg.port}` : "已绑定";
          statusEl.textContent = `当前已关联独立 ${exe}（${portTxt}，${cfg.running ? "运行中" : "未运行"}）。以下选项保存后会跨升级保留。`;
        } else {
          statusEl.textContent = "用于网页核对、登录和 AI 助手协作的独立 Chrome / Edge 窗口，与日常浏览器资料隔离。";
        }
      }
      if (cfg && cfg.error && msgEl) msgEl.textContent = cfg.error;
    } catch (e) {
      inp.disabled = true;
      if (saveBtn) saveBtn.disabled = true;
      if (clearBtn) clearBtn.disabled = true;
      allowCb.disabled = true;
      if (msgEl) msgEl.textContent = "读取专用浏览器配置失败：" + (e.message || e);
    }
  }
  (function wireBrowserOptions() {
    const inp = $("#br-startup-page"), saveBtn = $("#br-startup-save"), clearBtn = $("#br-startup-clear");
    const allowCb = $("#br-allow-agent"), msgEl = $("#br-opt-msg");
    if (!inp || !allowCb) return;
    const saveStartup = async (val, cleared) => {
      if (saveBtn) saveBtn.disabled = true;
      if (clearBtn) clearBtn.disabled = true;
      if (msgEl) msgEl.textContent = cleared ? "正在清空…" : "正在保存…";
      try {
        const r = await jpost("/browser/options", { startup_page: val });
        const savedVal = (r && typeof r.startup_page === "string") ? r.startup_page : val;
        inp.value = savedVal;
        if (msgEl) msgEl.textContent = savedVal
          ? "已保存启动主页，下次打开专用浏览器时将自动打开该页面。"
          : "已清空启动主页，打开专用浏览器时不再自动打开指定页面。";
      } catch (e) {
        if (msgEl) msgEl.textContent = (cleared ? "清空失败：" : "保存失败：") + (e.message || e);
      } finally {
        if (saveBtn) saveBtn.disabled = false;
        if (clearBtn) clearBtn.disabled = false;
      }
    };
    if (saveBtn) saveBtn.addEventListener("click", () => saveStartup(inp.value.trim(), false));
    if (clearBtn) clearBtn.addEventListener("click", () => saveStartup("", true));
    inp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); saveStartup(inp.value.trim(), false); }
    });
    allowCb.addEventListener("change", async () => {
      const desired = allowCb.checked;
      allowCb.disabled = true;
      if (msgEl) msgEl.textContent = "正在保存…";
      try {
        const r = await jpost("/browser/options", { allow_agent_launch: desired });
        const saved = (r && typeof r.allow_agent_launch === "boolean") ? r.allow_agent_launch : desired;
        allowCb.checked = saved;
        if (msgEl) msgEl.textContent = saved
          ? "已开启：专用浏览器未运行时，允许 AI 助手按当前已绑定配置在后台静默拉起。"
          : "已关闭：专用浏览器未运行时仍须你手动点击顶栏按钮启动。";
      } catch (e) {
        allowCb.checked = !desired;
        if (msgEl) msgEl.textContent = "保存失败：" + (e.message || e);
      } finally {
        allowCb.disabled = false;
      }
    });
  })();

  // ── 小猪链接分流器（Browser Router）：HKCU 注册、原默认浏览器兜底、自定义扩展规则 ──
  let browserRouterRulesDirty = false;
  let _brRouterStatusSeq = 0;
  function renderBrowserRouterStatus(st, opts = {}) {
    const stateEl = $("#br-rt-state"), regEl = $("#br-rt-reg");
    const sysEl = $("#br-rt-sys"), fbEl = $("#br-rt-fallback");
    const enCb = $("#br-rt-enabled"), regBtn = $("#br-rt-register");
    const openSysBtn = $("#br-rt-open-sys"), unregBtn = $("#br-rt-unregister");
    const domTa = $("#br-rt-domains"), procTa = $("#br-rt-procs"), saveRulesBtn = $("#br-rt-rules-save");
    const msgEl = $("#br-rt-msg");
    if (!stateEl || !st) return;

    const unsupported = !st.supported;
    const missingExe = !st.exe_exists;
    if (regBtn) regBtn.disabled = unsupported || missingExe;
    if (openSysBtn) openSysBtn.disabled = unsupported;
    if (unregBtn) unregBtn.disabled = unsupported || (!st.registered && !st.config_exists);
    if (enCb) {
      enCb.checked = !!st.enabled;
      enCb.disabled = unsupported || (!st.registered && !st.fallback_command);
    }
    if (domTa) domTa.disabled = unsupported;
    if (procTa) procTa.disabled = unsupported;
    if (saveRulesBtn) saveRulesBtn.disabled = unsupported;

    stateEl.classList.remove("is-ok", "is-warn");
    if (unsupported) {
      stateEl.textContent = "当前系统不支持（仅 Windows 10/11 可用）";
    } else if (missingExe) {
      stateEl.textContent = "缺少分流器组件（piggy_router.exe 未就绪）";
      stateEl.classList.add("is-warn");
    } else if (st.active) {
      stateEl.textContent = `已生效（本机端口 ${st.server_port}；点击 PaperPiggy 跳转链直达目标窗口）`;
      stateEl.classList.add("is-ok");
    } else if (st.registered && st.system_default && st.system_default.is_self && !st.enabled) {
      stateEl.textContent = "已暂停分流（所有链接当前原样转发给原默认浏览器）";
      stateEl.classList.add("is-warn");
    } else if (st.registered) {
      stateEl.textContent = "已注册到当前用户，待你在 Windows「默认应用」中选为默认浏览器";
      stateEl.classList.add("is-warn");
    } else {
      stateEl.textContent = "未启用（当前全部链接由系统默认浏览器处理）";
    }

    if (regEl) {
      if (!st.registered) {
        regEl.textContent = "未注册（HKCU 无残留）";
      } else if (st.registered_path_matches) {
        regEl.textContent = "已注册（路径匹配当前实例）";
      } else {
        regEl.textContent = "已注册（指向其他目录，建议重新点击一键注册更新路径）";
      }
    }

    if (sysEl) {
      const sd = st.system_default || {};
      const name = sd.display_name || "未检测到";
      const pid = sd.prog_id ? `（${sd.prog_id}）` : "";
      sysEl.textContent = `${name}${pid}`;
    }

    if (fbEl) {
      const fbName = st.fallback_display_name || "尚未记录";
      const fbCmd = st.fallback_preview || st.fallback_command || "";
      fbEl.textContent = fbName;
      fbEl.title = fbCmd;
    }

    const rules = Array.isArray(st.rules) ? st.rules : [];
    const forceRules = !!(opts && opts.forceRules);
    if (forceRules || !browserRouterRulesDirty) {
      const domVal = rules.filter(r => r && r.type === "domain" && r.enabled !== false).map(r => r.value).join("\n");
      const procVal = rules.filter(r => r && r.type === "process" && r.enabled !== false).map(r => r.value).join("\n");
      if (domTa) {
        domTa.value = domVal;
        domTa.dataset.savedValue = domVal;
      }
      if (procTa) {
        procTa.value = procVal;
        procTa.dataset.savedValue = procVal;
      }
      browserRouterRulesDirty = false;
    }
    if (msgEl && st.config_error) {
      msgEl.textContent = st.config_error;
    }
  }

  async function loadBrowserRouterStatus(opts = {}) {
    const stateEl = $("#br-rt-state"), msgEl = $("#br-rt-msg");
    if (!stateEl) return;
    const seq = ++_brRouterStatusSeq;
    try {
      const st = await jget("/browser/router/status");
      if (seq !== _brRouterStatusSeq) return;
      renderBrowserRouterStatus(st, opts);
    } catch (e) {
      if (seq !== _brRouterStatusSeq) return;
      stateEl.textContent = "读取状态失败";
      if (msgEl) msgEl.textContent = "读取链接分流器状态失败：" + (e.message || e);
    }
  }

  (function wireBrowserRouter() {
    const regBtn = $("#br-rt-register"), openSysBtn = $("#br-rt-open-sys");
    const refreshBtn = $("#br-rt-refresh"), unregBtn = $("#br-rt-unregister");
    const enCb = $("#br-rt-enabled"), saveRulesBtn = $("#br-rt-rules-save");
    const domTa = $("#br-rt-domains"), procTa = $("#br-rt-procs");
    const msgEl = $("#br-rt-msg"), rulesMsgEl = $("#br-rt-rules-msg");
    if (!regBtn) return;

    regBtn.addEventListener("click", async () => {
      regBtn.disabled = true;
      if (msgEl) msgEl.textContent = "正在注册到当前用户并打开系统默认应用设置…";
      try {
        const r = await jpost("/browser/router/register", { open_settings: true });
        ++_brRouterStatusSeq;
        renderBrowserRouterStatus(r);
        if (msgEl) {
          msgEl.textContent = r.active
            ? "已完成注册并生效：PaperPiggy 跳转链将零中转直达目标窗口。"
            : "已注册并记住原默认浏览器。请在弹出的系统「默认应用」中选择「PaperPiggy 链接分流器」，然后点「刷新状态」。";
        }
      } catch (e) {
        if (msgEl) msgEl.textContent = "注册失败：" + (e.message || e);
      } finally {
        regBtn.disabled = false;
      }
    });

    if (openSysBtn) {
      openSysBtn.addEventListener("click", async () => {
        if (msgEl) msgEl.textContent = "正在打开 Windows「默认应用」设置…";
        try {
          await jpost("/browser/router/open-settings", {});
          if (msgEl) msgEl.textContent = "已打开系统「默认应用」设置，切完后回到本页会自动或手动刷新状态。";
        } catch (e) {
          if (msgEl) msgEl.textContent = "打开失败：" + (e.message || e);
        }
      });
    }

    if (refreshBtn) {
      refreshBtn.addEventListener("click", async () => {
        if (msgEl) msgEl.textContent = "正在刷新…";
        await loadBrowserRouterStatus();
        if (msgEl) msgEl.textContent = "状态已刷新。";
      });
    }

    if (unregBtn) {
      unregBtn.addEventListener("click", async () => {
        const ok = await uiConfirm(
          "停用并清理注册表将移除当前用户（HKCU）下的「PaperPiggy 链接分流器」注册项。若系统当前默认浏览器仍是分流器，系统会先提示你切回原默认浏览器。",
          { title: "停用并清理小猪链接分流器", okText: "继续停用" }
        );
        if (!ok) return;
        unregBtn.disabled = true;
        if (msgEl) msgEl.textContent = "正在停用并清理注册表…";
        try {
          const r = await jpost("/browser/router/unregister", { force: false });
          ++_brRouterStatusSeq;
          renderBrowserRouterStatus(r);
          if (msgEl) msgEl.textContent = "已停用并清理 HKCU 注册表项。";
        } catch (e) {
          const detail = e.message || String(e);
          if (msgEl) msgEl.textContent = detail;
          if (detail.includes("切回原浏览器")) {
            const goSys = await uiConfirm(
              detail + "\n\n是否现在打开 Windows「默认应用」设置以切回原默认浏览器？",
              { title: "请先切回原默认浏览器", okText: "打开系统设置", cancelText: "稍后再说" }
            );
            if (goSys) {
              try { await jpost("/browser/router/open-settings", {}); } catch (_) {}
            }
          }
          await loadBrowserRouterStatus();
        } finally {
          unregBtn.disabled = false;
        }
      });
    }

    if (enCb) {
      enCb.addEventListener("change", async () => {
        const desired = enCb.checked;
        enCb.disabled = true;
        if (msgEl) msgEl.textContent = "正在更新开关…";
        try {
          const r = await jpost("/browser/router/config", { enabled: desired });
          ++_brRouterStatusSeq;
          renderBrowserRouterStatus(r);
          if (msgEl) {
            msgEl.textContent = desired
              ? "已开启链接分流。"
              : "已暂停链接分流：当前所有链接会直接转发给原默认浏览器。";
          }
        } catch (e) {
          enCb.checked = !desired;
          if (msgEl) msgEl.textContent = "更新失败：" + (e.message || e);
        } finally {
          enCb.disabled = false;
        }
      });
    }

    const syncBrowserRouterDirty = () => {
      const domDirty = !!(domTa && domTa.value !== (domTa.dataset.savedValue || ""));
      const procDirty = !!(procTa && procTa.value !== (procTa.dataset.savedValue || ""));
      browserRouterRulesDirty = domDirty || procDirty;
    };
    if (domTa) domTa.addEventListener("input", syncBrowserRouterDirty);
    if (procTa) procTa.addEventListener("input", syncBrowserRouterDirty);

    if (saveRulesBtn) {
      saveRulesBtn.addEventListener("click", async () => {
        const domains = (domTa ? domTa.value : "").split(/\r?\n/).map(s => s.trim()).filter(Boolean);
        const procs = (procTa ? procTa.value : "").split(/\r?\n/).map(s => s.trim()).filter(Boolean);
        const rules = [
          ...domains.map(v => ({ type: "domain", value: v, enabled: true })),
          ...procs.map(v => ({ type: "process", value: v, enabled: true })),
        ];
        saveRulesBtn.disabled = true;
        if (rulesMsgEl) rulesMsgEl.textContent = "正在保存…";
        try {
          const r = await jpost("/browser/router/config", { rules });
          ++_brRouterStatusSeq;
          browserRouterRulesDirty = false;
          renderBrowserRouterStatus(r, { forceRules: true });
          if (rulesMsgEl) {
            rulesMsgEl.textContent = rules.length
              ? `已保存 ${rules.length} 条扩展分流规则，立即生效。`
              : "已清空扩展规则（仅拦截 PaperPiggy 跳转链）。";
          }
        } catch (e) {
          if (rulesMsgEl) rulesMsgEl.textContent = "保存失败：" + (e.message || e);
        } finally {
          saveRulesBtn.disabled = false;
        }
      });
    }

    // 用户从 Windows「默认应用」切回 PaperPiggy 设置窗口时自动刷新状态
    window.addEventListener("focus", () => {
      const modal = $("#settings-modal");
      if (modal && !modal.hidden) loadBrowserRouterStatus();
    });
  })();

  // 只有手动点击才显示浏览器；后台发现连接不会调用此入口。
  $("#btn-browser").addEventListener("click", async () => {
    const btn = $("#btn-browser");
    if (btn.disabled) return;
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    try {
      const result = await jpost("/browser/open", {});
      if (!result.ok) throw new Error(result.detail || result.error || "浏览器未能打开");
      if (!$("#settings-modal").hidden) loadBrowserOptions();
    } catch (e) {
      await uiNotice(e.message || String(e), { title: "专用浏览器未能打开" });
    } finally {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
    }
  });

  // ── 检索引擎（嵌入/重排）：设置里随时切换本地/API、改 key，不必重跑首启向导 ──
  function engApiVisible(be) { const box = $("#eng-api"); if (box) box.hidden = (be !== "api"); }
  async function loadEngine() {
    $("#eng-msg").textContent = "";
    // 回填高级项，避免保存设置时把用户明确配置过的兼容服务静默改回默认。
    $("#eng-base").value = "https://api.siliconflow.cn/v1";
    $("#eng-embed").value = ""; $("#eng-rerank").value = ""; $("#eng-key").value = "";
    let be = "local", keySet = false, last4 = "";
    try {
      const d = await jget("/setup/detect");
      be = d.backend === "api" ? "api" : "local"; keySet = !!d.api_key_set; last4 = d.api_key_last4 || "";
      $("#eng-base").value = d.api_base || "https://api.siliconflow.cn/v1";
      $("#eng-embed").value = d.api_embed_model === "BAAI/bge-m3" ? "" : (d.api_embed_model || "");
      $("#eng-rerank").value = d.api_rerank_model === "BAAI/bge-reranker-v2-m3" ? "" : (d.api_rerank_model || "");
      const adv = document.querySelector("#eng-api details.eng-custom");
      if (adv && !String($("#eng-base").value).toLowerCase().includes("siliconflow")) adv.open = true;
    } catch (e) {}
    const r = document.querySelector(`input[name=eng-backend][value=${be}]`); if (r) r.checked = true;
    // K3：已设置时用掩码占位「••••••1234（留空即保持不变）」，让用户知道填过；留空提交＝不改
    $("#eng-key").placeholder = keySet ? ((last4 ? maskKey(last4) + " " : "") + "已保存 Key，留空即保持不变") : "前往 cloud.siliconflow.cn 获取免费 Key";
    engApiVisible(be);
  }
  $$("input[name=eng-backend]").forEach((r) => r.addEventListener("change", () =>
    engApiVisible((document.querySelector("input[name=eng-backend]:checked") || {}).value || "local")));
  function engBody() {
    const be = (document.querySelector("input[name=eng-backend]:checked") || {}).value || "local";
    if (be !== "api") return { backend: "local" };
    const body = { backend: "api", base: $("#eng-base").value.trim() || "https://api.siliconflow.cn/v1" };
    const key = $("#eng-key").value.trim(); if (key) body.key = key;   // 留空＝不改，避免把已存的 key 清空
    const em = $("#eng-embed").value.trim(); if (em) body.embed_model = em;
    const rm = $("#eng-rerank").value.trim(); if (rm) body.rerank_model = rm;
    return body;
  }
  $("#eng-test").addEventListener("click", async () => {
    const msg = $("#eng-msg"), b = engBody();
    if (b.backend !== "api") { msg.className = "hint"; msg.textContent = "本地模式无需测试连接。"; return; }
    const btn = $("#eng-test"); btn.disabled = true; msg.className = "hint"; msg.textContent = "测试中…";
    try {
      const r = await jpost("/setup/test_api", { base: b.base, key: b.key, embed_model: b.embed_model, rerank_model: b.rerank_model });
      if (r && r.ok) { msg.className = "hint ok"; msg.textContent = `连接成功，向量维度 ${num(r.dim)}，延迟 ${num(r.latency_ms)}ms`; }
      // BF23：textContent 本身不解析 HTML，再套 esc() 会把 & < > 显示成 &amp; 等实体（双重转义）
      else { msg.className = "hint warn"; msg.textContent = "连接失败：" + ((r && r.msg) || "未知错误") + "。请确认该服务同时支持嵌入与重排；普通对话 API 不能使用。"; }
    } catch (e) { msg.className = "hint warn"; msg.textContent = "连接失败：" + e.message + "。请确认该服务同时支持嵌入与重排；普通对话 API 不能使用。"; }
    finally { btn.disabled = false; }
  });
  // 换引擎后旧向量不兼容 → 应用时强制重建索引，并显示「正在重建中」
  async function doRebuildIndex(msgEl, hadDeep) {
    if (msgEl) { msgEl.className = "hint"; msgEl.textContent = "正在重建索引（切换检索引擎后旧向量不兼容）…"; }
    try {
      const j = await jpost("/build", {});
      if (j && j.ok === false) { if (msgEl) { msgEl.className = "hint warn"; msgEl.textContent = "已有维护任务在运行，请稍后再点击「应用检索引擎」重建。"; } return; }
      poll();
      await new Promise((resolve) => {
        let tries = 0;
        const iv = setInterval(async () => {
          tries++;
          try {
            const s = await jget("/build/status");
            if (!s.running || tries > 240) {   // 6min 封顶，防后端卡 running 时 await 永不返回、按钮卡死
              clearInterval(iv);
              if (msgEl) {
                if (tries > 240) { msgEl.className = "hint"; msgEl.textContent = "索引仍在后台重建，可以关闭设置窗口，进度见顶部状态栏。"; }
                else if (s.cancelled) { msgEl.className = "hint warn"; msgEl.textContent = "重建已取消。"; }
                else if (s.rc && s.rc !== 0) { msgEl.className = "hint warn"; msgEl.textContent = "重建未成功（可能是 API Key 无效或账户余额不足），请检查检索引擎设置后重试。"; }
                else { msgEl.className = "hint ok"; msgEl.textContent = "题录索引已用新引擎重建完成。" + (hadDeep ? "已深索的正文向量需在「文献」页重新深索，以与新引擎保持一致。" : ""); }
              }
              poll(); if (dashLoaded) loadDashboard("silent"); resolve();
            } else if (msgEl) { msgEl.textContent = "正在重建索引… 可以关闭设置窗口，进度见顶部状态栏。"; }
          } catch (e) {
            clearInterval(iv);
            if (msgEl) { msgEl.className = "hint warn"; msgEl.textContent = "读取重建进度失败：" + (e.message || e); }
            resolve();
          }
        }, 1500);
      });
    } catch (e) { if (msgEl) { msgEl.className = "hint warn"; msgEl.textContent = "重建失败：" + (e.message || e); } }   // BF23：textContent 去 esc
  }
  $("#eng-save").addEventListener("click", async () => {
    const msg = $("#eng-msg"), btn = $("#eng-save"); btn.disabled = true;
    msg.className = "hint"; msg.textContent = "保存中…";
    try {
      const r = await jpost("/setup/backend", engBody());
      msg.className = "hint"; msg.textContent = "已应用检索引擎（" + (r.backend === "api" ? "API" : "本地") + "）。" + (r.warn ? "注意：" + r.warn + " " : "") + "开始重建索引…";
      await doRebuildIndex(msg, r.had_deep);   // had_deep>0 → 提示深索正文向量需重跑
    } catch (e) { msg.className = "hint warn"; msg.textContent = "保存失败：" + e.message; }   // BF23：textContent 去 esc
    finally { btn.disabled = false; }
  });

  // ── 检索摘要：生成方（Agent / PaperPiggy / 暂不）+ 自动生成的明确凭据来源 ──
  let sacKeyDirty = false, sacState = null;
  { const sk = $("#sac-key"); if (sk) sk.addEventListener("input", () => { sacKeyDirty = true; }); }
  function sacGen() { return (document.querySelector("input[name=sac-gen]:checked") || {}).value || "off"; }
  function sacSource() { return (document.querySelector("input[name=sac-source]:checked") || {}).value || "reuse"; }
  function applySacProvider(name, force) {
    const p = PROVIDERS[name] || PROVIDERS.custom;
    const baseRow = $("#sac-base-row");
    if (baseRow) baseRow.hidden = name !== "custom";
    if (force || !$("#sac-base").value.trim()) $("#sac-base").value = p.base || "";
    if (force || !$("#sac-model").value.trim()) $("#sac-model").value = p.model || "";
  }
  function syncSacPanels() {
    const gen = sacGen(), source = sacSource();
    $("#sac-server-options").hidden = gen !== "server";
    $("#sac-custom-fields").hidden = gen !== "server" || source !== "custom";
  }
  function renderSacStatus(s) {
    sacState = s || sacState || {};
    const gen = sacState.generator || sacGen(), source = sacState.source || sacSource();
    const el = $("#sac-status"), reuse = $("#sac-reuse-status");
    if (reuse) {
      reuse.className = "hint " + (sacState.reuse_ready ? "ok" : "warn");
      reuse.textContent = sacState.reuse_ready
        ? `已找到检索引擎的 SiliconFlow Key${sacState.reuse_key_last4 ? "（" + maskKey(sacState.reuse_key_last4) + "）" : ""}，将使用 ${sacState.reuse_model || "Qwen/Qwen2.5-7B-Instruct"}。`
        : "尚未找到可复用的 SiliconFlow Key。请先在“设置 → 检索 → 检索引擎”配置，或改选其他 AI 厂商。";
    }
    syncSacPanels();
    if (gen === "off") {
      el.className = "sac-status hint"; el.textContent = "已选择暂不生成：深索仍会正常完成，以后可随时补摘要。";
    } else if (gen === "agent") {
      el.className = "sac-status hint ok"; el.textContent = "交给 Agent：它会读正文、生成或修复摘要并重新嵌入，不调用 PaperPiggy 的摘要 API。";
    } else if (sacState.effective_ready) {
      el.className = "sac-status hint ok";
      el.textContent = source === "reuse"
        ? "PaperPiggy 自动生成：复用 SiliconFlow Key 和当前免费的简单模型。"
        : `PaperPiggy 自动生成：使用 ${PROVIDER_NAMES[sacState.provider] || sacState.provider || "其他 AI 厂商"} / ${sacState.model || "自选模型"}（费用由服务商收取）。`;
    } else {
      el.className = "sac-status hint warn";
      el.textContent = source === "reuse"
        ? "自动生成尚未就绪：缺少可复用的 SiliconFlow Key。"
        : "自动生成尚未就绪：请填写并测试所选 AI 厂商的 Key 和模型。";
    }
  }
  async function loadSac() {
    $("#sac-status").className = "sac-status hint";
    $("#sac-status").textContent = "";
    try {
      const s = await jget("/setup/sac");
      const gen = s.generator || (s.enabled ? "server" : "off");
      let source = s.source === "custom" ? "custom" : "reuse";
      const gr = document.querySelector(`input[name=sac-gen][value=${gen}]`); if (gr) gr.checked = true;
      const sr = document.querySelector(`input[name=sac-source][value=${source}]`); if (sr) sr.checked = true;
      let provider = s.provider || "deepseek";
      if (!PROVIDERS[provider] || provider === "siliconflow") provider = "custom";
      $("#sac-provider").value = provider;
      // 复用路径没有独立厂商配置；展开“其他厂商”时先给出所选厂商的正常默认值，
      // 避免把 SiliconFlow 的 Base URL 配上 DeepSeek 模型这一类混搭带进去。
      $("#sac-base").value = source === "custom" ? (s.base || PROVIDERS[provider].base || "") : (PROVIDERS[provider].base || "");
      $("#sac-model").value = source === "custom" ? (s.model || PROVIDERS[provider].model || "") : (PROVIDERS[provider].model || "");
      applySacProvider(provider, false);
      const last4 = s.key_last4 || "";
      $("#sac-key").value = "";
      sacKeyDirty = false;
      $("#sac-key").placeholder = s.key_set
        ? ((last4 ? maskKey(last4) + " " : "") + "已保存，留空不改")
        : "填写所选 AI 厂商的 Key";
      renderSacStatus(s);
    } catch (e) {
      $("#sac-status").className = "sac-status hint warn";
      $("#sac-status").textContent = "状态加载失败：" + e.message;
    }
  }
  $$("input[name=sac-gen]").forEach((radio) => radio.addEventListener("change", async () => {
    try {
      const r = await jpost("/setup/sac", { generator: sacGen() });
      renderSacStatus(r);
    } catch (e) {
      $("#sac-status").className = "sac-status hint warn";
      $("#sac-status").textContent = "保存失败：" + e.message;
    }
  }));
  $$("input[name=sac-source]").forEach((radio) => radio.addEventListener("change", async () => {
    syncSacPanels();
    try {
      const r = await jpost("/setup/sac", { generator: "server", source: sacSource() });
      renderSacStatus(r);
    } catch (e) { $("#sac-status").textContent = "保存失败：" + e.message; }
  }));
  $("#sac-provider").addEventListener("change", () => {
    applySacProvider($("#sac-provider").value, true);
    $("#sac-key").value = "";
    $("#sac-key").placeholder = "更换服务商后请填写新的 Key";
    sacKeyDirty = true;
  });
  $("#sac-custom-save").addEventListener("click", async () => {
    const msg = $("#sac-custom-msg"), provider = $("#sac-provider").value;
    const base = $("#sac-base").value.trim(), model = $("#sac-model").value.trim(), key = $("#sac-key").value.trim();
    if (!base || !model) { msg.className = "hint warn"; msg.textContent = "请填写 Base URL 和模型。"; return; }
    if (!key && (!sacState || !sacState.key_set || provider !== sacState.provider)) {
      msg.className = "hint warn"; msg.textContent = "请填写所选 AI 厂商的 API Key。"; return;
    }
    const body = { generator: "server", source: "custom", provider, base, model };
    if (sacKeyDirty) body.key = key;
    msg.className = "hint"; msg.textContent = "保存并测试中…（会调用 1 次所选模型）";
    try {
      const saved = await jpost("/setup/sac", body);
      const tested = await jpost("/setup/test_sac", {});
      if (tested && tested.ok) {
        msg.className = "hint ok"; msg.textContent = `测试成功，延迟 ${num(tested.latency_ms)}ms`;
      } else {
        msg.className = "hint warn"; msg.textContent = "测试失败：" + ((tested && tested.msg) || "未知错误");
      }
      renderSacStatus(saved);
      await loadSac();
    } catch (e) { msg.className = "hint warn"; msg.textContent = "保存或测试失败：" + e.message; }
  });

  // ── 错误日志（查看 / 复制 / 清空）──
  const errMsg = (t) => { $("#err-msg").textContent = t || ""; };
  $("#err-view").addEventListener("click", async () => {
    $("#err-panel").hidden = false;
    $("#err-text").value = "加载中…"; errMsg("");
    try {
      const r = await jget("/errors?n=200");
      $("#err-text").value = r.errors || "（暂无错误记录）";
      errMsg(r.lines ? `共 ${num(r.lines)} 行` : "");
    } catch (e) { $("#err-text").value = "加载失败：" + e.message; }
  });
  $("#err-copy").addEventListener("click", async () => {
    const txt = $("#err-text").value || "";
    try {
      await navigator.clipboard.writeText(txt);
      errMsg("已复制到剪贴板");
    } catch (e) {
      // 剪贴板 API 不可用时退化为选中，方便手动 Ctrl+C
      $("#err-text").focus(); $("#err-text").select();
      errMsg("已全选，请按 Ctrl+C 复制");
    }
  });
  $("#err-clear").addEventListener("click", async () => {
    try {
      await jpost("/errors/clear", {});
      $("#err-text").value = "（已清空）"; errMsg("已清空");
    } catch (e) { errMsg("清空失败：" + e.message); }
  });

  // 设置里的「深度索引」小节已删除（F67）：深索入口改由库总览深索卡 + 检索区深索邀请卡 + 浏览页选中深索承担。

  // ══════════════════════════════════════════
  //  手动更新知识库（点一次直接后台增量更新，进度走顶部状态条，不弹终端日志窗）
  // ══════════════════════════════════════════
  let manualUpdating = false;
  async function doManualUpdate() {
    if (manualUpdating) return;
    const btn = $("#btn-build");
    const oldHtml = btn.innerHTML, oldTitle = btn.title;
    const setBuildLabel = (txt) => {
      const lbl = btn.querySelector(".top-action-label");
      if (lbl) lbl.textContent = txt;
      else btn.innerHTML = `${ic("refresh")}<span class="top-action-label">${esc(txt)}</span>`;
      btn.title = txt;
    };
    const restore = () => { manualUpdating = false; btn.disabled = false; btn.innerHTML = oldHtml; btn.title = oldTitle; };
    manualUpdating = true; btn.disabled = true; setBuildLabel("更新中…");
    // UX6：更新前记一份篇数基线（total/deep），完成后对比告诉用户到底新增了几篇；取不到就退化为普通完成提示
    let baseTotal = null;
    try { const s0 = await jget("/stats"); baseTotal = ((s0 && s0.coverage) || {}).total; } catch (e) {}
    try {
      const j = await jpost("/build", {});
      // 忙时后端返回 {ok:false}，提示而非假装已开始
      if (j && j.ok === false) {
        setBuildLabel("暂不能更新");
        flashToast(j.msg || "已有维护任务在运行，请等它结束后再更新知识库。");
        setTimeout(restore, 2200);
        return;
      }
      poll();  // 顶部状态/进度条立刻接管
      let tries = 0;
      const iv = setInterval(async () => {
        tries++;
        try {
          const s = await jget("/build/status");
          if (!s.running || tries > 240) {   // 240×1.5s≈6min 封顶，防后端卡 running 时按钮永久禁用
            clearInterval(iv); restore();
            if (dashLoaded) loadDashboard("silent");
            if (browseLoaded) { browseLoaded = false; if (!$("#panel-browse").hidden) loadBrowse(); }
            poll();
            // UX6：真跑完（非超时封顶）才对比基线报结果——但先看构建是否成功，别把「余额0/子进程崩溃」误报成完成
            if (!s.running) {
              if (s.cancelled) { flashToast("更新已取消。"); }
              else if (s.rc && s.rc !== 0) { flashToast("更新未成功（可能是 API Key 无效、账户余额不足或建库进程异常），请检查设置后重试。"); }
              else {
                try {
                  const s1 = await jget("/stats");
                  const nowTotal = ((s1 && s1.coverage) || {}).total;
                  if (baseTotal != null && nowTotal != null) {
                    const diff = nowTotal - baseTotal;
                    flashToast(diff > 0 ? `更新完成：新增 ${num(diff)} 篇文献。` : "更新完成，没有新增文献。");
                  } else flashToast("更新完成");
                } catch (e) { flashToast("更新完成"); }
              }
              refreshUpgradeHealth().catch((e) => reportErr(e && e.message, "refresh upgrade health after build"));
            }
          }
        } catch (e) {
          clearInterval(iv); restore();
          flashToast("读取更新进度失败：" + (e.message || e));
        }
      }, 1500);
    } catch (e) {
      setBuildLabel("更新失败");
      flashToast("更新失败：" + (e.message || e));
      setTimeout(restore, 1800);
    }
  }
  $("#btn-build").addEventListener("click", doManualUpdate);

  // ══════════════════════════════════════════
  //  首启向导（Onboarding）
  // ══════════════════════════════════════════
  // backend: 引擎选择的临时态（local 默认；api 模式记录表单与「是否测通」）
  const WZ = { detect: null, step: 1, backend: "local", api: { base: "https://api.siliconflow.cn/v1", key: "", embed_model: "BAAI/bge-m3", rerank_model: "BAAI/bge-reranker-v2-m3" }, apiSaved: false, apiTested: false };
  function setStep(n) {
    WZ.step = n;
    $$(".wizard-steps li").forEach((li) => {
      const s = parseInt(li.dataset.step, 10);
      li.classList.toggle("active", s === n);
      li.classList.toggle("done", s < n);
    });
  }
  // 走到「进入知识库」即视为已引导：R16 用它避免空文件夹（无索引 manifest）每次重启重弹向导
  function closeWizard() { $("#wizard").hidden = true; try { localStorage.setItem("localkb.onboarded", "1"); } catch (e) {} }

  function renderStep1() {
    setStep(1);
    const d = WZ.detect || {};
    const row = (icOk, icMiss, k, val, okTxt, missTxt) => {
      const ok = !!val;
      return `<li><span class="ic">${ok ? icOk : icMiss}</span><span class="k">${k}</span>
        <span class="v ${ok ? "ok" : "miss"}">${ok ? esc(String(val)) : (missTxt || "未检测到")}</span></li>`;
    };
    const noZoteroHint = !d.zotero_dir
      ? `<div class="wz-note">未检测到 Zotero。可在第 3 步选择「文件夹模式」，直接放入 PDF、EPUB、DOCX、Markdown 或 TXT 文件建库。</div>` : "";
    $("#wizard-body").innerHTML =
      `<div class="wz-note">按下面 4 步完成初始配置，把现有文库建成可检索、可供 Agent 精读的本地知识库。先检查本机环境：</div>
      <ul class="wz-check">
        ${row(ic("folder"), ic("alert-triangle"), "Zotero 目录", d.zotero_dir, null, "未探测到（可用文件夹模式）")}
      </ul>
      ${noZoteroHint}
      <div class="wz-actions">
        <button class="primary" id="wz1-next">下一步 →</button>
      </div>`;
    $("#wz1-next").addEventListener("click", renderStep2);
  }

  // ── 第 2 步：选择检索引擎（本地 / API 二选一）──
  function renderStep2() {
    setStep(2);
    const a = WZ.api;
    const localSel = WZ.backend === "local";
    $("#wizard-body").innerHTML =
      `<div class="wz-engines">
        <label class="wz-engine ${localSel ? "sel" : ""}" data-be="local">
          <input type="radio" name="wz-backend" value="local" ${localSel ? "checked" : ""} />
          <div class="wz-engine-body">
            <div class="wz-engine-h">${ic("lock")} 本地模式</div>
            <div class="wz-engine-d">完全离线，文本不出本机；首次需下载约 900MB 模型，解压后占用约 1.2GB。</div>
          </div>
        </label>
        <label class="wz-engine ${localSel ? "" : "sel"}" data-be="api">
          <input type="radio" name="wz-backend" value="api" ${localSel ? "" : "checked"} />
          <div class="wz-engine-body">
            <div class="wz-engine-h">${ic("cloud")} SiliconFlow 云端检索 <span class="wz-badge-rec">推荐</span> <span class="wz-badge-save">当前免费</span></div>
            <div class="wz-engine-d">免下载本地模型，使用固定的 BGE 嵌入与重排模型检索。检索时需联网，待检索文本会发送至 SiliconFlow。</div>
          </div>
        </label>
      </div>
      <div id="wz-api-form" class="wz-api-form" ${localSel ? "hidden" : ""}>
        <div class="wz-note"><b>为什么这里指定 SiliconFlow？</b><br>
          检索引擎同时需要“嵌入”和“重排”两个模型；普通 AI 对话接口通常不提供这两项。
          PaperPiggy 已为 SiliconFlow 配好当前免费的 BGE 模型，只需填写 Key。DeepSeek、Kimi、OpenAI 等对话 Key 不能填在这里。</div>
        <div class="wz-field">
          <label>SiliconFlow API Key</label>
          <input id="wz-api-key" type="password" value="${esc(a.key)}" placeholder="${WZ.apiSaved ? "Key 已保存，留空即可" : "去 SiliconFlow 控制台创建 Key"}" />
        </div>
        <p class="wz-mini">${ic("arrow-right")} <a href="https://cloud.siliconflow.cn/account/ak" target="_blank" rel="noopener">打开 SiliconFlow 控制台创建 Key</a>。模型当前免费，但账户仍需保持可用；余额为 0 时平台可能拒绝请求。</p>
        <div class="wz-actions-inline">
          <button class="ghost2c" id="wz-api-test">测试嵌入与重排</button>
          <span id="wz-api-test-msg" class="wz-test-msg"></span>
        </div>
        <p class="wz-mini">建库后，「PaperPiggy 自动生成摘要」也可复用这个 Key（使用免费基础模型）；如需更强模型，可在设置中改选其他 AI 厂商。</p>
      </div>
      <div id="wz2-msg"></div>
      <div class="wz-actions">
        <button class="ghost2c wz-back" id="wz2-back">← 上一步</button>
        <button class="primary" id="wz2-next">下一步 →</button>
      </div>`;
    $("#wz2-back").addEventListener("click", renderStep1);

    // 单选切换：更新选中态 + 展开/收起 API 表单
    const syncBackend = () => {
      const be = $$("input[name=wz-backend]").length
        ? (document.querySelector("input[name=wz-backend]:checked") || {}).value || "local"
        : "local";
      WZ.backend = be;
      $$(".wz-engine").forEach((el) => el.classList.toggle("sel", el.dataset.be === be));
      $("#wz-api-form").hidden = be !== "api";
    };
    $$("input[name=wz-backend]").forEach((r) => r.addEventListener("change", syncBackend));
    // 表单输入回写 WZ.api；改动后视为「未测通」
    const readApiForm = () => {
      WZ.api.base = "https://api.siliconflow.cn/v1";
      WZ.api.key = $("#wz-api-key").value.trim();
      WZ.api.embed_model = "BAAI/bge-m3";
      WZ.api.rerank_model = "BAAI/bge-reranker-v2-m3";
    };
    ["#wz-api-key"].forEach((sel) => {
      const el = $(sel); if (el) el.addEventListener("input", () => { readApiForm(); WZ.apiTested = false; });
    });

    // 测试连接
    $("#wz-api-test").addEventListener("click", async () => {
      readApiForm();
      const btn = $("#wz-api-test"), msg = $("#wz-api-test-msg");
      if (!WZ.api.key && !WZ.apiSaved) { msg.className = "wz-test-msg err"; msg.textContent = "请先填 API Key"; return; }
      btn.disabled = true; msg.className = "wz-test-msg"; msg.textContent = "测试中…";
      try {
        const testBody = { base: WZ.api.base, embed_model: WZ.api.embed_model, rerank_model: WZ.api.rerank_model };
        if (WZ.api.key) testBody.key = WZ.api.key;
        const r = await jpost("/setup/test_api", testBody);
        if (r && r.ok) {
          WZ.apiTested = true;
          msg.className = "wz-test-msg ok";
          msg.textContent = `连接成功，向量维度 ${num(r.dim)}${r.rerank_ok === false ? "（重排未通过）" : ""}，延迟 ${num(r.latency_ms)}ms`;
        } else {
          WZ.apiTested = false;
          msg.className = "wz-test-msg err";
          msg.textContent = "连接失败：" + ((r && r.msg) || "未知错误");   // BF23：textContent 去 esc
        }
      } catch (e) {
        WZ.apiTested = false;
        msg.className = "wz-test-msg err";
        msg.textContent = "连接失败：" + e.message;   // BF23
      } finally { btn.disabled = false; }
    });

    // 下一步：提交后端选择；API 模式需已填并测通
    $("#wz2-next").addEventListener("click", async () => {
      syncBackend();
      $("#wz2-msg").innerHTML = "";
      if (WZ.backend === "api") {
        readApiForm();
        if (!WZ.api.key && !WZ.apiSaved) { $("#wz2-msg").innerHTML = `<div class="wz-err">请先填写 API Key，或选择本地模式。</div>`; return; }
        if (!WZ.apiTested) { $("#wz2-msg").innerHTML = `<div class="wz-err">请先点击「测试嵌入与重排」确认 Key 可用，再继续下一步。</div>`; return; }
      }
      const btn = $("#wz2-next"); btn.disabled = true;
      const body = WZ.backend === "api"
        ? { backend: "api", base: WZ.api.base, embed_model: WZ.api.embed_model, rerank_model: WZ.api.rerank_model }
        : { backend: "local" };
      if (WZ.backend === "api" && WZ.api.key) body.key = WZ.api.key;  // 留空保留已保存 Key
      try {
        const r = await jpost("/setup/backend", body);
        // 同步本地 detect 缓存，供第 1/4 步与后续判断
        WZ.apiSaved = !!(r && r.api_key_set);
        if (WZ.detect) { WZ.detect.backend = (r && r.backend) || WZ.backend; WZ.detect.api_key_set = WZ.apiSaved; }
        renderStep3();
      } catch (e) {
        $("#wz2-msg").innerHTML = `<div class="wz-err">保存失败：${esc(e.message)}</div>`;
        btn.disabled = false;
      }
    });
  }

  // ── 第 3 步：连接文库 ──
  // 第 3 步：选择文库来源（连接 Zotero / 文件夹模式）
  function renderStep3() {
    setStep(3);
    const d = WZ.detect || {};
    if (!WZ.srcChoice) WZ.srcChoice = d.zotero_detected ? "zotero" : "folder";
    const zSel = WZ.srcChoice === "zotero";
    $("#wizard-body").innerHTML =
      `<div class="wz-engines">
        <label class="wz-engine ${zSel ? "sel" : ""}" data-src="zotero">
          <!-- UX1：未检测到 Zotero 也允许选中——装在非默认路径的用户可手动填数据目录，不该被 disabled 卡死 -->
          <input type="radio" name="wz-src" value="zotero" ${zSel ? "checked" : ""} />
          <div class="wz-engine-body">
            <div class="wz-engine-h">${ic("link")} 连接 Zotero ${d.zotero_detected ? '<span class="wz-badge-rec">已检测到</span>' : '<span class="wz-badge-save">未检测到（可手动填目录）</span>'}</div>
            <div class="wz-engine-d">直接读取 Zotero 中的全部文献题录与收藏夹结构，不会修改你的 Zotero 数据。</div>
          </div>
        </label>
        <label class="wz-engine ${zSel ? "" : "sel"}" data-src="folder">
          <input type="radio" name="wz-src" value="folder" ${zSel ? "" : "checked"} />
          <div class="wz-engine-body">
            <div class="wz-engine-h">${ic("folder")} 文件夹模式 <span class="wz-badge-save">无需 Zotero</span></div>
            <div class="wz-engine-d">指定一个文件夹存放 PDF、EPUB、DOCX、Markdown 或 TXT，由 AI 自动提取题名、作者、年份和期刊等信息，适合不使用 Zotero 的场景。</div>
          </div>
        </label>
      </div>
      <div id="wz-src-body"></div>`;
    const sync = () => {
      WZ.srcChoice = (document.querySelector("input[name=wz-src]:checked") || {}).value || "folder";
      $$(".wz-engine").forEach((el) => el.classList.toggle("sel", el.dataset.src === WZ.srcChoice));
      WZ.srcChoice === "zotero" ? renderStep3Zotero() : renderStep3Folder();
    };
    $$("input[name=wz-src]").forEach((r) => r.addEventListener("change", sync));
    sync();
  }
  function renderStep3Zotero() {
    const d = WZ.detect || {};
    // UX1：未自动检测到时给一句明确指引——手填目录后照常走 /setup/connect（zotero_dir 会随请求提交）
    const noDetectNote = d.zotero_detected ? "" :
      `<div class="wz-note wz-note-warn">${ic("alert-triangle")} 未自动检测到 Zotero，请在下方填写数据目录（可在 Zotero「首选项 → 高级 → 文件和文件夹」中查看，目录内包含 zotero.sqlite）。</div>`;
    $("#wz-src-body").innerHTML = noDetectNote +
      `<div class="wz-field">
        <label>Zotero 数据目录（含 zotero.sqlite，留空自动探测）</label>
        <input id="wz-zdir" value="${esc(d.zotero_dir || "")}" placeholder="如 D:\\Zotero（留空则自动探测）" />
      </div>
      <div class="wz-note">连接后会读取 zotero.sqlite 中的全部文献条目（含不含全文附件的纯题录），<b>不会修改</b>原有 Zotero 数据。</div>
      <label class="sac-toggle" style="margin:6px 0"><input type="checkbox" id="wz-onlypdf" ${(WZ.detect && WZ.detect.import_only_pdf) ? "checked" : ""} />
        <span>只导入有全文附件的文献（支持 PDF、EPUB、DOCX、Markdown、TXT；没有这些附件的纯题录不进库；之后可在设置里改）</span></label>
      <div id="wz3c-msg"></div>
      <div class="wz-actions">
        <button class="ghost2c wz-back" id="wz3-back">← 上一步</button>
        <button class="primary" id="wz3-connect">连接文库</button>
      </div>`;
    $("#wz3-back").addEventListener("click", renderStep2);
    const _op = $("#wz-onlypdf");
    // F1：连接结果按「只导入有全文附件」勾选状态区分「全库总数 / 将实际入库数」。
    const zoteroConnectedMsg = (r, tail) => {
      const only = _op ? _op.checked : !!(WZ.detect && WZ.detect.import_only_pdf);
      const total = r.entries, wp = withFulltext(r);
      let s = `${ic("check-circle")} 已连接 Zotero，共 ${num(total)} 条文献`;
      if (only && wp != null) {
        const skip = (r.no_pdf != null) ? r.no_pdf : (total - wp);
        s += `，其中 <b>${num(wp)}</b> 条包含受支持的全文附件，将仅导入这些条目${skip > 0 ? `（其余 ${num(skip)} 条纯题录将跳过）` : ""}`;
      }
      return `<div class="wz-result">${s}。${tail}</div>`;
    };
    if (_op) _op.addEventListener("change", () => {
      jpost("/setup/import_only_pdf", { only_pdf: _op.checked }).catch(() => {});
      if (WZ.detect) WZ.detect.import_only_pdf = _op.checked;
      if (WZ.connected) $("#wz3c-msg").innerHTML = zoteroConnectedMsg(WZ.connected, "点「下一步」继续。");
    });
    $("#wz3-connect").addEventListener("click", async () => {
      const btn = $("#wz3-connect"); btn.disabled = true;
      $("#wz3c-msg").innerHTML = "";
      const zdir = $("#wz-zdir").value.trim();
      try {
        const r = await jpost("/setup/connect", zdir ? { zotero_dir: zdir } : {});
        WZ.connected = r; WZ.srcChoice = "zotero"; APP.source = "zotero";
        $("#wz3c-msg").innerHTML = zoteroConnectedMsg(r, "确认无误后点「下一步」。");
        const act = btn.parentNode;
        if (act) {
          act.innerHTML = `<button class="ghost2c wz-back" id="wz3-back2">← 上一步</button><button class="primary" id="wz3-next2">下一步：建立索引 →</button>`;
          $("#wz3-back2").addEventListener("click", renderStep2);
          $("#wz3-next2").addEventListener("click", renderStep4);
        }
      } catch (e) {
        $("#wz3c-msg").innerHTML = `<div class="wz-err">连接失败：${esc(e.message)}</div>`;
        btn.disabled = false;
      }
    });
    // 从后续步骤回退时：本会话已连过 Zotero → 直接恢复「下一步」态，免得重连
    if (WZ.connected) {
      $("#wz3c-msg").innerHTML = zoteroConnectedMsg(WZ.connected, "点「下一步」继续。");
      const cb0 = $("#wz3-connect"), act0 = cb0 && cb0.parentNode;
      if (act0) {
        act0.innerHTML = `<button class="ghost2c wz-back" id="wz3-back2">← 上一步</button><button class="primary" id="wz3-next2">下一步：建立索引 →</button>`;
        $("#wz3-back2").addEventListener("click", renderStep2);
        $("#wz3-next2").addEventListener("click", renderStep4);
      }
    }
  }
  async function renderStep3Folder() {
    // 只有当 launcher 进程注入了原生桥 pick_folder 时才显示「浏览…」；否则（浏览器回退）隐藏，避免死按钮。
    const nativePick = !!(typeof window !== "undefined" && window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder);
    // 建议默认目录：应用自己的数据目录旁 <HOME>/papers
    let def = WZ.folderDir || "";
    if (!def) { try { def = (await jget("/setup/folder_default")).default_dir || ""; } catch (e) {} }
    $("#wz-src-body").innerHTML =
      `<div class="wz-field">
        <label>知识库文件夹（PaperPiggy 会用它来放你的全文文件）</label>
        <div class="wz-folder-pick">
          <input id="wz-folder-dir" value="${esc(def)}" placeholder="如 D:\\我的论文库" />
          ${nativePick ? `<button class="ghost2c" id="wz-folder-browse">浏览…</button>` : ""}
        </div>
        <p class="wz-mini">默认使用上方应用目录。点击下方「打开全文文件夹」会自动创建并打开该目录，把文件放入即可。</p>
        <div class="wz-actions-inline">
          <button class="ghost2c" id="wz-folder-open">${ic("folder-open")} 打开全文文件夹</button>
          <span id="wz-folder-cnt" class="wz-test-msg"></span>
        </div>
      </div>
      <div id="wz-meta-dep"></div>
      <div id="wz3f-msg"></div>
      <div class="wz-actions">
        <button class="ghost2c wz-back" id="wz3-back">← 上一步</button>
        <button class="primary" id="wz3f-connect">建立文件夹库</button>
      </div>`;
    $("#wz3-back").addEventListener("click", renderStep2);
    const browse = $("#wz-folder-browse");
    if (browse) browse.addEventListener("click", async () => {
      // 目录选择器由 launcher 进程的 js_api 代理（原生窗口在那）；server 子进程里 create_file_dialog 恒失败。
      try {
        const dir = await window.pywebview.api.pick_folder();
        if (dir) $("#wz-folder-dir").value = dir;
      } catch (e) {}
    });
    // 打开文件夹：先把这个目录设为受管文件夹（创建）+ 在系统里打开 + 显示 PDF 数
    $("#wz-folder-open").addEventListener("click", async () => {
      const dir = $("#wz-folder-dir").value.trim();
      try {
        if (dir) await jpost("/setup/folder", { folder_dir: dir });
        const r = await jpost("/setup/open_folder", {});
        const cnt = $("#wz-folder-cnt");
        if (cnt) cnt.textContent = "已打开文件夹，放入受支持的全文文件后，回到这里点击「建立文件夹库」。";
      } catch (e) { const cnt = $("#wz-folder-cnt"); if (cnt) cnt.textContent = "打开失败：" + e.message; }
    });
    $("#wz3f-connect").addEventListener("click", async () => {
      const dir = $("#wz-folder-dir").value.trim();
      if (!dir) { $("#wz3f-msg").innerHTML = `<div class="wz-err">请先选择或填写一个文件夹。</div>`; return; }
      const btn = $("#wz3f-connect"); btn.disabled = true;
      try {
        const r = await jpost("/setup/connect", { source: "folder", folder_dir: dir });
        WZ.srcChoice = "folder"; WZ.folderDir = dir; WZ.folderConnected = r;
        APP.source = "folder"; APP.folderDir = dir; APP.srcLoaded = true; applySourceCopy();
        const n = num(r.entries || 0);
        $("#wz3f-msg").innerHTML = `<div class="wz-result">${ic("check-circle")} 已建立文件夹库，发现 ${n} 个受支持的全文文件${r.entries ? "" : "（空文件夹也可以继续，稍后把文件拖入窗口即可自动入库）"}。点击「下一步」继续。</div>`;
        const act = btn.parentNode;
        if (act) {
          act.innerHTML = `<button class="ghost2c wz-back" id="wz3f-back2">← 上一步</button><button class="primary" id="wz3f-next2">下一步：建立索引 →</button>`;
          $("#wz3f-back2").addEventListener("click", renderStep2);
          $("#wz3f-next2").addEventListener("click", renderStep4);
        }
      } catch (e) {
        $("#wz3f-msg").innerHTML = `<div class="wz-err">建立失败：${esc(e.message)}</div>`;
        btn.disabled = false;
      }
    });
    // 从后续步骤回退时：本会话已建过文件夹库 → 直接恢复「下一步」态
    if (WZ.folderConnected) {
      const n0 = num(WZ.folderConnected.entries || 0);
      $("#wz3f-msg").innerHTML = `<div class="wz-result">${ic("check-circle")} 已建立文件夹库，发现 ${n0} 个受支持的全文文件。点击「下一步」继续。</div>`;
      const cb1 = $("#wz3f-connect"), act1 = cb1 && cb1.parentNode;
      if (act1) {
        act1.innerHTML = `<button class="ghost2c wz-back" id="wz3f-back2">← 上一步</button><button class="primary" id="wz3f-next2">下一步：建立索引 →</button>`;
        $("#wz3f-back2").addEventListener("click", renderStep2);
        $("#wz3f-next2").addEventListener("click", renderStep4);
      }
    }
    renderMetaDep();
  }
  // 抽题录需 LLM Key 的三态引导
  function renderMetaDep() {
    const box = $("#wz-meta-dep"); if (!box) return;
    const hasKey = (WZ.backend === "api" && WZ.api.key) || (WZ.detect && WZ.detect.meta_ready) || APP.metaReady;
    if (hasKey) {
      box.innerHTML = `<div class="wz-note wz-note-ok">${ic("agent")} <b>题录抽取已就绪</b>：入库时将使用已配置的 API Key，自动从正文提取题名、作者、年份、期刊与摘要。</div>`;
      return;
    }
    box.innerHTML = `
      <div class="wz-note wz-note-warn">${ic("alert-triangle")} <b>建议配置一个 AI API Key</b><br>
        文件夹中的全文文件缺少结构化题录，需要由 AI 从正文提取题名、作者与期刊。推荐使用 <b>SiliconFlow（硅基流动）</b>，
        提供免费模型。不配置也可以入库，但条目只会显示文件名，会影响题录查找与分类效果。</div>
      <div class="wz-field"><label>API Key（SiliconFlow）</label>
        <input id="wz-meta-key" type="password" placeholder="去 https://cloud.siliconflow.cn/account/ak 领免费 key" /></div>
      <div class="wz-actions-inline">
        <button class="ghost2c" id="wz-meta-save">保存 Key</button>
        <span id="wz-meta-msg" class="wz-test-msg"></span>
      </div>
      <p class="wz-mini">也可以先跳过，后续在「设置」中补填，或交由 Agent 补全题录。</p>`;
    $("#wz-meta-save").addEventListener("click", async () => {
      const k = $("#wz-meta-key").value.trim(), msg = $("#wz-meta-msg");
      if (!k) { msg.className = "wz-test-msg err"; msg.textContent = "请先填 Key"; return; }
      try {
        await jpost("/setup/backend", { backend: WZ.backend, key: k });  // 只存 key，不改检索后端
        WZ.api.key = k; if (WZ.detect) WZ.detect.meta_ready = true; APP.metaReady = true;
        renderMetaDep();
      } catch (e) { msg.className = "wz-test-msg err"; msg.textContent = "保存失败：" + e.message; }   // BF23：textContent 去 esc
    });
  }

  // ── 第 4 步：准备检索引擎（仅本地模式需下载模型；API 模式直接就绪）──
  function renderStep4() {
    setStep(4);
    const readyHtml =
      `<div class="wz-note">${ic("check-circle")} 检索引擎已就绪（${WZ.backend === "api" ? "SiliconFlow 云端检索，无需本地模型" : "本地模型已就位"}），可直接进入下一步。</div>
      <div class="wz-actions">
        <button class="ghost2c wz-back" id="wz4-back">← 上一步</button>
        <button class="primary" id="wz4-next">下一步：建立索引 →</button>
      </div>`;
    $("#wizard-body").innerHTML = `<div id="wz4-inner"><div class="wz-note">正在检查检索引擎…</div></div>`;

    const bindReady = () => {
      $("#wz4-inner").innerHTML = readyHtml;
      $("#wz4-back").addEventListener("click", renderStep3);
      $("#wz4-next").addEventListener("click", renderStep5);
    };

    // API 模式无需本地模型，直接就绪
    if (WZ.backend === "api") { bindReady(); return; }

    // 本地模式：查模型是否就位
    (async () => {
      let st = null;
      try { st = await jget("/setup/models_status"); } catch (e) { st = null; }
      if (st && st.present) { bindReady(); return; }
      const missing = (st && st.missing) || [];
      $("#wz4-inner").innerHTML =
        `<div class="wz-note">本地模式首次需下载约 <b>900MB</b> 模型（解压后占用约 <b>1.2GB</b>）。完成后检索无需联网，文本留在本地。
          ${missing.length ? `<br><span class="wz-subtle">待下载：${esc(missing.join("、"))}</span>` : ""}</div>
        <div id="wz4-prog" class="wz-dl" hidden>
          <div class="wz-dl-head"><span id="wz4-dl-name">准备中…</span><span id="wz4-dl-pct">0%</span></div>
          <div class="hbar wz-dl-bar"><span class="track"><span id="wz4-dl-fill" class="fill" style="width:0%;background:var(--accent)"></span></span></div>
          <div id="wz4-dl-sub" class="wz-dl-sub"></div>
        </div>
        <div id="wz4-msg"></div>
        <div class="wz-actions">
          <button class="ghost2c wz-back" id="wz4-back">← 上一步</button>
          <button class="primary green" id="wz4-dl">开始下载</button>
        </div>`;
      $("#wz4-back").addEventListener("click", renderStep3);
      $("#wz4-dl").addEventListener("click", () => downloadModels());
    })();
  }

  // 本地模型下载：POST + SSE（fetch 流式读取 text/event-stream）
  const PHASE_TXT = { download: "下载", verify: "校验", extract: "解压" };
  async function downloadModels() {
    const btn = $("#wz4-dl"); if (btn) { btn.disabled = true; btn.textContent = "下载中…"; }
    const prog = $("#wz4-prog"); if (prog) prog.hidden = false;
    $("#wz4-msg").innerHTML = "";
    const nameEl = $("#wz4-dl-name"), pctEl = $("#wz4-dl-pct"), fillEl = $("#wz4-dl-fill"), subEl = $("#wz4-dl-sub");
    const mb = (b) => (Number(b || 0) / (1024 * 1024)).toFixed(1);

    const applyProgress = (j) => {
      const total = Number(j.total) || 0, dl = Number(j.done) || 0;
      const pct = total > 0 ? Math.max(0, Math.min(100, Math.round((dl / total) * 100))) : 0;
      const phase = PHASE_TXT[j.phase] || j.phase || "下载";
      if (nameEl) nameEl.textContent = `${phase}：${j.name || ""}`;   // BF23：textContent 去 esc
      if (pctEl) pctEl.textContent = pct + "%";
      if (fillEl) fillEl.style.width = pct + "%";
      if (subEl) subEl.textContent = total > 0 ? `${mb(dl)} / ${mb(total)} MB` : `${mb(dl)} MB`;
    };

    const done = (ok, msg) => {
      if (ok) {
        $("#wz4-msg").innerHTML = `<div class="wz-result">${ic("check-circle")} 下载完成</div>`;
        // 就绪：把「开始下载」换成「下一步」
        const actions = btn ? btn.parentNode : null;
        if (actions) actions.innerHTML = `<button class="primary" id="wz4-next">下一步：建立索引 →</button>`;
        $("#wz4-next").addEventListener("click", renderStep5);
        if (WZ.detect) { WZ.detect.models_local = true; WZ.detect.reranker_local = true; WZ.detect.models_ready = true; }
      } else {
        $("#wz4-msg").innerHTML = `<div class="wz-err">下载失败：${esc(msg || "未知错误")}</div>`;
        if (btn) { btn.disabled = false; btn.textContent = "重试下载"; }
      }
    };

    try {
      const resp = await fetch("/setup/download_models", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      });
      if (!resp.ok || !resp.body) { done(false, "HTTP " + resp.status); return; }
      const reader = resp.body.getReader(); const dec = new TextDecoder();
      let buf = "", finished = false;
      while (true) {
        const { value, done: rdDone } = await reader.read();
        if (rdDone) break;
        buf += dec.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf("\n\n")) >= 0) {
          const frame = buf.slice(0, idx); buf = buf.slice(idx + 2);
          // 取该帧内以 data: 开头的行；忽略 : keepalive 心跳与其它字段
          const dataLine = frame.split("\n").find((l) => l.startsWith("data:"));
          if (!dataLine) continue;
          const data = dataLine.slice(5).trim();
          if (data === "[DONE]") { finished = true; continue; }
          let j; try { j = JSON.parse(data); } catch (e) { continue; }
          if (j.final) { finished = true; done(!!j.ok, j.msg); }
          else applyProgress(j);
        }
      }
      // 流结束但没收到 final：视为异常（除非已明确 [DONE] 且此前 final 已处理）
      if (!finished) done(false, "连接中断，请重试");
    } catch (e) {
      done(false, e.message);
    }
  }

  // ── 第 5 步：即时索引（词法层）──
  function renderStep5() {
    setStep(4);
    const isFolder = WZ.srcChoice === "folder";
    const entries = WZ.connected ? WZ.connected.entries : (WZ.folderConnected ? WZ.folderConnected.entries : null);
    const emptyFolder = isFolder && (entries === 0);
    const note = isFolder
      ? (emptyFolder
          ? `<div class="wz-note">文件夹目前为空。可以先进入知识库，后续把全文文件拖入窗口即会自动入库；也可以先放入文件后再继续。</div>`
          : `<div class="wz-note">下一步将<b>逐篇提取全文文件的题录</b>（题名、作者、年份、期刊）并建立索引。
              因每篇需由 AI 读取正文，速度会比 Zotero 模式慢一些${entries != null ? `（共约 <b>${num(entries)}</b> 篇）` : ""}；任务在后台运行，完成后自动可搜。</div>`)
      : `<div class="wz-note">下一步将根据每篇的标题、摘要与关键词<b>建立基础题录索引</b>，完成后检索栏与库总览立即可用。${entries != null ? ` 待索引约 <b>${num(entries)}</b> 篇。` : ""}</div>`;
    const goLabel = emptyFolder ? "进入知识库 →" : (isFolder ? "开始建库（读取题录）" : "开始建立索引");
    $("#wizard-body").innerHTML =
      note +
      `<div id="wz5-msg"></div>
      <div class="wz-actions">
        <button class="ghost2c wz-back" id="wz5-back">← 上一步</button>
        <button class="primary green" id="wz5-go">${goLabel}</button>
      </div>`;
    $("#wz5-back").addEventListener("click", renderStep4);
    $("#wz5-go").addEventListener("click", async () => {
      const btn = $("#wz5-go");
      if (emptyFolder) { closeWizard(); poll(); maybeShowDropzone(); switchTab("browse"); return; }
      btn.disabled = true; btn.innerHTML = `<span class="wz-spin"></span>正在建库…`;
      $("#wz5-msg").innerHTML = "";
      try {
        if (isFolder) {
          // 文件夹模式：后台建库（含逐篇 LLM 抽题录），轮询进度；无 key 时用 _nokey 端点退文件名
          const ep = APP.metaReady ? "/index/folder_build" : "/index/folder_build_nokey";
          let r = await jpost(ep, {});
          // 先判 ok===false：need_key→退文件名重试；busy→已有构建在跑，提示重试并恢复按钮（别假报「已开始」）
          if (r && r.ok === false) {
            if (r.need_key) { r = await jpost("/index/folder_build_nokey", {}); }
            else {
              $("#wz5-msg").innerHTML = `<div class="wz-note">${esc(r.msg || "已有任务在跑，请稍后再试。")}</div>`;
              btn.disabled = false; btn.innerHTML = goLabel; return;
            }
          }
          if (r && r.ok === false) {   // nokey 仍忙
            $("#wz5-msg").innerHTML = `<div class="wz-note">${esc(r.msg || "已有任务在跑，请稍后再试。")}</div>`;
            btn.disabled = false; btn.innerHTML = goLabel; return;
          }
          $("#wz5-msg").innerHTML = `<div class="wz-result">${ic("zap")} 已开始后台建库并逐篇提取题录，进度见顶部状态栏。现在即可进入知识库，完成后自动可搜。</div>`;
          btn.outerHTML = `<button class="primary" id="wz5-enter">进入知识库 →</button>`;
          // C2：进入后强制重载库总览，刷掉冷启动残留的「统计加载失败」红字
          $("#wz5-enter").addEventListener("click", () => { closeWizard(); poll(); dashLoaded = false; loadDashboard("loud"); });
          poll();
          return;
        }
        const r = await jpost("/index/light", {});
        // BF9：/index/light 忙时返回 {ok:false,busy:true}——不能当成功渲染「已索引 0 篇」
        if (r && r.ok === false) {
          $("#wz5-msg").innerHTML = `<div class="wz-err">${esc(r.msg || "已有构建任务在跑，请稍后再试。")}</div>`;
          btn.disabled = false; btn.textContent = "重试";
          return;
        }
        const papers = r.meta_indexed != null ? r.meta_indexed : (r.total || 0);
        const wp = withFulltext(r);
        jpost("/index/semantic", {}).catch((e) => reportErr(e && e.message, "wizard auto-semantic"));
        $("#wz5-msg").innerHTML = `<div class="wz-result">${ic("check-circle")} 已索引 ${num(papers)} 篇（其中 ${num(wp)} 篇包含全文附件，可按需深索）<br><span class="wz-subtle">语义索引正在后台自动完善，现在即可进入使用。</span></div>`;
        btn.outerHTML = `<button class="primary" id="wz5-enter">进入知识库 →</button>`;
        // C2：进入后强制重载库总览，刷掉冷启动残留的失败态
        $("#wz5-enter").addEventListener("click", () => { closeWizard(); poll(); dashLoaded = false; loadDashboard("loud"); maybeDeepInvite(); });
      } catch (e) {
        $("#wz5-msg").innerHTML = `<div class="wz-err">建库失败：${esc(e.message)}</div>`;
        btn.disabled = false; btn.textContent = "重试";
      }
    });
  }

  // 主界面里的深索邀请卡（检索结果区顶部）
  // 触发前提：语义层已就绪（mode=full）且仍有未深索的 PDF。可用 force 绕过「以后再说」（供设置里再触发）。
  async function maybeDeepInvite(force) {
    if ($("#deep-invite")) return;
    if (!force && localStorage.getItem("localkb.deepDismissed") === "1") return;
    // 取最新状态（poll 可能还没跑过一轮）
    let st = lastIdxStatus;
    if (!st) { try { st = await jget("/index/status"); lastIdxStatus = st; } catch (e) { return; } }
    if (st.mode !== "full") return;                       // 语义层未就绪不弹
    const withPdf = withFulltext(st), deep = st.deep_done || 0, blocked = extractCounts(st).blocked;
    if (!(withPdf > 0 && (deep + blocked) < withPdf)) return;
    renderDeepInvite(deep, withPdf, st.building && st.stage === "deep", st);
  }
  function renderDeepInvite(deep, withPdf, alreadyBusy, st) {
    if ($("#deep-invite")) return;
    const card = document.createElement("div");
    card.id = "deep-invite";
    card.className = "deep-invite";
    card.innerHTML =
      `<div class="di-ic">${ic("file-text")}</div>
      <div class="di-txt"><b>深索全文以支持定位原文页码</b>
        <span>已深索 <b>${num(deep)}</b>/<b>${num(withPdf)}</b> 篇含全文附件的文献。可将剩余全文拆成可检索片段，任务在后台运行。${sacFrag(st)}</span></div>
      <div class="di-btns"><button class="go">深索全库</button><button class="later">以后再说</button></div>`;
    $("#results").parentNode.insertBefore(card, $("#results"));
    card.querySelector(".later").addEventListener("click", () => {
      localStorage.setItem("localkb.deepDismissed", "1"); card.remove();
    });
    const startDeep = async () => {
      const b = card.querySelector(".go"); b.disabled = true;
      const later = card.querySelector(".later"); if (later) later.style.display = "none";
      try {
        // C7：scope=all 时若后台忙，后端返回 {ok:false,busy:true}——此时不假装已开始，恢复按钮并提示
        const r = await jpost("/index/deep", { scope: "all" });
        if (r && r.ok === false) { b.textContent = "已有任务在运行，请稍后再试"; b.disabled = false; if (later) later.style.display = ""; return; }
        b.textContent = "后台深索中…（进度见顶部）";
        poll();  // 立刻拉一次，让顶部进度条接管显示
      } catch (e) { b.textContent = "启动失败：" + e.message; b.disabled = false; if (later) later.style.display = ""; }
    };
    card.querySelector(".go").addEventListener("click", startDeep);
    if (alreadyBusy) {  // 已在深索：直接显示后台态
      const b = card.querySelector(".go"); b.disabled = true; b.textContent = "后台深索中…（进度见顶部）";
      const later = card.querySelector(".later"); if (later) later.style.display = "none";
    }
  }
  // 兼容旧调用名
  function showDeepInvite() { maybeDeepInvite(); }

  async function maybeWizard() {
    try {
      const d = await jget("/setup/detect");
      WZ.detect = d;
      // 顺手写入数据源全局态（ensureSource 命中缓存），并初始化向导来源默认
      APP.source = d.source === "folder" ? "folder" : "zotero";
      APP.folderDir = d.folder_dir || ""; APP.metaReady = !!d.meta_ready; APP.srcLoaded = true;
      WZ.srcChoice = d.zotero_detected ? "zotero" : "folder";
      applySourceCopy();
      // 用后端当前后端选择初始化向导态（默认 local）
      if (d.backend === "api" || d.backend === "local") WZ.backend = d.backend;
      WZ.apiSaved = !!d.api_key_set;
      WZ.api.base = d.api_base || "https://api.siliconflow.cn/v1";
      WZ.api.embed_model = d.api_embed_model || "BAAI/bge-m3";
      WZ.api.rerank_model = d.api_rerank_model || "BAAI/bge-reranker-v2-m3";
      // R16：空文件夹进入后不建索引→无 manifest→d.indexed 恒 false 会每次重弹向导。
      // 用本机 onboarded 标记兜底：已走完向导的就不再弹，改走老用户回访路径。
      const onboarded = (() => { try { return localStorage.getItem("localkb.onboarded") === "1"; } catch (e) { return false; } })();
      if (!d.indexed && !onboarded) { $("#wizard").hidden = false; renderStep1(); }
      else { maybeDeepInvite(); maybeShowDropzone(); }  // 老用户回访：深索提示 + 文件夹空库 dropzone
    } catch (e) { /* 后端不可达时不弹向导，让状态 pill 提示 */ }
  }
  // ══════════════════════════════════════════
  //  文件夹模式：拖入 / 选择 PDF 入库
  // ══════════════════════════════════════════
  function openMetaKeyHelp() {
    // UX9：直达「检索 → 检索引擎」（Key 就填在这）。
    openSettings("sec-engine");
  }
  function fileToB64(file) {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result || "").split(",").pop());
      r.onerror = reject;
      r.readAsDataURL(file);
    });
  }
  function showIngestPanel(n) {
    $("#ingest-modal").hidden = false;
    $("#ingest-sub").textContent = APP.metaReady
      ? `正在入库 ${num(n)} 篇（复制文件并由 AI 提取题录）…`
      : "当前尚未配置 AI Key，本次将按文件名入库。配置完成后，新入库文献会自动补全题名、作者与年份。";
    $("#ingest-fill").style.width = "8%";
    $("#ingest-detail").textContent = "";
    $("#ingest-result").innerHTML = "";
    $("#ingest-close").hidden = true;
  }
  function finishIngest(r) {
    $("#ingest-fill").style.width = "100%";
    const failed = r.failed || [];
    let html = `<div class="wz-result">${ic("check-circle")} 新入库 ${num(r.added || 0)} 篇${r.skipped ? `（跳过重复 ${num(r.skipped)} 篇）` : ""}</div>`;
    if (failed.length) html += `<div class="wz-err">${ic("alert-triangle")} ${num(failed.length)} 篇未入库：` + failed.map((f) => `${esc(f.name)}（${esc(f.reason)}）`).join("、") + `</div>`;
    if (r.need_key) html += `<div class="ed-nokey">当前暂以文件名作为题录。<a class="ag-link" id="ing-gokey">配置 AI Key</a> 后，点击「手动更新知识库」即可自动补全。</div>`;
    $("#ingest-result").innerHTML = html;
    $("#ingest-detail").textContent = r.building ? "正在后台建立索引并提取题录，进度见顶部状态栏，完成后自动可搜。" : "";
    $("#ingest-close").hidden = false;
    const g = $("#ing-gokey"); if (g) g.addEventListener("click", openMetaKeyHelp);
    // W2：弹窗可能已被 Esc/遮罩收起（入库照常后台跑）——结果用浮层补告知，否则失败信息会被完全错过
    if ($("#ingest-modal").hidden) {
      flashToast(failed.length ? `入库完成：新增 ${num(r.added || 0)} 篇，${num(failed.length)} 篇未入库（重新拖入可看详情）`
                               : `入库完成：新增 ${num(r.added || 0)} 篇`);
    }
    // 收尾刷新
    browseLoaded = false; if (!$("#panel-browse").hidden) loadBrowse();
    if (dashLoaded) loadDashboard("silent");
    poll();
  }
  async function ingestFiles(fileList) {
    const files = Array.from(fileList || []).filter((f) => /\.(pdf|epub|docx|md|markdown|txt)$/i.test(f.name));
    if (!files.length) { flashToast("仅支持 PDF、EPUB、DOCX、Markdown 与 TXT 文件（不支持 HTML）。"); return; }
    showIngestPanel(files.length);
    try {
      const payload = { files: [] };
      for (let i = 0; i < files.length; i++) {
        payload.files.push({ name: files[i].name, content_b64: await fileToB64(files[i]) });
        $("#ingest-fill").style.width = Math.round(8 + (i + 1) / files.length * 40) + "%";
        $("#ingest-detail").textContent = `读取文件 ${i + 1}/${files.length}…`;
      }
      $("#ingest-detail").textContent = "上传并处理中…";
      const r = await jpost("/ingest/files", payload);
      finishIngest(r);
    } catch (e) {
      $("#ingest-result").innerHTML = `<div class="wz-err">入库失败：${esc(e.message)}</div>`;
      $("#ingest-close").hidden = false;
      if ($("#ingest-modal").hidden) flashToast("入库失败：" + (e.message || e));   // W2：弹窗已收起也要告知
    }
  }
  function initDragIngest() {
    let dragDepth = 0;
    const overlay = $("#drop-overlay");
    const isFileDrag = (e) => Array.from((e.dataTransfer && e.dataTransfer.types) || []).includes("Files");
    // B3：只要拖入的是文件，就无条件 preventDefault（阻止浏览器导航/打开文件），再按模式分支。
    window.addEventListener("dragenter", (e) => {
      if (!isFileDrag(e)) return;
      e.preventDefault();
      if (APP.source !== "folder") return;   // zotero 模式不弹入库遮罩
      dragDepth++; if (overlay) overlay.hidden = false;
    });
    window.addEventListener("dragover", (e) => {
      if (!isFileDrag(e)) return;
      e.preventDefault();                      // 无条件阻止导航（否则松手浏览器会打开该 PDF、离开应用）
      if (APP.source === "folder") e.dataTransfer.dropEffect = "copy";
      else e.dataTransfer.dropEffect = "none";
    });
    window.addEventListener("dragleave", (e) => {
      if (APP.source !== "folder") return;
      if (--dragDepth <= 0) { dragDepth = 0; if (overlay) overlay.hidden = true; }
    });
    window.addEventListener("drop", (e) => {
      if (!isFileDrag(e)) return;
      e.preventDefault(); dragDepth = 0; if (overlay) overlay.hidden = true;
      if (APP.source === "folder") { ingestFiles((e.dataTransfer && e.dataTransfer.files) || []); }
      else { flashToast("Zotero 模式不支持直接拖入文件。请在 Zotero 中添加受支持的全文附件后，点击顶栏「手动更新知识库」。"); }
    });
    // 文件选择器兜底（拖拽不生效时 100% 可用）
    const inp = $("#ingest-file-input");
    if (inp) inp.addEventListener("change", (e) => { ingestFiles(e.target.files); e.target.value = ""; });
    const edPick = $("#ed-pick"); if (edPick) edPick.addEventListener("click", () => inp && inp.click());
    const edKey = $("#ed-gokey"); if (edKey) edKey.addEventListener("click", openMetaKeyHelp);
    const ingClose = $("#ingest-close"); if (ingClose) ingClose.addEventListener("click", () => ($("#ingest-modal").hidden = true));
  }
  // 文件夹模式且空库：显示大号 dropzone（浏览列表顶部）
  async function maybeShowDropzone() {
    const dz = $("#empty-dropzone"); if (!dz) return;
    if (APP.source !== "folder") { dz.hidden = true; return; }
    let papers = 0;
    try { const h = await jget("/health"); papers = h.papers != null ? h.papers : (h.n || 0); } catch (e) {}
    dz.hidden = papers > 0;
    const nk = $("#ed-nokey"); if (nk) nk.hidden = !!APP.metaReady;
  }

  // ── 桌面无边框内嵌标题栏控制（仅 pywebview 原生窗口生效，浏览器访问自动隐藏）──
  let _desktopFrameWired = false;
  let _desktopFrameInitState = "idle";  // idle | pending | done
  function _pyApi() {
    return (typeof window !== "undefined" && window.pywebview && window.pywebview.api) || null;
  }
  function _setWinMaximized(flag) {
    const isMax = !!flag;
    document.documentElement.dataset.winMaximized = isMax ? "1" : "0";
    const maxBtn = $("#win-max");
    if (maxBtn) {
      const lbl = isMax ? "还原" : "最大化";
      maxBtn.setAttribute("aria-label", lbl);
      maxBtn.title = lbl;
    }
  }
  window.__ppSetWinMaximized = _setWinMaximized;

  function syncDesktopWindowTheme(theme) {
    const api = _pyApi();
    if (!api || typeof api.win_set_theme !== "function") return;
    try {
      const resolved = theme || document.documentElement.getAttribute("data-theme") || "light";
      const bg = getComputedStyle(document.documentElement).getPropertyValue("--bg").trim();
      api.win_set_theme(resolved, bg);
    } catch (_) {}
  }

  function _isDragSurfaceTarget(target) {
    if (!target || typeof target.closest !== "function") return false;
    if (target.closest("button, a, input, select, textarea, label, [role='button'], .win-controls, .brand-guide-tip")) {
      return false;
    }
    if (target.closest(".topbar, .ag-guide-head")) return true;
    // 启动遮罩与首启向导外层背景同样允许拖动/双击最大化；
    // .modal 遮罩绑定了 mousedown 点击即关闭，不能作为拖窗面以免与关弹窗冲突。
    if (target.id === "boot" || target.closest("#boot")) return true;
    if (target.id === "wizard") return true;
    return false;
  }

  function _wireDesktopFrameDom() {
    if (_desktopFrameWired) return;
    _desktopFrameWired = true;
    const minBtn = $("#win-min"), maxBtn = $("#win-max"), closeBtn = $("#win-close");
    if (minBtn) minBtn.addEventListener("click", () => {
      const api = _pyApi(); if (api && api.win_minimize) api.win_minimize();
    });
    if (maxBtn) maxBtn.addEventListener("click", () => {
      const api = _pyApi(); if (api && api.win_toggle_maximize) api.win_toggle_maximize();
    });
    if (closeBtn) closeBtn.addEventListener("click", () => {
      const api = _pyApi(); if (api && api.win_close) api.win_close();
    });
    $$(".win-resize-zone[data-win-resize]").forEach((zone) => {
      zone.addEventListener("mousedown", (e) => {
        if (e.button !== 0 || document.documentElement.dataset.desktopFrame !== "1") return;
        e.preventDefault();
        const api = _pyApi();
        if (api && api.win_start_resize) api.win_start_resize(zone.dataset.winResize || "n");
      });
    });
    let lastDownAt = 0, lastX = 0, lastY = 0;
    document.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || document.documentElement.dataset.desktopFrame !== "1") return;
      if (!_isDragSurfaceTarget(e.target)) return;
      e.preventDefault();
      const now = Date.now();
      const isDbl = (now - lastDownAt) < 500 && Math.hypot(e.screenX - lastX, e.screenY - lastY) < 8;
      const api = _pyApi();
      if (!api) return;
      if (isDbl) {
        lastDownAt = 0;
        if (api.win_toggle_maximize) api.win_toggle_maximize();
      } else {
        lastDownAt = now; lastX = e.screenX; lastY = e.screenY;
        if (api.win_start_drag) api.win_start_drag();
      }
    });
  }

  async function initDesktopFrame() {
    if (_desktopFrameInitState !== "idle") return;
    const api = _pyApi();
    if (!api || typeof api.desktop_frame_info !== "function") return;
    _desktopFrameInitState = "pending";
    try {
      const info = await api.desktop_frame_info();
      if (!info || !info.enabled) {
        _desktopFrameInitState = "idle";
        return;
      }
      _desktopFrameInitState = "done";
      document.documentElement.dataset.desktopFrame = "1";
      const controls = $("#win-controls");
      if (controls) controls.hidden = false;
      _setWinMaximized(!!info.maximized);
      _wireDesktopFrameDom();
      syncDesktopWindowTheme();
    } catch (_) {
      _desktopFrameInitState = "idle";
    }
  }
  window.addEventListener("pywebviewready", () => { initDesktopFrame(); });

  ensureSource().then(() => { initDragIngest(); maybeShowDropzone(); });
  initUiPrefs();
  loadDiscipline();
  maybeWizard();
  // 冷启动：默认页＝库总览，主动加载一次（懒加载此前只在点 tab 时触发；loadDashboard 只 GET /stats，无副作用）
  if (!dashLoaded) loadDashboard("loud");
  if (typeof window.ppHydrateIcons === "function") window.ppHydrateIcons();
  initDesktopFrame();
})();
