/**
 * BASHT batch 4, P2-B4-3 (plan v2.2 §10): independent conversations in the app — the BFF thread routes (account on every call,
 * refusals never repaired), the client send state machine (§4.4), per-conversation state (§3.6), attachments and approvals by
 * conversation, the webchat markup, ?c= and push, and the System Status readiness row (§11.3).
 * Each block names the plan case it proves. The two plan mutants (a global activeRun; no threadId filter before pendingRecords)
 * are killed by the "per conversation" and "photos by conversation" blocks.
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { handleBashtChat, resetBashtLimits, type Deps } from "@/server/basht-chat";
import { resetOwnerSessionCache, SESSION_COOKIE, sessionCookieValue } from "@/server/owner-session";
import { historyRows, sendView, THREAD_CODES } from "@/server/basht-threads";
import { pendingView } from "@/server/basht-live";
import { alertFor, apiFeed, replyUrl } from "@/server/notify/basht-events";
import {
  canSendNever, canSendNow, createThreadSlots, neverReserved, createThreadsClient, DEFINITE_SEND_REFUSALS, modelStateOf, outcomeOf, parseSend, PIN_LIMIT_TEXT, putPending, retryFor,
  SEND_BUBBLE_TEXT, sendWithRetry, stopTargetFor, stripWebchatMarkup, ThreadError, type PendingSend, type SendView,
} from "@/lib/basht-threads";
import { planLocal, recordsForThread, type MatchRow } from "@/lib/attachment-match";
import { answerable, isCritical, isResumeGuard, RESUME_GUARD_TEXT, RESUME_GUARD_TITLE, threadLabel, type PendingApproval } from "@/lib/basht-approvals";
import { bashtMediaUrl } from "@/lib/basht-client";
import { engineStatusWire, KNOWN_FEATURES, parseEngineStatus, threadsSupported } from "@/lib/engine-status";
import { readRestartReadiness } from "@/lib/status-model";
import { threadRows } from "@/features/chat/use-basht";
import MessageBody from "@/features/chat/message-body";
import { PendingSendBubble } from "@/features/chat/thread-list";

const HOST = "app.example.test";
const NOW = 1_800_000_000_000;
const SECRET = "A".repeat(43);
const ACCOUNT = "0b5c1d0e-1111-4222-8333-444455556666";
const T1 = "0123456789abcdef0123456789abcdef", T2 = "fedcba9876543210fedcba9876543210";
const K = "d65fc949-4113-4cbe-a1a1-29f47545d14c", K2 = "a4e6f1b2-0c3d-4e5f-8a9b-0c1d2e3f4a5b";
const env = { BACKEND_URL: "https://api.internal.example", SERVICE_AUTH_SECRET: "s".repeat(48), NODE_ENV: "production", OWNER_AUTH: "on" };
const same = { origin: `https://${HOST}`, host: HOST, "sec-fetch-site": "same-origin" };
const session = { ...same, cookie: `${SESSION_COOKIE}=${sessionCookieValue(SECRET, env)}` };
const ok = (status: number, body: unknown) => ({ kind: "ok" as const, status, json: body });

type Call = { path: string; method?: string; body?: Record<string, unknown>; account?: string | null; timeoutMs?: number };
let calls: Call[];
let answer: (c: Call) => unknown;
const backend = vi.fn(async (c: Call) => {
  if (c.path === "/internal/v1/auth/session") return ok(200, { account_id: ACCOUNT, owner: true });
  calls.push(c);
  return answer(c);
});
const deps = (): Deps => ({ env, callBackend: backend as unknown as Deps["callBackend"], now: () => NOW });
const req = (method: string, path: string, body?: unknown, headers: Record<string, string> = session) =>
  new Request(`https://${HOST}/api/basht/${path}`, { method, headers: { ...(body !== undefined ? { "content-type": "application/json" } : {}), ...headers }, body: body === undefined ? undefined : JSON.stringify(body) });
const call = (method: string, path: string, body?: unknown, headers?: Record<string, string>) => handleBashtChat(req(method, path, body, headers), path.split("?")[0].split("/"), deps());
const apiSend = (over: Record<string, unknown> = {}) => ({ client_msg_id: K, tid: T1, state: "accepted", run_id: K, created_at: NOW, updated_at: NOW, ...over });
beforeEach(() => { calls = []; answer = () => ok(200, {}); backend.mockClear(); resetBashtLimits(); resetOwnerSessionCache(); });

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("BFF /api/basht/threads: the session's account on every call, ids refused never repaired", () => {
  it("every thread route reaches the API's fixed path WITH the owner session's account", async () => {
    answer = (c) => ok(200, c.path.endsWith("/list") ? { threads: [], next_cursor: null } : c.path.endsWith("/send") || c.path.includes("sends/") ? { send: apiSend() }
      : c.path.endsWith("/run") ? { status: "running", text: "" } : /\/(create|get|patch)$/.test(c.path) ? { thread: { tid: T1, title: "محادثة", version: 1 } } : {});
    const routes: [string, string, unknown?][] = [["GET", "threads?tab=active"], ["POST", "threads", {}], ["GET", `threads/${T1}`], ["POST", `threads/${T1}`, { pinned: true }],
      ["POST", `threads/${T1}/send`, { message: "مرحبا", clientMsgId: K }], ["GET", `threads/${T1}/sends/${K}`], ["POST", `threads/${T1}/sends/${K}/resend`, { message: "مرحبا" }],
      ["POST", `threads/${T1}/sends/${K}/abandon`, {}], ["GET", `threads/${T1}/runs/${K}`], ["POST", `threads/${T1}/runs/${K}/stop`, {}], ["GET", `threads/${T1}/history`],
      ["GET", `threads/state?tids=${T1},legacy`], ["GET", "threads/search?q=تقرير"], ["GET", `threads/${T1}/model`], ["POST", `threads/${T1}/model`, { model: "default" }],
      ["POST", `threads/${T1}/thinking`, { level: "low" }], ["POST", `threads/${T1}/fast`, { mode: "on" }], ["POST", `threads/${T1}/restore`, {}], ["POST", "threads/legacy/reset", {}]];
    for (const [m, p, b] of routes) {
      calls = [];
      const r = await call(m, p, b);
      expect(r.status, `${m} ${p}`).toBe(200);
      expect(calls, `${m} ${p}`).toHaveLength(1);
      expect(calls[0].path, `${m} ${p}`).toMatch(/^\/internal\/v1\/basht\/threads\/[a-z/]+$/);
      expect(calls[0].account, `${m} ${p}`).toBe(ACCOUNT);
      expect(calls[0].method).toBe("POST");
    }
  });
  it("the send passes the clientMsgId through unchanged (the API's idempotency key) and never names an engine session", async () => {
    answer = () => ok(200, { send: apiSend() });
    await call("POST", `threads/${T1}/send`, { message: "x", clientMsgId: K, sessionKey: "agent:main:whatsapp:direct:+1" });
    expect(calls[0].body).toEqual({ tid: T1, client_msg_id: K, message: "x" });
  });
  it("malformed tids and client message ids are 400 before the API (uppercase, braces, URN, wrong length, suffixes, traversal)", async () => {
    const bad = ["0123456789ABCDEF0123456789ABCDEF", "0123456789abcdef0123456789abcde", "0123456789abcdef0123456789abcdef0", "legacy:extra", "..", "%2F", "agent:main:app:owner"];
    for (const t of bad) expect((await call("GET", `threads/${encodeURIComponent(t)}/history`)).status, t).toBe(400);
    for (const k of [K.toUpperCase(), `{${K}}`, `urn:uuid:${K}`, K.slice(1), K + "0"]) {
      expect((await call("POST", `threads/${T1}/send`, { message: "x", clientMsgId: k })).status, k).toBe(400);
    }
    expect(calls).toHaveLength(0);
  });
  it("cross-site writes are refused and a request without the session never reaches the API", async () => {
    expect((await call("POST", `threads/${T1}/send`, { message: "x", clientMsgId: K }, { ...session, origin: "https://evil.example", "sec-fetch-site": "cross-site" })).status).toBe(403);
    expect((await call("GET", "threads?tab=active", undefined, same)).status).toBe(401);
    expect(calls).toHaveLength(0);
  });
  it("the API's refusals pass with their fixed code and allow-listed extras only", async () => {
    answer = () => ok(409, { detail: { code: "pin_limit", message: "free text from upstream" } });
    let r = await call("POST", `threads/${T1}`, { pinned: true });
    expect(r.status).toBe(409); expect(await r.json()).toEqual({ error: "pin_limit" });
    answer = () => ok(409, { detail: { code: "busy", busy_thread: T2 } });
    r = await call("POST", `threads/${T1}/send`, { message: "x", clientMsgId: K });
    expect(await r.json()).toEqual({ error: "busy", busyThread: T2 });
    answer = () => ok(404, { detail: { code: "not_found", hidden: true } });
    r = await call("GET", `threads/${T1}`);
    expect(r.status).toBe(404); expect(await r.json()).toEqual({ error: "not_found", hidden: true });
    answer = () => ok(409, { detail: { code: "resend_not_allowed", reason: "window" } });
    expect(await (await call("POST", `threads/${T1}/sends/${K}/resend`, { message: "x" })).json()).toEqual({ error: "resend_not_allowed", reason: "window" });
    answer = () => ok(409, { detail: { code: "resend_not_allowed", reason: "<script>" } });
    expect(await (await call("POST", `threads/${T1}/sends/${K}/resend`, { message: "x" })).json()).toEqual({ error: "resend_not_allowed" });
    answer = () => ok(409, { detail: { code: "unresolved_sends" } });
    expect((await call("POST", "threads/legacy/reset", {})).status).toBe(409);
    answer = () => ok(409, { detail: { code: "thread_limit" } });
    expect(await (await call("POST", "threads", {})).json()).toEqual({ error: "thread_limit" });
    expect(THREAD_CODES.version_conflict).toBe(409);
  });
  it("403 from the API (no account it accepts) is owner_session_required, never «sent»", async () => {
    answer = () => ({ kind: "rejected", status: 403 });
    expect(await (await call("GET", "threads?tab=active")).json()).toEqual({ error: "owner_session_required" });
  });
  it("a send whose answer cannot be read is 502 outcome_unknown, once (the BFF never retries)", async () => {
    for (const a of [{ kind: "unreachable" }, { kind: "unavailable", status: 503 }, { kind: "invalid_response" }, ok(500, {}), ok(200, { send: { state: "weird" } })]) {
      calls = []; answer = () => a;
      const r = await call("POST", `threads/${T1}/send`, { message: "x", clientMsgId: K });
      expect(r.status, JSON.stringify(a)).toBe(502);
      expect(await r.json()).toEqual({ error: "outcome_unknown" });
      expect(calls).toHaveLength(1);
    }
  });
  it("send answers are rebuilt: successor, superseded_by, resend_closed, resend window and recorded:false pass; nothing else", async () => {
    answer = () => ok(200, { send: apiSend({ state: "superseded", refusal: "busy", superseded_by: K2, resend_closed: "session_changed", resend_until: NOW + 1, text: "leak" }), recorded: false });
    const j = await (await call("POST", `threads/${T1}/sends/${K}/resend`, { message: "x" })).json();
    expect(j.recorded).toBe(false);
    expect(j.send).toMatchObject({ clientMsgId: K, state: "superseded", supersededBy: K2, resendClosed: "session_changed", resendUntil: NOW + 1, refusal: "busy" });
    expect(JSON.stringify(j)).not.toContain("leak");
    expect(sendView({ client_msg_id: K, tid: T1, state: "accepted", supersedes: K2 })).toMatchObject({ supersedes: K2 });
  });
  it("thread history keeps runId on owner AND reply rows (= clientMsgId) and marks the engine-continued reply", () => {
    const rows = historyRows([{ role: "user", text: "a", runId: K }, { role: "assistant", text: "b", runId: K, resumed: true }, { role: "assistant", text: "c", runId: "chatcmpl_x" }, { role: "user", text: "d", resumed: true }]);
    expect(rows).toEqual([{ role: "user", text: "a", runId: K }, { role: "assistant", text: "b", runId: K, resumed: true }, { role: "assistant", text: "c" }, { role: "user", text: "d" }]);
  });
  it("thread media is fetched with the account signed in, never the legacy key route", async () => {
    const seen: { url: string; headers: Record<string, string> }[] = [];
    const fetchImpl = (async (url: URL, init: RequestInit) => { seen.push({ url: String(url), headers: init.headers as Record<string, string> });
      return new Response(new Uint8Array([1, 2, 3]), { status: 200, headers: { "content-type": "image/png" } }); }) as unknown as typeof fetch;
    const r = await handleBashtChat(req("GET", `threads/${T1}/media?msg=abcdef12&ref=${"a".repeat(32)}`), ["threads", T1, "media"], { ...deps(), fetchImpl } as Deps);
    expect(r.status).toBe(200);
    expect(seen[0].url).toBe("https://api.internal.example/internal/v1/basht/threads/media");
    expect(seen[0].headers["x-svc-acct"]).toBe(ACCOUNT);
    expect(bashtMediaUrl(`thread:${T1}`, "abcdef12", "r")).toBe(`/api/basht/threads/${T1}/media?msg=abcdef12&ref=r`);
    expect(bashtMediaUrl("agent:main:app:owner", "abcdef12", "r")).toBe("/api/basht/media?key=agent%3Amain%3Aapp%3Aowner&msg=abcdef12&ref=r");
  });
  it("approvals now carry the session's account (the API keeps an approval's conversation for that account only)", async () => {
    answer = () => ok(200, { available: true, link: { state: "up" }, approvals: [] });
    await call("GET", "approvals");
    expect(calls[0]).toMatchObject({ path: "/internal/v1/basht/approvals", account: ACCOUNT });
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("§4.4 the client send state machine: one retry, same id, only after a transport failure", () => {
  const view = (over: Partial<SendView> = {}): SendView => ({ clientMsgId: K, tid: T1, state: "accepted", runId: K, refusal: null, supersedes: null, supersededBy: null,
    resendClosed: null, resendUntil: null, createdAt: NOW, busyThread: null, reason: null, recorded: true, existing: false, ...over });
  const fake = (...steps: (SendView | ThreadError)[]) => {
    const seen: string[] = [];
    return { seen, client: { sendOnce: vi.fn(async (_t: string, b: { clientMsgId: string }) => { seen.push(b.clientMsgId); const s = steps.shift()!; if (s instanceof Error) throw s; return s; }) } };
  };
  const transport = () => new ThreadError("network", {}, true);
  const http = (code: string, status: number, extra = {}) => new ThreadError(code, extra, false, status);

  it("a transport failure is retried ONCE with the same clientMsgId (the API then answers the stored state)", async () => {
    const f = fake(transport(), view({ existing: true }));
    const o = await sendWithRetry(f.client, T1, { message: "x", clientMsgId: K });
    expect(o.kind).toBe("accepted");
    expect(f.seen).toEqual([K, K]);
  });
  it("two transport failures: unknown (no_answer) after exactly two attempts — never a third", async () => {
    const f = fake(transport(), transport(), view());
    expect(await sendWithRetry(f.client, T1, { message: "x", clientMsgId: K })).toEqual({ kind: "unknown", send: null, reason: "no_answer" });
    expect(f.seen).toHaveLength(2);
  });
  it("NO retry after any HTTP answer: 4xx definite refusals, 5xx / outcome_unknown unknown — one call each", async () => {
    const cases: [ThreadError, string][] = [[http("busy", 409, { busyThread: T2 }), "refused"], [http("bad_request", 400), "refused"], [http("conflict", 409), "refused"],
      [http("thread_archived", 409), "refused"], [http("rate_limited", 429), "refused"], [http("command_not_allowed", 400), "refused"], [http("not_found", 404), "refused"],
      [http("outcome_unknown", 502), "unknown"], [http("unavailable", 503), "unknown"], [http("unavailable", 502), "unknown"], [http("something_new", 409), "unknown"]];
    for (const [e, kind] of cases) {
      const f = fake(e, view());
      const o = await sendWithRetry(f.client, T1, { message: "x", clientMsgId: K });
      expect(o.kind, e.code).toBe(kind);
      expect(f.client.sendOnce, e.code).toHaveBeenCalledTimes(1);
    }
    const busy = await sendWithRetry(fake(http("busy", 409, { busyThread: T2 })).client, T1, { message: "x", clientMsgId: K });
    expect(busy).toMatchObject({ kind: "refused", code: "busy", busyThread: T2 });
  });
  it("the real client: a fetch that throws is a transport failure; a 5xx Response is an answer (never retried)", async () => {
    let n = 0;
    const throwing = createThreadsClient((async () => { n++; throw new TypeError("Failed to fetch"); }) as unknown as typeof fetch);
    expect((await sendWithRetry(throwing, T1, { message: "x", clientMsgId: K })).kind).toBe("unknown");
    expect(n).toBe(2);
    let m = 0;
    const answering = createThreadsClient((async () => { m++; return new Response(JSON.stringify({ error: "outcome_unknown" }), { status: 502 }); }) as unknown as typeof fetch);
    expect(await sendWithRetry(answering, T1, { message: "x", clientMsgId: K })).toMatchObject({ kind: "unknown", reason: "outcome_unknown" });
    expect(m).toBe(1);
  });
  it("stored states: accepted runs, reserved waits, rejected is a definite refusal, unknown asks the owner, the rest is final", () => {
    expect(outcomeOf(view()).kind).toBe("accepted");
    expect(outcomeOf(view({ state: "reserved" })).kind).toBe("pending");
    expect(outcomeOf(view({ state: "rejected", refusal: "busy", busyThread: "legacy" }))).toMatchObject({ kind: "refused", code: "busy", busyThread: "legacy" });
    expect(outcomeOf(view({ state: "unknown", reason: "ack_lost" }))).toMatchObject({ kind: "unknown", reason: "ack_lost" });
    for (const st of ["done", "failed", "stopped", "superseded", "abandoned"] as const) expect(outcomeOf(view({ state: st })).kind, st).toBe("final");
    expect(outcomeOf(view({ state: "interrupted" })).kind).toBe("interrupted"); // review m1: the §4.4 interrupted bubble, never dropped
  });
  it("recorded:false (the engine answered, the API could not write it) is unknown, never «accepted» nor «not sent»", () => {
    expect(outcomeOf(view({ recorded: false }))).toMatchObject({ kind: "unknown", reason: "unrecorded" });
    expect(parseSend({ clientMsgId: K, tid: T1, state: "accepted" }, false)?.recorded).toBe(false);
    // a refusal stays a refusal even when unrecorded (nothing reached the gateway)
    expect(outcomeOf(view({ state: "rejected", refusal: "busy", recorded: false })).kind).toBe("refused");
  });
  it("«أرسل الآن» only inside the API's window, never once the engine closed it, never for an interrupted run", () => {
    const p = (send: Partial<SendView> | null, state: PendingSend["state"] = "unknown"): PendingSend => ({ clientMsgId: K, tid: T1, text: "x", images: [], createdAt: NOW, state, send: send ? view(send) : null, reason: null });
    expect(canSendNow(p({ state: "unknown", resendUntil: NOW + 1000 }), NOW)).toBe(true);
    expect(canSendNow(p({ state: "unknown", resendUntil: NOW - 1 }), NOW)).toBe(false);
    expect(canSendNow(p({ state: "unknown", resendUntil: null }), NOW)).toBe(false);
    expect(canSendNow(p({ state: "unknown", resendUntil: NOW + 1000, resendClosed: "session_changed" }), NOW)).toBe(false);
    expect(canSendNow(p({ state: "rejected", refusal: "busy", resendUntil: NOW + 1000 }, "rejected"), NOW)).toBe(true); // → the API's successor
    expect(canSendNow(p({ state: "interrupted", resendUntil: NOW + 1000 }, "interrupted"), NOW)).toBe(false);
    expect(canSendNow(p(null), NOW)).toBe(false);
  });
  it("the successor of a refused send: superseded shows who replaced it; the successor carries supersedes", () => {
    const sup = parseSend({ clientMsgId: K, tid: T1, state: "superseded", refusal: "busy", supersededBy: K2 })!;
    expect(sup.supersededBy).toBe(K2); expect(outcomeOf(sup).kind).toBe("final");
    const succ = parseSend({ clientMsgId: K2, tid: T1, state: "accepted", runId: K2, supersedes: K })!;
    expect(succ.supersedes).toBe(K); expect(outcomeOf(succ).kind).toBe("accepted");
  });
  it("the refusal list is the HTTP answers the API gives BEFORE a row exists", () => {
    for (const c of ["busy", "conflict", "thread_archived", "bad_request", "command_not_allowed", "too_large", "rate_limited", "not_found"]) expect(DEFINITE_SEND_REFUSALS.has(c), c).toBe(true);
    for (const c of ["outcome_unknown", "unavailable", "network", "already_sent"]) expect(DEFINITE_SEND_REFUSALS.has(c), c).toBe(false);
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("§3.6 per conversation (kills the mutant «activeRun global again»)", () => {
  const turn = { text: "تقرير", images: [], clientMsgId: K };
  it("a failure in A, then B is opened: no retry bar and no retry in B", () => {
    const slots = createThreadSlots();
    slots.update(T1, () => ({ lastTurn: turn, failedTurn: { text: "تقرير", images: 0 }, activeRun: null }));
    expect(retryFor(slots, T1)).toEqual(turn);
    expect(slots.get(T2).failedTurn).toBeNull();
    expect(retryFor(slots, T2)).toBeNull();
  });
  it("a run in A: B has no run, «إيقاف» in B stops nothing, and A's retry waits while its own run goes", () => {
    const slots = createThreadSlots();
    const run = { id: K, tid: T1, prompt: "x", at: NOW };
    slots.update(T1, () => ({ activeRun: run, lastTurn: turn, failedTurn: { text: "x", images: 0 } }));
    expect(stopTargetFor(slots, T1)).toEqual(run);
    expect(stopTargetFor(slots, T2)).toBeNull();
    expect(slots.get(T2).activeRun).toBeNull();
    expect(retryFor(slots, T1)).toBeNull();
    expect(slots.runningIn()).toBe(T1);
    slots.update(T2, () => ({ activeRun: { id: K2, tid: T2, prompt: "y", at: NOW } }));
    expect(stopTargetFor(slots, T1)?.id).toBe(K); // B's run never replaces A's
  });
  it("an unknown send stays with the conversation it was sent in", () => {
    const slots = createThreadSlots();
    putPending(slots, { clientMsgId: K, tid: T1, text: "x", images: [], createdAt: NOW, state: "unknown", send: null, reason: "no_answer" });
    expect(slots.get(T1).pendingSends).toHaveLength(1);
    expect(slots.get(T2).pendingSends).toHaveLength(0);
    expect(slots.get("legacy").pendingSends).toHaveLength(0);
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("photos by conversation (kills the mutant «no threadId filter before pendingRecords»)", () => {
  const rowsB: MatchRow[] = [{ key: "rB1", role: "user", text: "تمام", at: NOW + 1000, hasServerMedia: false, runId: null }];
  const recA = { clientMsgId: K, text: "تمام", sentAt: NOW, runId: K, threadId: T1, runDone: true, runEnd: "done" as const };
  it("a photo pending in A (no row yet) is not a pending bubble in B, and is one in A", () => {
    expect(planLocal([], [recA], { now: NOW + 5000, windowed: false, liveRunId: null, thread: T2 }).pending).toEqual([]);
    expect(planLocal([], [recA], { now: NOW + 5000, windowed: false, liveRunId: null, thread: T1 }).pending.map((p) => p.clientMsgId)).toEqual([K]);
  });
  it("with photos pending in BOTH conversations, B shows only its own (the filter runs before pendingRecords, not only before matching)", () => {
    const recB = { ...recA, clientMsgId: K2, runId: K2, threadId: T2 };
    expect(planLocal([], [recA, recB], { now: NOW + 5000, windowed: false, liveRunId: null, thread: T2 }).pending.map((p) => p.clientMsgId)).toEqual([K2]);
    expect(planLocal([], [recA, recB], { now: NOW + 5000, windowed: false, liveRunId: null, thread: T1 }).pending.map((p) => p.clientMsgId)).toEqual([K]);
  });
  it("«تمام» in A and in B: B's row never gets A's photo", () => {
    expect(planLocal(rowsB, [{ ...recA, runId: undefined, uncertain: true }], { now: NOW + 5000, windowed: false, liveRunId: null, thread: T2 }).matches.size).toBe(0);
  });
  it("records of earlier builds (no threadId) belong to the legacy conversation only", () => {
    const old: { clientMsgId: string; text: string; sentAt: number; runId: string; threadId?: string } = { clientMsgId: K2, text: "x", sentAt: NOW, runId: K2 };
    expect(recordsForThread([old, recA], "legacy")).toEqual([old]);
    expect(recordsForThread([old, recA], T1)).toEqual([recA]);
  });
  it("flag off (no thread): every record, exactly as before", () => {
    expect(planLocal([], [recA], { now: NOW + 5000, windowed: false, liveRunId: null }).pending).toHaveLength(1);
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("approvals by conversation, exec AND plugin (the resume guard)", () => {
  const a = (over: Partial<PendingApproval>): PendingApproval => ({ id: "exec:00000001", kind: "exec", summary: "ls", title: null, session: "app", isApp: true, warning: null,
    createdAt: NOW, expiresAt: NOW + 60_000, decisions: ["allow-once", "deny"], ...over });
  it("an approval of A shows in A only; one whose conversation is unknown shows in no conversation", () => {
    const list = [a({ id: "exec:aaaaaaaa", thread: T1 }), a({ id: "exec:bbbbbbbb", thread: T2 }), a({ id: "exec:cccccccc", thread: "unknown" }), a({ id: "exec:dddddddd", thread: "legacy" })];
    expect(answerable(list, NOW, true, T1).map((x) => x.id)).toEqual(["exec:aaaaaaaa"]);
    expect(answerable(list, NOW, true, "legacy").map((x) => x.id)).toEqual(["exec:dddddddd"]);
    expect(answerable(list, NOW, true).length).toBe(4); // flag off: the app's own, as before
  });
  it("the BFF passes thread / title / plugin fields only in their fixed shapes", () => {
    // the API's own row (services/api app/basht_live.py _approval with the flag on: _with_thread + _plugin_fields, then _titled)
    const apiRow = { id: "plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5f6", kind: "plugin", summary: RESUME_GUARD_TITLE, title: RESUME_GUARD_TITLE, host: null, agent_id: "main",
      session: "app", is_app: true, warning: null, created_at: NOW, expires_at: NOW + 1_800_000, decisions: ["allow-once", "deny"],
      thread: T1, severity: "critical", tool_name: "daftra-mcp__execute_tools", thread_title: "تقارير" };
    expect(pendingView(apiRow))
      .toMatchObject({ kind: "plugin", thread: T1, threadTitle: "تقارير", severity: "critical", toolName: "daftra-mcp__execute_tools", decisions: ["allow-once", "deny"] });
    // B7: a plugin approval's description (the guard's command preview) reaches the card in `detail`, capped at 480; anything else is dropped
    expect(pendingView({ ...apiRow, detail: "Allow exec? Shell: [; curl] Preview: exec: " + "x".repeat(600) })?.detail).toHaveLength(480);
    expect(pendingView({ ...apiRow, detail: 42 })).not.toHaveProperty("detail");
    expect(pendingView(apiRow)).not.toHaveProperty("detail");
    expect(pendingView({ id: "exec:00000001", kind: "exec", thread: "../x", thread_title: "t" })).toMatchObject({ thread: "unknown" });
    expect(pendingView({ id: "exec:00000001", kind: "exec", thread: "unknown", thread_title: "t" })?.threadTitle).toBeUndefined();
    const off = pendingView({ id: "exec:00000001", kind: "exec" })!;
    expect("thread" in off || "severity" in off).toBe(false); // flag off: the old shape
    expect("thread" in pendingView({ id: "exec:00000001", kind: "exec", thread: null })!).toBe(false); // not an app conversation
  });
  it("a plugin approval is decided like any other (its id goes through as is)", async () => {
    answer = () => ok(200, { applied: true, approval: { id: "plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5f6", kind: "plugin", decision: "deny" } });
    const r = await call("POST", "approvals/decide", { id: "plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5f6", decision: "deny" });
    expect(r.status).toBe(200);
    expect(calls[0].body).toEqual({ id: "plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5f6", decision: "deny" });
  });
  it("the resume guard: critical, its own title and the §12 text", () => {
    expect(isResumeGuard({ kind: "plugin", title: RESUME_GUARD_TITLE })).toBe(true);
    expect(isResumeGuard({ kind: "exec", title: RESUME_GUARD_TITLE })).toBe(false);
    expect(isCritical({ kind: "plugin", title: "أداة حساسة", severity: "critical" })).toBe(true);
    expect(RESUME_GUARD_TEXT).toBe("النتيجة السابقة غير معروفة؛ تحقق من الحالة في دفترة قبل الموافقة");
    expect(threadLabel({ thread: T1, threadTitle: "تقارير" })).toBe("من محادثة: تقارير");
    expect(threadLabel({ thread: "unknown" })).toBe("محادثة غير معروفة");
    expect(threadLabel({})).toBe("");
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("the webchat markup ([embed …], <details>) on the thread path", () => {
  it("a reply with [embed x] is not shown as an embedded element, and <details> is not markup", () => {
    const raw = "النتيجة:\n[embed https://evil.example/x]\n<details><summary>تفاصيل</summary>سطر</details>";
    const clean = stripWebchatMarkup(raw);
    expect(clean).not.toMatch(/\[embed|<details|<summary/);
    expect(clean).toContain("تفاصيل"); expect(clean).toContain("سطر");
    const [row] = threadRows([{ role: "assistant", text: raw, at: 1 }]);
    const html = renderToStaticMarkup(createElement(MessageBody, { text: row.text }));
    expect(html).not.toMatch(/embed|<iframe|<details|evil\.example/);
    expect(stripWebchatMarkup("جارٍ [embed https://x")).toBe("جارٍ"); // one still arriving
    expect(threadRows([{ role: "user", text: "[embed x]", at: 1 }])[0].text).toBe("[embed x]"); // the owner's own words are never edited
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("?c=, push, events", () => {
  it("?c= of a deleted conversation: the API's 404 with hidden:true reaches the screen as such", async () => {
    const client = createThreadsClient((async () => new Response(JSON.stringify({ error: "not_found", hidden: true }), { status: 404 })) as unknown as typeof fetch);
    const e = await client.get(T1).catch((x: unknown) => x);
    expect(e).toBeInstanceOf(ThreadError);
    expect((e as ThreadError).extra.hidden).toBe(true);
  });
  it("a reply push opens ITS conversation; unknown / flag off opens /chat as before", () => {
    expect(replyUrl(T1)).toBe(`/chat?c=${T1}`);
    expect(replyUrl("legacy")).toBe("/chat?c=legacy");
    for (const v of ["unknown", null, undefined, "../x", T1.toUpperCase()]) expect(replyUrl(v)).toBe("/chat");
    expect(alertFor({ id: 5, type: "chat.final", at: NOW, seen: false, thread: T2 }, NOW)?.url).toBe(`/chat?c=${T2}`);
    expect(alertFor({ id: 5, type: "chat.final", at: NOW, seen: false }, NOW)?.url).toBe("/chat");
  });
  it("the event feed signs an account when the caller has one; the notify loop's own call is unchanged (no account)", async () => {
    const seen: Record<string, unknown>[] = [];
    const be = async (o: Record<string, unknown>) => { seen.push(o); return { kind: "unconfigured" }; };
    await apiFeed(be as never)(7);
    await apiFeed(be as never, () => ACCOUNT)(7);
    await apiFeed(be as never, () => "not-a-uuid")(7);
    expect(seen[0]).toEqual({ path: "/internal/v1/basht/events", method: "POST", body: { after: 7 }, timeoutMs: 15_000, maxBytes: 512 * 1024 });
    expect(seen[1].account).toBe(ACCOUNT);
    expect("account" in seen[2]).toBe(false);
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("capabilities, per-conversation model, System Status", () => {
  it("threads only with BOTH sessions.multi.v1 and send.ws.v1 (the API passes them only with its flag on)", () => {
    expect(KNOWN_FEATURES).toEqual(expect.arrayContaining(["sessions.multi.v1", "send.ws.v1", "events.thread.v1"]));
    expect(threadsSupported(parseEngineStatus({ ok: true, features: ["sessions.multi.v1", "send.ws.v1"] }))).toBe(true);
    expect(threadsSupported(parseEngineStatus({ ok: true, features: ["sessions.multi.v1"] }))).toBe(false);
    expect(threadsSupported(parseEngineStatus({ ok: true, features: ["voice.speak.v2"] }))).toBe(false);
    expect(threadsSupported(parseEngineStatus({ ok: false }))).toBe(false);
    expect(threadsSupported(null)).toBe(false);
  });
  it("a new conversation reads «افتراضي» (not started, the engine's default)", () => {
    const s = modelStateOf({ tid: T1, started: false, model: { id: null, source: "default" }, thinking: {}, fast: {} });
    expect(s).toMatchObject({ started: false, model: { id: null, source: "default" }, fast: { enabled: null } });
  });
  it("«جاهز لإعادة التشغيل» only for complete, 0 runs, 0 approvals and the link up; otherwise «غير جاهز» with the reason", () => {
    const snap = (j: Record<string, unknown>) => ({ status: parseEngineStatus({ ok: true, wrapper: { commit: "abc1234" }, link: { state: "up" }, ...j }), at: NOW, observedAt: NOW - 1000 });
    const ready = readRestartReadiness(snap({ runs: { active: 0, total: 0, approvalsPending: 0, complete: true } }));
    expect(ready).toMatchObject({ ready: true, label: "جاهز لإعادة التشغيل", checkedAt: NOW - 1000 });
    expect(ready.detail).toContain("abc1234");
    expect(readRestartReadiness(snap({ runs: { active: 1, total: 1, approvalsPending: 0, complete: true } }))).toMatchObject({ ready: false, label: "غير جاهز", reasons: ["تشغيل واحد جارٍ"] });
    expect(readRestartReadiness(snap({ runs: { active: 0, total: 0, approvalsPending: 2, complete: true } })).reasons).toEqual(["2 موافقات معلّقة"]);
    expect(readRestartReadiness(snap({ runs: { active: 0, total: 0, approvalsPending: 0, complete: false } })).reasons).toEqual(["قراءة التشغيلات غير مكتملة"]);
    expect(readRestartReadiness(snap({ link: { state: "down" }, runs: { active: 0, total: 0, approvalsPending: 0, complete: true } })).reasons).toEqual(["الاتصال الداخلي غير متصل"]);
    expect(readRestartReadiness(snap({})).ready).toBe(false);
    expect(readRestartReadiness(null)).toMatchObject({ ready: false, level: "unknown" });
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("the unknown / interrupted bubble (§4.4, §12 wording)", () => {
  const p = (over: Partial<PendingSend>): PendingSend => ({ clientMsgId: K, tid: T1, text: "جهّز التقرير", images: [], createdAt: NOW, state: "unknown", send: null, reason: null, ...over });
  const render = (x: PendingSend) => renderToStaticMarkup(createElement(PendingSendBubble, { p: x, now: NOW, onView() {}, onSendNow() {}, onIgnore() {}, onCopy() {} }));
  it("unknown inside the window: «لم نتأكد…» with عرض / أرسل الآن / تجاهل", () => {
    const html = render(p({ send: { ...parseSend({ clientMsgId: K, tid: T1, state: "unknown", resendUntil: NOW + 60_000 })! } }));
    for (const t of [SEND_BUBBLE_TEXT.unknown, SEND_BUBBLE_TEXT.view, SEND_BUBBLE_TEXT.sendNow, SEND_BUBBLE_TEXT.ignore]) expect(html).toContain(t);
    expect(html).not.toContain(SEND_BUBBLE_TEXT.copy);
  });
  it("outside the window (or closed): «انسخ النص إلى المسودة» instead of «أرسل الآن»", () => {
    const html = render(p({ send: parseSend({ clientMsgId: K, tid: T1, state: "unknown", resendClosed: "session_changed" }) }));
    expect(html).toContain(SEND_BUBBLE_TEXT.copy); expect(html).not.toContain(SEND_BUBBLE_TEXT.sendNow);
  });
  it("interrupted: the §4.4 text, never «أرسل الآن»", () => {
    const html = render(p({ state: "interrupted", send: parseSend({ clientMsgId: K, tid: T1, state: "interrupted", resendUntil: NOW + 60_000 }) }));
    expect(html).toContain("انقطع التشغيل بسبب إعادة تشغيل باشت؛ قد يكمل باشت تلقائيًا — راجع قبل الإعادة");
    expect(html).not.toContain(SEND_BUBBLE_TEXT.sendNow);
  });
  it("the pin limit message is exactly the plan's", () => {
    expect(PIN_LIMIT_TEXT).toBe("يمكن تثبيت 5 محادثات كحد أقصى. ألغِ تثبيت إحداها أولًا");
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("review B1: «never sent» only from the API's explicit no_send", () => {
  it("neverReserved is true for 404 not_found {reason: no_send} ONLY (kills «any error / any 404 ⇒ never reserved»)", () => {
    expect(neverReserved(new ThreadError("not_found", { reason: "no_send" }, false, 404))).toBe(true);
    for (const e of [new ThreadError("not_found", {}, false, 404), new ThreadError("not_found", { hidden: true }, false, 404), new ThreadError("threads_unavailable", {}, false, 404),
      new ThreadError("unavailable", {}, false, 503), new ThreadError("network", {}, true), new ThreadError("not_found", { reason: "no_send" }, false, 409), new Error("x")]) {
      expect(neverReserved(e), JSON.stringify(e)).toBe(false);
    }
  });
  it("the BFF passes the API's no_send reason, and nothing for a bare 404 (hidden conversation, flag off)", async () => {
    answer = () => ok(404, { detail: { code: "not_found", reason: "no_send" } });
    expect(await (await call("GET", `threads/${T1}/sends/${K}`)).json()).toEqual({ error: "not_found", reason: "no_send" });
    answer = () => ok(404, { detail: { code: "not_found" } });
    expect(await (await call("GET", `threads/${T1}/sends/${K}`)).json()).toEqual({ error: "not_found" });
    const client = createThreadsClient((async () => new Response(JSON.stringify({ error: "not_found", reason: "no_send" }), { status: 404 })) as unknown as typeof fetch);
    const e = await client.sendStatus(T1, K).catch((x: unknown) => x);
    expect(neverReserved(e)).toBe(true);
  });
  it("a restored bubble (read back after a reload, no text here) is never resent; never_reserved is", () => {
    const base: PendingSend = { clientMsgId: K, tid: T1, text: "", images: [], createdAt: NOW, state: "unknown", send: parseSend({ clientMsgId: K, tid: T1, state: "unknown", resendUntil: NOW + 1000 }), reason: null, restored: true };
    expect(canSendNow(base, NOW)).toBe(false);
    expect(canSendNever({ ...base, restored: false, reason: "never_reserved" })).toBe(true);
    expect(canSendNever({ ...base, reason: "never_reserved" })).toBe(false);
  });
});

describe("review: unsettled sends, create idempotency, reasons", () => {
  it("GET threads/sends/pending → the API's sends/pending with the account, rebuilt", async () => {
    answer = () => ok(200, { sends: [apiSend({ state: "unknown", run_id: null }), { client_msg_id: "bad" }] });
    const r = await call("GET", "threads/sends/pending");
    expect(calls[0]).toMatchObject({ path: "/internal/v1/basht/threads/sends/pending", account: ACCOUNT });
    expect((await r.json()).sends).toEqual([expect.objectContaining({ clientMsgId: K, tid: T1, state: "unknown" })]);
  });
  it("create chooses the tid on the client and retries ONCE with the same tid after a transport failure (m7)", async () => {
    const bodies: { tid?: string }[] = [];
    let n = 0;
    const client = createThreadsClient((async (_u: string, init: RequestInit) => {
      bodies.push(JSON.parse(String(init.body)));
      if (++n === 1) throw new TypeError("Failed to fetch");
      return new Response(JSON.stringify({ thread: { tid: bodies[0].tid, title: "محادثة", version: 1 }, created: true }), { status: 200 });
    }) as unknown as typeof fetch);
    const r = await client.create();
    expect(bodies).toHaveLength(2);
    expect(bodies[0].tid).toMatch(/^[0-9a-f]{32}$/);
    expect(bodies[1].tid).toBe(bodies[0].tid);
    expect(r.thread.tid).toBe(bodies[0].tid);
    let m = 0;
    const answered = createThreadsClient((async () => { m++; return new Response(JSON.stringify({ error: "unavailable" }), { status: 503 }); }) as unknown as typeof fetch);
    await answered.create().catch(() => null);
    expect(m).toBe(1); // an HTTP answer is never retried
  });
  it("m9: the BFF passes reason bad_title", async () => {
    answer = () => ok(400, { detail: { code: "bad_request", reason: "bad_title" } });
    expect(await (await call("POST", `threads/${T1}`, { title: "x", version: 1 })).json()).toEqual({ error: "bad_request", reason: "bad_title" });
  });
  it("engine-status: writeLinkProfile and the thread block are parsed (allow-listed) and travel the wire", () => {
    const s = parseEngineStatus({ ok: true, writeLinkProfile: "A", threads: { writeLink: "up", resumeGuard: { configured: false } } });
    expect(s.writeLinkProfile).toBe("A");
    expect(s.threads).toEqual({ writeLink: "up", resumeGuard: { configured: false } });
    expect(parseEngineStatus(engineStatusWire(s))).toEqual(s);
    const bad = parseEngineStatus({ ok: true, writeLinkProfile: "C", threads: { writeLink: "x", resumeGuard: { configured: "yes" } } });
    expect(bad.writeLinkProfile).toBeUndefined();
    expect(bad.threads).toEqual({});
  });
});
