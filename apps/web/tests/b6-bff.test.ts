/**
 * BASHT B6 (W): the BFF routes of live sync, global search and read state — POST /api/basht/{events, threads/search, threads/read}
 * (+ the POST form of the legacy /search), behind the same owner door as every other /api/basht route.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { handleBashtChat, resetBashtLimits, type Deps } from "@/server/basht-chat";
import { resetOwnerSessionCache, SESSION_COOKIE, sessionCookieValue } from "@/server/owner-session";
import { activePolls, deviceKey, feedView, MAX_WAIT_S, POLLS_PER_MIN } from "@/server/basht-sync";
import { searchHits } from "@/server/basht-threads";

const HOST = "app.example.test";
const NOW = 1_800_000_000_000;
const SECRET = "A".repeat(43), SECRET2 = "B".repeat(43);
const ACCOUNT = "0b5c1d0e-1111-4222-8333-444455556666";
const T1 = "0123456789abcdef0123456789abcdef";
const env = { BACKEND_URL: "https://api.internal.example", SERVICE_AUTH_SECRET: "s".repeat(48), NODE_ENV: "production", OWNER_AUTH: "on" };
const same = { origin: `https://${HOST}`, host: HOST, "sec-fetch-site": "same-origin" };
const sessionOf = (secret: string) => ({ ...same, cookie: `${SESSION_COOKIE}=${sessionCookieValue(secret, env)}` });
const session = sessionOf(SECRET);
const ok = (status: number, body: unknown) => ({ kind: "ok" as const, status, json: body });

type Call = { path: string; method?: string; body?: Record<string, unknown>; account?: string | null; timeoutMs?: number; signal?: AbortSignal };
let calls: Call[];
let answer: (c: Call) => unknown;
const backend = vi.fn(async (c: Call) => {
  if (c.path === "/internal/v1/auth/session") return ok(200, { account_id: ACCOUNT, owner: true });
  calls.push(c);
  return answer(c);
});
const deps = (): Deps => ({ env, callBackend: backend as unknown as Deps["callBackend"], now: () => NOW });
const req = (method: string, path: string, body?: unknown, headers: Record<string, string> = session, signal?: AbortSignal) =>
  new Request(`https://${HOST}/api/basht/${path}`, { method, headers: { ...(body !== undefined ? { "content-type": "application/json" } : {}), ...headers },
    body: body === undefined ? undefined : JSON.stringify(body), ...(signal ? { signal } : {}) });
const call = (method: string, path: string, body?: unknown, headers?: Record<string, string>, signal?: AbortSignal) =>
  handleBashtChat(req(method, path, body, headers, signal), path.split("?")[0].split("/"), deps());
beforeEach(() => { calls = []; answer = () => ok(200, {}); backend.mockClear(); resetBashtLimits(); resetOwnerSessionCache(); vi.restoreAllMocks(); });

const feed = (over: Record<string, unknown> = {}) => ({ available: true, events: [], epoch: "abcdef01", latest: 10, next_after: 10, more: false, truncated: false, link: { state: "up" }, ...over });

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("POST /api/basht/events", () => {
  it("passes {after, wait} to the API (wait capped at 20) WITH the owner's account, and answers fixed fields only", async () => {
    answer = () => ok(200, feed({
      events: [
        { id: 11, type: "chat.final", at: NOW, thread: T1, session: "app", seen: false, text: "SECRET REPLY", approval: { summary: "rm -rf /" } },
        { id: 12, type: "approval.requested", at: NOW, approval: { id: "x" } },          // not a sync event: dropped
        { id: 13, type: "chat.error", at: NOW, thread: "legacy" },
        { id: 14, type: "chat.final", at: NOW, thread: "../../etc/passwd" },              // a bad conversation id reads as "none"
        { id: "15", type: "chat.final" },                                                  // a bad id: dropped
        { id: 16, type: "gateway.up", at: NOW, down_for_ms: 5, path: "/data/x" },
      ], next_after: 16, latest: 16, more: true,
    }));
    const r = await call("POST", "events", { after: 10, wait: 99 });
    expect(r.status).toBe(200);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatchObject({ path: "/internal/v1/basht/events", method: "POST", body: { after: 10, wait: MAX_WAIT_S }, account: ACCOUNT });
    const j = await r.json();
    expect(j).toEqual({ available: true, epoch: "abcdef01", latest: 16, nextAfter: 16, more: true, truncated: false, events: [
      { id: 11, type: "chat.final", at: NOW, thread: T1 }, { id: 13, type: "chat.error", at: NOW, thread: "legacy" },
      { id: 14, type: "chat.final", at: NOW, thread: null }, { id: 16, type: "gateway.up", at: NOW, thread: null },
    ] });
    const text = JSON.stringify(j);
    for (const leak of ["SECRET REPLY", "rm -rf", "/data", "passwd", "approval"]) expect(text).not.toContain(leak);
  });
  it("defaults: no body is {after: 0, wait: 0}; the upstream timeout covers the wait", async () => {
    answer = () => ok(200, feed());
    expect((await call("POST", "events", {})).status).toBe(200);
    expect(calls[0].body).toEqual({ after: 0, wait: 0 });
    calls = [];
    await call("POST", "events", { after: 5, wait: 20 });
    expect(calls[0].timeoutMs).toBeGreaterThan(20_000);
    expect(calls[0].timeoutMs).toBeLessThanOrEqual(35_000);
  });
  it.each([[{ after: -1 }], [{ after: 1.5 }], [{ after: "5" }], [{ after: 1e17 }], [{ wait: -1 }], [{ wait: 2.5 }], [{ wait: "20" }], [{ after: null, wait: [] }]])("%j is refused 400 before the API is asked", async (b) => {
    expect((await call("POST", "events", b)).status).toBe(400);
    expect(calls).toHaveLength(0);
  });
  it("only POST; the door's checks apply (signed out 401, cross-origin 403, GET 404)", async () => {
    expect((await call("GET", "events")).status).toBe(404);
    expect((await call("POST", "events", {}, { ...session, "sec-fetch-site": "cross-site", origin: "https://evil.example" })).status).toBe(403);
    expect((await call("POST", "events", {}, same)).status).toBe(401);
    expect(calls).toHaveLength(0);
  });
  it("ONE long poll per device: a second concurrent one is refused 429 busy at once, never reaching the API", async () => {
    let release!: (v: unknown) => void;
    answer = () => new Promise((res) => { release = res; });
    const first = call("POST", "events", { after: 1, wait: 20 });
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(activePolls()).toBe(1);
    const second = await call("POST", "events", { after: 1, wait: 20 });
    expect(second.status).toBe(429);
    expect(await second.json()).toEqual({ error: "busy" });
    expect(second.headers.get("retry-after")).toBe("2");
    expect(calls).toHaveLength(1);
    release(ok(200, feed()));
    expect((await first).status).toBe(200);
    expect(activePolls()).toBe(0);
    // freed: the next one goes through
    answer = () => ok(200, feed());
    expect((await call("POST", "events", { after: 1, wait: 0 })).status).toBe(200);
  });
  it("another DEVICE (another session cookie) is independent of the first one's long poll", async () => {
    let release!: (v: unknown) => void;
    answer = (c) => (c.body?.after === 1 ? new Promise((res) => { release = res; }) : ok(200, feed()));
    const first = call("POST", "events", { after: 1, wait: 20 });
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    const other = await call("POST", "events", { after: 2, wait: 0 }, sessionOf(SECRET2));
    expect(other.status).toBe(200);
    release(ok(200, feed())); await first;
  });
  it("a busy refusal costs no budget: after many refused polls the device can still poll up to its limit", async () => {
    let release!: (v: unknown) => void;
    answer = () => new Promise((res) => { release = res; });
    const first = call("POST", "events", { after: 1, wait: 20 });
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    for (let i = 0; i < 10; i++) expect((await call("POST", "events", {})).status).toBe(429);
    release(ok(200, feed())); await first;
    answer = () => ok(200, feed());
    for (let i = 0; i < POLLS_PER_MIN - 1; i++) expect((await call("POST", "events", { after: 1 })).status, `poll ${i + 2}`).toBe(200);
  });
  it(`at most ${POLLS_PER_MIN} polls a minute per device (429 rate_limited), and not for another device`, async () => {
    answer = () => ok(200, feed());
    for (let i = 0; i < POLLS_PER_MIN; i++) expect((await call("POST", "events", { after: i })).status).toBe(200);
    const over = await call("POST", "events", { after: 9 });
    expect(over.status).toBe(429);
    expect(await over.json()).toEqual({ error: "rate_limited" });
    expect(calls).toHaveLength(POLLS_PER_MIN);
    expect((await call("POST", "events", { after: 9 }, sessionOf(SECRET2))).status).toBe(200);
    resetBashtLimits();
    expect((await call("POST", "events", { after: 9 })).status).toBe(200);
  });
  it("polls never use the door's write budget (sends): 40 polls' worth of reads leave the 30 writes intact", async () => {
    answer = (c) => (c.path.endsWith("/events") ? ok(200, feed()) : ok(200, {}));
    for (let i = 0; i < 5; i++) await call("POST", "events", {});
    // the write budget (30/min) is untouched: 30 posts of a write route succeed
    for (let i = 0; i < 30; i++) expect((await call("POST", "threads/legacy/reset", {})).status, `write ${i + 1}`).not.toBe(429);
    expect((await call("POST", "threads/legacy/reset", {})).status).toBe(429);
  });
  it("the browser going away aborts the upstream request, answers nothing useful, and frees the device", async () => {
    const ctl = new AbortController();
    let seen: AbortSignal | undefined;
    answer = (c) => { seen = c.signal; return new Promise((res) => c.signal?.addEventListener("abort", () => res({ kind: "unreachable" }))); };
    const pending = call("POST", "events", { after: 1, wait: 20 }, undefined, ctl.signal);
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(seen).toBeDefined();
    expect(seen!.aborted).toBe(false);
    ctl.abort();
    await pending;
    expect(seen!.aborted).toBe(true);
    expect(activePolls()).toBe(0);
  });
  it("a thrown backend call still frees the device (no leaked lock)", async () => {
    answer = () => { throw new Error("boom"); };
    await expect(call("POST", "events", {})).rejects.toThrow("boom");
    expect(activePolls()).toBe(0);
  });
  it.each([
    [ok(404, { detail: { code: "not_found" } }), 404, "not_found"],
    [ok(429, {}), 429, "rate_limited"],
    [{ kind: "unavailable", status: 429 }, 429, "rate_limited"],
    [{ kind: "unavailable", status: 502 }, 503, "unavailable"],
    [{ kind: "unreachable" }, 503, "unavailable"],
    [{ kind: "rejected", status: 403 }, 403, "owner_session_required"],
    [{ kind: "unconfigured" }, 503, "unavailable"],
    [ok(200, { available: false, events: [], epoch: null, latest: null }), 200, undefined],
  ])("API answer %j → %i %s", async (a, status, code) => {
    answer = () => a;
    const r = await call("POST", "events", { after: 3 });
    expect(r.status).toBe(status);
    if (code) expect((await r.json()).error).toBe(code);
    else expect(await r.json()).toMatchObject({ available: false, events: [], epoch: null });
  });
  it("never logs anything (a feed carries conversation ids)", async () => {
    const spies = (["log", "info", "warn", "error", "debug"] as const).map((k) => vi.spyOn(console, k).mockImplementation(() => {}));
    answer = () => ok(200, feed({ events: [{ id: 1, type: "chat.final", thread: T1 }] }));
    await call("POST", "events", { after: 0 });
    for (const s of spies) expect(s).not.toHaveBeenCalled();
  });
  it("deviceKey: one stable keyed hash per session cookie; the cookie value itself never appears", () => {
    const a = deviceKey(req("POST", "events", {}), env), b = deviceKey(req("POST", "events", {}, sessionOf(SECRET2)), env);
    expect(a).toMatch(/^[0-9a-f]{24}$/);
    expect(a).not.toBe(b);
    expect(a).toBe(deviceKey(req("POST", "events", {}), env));
    expect(a).not.toContain(SECRET);
    expect(deviceKey(req("POST", "events", {}, same), env)).toBe("owner");
  });
  it("feedView: caps the page, ignores garbage, keeps order", () => {
    expect(feedView({})).toEqual({ available: true, events: [], epoch: null, latest: null, nextAfter: null, more: false, truncated: false });
    const many = Array.from({ length: 300 }, (_, i) => ({ id: i + 1, type: "chat.final", thread: "legacy" }));
    expect(feedView({ events: many }).events).toHaveLength(200);
    expect(feedView({ epoch: "NOT-HEX!", events: "x", latest: -4 })).toMatchObject({ epoch: null, events: [], latest: null });
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
const apiHit = (over: Record<string, unknown> = {}) => ({ source: "app", tid: T1, message_id: "row000007", role: "assistant", at: NOW - 1000, snippet: "نص المقتطف", ...over });

describe("POST /api/basht/threads/search (the query is in the body, never in a URL)", () => {
  it("passes q, sources and the date bounds to the API with the account, and answers the contract's fixed shape", async () => {
    answer = () => ok(200, { results: [apiHit(), apiHit({ source: "main", tid: null, message_id: "main-000001", role: "user" }), apiHit({ source: "whatsapp_owner", tid: null, message_id: "wa-000001" })], truncated: true, indexing: true });
    const r = await call("POST", "threads/search", { q: "  تقرير  ", sources: ["app", "main", "app"], from_ms: 1000, to_ms: NOW });
    expect(r.status).toBe(200);
    expect(calls[0]).toMatchObject({ path: "/internal/v1/basht/threads/search", method: "POST", account: ACCOUNT, body: { q: "تقرير", sources: ["app", "main"], from_ms: 1000, to_ms: NOW } });
    expect(await r.json()).toEqual({ truncated: true, indexing: true, results: [
      { source: "app", tid: T1, messageId: "row000007", role: "assistant", at: NOW - 1000, snippet: "نص المقتطف" },
      { source: "main", tid: null, messageId: "main-000001", role: "user", at: NOW - 1000, snippet: "نص المقتطف" },
      { source: "whatsapp_owner", tid: null, messageId: "wa-000001", role: "assistant", at: NOW - 1000, snippet: "نص المقتطف" },
    ] });
  });
  it("only q is required; absent sources/dates are not sent", async () => {
    answer = () => ok(200, { results: [] });
    expect((await call("POST", "threads/search", { q: "x" })).status).toBe(200);
    expect(calls[0].body).toEqual({ q: "x" });
    expect(await (await call("POST", "threads/search", { q: "x" })).json()).toEqual({ results: [], truncated: false, indexing: false });
  });
  it.each([
    [{}], [{ q: "" }], [{ q: "   " }], [{ q: 5 }], [{ q: "x".repeat(201) }],
    [{ q: "x", sources: [] }], [{ q: "x", sources: "app" }], [{ q: "x", sources: ["group"] }], [{ q: "x", sources: ["app", "main", "whatsapp_owner", "app"] }],
    [{ q: "x", sources: ["agent:main:whatsapp:group:1"] }], [{ q: "x", sources: [{ source: "app" }] }],
    [{ q: "x", from_ms: -1 }], [{ q: "x", to_ms: "9" }], [{ q: "x", from_ms: 5, to_ms: 4 }], [{ q: "x", from_ms: 1.5 }],
  ])("%j is refused 400 before the API is asked", async (b) => {
    expect((await call("POST", "threads/search", b)).status).toBe(400);
    expect(calls).toHaveLength(0);
  });
  it("hits outside the contract are DROPPED, never shown: another source, an app hit without a tid, a main hit with one, a bad id", () => {
    const out = searchHits([
      apiHit(), apiHit({ source: "whatsapp_group", tid: null }), apiHit({ source: "app", tid: null }), apiHit({ source: "main", tid: T1 }),
      apiHit({ message_id: "x" }), apiHit({ message_id: 7 }), apiHit({ tid: "../x" }), "junk", null, apiHit({ source: "main", tid: null, message_id: "okok0001" }),
    ]);
    expect(out.map((h) => [h.source, h.messageId])).toEqual([["app", "row000007"], ["main", "okok0001"]]);
  });
  it("caps the snippet and the list; an API from before B6 (no `source`) is read as app hits", () => {
    const out = searchHits(Array.from({ length: 40 }, (_, i) => ({ tid: T1, message_id: `row${String(i).padStart(6, "0")}`, role: "user", at: 1, snippet: "ب".repeat(900) })));
    expect(out).toHaveLength(25);
    expect(out[0].source).toBe("app");
    expect((out[0].snippet as string).length).toBe(400);
  });
  it("counts in the READ budget (a search typed as you go never uses up the sends' 30-a-minute)", async () => {
    answer = () => ok(200, { results: [] });
    for (let i = 0; i < 40; i++) expect((await call("POST", "threads/search", { q: "x" })).status, `search ${i + 1}`).toBe(200);
  });
  it("API refusals use the thread codes (429 rate_limited, 404 threads_unavailable, 400 bad_request); an outage is 503 unavailable", async () => {
    answer = () => ok(429, { detail: { code: "rate_limited" } });
    expect((await call("POST", "threads/search", { q: "x" })).status).toBe(429);
    answer = () => ok(404, { detail: { code: "threads_unavailable" } });
    expect((await call("POST", "threads/search", { q: "x" })).status).toBe(404);
    answer = () => ({ kind: "unreachable" });
    expect((await call("POST", "threads/search", { q: "x" })).status).toBe(503);
  });
  it("never logs the query or a snippet", async () => {
    const spies = (["log", "info", "warn", "error", "debug"] as const).map((k) => vi.spyOn(console, k).mockImplementation(() => {}));
    answer = () => ok(200, { results: [apiHit({ snippet: "سر خاص جدا" })] });
    await call("POST", "threads/search", { q: "كلمة سرية" });
    answer = () => ({ kind: "unreachable" });
    await call("POST", "threads/search", { q: "كلمة سرية" });
    for (const s of spies) expect(s).not.toHaveBeenCalled();
  });
  it("COMPAT SHIM: the old GET ?q= still answers the old shape (app hits, tid + messageId) for a page cached before this release", async () => {
    answer = () => ok(200, { results: [apiHit(), apiHit({ source: "main", tid: null, message_id: "main-000001" })], truncated: false, indexing: true });
    const r = await call("GET", "threads/search?q=تقرير");
    expect(r.status).toBe(200);
    expect(calls[0].body).toEqual({ q: "تقرير" });
    expect(await r.json()).toEqual({ results: [{ tid: T1, messageId: "row000007", role: "assistant", at: NOW - 1000, snippet: "نص المقتطف" }], truncated: false });
    expect((await call("GET", "threads/search?q=")).status).toBe(400);
    expect((await call("GET", `threads/search?q=${"x".repeat(201)}`)).status).toBe(400);
  });
});

describe("POST /api/basht/search (the legacy conversation's search, body form) + its GET compatibility shim", () => {
  it("POST {q} reaches the API; GET ?q= still works and says it is deprecated", async () => {
    answer = () => ok(200, { results: [{ key: "agent:main:app:owner", message_id: "abc12345", role: "user", at: 1, snippet: "x" }] });
    const post = await call("POST", "search", { q: " تقرير " });
    expect(post.status).toBe(200);
    expect(calls[0]).toMatchObject({ path: "/internal/v1/basht/search", body: { q: "تقرير" } });
    expect(post.headers.get("deprecation")).toBeNull();
    const get = await call("GET", `search?q=${encodeURIComponent("تقرير")}`);
    expect(get.status).toBe(200);
    expect(get.headers.get("deprecation")).toBe("true");
    for (const b of [{}, { q: "" }, { q: "x".repeat(201) }, { q: 4 }]) expect((await call("POST", "search", b)).status).toBe(400);
  });
});

describe("POST /api/basht/threads/read", () => {
  it("marks one conversation read (account on the call) and answers lastReadAt / unread", async () => {
    answer = () => ok(200, { tid: T1, last_read_at: NOW, unread: false });
    const r = await call("POST", "threads/read", { tid: T1 });
    expect(r.status).toBe(200);
    expect(calls[0]).toMatchObject({ path: "/internal/v1/basht/threads/read", account: ACCOUNT, body: { tid: T1 } });
    expect(await r.json()).toEqual({ tid: T1, lastReadAt: NOW, unread: false });
    await call("POST", "threads/read", { tid: "legacy", upto_ms: 1234 });
    expect(calls[1].body).toEqual({ tid: "legacy", upto_ms: 1234 });
  });
  it.each([[{}], [{ tid: "nope" }], [{ tid: T1.toUpperCase() }], [{ tid: 5 }], [{ tid: T1, upto_ms: -1 }], [{ tid: T1, upto_ms: "1" }], [{ tid: T1, upto_ms: 1.2 }]])("%j is refused 400", async (b) => {
    expect((await call("POST", "threads/read", b)).status).toBe(400);
    expect(calls).toHaveLength(0);
  });
  it("another account's / a missing conversation is the API's 404 not_found; read marks use the read budget", async () => {
    answer = () => ok(404, { detail: { code: "not_found" } });
    expect((await call("POST", "threads/read", { tid: T1 })).status).toBe(404);
    answer = () => ok(200, { tid: T1, last_read_at: NOW, unread: false });
    for (let i = 0; i < 40; i++) expect((await call("POST", "threads/read", { tid: T1 })).status).toBe(200);
  });
  it("cross-origin and signed-out requests never reach the API", async () => {
    expect((await call("POST", "threads/read", { tid: T1 }, { ...session, "sec-fetch-site": "cross-site", origin: "https://evil.example" })).status).toBe(403);
    expect((await call("POST", "threads/read", { tid: T1 }, same)).status).toBe(401);
    expect(calls).toHaveLength(0);
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
import { b6Caps, engineStatusWire, parseEngineStatus } from "@/lib/engine-status";

describe("capabilities (search_v2 / sync_v1 / read_state / history_around) in the engine status", () => {
  it("only an explicit `true` of the known keys is a capability; anything else is dropped; absent = all off", () => {
    expect(b6Caps(parseEngineStatus({ ok: true }))).toEqual({ searchV2: false, syncV1: false, readState: false, historyAround: false });
    expect(b6Caps(null)).toEqual({ searchV2: false, syncV1: false, readState: false, historyAround: false });
    const s = parseEngineStatus({ ok: true, capabilities: { search_v2: true, sync_v1: "yes", read_state: 1, other: true, debug: { path: "/data" } } });
    expect(s.capabilities).toEqual({ search_v2: true });
    expect(b6Caps(s)).toEqual({ searchV2: true, syncV1: false, readState: false, historyAround: false });
    expect(JSON.stringify(s)).not.toContain("/data");
    expect(parseEngineStatus({ ok: true, capabilities: { search_v2: false } }).capabilities).toBeUndefined();
    expect(parseEngineStatus({ ok: true, capabilities: "all" }).capabilities).toBeUndefined();
  });
  it("the BFF's engine-status answer carries them through (validated), and the wire shape round-trips", async () => {
    answer = () => ok(200, { ok: true, features: [], capabilities: { search_v2: true, sync_v1: true, read_state: true, history_around: true, junk: true } });
    const j = await (await call("GET", "engine-status")).json();
    expect(j.capabilities).toEqual({ search_v2: true, sync_v1: true, read_state: true, history_around: true });
    expect(b6Caps(parseEngineStatus(j))).toEqual({ searchV2: true, syncV1: true, readState: true, historyAround: true });
    expect(engineStatusWire(parseEngineStatus({ ok: true }))).not.toHaveProperty("capabilities");
    answer = () => ok(200, { ok: true });
    expect(await (await call("GET", "engine-status")).json()).not.toHaveProperty("capabilities");
  });
});

describe("the conversation list carries `unread` only when the API sends it (read_state)", () => {
  it("passes the boolean through with last_read_at / last_activity_at; an older API's rows are exactly as before", async () => {
    answer = () => ok(200, { threads: [{ tid: T1, title: "أ", last_activity_at: NOW, last_read_at: NOW - 5, unread: true, version: 1 }, { tid: "legacy", title: "ب", last_activity_at: NOW, unread: false, version: 1 }], next_cursor: null });
    const j = await (await call("GET", "threads?tab=active")).json();
    expect(j.threads.map((t: Record<string, unknown>) => [t.tid, t.unread, t.lastReadAt, t.lastActivityAt])).toEqual([[T1, true, NOW - 5, NOW], ["legacy", false, null, NOW]]);
    answer = () => ok(200, { threads: [{ tid: T1, title: "أ", last_activity_at: NOW, unread: "yes", version: 1 }], next_cursor: null });
    expect(Object.keys((await (await call("GET", "threads?tab=active")).json()).threads[0])).not.toContain("unread");
  });
});

// ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("review fixes (web): bodies, abort, Retry-After, Deprecation, viewer", () => {
  const raw = (path: string, body: string, headers: Record<string, string> = { "content-type": "application/json" }) =>
    handleBashtChat(new Request(`https://${HOST}/api/basht/${path}`, { method: "POST", headers: { ...session, ...headers }, body }), path.split("/"), deps());
  it("events: bad JSON, a non-JSON content type or a body that is not an object is 400 — no API call and no budget used", async () => {
    for (const [b, h] of [["{nope", undefined], ["[1]", undefined], ["5", undefined], ['{"after":1}', { "content-type": "text/plain" }], ["", undefined]] as const) {
      expect((await raw("events", b, h as Record<string, string> | undefined)).status, b).toBe(400);
    }
    expect(calls).toHaveLength(0);
    answer = () => ok(200, feed());
    for (let i = 0; i < POLLS_PER_MIN; i++) expect((await call("POST", "events", { after: i })).status).toBe(200); // the refused ones used none of the budget
  });
  it("a search passes the browser's abort to the API call (a search the owner abandoned stops upstream); a send never does", async () => {
    const ctl = new AbortController();
    let seen: AbortSignal | undefined;
    answer = (c) => { seen = c.signal; return new Promise((res) => c.signal?.addEventListener("abort", () => res({ kind: "unreachable" }))); };
    const pending = call("POST", "threads/search", { q: "تقرير" }, undefined, ctl.signal);
    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(seen).toBeDefined();
    expect(seen!.aborted).toBe(false);
    ctl.abort();
    await pending;
    expect(seen!.aborted).toBe(true);
    calls = [];
    answer = (c) => { seen = c.signal; return ok(200, { send: { client_msg_id: "d65fc949-4113-4cbe-a1a1-29f47545d14c", tid: T1, state: "accepted", run_id: "d65fc949-4113-4cbe-a1a1-29f47545d14c" } }); };
    seen = undefined;
    await call("POST", `threads/${T1}/send`, { message: "x", clientMsgId: "d65fc949-4113-4cbe-a1a1-29f47545d14c" }, undefined, new AbortController().signal);
    expect(seen).toBeUndefined();
  });
  it("a rate-limited search says when to try again (Retry-After), and the GET shim of threads/search carries Deprecation too", async () => {
    answer = () => ok(429, { detail: { code: "rate_limited" } });
    const r = await call("POST", "threads/search", { q: "تقرير" });
    expect(r.status).toBe(429);
    expect(r.headers.get("retry-after")).toBe("15");
    expect(r.headers.get("deprecation")).toBeNull();
    answer = () => ok(200, { results: [] });
    expect((await call("POST", "threads/search", { q: "تقرير" })).headers.get("deprecation")).toBeNull();
    expect((await call("GET", "threads/search?q=تقرير")).headers.get("deprecation")).toBe("true");
  });
  describe("GET viewer?source= — the server names the key, behind search_v2", () => {
    const sessions = [{ key: "agent:main:app:owner", channel: "app", writable: true }, { key: "agent:main:main", channel: "main", writable: false },
      { key: "agent:main:whatsapp:direct:+9665", channel: "whatsapp", writable: false }, { key: "agent:main:whatsapp:group:1@g.us", channel: "whatsapp", writable: false }];
    const serve = (caps: Record<string, unknown> | null, list: unknown = sessions) => { answer = (c) => (c.path.endsWith("/engine-status") ? ok(200, { ok: true, ...(caps ? { capabilities: caps } : {}) }) : ok(200, { sessions: list })); };
    it("main and WhatsApp resolve to the owner's own keys; the client never sends one", async () => {
      serve({ search_v2: true });
      expect(await (await call("GET", "viewer?source=main")).json()).toEqual({ source: "main", key: "agent:main:main" });
      expect(await (await call("GET", "viewer?source=whatsapp_owner")).json()).toEqual({ source: "whatsapp_owner", key: "agent:main:whatsapp:direct:+9665" });
      expect(calls.every((c) => c.account === ACCOUNT)).toBe(true);
    });
    it("without the search_v2 capability the route does not exist (404) and the session list is never read", async () => {
      serve(null);
      expect((await call("GET", "viewer?source=main")).status).toBe(404);
      serve({ sync_v1: true });
      expect((await call("GET", "viewer?source=main")).status).toBe(404);
      expect(calls.some((c) => c.path.endsWith("/sessions"))).toBe(false);
    });
    it.each([["viewer"], ["viewer?source=app"], ["viewer?source=agent:main:main"], ["viewer?source=whatsapp_group"], ["viewer?key=agent:main:main"]])("%s → 400 before any call", async (p) => {
      serve({ search_v2: true });
      expect((await call("GET", p)).status).toBe(400);
      expect(calls).toHaveLength(0);
    });
    it("not in the list / two direct chats / an unreadable list: 404 / 404 / 503 — never a guess", async () => {
      serve({ search_v2: true }, [{ key: "agent:main:app:owner", channel: "app", writable: true }]);
      expect((await call("GET", "viewer?source=main")).status).toBe(404);
      serve({ search_v2: true }, [{ key: "agent:main:whatsapp:direct:a", channel: "whatsapp", writable: false }, { key: "agent:main:whatsapp:direct:b", channel: "whatsapp", writable: false }]);
      expect((await call("GET", "viewer?source=whatsapp_owner")).status).toBe(404);
      answer = (c) => (c.path.endsWith("/engine-status") ? ok(200, { ok: true, capabilities: { search_v2: true } }) : { kind: "unreachable" });
      expect((await call("GET", "viewer?source=main")).status).toBe(503);
    });
    it("signed out / cross-origin never reach the API; only GET", async () => {
      serve({ search_v2: true });
      expect((await call("GET", "viewer?source=main", undefined, same)).status).toBe(401);
      expect((await call("POST", "viewer?source=main", {})).status).toBe(404);
      expect(calls).toHaveLength(0);
    });
  });
});
