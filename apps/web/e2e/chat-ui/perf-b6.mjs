// B6-4: perf-hot.mjs (B5), unchanged in what it measures, with a choice of stack so the SAME script measures origin/main and the B6 tip:
//   PERF_STACK=plain  (default) the B4/B5 stack: real API + BFF, the rich fake engine. B6 capabilities OFF (the fake engine does not advertise history.around.v1 here).
//   PERF_STACK=b6shim the rich fake engine + the B6 API test double: search_v2 / sync_v1 / read_state / history_around ALL ON (a real events long poll, unread dots).
//   PERF_ONLY=open    skip the streaming half (long tasks are then not measured): a faster A/B of the open-50 budget
//   PERF_STACK=b7     (B7) the rich fake engine with its document store + the REAL API with BASHT_FILES and the B6 flags on (files_v1 ON,
//                     no test double; B7_API_DIR names the API before the merge): the open-50 budget with documents switched on
//   PERF_STACK=chain  the real chain (BASHT_ENGINE_DIR): the B6 flags on the real API, the real engine bridge over a fake gateway: all capabilities ON.
// Prints median / min / max of every metric. Everything else below is B5's script.
//
// (original header) B5 the two hot budgets, repeated (median of N): opening a 50-message conversation (script time, CPU ×4) and an ~8k-character
// streaming reply (long tasks > 50 ms, CPU ×4), on the REAL B4 stack with Chromium (iPhone 13 emulation).
//
//   SAFWAN_TEST_DATABASE_URL=<disposable DSN> node e2e/chat-ui/perf-hot.mjs [runs=5] [out.json]
// Every wait inside a measured window happens IN the page (a MutationObserver): Playwright's locator polling runs on the page's main
// thread and would otherwise be counted as the app's script time and long tasks. The page is left to settle (3 s) before measuring.
import { existsSync, readdirSync, writeFileSync } from "node:fs";
import { chromium, devices } from "playwright";
import { startThreadsStack } from "../threads-stack.mjs";
import { historyRows } from "../chat-fixtures.mjs";

const dsn = process.env.SAFWAN_TEST_DATABASE_URL;
if (!dsn) { console.error("set SAFWAN_TEST_DATABASE_URL to a disposable PostgreSQL superuser DSN"); process.exit(2); }
const RUNS = Number(process.argv[2] ?? 5);
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const chromiumPath = process.env.PW_CHROMIUM_PATH || (existsSync(chromium.executablePath()) ? chromium.executablePath()
  : readdirSync("/opt/pw-browsers").filter((d) => d.startsWith("chromium-")).map((d) => `/opt/pw-browsers/${d}/chrome-linux64/chrome`).find(existsSync));
const until = (page, cond, ms = 60_000) => page.evaluate(([c, limit]) => new Promise((resolve, reject) => {
  const ok = () => { const n = document.querySelectorAll(c.sel).length; return c.absent ? n === 0 : n >= (c.min ?? 1); };
  if (ok()) { resolve(); return; }
  const t = setTimeout(() => { mo.disconnect(); reject(new Error("timeout: " + JSON.stringify(c))); }, limit);
  const mo = new MutationObserver(() => { if (ok()) { clearTimeout(t); mo.disconnect(); resolve(); } });
  mo.observe(document.body, { subtree: true, childList: true, attributes: true, characterData: true });
}), [cond, ms]);
const median = (a) => { const s = [...a].sort((x, y) => x - y); return s.length % 2 ? s[(s.length - 1) / 2] : (s[s.length / 2 - 1] + s[s.length / 2]) / 2; };

const MODE = process.env.PERF_STACK ?? "plain";
let s;
if (MODE === "chain") { const { engineDirFromEnv } = await import("../chain-engine.mjs"); s = await startThreadsStack({ dsn, chain: true, engineDir: engineDirFromEnv() }); }
else if (MODE === "b6shim") s = await startThreadsStack({ dsn, rich: true, b6: true });
else if (MODE === "b7") s = await startThreadsStack({ dsn, rich: true, b6: true, b7: true });
else { s = await startThreadsStack({ dsn, rich: true }); if (s.engine.state.features) s.engine.state.features = s.engine.state.features.filter((f) => f !== "history.around.v1"); }
const browser = await chromium.launch({ executablePath: chromiumPath, args: ["--no-sandbox"] });
const res = { open50ScriptMs: [], streamMaxLongTaskMs: [], streamLongTasksOver50: [], streamLongTasks: [] };
try {
  const ctx = await browser.newContext({ ...devices["iPhone 13"], viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, locale: "ar" });
  const h = { origin: s.web, "sec-fetch-site": "same-origin" };
  if ((await ctx.request.post(`${s.web}/api/auth/login/code`, { headers: h, data: { code: s.ownerCode, remember: true } })).status() !== 200) throw new Error("login");
  const mk = async (title, n) => { const t = (await (await ctx.request.post(`${s.web}/api/basht/threads`, { headers: h, data: { title } })).json()).thread.tid; if (n) s.engine.seed(t, historyRows(n)); return t; };
  for (let r = 0; r < RUNS; r++) {
    await mk(`خمسون رسالة [${r}]`, 50); const tLive = await mk(`بث [${r}]`, 4);
    const page = await ctx.newPage();
    const cdp = await ctx.newCDPSession(page);
    await cdp.send("Performance.enable");
    const scriptMs = async () => (await cdp.send("Performance.getMetrics")).metrics.find((m) => m.name === "ScriptDuration").value * 1000;
    // ── opening 50 messages ──
    await page.goto(`${s.web}/chat?c=${tLive}`);
    await page.locator(".chat-head .who-name", { hasText: `بث [${r}]` }).waitFor({ timeout: 30_000 }); await tick(3000);
    await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });
    await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
    const row = page.locator("dialog[open] .thread-item", { hasText: `خمسون رسالة [${r}]` }).locator(".thread-open");
    await row.waitFor(); await tick(1500);
    const s0 = await scriptMs();
    await row.click();
    await until(page, { sel: "article", min: 46 }, 30_000);
    await tick(300);
    res.open50ScriptMs.push(Math.round((await scriptMs()) - s0));
    await cdp.send("Emulation.setCPUThrottlingRate", { rate: 1 });
    if (process.env.PERF_ONLY === "open") { await page.close(); continue; } // (A/B of the open-50 budget only: ~10 s a sample instead of ~20 s)
    // ── a streaming reply ──
    await page.goto(`${s.web}/chat?c=${tLive}`);
    await page.locator(".chat-head .who-name", { hasText: `بث [${r}]` }).waitFor({ timeout: 30_000 });
    await page.locator(".composer textarea").fill("اكتب تقريرًا طويلًا #stream"); await tick(3000);
    if (process.env.CSS_INJECT) await page.addStyleTag({ content: process.env.CSS_INJECT }); // (experiments only)
    await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 }); await tick(1000);
    await page.evaluate(() => { window.__lt = []; new PerformanceObserver((l) => { for (const e of l.getEntries()) window.__lt.push([Math.round(e.startTime - window.__t0), Math.round(e.duration)]); }).observe({ type: "longtask" }); });
    await page.evaluate(() => { window.__t0 = performance.now(); });
    await page.locator(".primary-btn[data-kind=send]").click();
    await until(page, { sel: ".primary-btn[data-kind=stop]" }, 15_000);
    await until(page, { sel: ".primary-btn[data-kind=stop], .primary-btn[data-kind=stopping]", absent: true }, 60_000);
    const end = await page.evaluate(() => Math.round(performance.now() - window.__t0));
    await tick(2500); // the end of the turn (history, the list, the model) is inside the window
    const at = await page.evaluate(() => window.__lt);
    const lt = at.map(([, d]) => d);
    res.streamLongTasks.push({ endAt: end, tasks: at }); // [start after the tap, duration] — and when «إيقاف» went
    res.streamMaxLongTaskMs.push(Math.max(0, ...lt));
    res.streamLongTasksOver50.push(lt.filter((d) => d > 50).length);
    await cdp.send("Emulation.setCPUThrottlingRate", { rate: 1 });
    await page.close();
  }
} finally { await browser.close(); await s.stop(); }
const spread = (a) => ({ median: median(a), min: Math.min(...a), max: Math.max(...a), samples: a });
const out = { measuredAt: new Date().toISOString(), stack: MODE, load: (await import("node:fs")).readFileSync("/proc/loadavg", "utf8").trim(), runs: RUNS, ...res,
  summary: { open50ScriptMs: spread(res.open50ScriptMs), streamMaxLongTaskMs: spread(res.streamMaxLongTaskMs), streamLongTasksOver50: spread(res.streamLongTasksOver50) },
  median: { open50ScriptMs: median(res.open50ScriptMs), streamMaxLongTaskMs: median(res.streamMaxLongTaskMs), streamLongTasksOver50: median(res.streamLongTasksOver50) },
  worst: { open50ScriptMs: Math.max(...res.open50ScriptMs), streamMaxLongTaskMs: Math.max(...res.streamMaxLongTaskMs) } };
console.log(JSON.stringify(out, null, 1));
if (process.argv[3]) writeFileSync(process.argv[3], JSON.stringify(out, null, 2));
