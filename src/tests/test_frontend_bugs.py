# -*- coding: utf-8 -*-
"""前端 6 项修复行为测试（通过 Node.js vm 真实执行 src/web/app.js 对应代码段）。"""
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import check_guides as CG

APP_JS = SRC / "web" / "app.js"
INDEX_HTML = SRC / "web" / "index.html"


def _run_node(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [shutil.which("node"), "-", str(APP_JS)],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )


class FrontendStaticGuardTests(unittest.TestCase):
    def test_check_guides_rules_7_and_8_and_no_dead_overview_endpoint(self):
        js = APP_JS.read_text(encoding="utf-8")
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertEqual(CG._native_dialog_hits(js), [])
        self.assertEqual(CG._top_pinned_guide_note_hits(html), [])
        self.assertNotIn("/grading/overview", js)
        self.assertIn("/grading/catalogs", js)


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend behavior tests")
class FrontendSixBugfixesBehaviorTests(unittest.TestCase):
    def test_1_cross_space_skill_hide_never_clobbers_default(self):
        script = r'''
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");
const s1 = src.indexOf("  async function saveHiddenWorkflows(");
const e1 = src.indexOf("  function renderAgentTasks(", s1);
assert(s1 > 0 && e1 > s1);

const els = new Map();
const makeEl = () => ({
  hidden: false, className: "", innerHTML: "", title: "", dataset: {},
  attributes: {}, classList: { toggle() {} },
  setAttribute(k, v) { this.attributes[k] = v; },
  querySelectorAll() { return []; },
  addEventListener() {},
});
const $ = sel => { if (!els.has(sel)) els.set(sel, makeEl()); return els.get(sel); };
const posts = [];
let omitPrefsNext = false;
const ctx = {
  $, esc: s => String(s), ic: n => `<i:${n}>`, num: String,
  syncAgentExpandSection() {},
  normalizeWorkflowGroups: g => Array.isArray(g) ? g : [],
  cloneWorkflowGroups: g => JSON.parse(JSON.stringify(g || [])),
  copyAgentWorkflowName() {},
  openAgentWorkflow() {},
  flashToast() {},
  jget: async url => {
    if (omitPrefsNext) {
      return { workflows: [{ filename: "使用小猪浏览器.md", stem: "使用小猪浏览器", summary: "浏览器" }] };
    }
    return {
      workflows: [{ filename: "使用小猪浏览器.md", stem: "使用小猪浏览器", summary: "浏览器" }],
      hidden_workflows: ["综述.md"],
      workflow_groups: [{ id: "grp_1", name: "写作", workflows: ["使用小猪浏览器.md"], collapsed: false }],
    };
  },
  jpost: async (url, body) => { posts.push({ url, body }); return { ok: true, ui: body }; },
  agentActiveSpace: "tech",
  agentSkills: [{ filename: "使用小猪浏览器.md", stem: "使用小猪浏览器", summary: "浏览器" }],
  agentSkillsExpanded: true,
  agentSkillsHiddenOpen: false,
  agentHiddenWorkflows: ["综述.md"],
  agentWorkflowGroups: [{ id: "grp_1", name: "写作", workflows: ["使用小猪浏览器.md"], collapsed: false }],
  agentUngroupedCollapsed: false,
  _wfHideSeq: 0,
  _wfGroupSeq: 0,
  _wfSuppressClickUntil: 0,
  _wfGroupModalDraft: [],
  _wfGroupModalActiveId: "",
  _wfGroupModalFilter: "",
};
vm.createContext(ctx);
vm.runInContext(
  src.slice(s1, e1)
  + "\nthis.t = { saveHiddenWorkflows, saveWorkflowGroups, renderAgentSkills, loadAgentSkills, openWorkflowGroupsModal };",
  ctx
);
(async () => {
  // 1a. 非默认空间在 loadAgentSkills 完成前调用 renderAgentSkills：不得泄露 default 的分组和隐藏按钮
  ctx.agentActiveSpace = "tech";
  ctx.t.renderAgentSkills();
  assert(!$("#ag-skills").innerHTML.includes("ag-skill-hide"), "non-default space must not render hide button");
  assert(!$("#ag-skills").innerHTML.includes("ag-skill-group-edit"), "non-default space must not render default groups");
  $("#wf-groups-modal").hidden = true;
  ctx.t.openWorkflowGroupsModal("");
  assert.equal($("#wf-groups-modal").hidden, true, "openWorkflowGroupsModal must be blocked outside default");

  // 1b. 非默认空间加载技能后：不得抹掉内存中 default 的 hidden_workflows / workflow_groups
  await ctx.t.loadAgentSkills();
  assert(!$("#ag-skills").innerHTML.includes("ag-skill-hide"), "non-default space must not render hide button");
  assert.equal($("#ag-skills-hidden-toggle").hidden, true);
  assert.deepEqual(ctx.agentHiddenWorkflows, ["综述.md"], "visiting tech must not wipe default hidden_workflows in memory");
  assert.equal(ctx.agentWorkflowGroups.length, 1, "visiting tech must not wipe default workflow_groups in memory");

  // 直接调用 saveHiddenWorkflows / saveWorkflowGroups 在非默认空间必须被拦，不得 POST /setup/ui_prefs
  await ctx.t.saveHiddenWorkflows(["使用小猪浏览器.md"]);
  await ctx.t.saveHiddenWorkflows([]);
  const grpSaved = await ctx.t.saveWorkflowGroups([{ id: "g1", name: "G", workflows: [] }]);
  assert.equal(grpSaved, false);
  assert.equal(posts.length, 0, "must not clobber default hidden_workflows/workflow_groups from tech space");

  // 2. 切回 default 空间后，即使响应缺 hidden_workflows 字段，内存中的原隐藏项也保留不丢
  ctx.agentActiveSpace = "default";
  omitPrefsNext = true;
  await ctx.t.loadAgentSkills();
  assert.deepEqual(ctx.agentHiddenWorkflows, ["综述.md"]);
  assert($("#ag-skills").innerHTML.includes("ag-skill-hide"), "default space should render hide button");
  await ctx.t.saveHiddenWorkflows(["综述.md", "使用小猪浏览器.md"]);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, "/setup/ui_prefs");
  assert.deepEqual(posts[0].body.hidden_workflows, ["综述.md", "使用小猪浏览器.md"]);
  console.log("PASS_1");
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        res = _run_node(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS_1", res.stdout)

    def test_2_browser_router_dirty_textarea_not_clobbered_on_focus(self):
        script = r'''
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");
const s = src.indexOf("  let browserRouterRulesDirty = false;");
const e = src.indexOf('  // 只有手动点击才显示浏览器', s);
assert(s > 0 && e > s);

const els = new Map();
const makeEl = () => ({
  hidden: false, disabled: false, checked: false, value: "", textContent: "", title: "",
  dataset: {}, events: {},
  classList: { remove() {}, add() {} },
  addEventListener(k, fn) { (this.events[k] = this.events[k] || []).push(fn); },
});
const $ = sel => { if (!els.has(sel)) els.set(sel, makeEl()); return els.get(sel); };
const winEvents = {};
let serverRules = [
  { type: "domain", value: "cnki.net", enabled: true },
  { type: "process", value: "wechat.exe", enabled: true },
];
let statusVersion = 1;
const ctx = {
  $,
  window: { addEventListener(k, fn) { (winEvents[k] = winEvents[k] || []).push(fn); } },
  uiConfirm: async () => true,
  jget: async url => {
    assert.equal(url, "/browser/router/status");
    return {
      supported: true, exe_exists: true, active: true, enabled: true, registered: true,
      registered_path_matches: true, server_port: 8770 + statusVersion,
      system_default: { display_name: "PaperPiggy", prog_id: "PaperPiggyRouterURL", is_self: true },
      fallback_display_name: "Edge", fallback_command: "edge.exe",
      rules: serverRules,
    };
  },
  jpost: async (url, body) => {
    assert.equal(url, "/browser/router/config");
    serverRules = body.rules;
    return {
      supported: true, exe_exists: true, active: true, enabled: true, registered: true,
      registered_path_matches: true, server_port: 8770,
      system_default: { display_name: "PaperPiggy", prog_id: "PaperPiggyRouterURL", is_self: true },
      fallback_display_name: "Edge", fallback_command: "edge.exe",
      rules: serverRules,
    };
  },
};
vm.createContext(ctx);
vm.runInContext(
  src.slice(s, e) + "\nthis.t = { loadBrowserRouterStatus, renderBrowserRouterStatus };",
  ctx
);
(async () => {
  $("#settings-modal").hidden = false;
  await ctx.t.loadBrowserRouterStatus({ forceRules: true });
  assert.equal($("#br-rt-domains").value, "cnki.net");
  assert.equal($("#br-rt-procs").value, "wechat.exe");

  // 用户正在编辑扩展规则，尚未保存
  $("#br-rt-domains").value = "cnki.net\nexample.org";
  $("#br-rt-domains").events.input.forEach(fn => fn());

  // 切窗回来触发 window.focus 刷新状态
  statusVersion = 2;
  winEvents.focus.forEach(fn => fn());
  await new Promise(r => setImmediate(r));
  // 状态卡片已更新，但未保存的 textarea 编辑完好无损
  assert.match($("#br-rt-state").textContent, /8772/);
  assert.equal($("#br-rt-domains").value, "cnki.net\nexample.org");

  // 点击保存后，dirty 清零并同步服务端返回
  await $("#br-rt-rules-save").events.click[0]();
  assert.equal($("#br-rt-domains").value, "cnki.net\nexample.org");
  // 服务端变更后再次 focus 刷新，因为已保存(dirty=false)可正常同步
  serverRules = [{ type: "domain", value: "synced.example.com", enabled: true }];
  winEvents.focus.forEach(fn => fn());
  await new Promise(r => setImmediate(r));
  assert.equal($("#br-rt-domains").value, "synced.example.com");

  // 并发竞态测试：保存 POST 进行期间触发的慢速 GET，后返回时不得把刚保存的新值回写成旧值
  let resolveStaleGet = null;
  const origJget = ctx.jget;
  ctx.jget = async () => new Promise(r => {
    resolveStaleGet = () => r({
      supported: true, exe_exists: true, active: true, enabled: true, registered: true,
      registered_path_matches: true, server_port: 8770,
      system_default: { display_name: "PaperPiggy", prog_id: "PaperPiggyRouterURL", is_self: true },
      fallback_display_name: "Edge", fallback_command: "edge.exe",
      rules: [{ type: "domain", value: "stale-old.example.com", enabled: true }],
    });
  });
  $("#br-rt-domains").value = "fresh-new.example.com";
  $("#br-rt-domains").events.input.forEach(fn => fn());
  const pStale = ctx.t.loadBrowserRouterStatus();
  await $("#br-rt-rules-save").events.click[0]();
  assert.equal($("#br-rt-domains").value, "fresh-new.example.com");
  resolveStaleGet();
  await pStale;
  assert.equal($("#br-rt-domains").value, "fresh-new.example.com", "stale GET must not overwrite freshly saved rules");
  ctx.jget = origJget;
  console.log("PASS_2");
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        res = _run_node(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS_2", res.stdout)

    def test_3_ingest_files_calls_flash_toast_not_toast(self):
        script = r'''
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");
const s = src.indexOf("  async function ingestFiles(");
const e = src.indexOf("  function initDragIngest(", s);
assert(s > 0 && e > s);
const flashes = [];
const ctx = {
  flashToast: m => flashes.push(m),
  // 故意不定义 toast，确保不会回退调到旧 toast()
  showIngestPanel() { throw new Error("should not open panel"); },
};
vm.createContext(ctx);
vm.runInContext(src.slice(s, e) + "\nthis.ingestFiles = ingestFiles;", ctx);
(async () => {
  await ctx.ingestFiles([{ name: "page.html" }]);
  assert.equal(flashes.length, 1);
  assert.match(flashes[0], /仅支持/);
  console.log("PASS_3");
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        res = _run_node(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS_3", res.stdout)

    def test_4_load_dashboard_uses_grading_catalogs_fallback_not_404_overview(self):
        script = r'''
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");
const s = src.indexOf("  async function loadDashboard(");
const e = src.indexOf("  // ══════════════════════════════════════════\n  //  浏览", s);
assert(s > 0 && e > s);
const urls = [];
let rendered = null;
const ctx = {
  $: () => ({ innerHTML: "" }),
  esc: String,
  dashLoaded: false,
  jget: async url => {
    urls.push(url);
    if (url === "/stats") return { coverage: {}, grading_overview: {} };
    if (url === "/index/status") return { ok: true };
    if (url === "/grading/catalogs") {
      return {
        ok: true,
        frequency: "年度",
        last_checked: "2026-08-01",
        next_check: "2027-08-01",
        due: 0,
        catalogs: [{ catalog: "clsci", name: "CLSCI", edition: "2024" }],
      };
    }
    throw new Error("unexpected endpoint: " + url);
  },
  renderDashboard(d) { rendered = d; },
  updateExamplesFromStats() {},
};
vm.createContext(ctx);
vm.runInContext(src.slice(s, e) + "\nthis.loadDashboard = loadDashboard;", ctx);
(async () => {
  await ctx.loadDashboard();
  assert(!urls.includes("/grading/overview"), "must never call dead /grading/overview");
  assert(urls.includes("/grading/catalogs"), "must fall back to /grading/catalogs");
  assert.equal(rendered.grading_overview.catalog_editions.length, 1);
  assert.equal(rendered.grading_overview.catalog_summary.last_checked, "2026-08-01");
  console.log("PASS_4");
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        res = _run_node(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS_4", res.stdout)

    def test_5_wiki_editor_unsaved_changes_guard_uses_ui_confirm(self):
        script = r'''
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");
const s = src.indexOf("  function hasUnsavedWikiEdit(");
const e = src.indexOf("  let WK =", s);
assert(s > 0 && e > s);

const els = new Map();
const makeEl = () => ({
  hidden: false, value: "", dataset: {}, events: {},
  addEventListener(k, fn) { (this.events[k] = this.events[k] || []).push(fn); },
});
const $ = sel => { if (!els.has(sel)) els.set(sel, makeEl()); return els.get(sel); };
const confirms = [];
let confirmResult = false;
let editModeVal = true;
const ctx = {
  $,
  uiConfirm: async (msg, opts) => { confirms.push({ msg, opts }); return confirmResult; },
  setWikiEditMode(v) { editModeVal = !!v; $("#wiki-editor").hidden = !v; },
  activeWikiPage: null,
  wikiLoaded: false,
  jpost: async () => ({}),
  jget: async () => ({}),
  loadWikiList: async () => {},
  renderWiki() {},
  flashToast() {},
  openWikiReview() {},
  finishWikiReview() {},
  openWikiPage() {},
  discardWiki() {},
  doSearch() {},
};
vm.createContext(ctx);
vm.runInContext(src.slice(s, e) + "\nthis.t = { hasUnsavedWikiEdit, requestCloseWikiModal };", ctx);
(async () => {
  // 1. 编辑态有未保存改动，点取消 -> 弹窗保持打开、内容保留
  $("#wiki-modal").hidden = false;
  $("#wiki-editor").hidden = false;
  $("#wiki-edit-text").dataset.original = "原文内容";
  $("#wiki-edit-text").value = "用户刚改的未保存内容";
  assert.equal(ctx.t.hasUnsavedWikiEdit(), true);
  confirmResult = false;
  await ctx.t.requestCloseWikiModal();
  assert.equal(confirms.length, 1);
  assert.equal($("#wiki-modal").hidden, false);
  assert.equal($("#wiki-edit-text").value, "用户刚改的未保存内容");

  // 2. 点确认放弃 -> 弹窗关闭、退出编辑态、恢复原值
  confirmResult = true;
  await ctx.t.requestCloseWikiModal();
  assert.equal(confirms.length, 2);
  assert.equal($("#wiki-modal").hidden, true);
  assert.equal(editModeVal, false);
  assert.equal($("#wiki-edit-text").value, "原文内容");

  // 3. 无改动时直接关闭，不弹 uiConfirm
  $("#wiki-modal").hidden = false;
  $("#wiki-editor").hidden = false;
  $("#wiki-edit-text").value = "原文内容";
  await ctx.t.requestCloseWikiModal();
  assert.equal(confirms.length, 2);
  assert.equal($("#wiki-modal").hidden, true);
  console.log("PASS_5");
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        res = _run_node(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS_5", res.stdout)

    def test_5b_wiki_cancel_navigation_and_escape_with_ui_confirm(self):
        script = r'''
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");
const sDlg = src.indexOf("  const _uiDialogQueue = [];");
const eDlg = src.indexOf("  // 前端错误自动上报", sDlg);
const sEd = src.indexOf("  (function wireWikiEditor()");
const eEd = src.indexOf("  let WK =", sEd);
const sEsc = src.indexOf('  document.addEventListener("keydown", (e) => {\n    if (e.key !== "Escape")');
const eEsc = src.indexOf("  // ── F8：", sEsc);
assert(sDlg > 0 && eDlg > sDlg && sEd > 0 && eEd > sEd && sEsc > 0 && eEsc > sEsc);

const els = new Map();
const makeEl = () => ({
  hidden: true, value: "", textContent: "", className: "", disabled: false,
  dataset: {}, events: {}, isConnected: true,
  setAttribute() {}, focus() {},
  addEventListener(k, fn) { (this.events[k] = this.events[k] || []).push(fn); },
  removeEventListener(k, fn) {
    if (!this.events[k]) return;
    this.events[k] = this.events[k].filter(f => f !== fn);
  },
});
const $ = sel => { if (!els.has(sel)) els.set(sel, makeEl()); return els.get(sel); };
const docListeners = [];
const doc = {
  activeElement: null,
  addEventListener(k, fn, cap) { docListeners.push({ k, fn, cap: !!cap }); },
  removeEventListener(k, fn, cap) {
    const idx = docListeners.findIndex(x => x.k === k && x.fn === fn && x.cap === !!cap);
    if (idx >= 0) docListeners.splice(idx, 1);
  },
  dispatchEscape() {
    const ev = {
      key: "Escape", defaultPrevented: false, stopped: false, immediateStopped: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this.stopped = true; },
      stopImmediatePropagation() { this.immediateStopped = true; this.stopped = true; },
    };
    const snapshot = docListeners.slice();
    for (const l of snapshot.filter(x => x.cap)) {
      if (ev.immediateStopped) break;
      l.fn(ev);
    }
    if (!ev.stopped) {
      for (const l of snapshot.filter(x => !x.cap)) {
        if (ev.immediateStopped) break;
        l.fn(ev);
      }
    }
  },
};

let renderedPages = [];
let editModeVal = false;
const ctx = {
  $, document: doc, queueMicrotask, setTimeout: (fn) => { fn(); return 1; },
  setWikiEditMode(v) { editModeVal = !!v; $("#wiki-editor").hidden = !v; },
  activeWikiPage: null, wikiLoaded: false,
  jpost: async () => ({}),
  jget: async url => ({ id: url.split("/").pop(), markdown: "# ok" }),
  loadWikiList: async () => {},
  renderWiki(p) { renderedPages.push(p.id); },
  flashToast() {}, openWikiReview() {}, finishWikiReview() {},
  discardWiki() {}, doSearch() {}, ic: () => "",
};
vm.createContext(ctx);
vm.runInContext(
  src.slice(sDlg, eDlg) + "\n" + src.slice(sEd, eEd) + "\n" + src.slice(sEsc, eEsc)
  + "\nthis.t = { openWikiPage, hasUnsavedWikiEdit, requestCloseWikiModal };",
  ctx
);
(async () => {
  // 1. 打开 dirty wiki editor，按第一次 Escape 弹出 uiConfirm
  $("#wiki-modal").hidden = false;
  $("#wiki-editor").hidden = false;
  $("#wiki-edit-text").dataset.original = "原文";
  $("#wiki-edit-text").value = "未保存的修改";
  editModeVal = true;

  doc.dispatchEscape();
  await new Promise(r => setImmediate(r));
  assert.equal($("#confirm-modal").hidden, false, "1st Escape must open uiConfirm");
  assert.equal($("#wiki-modal").hidden, false, "wiki-modal must stay open while confirming");

  // 2. 在 uiConfirm 打开时按第二次 Escape：只能关掉 uiConfirm，必须保留 wiki-modal 和未保存内容！
  doc.dispatchEscape();
  await new Promise(r => setImmediate(r));
  assert.equal($("#confirm-modal").hidden, true, "2nd Escape must dismiss uiConfirm");
  assert.equal($("#wiki-modal").hidden, false, "wiki-modal must remain open after dismissing confirm with Escape");
  assert.equal($("#wiki-edit-text").value, "未保存的修改");

  // 3. 点 #wiki-edit-cancel（dirty）：弹出 uiConfirm；点取消则保持编辑态，点确定则放弃修改退出编辑态
  const pCancel1 = $("#wiki-edit-cancel").events.click[0]();
  await new Promise(r => setImmediate(r));
  assert.equal($("#confirm-modal").hidden, false);
  $("#confirm-cancel").events.click[0]();
  await pCancel1;
  assert.equal(editModeVal, true);
  assert.equal($("#wiki-edit-text").value, "未保存的修改");

  // 4. 在编辑态调用 openWikiPage 切去别的综述页：同样弹 uiConfirm，点取消不切换
  const pNav = ctx.t.openWikiPage("other-page");
  await new Promise(r => setImmediate(r));
  assert.equal($("#confirm-modal").hidden, false);
  $("#confirm-cancel").events.click[0]();
  await pNav;
  assert.equal(renderedPages.length, 0);

  // 5. 点 #wiki-edit-cancel 后点确定：恢复原文、退出编辑态
  const pCancel2 = $("#wiki-edit-cancel").events.click[0]();
  await new Promise(r => setImmediate(r));
  $("#confirm-ok").events.click[0]();
  await pCancel2;
  assert.equal(editModeVal, false);
  assert.equal($("#wiki-edit-text").value, "原文");
  console.log("PASS_5B");
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        res = _run_node(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS_5B", res.stdout)

    def test_6_background_tab_polling_skips_when_hidden(self):
        script = r'''
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");
const s = src.indexOf("  const BK_HEADER =");
const e = src.indexOf("  function wireBackup2()", s);
assert(s > 0 && e > s);
const els = new Map();
const $ = sel => {
  if (!els.has(sel)) els.set(sel, {
    hidden: false, textContent: "", title: "", dataset: {}, events: {},
    setAttribute() {}, addEventListener(k, fn) { this.events[k] = fn; },
  });
  return els.get(sel);
};
const intervals = [], visListeners = [];
let fetches = 0;
const ctx = {
  BK2: { kind: "paperpiggy", dirty: false },
  $, AbortController,
  document: { hidden: false, addEventListener(k, fn) { if (k === "visibilitychange") visListeners.push(fn); } },
  bk2Name: String, bk2When: String, bk2Error: String, flashToast() {},
  uiConfirm: async () => false, openSettings() {}, loadBackup: async () => {},
  fetch: async () => { fetches++; return { ok: true, json: async () => ({ ok: true, jobs: [] }) }; },
  setTimeout: () => 1, clearTimeout() {},
  setInterval(fn, ms) { intervals.push({ fn, ms }); },
};
vm.createContext(ctx);
vm.runInContext(src.slice(s, e) + "\nthis.wireBackupHeader = wireBackupHeader;", ctx);
(async () => {
  ctx.wireBackupHeader();
  await new Promise(r => setImmediate(r));
  const afterInit = fetches;
  assert.equal(intervals.length, 1);
  assert.equal(intervals[0].ms, 20000);

  // 后台标签页时定时器触发不得发请求
  ctx.document.hidden = true;
  intervals[0].fn();
  await new Promise(r => setImmediate(r));
  assert.equal(fetches, afterInit);

  // 回到前台触发 visibilitychange 及定时器可正常请求
  ctx.document.hidden = false;
  visListeners.forEach(fn => fn());
  await new Promise(r => setImmediate(r));
  assert.equal(fetches, afterInit + 1);
  intervals[0].fn();
  await new Promise(r => setImmediate(r));
  assert.equal(fetches, afterInit + 2);
  console.log("PASS_6");
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        res = _run_node(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS_6", res.stdout)


if __name__ == "__main__":
    unittest.main()
