// B6-4 CHAIN ENGINE: the REAL engine bridge (openclaw-railway-template `src/app-bridge.js` and everything it mounts: the thread routes,
// search.scope.v2, history.around.v1, /events, /status, the REAL gateway link and write link with their ring, epoch and closed validators)
// in front of a FAKE OpenClaw GATEWAY. Only the gateway is a stand-in: an in-process WebSocket the links connect to (the `WebSocketImpl`
// seam the engine's own tests use), plus the two other gateway surfaces the bridge reads (`gatewayCall` = sessions.search/describe/patch/
// models.list, and `fetchImpl` = POST /tools/invoke sessions_list). Test data only; nothing real is called.
//
//   const eng = await startChainEngine({ certDir, token, engineDir? });   eng.url · eng.caFile · eng.state · eng.gw · eng.stop()
//
// `engineDir` (or env BASHT_ENGINE_DIR): a checkout of the engine repo (openclaw-railway-template) with its node_modules installed.
//
// What the fake gateway models (all of it OpenClaw-shaped, as the engine's own tests do):
//   sessions     app threads `agent:main:app:owner:<tid>`, the legacy `agent:main:app:owner`, `agent:main:main`, the owner's WhatsApp DM,
//                a WhatsApp GROUP, another contact's DM, ANOTHER AGENT's sessions (`agent:other:*`), a cron session
//   chat.history newest page, and an ANCHORED window (`messageId`): `limit` rows centred on the anchor + `anchor.hasOlder/hasNewer`
//   chat.send    on the write link: ack {runId, status started|in_flight|ok} (idempotent by idempotencyKey), user row tagged `<K>:user`,
//                `chat` delta + final events to every link, then the assistant row (`rep.holdMs` / `rep.replyMs` control the timing)
//   sessions.search  a substring search over the keys it is ASKED about, plus whatever `leak` rows a test plants (rows the bridge must drop)
//   events       every `chat` final/error reaches the real link's ring (`emit`), the epoch changes with `restart()`
//
// Facade shared with the B4/B5 fake engine (fake-engine.mjs) so the chat-ui specs run on either: seed · seedKey · thread · emit · restartFeed ·
// state.{threads, keyRows, calls} · sendCalls.  New here: eng.gw (searches, leak, indexing, failSearch, features, holdMs...) and restart().
import { createServer } from "node:https";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { randomUUID } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { streamChunks } from "./chat-fixtures.mjs";

export const MAIN_KEY = "agent:main:main";
export const OWNER_NUMBER = "+966500000000";
export const WA_OWNER_KEY = `agent:main:whatsapp:direct:${OWNER_NUMBER}`;
export const WA_GROUP_KEY = "agent:main:whatsapp:group:120363000000000000@g.us";
export const WA_OTHER_KEY = "agent:main:whatsapp:direct:+966511111111";
export const OTHER_AGENT_KEY = "agent:other:main";
export const OTHER_AGENT_OWNER_DM_KEY = `agent:other:whatsapp:direct:${OWNER_NUMBER}`;
export const CRON_KEY = "agent:main:cron:job1";
const LEGACY_KEY = "agent:main:app:owner";
const THREAD_KEY = /^agent:main:app:owner:([0-9a-f]{32})$/;

export const engineDirFromEnv = () => process.env.BASHT_ENGINE_DIR ? resolve(process.env.BASHT_ENGINE_DIR) : null;

export async function startChainEngine({ certDir, token, engineDir = engineDirFromEnv(), threads = true, env = {} }) {
  if (!engineDir) throw new Error("set BASHT_ENGINE_DIR to a checkout of the engine repo (openclaw-railway-template) with node_modules installed");
  const imp = (f) => import(pathToFileURL(join(engineDir, "src", f)).href);
  const eRequire = createRequire(join(engineDir, "package.json"));
  const express = eRequire("express");
  const { createAppBridge } = await imp("app-bridge.js");
  const { createGatewayLink, LINK_SCOPES } = await imp("gateway-link.js");
  const { createGatewayWriteLink, WRITE_LINK_CONFIG } = await imp("gateway-write-link.js");
  // B7: with BASHT_FILES=on the REAL document wiring of the engine (store, staging, extractor gate, taint marker, outbox) is injected exactly as server.js does
  const filesOn = env?.BASHT_FILES === "on";
  const { createFilesDeps } = filesOn ? await imp("files-wiring.js") : {};

  execFileSync("openssl", ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", join(certDir, "engine-key.pem"), "-out", join(certDir, "engine-cert.pem"),
    "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"], { stdio: "ignore" });
  const configPath = join(certDir, "openclaw.json");
  // the owner's number is an owner; main is owner-only (per-peer DM scope), so `include: ["main"]` is allowed
  writeFileSync(configPath, JSON.stringify({ commands: { ownerAllowFrom: [`whatsapp:${OWNER_NUMBER}`] }, session: { dmScope: "per-channel-peer" } }));
  mkdirSync(join(certDir, "state"), { recursive: true }); mkdirSync(join(certDir, "workspace"), { recursive: true });

  // ── the fake gateway's state ──
  const state = {
    threads: new Map(),   // tid ("legacy" | 32 hex) -> { rows, archived, started, lastActivityAt }
    keyRows: new Map(),   // any other session key -> rows (main, WhatsApp, other agents, cron)
    runs: new Map(),      // K -> { key, status, text }
    calls: [],            // the bridge's HTTP surface as the API used it: { method, path, body }
    seq: 0,
  };
  /** knobs a test turns */
  const gw = {
    requests: [],         // every gateway request over the links / gatewayCall: { via, method, params }
    searches: [],         // sessions.search calls: { query, keys, limit }
    leak: [],             // extra sessions.search rows the gateway "returns" no matter what was asked (group, other contact, other agent, forged tid)
    indexing: false, failSearch: 0, searchDelayMs: 0,
    searchRows: null,     // (query, keys) => rows | null : a test replaces the matching (e.g. to plant secrets in snippets)
    dropFeatures: [],     // features the engine does NOT advertise in /status (an engine from before B6)
    truncate: false,      // the extended search answers its full limit (the bridge then says `truncated`)
    failAround: false,    // GET /threads/:tid/history?around= answers 500 (the engine refuses `around`: the app pages back with before= instead)
    holdMs: 0,            // the assistant's reply is held this long after the user row (a test makes "unread after a reply" deterministic)
    replyMs: 300,
    sockets: new Set(),
    epochs: 0,
    logs: [],             // the bridge's own log lines (warnings), kept in memory only
  };
  const rowId = () => `row${String(++state.seq).padStart(6, "0")}`; // the same ids as the fake engine (fake-engine.mjs): specs name them
  const rowsFor = (key, create = false) => {
    if (key === LEGACY_KEY) return thread("legacy").rows;
    const m = THREAD_KEY.exec(key);
    if (m) return create || state.threads.has(m[1]) ? thread(m[1]).rows : null;
    return state.keyRows.get(key) ?? (create ? (state.keyRows.set(key, []), state.keyRows.get(key)) : null);
  };
  const thread = (tid) => { if (!state.threads.has(tid)) state.threads.set(tid, { rows: [], archived: false, started: false, lastActivityAt: null }); return state.threads.get(tid); };
  const keyOfTid = (tid) => (tid === "legacy" ? LEGACY_KEY : `${LEGACY_KEY}:${tid}`);
  /** a stored row (the facade's {role, text, at}) as the gateway returns it */
  const gwRow = (r) => ({ role: r.role, content: [{ type: "text", text: r.text }], stopReason: "stop", timestamp: r.at, provider: "mock", model: "echo",
    __openclaw: { id: r.id, ...(r.runId ? (r.role === "user" ? { idempotencyKey: `${r.runId}:user` } : { runId: r.runId }) : {}) } });
  const touch = (key) => { const m = THREAD_KEY.exec(key); if (m) { const t = thread(m[1]); t.started = true; t.lastActivityAt = Date.now(); } else if (key === LEGACY_KEY) { const t = thread("legacy"); t.started = true; t.lastActivityAt = Date.now(); } };

  // ── gateway methods (over the admin link and the write link) ──
  const hello = (write) => ({ type: "hello-ok", auth: { scopes: [...(write ? WRITE_LINK_CONFIG.scopes : LINK_SCOPES)] }, policy: { tickIntervalMs: 15000, maxPayload: 26214400, attachments: { maxBytes: 19464192, maxImageBytes: 6291456 } } });
  const history = (p) => {
    const rows = (rowsFor(p.sessionKey) ?? []).map(gwRow);
    const limit = Math.max(1, Math.min(200, Number(p.limit) || 50));
    if (!p.messageId) return { messages: rows.slice(-limit), hasMore: rows.length > limit };
    const at = rows.findIndex((m) => m.__openclaw.id === p.messageId);
    if (at < 0) return { messages: rows.slice(-limit), anchor: { hasOlder: true } };
    const lo = Math.max(0, at - Math.floor(limit / 2)), hi = Math.min(rows.length, lo + limit);
    return { messages: rows.slice(lo, hi), anchor: { hasOlder: lo > 0, hasNewer: hi < rows.length } };
  };
  const activeRuns = () => [...state.runs.values()].filter((r) => r.status === "running");
  const describe = (key) => {
    const rows = rowsFor(key); const m = THREAD_KEY.exec(key);
    const t = m ? state.threads.get(m[1]) : key === LEGACY_KEY ? state.threads.get("legacy") : null;
    if (!rows || !rows.length || !t) return { session: null };
    const last = [...state.runs.entries()].filter(([, r]) => r.key === key).at(-1);
    return { session: { key, sessionId: `sid-${key}`, archived: t.archived === true, updatedAt: t.lastActivityAt, lastActivityAt: t.lastActivityAt,
      hasActiveRun: activeRuns().some((r) => r.key === key), ...(last ? { lastRunId: last[0] } : {}) } };
  };
  // the gateway's heartbeat: the links drop a connection that is silent for 2.5 tick intervals (gateway-link.js watchdog)
  const ticker = setInterval(() => { for (const s of [...gw.sockets]) s.deliver({ type: "event", event: "tick", payload: { ts: Date.now() } }); }, 5_000);
  ticker.unref();
  const broadcast = (event, payload) => { for (const s of [...gw.sockets]) s.deliver({ type: "event", event, payload }); };
  const finishRun = (K, run, message, fixedReply = null) => {
    if (run.status !== "running") return;
    const reply = fixedReply ?? `رد باشت على: ${message.replace(/#\w+/g, "").trim()}`;
    run.status = "done"; run.text = reply;
    rowsFor(run.key, true).push({ id: rowId(), role: "assistant", text: reply, at: Date.now(), runId: K });
    touch(run.key);
    broadcast("chat", { runId: K, sessionKey: run.key, state: "final", stopReason: "stop", message: { role: "assistant", content: [{ type: "text", text: reply }], stopReason: "stop" } });
  };
  const chatSend = (p) => {
    const K = p.idempotencyKey, qualified = `agent:main:${p.sessionKey}`;
    if (state.runs.has(K)) return { runId: K, status: state.runs.get(K).status === "running" ? "in_flight" : "ok" };
    const t = THREAD_KEY.exec(qualified) ? thread(THREAD_KEY.exec(qualified)[1]) : null;
    if (t?.archived) throw Object.assign(new Error("session is archived"), { code: "invalid_request" });
    rowsFor(qualified, true).push({ id: rowId(), role: "user", text: p.message, at: Date.now(), runId: K });
    touch(qualified);
    const run = { key: qualified, status: "running", text: "" }; state.runs.set(K, run);
    if (/#stream/.test(p.message)) {                                // (B5 perf) a reply that grows in steps of ~400 characters every 300 ms, up to ~8k characters
      const chunks = streamChunks();
      chunks.forEach((c, i) => setTimeout(() => { if (run.status === "running") broadcast("chat", { runId: K, sessionKey: qualified, state: "delta", deltaText: c, replace: true }); }, 300 * (i + 1)));
      setTimeout(() => finishRun(K, run, p.message, chunks.at(-1)), 300 * (chunks.length + 1));
      return { runId: K, status: "started" };
    }
    setTimeout(() => broadcast("chat", { runId: K, sessionKey: qualified, state: "delta", deltaText: "…" }), 40);
    setTimeout(() => finishRun(K, run, p.message), gw.holdMs + (/#slow/.test(p.message) ? 6000 : gw.replyMs));
    return { runId: K, status: "started" };
  };
  const methods = {
    "chat.history": history,
    "agent.wait": (p) => ({ runId: p.runId, status: state.runs.get(p.runId)?.status === "done" ? "ok" : "timeout" }),
    "sessions.list": () => { const a = activeRuns(); return { totalCount: a.length, sessions: a.map((r) => ({ key: r.key })), hasMore: false }; },
    "sessions.describe": (p) => describe(p.key),
    "cron.list": () => ({ jobs: [], hasMore: false }),
    "exec.approval.list": () => [], "plugin.approval.list": () => [], "openclaw.approval.list": () => [],
    "chat.send": chatSend,
    "chat.abort": (p) => { const r = state.runs.get(p.runId); if (r?.status === "running") { r.status = "stopped"; return { aborted: true }; } return { aborted: false }; },
    "sessions.patch": () => ({ ok: true }),
    "models.list": () => ({ models: [{ id: "mock/echo", name: "Echo", provider: "mock", contextWindow: 8000, reasoning: false, input: ["text"] }] }),
  };
  /** sessions.search: substring (case-insensitive, NO Arabic folding: a real engine's search is not the API's variants) over the keys asked */
  const search = async (p) => {
    gw.searches.push({ query: p.query, keys: [...p.sessionKeys], limit: p.limit, at: Date.now() });
    if (gw.searchDelayMs) await new Promise((r) => setTimeout(r, gw.searchDelayMs));
    if (gw.failSearch > 0) { gw.failSearch--; throw Object.assign(new Error("search unavailable"), { code: "unavailable" }); }
    const q = String(p.query).toLowerCase();
    let results = gw.searchRows ? gw.searchRows(p.query, p.sessionKeys) : null;
    if (!results) {
      results = [];
      for (const key of p.sessionKeys) for (const r of rowsFor(key) ?? []) if (r.text.toLowerCase().includes(q)) results.push({ sessionKey: key, messageId: r.id, role: r.role, timestamp: r.at, snippet: r.text.slice(0, 200) });
      results.sort((a, b) => b.timestamp - a.timestamp);
      results = results.slice(0, p.limit);
    }
    if (gw.truncate && p.sessionKeys.length) {                    // a full answer: the bridge reads "this call may have had more" and says truncated
      const model = results[0] ?? { sessionKey: p.sessionKeys[0], role: "user", timestamp: Date.now(), snippet: "نتيجة" };
      for (let i = results.length; i < p.limit; i++) results.push({ ...model, messageId: `pad${String(i).padStart(6, "0")}`, timestamp: model.timestamp - i });
    }
    return { results: [...results, ...gw.leak], ...(gw.indexing ? { indexing: true } : {}) };
  };
  const gatewayCall = async (method, params) => {
    gw.requests.push({ via: "call", method, params });
    if (method === "sessions.search") return search(params);
    const h = methods[method]; if (!h) throw new Error(`unexpected gateway call ${method}`);
    return h(params);
  };
  /** sessions_list over POST /tools/invoke (paged by 100): EVERY session the gateway has, readable or not: the bridge filters */
  const sessionRows = () => {
    const rows = [{ key: LEGACY_KEY, channel: "app" }, { key: MAIN_KEY, channel: "main" }, { key: WA_OWNER_KEY, channel: "whatsapp" }, { key: WA_GROUP_KEY, channel: "whatsapp" },
      { key: WA_OTHER_KEY, channel: "whatsapp" }, { key: OTHER_AGENT_KEY, channel: "main" }, { key: OTHER_AGENT_OWNER_DM_KEY, channel: "whatsapp" }, { key: CRON_KEY, channel: "cron" }];
    for (const tid of state.threads.keys()) if (tid !== "legacy") rows.push({ key: keyOfTid(tid), channel: "app" });
    for (const key of state.keyRows.keys()) if (!rows.some((r) => r.key === key)) rows.push({ key, channel: key.includes(":whatsapp:") ? "whatsapp" : "main" });
    return rows.map((r, i) => ({ ...r, updatedAt: Date.now() - i * 1000, status: "idle" }));
  };
  const fetchImpl = async (url, opts) => {
    const body = JSON.parse(opts.body);
    gw.requests.push({ via: "http", method: body.tool, params: body.args });
    if (String(url).endsWith("/tools/invoke") && body.tool === "sessions_list") {
      const off = body.args?.offset ?? 0, all = sessionRows(), page = all.slice(off, off + 100);
      return Response.json({ ok: true, result: { details: { sessions: page, hasMore: off + 100 < all.length, nextOffset: off + 100 } } });
    }
    if (String(url).endsWith("/tools/invoke") && body.tool === "sessions_history") {   // the legacy readable-key history: the newest rows, as a tool answer
      const limit = Math.max(1, Math.min(200, Number(body.args?.limit) || 50)), all = (rowsFor(body.args?.sessionKey) ?? []).map(gwRow);
      return Response.json({ ok: true, result: { details: { messages: all.slice(-limit), hasMore: all.length > limit } } });
    }
    return Response.json({ ok: false, error: { type: "not_found" } }, { status: 404 });
  };

  // ── the WebSocket the two links connect to ──
  const socketClass = (write) => class FakeWS {
    constructor() { this.closed = false; this.readyState = 1; this.write = write; gw.sockets.add(this); setImmediate(() => this.deliver({ type: "event", event: "connect.challenge", payload: {} })); }
    deliver(f) { if (!this.closed) this.onmessage?.({ data: JSON.stringify(f) }); }
    send(raw) {
      const f = JSON.parse(raw);
      const reply = (ok, payload, error) => setImmediate(() => this.deliver({ type: "res", id: f.id, ok, payload, error }));
      if (f.method === "connect") return reply(true, hello(write));
      gw.requests.push({ via: write ? "write" : "link", method: f.method, params: f.params });
      const h = methods[f.method];
      if (!h) return reply(false, null, { code: "invalid_request", message: `unknown method ${f.method}` });
      try { reply(true, h(f.params ?? {})); } catch (e) { reply(false, null, { code: e.code ?? "error", message: String(e.message) }); }
      return undefined;
    }
    close() { this.closed = true; this.readyState = 3; gw.sockets.delete(this); setImmediate(() => this.onclose?.({})); }
  };

  // ── the REAL bridge, rebuilt on restart() (a new link = a new ring and a new epoch) ──
  const OPEN_GATE = Object.freeze({ isOpen: () => true, reason: () => null, status: () => ({ state: "verified", verified: true, reason: null, checks: [] }) });
  let current = null;
  const build = () => {
    const link = createGatewayLink({ url: "ws://fake", token: "synthetic-gateway-token-0123456789abcdef", WebSocketImpl: socketClass(false), threads });
    const writeLink = threads ? createGatewayWriteLink({ url: "ws://fake", token: "synthetic-gateway-token-0123456789abcdef", WebSocketImpl: socketClass(true) }) : null;
    const router = createAppBridge({ token, gatewayUrl: "http://gw.invalid", gatewayToken: "synthetic-gateway-token-0123456789abcdef", configPath, fetchImpl, gatewayCall, link, writeLink,
      log: { info() {}, warn: (...a) => gw.logs.push(a.join(" ")), error: (...a) => gw.logs.push(a.join(" ")) },
      stateDir: join(certDir, "state"), workspaceDir: join(certDir, "workspace"), env: threads ? { BASHT_THREADS: "on", ...env } : { ...env }, threadsGate: OPEN_GATE,
      ...(filesOn ? { filesDeps: createFilesDeps({ env: { ...process.env, ...env }, stateDir: join(certDir, "state"), workspaceDir: join(certDir, "workspace") }) } : {}) });
    link.start(); writeLink?.start();
    return { router, link, writeLink };
  };
  const ready = async (c) => { const t0 = Date.now(); while (!(c.link.isUp() && (!c.writeLink || c.writeLink.isUp())) && Date.now() - t0 < 10_000) await new Promise((r) => setTimeout(r, 20)); };
  current = build(); await ready(current);

  const app = express();
  app.get("/healthz", (_req, res) => res.json({ ok: true, gateway: "ready" })); // the wrapper's own health (the API's BASHT "connected" probe reads it)
  app.use("/app/v1", (req, res, next) => {
    const path = req.url.split("?")[0];
    let body = null;
    // the request log (the same shape the fake engine keeps): body only for small JSON posts, read again by the bridge's own parser
    state.calls.push({ method: req.method, path: req.url, body: null });
    if (gw.failAround && /^\/threads\/[^/]+\/history\?.*\baround=/.test(req.url)) return res.status(500).json({ ok: false, error: "boom" });
    // an engine from before B6 does not advertise what is dropped
    if (path === "/status" && gw.dropFeatures.length) {
      const json = res.json.bind(res);
      res.json = (j) => json(j && Array.isArray(j.features) ? { ...j, features: j.features.filter((f) => !gw.dropFeatures.includes(f)) } : j);
    }
    void body;
    current.router(req, res, next);
  });
  app.use((_req, res) => res.status(404).json({ ok: false, error: "not_found" }));
  const server = createServer({ key: readFileSync(join(certDir, "engine-key.pem")), cert: readFileSync(join(certDir, "engine-cert.pem")) }, app);
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;

  /** The engine process restarts: every connection drops, the links reconnect, a NEW epoch (the ring starts over). The gateway's data stays. */
  const restart = async () => {
    const old = current;
    server.closeAllConnections();
    old.link.stop?.(); old.writeLink?.stop?.();
    for (const s of [...gw.sockets]) s.close();
    current = build(); gw.epochs++;
    await ready(current);
  };
  const eng = {
    url: `https://localhost:${port}`, caFile: join(certDir, "engine-cert.pem"), state, gw, thread, restart, boot: () => current.link.epoch,
    /** test data: rows put into a conversation's history (oldest first); marks it started */
    seed: (tid, rows) => { const t = thread(tid); t.started = true; for (const r of rows) t.rows.push({ id: rowId(), media: [], ...r }); t.lastActivityAt = Date.now(); },
    seedKey: (key, rows) => { state.keyRows.set(key, rows.map((r) => ({ id: rowId(), media: [], ...r }))); },
    /** a gateway `chat` event for a conversation (the real link turns it into a ring record with `thread`) */
    emit: (type, tid = null) => { if (!tid) return; broadcast("chat", { runId: randomUUID(), sessionKey: keyOfTid(tid), state: type === "chat.error" ? "error" : "final" }); },
    restartFeed: () => restart(),
    sendCalls: () => state.calls.filter((c) => c.method === "POST" && /\/threads\/[^/]+\/send$/.test(c.path)).length,
    gatewaySendCalls: () => gw.requests.filter((r) => r.method === "chat.send").length,
    ownerNumber: OWNER_NUMBER,
    stop: () => new Promise((r) => { clearInterval(ticker); try { current.link.stop?.(); current.writeLink?.stop?.(); } catch { /* ignore */ } server.closeAllConnections(); server.close(() => r()); }),
  };
  return eng;
}
