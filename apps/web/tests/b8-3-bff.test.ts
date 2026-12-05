import { beforeEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { BASHT_COOKIE, handleBashtChat, readBashtGate, resetBashtLimits, type Deps } from "@/server/basht-chat";
import { issueCookieValue } from "@/server/assistant-chat-gate";
import { TOOL_NAME, VOICE_CALL_CODES, VOICE_CALL_REASONS, startView } from "@/server/basht-voice-call";

// B8-3 BFF: /api/basht/voice-call/{start,tool,end}. The API is mocked at the one seam (callBackend).
const CODE = "basht-owner-code-0123456789-abcdefghijkl";
const HOST = "app.example.test";
const env = { BASHT_CHAT_ACCESS_CODE: CODE, BACKEND_URL: "https://api.internal.example", SERVICE_AUTH_SECRET: "s".repeat(48), NODE_ENV: "production" };
const gate = readBashtGate(env)!;
const NOW = 1_800_000_000_000;
const same = { origin: `https://${HOST}`, host: HOST, "sec-fetch-site": "same-origin" };
const authed = { headers: { ...same, cookie: `${BASHT_COOKIE}=${issueCookieValue(gate, NOW)}` } };
const ok = (status: number, body: unknown) => ({ kind: "ok" as const, status, json: body });
const SECRET = "ek_SECRET_0123456789abcdefghijklmnop";
const SID = "call_0123456789abcdef";
const OFFER = "https://api.openai.com/v1/realtime/calls";
const START = { sessionId: SID, clientSecret: SECRET, offerUrl: OFFER, expiresAt: 1_780_000_000, model: "gpt-realtime-2.1", voice: "cedar", maxDurationSec: 600 };
const TOOL = { sessionId: SID, callId: "call_abc-1", name: TOOL_NAME, args: { question: "كم فاتورة اليوم؟" } };

const req = (method: string, path: string, init: { headers?: Record<string, string>; body?: unknown } = {}) =>
  new Request(`https://${HOST}/api/basht/${path}`, { method, headers: { ...(init.body !== undefined ? { "content-type": "application/json" } : {}), ...init.headers }, body: init.body === undefined ? undefined : JSON.stringify(init.body) });
let backend: ReturnType<typeof vi.fn>;
const deps = (): Deps => ({ env, callBackend: backend as unknown as Deps["callBackend"], now: () => NOW });
const post = (route: string, body: unknown = {}, init: { headers: Record<string, string> } = authed) => handleBashtChat(req("POST", `voice-call/${route}`, { ...init, body }), ["voice-call", route], deps());
beforeEach(() => { backend = vi.fn(); resetBashtLimits(); });

describe("B8-3 BFF: the door", () => {
  it("needs the owner session and a same-origin POST; nothing reaches the API otherwise", async () => {
    expect((await post("start", {}, { headers: same })).status).toBe(401);
    const cross = { headers: { ...authed.headers, origin: "https://evil.example", "sec-fetch-site": "cross-site" } };
    expect((await post("start", {}, cross)).status).toBe(403);
    expect((await handleBashtChat(req("GET", "voice-call/start", authed), ["voice-call", "start"], deps())).status).toBe(404);
    expect((await handleBashtChat(req("POST", "voice-call/other", { ...authed, body: {} }), ["voice-call", "other"], deps())).status).toBe(404);
    expect(backend).not.toHaveBeenCalled();
  });

  it("start: relays to the fixed API path and returns exactly the fixed shape, once, no-store", async () => {
    backend.mockResolvedValueOnce(ok(200, { ...START, providerKey: "sk-LEAK", internal: "10.0.0.5" }));
    const r = await post("start", { language: "ar", model: "evil", voice: "evil" });
    expect(r.status).toBe(200);
    expect(r.headers.get("cache-control")).toBe("no-store");
    expect(await r.json()).toEqual(START);
    const c = backend.mock.calls[0][0];
    expect(c.path).toBe("/internal/v1/basht/voice-call/start");
    expect(c.method).toBe("POST");
    expect(c.body).toEqual({}); // the browser chooses nothing: not the model, the voice, the language or any limit (the engine refuses any field)
  });

  it("start: a malformed API answer is refused whole and never echoed", async () => {
    for (const bad of [{ ...START, clientSecret: "has space 0123456789" }, { ...START, clientSecret: "short" }, { ...START, sessionId: "../x" }, { ...START, maxDurationSec: 99999 },
      { ...START, model: "a b" }, { ...START, voice: "" }, null, [], "x", {},
      ...["http://api.openai.com/x", "https://evil.example/x", "https://api.openai.com.evil.example/x", "https://u:p@api.openai.com/x", "https://api.openai.com:8443/x", "javascript:alert(1)", 7, ""]
        .map((offerUrl) => ({ ...START, offerUrl })), { sessionId: SID, clientSecret: SECRET, model: "gpt-realtime-2.1", voice: "cedar", maxDurationSec: 600 }]) {
      resetBashtLimits(); backend.mockResolvedValueOnce(ok(200, bad));
      const r = await post("start", {});
      expect(r.status).toBe(502);
      expect(await r.text()).not.toContain("ek_");
    }
    expect(startView(START)).toEqual(START);
    // the one provider header the engine may ask for passes; anything else it lists does not
    expect(startView({ ...START, offerHeaders: { "OpenAI-Beta": "realtime=v1", Authorization: "Bearer sk-x", "OpenAI-Organization": "org" } })).toEqual({ ...START, offerHeaders: { "OpenAI-Beta": "realtime=v1" } });
    expect(startView({ ...START, offerHeaders: { "openai-beta": "a\nb" } })).toEqual(START);
  });

  it("start: honest refusals map to fixed codes with an allowlisted reason", async () => {
    const cases: [ReturnType<typeof ok> | { kind: string; status?: number }, number, Record<string, unknown>][] = [
      [ok(404, { detail: { code: "voice_call_unavailable" } }), 400, { error: "voice_call_unavailable", reason: "disabled" }], // the API's flag is off
      [ok(400, { detail: { code: "voice_call_unavailable", reason: "provider_error" } }), 400, { error: "voice_call_unavailable", reason: "provider_error" }],
      [ok(409, { detail: { code: "busy", reason: "busy" } }), 409, { error: "busy", reason: "busy" }],
      [ok(409, { detail: { code: "limit_reached", reason: "budget" } }), 409, { error: "limit_reached", reason: "budget" }],
      [ok(429, { detail: { code: "rate_limited", reason: "per_minute" } }), 429, { error: "rate_limited", reason: "per_minute" }],
      [{ kind: "unavailable", status: 429 }, 429, { error: "rate_limited", reason: "per_minute" }],
      [ok(502, { detail: { code: "basht_unavailable", reason: "link_down" } }), 502, { error: "unavailable", reason: "link_down" }],
      [ok(400, { detail: { code: "voice_call_unavailable", reason: "<script>" } }), 400, { error: "voice_call_unavailable" }],
      [ok(500, { detail: { code: "weird", message: "provider key sk-x" } }), 503, { error: "unavailable" }],
      [{ kind: "unreachable" }, 503, { error: "unavailable" }], [{ kind: "unconfigured" }, 503, { error: "unavailable" }], [{ kind: "rejected", status: 401 }, 503, { error: "unavailable" }],
    ];
    for (const [answer, status, body] of cases) {
      resetBashtLimits(); backend.mockResolvedValueOnce(answer);
      const r = await post("start", {});
      expect([r.status, await r.json()], JSON.stringify(answer)).toEqual([status, body]);
    }
  });

  it("tool: only the consult tool with a bounded object of args is relayed, the result is a bounded text", async () => {
    backend.mockResolvedValueOnce(ok(200, { result: "٣ فواتير", extra: "x" }));
    const r = await post("tool", TOOL);
    expect(await r.json()).toEqual({ result: "٣ فواتير" });
    expect(backend.mock.calls[0][0].path).toBe("/internal/v1/basht/voice-call/tool");
    expect(backend.mock.calls[0][0].body).toEqual(TOOL);
    for (const bad of [{ name: "exec" }, { name: "" }, { sessionId: "../x" }, { callId: "a b" }, { args: "x" }, { args: [1] }, { args: null }, { sessionId: undefined }]) {
      resetBashtLimits();
      expect((await post("tool", { ...TOOL, ...bad })).status, JSON.stringify(bad)).toBe(400);
    }
    expect((await post("tool", { ...TOOL, args: { q: "ا".repeat(20_000) } })).status).toBe(413);
    expect(backend).toHaveBeenCalledTimes(1);
    resetBashtLimits(); backend.mockResolvedValueOnce(ok(200, { result: "x".repeat(20_000) }));
    expect((await (await post("tool", TOOL)).json()).result).toHaveLength(12_000);
    resetBashtLimits(); backend.mockResolvedValueOnce(ok(200, { result: { a: 1 } }));
    expect((await post("tool", TOOL)).status).toBe(502);
  });

  it("tool/end: a gone session is the fixed session_ended answer; end is {ok:true}", async () => {
    backend.mockResolvedValueOnce(ok(409, { detail: { code: "session_ended", reason: "session_expired" } }));
    const r = await post("tool", TOOL);
    expect([r.status, await r.json()]).toEqual([409, { error: "session_ended", reason: "session_expired" }]);
    backend.mockResolvedValueOnce(ok(200, { ok: true, extra: 1 }));
    expect(await (await post("end", { sessionId: SID })).json()).toEqual({ ok: true });
    expect(backend.mock.calls[1][0]).toMatchObject({ path: "/internal/v1/basht/voice-call/end", body: { sessionId: SID } });
    expect((await post("end", { sessionId: "bad id" })).status).toBe(400);
    expect((await post("end", {})).status).toBe(400);
  });

  it("the call has its own budget and never uses the send/read budgets", async () => {
    backend.mockResolvedValue(ok(200, { ok: true }));
    for (let i = 0; i < 40; i++) expect((await post("tool", TOOL)).status).not.toBe(429);
    expect((await post("tool", TOOL)).status).toBe(429);
    // sends are still possible: their own budget was not touched
    backend.mockResolvedValueOnce(ok(200, { run_id: "d65fc949-4113-4cbe-a1a1-29f47545d14c" }));
    expect((await handleBashtChat(req("POST", "send", { ...authed, body: { message: "x" } }), ["send"], deps())).status).toBe(200);
  });

  it("the secret never appears in a refusal, and the BFF source never logs", () => {
    const src = readFileSync(join(__dirname, "../server/basht-voice-call.ts"), "utf8");
    expect(src).not.toMatch(/console\.|logger|JSON\.stringify\(r\.ok\)/);
    for (const code of Object.keys(VOICE_CALL_CODES)) expect(code).not.toMatch(/secret/i);
  });

  it("the reason list equals the API's (one contract)", () => {
    const py = readFileSync(join(__dirname, "../../../services/api/app/basht_voice_call.py"), "utf8");
    const m = /VOICE_CALL_REASONS = \(([^)]*)\)/.exec(py.replace(/\n/g, " "))!;
    const api = [...m[1].matchAll(/"([a-z_]+)"/g)].map((x) => x[1]);
    expect(api).toEqual([...VOICE_CALL_REASONS]);
  });
});

describe("B8-3 BFF: flag off = nothing else changed", () => {
  it("engine-status stays as the API sends it: no capability invented, `voice_call` only when the API says true", async () => {
    backend.mockResolvedValueOnce(ok(200, { ok: true, features: ["voice.speak.v2"], voice: { speak: "ready" } }));
    const off = await (await handleBashtChat(req("GET", "engine-status", authed), ["engine-status"], deps())).json();
    expect(off.capabilities).toBeUndefined();
    backend.mockResolvedValueOnce(ok(200, { ok: true, capabilities: { voice_call: true, unknown_cap: true } }));
    const on = await (await handleBashtChat(req("GET", "engine-status", authed), ["engine-status"], deps())).json();
    expect(on.capabilities).toEqual({ voice_call: true });
    backend.mockResolvedValueOnce(ok(200, { ok: true, capabilities: { voice_call: "true" } }));
    expect((await (await handleBashtChat(req("GET", "engine-status", authed), ["engine-status"], deps())).json()).capabilities).toBeUndefined();
  });
  it("a flag-off API (404) is the honest voice_call_unavailable, never a crash", async () => {
    backend.mockResolvedValueOnce(ok(404, { detail: { code: "voice_call_unavailable" } }));
    const r = await post("start", {});
    expect([r.status, await r.json()]).toEqual([400, { error: "voice_call_unavailable", reason: "disabled" }]);
  });
});

describe("B8-3 BFF: review fixes", () => {
  it("start waits longer than the API does for the engine, and the route may live that long", async () => {
    backend.mockResolvedValueOnce(ok(200, START));
    await post("start", {});
    expect(backend.mock.calls[0][0].timeoutMs).toBeGreaterThanOrEqual(50_000);
    expect(readFileSync(join(__dirname, "..", "app/api/basht/[...path]/route.ts"), "utf8")).toMatch(/export const maxDuration = (1[0-9]{2}|[2-9][0-9]{2});/);
    expect(backend.mock.calls[0][0].timeoutMs).toBeLessThan(120_000);
  });
  it("ids follow the engine: a call id up to 128 chars, a provider tool-call id with '.' and ':'", async () => {
    backend.mockResolvedValue(ok(200, { result: "x" }));
    expect((await post("tool", { ...TOOL, sessionId: "s".repeat(128), callId: "call_a.b:c-" + "x".repeat(100) })).status).toBe(200);
    for (const bad of [{ sessionId: "s".repeat(129) }, { sessionId: "a.b" }, { callId: "c".repeat(129) }, { callId: "a b" }]) expect((await post("tool", { ...TOOL, ...bad })).status, JSON.stringify(bad)).toBe(400);
    expect((await post("end", { sessionId: "s".repeat(128) })).status).toBe(200);
    expect((await post("end", { sessionId: "a.b" })).status).toBe(400);
  });
  it("start forwards the engine's endsAt only inside the call window", () => {
    const now = Date.now();
    expect(startView({ ...START, endsAt: now + 590_000 })).toMatchObject({ endsAt: now + 590_000 });
    for (const endsAt of [now - 120_000, now + 600_000 + 120_000, "soon", null, Number.NaN, 0]) expect(startView({ ...START, endsAt }), String(endsAt)).not.toHaveProperty("endsAt");
  });
  it("end has its own budget: tool traffic can never rate-limit an end", async () => {
    backend.mockResolvedValue(ok(200, { result: "x" }));
    let limited = 0;
    for (let i = 0; i < 60; i++) if ((await post("tool", TOOL)).status === 429) limited++;
    expect(limited).toBeGreaterThan(0); // the shared budget is spent
    backend.mockResolvedValue(ok(200, { ok: true }));
    const r = await post("end", { sessionId: SID });
    expect(r.status).toBe(200); expect(await r.json()).toEqual({ ok: true });
  });
});
