// B6-4 chain fixtures: one stack per spec FILE (a disposable PostgreSQL database, the real API, `next start`, the REAL engine bridge over a
// fake gateway), owners as plain HTTP clients of the BFF (a device = one login = one session cookie), and a few engine/DB helpers.
import { test as base, expect } from "@playwright/test";
import { startThreadsStack } from "../threads-stack.mjs";
import { engineDirFromEnv } from "../chain-engine.mjs";

export { expect };
export const tick = (ms) => new Promise((r) => setTimeout(r, ms));
export const DAY = 24 * 3600_000;

/** One device of the owner: an HTTP client of the BFF with its own session cookie. */
export async function newDevice(stack) {
  const cookie = await stack.login();
  const base = (extra = {}) => ({ cookie, origin: stack.web, "sec-fetch-site": "same-origin", ...extra });
  const call = async (method, path, body, { headers = {}, signal } = {}) => {
    const r = await fetch(`${stack.web}/api/basht/${path}`, { method, headers: base({ ...(body !== undefined ? { "content-type": "application/json" } : {}), ...headers }), body: body !== undefined ? JSON.stringify(body) : undefined, signal });
    const text = await r.text(); let json = null; try { json = JSON.parse(text); } catch { /* not json */ }
    return { status: r.status, json, text, headers: r.headers };
  };
  return { cookie, headers: base, call, get: (p) => call("GET", p), post: (p, b = {}) => call("POST", p, b) };
}

export const test = base.extend({
  stackPool: [async ({}, provide) => {
    const pool = { current: null, file: null };
    try { await provide(pool); } finally { if (pool.current) await pool.current.stop(); }
  }, { scope: "worker" }],
  /** per file (test.use): `{ flags: { BASHT_SYNC: false } }`, `{ apiEnv: {...} }` */
  stackOptions: [{}, { option: true }],
  stack: [async ({ stackPool, stackOptions }, provide, testInfo) => {
    const dsn = process.env.SAFWAN_TEST_DATABASE_URL;
    if (!dsn) throw new Error("set SAFWAN_TEST_DATABASE_URL to a disposable PostgreSQL superuser DSN");
    const engineDir = engineDirFromEnv();
    if (!engineDir) throw new Error("set BASHT_ENGINE_DIR to a checkout of the engine repo (openclaw-railway-template, node_modules installed)");
    if (stackPool.file !== testInfo.file) {
      if (stackPool.current) await stackPool.current.stop();
      stackPool.current = null;
      stackPool.current = await startThreadsStack({ dsn, chain: true, engineDir, ...stackOptions });
      stackPool.file = testInfo.file;
    }
    await provide(stackPool.current);
  }, { timeout: 240_000 }],
  /** the owner's first device, plus helpers bound to the engine */
  owner: async ({ stack }, provide) => {
    const dev = await newDevice(stack);
    const engine = stack.engine;
    /** a conversation (created through the BFF, as the app does) with `rows` of history in the fake gateway */
    const thread = async (title, rows = []) => {
      const r = await dev.post("threads", { title });
      if (r.status !== 200) throw new Error(`create thread ${r.status} ${r.text}`);
      const tid = r.json.thread.tid;
      if (rows.length) engine.seed(tid, rows);
      return tid;
    };
    await provide({ ...dev, stack, engine, gw: engine.gw, thread, device: () => newDevice(stack) });
  },
});

/** n alternating user/assistant rows, oldest first, ending at `end` ms */
export const rows = (n, text = (i) => `سطر رقم ${i + 1}`, end = Date.now()) => Array.from({ length: n }, (_, i) => ({ role: i % 2 ? "assistant" : "user", text: text(i), at: end - (n - i) * 60_000 }));
