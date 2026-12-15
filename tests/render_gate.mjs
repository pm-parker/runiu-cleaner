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
  appendChild(c) { this.children.push(c); return c; },
  // replaceChildren keeps innerHTML in sync so the innerText getter (and
  // the "loading screen gone" check) still see what was rendered — real
  // DOM derives innerText from children; the stub derives it from innerHTML.
  replaceChildren(...cs) { this.children = cs; this.innerHTML = cs.map((c) => c.outerHTML ?? String(c)).join(""); },
  get outerHTML() { return `<${this.tag}>${this.innerHTML}</${this.tag}>`; },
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
  // DOMParser stub: real parseFromString returns a Document whose .body has
  // .childNodes. Callers spread those into replaceChildren(), so expose it.
  // DOMParser stub: real parseFromString parses the markup into element
  // children; callers spread body.childNodes into replaceChildren(). The stub
  // wraps top-level elements via a tiny tag-splitting parser so outerHTML /
  // innerText keep working downstream.
  DOMParser: class {
    parseFromString(s) {
      const b = makeEl("body");
      b.innerHTML = s;
      const inner = s.replace(/^<body>/, "").replace(/<\/body>$/, "");
      const parts = inner.match(/<[a-zA-Z][\s\S]*$/) ? inner.split(/(?=<[a-zA-Z][^>]*(?:\/>)|(?=<[a-zA-Z]))/) : [inner];
      b.children = parts.filter(Boolean).map((frag) => {
        const el = makeEl((frag.match(/^<([a-zA-Z]+)/) || [, "div"])[1]);
        el.innerHTML = frag;
        return el;
      });
      b.childNodes = b.children;
      return { body: b };
    }
  },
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
sandbox.__ctx = sandbox;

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

// ---- 6. tri-state honesty: "cannot measure" must never render as a number
// The prod fixture is the lucky case (docker available, btrfs). Build the
// unlucky cases from it: docker present but no permission, an ext4 volume,
// unreadable trash. Each must render a REASON, never "0 B"/"不足 1 MB"/"无".
const prodText = text;   // main-scroll before the blind render overwrites it
// 快照独占空间 is a KPI on the 空间透视 page (renderAnalyzeView) under a
// VOLUME tab, not the default 'sys' tab, so select vol1 first and read it from
// that renderer's output rather than main-scroll.
const withVolTab = (sb, fn) => { try { sb.setAnalyzeDisk(audit.volumes[0].id); } catch { /* ignore */ } return String(fn()); };
// Grab from the label up to the next closing kpi div, so markup between label
// and value cannot cut the match short.
const kpiAfter = (s, label) => (s.match(new RegExp(label + "</div><div class=\"kpi-v\"[^>]*>([^<]*)<")) || ["", ""])[1];
const BLIND = {
  docker: { available: false, reason: "noperm" },
  trashMeasurable: false,
  volumes: audit.volumes.map((v) => ({ ...v, fstype: "ext4", snapshotMeasurable: false, trashMeasurable: false, folders: [],
    detailReason: "ext4 存储池无配额统计，且列出存储空间根目录需要 root 权限" })),
};
const blindAudit = { ...audit, ...BLIND };
const renderWith = async (payload) => {
  const s = { ...sandbox, __fetches: [], __errors: [] };
  s.fetch = (url) => ({ ok: true, status: 200, json: async () => (url.includes("/api/audit") ? payload : {}), headers: { get: () => "application/json" } });
  vm.createContext(s);
  s.__ctx = s;
  vm.runInContext(src, s, { filename: "index.html<script>" });
  await s.loadAudit(false);
  await new Promise((r) => setTimeout(r, 30));
  return { text: document.getElementById("main-scroll").innerText, errs: s.__errors, sandbox: s };
};
try {
  const { text, errs, sandbox: blind } = await renderWith(blindAudit);
  check(errs.length === 0, "blind audit: no runtime error", errs.join("\n      "));
  check(!/回收站共占 0 B/.test(text), "blind audit: trash is NOT reported as \"共占 0 B\"");
  check(/回收站占用无法测量/.test(text), "blind audit: trash says 无法测量");
  check(/没有查看权限|暂无 Docker 清理权限|暂不可清理/.test(text) && !/无待清理的系统安全项/.test(text),
    "blind audit: docker noperm is explained honestly and the green \"无待清理\" pill is gone",
    `rendered: "${text.slice(0, 240)}"`);
  check(!/未检测到运行中的 Docker 服务/.test(text), "blind audit: no \"未检测到运行中的 Docker 服务\" (sends users to restart Docker for nothing)");
  // volume KPI + docker view under the blind payload
  const volKpi = blind.renderAnalyzeView ? withVolTab(blind, blind.renderAnalyzeView) : "";
  const dkView = blind.renderDockerView ? String(blind.renderDockerView()) : "";
  check(/不适用|无法测量/.test(volKpi) && !/不足 1 MB/.test(volKpi), "ext4 volume: snapshot KPI says 不适用/无法测量, never 不足 1 MB");
  check(/没有查看权限|只能查看|不能清理/.test(dkView), "docker view (noperm): honest outcome wording, no group mechanics");
} catch (e) {
  check(false, "blind audit render runs", `${e.name}: ${e.message}`);
}
// The prod fixture IS the blind case for a package user: qgroups unreadable
// (foldersSource '') and trash unlistable, so snapshotBytes/trashBytes are
// structurally 0. The old UI rendered that as "不足 1 MB" and "共占 0 B"; the
// honest render must show 无法测量 for both, and the fixture must carry the
// measurable flags the server now emits (guard against an old fixture too).
check(audit.volumes.every((v) => v.snapshotMeasurable === false && v.trashMeasurable === false),
  "prod fixture carries snapshotMeasurable/trashMeasurable (update fixture from /api/audit if missing)");
// 快照独占空间 is a KPI on the 空间透视 page (renderAnalyzeView) under a
// VOLUME tab, not the default 'sys' tab, so select vol1 first and read it from
// that renderer's output rather than main-scroll.
const prodVols = sandbox.renderAnalyzeView ? withVolTab(sandbox, sandbox.renderAnalyzeView) : "";
const prodSnap = "快照独占空间=" + kpiAfter(prodVols, "快照独占空间");
check(!/不足 1 MB/.test(prodVols), "prod audit: unmeasured snapshot is NOT reported as 不足 1 MB");
check(/无法测量/.test(prodSnap), "prod audit: unmeasured snapshot says 无法测量", prodSnap);
check(!/回收站共占 0 B/.test(prodText) && /回收站占用无法测量/.test(prodText), "prod audit: unmeasured trash says 无法测量",
  (prodText.match(/回收站[^\n]{0,40}/) || [""])[0]);

// ---- 7. the opposite over-correction: when it IS measurable, show the number
// Re-run against the measurable twin (qgroup readable, trash listable). If this
// fails the fix went too far and the app says "cannot measure" about everything.
const measPath = auditPath.replace(/audit-prod\.json$/, "audit-measurable.json");
let meas = null;
try { meas = JSON.parse(readFileSync(measPath, "utf8")); } catch { /* optional */ }
if (!meas) {
  console.log("  ~ measurable twin fixture not found, skipping");
} else {
  try {
    const { text: mt, errs: merr, sandbox: ms } = await renderWith(meas);
    check(merr.length === 0, "measurable audit: no runtime error", merr.join("\n      "));
    const mVols = ms.renderAnalyzeView ? withVolTab(ms, ms.renderAnalyzeView) : "";
    const mSnap = "快照独占空间=" + kpiAfter(mVols, "快照独占空间");
    check(/GB/.test(mSnap) && !/无法测量|不适用|不足 1 MB/.test(mSnap), "measurable audit: snapshot renders its size", mSnap);
    check(/回收站共占 \d[\d.]* (M|G)B/.test(mt), "measurable audit: trash renders its size", (mt.match(/回收站共占[^\n]{0,30}/) || [""])[0]);
    check(!/无法测量/.test(mt.split("最近扫描")[0]), "measurable audit: no 无法测量 in the overview where things are measurable");
  } catch (e) {
    check(false, "measurable audit render runs", `${e.name}: ${e.message}`);
  }
}

// ---- 8. R5 + M1: the hero must not promise relief it cannot deliver
// Gauge = system disk; the only deletable thing = Docker, which on fnOS lives
// on a data disk. And every on-screen verdict must derive from one level.
const GB = 1024 ** 3;
const mkSys = (totalGB, availGB) => ({ totalBytes: totalGB * GB, availBytes: availGB * GB, usedBytes: (totalGB - availGB) * GB, reservedBytes: 0, breakdown: [] });
const mkDocker = (disk, safeBytes) => ({ available: true, disk, cacheBytes: safeBytes, unusedImagesTotalBytes: 0, danglingVolumes: [], unusedImages: [], containers: [], stoppedContainers: [], unusedNetworks: [] });
let lastLevel = "?";
const heroCase = async (label, sd, dk, expect, forbid = [], hlForbid = null) => {
  const a = { ...audit, systemDisk: sd, docker: dk, volumes: [], settings: { warnRemainGB: 5 } };
  try {
    const { text, errs, sandbox: sb } = await renderWith(a);
    check(errs.length === 0, `${label}: no runtime error`, errs.join("\n      "));
    const headline = (text.match(/系统盘已用\s*(.*?)\s*系统盘可用/) || ["", text.slice(0, 160)])[1].trim();
    check(expect.every((re) => re.test(text)), `${label}: headline says what it should`, headline);
    for (const re of forbid) check(!re.test(text), `${label}: does NOT say ${re}`);
    // Page-scoped forbid cannot police the headline: cards legitimately repeat
    // phrases like 可释放约. hlForbid targets the headline string itself —
    // e.g. a critical disk's headline must not promise relief Docker cannot give.
    if (hlForbid) check(!hlForbid.test(headline), `${label}: headline does NOT say ${hlForbid}`, headline);
    // M1: the ring colour must be the single level's colour. Top-level const/
    // function declarations in a vm context are not properties of the global,
    // so read them by evaluating an expression in that context.
    lastLevel = vm.runInContext("sysDiskLevel", sb.__ctx)(sd, 5);
    const levelRgb = vm.runInContext("LEVEL_RGB", sb.__ctx);
    const ringColor = (String(sb.renderCleanView()).match(/gauge-fill[^>]*stroke="(#[0-9A-Fa-f]{6})"/) || ["", ""])[1];
    check(ringColor === levelRgb[lastLevel], `${label}: ring colour = LEVEL_RGB[${lastLevel}]`, `ring=${ringColor}`);
  } catch (e) {
    check(false, `${label}: render runs`, `${e.name}: ${e.message}`);
  }
};
await heroCase("R5 docker on data disk, sys critical",
  mkSys(60, 1.5), mkDocker("存储空间 2", 20 * GB),
  [/系统盘空间紧张/, /清理 Docker 不影响系统盘/], [], /可释放约/);
await heroCase("R5 docker on data disk, sys ok",
  mkSys(60, 25), mkDocker("存储空间 2", 20 * GB),
  [/Docker 可释放约 20\.0 GB/, /在存储空间 2/], [/系统盘空间紧张|系统盘空间偏低/]);
await heroCase("R5 docker on sys disk, sys warn",
  mkSys(60, 4), mkDocker("系统盘", 20 * GB),
  [/Docker 可释放约 20\.0 GB/], [/不释放系统盘|不会释放系统盘/]);
// M1: the case that produced four answers on one screen. The reviewer's repro
// was a 20 GB disk at 82% used = 3.6 GB free: below warnRemainGB (5) but not
// >=85%, so the old headline said ok while the old banner said 空间告急.
{
  const sd = mkSys(20, 3.6);
  const pct = Math.round(sd.usedBytes / sd.totalBytes * 100);
  await heroCase(`M1 3.6 GB free / ${pct}% used (was: headline ok, banner red)`, sd, mkDocker("系统盘", 0), [/.*/]);
  check(lastLevel === "warn", `M1: 3.6 GB free / ${pct}% used is a single 'warn'`, `got '${lastLevel}'`);
  // and a genuinely comfortable disk stays ok — the fix must not cry wolf
  const okSd = mkSys(55.5, 10);
  check(vm.runInContext("sysDiskLevel", sandbox.__ctx)(okSd, 5) === "ok",
    "M1: 10 GB free / 82% used stays 'ok' (not below the 5 GB threshold)");
}

// ---- 9. M3: a big writable layer is a size hint, not a fault
// `warn` (SizeRw >= 2 GB) used to REPLACE the status tag with a red "写入异常",
// so a healthy downloader container read as broken. Status must stay; the hint
// is a separate amber tag with an explanatory tooltip.
{
  const a = { ...audit, docker: { ...audit.docker,
    containers: [{ name: "rc_big_writer", writableBytes: 2.5 * GB, logBytes: 0, logRotated: true, status: "运行中", warn: true, advice: "..." }],
    warnContainersCount: 1 } };
  const { text, errs, sandbox: sb } = await renderWith(a);
  check(errs.length === 0, "M3: no runtime error", errs.join("\n      "));
  check(!/写入异常/.test(text), "M3: overview never says 写入异常");
  check(/可写层偏大/.test(text), "M3: overview calls it 可写层偏大 (size hint)");
  const dv = String(sb.renderDockerView());
  const row = (dv.match(/openContainerDrawer\(0\)">[\s\S]*?<\/div>\n        <\/div>/) || [""])[0].replace(/<svg[\s\S]*?<\/svg>/g, "");
  check(/tag green">运行中<\/span>/.test(row), "M3: a warn container still shows its 运行中 status tag", row.slice(0, 300));
  check(/tag amber"[^>]*>可写层偏大<\/span>/.test(row), "M3: warn is a separate amber tag");
  check(!/tag red/.test(row), "M3: no red tag on a running container");
}

// ---- 10. M4: "实测" is reserved for the statfs figure
// Server used to substitute Docker's self-reported bytes when statfs had not
// moved yet, and label the result "已通过 statfs 核验". Now it reports which
// source produced the number; the UI must pass that through.
{
  const fl = vm.runInContext("freedLabel", sandbox.__ctx);
  const m = { "存储空间 2": 1234 * GB };
  const s = fl({ actualByDisk: m, actualSource: "statfs" });
  const a = fl({ actualByDisk: m, actualSource: "api" });
  const n = fl({ actualByDisk: { "存储空间 2": 0 }, actualSource: "none" });
  check(/^实测释放：/.test(s), "M4: statfs source → 实测释放", s);
  check(/^Docker 回报释放：/.test(a) && !/实测/.test(a), "M4: api source → Docker 回报, NOT 实测", a);
  check(!/实测/.test(n) && /未检测到/.test(n), "M4: none source → 未检测到, NOT 实测", n);
  // legacy history records (pre-1.1.5) have no actualSource: treat as statfs
  // so old entries still render a number instead of the none-branch.
  const legacy = fl({ actualByDisk: m });
  check(/释放：/.test(legacy), "M4: legacy record without actualSource still shows its number", legacy);
}

// ---- 11. M5/M9: dead controls and phantom promises must not come back
// Each of these shipped and lied: a sleep-disk toggle the server never read,
// a dpkg-lock KPI that claimed to lock cleaning (nothing checked it), a 'sys'
// clean modal for items the backend stopped producing in 1.0.4, and an
// item drawer that indexed an always-empty list. Literal-source checks.
{
  for (const [name, re] of [
    ["protectSleep toggle", /saveSetting\(\{protectSleep/],
    ["dpkg lock KPI", /系统升级锁/],
    ["'更新期间自动锁定清理' promise", /更新期间自动锁定清理/],
    ["dead /api/clean call", /API_BASE}\}\/api\/clean'/],
    ["undefined calcSelectedSysByDisk", /calcSelectedSysByDisk/],
    ["dead openSysItemDrawer", /openSysItemDrawer/],
    ["pendingModalMode", /pendingModalMode/],
  ]) {
    check(!re.test(html), `M5/M9: no ${name}`);
  }
  check(/openDockerCleanModal\(\)/.test(html), "M5/M9: the single Docker clean modal is still wired");
}

// ---- 12. M2/M6: progress you can see, staleness you can read
{
  // M6: ageSec past the server TTL must surface as a visible, amber badge — not
  // just a timestamp. Under 60s: nothing (fresh data needs no badge).
  const dab = vm.runInContext("dataAgeBadge", sandbox.__ctx);
  check(dab(20) === "", "M6: 20s-old data shows no age badge");
  const fresh = dab(120);
  check(/2 分钟前/.test(fresh) && !/tag amber/.test(fresh), "M6: 2-min-old data shows a muted age, not amber", fresh);
  const stale = dab(3 * 3600 + 600);
  check(/3\.2 小时前/.test(stale) && /tag amber/.test(stale) && /数据来自/.test(stale), "M6: 3.2h-old data is an amber 「数据来自」 badge", stale);
  check(dab(null) === "" && dab(undefined) === "", "M6: missing ageSec (old server) shows no badge");

  // M2: the Docker button must say what it is doing while busy, and why it is
  // disabled when not busy — never a silent grey button.
  const lbl = vm.runInContext("dockerCleanButtonLabel", sandbox.__ctx);
  const sel = { selRevBytes: GB, selCtnN: 0, selNetN: 2, selVolN: 1, selVolBytes: 2 * GB };
  check(lbl({ busy: true, busyLabel: "正在通过 Docker API 清理并核验释放量..." }, sel) === "正在通过 Docker API 清理并核验释放量...",
    "M2: busy → the progress label replaces the selection summary");
  check(lbl({ busy: true, busyLabel: "" }, sel) === "正在清理...", "M2: busy without a label still says 正在清理");
  check(lbl({ busy: false, audit: { guards: { raidResync: true } } }, sel) === "阵列重建中，暂不能清理",
    "M2: RAID rebuild → button names the reason");
  const normal = lbl({ busy: false, audit: { guards: { raidResync: false } } }, sel);
  check(/清理 1\.00 GB/.test(normal) && /2 个未用网络/.test(normal) && /1 个卷（2\.00 GB，不可恢复）/.test(normal),
    "M2: normal → reversible and irreversible named separately", normal);
  // and the busy branch actually carries a spinner next to that label
  check(/class="ic spin"/.test(html), "M2: Docker clean button markup includes a spinner while busy");
}

// ---- 13. M7/M8 + polish: treemap encodes size, badges tell the truth, etc.
{
  // M7: the treemap must be flex-weighted by bytes, not a fixed CSS grid.
  check(!/grid-template-columns:\s*1\.55fr/.test(html), "M7: fixed 1.55fr treemap grid is gone");
  check(/\.treemap\s*\{\s*display:\s*flex/.test(html), "M7: treemap is a flex container");
  check(/flex:\$\{Math\.max\([\w.]+sizeBytes/.test(html), "M7: cell flex weight derives from sizeBytes");
  // Ratio math: the rest column and each row carry INLINE byte-sum weights. A
  // class-level flex:1 on tm-rest once fought a flex:8.6e9 sibling and
  // collapsed the right half into slivers that spilled out of the card.
  check(/tm-rest" style="flex:\$\{restSum\}"/.test(html), "M7: rest column flex = remaining bytes (inline)");
  check(/tm-row" style="flex:\$\{rowSum\(/.test(html), "M7: each row's flex = its byte sum (inline)");
  const sb2 = await renderWith({ ...audit, systemDisk: { ...audit.systemDisk,
    breakdown: [
      { id: "a", name: "小目录", sizeBytes: 1 * GB, color: "#000", grad: "g", tag: "t", path: "p", advice: "x" },
      { id: "b", name: "大目录", sizeBytes: 30 * GB, color: "#000", grad: "g", tag: "t", path: "p", advice: "x" },
      { id: "c", name: "中目录", sizeBytes: 10 * GB, color: "#000", grad: "g", tag: "t", path: "p", advice: "x" },
      { id: "d", name: "微目录", sizeBytes: 100 * 1024 * 1024, color: "#000", grad: "g", tag: "t", path: "p", advice: "x" },
    ], breakdownPartial: true } });
  const tmHtml = String(sb2.sandbox.renderAnalyzeView());
  const bigPos = tmHtml.indexOf("大目录"), smallPos = tmHtml.indexOf("小目录");
  check(bigPos > -1 && smallPos > -1 && bigPos < smallPos, "M7: 30 GB block is laid out BEFORE the 1 GB block (sorted by size)");
  check(/flex:32212254720/.test(tmHtml), "M7: 30 GB block's flex weight is its byte count", (tmHtml.match(/flex:\d+/g) || []).join(" "));
  const pctTitle = (tmHtml.match(/title="大目录[^"]*"/) || [""])[0];
  check(/30\.0 GB/.test(pctTitle) && /%/.test(pctTitle), "M7: each block's tooltip shows its size and share", pctTitle);
  // and the weights must actually be proportional. Compute the expectation
  // exactly the way renderAnalyzeView does (same max/floor ops) — deriving it
  // by hand drifted three times: the tiny block is 100*1024*1024 not 0.1 GB,
  // the floor (totalB*0.04 ≈ 1.77 GB) BEATS the 1 GB cell in rowSum, and
  // .*?  doesn't cross the template literal's newlines.
  {
    const parts = [1 * GB, 30 * GB, 10 * GB, 100 * 1024 * 1024];
    const totalB = parts.reduce((s, x) => s + Math.max(0, x), 0) || 1;
    const floor = totalB * 0.04;
    const bigW = Math.max(30 * GB, floor);
    const restW = totalB - bigW;
    // flex weights carry decimals (totalB*0.04), so match [\d.]+ not \d+
    const got = (tmHtml.match(/tm-col" style="flex:([\d.]+)"[\s\S]*?tm-rest" style="flex:([\d.]+)"/) || []).slice(1).map(Number);
    check(got.length === 2 && Math.abs(got[0] / got[1] - bigW / restW) < 1e-6,
      "M7: big:rest flex ratio equals the byte ratio", got.join(":") + ` want ${bigW}:${restW}`);
    const row1W = Math.max(10 * GB, floor) + Math.max(1 * GB, floor);
    const row2W = Math.max(100 * 1024 * 1024, floor); // only one row-2 cell in this fixture
    const rowFlex = (tmHtml.match(/tm-row" style="flex:([\d.]+)"/g) || []).map((s) => +s.match(/([\d.]+)/)[1]);
    check(rowFlex.length === 2 && Math.abs(rowFlex[0] / (rowFlex[0] + rowFlex[1]) - row1W / (row1W + row2W)) < 1e-6,
      "M7: row1 height share equals its byte share", `${rowFlex.join(":")} want ${row1W}:${row2W}`);
  }
  // and the onclick index must follow the block, not its old position
  check(/onclick="openSysBlockDrawer\(1\)"[^>]*title="大目录/.test(tmHtml), "M7: drawer index follows identity after sorting (大目录 is still breakdown[1])");

  // M8: no raw implementation term reaches the user.
  const ui = html.replace(/\/\/[^\n]*/g, "").replace(/\/\*[\s\S]*?\*\//g, "");
  const userVisible = ui.replace(/<script>[\s\S]*?<\/script>/, "");
  const terms = ["statfs", "qgroup", "tmpfs", "du ", "RefCount"];
  for (const t of terms) check(!userVisible.includes(t), `M8: user-visible markup never says "${t}"`);
  check((html.match(/<div class="kpi" title=/g) || []).length >= 3, "M8: Docker KPIs carry explanatory tooltips");

  // 🟢 sidebar badge: colour follows the reason, not a hard-coded 'warn'.
  const dbc = vm.runInContext("dockerBadgeCls", sandbox.__ctx);
  check(dbc({ available: true }) === "", "🟢 Docker badge: available → neutral");
  check(dbc({ available: false, reason: "noperm" }) === "red" && dbc({ available: false, reason: "nosock" }) === "red" && dbc(null) === "red", "🟢 Docker badge: unavailable → red (not amber)");
  check(!/cls: 'warn',\s*$/.test(html.match(/id: 'docker'[^\n]*/)?.[0] || ""), "🟢 Docker sidebar entry no longer hard-codes cls:'warn'");

  // 🟢 ESC + focusable dialogs + themed literal
  check(/keydown[\s\S]{0,40}Escape/.test(html), "🟢 ESC closes overlays");
  check(/id="confirm-modal"[^>]*tabindex="-1"/.test(html) && /id="drawer"[^>]*tabindex="-1"/.test(html), "🟢 dialogs are focusable");
  check(!/color:#64748B/.test(html), "🟢 no hard-coded #64748B text colour (was invisible in dark theme)");

  // 🟢 rescan keeps ticks
  const prune = vm.runInContext("pruneSelection", sandbox.__ctx);
  const st = vm.runInContext("state", sandbox.__ctx);
  st.selDockerVolumes = { keep: true, gone: true }; st.selDockerImages = {};
  prune({ danglingVolumes: [{ name: "keep" }], unusedImages: [], stoppedContainers: [], unusedNetworks: [] });
  check(Object.keys(st.selDockerVolumes).join() === "keep", "🟢 rescan drops only the tick whose volume vanished", JSON.stringify(st.selDockerVolumes));
  st.selDockerVolumes = {};
}

// ---- 14. density pass: hero must stay scannable, CTA must stay inside its box
{
  // The dark terminal strip (looked like an error console, wrapped its right
  // label onto two lines) is a plain muted meta line now.
  check(!/scan-console/.test(html), "density: dark scan-console strip is gone");
  check(!/只删 Docker 对象/.test(html), "density: no duplicate 只删 Docker 对象 hint (moved into desc tooltip)");
  check(/class="hero-meta"/.test(html), "density: scan status is a muted meta line");
  // CTA: no lg sizing, short label, and grid children allowed to shrink — the
  // long unbreakable label used to spill outside the button on a 1024px window.
  check(!/btn primary lg/.test(html) && !/\.btn\.lg/.test(html), "density: no lg button variant");
  check(/'去清理 Docker'/.test(html), "density: CTA label is the short 去清理 Docker");
  check(!/上的 Docker/.test(html.replace(/title="[^"]*"/g, "")), "density: CTA label never names the disk (disk lives in headline suffix + tooltip)");
  check(/\.instrument-hero > div \{ min-width: 0; \}/.test(html), "density: hero grid children can shrink (min-width:0)");
  // one-line desc; the reserved-space lecture stays in the tooltip only
  check(!/防止写满卡死）/.test(html.replace(/title="[^"]*"/g, "")), "density: reserved-space lecture is tooltip-only, not inline");
  // Sidebar chrome: fnOS already titles the window, so the app must NOT paint
  // its own brand block (name/logo/host/version) in the sidebar — it duplicated
  // the native header (user, 2026-12-15). Version+host live in the About drawer.
  check(!/class="brand"/.test(html) && !/side-host/.test(html), "chrome: sidebar has no self-painted brand block");
  check(/id="theme-toggle"/.test(html) && !/id="theme-btn"/.test(html), "chrome: theme switch lives in the settings drawer (toggle), not a sidebar icon button");
  check(/toggleTheme\(force\)/.test(html) && /runiu\.theme/.test(html), "chrome: theme choice persists via localStorage (force arg feeds the drawer switch)");
  // The shake: a bare .focus() on the off-screen (translateX(100%)) drawer
  // force-scrolls the iframe shell horizontally; the slide-in then drags it
  // back. focus must never scroll. Strip comments first — the explanation
  // comment itself contains the literal .focus() and must not false-positive.
  const htmlNoComments = html.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/[^\n]*/g, "$1");
  check(!/\.focus\(\)/.test(htmlNoComments), "shake: no bare .focus() in live code (must be focus({preventScroll:true}))");
  check(/focus\(\{ preventScroll: true \}\)/.test(html), "shake: drawer/modal focus uses preventScroll");
  check(/overflow-x: hidden/.test(html), "shake: body clamps horizontal overflow", "iframe pan guard");
}

// ============ 14. 用户语言门禁（无开发者黑话） ============
// 用户 m02864：设置抽屉里出现「statvfs / Docker API / 硬盘电源状态」这类开发语言。
// 用户可见文案只许说「结果/动作」，不许说「实现机制」。机制词白名单只允许出现在
// 注释与代码标识符里，因此断言都跑在去注释后的文本上。
{
  console.log("\n-- 14. dev-jargon ban (user-facing wording) --");
  const stripped = html.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/[^\n]*/g, "$1");
  // Drop <script> bodies first: their code (=> arrows, API_BASE…) is not user-
  // visible, and >…< would otherwise swallow whole JS chunks as "tag text".
  // What remains is markup; visible text = inner text + title/aria + the
  // template-literal fragments server data flows into (row-sub etc.).
  const markup = stripped.replace(/<script[\s\S]*?<\/script>/g, "");
  const scriptStrs = [...stripped.matchAll(/<script[\s\S]*?<\/script>/g)].map((m) => m[0]).join("\n");
  const visible = [
    ...markup.match(/>[^<>]{4,}</g) || [],               // element inner text
    ...markup.match(/title="[^"]+"/g) || [],              // tooltips
    ...markup.match(/aria-label="[^"]+"/g) || [],
    ...markup.match(/(?:row-sub|card-sub|kpi-s|page-sub|tip-box|hero-desc|headline|advice)[^;`\n]{0,400}/g) || [],
    ...scriptStrs.match(/(?:openDrawer|showToast|busyLabel|row-sub|card-sub|kpi-s|tip-box)\(`[^`]{6,400}`|(?:openDrawer|showToast)\('[^']{6,400}'/g) || [], // runtime-built strings (stop at string end, not at semicolon)
  ].join("\n");
  // 机制黑话词表：出现即 FAIL（词形按需扩充）
  const jargon = [
    "statfs", "statvfs", "qgroup", "tmpfs", "lsof", "/proc", "mdstat",
    "docker 组", "docker.sock", "API", "句柄", "memfd", "白名单",
    "挂载表", "Btrfs 配额", "包用户", "独立包用户", "du ", "/vol", "@app",
  ];
  for (const w of jargon) {
    check(!visible.includes(w), `jargon: "${w}" never shown to users`);
  }
  // 关键劝导位必须说人话（结果/动作），抽查固定短语
  check(/请在系统「文件管理 → 回收站」中查看/.test(stripped), "voice: trash guidance names the user action");
  check(/卸载后重新安装一次（安装时选择允许访问 Docker）|重新安装并允许访问 Docker/.test(stripped), "voice: docker noperm gives one concrete action");
}

// ============ 15. 隔离区 / 垃圾文件两页 ============
// 1.2.0 新增两页。红线：垃圾文件逐个勾选、无全选开关；未授权时诚实降级不
// 准渲染成「没有垃圾」；删除永远走隔离区 API（先可恢复，再彻底删）。
{
  console.log("\n-- 15. trash & junk views --");
  // `let state` 在 vm context 里不是 sandbox 的自有属性，必须经 runInContext 读写
  const getState = () => vm.runInContext("state", sandbox.__ctx);
  const setState = (patch) => vm.runInContext("Object.assign(state, " + JSON.stringify(patch) + ")", sandbox.__ctx);
  // 垃圾页（未授权态）：说去哪授权，不说「没有垃圾」
  try {
    const saved = getState().junk;
    setState({ junk: { available: false, items: [], roots: [], byKind: {}, totalBytes: 0 } });
    const v = String(sandbox.renderJunkView());
    check(/还没有授权目录|授权应用访问/.test(v), "junk (unauthorized): honest guidance, not an empty-positive");
    check(!/没有发现垃圾文件/.test(v), "junk (unauthorized): never renders as「没有发现垃圾文件」");
    setState({ junk: saved });
  } catch (e) {
    check(false, "renderJunkView() runs (unauthorized)", `${e.name}: ${e.message}`);
  }
  // 垃圾页（有数据）：逐个勾选、语义路径、用户语言类别标签
  try {
    const saved = getState().junk;
    const payload = { available: true, roots: [{ path: "/vol1/x", source: "user", semanticPath: "我的文件" }],
      items: [
        { path: "/vol1/x/.DS_Store", name: ".DS_Store", kind: "macos", sizeBytes: 4096, root: "/vol1/x", displayPath: "我的文件/.DS_Store" },
        { path: "/vol1/x/照片/Thumbs.db", name: "Thumbs.db", kind: "windows", sizeBytes: 8192, root: "/vol1/x", displayPath: "我的文件/照片/Thumbs.db" },
      ],
      totalBytes: 12288, truncated: false, scannedFiles: 42,
      byKind: { macos: { count: 1, bytes: 4096 }, windows: { count: 1, bytes: 8192 } } };
    setState({ junk: payload });
    const view = String(sandbox.renderJunkView());
    check((view.match(/toggleJunkSel\(/g) || []).length === 2, "junk (data): each item is an individual checkbox (2 items)");
    check(!/全选/.test(view), "junk (data): no master-select switch");
    check(view.includes("我的文件/.DS_Store"), "junk (data): shows the semantic display path");
    check(/Windows 系统残留|macOS 系统残留/.test(view), "junk (data): kind labels are user language");
    setState({ junk: saved });
  } catch (e) {
    check(false, "junk view with data renders", `${e.name}: ${e.message}`);
  }
  // 隔离区页：空态 + 条目态
  try {
    const saved = getState().trash;
    setState({ trash: { entries: [], totalBytes: 0 } });
    const empty = String(sandbox.renderTrashView());
    check(/隔离区是空的/.test(empty), "trash (empty): says empty, no fake numbers");
    setState({ trash: { entries: [{ id: "abcd1234abcd", origPath: "/vol1/x/.DS_Store", deletedAt: "2026-12-15 12:00:00", sizeBytes: 4096, fromScan: true }], totalBytes: 4096 } });
    const full = String(sandbox.renderTrashView());
    check(/恢复/.test(full) && /彻底删除/.test(full), "trash (entries): restore + purge actions exist");
    check(/保留 30 天后自动彻底删除|永不自动删除/.test(full), "trash (entries): states the retention rule");
    setState({ trash: saved });
  } catch (e) {
    check(false, "trash view renders", `${e.name}: ${e.message}`);
  }
  // 后端契约：垃圾删除走隔离区 API，永远先可恢复
  check(/api\/junk\/trash/.test(src), "gate: junk deletion goes through the trash API (never direct delete)");
  check(/api\/trash\/restore/.test(src), "gate: trash restore endpoint is wired");
}

console.log(failed ? "\nFAIL" : "\nPASS");
process.exit(failed ? 1 : 0);
