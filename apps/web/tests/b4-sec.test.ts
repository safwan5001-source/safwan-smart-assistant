/**
 * BASHT B4 full-stack security campaign, app-side fixes. Each block names its finding and fails without the fix:
 * I-3 the BFF door opens for the APPROVED OWNER only (and forwards the owner's account on every pre-B4 call); M-1 a photo over the
 * conversation's 6 MiB is a definite 413 here; M-2 media routes keep their sandbox CSP over the site-wide one; M-3 a title with
 * nothing visible is refused; M-7 a legacy «محادثة جديدة» while threads are on gets its own answer, not «busy».
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { handleBashtChat, resetBashtLimits, type Deps } from "@/server/basht-chat";
import { resetOwnerSessionCache, SESSION_COOKIE, sessionCookieValue } from "@/server/owner-session";
import { BashtError, bashtErrorText, isDefiniteRefusal } from "@/lib/basht-client";
import { threadErrorText } from "@/lib/basht-threads";
import nextConfig from "../next.config";
// next's own matcher for `headers()` sources (compiled, untyped)
// @ts-expect-error no declaration file for next's compiled copy
import { pathToRegexp as ptr } from "next/dist/compiled/path-to-regexp";
const pathToRegexp = ptr as (source: string, keys: unknown[], opts: object) => RegExp;

const HOST = "app.example.test";
const NOW = 1_800_000_000_000;
const SECRET = "A".repeat(43);
const ACCOUNT = "0b5c1d0e-1111-4222-8333-444455556666";
const T1 = "0123456789abcdef0123456789abcdef";
const K = "d65fc949-4113-4cbe-a1a1-29f47545d14c";
const env = { BACKEND_URL: "https://api.internal.example", SERVICE_AUTH_SECRET: "s".repeat(48), NODE_ENV: "production", OWNER_AUTH: "on" };
const same = { origin: `https://${HOST}`, host: HOST, "sec-fetch-site": "same-origin" };
const session = { ...same, cookie: `${SESSION_COOKIE}=${sessionCookieValue(SECRET, env)}` };
const ok = (status: number, body: unknown) => ({ kind: "ok" as const, status, json: body });

type Call = { path: string; method?: string; body?: Record<string, unknown>; account?: string | null };
let calls: Call[];
let sessionAnswer: unknown;
let answer: (c: Call) => unknown;
const backend = vi.fn(async (c: Call) => {
  if (c.path === "/internal/v1/auth/session") return sessionAnswer;
  calls.push(c);
  return answer(c);
});
let fetchImpl: ReturnType<typeof vi.fn>;
const deps = (): Deps => ({ env, callBackend: backend as unknown as Deps["callBackend"], now: () => NOW, fetchImpl } as Deps);
const req = (method: string, path: string, body?: unknown) =>
  new Request(`https://${HOST}/api/basht/${path}`, { method, headers: { ...(body !== undefined ? { "content-type": "application/json" } : {}), ...session }, body: body === undefined ? undefined : JSON.stringify(body) });
const call = (method: string, path: string, body?: unknown) => handleBashtChat(req(method, path, body), path.split("?")[0].split("/"), deps());
beforeEach(() => {
  calls = []; answer = () => ok(200, {}); backend.mockClear(); resetBashtLimits(); resetOwnerSessionCache();
  sessionAnswer = ok(200, { account_id: ACCOUNT, owner: true });
  fetchImpl = vi.fn(async () => new Response(new Uint8Array([1, 2, 3]), { status: 200, headers: { "content-type": "image/png" } }));
});

describe("I-3: the door opens for the approved owner only", () => {
  const ROUTES: [string, string, unknown?][] = [["GET", "approvals"], ["GET", "approvals/history"], ["POST", "approvals/decide", { id: "2f075550-246c-4742-97d7-5268e18d63d2", decision: "deny" }],
    ["GET", "history?key=agent:main:app:owner"], ["POST", "send", { message: "مرحبا" }], ["GET", "sessions"], ["POST", "new", {}], ["GET", "search?q=x"],
    ["GET", "models"], ["GET", `runs/${K}`], ["GET", "threads?tab=active"]];
  it("an answer saying owner:false (a valid session of another account) is «not signed in»: nothing is asked", async () => {
    for (const s of [ok(200, { account_id: ACCOUNT, owner: false }), ok(200, { owner: true }), ok(200, { account_id: 7, owner: true })]) {
      sessionAnswer = s; resetOwnerSessionCache();
      for (const [m, p, b] of ROUTES) {
        calls = [];
        const r = await call(m, p, b);
        expect(r.status, `${m} ${p}`).toBe(401);
        expect(calls, `${m} ${p}`).toHaveLength(0);
      }
      const st = await (await call("GET", "status")).json();
      expect(st.authenticated).toBe(false);
    }
  });
  it("I-a (rollback): an API from before this rule answers without `owner`: still the owner (no /login loop)", async () => {
    sessionAnswer = ok(200, { account_id: ACCOUNT });
    expect((await (await call("GET", "status")).json()).authenticated).toBe(true);
    const r = await call("GET", "approvals");
    expect(r.status).toBe(200);
    expect(calls[0].account).toBe(ACCOUNT);
  });
  it("the owner's session opens it, and its account rides on every pre-B4 call too (the API refuses any other account)", async () => {
    for (const [m, p, b] of ROUTES) {
      calls = [];
      const r = await call(m, p, b);
      expect(r.status, `${m} ${p}`).toBe(200);
      expect(calls.length, `${m} ${p}`).toBeGreaterThan(0);
      for (const c of calls) expect(c.account, `${m} ${p}`).toBe(ACCOUNT);
    }
    for (const p of ["voice-status", "engine-status"]) { calls = []; await call("GET", p); expect(calls[0].account, p).toBe(ACCOUNT); }
    await call("GET", `media?key=agent:main:app:owner&msg=abcdef&ref=${"0".repeat(32)}`);
    const h = (fetchImpl.mock.calls[0] as [unknown, { headers: Record<string, string> }])[1].headers;
    expect(h["x-svc-acct"]).toBe(ACCOUNT);
  });
});

describe("m-1 / m-5 (W12): the account on the control, voice and browser calls", () => {
  it("every control route (tasks, usage, memory, capabilities) carries the owner's account", async () => {
    for (const [m, p, b] of [["GET", "automations"], ["GET", "automations/job-1/runs"], ["POST", "automations/job-1/run", {}], ["POST", "automations/job-1/enabled", { enabled: true }],
      ["GET", "usage"], ["GET", "memory/status"], ["GET", "capabilities"]] as [string, string, unknown?][]) {
      calls = [];
      await call(m, p, b);
      expect(calls.length, `${m} ${p}`).toBe(1);
      expect(calls[0].account, `${m} ${p}`).toBe(ACCOUNT);
    }
  });
  it("speak, transcribe, voice-status and engine-status each carry it", async () => {
    const stream = vi.fn(async (_o: { account?: string | null }) => ({ kind: "stream" as const, contentType: "audio/mpeg", body: new Response(new Uint8Array([1, 2])).body! }));
    const d = { ...deps(), streamBackend: stream } as unknown as Deps;
    expect((await handleBashtChat(req("POST", "speak", { text: "مرحبا" }), ["speak"], d)).status).toBe(200);
    expect(stream.mock.calls[0][0].account).toBe(ACCOUNT);
    calls = [];
    answer = () => ok(200, { text: "مرحبا" });
    const audio = new Request(`https://${HOST}/api/basht/transcribe`, { method: "POST", headers: { ...session, "content-type": "audio/webm" }, body: new Uint8Array(2048) });
    expect((await handleBashtChat(audio, ["transcribe"], deps())).status).toBe(200);
    expect(calls[0].path).toBe("/internal/v1/basht/transcribe");
    expect(calls[0].account).toBe(ACCOUNT);
    for (const p of ["voice-status", "engine-status"]) { calls = []; await call("GET", p); expect(calls[0].path, p).toBe(`/internal/v1/basht/${p}`); expect(calls[0].account, p).toBe(ACCOUNT); }
  });
  it("the browser door's task calls carry it too", async () => {
    const { handleBrowserChat } = await import("@/server/browser-chat/api");
    const id = K;
    answer = () => ok(200, { id, status: "done" });
    const r = new Request(`https://${HOST}/api/browser/tasks/${id}`, { method: "GET", headers: session });
    await handleBrowserChat(r, ["tasks", id], { env, callBackend: backend as unknown as Deps["callBackend"], now: () => NOW });
    const task = calls.find((c) => c.path.startsWith("/internal/v1/browser/tasks"));
    expect(task, JSON.stringify(calls)).toBeDefined();
    expect(task?.account).toBe(ACCOUNT);
  });
});

describe("M-1: a photo over the conversation's limit is a definite refusal here", () => {
  const b64 = (bytes: number) => "QUFB".repeat(Math.ceil(bytes / 3));
  it("7.5 MB in a thread: 413 too_large (image_too_large), the API is never asked; 5 MB goes on", async () => {
    for (const path of [`threads/${T1}/send`, `threads/${T1}/sends/${K}/resend`]) {
      calls = [];
      const r = await call("POST", path, { message: "صورة", clientMsgId: K, images: [{ mime: "image/jpeg", data: b64(7_500_000) }] });
      expect(r.status, path).toBe(413);
      expect(await r.json()).toEqual({ error: "too_large", reason: "image_too_large" });
      expect(calls).toHaveLength(0);
    }
    answer = () => ok(200, { send: { client_msg_id: K, tid: T1, state: "accepted", run_id: K } });
    expect((await call("POST", `threads/${T1}/send`, { message: "صورة", clientMsgId: K, images: [{ mime: "image/jpeg", data: b64(5_000_000) }] })).status).toBe(200);
    // the legacy send-media keeps its own 10 MiB
    answer = () => ok(200, { run_id: K });
    expect((await call("POST", "send-media", { message: "x", images: [{ mime: "image/jpeg", data: b64(7_500_000) }] })).status).toBe(200);
  });
  it("the API's 413 (its body limit or photo check: before any reservation) is a definite too_large, never outcome_unknown", async () => {
    for (const body of [{ detail: { code: "payload_too_large" } }, { detail: { code: "too_large", reason: "image_too_large" } }, null]) {
      answer = () => ok(413, body);
      const r = await call("POST", `threads/${T1}/send`, { message: "x", clientMsgId: K });
      expect(r.status).toBe(413);
      expect((await r.json()).error).toBe("too_large");
    }
    answer = () => ok(422, { detail: [{ type: "string_too_long", loc: ["body", "images", 0, "data"], msg: "too long" }] });
    expect((await (await call("POST", `threads/${T1}/send`, { message: "x", clientMsgId: K })).json()).error).toBe("bad_request");
    expect(threadErrorText("too_large")).toContain("6");
  });
});

describe("M-3: a title with nothing visible in it", () => {
  it("only format marks and spaces: 400 bad_title, before the API; visible titles with marks pass as typed", async () => {
    // B4-sec m-2: every probe that shows nothing: Default_Ignorable_Code_Point (each range, both ends), Mn/Me marks, Hangul fillers,
    // the Braille blank (the same list as the API's test)
    const probes = [0x00AD, 0x034F, 0x061C, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180E, 0x180F, 0x200B, 0x200F, 0x202A, 0x202E,
      0x2060, 0x2064, 0x2065, 0x2066, 0x206F, 0x3164, 0xFE00, 0xFE0F, 0xFEFF, 0xFFA0, 0xFFF0, 0xFFF8, 0x1BCA0, 0x1BCA3,
      0x1D173, 0x1D17A, 0xE0000, 0xE0001, 0xE0020, 0xE007F, 0xE0100, 0xE01EF, 0xE0FFF, 0x0300, 0x0301, 0x064B, 0x0670, 0x05B0, 0x20DD, 0x0488, 0x2800,
      0xFFF9, 0xFFFB]; // the last two: format characters (Cf) that are not Default_Ignorable
    const one = probes.map((c) => String.fromCodePoint(c));
    for (const title of ["\u200f", "\u200b \u200f", "\u2066\u2069", "\u202e", "\u180e", ...one, ...one.map((c) => `${c} ${c}`)]) {
      calls = []; resetBashtLimits(); // the door's 30 writes a minute

      const r = await call("POST", "threads", { title });
      expect(r.status, JSON.stringify(title)).toBe(400);
      expect(await r.json()).toEqual({ error: "bad_request", reason: "bad_title" });
      expect((await call("POST", `threads/${T1}`, { title, version: 1 })).status).toBe(400);
      expect(calls).toHaveLength(0);
    }
    answer = () => ok(200, { thread: { tid: T1, title: "x", version: 1 } });
    for (const title of ["\u200fمرحبا", "a\u200b", "\u202eabc", "e\u0301", "\u2800a", "\u3164ب", "x\ufe0f"]) {
      calls = [];
      expect((await call("POST", "threads", { title })).status).toBe(200);
      expect(calls[0].body).toEqual({ title });
    }
  });
});

describe("M-7: legacy «محادثة جديدة» while independent conversations are on", () => {
  it("409 use_legacy_reset reaches the app as itself (a definite refusal with its own text); any other 409 is still busy", async () => {
    answer = () => ok(409, { detail: { code: "use_legacy_reset" } });
    const r = await call("POST", "new", {});
    expect(r.status).toBe(409);
    expect(await r.json()).toEqual({ error: "use_legacy_reset" });
    answer = () => ok(409, { detail: { code: "something_else" } });
    expect(await (await call("POST", "new", {})).json()).toEqual({ error: "busy" });
    const e = new BashtError("use_legacy_reset");
    expect(isDefiniteRefusal(e)).toBe(true);
    expect(e.message).toBe(bashtErrorText("use_legacy_reset"));
    expect(e.message).not.toBe(bashtErrorText("busy"));
    expect(e.message).toContain("المحادثات المستقلة");
  });
});

describe("PR #72: the state row says how old the API's read is", () => {
  it("age_ms passes as ageMs; absent from an older API, it stays absent (and parses as null)", async () => {
    answer = () => ok(200, { threads: { [T1]: { exists: true, archived: false, has_active_run: false, age_ms: 1234 }, legacy: { exists: true, has_active_run: true } } });
    const j = await (await call("GET", `threads/state?tids=${T1},legacy`)).json();
    expect(j.threads[T1].ageMs).toBe(1234);
    expect("ageMs" in j.threads.legacy).toBe(false);
    const { parseEngineState } = await import("@/lib/basht-threads");
    expect(parseEngineState(j.threads[T1]).ageMs).toBe(1234);
    expect(parseEngineState(j.threads.legacy).ageMs).toBeNull();
  });
});

describe("M-2: media keeps its own sandbox policy", () => {
  const effective = async (path: string, key: string) => {
    let v: string | undefined;
    for (const rule of await nextConfig.headers!()) {
      if (!pathToRegexp(rule.source, [], {}).test(path)) continue;
      for (const h of rule.headers) if (h.key.toLowerCase() === key.toLowerCase()) v = h.value; // the LAST matching rule wins
    }
    return v;
  };
  it("both media routes get default-src 'none'; sandbox; every other page keeps the site-wide policy", async () => {
    for (const p of ["/api/basht/media", `/api/basht/threads/${T1}/media`, "/api/basht/threads/legacy/media"]) {
      expect(await effective(p, "Content-Security-Policy"), p).toBe("default-src 'none'; sandbox");
      expect(await effective(p, "X-Content-Type-Options"), p).toBe("nosniff");
    }
    for (const p of ["/", "/chat", "/api/basht/history", `/api/basht/threads/${T1}/history`, "/api/basht/media/x"]) {
      expect(await effective(p, "Content-Security-Policy"), p).toMatch(/^default-src 'self'/);
    }
  });
});
