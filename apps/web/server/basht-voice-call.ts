import "server-only";
/**
 * /api/basht/voice-call/{start,tool,end} — B8-3: the native realtime voice call. Called by handleBashtChat AFTER its owner gate, same-origin
 * check and rate limits (server/basht-chat.ts), so this file only validates inputs, maps routes to fixed API paths and passes a fixed
 * list of refusals.
 *
 *   browser ──owner session──▶ here ──HMAC──▶ API /internal/v1/basht/voice-call/* ──signed──▶ engine call bridge        (no audio passes here)
 *
 * The ephemeral client secret exists in the `start` answer and nowhere else: this module returns it to the browser once, with `no-store`,
 * and never logs, keeps or re-reads it. Free text from upstream never reaches the browser: only fixed codes and an allowlisted reason.
 * Off (the API's flag BASHT_VOICE_CALL unset) the API answers 404 and this door answers a plain `voice_call_unavailable`.
 */
import type { callBackend as realCallBackend } from "./backend";
import type { Env } from "./assistant-chat-gate";

type Deps = { env: Env; callBackend: typeof realCallBackend };
const HEADERS = { "Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8", "X-Content-Type-Options": "nosniff" } as const;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: HEADERS });

/** Must equal services/api/app/basht_voice_call.py VOICE_CALL_REASONS (a test compares). */
export const VOICE_CALL_REASONS = ["disabled", "unconfigured", "provider_error", "timeout", "link_down", "busy", "per_minute", "daily_limit", "budget",
  "session_unknown", "session_expired", "tool_failed", "engine_error", "bad_request", "guards_missing", "guard_failed", "token_missing"] as const;
/** Refusals the browser may see as they are (never upstream text). Value: the HTTP status the browser gets. */
export const VOICE_CALL_CODES: Record<string, number> = { voice_call_unavailable: 400, busy: 409, session_ended: 409, limit_reached: 409, rate_limited: 429, bad_request: 400, too_large: 413 };
export const TOOL_NAME = "openclaw_agent_consult";
// the engine's own shapes: a call (session) id, and a provider tool-call id (which may contain "." and ":")
const ID = /^[A-Za-z0-9_-]{1,128}$/;
const CALL_ID = /^[A-Za-z0-9_.:-]{1,128}$/;
const END_SLACK_MS = 30_000;
const SECRET = /^[\x21-\x7e]{16,4096}$/;
/** https on the provider's own host only (the secret is sent there by the browser): the same rule as the API and the page. */
const offerUrlOf = (v: unknown): string | null => {
  if (typeof v !== "string" || v.length > 300 || !/^[\x21-\x7e]+$/.test(v)) return null;
  try {
    const u = new URL(v);
    return u.protocol === "https:" && u.hostname === "api.openai.com" && !u.username && !u.password && !u.port && !u.hash ? v : null;
  } catch { return null; }
};
const MODEL = /^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,63}$/;
const VOICE = /^[a-z][a-z0-9_-]{0,31}$/;
const MAX_ARGS_BYTES = 16 * 1024;
const MAX_RESULT_CHARS = 12_000;
const MAX_DURATION_SEC = 3600;
/** The API waits 45 s for the engine (10 s link + 30 s provider create); this must outlast it. (Railway runs the web as a long-lived Node server: no per-function duration cap, only the proxy's request limit.) */
export const START_TIMEOUT_MS = 50_000;

const reasonOf = (v: unknown) => ((VOICE_CALL_REASONS as readonly unknown[]).includes(v) ? (v as (typeof VOICE_CALL_REASONS)[number]) : undefined);
/** `{ error, reason? }` with the status of the code; unknown codes are 503 unavailable. */
export const callErr = (code: unknown, reason?: unknown, fallbackStatus = 503) => {
  const known = typeof code === "string" && Object.hasOwn(VOICE_CALL_CODES, code);
  const r = reasonOf(reason);
  return json({ error: known ? code : "unavailable", ...(r ? { reason: r } : {}) }, known ? VOICE_CALL_CODES[code as string] : fallbackStatus);
};

/** The browser's body, bounded while reading (the caller's `readJson` already caps at 64 KiB). */
type ReadJson = (req: Request) => Promise<Record<string, unknown> | undefined>;

/** The API start answer -> the one fixed shape. null = not a valid answer (nothing half-passed). */
export function startView(j: unknown): Record<string, unknown> | null {
  const o = (j && typeof j === "object" && !Array.isArray(j) ? j : null) as Record<string, unknown> | null;
  if (!o) return null;
  const { sessionId, clientSecret, model, voice, maxDurationSec, expiresAt, offerHeaders, endsAt } = o;
  const offerUrl = offerUrlOf(o.offerUrl);
  if (!offerUrl) return null;
  if (typeof sessionId !== "string" || !ID.test(sessionId) || typeof clientSecret !== "string" || !SECRET.test(clientSecret)) return null;
  if (typeof model !== "string" || !MODEL.test(model) || typeof voice !== "string" || !VOICE.test(voice)) return null;
  if (typeof maxDurationSec !== "number" || !Number.isSafeInteger(maxDurationSec) || maxDurationSec < 10 || maxDurationSec > MAX_DURATION_SEC) return null;
  const exp = typeof expiresAt === "number" && Number.isFinite(expiresAt) && expiresAt > 0 && expiresAt < 1e14 ? expiresAt
    : typeof expiresAt === "string" && expiresAt.length <= 40 && /^[0-9TZ:+.\- ]+$/.test(expiresAt) ? expiresAt : undefined;
  // the engine's hard end (epoch ms): only inside [now, now + maxDurationSec] (+ slack for clock skew), else dropped (the page then counts from the answer)
  const nowMs = Date.now();
  const ends = typeof endsAt === "number" && Number.isFinite(endsAt) && endsAt >= nowMs - END_SLACK_MS && endsAt <= nowMs + maxDurationSec * 1000 + END_SLACK_MS ? Math.round(endsAt) : undefined;
  const oh = offerHeaders && typeof offerHeaders === "object" && !Array.isArray(offerHeaders) ? Object.entries(offerHeaders as Record<string, unknown>)
    .filter(([k, v]) => k.toLowerCase() === "openai-beta" && typeof v === "string" && /^[\x20-\x7e]{1,200}$/.test(v)) : [];
  return { sessionId, clientSecret, offerUrl, ...(oh.length ? { offerHeaders: Object.fromEntries(oh) } : {}), model, voice, maxDurationSec, ...(exp !== undefined ? { expiresAt: exp } : {}), ...(ends !== undefined ? { endsAt: ends } : {}) };
}

/** Returns a Response for a voice-call route, or null when `route` is not one. */
export async function handleBashtVoiceCall(req: Request, route: string, ctx: { deps: Deps; account: string | null; readJson: ReadJson }): Promise<Response | null> {
  if (!route.startsWith("voice-call/")) return null;
  const sub = route.slice("voice-call/".length);
  if (req.method !== "POST" || !["start", "tool", "end"].includes(sub)) return json({ error: "not_found" }, 404);
  const { deps, account } = ctx;

  type Relayed = { fail: Response; ok?: undefined } | { ok: unknown; fail?: undefined };
  const relay = async (path: string, body: unknown, timeoutMs: number): Promise<Relayed> => {
    const r = await deps.callBackend({ path, method: "POST", body, env: deps.env, timeoutMs, maxBytes: 64 * 1024, read502: true, ...(account ? { account } : {}) });
    if (r.kind === "unavailable" && r.status === 429) return { fail: callErr("rate_limited", "per_minute") };
    if (r.kind !== "ok") return { fail: callErr("unavailable") };
    if (r.status === 200) return { ok: (r.json ?? {}) as unknown };
    const d = (r.json as { detail?: { code?: unknown; reason?: unknown } } | null)?.detail;
    // the API's flag is off (404): the same honest answer as "the engine has no call"
    if (r.status === 404 && d?.code === "voice_call_unavailable") return { fail: callErr("voice_call_unavailable", "disabled") };
    return { fail: callErr(d?.code, d?.reason, r.status === 502 ? 502 : 503) };
  };

  const data = await ctx.readJson(req);
  if (sub === "start") {
    // nothing from the browser is forwarded: the engine fixes the model, the voice, the language and the limits
    const r = await relay("/internal/v1/basht/voice-call/start", {}, START_TIMEOUT_MS);
    if (r.fail) return r.fail;
    const view = startView(r.ok);
    return view ? json(view) : callErr("unavailable", undefined, 502);
  }
  if (!data) return callErr("bad_request");
  if (sub === "tool") {
    const { sessionId, callId, name, args } = data;
    if (typeof sessionId !== "string" || !ID.test(sessionId) || typeof callId !== "string" || !CALL_ID.test(callId) || name !== TOOL_NAME) return callErr("bad_request");
    if (!args || typeof args !== "object" || Array.isArray(args)) return callErr("bad_request");
    if (Buffer.byteLength(JSON.stringify(args), "utf8") > MAX_ARGS_BYTES) return callErr("too_large");
    const r = await relay("/internal/v1/basht/voice-call/tool", { sessionId, callId, name, args }, 105_000);
    if (r.fail) return r.fail;
    const result = (r.ok as { result?: unknown } | null)?.result;
    return typeof result === "string" ? json({ result: result.slice(0, MAX_RESULT_CHARS) }) : callErr("unavailable", undefined, 502);
  }
  // end
  const sessionId = data?.sessionId;
  if (typeof sessionId !== "string" || !ID.test(sessionId)) return callErr("bad_request");
  const r = await relay("/internal/v1/basht/voice-call/end", { sessionId }, 15_000);
  return r.fail ?? json({ ok: true });
}
