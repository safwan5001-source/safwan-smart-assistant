// B5 chat-ui tests: the shared Playwright fixtures. Each worker starts the REAL B4 stack once (threads-stack.mjs: a disposable
// PostgreSQL database, the API with BASHT_THREADS=on, `next start`, the fake engine in rich mode). Only the engine is a stand-in;
// every model, level and status the screen shows comes from the engine's (fake) answers through the real API and BFF.
//
// Needs SAFWAN_TEST_DATABASE_URL (a DISPOSABLE PostgreSQL superuser DSN), services/api/.venv (or PYTHON) and a built web app.
import { existsSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { test as base, expect } from "@playwright/test";
import { root, startThreadsStack } from "../threads-stack.mjs";
import { engineDirFromEnv } from "../chain-engine.mjs";
import { historyRows } from "../chat-fixtures.mjs";

export { expect };
export const tick = (ms) => new Promise((r) => setTimeout(r, ms));

/** axe-core's own file, from the lockfile's copy (a devDependency of the web app). */
export const AXE_FILE = (() => {
  const local = join(root, "apps", "web", "node_modules", "axe-core", "axe.min.js");
  if (existsSync(local)) return local;
  const base = join(root, "node_modules", ".pnpm");
  const d = readdirSync(base).find((x) => x.startsWith("axe-core@"));
  return d ? join(base, d, "node_modules", "axe-core", "axe.min.js") : null;
})();

/**
 * WCAG 2.1 A/AA through axe-core; returns the serious and critical violations only. Exceptions are listed here BY NAME with the
 * reason, never silently: none today.
 */
const AXE_EXCEPTIONS = {};
/**
 * Waits until the page's colours are final (review M-7): the theme attribute follows the emulated colour scheme (the app's
 * preferences effect sets it after a media change, unless the owner chose one), no CSS transition or animation is running, and the
 * computed colours of the body and the open dialog are the same over two consecutive frames. Never a fixed delay.
 */
export async function settled(page, ms = 10_000) {
  await page.evaluate(() => { window.__axeSample = null; window.__axeWhy = ""; });
  await page.waitForFunction(() => {
    const r = document.documentElement;
    let chosen = null; try { chosen = localStorage.getItem("safwan-theme"); } catch { /* none */ }
    const want = chosen === "dark" || chosen === "light" ? chosen : matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    if (r.dataset.theme !== want) { window.__axeWhy = `theme ${r.dataset.theme} ≠ ${want}`; return false; }
    // a finite transition still running (an endless one — a spinner, a caret — never ends and is not a colour change)
    const run = document.getAnimations().filter((a) => a.playState === "running" && a.effect?.getComputedTiming().endTime !== Infinity);
    if (run.length) { window.__axeWhy = "running: " + run.map((a) => `${a.transitionProperty ?? a.animationName ?? a.id} on ${a.effect?.target?.className ?? "?"}`).join(", "); return false; }
    const els = [document.body, document.querySelector("dialog[open]"), document.querySelector(".composer"), document.querySelector(".chat-head")].filter(Boolean);
    const sample = els.map((e) => { const c = getComputedStyle(e); return c.color + c.backgroundColor + c.borderColor; }).join("|");
    const same = window.__axeSample === sample; window.__axeSample = sample; window.__axeWhy = "colours changing";
    return same;
  }, null, { timeout: ms, polling: "raf" }).catch(async (e) => { throw new Error(`settled(): ${await page.evaluate(() => window.__axeWhy).catch(() => "?")} — ${e.message}`); });
}

export async function axe(page, selector = "body") {
  await settled(page); // a theme switch or a sheet that just opened settles first (review M-7: no fixed wait)
  if (!(await page.evaluate(() => "axe" in window))) await page.addScriptTag({ path: AXE_FILE });
  const r = await page.evaluate(async (sel) => {
    const out = await axe.run(document.querySelector(sel) ?? document, { runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"] }, resultTypes: ["violations"] });
    return out.violations.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.slice(0, 3).map((n) => n.target.join(" ") + " :: " + n.html.slice(0, 160) + " :: " + (n.failureSummary ?? "").slice(-160)) }));
  }, selector);
  return r.filter((v) => (v.impact === "serious" || v.impact === "critical") && !AXE_EXCEPTIONS[v.id]);
}

/** The page scrolls sideways? (a table scrolling inside its own box is allowed: only the page itself is checked) */
export const pageScrollsSideways = (page) => page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth + 1);

/** WebKit does not send a `Secure` cookie over plain http://127.0.0.1 (Chromium does): the test stack is plain HTTP, so the session
 *  cookie the BFF set is re-added without the flag in the test browser only. The app's cookie policy is unchanged. */
export async function plainHttpCookies(context) {
  const all = await context.cookies();
  if (all.some((c) => c.secure)) await context.addCookies(all.map((c) => ({ ...c, secure: false })));
}

/**
 * The stack is restarted for every test FILE: the BFF's per-owner read/write limits (240/30 a minute) and the API's 30 new
 * conversations an hour are production limits, kept as they are; a fresh stack per file keeps each file well inside them.
 */
export const test = base.extend({
  stackPool: [async ({}, provide) => {
    const pool = { current: null, file: null };
    try { await provide(pool); } finally { if (pool.current) await pool.current.stop(); }
  }, { scope: "worker" }],
  /** Options of the stack for a file (test.use): `{ apiThreads: false }` is the flag OFF (the legacy conversation, B4 rollback). */
  stackOptions: [{}, { option: true }],
  stack: [async ({ stackPool, stackOptions }, provide, testInfo) => {
    const dsn = process.env.SAFWAN_TEST_DATABASE_URL;
    if (!dsn) throw new Error("set SAFWAN_TEST_DATABASE_URL to a disposable PostgreSQL superuser DSN");
    if (stackPool.file !== testInfo.file) {
      if (stackPool.current) await stackPool.current.stop();
      stackPool.current = null;
      // B6 specs (`b6: true`) run on the REAL chain (real API with the B6 flags -> the real engine bridge -> a fake gateway) whenever BASHT_ENGINE_DIR names an
      // engine checkout; without it they run on the B6 API test double (e2e/b6-shim.mjs) as before. See docs/verification/b6/README.md.
      const chain = !!stackOptions.b6 && !stackOptions.b7 && !!engineDirFromEnv();
      stackPool.current = await startThreadsStack({ dsn, rich: true, ...stackOptions, ...(chain ? { chain: true, engineDir: engineDirFromEnv() } : {}) });
      stackPool.file = testInfo.file;
    }
    await provide(stackPool.current);
  }, { timeout: 180_000 }],

  /** A signed-in owner (the BFF's own login route) with an API helper bound to the same cookies. */
  owner: async ({ stack, page, context }, provide) => {
    const headers = { origin: stack.web, "sec-fetch-site": "same-origin" };
    const r = await context.request.post(`${stack.web}/api/auth/login/code`, { headers, data: { code: stack.ownerCode, remember: true } });
    if (r.status() !== 200) throw new Error(`login ${r.status()}`);
    await plainHttpCookies(context);
    page.on("pageerror", (e) => console.log("pageerror:", e.message));
    const api = {
      post: async (p, b) => (await context.request.post(`${stack.web}/api/basht/${p}`, { headers, data: b ?? {} })).json(),
      get: async (p) => (await context.request.get(`${stack.web}/api/basht/${p}`)).json(),
      /** A new conversation with `rows` of seeded history; returns its tid. */
      thread: async (title, rows = []) => {
        const t = await api.post("threads", { title });
        if (rows.length) stack.engine.seed(t.thread.tid, rows);
        return t.thread.tid;
      },
    };
    const b6 = b6Control({ stack, api, context });
    await provide({ api, web: stack.web, engine: stack.engine, shim: stack.shim, b6, stack });
    b6.dispose();
  },
});

export { historyRows };

/**
 * The B6 controls the specs turn, the same calls on both backends: the API test double (`b6-shim.mjs`: the old CI path) or the REAL chain (the B6 flags on the real API,
 * the engine's real bridge over a fake gateway). `state` has the shape of the shim's state (`searches`, `readCalls`, `eventCalls`, `indexing`, `truncate`, `failSearch`):
 *   chain: `searches` / `readCalls` / `eventCalls` are what the OWNER'S browsers asked the BFF (listeners on the contexts passed to `watch`), the knobs set the fake gateway.
 *   shim:  the shim's own state.
 * `setCaps({ search_v2: false, ... })` switches capabilities off (chain: the API flag off / the engine feature not advertised + an API restart, so reload the page after);
 * `setCaps({})` puts them all back.
 */
function b6Control({ stack, api, context }) {
  const shim = stack.shim;
  if (shim) {
    return { mode: "shim", state: shim.state, watch: () => {}, dispose: () => {}, setAroundFails: (v) => { stack.engine.state.aroundFails = v; }, resetEngineBudgets: async () => {},
      readAll: async () => shim.readAll(), markUnread: async (tid) => shim.markUnread(tid),
      setCaps: async (caps) => { for (const k of ["search_v2", "sync_v1", "read_state", "history_around"]) shim.state.caps[k] = caps[k] !== false; } };
  }
  const gw = stack.engine.gw;
  const state = { searches: [], readCalls: [], eventCalls: 0,
    get indexing() { return gw.indexing; }, set indexing(v) { gw.indexing = v; },
    get truncate() { return gw.truncate; }, set truncate(v) { gw.truncate = v; },
    get failSearch() { return gw.failSearch; }, set failSearch(v) { gw.failSearch = v; } };
  const hooked = new WeakSet();
  const watch = (ctx) => {
    if (hooked.has(ctx)) return; hooked.add(ctx);
    ctx.on("request", (r) => {
      const u = r.url();
      if (r.method() !== "POST") return;
      if (/\/api\/basht\/threads\/search$/.test(u)) { let b = {}; try { b = JSON.parse(r.postData() ?? "{}"); } catch { /* not json */ } state.searches.push({ q: b.q ?? null, sources: b.sources ?? null, from_ms: b.from_ms ?? null, to_ms: b.to_ms ?? null }); }
      else if (/\/api\/basht\/threads\/read$/.test(u)) { let b = {}; try { b = JSON.parse(r.postData() ?? "{}"); } catch { /* not json */ } state.readCalls.push({ tid: b.tid ?? null, upto_ms: b.upto_ms ?? null, at: Date.now() }); }
      else if (/\/api\/basht\/events$/.test(u)) state.eventCalls++;
    });
  };
  watch(context);
  const FLAG = { search_v2: "BASHT_SEARCH_V2", sync_v1: "BASHT_SYNC", read_state: "BASHT_READ_STATE" };
  return { mode: "chain", state, watch, dispose: () => {}, setAroundFails: (v) => { gw.failAround = v; },
    /** the engine's own per-minute search budget (120): a fresh engine process, for a file that searches a lot in one minute */
    resetEngineBudgets: async () => { await stack.engine.restart(); },
    /** every conversation is read (what a person who has been through them has): through the real read route, as the page does */
    readAll: async () => {
      const list = await api.get("threads");
      for (const t of list.threads ?? []) await api.post("threads/read", { tid: t.tid });
    },
    markUnread: async (tid) => { stack.engine.seed(tid, [{ role: "assistant", text: "رد جديد", at: Date.now() }]); stack.engine.emit("chat.final", tid); },
    setCaps: async (caps) => {
      const env = {}; for (const [cap, flag] of Object.entries(FLAG)) env[flag] = caps[cap] === false ? null : "on";
      gw.dropFeatures = caps.history_around === false ? ["history.around.v1"] : [];
      await stack.restartApi({ env });
    } };
}

/** Opens /chat (optionally a conversation) and waits until the conversation screen is ready. */
export async function openChat(page, web, tid) {
  // the owner's scope (GET /api/auth/status) decides where drafts are kept: wait for it, as a person would before typing
  const status = page.waitForResponse((r) => r.url().includes("/api/auth/status"), { timeout: 30_000 }).catch(() => null);
  await page.goto(`${web}/chat${tid ? `?c=${tid}` : ""}`);
  await status;
  await page.getByRole("textbox", { name: "اكتب رسالة" }).waitFor({ timeout: 30_000 });
  if (tid) {
    // ?c= is checked with the API first; until then the legacy conversation is open: wait for THIS conversation's title
    const t = (await (await page.request.get(`${web}/api/basht/threads/${tid}`)).json()).thread?.title;
    if (t) await page.locator(".chat-head .who-name", { hasText: t }).waitFor({ timeout: 20_000 });
  }
}
