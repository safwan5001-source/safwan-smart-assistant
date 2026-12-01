// B5 performance budgets (plan §7), measured in Chromium (CDP: CPU throttling, heap, script time) with iPhone 13 emulation on the
// REAL B4 stack (fake engine, rich mode). Prints one JSON object; the same script measured the P2-B5-0 baseline and every step.
//
//   SAFWAN_TEST_DATABASE_URL=<disposable DSN> node e2e/chat-ui/perf.mjs [out.json]
// Selectors are by accessible name only, so the same script runs against the old and the new screen.
import { existsSync, readdirSync, writeFileSync } from "node:fs";
import { gzipSync } from "node:zlib";
import { chromium, devices } from "playwright";
import { startThreadsStack } from "../threads-stack.mjs";
import { historyRows } from "../chat-fixtures.mjs";

const dsn = process.env.SAFWAN_TEST_DATABASE_URL;
if (!dsn) { console.error("set SAFWAN_TEST_DATABASE_URL to a disposable PostgreSQL superuser DSN"); process.exit(2); }
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const chromiumPath = process.env.PW_CHROMIUM_PATH || (existsSync(chromium.executablePath()) ? chromium.executablePath()
  : readdirSync("/opt/pw-browsers").filter((d) => d.startsWith("chromium-")).map((d) => `/opt/pw-browsers/${d}/chrome-linux64/chrome`).find(existsSync));

/** Counts the components React really rendered in each commit (production build: the PerformedWork flag of every fiber that is
 *  not the same object as in the previous commit — a bailed-out subtree keeps its old fibers). Installed before React loads. */
const RENDER_COUNTER = () => {
  let prev = new WeakSet();
  const COMPONENT = new Set([0, 1, 11, 15]); // function, class, forwardRef, simple memo
  window.__renders = { total: 0, commits: 0 };
  window.__REACT_DEVTOOLS_GLOBAL_HOOK__ = {
    supportsFiber: true, isDisabled: false, renderers: new Map(),
    inject() { return 1; }, onScheduleFiberRoot() {}, onCommitFiberUnmount() {}, onPostCommitFiberRoot() {}, checkDCE() {},
    onCommitFiberRoot(_id, root) {
      const seen = new WeakSet(); let n = 0;
      const stack = [root.current];
      while (stack.length) {
        let f = stack.pop();
        while (f) { seen.add(f); if (!prev.has(f) && (f.flags & 1) && COMPONENT.has(f.tag)) n++; if (f.child) stack.push(f.child); f = f.sibling; }
      }
      prev = seen; window.__renders.total += n; window.__renders.commits++;
    },
  };
};

/** Waits IN the page for a CSS condition with a MutationObserver — no Playwright polling inside the measured window (its injected
 *  locator queries run on the page's main thread and were counted as the app's script time and long tasks). */
const until = (page, cond, ms = 60_000) => page.evaluate(([c, limit]) => new Promise((resolve, reject) => {
  // { sel, min } — at least `min` matches · { sel, absent: true } — none (no eval: the app's CSP has no 'unsafe-eval')
  const ok = () => { const n = document.querySelectorAll(c.sel).length; return c.absent ? n === 0 : n >= (c.min ?? 1); };
  if (ok()) { resolve(); return; }
  const t = setTimeout(() => { mo.disconnect(); reject(new Error("timeout: " + JSON.stringify(c))); }, limit);
  const mo = new MutationObserver(() => { if (ok()) { clearTimeout(t); mo.disconnect(); resolve(); } });
  mo.observe(document.body, { subtree: true, childList: true, attributes: true, characterData: true });
}), [cond, ms]);

const s = await startThreadsStack({ dsn, rich: true });
const browser = await chromium.launch({ executablePath: chromiumPath, args: ["--no-sandbox"] });
const out = { measuredAt: new Date().toISOString(), browser: "chromium " + browser.version(), device: "iPhone 13 emulation 390×844" };
try {
  const ctx = await browser.newContext({ ...devices["iPhone 13"], viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, locale: "ar" });
  await ctx.addInitScript(RENDER_COUNTER);
  const h = { origin: s.web, "sec-fetch-site": "same-origin" };
  if ((await ctx.request.post(`${s.web}/api/auth/login/code`, { headers: h, data: { code: s.ownerCode, remember: true } })).status() !== 200) throw new Error("login");
  const post = async (p, b) => (await ctx.request.post(`${s.web}/api/basht/${p}`, { headers: h, data: b ?? {} })).json();
  const mk = async (title, n) => { const t = (await post("threads", { title })).thread.tid; if (n) s.engine.seed(t, historyRows(n)); return t; };
  const t50 = await mk("خمسون رسالة", 50), t300 = await mk("ثلاثمئة رسالة", 300), tLive = await mk("بث", 4);
  const page = await ctx.newPage();
  const cdp = await ctx.newCDPSession(page);
  await cdp.send("Performance.enable");

  // ── first load of /chat: bytes on the wire (encoded) of JS and CSS ──
  const bytes = { js: 0, css: 0, jsGzip: 0, cssGzip: 0 };
  const onResp = async (r) => {
    const u = r.url(); if (!/\/_next\/static\//.test(u)) return;
    const b = await r.body().catch(() => Buffer.alloc(0)); const k = u.endsWith(".js") ? "js" : u.endsWith(".css") ? "css" : null;
    if (k) { bytes[k] += b.length; bytes[k + "Gzip"] += gzipSync(b, { level: 9 }).length; }
  };
  page.on("response", onResp);
  await page.goto(`${s.web}/chat?c=${t50}`);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  await box.waitFor({ timeout: 30_000 });
  await page.locator("article").nth(40).waitFor({ timeout: 20_000 });
  await tick(1500);
  page.off("response", onResp);
  out.firstLoad = { ...bytes, note: "JS and CSS of /_next/static loaded by the first visit of /chat: raw bytes and gzip -9 of each file" };

  // ── renders per keystroke (50 rows, then 300 rows) ──
  const keystrokes = async () => {
    await box.click(); await box.fill(""); await tick(400);
    const samples = [];
    for (const ch of "مرحبا") {
      const before = await page.evaluate(() => window.__renders.total);
      await page.keyboard.type(ch); await tick(250);
      samples.push((await page.evaluate(() => window.__renders.total)) - before);
    }
    await box.fill(""); await page.keyboard.press("Escape").catch(() => {});
    return { perKeystroke: samples, max: Math.max(...samples) };
  };
  out.renders50 = await keystrokes();
  await page.goto(`${s.web}/chat?c=${t300}`); await box.waitFor();
  await page.locator("article").nth(40).waitFor({ timeout: 20_000 });
  const rowsNow = () => page.locator("article").count();
  // load older (the button; an automatic loader may also run): until all 300 are on screen. Older pages answer 800 ms late so
  // the first row's position is read before they land (otherwise an automatic load could land before the «before» reading).
  await page.route(/\/api\/basht\/(threads\/[0-9a-f]{32}\/)?history\?.*before=/, async (r) => { await tick(800); await r.continue(); });
  out.loadOlder = { drift: [] };
  for (let i = 0; i < 12 && (await rowsNow()) < 300; i++) {
    const btn = page.getByRole("button", { name: "عرض الرسائل السابقة" });
    if (!(await btn.count())) { await page.locator(".chat-log").evaluate((el) => { el.scrollTop = 0; }); await tick(800); continue; }
    // the first row on screen and where it is, before and after the older page lands
    await page.locator(".chat-log").evaluate((el) => { el.scrollTop = 0; });
    await tick(300);
    const probe = () => page.evaluate(() => {
      const log = document.querySelector(".chat-log"); const top = log.getBoundingClientRect().top;
      const rows = [...log.querySelectorAll("article[id]")]; const r = rows.find((x) => x.getBoundingClientRect().bottom > top + 1);
      return r ? { id: r.id, y: r.getBoundingClientRect().top - top } : null;
    });
    const before = await probe(); const n0 = await rowsNow();
    if (!(await page.locator(".earlier-row [aria-busy=true]").count()) && await btn.count()) await btn.click().catch(() => {}); // unless it is already loading by itself
    for (let k = 0; k < 40 && (await rowsNow()) === n0; k++) await tick(100);
    await tick(400);
    const after = before ? await page.evaluate((id) => { const log = document.querySelector(".chat-log"); const el = document.getElementById(id); return el ? el.getBoundingClientRect().top - log.getBoundingClientRect().top : null; }, before.id) : null;
    if (before && after !== null) out.loadOlder.drift.push(Math.round(Math.abs(after - before.y)));
  }
  out.loadOlder.rows = await rowsNow();
  out.renders300 = await keystrokes();

  // ── opening a conversation of 50 messages: script time with the CPU throttled ×4 ──
  const scriptMs = async () => (await cdp.send("Performance.getMetrics")).metrics.find((m) => m.name === "ScriptDuration").value * 1000;
  await page.goto(`${s.web}/chat?c=${tLive}`); await box.waitFor(); await tick(1500);
  await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  const row = page.locator("dialog[open] .thread-item", { hasText: "خمسون رسالة" }).locator(".thread-open");
  await row.waitFor();
  const s0 = await scriptMs();
  await row.click();
  await until(page, { sel: "article", min: 46 }, 30_000);
  await tick(300);
  out.open50 = { scriptMs: Math.round((await scriptMs()) - s0), cpuThrottle: 4 };

  // ── a streaming reply of ~8k characters: long tasks (×4 throttle) ──
  await page.goto(`${s.web}/chat?c=${tLive}`); await box.waitFor(); await tick(1000);
  await page.evaluate(() => { window.__lt = []; new PerformanceObserver((l) => { for (const e of l.getEntries()) window.__lt.push(e.duration); }).observe({ type: "longtask" }); });
  await box.fill("اكتب تقريرًا طويلًا #stream");
  await page.locator(".primary-btn[data-kind=send]").click();
  await until(page, { sel: ".primary-btn[data-kind=stop]" }, 15_000);
  await until(page, { sel: ".primary-btn[data-kind=stop], .primary-btn[data-kind=stopping]", absent: true }, 60_000);
  await tick(1500); // the end of the turn (history, list, model reads) is part of the stream's window
  const lt = await page.evaluate(() => window.__lt);
  out.stream = { longTasksOver50: lt.filter((d) => d > 50).length, maxLongTaskMs: Math.round(Math.max(0, ...lt)), cpuThrottle: 4 };
  await cdp.send("Emulation.setCPUThrottlingRate", { rate: 1 });

  // ── opening a sheet: first frame after the tap (the conversation list sheet: present before and after B5) ──
  const sheetMs = async (name) => page.evaluate(async (n) => {
    const b = [...document.querySelectorAll("button")].find((x) => x.getAttribute("aria-label") === n);
    if (!b) return null;
    const t0 = performance.now(); b.click();
    return await new Promise((res) => { const f = () => (document.querySelector("dialog[open]") ? requestAnimationFrame(() => res(Math.round(performance.now() - t0))) : requestAnimationFrame(f)); f(); });
  }, name);
  out.sheet = { listMs: await sheetMs("المحادثات والأرشيف") };
  await page.keyboard.press("Escape"); await tick(400);
  out.sheet.modelMs = await sheetMs("النموذج والقدرات") ?? await page.evaluate(() => null);
  if (out.sheet.modelMs === null) {
    const chip = page.locator("[aria-haspopup=dialog][aria-label^='النموذج']").first();
    if (await chip.count()) { const n = await chip.getAttribute("aria-label"); out.sheet.modelMs = await sheetMs(n); }
  }
  await page.keyboard.press("Escape"); await tick(400);
  out.sheet.plusMs = await sheetMs("إضافة إلى الرسالة");
  await page.keyboard.press("Escape"); await tick(400);

  // ── stop: tap «إيقاف الرد» → the button is gone (F1: ≤ 2 s) ──
  await box.fill("مهمة طويلة #slow");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  const stopBtn = page.getByRole("button", { name: /^إيقاف الرد/ });
  await stopBtn.waitFor({ timeout: 15_000 }); await tick(800);
  const t0 = Date.now(); await stopBtn.click();
  await stopBtn.waitFor({ state: "detached", timeout: 10_000 }).catch(() => {});
  out.stop = { ms: Date.now() - t0 };
  await tick(1500);

  // ── memory: 10 switches between two conversations; heap after GC ──
  const heap = async () => { await cdp.send("HeapProfiler.collectGarbage"); await tick(300); await cdp.send("HeapProfiler.collectGarbage"); return (await cdp.send("Runtime.getHeapUsage")).usedSize; };
  const h0 = await heap();
  for (let i = 0; i < 10; i++) {
    await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
    await page.locator("dialog[open] .thread-item", { hasText: i % 2 ? "خمسون رسالة" : "بث" }).locator(".thread-open").click();
    await tick(900);
  }
  out.memory = { switches: 10, heapGrowthMB: Math.round(((await heap()) - h0) / 1e5) / 10 };
} catch (e) {
  out.error = String(e?.stack ?? e).slice(0, 1500);
  process.exitCode = 1;
} finally {
  await browser.close();
  await s.stop();
}
console.log(JSON.stringify(out, null, 2));
if (process.argv[2]) writeFileSync(process.argv[2], JSON.stringify(out, null, 2));
