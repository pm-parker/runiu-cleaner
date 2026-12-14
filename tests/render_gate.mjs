#!/usr/bin/env node
// Render-gate for fpk/app/ui/index.html — the check that would have caught 1.1.1.
//
// 1.1.1 shipped a SyntaxError in the inline <script>. A SyntaxError kills the
// WHOLE script block, so the browser ran none of it and the static loading
// screen ("正在读取本机真实存储数据...") was never replaced. Every gate until then
// was API-level; nothing parsed the JS. node --check (precheck [D]) now covers
// the syntax half. This covers the runtime half: the script is evaluated in a
// vm context against a minimal DOM stub, `loadAudit()` is driven with a REAL
// /api/audit payload, and the test asserts the loading text is gone and the
// rendered views contain what a user should see. Also catches the "render()
// throws on a missing field" class, which looks identical to the user.
//
//   node tests/render_gate.mjs tests/fixtures/audit-prod.json
// Exit 0 = PASS, 1 = FAIL. No browser, no network, no deps.

import { readFileSync } from "node:fs";
import vm from "node:vm";

// Accepts: [ui] [audit] in any order; unrecognised args are ignored.
const args = process.argv.slice(2);
const pick = (re, fallback) => args.find((a) => re.test(a)) ?? fallback;
const uiPath = pick(/\.html$/, "fpk/app/ui/index.html");
const auditPath = pick(/\.json$/, "tests/fixtures/audit-prod.json");
const html = readFileSync(uiPath, "utf8");
const audit = JSON.parse(readFileSync(auditPath, "utf8"));
const m = html.match(/<script>([\s\S]*?)<\/script>/);
if (!m) { console.error("no inline <script> found"); process.exit(1); }
const src = m[1];

// ---- minimal DOM: enough for render() to build its views into #main-scroll
const makeEl = (tag) => ({
  tag, innerHTML: "", textContent: "", className: "", style: {}, children: [], dataset: {},
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
  appendChild(c) { this.children.push(c); return c; }, replaceChildren(...cs) { this.children = cs; },
  querySelector() { return null; }, querySelectorAll() { return []; },
  addEventListener() {}, removeEventListener() {}, focus() {}, blur() {}, click() {},
  get innerText() { return this.innerHTML.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim(); },
});
const els = {};
const document = {
  title: "", body: makeEl("body"), head: makeEl("head"),
  getElementById(id) { return els[id] ??= makeEl("div"); },
  querySelector() { return null; }, querySelectorAll() { return []; },
  createElement(t) { return makeEl(t); },
  addEventListener() {}, removeEventListener() {},
  documentElement: makeEl("html"),
};
const store = {};
const sandbox = {
  document, console,
  window: {}, location: { pathname: "/app/runiu-cleaner/" },   // gateway prefix, like prod
  navigator: { userAgent: "node" }, localStorage: { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = v; }, removeItem: (k) => { delete store[k]; } },
  setTimeout, clearTimeout, setInterval, clearTimeout, requestAnimationFrame: (f) => f(),
  DOMParser: class { parseFromString(s) { const b = makeEl("body"); b.innerHTML = s; return { body: b }; } },
  fetch: async (url, init) => {
    sandbox.__fetches.push({ url, init });
    if (url.includes("/api/audit")) return { ok: true, status: 200, json: async () => audit, headers: { get: () => "application/json" } };
    if (url.includes("/api/health")) return { ok: true, status: 200, json: async () => ({ ok: true, version: audit.version }) };
    return { ok: true, status: 200, json: async () => ({}), text: async () => "" };
  },
  __fetches: [], __errors: [],
};
sandbox.window = sandbox; sandbox.self = sandbox; sandbox.globalThis = sandbox;
vm.createContext(sandbox);

let failed = false;
const check = (ok, label, extra = "") => { console.log(`${ok ? "  ✓" : "  ✗"} ${label}${extra ? `\n      ${extra}` : ""}`); if (!ok) failed = true; };

console.log(`render gate: ${uiPath} against ${auditPath} (audit v${audit.version})`);

// ---- 1. the whole script must evaluate (a SyntaxError here == the 1.1.1 bug)
try {
  vm.runInContext(src, sandbox, { filename: "index.html<script>" });
  check(true, "inline script evaluates (no SyntaxError, top-level runs)");
} catch (e) {
  check(false, "inline script evaluates", `${e.name}: ${e.message}`);
  process.exit(1);
}

// ---- 2. the initial render replaces the static loading screen with... a loading screen
const main = document.getElementById("main-scroll");
const loadingText = "正在读取本机真实存储数据";
const hadLoading = main.innerHTML.includes(loadingText) || html.includes(loadingText);
check(hadLoading, "static loading screen is present before audit (expected)");

// ---- 3. drive loadAudit(false) with the real payload; wait for the fetch promise chain
const loadAudit = sandbox.loadAudit;
check(typeof loadAudit === "function", "loadAudit is a global function (onclick handlers need it)");
const hadErrBefore = sandbox.__errors.length;
try {
  await sandbox.loadAudit(false);
} catch (e) {
  sandbox.__errors.push(`${e.name}: ${e.message}`);
}
await new Promise((r) => setTimeout(r, 50));   // let any chained .then/render settle
const errs = sandbox.__errors.slice(hadErrBefore);

check(!main.innerHTML.includes(loadingText), "loading screen is gone after loadAudit()",
  main.innerHTML.includes(loadingText) ? `still renders: "${main.innerText.slice(0, 160)}"` : "");
check(errs.length === 0, "no runtime error thrown during loadAudit()/render()", errs.join("\n      "));

// ---- 4. what the user should actually see
const text = main.innerText;
for (const needle of ["空间总览", "Docker", "系统盘"]) {
  check(text.includes(needle), `view mentions "${needle}"`, `rendered: "${text.slice(0, 200)}"`);
}
const auditFetch = sandbox.__fetches.find((f) => f.url.includes("/api/audit"));
check(!!auditFetch && auditFetch.url.startsWith("/app/runiu-cleaner/api/audit"),
  "audit fetch goes through the gateway prefix (not the site root)", `fetched: ${auditFetch?.url}`);

// ---- 5. the Docker view: per-volume checkboxes, no "清理全部" master switch
try {
  const view = sandbox.renderDockerView ? sandbox.renderDockerView() : null;
  const kind = typeof view === "string" ? view : (view && view.innerHTML) || "";
  const volRows = (kind.match(/toggleDockerVolSel\('/g) || []).length;
  const hasMaster = /清理全部未挂载数据卷/.test(kind);
  check(volRows >= (audit.docker?.danglingVolumes?.length || 0), `each dangling volume has its own row (${volRows} rows / ${audit.docker?.danglingVolumes?.length} volumes)`);
  check(!hasMaster, "no \"清理全部未挂载数据卷\" master switch in the Docker view");
} catch (e) {
  check(false, "renderDockerView() runs", `${e.name}: ${e.message}`);
}

console.log(failed ? "\nFAIL" : "\nPASS");
process.exit(failed ? 1 : 0);
