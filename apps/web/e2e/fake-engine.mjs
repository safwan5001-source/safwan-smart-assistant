// A FAKE BASHT engine bridge (the OpenClaw wrapper's /app/v1) for the B4 end-to-end tests: HTTPS with a throw-away certificate,
// in-process state, answers shaped like the engine contract the API is tested against
// (services/api/tests/fixtures/basht-threads-contract.json, engine 7fc95c5). Nothing real is called. Test data only.
//
//   const eng = await startFakeEngine({ certDir });   eng.url · eng.caFile · eng.state · eng.stop()
//
// Behaviour switches, by the owner's message text (so a browser test can drive them):
//   "#cut"    the engine ACCEPTS the message (user row, run) and then drops the connection without answering
//             -> the API sees no HTTP answer -> `unknown`; a later read-only reconciliation finds "<K>:user"
//   "#slow"   the reply takes 6 s (a run in flight: the busy line in another conversation)
//   "#embed"  the reply carries the webchat markup ([embed …], <details>) the app must not render
//   "#hold"   the engine accepts at once but its ANSWER to the send is held 8 s (a send still in flight while the owner moves on;
//             adopted from the review's probe)
//   "#table" / "#report"  (B5) the reply is a wide Markdown table / a long Markdown report (fixtures in chat-fixtures.mjs)
//   "#stream" (B5) the reply grows in steps of ~400 characters every 300 ms (a streaming reply, up to ~8k characters)
// `rich: true` (B5, the chat-ui tests): a catalog of several providers with thinking levels and fast mode, per-conversation settings
// that the reads reflect (model / thinking / fast, as the engine does), and history paged by `limit` + an `earlier` cursor.
// `eng.seed(tid, rows)` puts rows into a conversation's history (test data). The defaults (no `rich`) are unchanged.
import { createServer } from "node:https";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { REPLY_FIXTURES, RICH_MODELS, streamChunks } from "./chat-fixtures.mjs";

const BOOT = "a1b2c3d4e5f6";
const SHA = "26d12d45c4d872bcecd9f959972a9367121c9dd93cfe6a61522811aa9db766cc";
const FEATURES = ["voice.speak.v2", "voice.transcribe.v1", "voice.status.v1", "signing.v1", "history.images.v1", "media.inline.v1", "media.guard.v1",
  "runs.runId.v1", "errorCode.rate_limited.v1", "sessions.multi.v1", "send.ws.v1", "events.thread.v1"];
const TID = /^(?:legacy|[0-9a-f]{32})$/;

export async function startFakeEngine({ certDir, token, threads = true, replyMs = 1200, rich = false }) {
  execFileSync("openssl", ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", join(certDir, "engine-key.pem"), "-out", join(certDir, "engine-cert.pem"),
    "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"], { stdio: "ignore" });
  const state = {
    features: threads ? [...FEATURES] : FEATURES.slice(0, 9),
    threads: new Map(), // tid -> { rows, archived, started, lastActivityAt }
    runs: new Map(),    // K -> { tid, status, text, startedAt, finishedAt, prompt }
    calls: [],          // { method, path, body }
    approvals: [],      // bridge-shaped pending approvals
    events: [],
    seq: 0,
  };
  const thread = (tid) => { if (!state.threads.has(tid)) state.threads.set(tid, { rows: [], archived: false, started: false, lastActivityAt: null, settings: { model: null, thinking: null, fast: null } }); return state.threads.get(tid); };
  const rowId = () => `row${String(++state.seq).padStart(6, "0")}`;
  const busyIn = () => { for (const r of state.runs.values()) if (r.status === "running") return r.tid; return null; };
  const sendCalls = () => state.calls.filter((c) => c.method === "POST" && /\/threads\/[^/]+\/send$/.test(c.path)).length;

  const accept = (tid, k, message) => {
    const t = thread(tid);
    t.started = true; t.lastActivityAt = Date.now();
    t.rows.push({ id: rowId(), role: "user", text: message, at: Date.now(), media: [], runId: k });
    const run = { tid, status: "running", text: "", startedAt: Date.now(), finishedAt: null, prompt: message };
    state.runs.set(k, run);
    const fixture = Object.keys(REPLY_FIXTURES).find((k) => message.includes(k));
    const chunks = /#stream/.test(message) ? streamChunks() : null;
    const ms = /#slow/.test(message) ? 6000 : chunks ? 300 * (chunks.length + 1) : replyMs;
    setTimeout(() => { if (!chunks) run.text = "…"; }, Math.min(400, ms / 2));
    if (chunks) chunks.forEach((c, i) => setTimeout(() => { if (run.status === "running") run.text = c; }, 300 * (i + 1)));
    setTimeout(() => {
      if (run.status !== "running") return;
      const reply = chunks ? chunks.at(-1) : fixture ? REPLY_FIXTURES[fixture] : /#embed/.test(message) ? `تم.\n[embed https://example.invalid/frame]\n<details><summary>تفاصيل</summary>سطر داخلي</details>` : `رد باشت على: ${message.replace(/#\w+/g, "").trim()}`;
      run.status = "done"; run.text = reply; run.finishedAt = Date.now();
      const st = t.settings;
      t.rows.push({ id: rowId(), role: "assistant", text: reply, at: Date.now(), media: [], runId: k, ...(rich ? splitModel(st.model ?? RICH_DEFAULT) : { provider: "mock", model: "echo" }) });
      t.lastActivityAt = Date.now();
      state.events.push({ id: 1000 + state.events.length, type: "chat.final", at: Date.now(), session: "app", seen: false, thread: tid });
    }, ms);
    return run;
  };
  const runView = (k, r) => ({ ok: true, runId: k, thread: r.tid, status: r.status, text: r.text, phase: r.status === "running" ? "starting_model" : null, steps: [],
    startedAt: r.startedAt, finishedAt: r.finishedAt, interrupted: false, resumed: null, boot: BOOT });

  // ── rich mode (B5): the catalog, per-conversation settings and paged history, shaped like the engine contract ──
  const RICH_DEFAULT = RICH_MODELS.find((x) => x.recommended && x.available)?.id ?? RICH_MODELS[0].id;
  const splitModel = (id) => { const i = id.indexOf("/"); return { provider: id.slice(0, i), model: id.slice(i + 1) }; };
  const rowOf = (id) => RICH_MODELS.find((x) => x.id === id);
  const richState = (t, tid) => {
    const id = t.settings.model ?? RICH_DEFAULT, row = rowOf(id);
    return { ok: true, thread: tid, started: t.started, model: { id: t.started ? id : null, source: t.settings.model ? "override" : "default" },
      thinking: { level: t.settings.thinking, default: row?.thinkingDefault ?? null, levels: row?.thinkingLevels ?? [] },
      fast: { enabled: t.settings.fast }, archived: t.archived };
  };
  const richSet = (t, what, b) => {
    if (what === "model") {
      if (b?.model === "default") { t.settings.model = null; return [200, { ok: true }]; }
      const row = rowOf(b?.model);
      if (!row) return [400, { ok: false, error: "unknown_model" }];
      if (!row.available) return [409, { ok: false, error: "model_unavailable" }];
      t.settings.model = row.id; return [200, { ok: true }];
    }
    if (what === "thinking") { t.settings.thinking = b?.level === "default" ? null : b?.level ?? null; return [200, { ok: true }]; }
    t.settings.fast = b?.mode === "on" ? true : b?.mode === "off" ? false : null; return [200, { ok: true }];
  };
  /** `?limit=N&before=<cursor>`: the newest N rows before the cursor; the cursor is "before" + the index of the first row returned. */
  const page = (rows, url) => {
    const q = new URL(url, "https://x").searchParams;
    const limit = Math.max(1, Math.min(100, Number(q.get("limit")) || 50));
    const before = /^before(\d{6})$/.exec(q.get("before") ?? "");
    const end = before ? Number(before[1]) : rows.length;
    const start = Math.max(0, end - limit);
    return { messages: rows.slice(start, end), earlier: start > 0 ? `before${String(start).padStart(6, "0")}` : null };
  };

  const routes = [
    ["GET", /^\/healthz$/, () => [200, { ok: true, gateway: "ready" }]],
    ["GET", /^\/app\/v1\/status$/, () => [200, { ok: true, engine: { version: "2026.11.1" }, wrapper: { commit: "abc1234" }, features: state.features,
      attachments: { maxImages: 8, maxImageBytes: 6291456 }, link: { state: "up", pendingApprovals: state.approvals.length }, voice: { speak: "unconfigured", reason: "no_tts_config" },
      runs: { active: busyIn() ? 1 : 0, total: busyIn() ? 1 : 0, approvalsPending: state.approvals.length, complete: true }, signing: { mode: "off", active: false }, writeLinkProfile: "A" }]],
    ["GET", /^\/app\/v1\/sessions$/, () => [200, { sessions: [{ key: "agent:main:app:owner", label: "التطبيق", channel: "app", updatedAt: Date.now(), writable: true }] }]],
    ["GET", /^\/app\/v1\/approvals$/, () => [200, { approvals: state.approvals, partial: false, link: { state: "up", since: Date.now() } }]],
    ["GET", /^\/app\/v1\/approvals\/history/, () => [200, { items: [] }]],
    ["POST", /^\/app\/v1\/approvals\/([^/]+)$/, (m, b) => { const a = state.approvals.find((x) => x.id === decodeURIComponent(m[1])); state.approvals = state.approvals.filter((x) => x !== a);
      return a ? [200, { applied: true, approval: { id: a.id, kind: a.kind, decision: b?.decision, status: "resolved", session: "app" } }] : [404, { ok: false, error: "not_found" }]; }],
    ["GET", /^\/app\/v1\/events/, () => [200, { events: state.events, epoch: "abcdef01", latest: state.events.length ? state.events.at(-1).id : 0, link: { state: "up" } }]],
    ["GET", /^\/app\/v1\/models$/, () => [200, rich ? { models: RICH_MODELS, fetchedAt: Date.now() } : { models: [{ id: "mock/echo", name: "Echo", provider: "mock", providerName: "Mock", available: true, contextWindow: 8000, reasoning: false, input: ["text", "image"], selectable: true }], fetchedAt: Date.now() }]],
    ["GET", /^\/app\/v1\/model$/, () => [200, { model: { id: "mock/echo", provider: "mock", source: "default" }, thinking: { level: null, default: null, levels: [] }, fast: { supported: false, enabled: null } }]],
    ["GET", /^\/app\/v1\/history\?/, () => [200, { messages: thread("legacy").rows, hasMore: false, nextOffset: null, earlier: null }]],
    // ── B4 threads ──
    ["POST", /^\/app\/v1\/threads\/([^/]+)\/send$/, (m, b, req) => {
      const tid = m[1], k = b?.clientMsgId, message = typeof b?.message === "string" ? b.message : "";
      if (!TID.test(tid) || typeof k !== "string") return [400, { ok: false, error: "bad_request", reason: "bad_tid" }];
      const t = thread(tid);
      if (t.archived) return [409, { ok: false, error: "archived" }];
      if (state.runs.has(k)) return [202, { ok: true, runId: k, thread: tid, ack: state.runs.get(k).status === "running" ? "in_flight" : "ok", boot: BOOT, sessionSha256: SHA }];
      const other = busyIn();
      if (other) return [409, { ok: false, error: "busy", busyThread: other }];
      accept(tid, k, message);
      if (/#cut/.test(message)) { req.socket.destroy(); return null; } // accepted, then the answer is lost on the way
      return [202, { ok: true, runId: k, thread: tid, ack: "started", boot: BOOT, sessionSha256: SHA }];
    }],
    ["GET", /^\/app\/v1\/threads\/([^/]+)\/sends\/([^/?]+)\?since=\d+$/, (m) => {
      const t = thread(m[1]);
      return [200, { ok: true, thread: m[1], runId: m[2], found: t.rows.some((r) => r.role === "user" && r.runId === m[2]), complete: true, wait: null, boot: BOOT }];
    }],
    ["POST", /^\/app\/v1\/threads\/([^/]+)\/sends\/([^/]+)\/resend$/, (m, b) => {
      const t = thread(m[1]);
      if (t.rows.some((r) => r.role === "user" && r.runId === m[2])) return [409, { ok: false, error: "resend_not_allowed", reason: "already_received" }];
      accept(m[1], m[2], b?.message ?? "");
      return [202, { ok: true, runId: m[2], thread: m[1], ack: "started", boot: BOOT, sessionSha256: SHA, resent: true }];
    }],
    ["GET", /^\/app\/v1\/threads\/([^/]+)\/runs\/([^/]+)$/, (m) => { const r = state.runs.get(m[2]); return r && r.tid === m[1] ? [200, runView(m[2], r)] : [404, { ok: false, error: "not_found" }]; }],
    ["POST", /^\/app\/v1\/threads\/([^/]+)\/runs\/([^/]+)\/abort$/, (m) => { const r = state.runs.get(m[2]); if (r && r.status === "running") { r.status = "stopped"; r.finishedAt = Date.now(); return [200, { ok: true, aborted: true }]; } return [200, { ok: true, aborted: false }]; }],
    ["GET", /^\/app\/v1\/threads\/state\?tids=([^&]+)$/, (m) => [200, { ok: true, threads: Object.fromEntries(decodeURIComponent(m[1]).split(",").map((tid) => {
      const t = state.threads.get(tid);
      return [tid, !t ? { exists: false } : { exists: true, archived: t.archived, archiveReason: t.archived ? "age-retention" : null, lastActivityAt: t.lastActivityAt, hasActiveRun: busyIn() === tid }];
    })) }]],
    ["GET", /^\/app\/v1\/threads\/([^/]+)\/history/, (m, _b, req) => [200, { ok: true, thread: m[1], ...(rich ? page(thread(m[1]).rows, req.url) : { messages: thread(m[1]).rows, earlier: null }), found: true }]],
    ["POST", /^\/app\/v1\/threads\/search$/, (_m, b) => [200, { ok: true, truncated: false, results: (b?.tids ?? []).flatMap((tid) => (state.threads.get(tid)?.rows ?? [])
      .filter((r) => typeof b.q === "string" && r.text.includes(b.q)).map((r) => ({ tid, messageId: r.id, role: r.role, at: r.at, snippet: r.text.slice(0, 120) }))) }]],
    ["GET", /^\/app\/v1\/threads\/([^/]+)\/model$/, (m) => { const t = thread(m[1]);
      if (rich) return [200, richState(t, m[1])];
      return [200, { ok: true, thread: m[1], started: t.started, model: { id: t.started ? "mock/echo" : null, source: "default" }, thinking: { level: null, default: null, levels: [] }, fast: { enabled: null }, archived: t.archived }]; }],
    ["POST", /^\/app\/v1\/threads\/([^/]+)\/(model|thinking|fast)$/, (m, b) => {
      const t = thread(m[1]);
      if (!t.started) return [409, { ok: false, error: "not_started" }];
      if (rich) return richSet(t, m[2], b);
      return [200, { ok: true }];
    }],
    ["POST", /^\/app\/v1\/threads\/([^/]+)\/restore$/, (m) => { const t = state.threads.get(m[1]); if (!t) return [404, { ok: false, error: "not_found" }]; t.archived = false; return [200, { ok: true, thread: m[1], restored: true }]; }],
    ["POST", /^\/app\/v1\/threads\/legacy\/reset$/, () => [200, { ok: true, at: Date.now(), earlier: false }]],
  ];

  const server = createServer({ key: readFileSync(join(certDir, "engine-key.pem")), cert: readFileSync(join(certDir, "engine-cert.pem")) }, (req, res) => {
    let raw = "";
    req.on("data", (d) => { raw += d; });
    req.on("end", async () => {
      let body = null;
      try { body = raw ? JSON.parse(raw) : null; } catch { body = null; }
      const path = req.url ?? "/";
      state.calls.push({ method: req.method, path: path.replace(/^\/app\/v1/, ""), body });
      if (path !== "/healthz" && req.headers.authorization !== `Bearer ${token}`) { res.writeHead(401); res.end(); return; }
      for (const [method, rx, h] of routes) {
        const m = rx.exec(path);
        if (method !== req.method || !m) continue;
        const out = h(m, body, req);
        if (out === null) return; // the connection was dropped on purpose
        if (/\/send$/.test(path) && /#hold/.test(body?.message ?? "")) await new Promise((r) => setTimeout(r, 8000));
        res.writeHead(out[0], { "content-type": "application/json" });
        res.end(JSON.stringify(out[1]));
        return;
      }
      res.writeHead(404, { "content-type": "application/json" });
      res.end(JSON.stringify({ ok: false, error: "not_found" }));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;
  /** Test data: rows put straight into a conversation's history (oldest first). Marks the conversation started. */
  const seed = (tid, rows) => { const t = thread(tid); t.started = true; for (const r of rows) t.rows.push({ id: rowId(), media: [], ...r }); t.lastActivityAt = Date.now(); };
  return { url: `https://localhost:${port}`, caFile: join(certDir, "engine-cert.pem"), state, thread, seed, sendCalls, boot: BOOT,
    stop: () => new Promise((r) => { server.closeAllConnections(); server.close(() => r()); }) };
}
