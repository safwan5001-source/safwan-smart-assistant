// Generates tests/fixtures/basht-threads-contract.json: the ENGINE's thread contract (P2-B4-1), read from the engine's own code.
//
//   node services/api/tests/fixtures/gen_basht_threads_contract.mjs /path/to/openclaw-railway-template > services/api/tests/fixtures/basht-threads-contract.json
//   (ENGINE_COMMIT=<sha> names the commit when the path is an export, e.g. `git archive <sha>`, with the engine's node_modules linked)
//
// Nothing here is typed by hand from the docs: the constants are imported from the engine's modules, and every response is the
// REAL bridge router's answer (createAppBridge with BASHT_THREADS=on) to a scenario driven through fakes of the admin link, the
// write link and the gateway HTTP side, the same fakes the engine's own tests use (src/app-bridge-threads.test.mjs), with the REAL
// link validators. The clock and the link epoch are fixed so the output is byte-stable for one engine commit.
// The API's tests (tests/test_basht_threads_contract.py) read this file: a changed engine contract changes this file, and the
// API's classification of every recorded answer is re-checked against it (drift fails a test instead of reaching production).
import crypto from "node:crypto";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import { createRequire } from "node:module";
import path from "node:path";
import { pathToFileURL } from "node:url";

const engine = path.resolve(process.argv[2] ?? "");
if (!fs.existsSync(path.join(engine, "src/app-bridge-threads.js"))) {
  console.error("usage: node gen_basht_threads_contract.mjs <engine checkout>");
  process.exit(2);
}
const imp = (rel) => import(pathToFileURL(path.join(engine, rel)).href);
const express = createRequire(path.join(engine, "package.json"))("express");
const { createAppBridge } = await imp("src/app-bridge.js");
const threadsMod = await imp("src/app-bridge-threads.js");
const keys = await imp("src/thread-keys.js");
const { SESSIONS_CAP_PARAMS, validateLinkRequest } = await imp("src/gateway-link.js");

const APP_TOKEN = "synthetic-app-token-0123456789abcdef0123";
const A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const K = (n) => `${String(n).repeat(8).slice(0, 8)}-${String(n).repeat(4).slice(0, 4)}-4${String(n).repeat(3).slice(0, 3)}-8${String(n).repeat(3).slice(0, 3)}-${String(n).repeat(12).slice(0, 12)}`;
const EPOCH = "a1b2c3d4e5f6";
const NOW = 1_764_300_000_000; // fixed clock (ms)
const QA = `agent:main:app:owner:${A}`;
const sha = (s) => crypto.createHash("sha256").update(s).digest("hex");
const err = (code, extra = {}) => Object.assign(new Error(extra.message ?? code), { code, ...extra });

function fakeLink() {
  return {
    up: true, epoch: EPOCH, requests: [], active: [], sessions: {}, history: {}, waits: {}, failCap: false, threads: true, waitError: null,
    isUp() { return this.up; }, approvalsSynced() { return true; }, serverVersion: () => null, setDecorator() {},
    status() { return { state: this.up ? "up" : "down", pendingApprovals: 0 }; },
    approvalDeadline: () => null, pendingKind: () => null, forgetApproval() {}, approvalThreadOf: () => "unknown",
    events: () => ({ epoch: EPOCH, latest: 0, oldest: null, truncated: false, events: [] }), waitForEvents: () => Promise.resolve(),
    async request(method, params) {
      const refused = validateLinkRequest(method, params, { threads: this.threads });
      if (refused) throw Object.assign(new Error(refused), { code: refused });
      this.requests.push({ method, params });
      if (method === "sessions.list") {
        if (JSON.stringify(params) === JSON.stringify(SESSIONS_CAP_PARAMS)) {
          if (this.failCap) throw err("timeout");
          return { totalCount: this.active.length, sessions: this.active.map((key) => ({ key, hasActiveRun: true })) };
        }
        return { totalCount: 0, sessions: [] };
      }
      if (method === "cron.list") return { jobs: [], hasMore: false };
      if (method === "sessions.describe") return { session: this.sessions[params.key] ?? null };
      if (method === "chat.history") {
        if (this.failHistory) throw err("timeout");
        const h = this.history[params.sessionKey];
        return typeof h === "function" ? h(params) : h ?? { messages: [] };
      }
      if (method === "agent.wait") { if (this.waitError) throw this.waitError; return { status: this.waits[params.runId] ?? "timeout" }; }
      if (method.endsWith(".approval.list")) return [];
      throw new Error(`unexpected link ${method}`);
    },
  };
}

function fakeWriteLink() {
  return {
    epoch: "ffffffffffff", config: { profile: "A" }, sends: [], aborts: [], listeners: new Set(), behave: null,
    isUp: () => true, status: () => ({ state: "up" }), limits: () => ({ maxPayload: 26214400, maxBytes: 19464192, maxImageBytes: 6291456 }),
    onEvent(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); },
    emit(name, p) { for (const fn of this.listeners) fn(name, p); },
    async chatSend(p) { this.sends.push(p); if (this.behave) return this.behave(p); return { runId: p.idempotencyKey, status: "started" }; },
    async chatAbort(p) { this.aborts.push(p); return { ok: true, aborted: true, runIds: [p.runId] }; },
  };
}

const fakeFetch = async (url) => (String(url).endsWith("/tools/invoke")
  ? Response.json({ ok: true, result: { details: { sessions: [], hasMore: false, messages: [] } } })
  : new Response("data: [DONE]\n\n", { status: 200 }));

async function bridge({ threads = true, link = fakeLink(), writeLink = fakeWriteLink() } = {}) {
  const gatewayCall = async (method, params) => {
    if (method === "sessions.describe") return { session: link.sessions[params.key] ?? null };
    if (method === "models.list") return { models: [{ id: "mock/echo", provider: "mock", available: true, selectable: true }] };
    if (method === "sessions.patch") return { ok: true };
    if (method === "sessions.reset") return { ok: true, key: params.key };
    if (method === "sessions.search") return { results: params.sessionKeys.map((k, i) => ({ sessionKey: k, messageId: `msg00${i}x`, role: "user", timestamp: NOW - 5, snippet: "hello there" })) };
    throw new Error(`unexpected ${method}`);
  };
  const rawSend = writeLink.chatSend.bind(writeLink);
  writeLink.chatSend = async (p) => {
    const ack = await rawSend(p);
    const q = `agent:main:${p.sessionKey}`;
    if (!link.sessions[q]) link.sessions[q] = { key: q, sessionId: `sid-${p.sessionKey}` };
    return ack;
  };
  const router = createAppBridge({ token: APP_TOKEN, gatewayUrl: "http://gw.invalid", gatewayToken: "synthetic-gateway-token-0123456789abcdef",
    configPath: "/nonexistent/openclaw.json", fetchImpl: fakeFetch, gatewayCall, link, writeLink, log: { warn() {}, info() {}, error() {} },
    env: threads ? { BASHT_THREADS: "on" } : {}, recentAcceptMs: 0, now: () => NOW });
  const app = express(); app.use("/app/v1", router);
  const server = http.createServer(app);
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const base = `http://127.0.0.1:${server.address().port}/app/v1`;
  const call = async (method, p, body) => {
    const res = await fetch(base + p, { method, headers: { authorization: `Bearer ${APP_TOKEN}`, "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body) });
    const text = await res.text();
    let json = null; try { json = JSON.parse(text); } catch { /* not JSON */ }
    return { status: res.status, body: json };
  };
  return { call, link, writeLink, close: () => new Promise((r) => server.close(r)) };
}

const cases = {};
async function record(name, note, setup, method, p, body, pick) {
  const b = await bridge(setup?.bridge ?? {});
  try {
    await setup?.before?.(b);
    const r = await b.call(method, p, body);
    cases[name] = { note, request: { method, path: p, ...(body === undefined ? {} : { body }) }, status: r.status, body: pick ? pick(r.body) : r.body };
  } finally { await b.close(); }
}
const send = (tid, k, extra = {}) => ["POST", `/threads/${tid}/send`, { message: "hello", clientMsgId: k, ...extra }];
const throwing = (e) => ({ before: (b) => { b.writeLink.behave = () => { throw e; }; } });

// ── /status ──
await record("status.flag_on", "GET /status with BASHT_THREADS=on (the thread part)", null, "GET", "/status", undefined,
  (j) => ({ features: j.features, writeLinkProfile: j.writeLinkProfile, threads: j.threads }));
await record("status.flag_off", "GET /status with the flag off (an engine without threads): no thread ids, no `threads`", { bridge: { threads: false } },
  "GET", "/status", undefined, (j) => ({ features: j.features, hasThreads: "threads" in j, hasWriteLinkProfile: "writeLinkProfile" in j }));
await record("route.flag_off", "every /threads/* route with the flag off (= an old engine)", { bridge: { threads: false } }, ...send(A, K(1)));

// ── send ──
await record("send.accepted", "202: accepted (a new conversation: sessionSha256 read after the ack)", null, ...send(A, K(1)));
await record("send.accepted_ack_ok", "202 ack ok: this id already ran to completion earlier (nothing runs now)",
  { before: (b) => { b.writeLink.behave = (p) => ({ runId: p.idempotencyKey, status: "ok" }); } }, ...send(A, K(1)));
await record("send.accepted_legacy", "202 for the legacy conversation", null, ...send("legacy", K(2)));
{
  const b = await bridge();
  try {
    await b.call(...send(A, K(1)));
    const r = await b.call(...send(A, K(1)));
    cases["send.already_sent"] = { note: "409 already_sent: NOT a definite refusal (the id may have been sent)", request: { method: "POST", path: `/threads/${A}/send`, body: { message: "hello", clientMsgId: K(1) } }, status: r.status, body: r.body };
  } finally { await b.close(); }
}
await record("send.already_sent_engine", "409 already_sent: the ENGINE knows the id (agent.wait ok) after a bridge restart",
  { before: (b) => { b.link.waits[K(1)] = "ok"; } }, ...send(A, K(1)));
await record("send.busy", "409 busy + busyThread (an app conversation is running)", { before: (b) => { b.link.active = [QA]; } }, ...send(B, K(1)));
await record("send.busy_legacy", "409 busy + busyThread legacy", { before: (b) => { b.link.active = ["agent:main:app:owner"]; } }, ...send(B, K(1)));
await record("send.busy_unknown", "503 busy_unknown: the cap read failed (fail closed)", { before: (b) => { b.link.failCap = true; } }, ...send(A, K(1)));
await record("send.archived", "409 archived (the pre-check)", { before: (b) => { b.link.sessions[QA] = { key: QA, sessionId: "sid-1", archived: true }; } }, ...send(A, K(1)));
await record("send.archived_engine", "409 archived (the engine refused: INVALID_REQUEST is archived)",
  throwing(err("INVALID_REQUEST", { refused: true, message: `Session "${QA}" is archived. Restore it before starting new work.` })), ...send(A, K(1)));
await record("send.conflict", "409 conflict (chat-request-conflict)", throwing(err("INVALID_REQUEST", { refused: true, reason: "chat-request-conflict" })), ...send(A, K(1)));
await record("send.cold", "409 cold (TRANSCRIPT_COLD)", throwing(err("UNAVAILABLE", { refused: true, message: "SessionTranscriptColdError: transcript is cold code=TRANSCRIPT_COLD" })), ...send(A, K(1)));
await record("send.engine_starting", "503 engine_starting (+ retryAfterMs)", throwing(err("UNAVAILABLE", { refused: true, reason: "startup-sidecars", retryAfterMs: 500, message: "chat.send unavailable during gateway startup" })), ...send(A, K(1)));
await record("send.engine_starting_precheck", "503 engine_starting from the already-used-id pre-check during startup",
  { before: (b) => { b.link.waitError = err("UNAVAILABLE", { refused: true, message: "agent.wait unavailable during gateway startup" }); } }, ...send(A, K(1)));
await record("send.not_written", "503 not_written (the frame was not written)", throwing(err("not_written")), ...send(A, K(1)));
await record("send.not_written_precheck_refused", "503 not_written reason precheck_refused (the engine refused the pre-check)",
  { before: (b) => { b.link.waitError = err("INVALID_REQUEST", { refused: true, message: "missing scope: operator.read" }); } }, ...send(A, K(1)));
await record("send.not_written_precheck_failed", "503 not_written reason precheck_failed (no answer to the pre-check)",
  { before: (b) => { b.link.waitError = err("timeout"); } }, ...send(A, K(1)));
await record("send.bad_request_tid", "400 bad_request reason bad_tid", null, ...send("AAAA", K(1)));
await record("send.bad_request_client_msg_id", "400 bad_request reason bad_client_msg_id", null, ...send(A, "AAAAAAAA-1111-4111-8111-111111111111"));
await record("send.bad_request_message", "400 bad_request reason bad_message", null, "POST", `/threads/${A}/send`, { message: "   ", clientMsgId: K(1) });
await record("send.command_not_allowed", "400 command_not_allowed", null, ...send(A, K(1), { message: "/status" }));
await record("send.too_large", "413 too_large (over the write link's hello limits, before writing)", throwing(err("too_large", { reason: "image_too_large" })), ...send(A, K(1)));
await record("send.too_large_engine", "413 too_large reason engine_limit", throwing(err("INVALID_REQUEST", { refused: true, message: "Error: attachment big.png: image exceeds size limit (6752083 > 6291456 bytes)" })), ...send(A, K(1)));
await record("send.outcome_unknown_ack_lost", "502 outcome_unknown ack_lost", throwing(err("ack_lost")), ...send(A, K(1)));
await record("send.outcome_unknown_ack_timeout", "502 outcome_unknown ack_timeout", throwing(err("ack_timeout")), ...send(A, K(1)));
await record("send.outcome_unknown_engine_refused", "502 outcome_unknown engine_refused (any other engine refusal)", throwing(err("INVALID_REQUEST", { refused: true, message: "changed while starting work" })), ...send(A, K(1)));
await record("send.outcome_unknown_exception", "502 outcome_unknown exception", throwing(new Error("socket hang up")), ...send(A, K(1)));
await record("send.outcome_unknown_unexpected_ack", "502 outcome_unknown unexpected_ack", { before: (b) => { b.writeLink.behave = () => ({ status: "weird" }); } }, ...send(A, K(1)));

// ── reconciliation (read-only) ──
await record("sends.found", "GET sends/:K: '<K>:user' found", { before: (b) => {
  b.link.history[QA] = { messages: [{ role: "user", idempotencyKey: `${K(1)}:user`, timestamp: NOW - 5, __openclaw: { id: "row0001" } }] }; b.link.waits[K(1)] = "ok";
} }, "GET", `/threads/${A}/sends/${K(1)}?since=${NOW - 60_000}`);
await record("sends.absent", "GET sends/:K: the whole history read, K absent (complete, not found)", null, "GET", `/threads/${A}/sends/${K(1)}?since=${NOW - 60_000}`);
await record("sends.incomplete", "GET sends/:K: could not read back far enough (complete:false)", { before: (b) => { b.link.failHistory = true; } },
  "GET", `/threads/${A}/sends/${K(1)}?since=${NOW - 60_000}`);

// ── resend ──
const resendBody = (extra = {}) => ({ message: "hello", originalAt: NOW - 60_000, sessionSha256: sha("sid-1"), ...extra });
const withSession = { before: (b) => { b.link.sessions[QA] = { key: QA, sessionId: "sid-1" }; } };
await record("resend.accepted", "202 resent:true (same id, one chat.send)", withSession, "POST", `/threads/${A}/sends/${K(1)}/resend`, resendBody());
await record("resend.refusal_final", "409 resend_not_allowed refusal_final", withSession, "POST", `/threads/${A}/sends/${K(1)}/resend`, resendBody({ previousRefusal: "conflict" }));
await record("resend.window", "409 resend_not_allowed window (> 24 h)", withSession, "POST", `/threads/${A}/sends/${K(1)}/resend`, resendBody({ originalAt: NOW - 24 * 3600_000 - 1 }));
await record("resend.session_changed", "409 resend_not_allowed session_changed", withSession, "POST", `/threads/${A}/sends/${K(1)}/resend`, resendBody({ sessionSha256: sha("sid-other") }));
await record("resend.already_received", "409 resend_not_allowed already_received", { before: (b) => {
  b.link.sessions[QA] = { key: QA, sessionId: "sid-1" };
  b.link.history[QA] = { messages: [{ role: "user", idempotencyKey: `${K(1)}:user`, timestamp: NOW - 10, __openclaw: { id: "row0002" } }] };
} }, "POST", `/threads/${A}/sends/${K(1)}/resend`, resendBody());
await record("resend.reconcile_incomplete", "409 resend_not_allowed reconcile_incomplete", { before: (b) => { b.link.sessions[QA] = { key: QA, sessionId: "sid-1" }; b.link.failHistory = true; } },
  "POST", `/threads/${A}/sends/${K(1)}/resend`, resendBody());
await record("resend.busy", "409 busy on resend (the cap)", { before: (b) => { b.link.sessions[QA] = { key: QA, sessionId: "sid-1" }; b.link.active = [`agent:main:app:owner:${B}`]; } },
  "POST", `/threads/${A}/sends/${K(1)}/resend`, resendBody());
{
  const b = await bridge();
  try {
    b.writeLink.behave = () => { throw err("ack_lost"); };
    await b.call(...send(A, K(1)));
    b.writeLink.behave = null;
    const r = await b.call("POST", `/threads/${A}/sends/${K(1)}/resend`, resendBody({ message: "other text" }));
    cases["resend.conflict"] = { note: "409 conflict: a resend whose body differs from the original", request: { method: "POST", path: `/threads/${A}/sends/${K(1)}/resend`, body: resendBody({ message: "other text" }) }, status: r.status, body: r.body };
    const o = await b.call("POST", `/threads/${B}/sends/${K(1)}/resend`, resendBody());
    cases["resend.other_thread"] = { note: "409 resend_not_allowed other_thread", request: { method: "POST", path: `/threads/${B}/sends/${K(1)}/resend`, body: resendBody() }, status: o.status, body: o.body };
  } finally { await b.close(); }
}

// ── review I-1: why the API resends a DEFINITE refusal as a new send (new id) rather than through the resend route ──
{
  // a conversation that already has turns; the send is refused by the cap (busy: the bridge never records the id)
  const b = await bridge();
  try {
    b.link.sessions[QA] = { key: QA, sessionId: "sid-1" };
    b.link.active = [`agent:main:app:owner:${B}`];
    const s = await b.call(...send(A, K(1)));
    b.link.active = [];
    const body = { message: "hello", originalAt: NOW - 60_000, sessionSha256: null, previousRefusal: "busy" };
    const r = await b.call("POST", `/threads/${A}/sends/${K(1)}/resend`, body);
    cases["review.busy_then_send"] = { note: "send refused busy in a conversation with turns", request: { method: "POST", path: `/threads/${A}/send`, body: { message: "hello", clientMsgId: K(1) } }, status: s.status, body: s.body };
    cases["review.resend_after_busy_null_hash"] = { note: "then the same-id resend with no session hash (the API has none for a refused send): session_changed, never accepted",
      request: { method: "POST", path: `/threads/${A}/sends/${K(1)}/resend`, body }, status: r.status, body: r.body };
    const n = await b.call(...send(A, K(2)));
    cases["review.successor_send"] = { note: "the path the API takes instead: a NEW id through the ordinary send route: 202",
      request: { method: "POST", path: `/threads/${A}/send`, body: { message: "hello", clientMsgId: K(2) } }, status: n.status, body: n.body };
  } finally { await b.close(); }
}
{
  // an unknown send after a bridge restart (no record of the id), existing session, no hash: the engine cannot tell -> closed for good
  const b = await bridge();
  try {
    b.link.sessions[QA] = { key: QA, sessionId: "sid-1" };
    const body = { message: "hello", originalAt: NOW - 60_000, sessionSha256: null };
    const r = await b.call("POST", `/threads/${A}/sends/${K(3)}/resend`, body);
    cases["review.resend_unknown_no_record_null_hash"] = { note: "unknown id, no bridge record, no hash, existing session: session_changed (final for that id)",
      request: { method: "POST", path: `/threads/${A}/sends/${K(3)}/resend`, body }, status: r.status, body: r.body };
  } finally { await b.close(); }
}

// ── runs ──
const ev = (b, p) => b.writeLink.emit("chat", { runId: K(1), sessionKey: QA, ...p });
async function runCase(name, note, fn) {
  const b = await bridge();
  try {
    await fn(b);
    const r = await b.call("GET", `/threads/${A}/runs/${K(1)}`);
    cases[name] = { note, request: { method: "GET", path: `/threads/${A}/runs/${K(1)}` }, status: r.status, body: r.body };
  } finally { await b.close(); }
}
await runCase("runs.running", "a live run (events: status + delta)", async (b) => {
  await b.call(...send(A, K(1))); ev(b, { seq: 1, state: "status", phase: "starting_model" }); ev(b, { seq: 2, state: "delta", deltaText: "partial" });
});
await runCase("runs.done", "a final reply event", async (b) => {
  await b.call(...send(A, K(1))); ev(b, { seq: 1, state: "final", message: { role: "assistant", content: [{ type: "text", text: "the answer" }] } });
});
await runCase("runs.done_truncated", "a final with stopReason length: done + truncated", async (b) => {
  await b.call(...send(A, K(1))); ev(b, { seq: 1, state: "final", stopReason: "length", message: { role: "assistant", stopReason: "length", content: [{ type: "text", text: "cut" }] } });
});
await runCase("runs.error", "an error event", async (b) => { await b.call(...send(A, K(1))); ev(b, { seq: 1, state: "error", errorMessage: "boom" }); });
await runCase("runs.error_rate_limited", "an error event of kind rate_limit: errorCode rate_limited", async (b) => {
  await b.call(...send(A, K(1))); ev(b, { seq: 1, state: "error", errorKind: "rate_limit", errorMessage: "429" });
});
await runCase("runs.stopped", "an aborted event", async (b) => { await b.call(...send(A, K(1))); ev(b, { seq: 1, state: "aborted" }); });
await runCase("runs.interrupted_resumed", "no live record; the engine continued K in another run after a restart: unknown + interrupted + resumed", async (b) => {
  b.link.history[QA] = { messages: [
    { role: "user", idempotencyKey: `${K(1)}:user`, content: "make the invoice", timestamp: NOW - 50, __openclaw: { id: "row0001" } },
    { role: "assistant", content: [{ type: "text", text: "starting" }], timestamp: NOW - 40, __openclaw: { id: "row0002", runId: K(1) } },
    { role: "assistant", content: [{ type: "text", text: "continuing after restart" }], stopReason: "stop", timestamp: NOW - 20,
      __openclaw: { id: "row0004", runId: "run-r2-event", turnBoundary: true, continuation: { source: "restart" } } }] };
});
await runCase("runs.done_from_history", "no live record; K's final row in history (after a bridge restart)", async (b) => {
  b.link.history[QA] = { messages: [
    { role: "user", idempotencyKey: `${K(1)}:user`, content: "hello", timestamp: NOW - 50, __openclaw: { id: "row0001" } },
    { role: "assistant", content: [{ type: "text", text: "the answer" }], stopReason: "stop", timestamp: NOW - 40, __openclaw: { id: "row0002", runId: K(1) } }] };
  b.link.waits[K(1)] = "ok";
});
await runCase("runs.done_text_pending", "agent.wait ok, K's final row not readable yet: done + textPending", async (b) => {
  b.link.history[QA] = { messages: [{ role: "user", idempotencyKey: `${K(1)}:user`, content: "hello", timestamp: NOW - 5, __openclaw: { id: "row0001" } }] };
  b.link.waits[K(1)] = "ok";
});
await runCase("runs.done_incomplete", "agent.wait ok, no final row 30 s after K's last row: done + incomplete", async (b) => {
  b.link.history[QA] = { messages: [
    { role: "user", idempotencyKey: `${K(1)}:user`, content: "hello", timestamp: NOW - 120_000, __openclaw: { id: "row0001" } },
    { role: "assistant", content: [{ type: "text", text: "preamble" }], stopReason: "toolUse", timestamp: NOW - 110_000, __openclaw: { id: "row0002", runId: K(1) } }] };
  b.link.waits[K(1)] = "ok";
});
await runCase("runs.queued", "agent.wait pending before K's user row exists: queued, located:false", async (b) => { b.link.waits[K(1)] = "pending"; });
await runCase("runs.unknown_unreachable", "history unreadable, no live record: 502 engine_unavailable", async (b) => { b.link.failHistory = true; });
await runCase("runs.not_found", "no live record, K not in this conversation: 404", async () => {});
{
  const b = await bridge();
  try {
    const r = await b.call("POST", `/threads/${A}/runs/${K(1)}/abort`, {});
    cases["runs.abort"] = { note: "chat.abort over the write link", request: { method: "POST", path: `/threads/${A}/runs/${K(1)}/abort`, body: {} }, status: r.status, body: r.body };
  } finally { await b.close(); }
}

// ── reads and settings ──
await record("history.rows", "GET history: rows with runId and resumed", { before: (b) => {
  b.link.history[QA] = { messages: [
    { role: "user", idempotencyKey: `${K(1)}:user`, content: "hello", timestamp: NOW - 50, __openclaw: { id: "row0001" } },
    { role: "assistant", content: [{ type: "text", text: "the answer" }], stopReason: "stop", provider: "mock", model: "echo", timestamp: NOW - 40, __openclaw: { id: "row0002", runId: K(1) } },
    { role: "assistant", content: [{ type: "text", text: "continued" }], stopReason: "stop", timestamp: NOW - 20, __openclaw: { id: "row0003", runId: "run-r2", continuation: { source: "restart" } } }] };
} }, "GET", `/threads/${A}/history?limit=50`);
await record("state.mixed", "GET /threads/state: archived / new / unreadable", { before: (b) => {
  b.link.sessions[QA] = { key: QA, sessionId: "sid-1", archived: true, archiveReason: "age-retention", lastActivityAt: NOW - 1000, hasActiveRun: false };
} }, "GET", `/threads/state?tids=${A},${B},legacy`);
await record("restore.restored", "POST restore of an archived conversation", { before: (b) => { b.link.sessions[QA] = { key: QA, sessionId: "sid-1", archived: true }; } },
  "POST", `/threads/${A}/restore`, {});
await record("restore.not_found", "POST restore of a conversation the engine never saw", null, "POST", `/threads/${B}/restore`, {});
await record("legacy.reset", "POST /threads/legacy/reset", null, "POST", "/threads/legacy/reset", {});
await record("legacy.reset_busy", "POST /threads/legacy/reset while an app conversation runs", { before: (b) => { b.link.active = [QA]; } }, "POST", "/threads/legacy/reset", {});
await record("search.results", "POST /threads/search", null, "POST", "/threads/search", { q: "hello", tids: [A, "legacy"] });
await record("model.not_started", "GET model of a never-used conversation", null, "GET", `/threads/${A}/model`);
await record("model.started", "GET model of a used conversation", { before: (b) => {
  b.link.sessions[QA] = { key: QA, sessionId: "sid-1", modelProvider: "mock", model: "echo", thinkingLevel: "low", thinkingLevels: [{ id: "low" }, { id: "high" }], effectiveFastMode: false };
} }, "GET", `/threads/${A}/model`);
await record("model.set_not_started", "POST model on a never-used conversation: 409 not_started", null, "POST", `/threads/${A}/model`, { model: "mock/echo" });

const fileSha = (rel) => sha(fs.readFileSync(path.join(engine, rel)));
// ENGINE_COMMIT names the commit when the checkout is an export of it (git archive) rather than the engine's own clone
let commit = process.env.ENGINE_COMMIT || null;
if (!commit) try { commit = execFileSync("git", ["-C", engine, "rev-parse", "--short=7", "HEAD"], { encoding: "utf8" }).trim(); } catch { /* not a git checkout */ }
const out = {
  source: {
    repo: "openclaw-railway-template", commit,
    generator: "services/api/tests/fixtures/gen_basht_threads_contract.mjs",
    files: Object.fromEntries(["src/thread-keys.js", "src/app-bridge-threads.js", "src/app-bridge-status.js", "src/app-bridge.js", "docs/BASHT_APP_BRIDGE.md"].map((f) => [f, fileSha(f)])),
  },
  constants: {
    flag: { name: keys.THREADS_FLAG, on: "on" },
    threadFeatures: [...keys.THREAD_FEATURES],
    definiteRefusals: [...keys.DEFINITE_REFUSALS],
    alreadySent: threadsMod.ALREADY_SENT,
    neverResend: [...threadsMod.NEVER_RESEND],
    resendWindowMs: threadsMod.RESEND_WINDOW_MS,
    reconcileSkewMs: threadsMod.RECONCILE_SKEW_MS,
    recentAcceptMs: threadsMod.RECENT_ACCEPT_MS,
    historyMaxLimit: threadsMod.HISTORY_MAX_LIMIT,
    stopClass: { ...threadsMod.STOP_CLASS },
    legacyTid: keys.LEGACY_TID,
    tidPattern: keys.TID_RE.source,
    clientMsgIdPattern: keys.CLIENT_MSG_ID_RE.source,
    runStatuses: ["running", "queued", "done", "error", "stopped", "unknown"],
  },
  cases,
};
process.stdout.write(`${JSON.stringify(out, null, 2)}\n`);
process.exit(0);
