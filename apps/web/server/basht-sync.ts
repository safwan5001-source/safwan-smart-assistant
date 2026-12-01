import "server-only";
/**
 * POST /api/basht/events — B6-2 live sync: the browser's long poll for "something changed", behind the SAME owner door as the rest of
 * /api/basht (owner session, same-origin check, the door's limiter; server/basht-chat.ts calls this only after those passed).
 *
 *   browser ──{after, wait ≤ 20}──▶ this handler ──HMAC + account──▶ API /internal/v1/basht/events ──▶ engine feed (long poll)
 *
 * Rules (contract §3):
 *  - ONE long poll at a time per DEVICE (the session cookie): a second concurrent one is refused at once, 429 `busy` (it costs no
 *    budget, and a refused poll never touches the API).
 *  - at most 6 polls a minute per device (429 `rate_limited`). A client that long-polls (wait 20) uses 3.
 *  - nothing is held while waiting except the one upstream request: this tier opens no database connection at all, and the answer
 *    of the API is read only after it ended (a bounded read, never buffered beyond the ceiling).
 *  - the browser going away (tab closed, navigation, `AbortController`) aborts the upstream request at once and frees the device.
 *  - the answer is rebuilt from fixed, validated fields: ids, a type from a short list, a time, and the conversation id ("legacy",
 *    32-hex, or "unknown"/null). No approval text, no automation name, no engine text, no run content ever leaves here.
 */
import { createHash } from "node:crypto";
import { createLimiter } from "./notify/api";
import { readCookie } from "./assistant-chat-gate";
import { readSessionCookie } from "./owner-session";
import type { Deps } from "./basht-chat";

const HEADERS = { "Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8", "X-Content-Type-Options": "nosniff" } as const;
const json = (body: unknown, status = 200, extra: Record<string, string> = {}) => new Response(JSON.stringify(body), { status, headers: { ...HEADERS, ...extra } });
const err = (code: string, status: number, extra: Record<string, string> = {}) => json({ error: code }, status, extra);

/** Longest wait the browser may ask for; the API takes up to 25. */
export const MAX_WAIT_S = 20;
export const POLLS_PER_MIN = 6;
/** Margin over `wait` for the upstream round trip (the API's own call to the engine, serialization). */
const MARGIN_MS = 10_000;
const MAX_AFTER = 10 ** 16;
/** What a sync event may be: chat completions (the conversation changed), conversation events, and the engine coming back up. */
const SYNC_TYPE = /^(?:chat\.(?:final|error|delta|message)|thread\.[a-z_]{1,24}|gateway\.(?:up|down))$/;
const THREAD = /^(?:legacy|unknown|[0-9a-f]{32})$/;
const EPOCH = /^[0-9a-f]{6,32}$/;

const obj = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});
const int = (v: unknown): number | null => (typeof v === "number" && Number.isSafeInteger(v) && v >= 0 && v < MAX_AFTER ? v : null);

const newState = () => ({ active: new Set<string>(), polls: createLimiter(POLLS_PER_MIN, 60_000) });
let state = newState();
/** Tests: forget every device lock and budget. */
export const resetSyncState = () => { state = newState(); };
/** Tests: how many long polls are in flight (a leaked lock would show here). */
export const activePolls = () => state.active.size;

/** One device = one session cookie. Only a keyed hash is kept (never the cookie), and only in memory. */
export function deviceKey(req: Request, env: Deps["env"]): string {
  const secret = readSessionCookie(req, env) ?? readCookie(req, "safwan_basht");
  return secret ? createHash("sha256").update("sync-device\0" + secret).digest("hex").slice(0, 24) : "owner";
}

/** The feed as the browser may read it: fixed fields only. */
export function feedView(j: Record<string, unknown>) {
  const events: { id: number; type: string; at: number | null; thread: string | null }[] = [];
  for (const raw of (Array.isArray(j.events) ? j.events : []).slice(0, 200)) {
    const e = obj(raw);
    const id = int(e.id);
    if (id === null || typeof e.type !== "string" || !SYNC_TYPE.test(e.type)) continue;
    events.push({ id, type: e.type, at: int(e.at), thread: typeof e.thread === "string" && THREAD.test(e.thread) ? e.thread : null });
  }
  return {
    available: j.available !== false,
    events,
    epoch: typeof j.epoch === "string" && EPOCH.test(j.epoch) ? j.epoch : null,
    latest: int(j.latest),
    nextAfter: int(j.next_after),
    more: j.more === true,
    truncated: j.truncated === true,
  };
}

export type SyncCtx = { deps: Deps; account: string | null; device: string; readJson: (req: Request) => Promise<Record<string, unknown> | undefined> };

/** Returns a Response for `events`, or null when `route` is not one. */
export async function handleBashtSync(req: Request, route: string, ctx: SyncCtx): Promise<Response | null> {
  if (route !== "events") return null;
  if (req.method !== "POST") return err("not_found", 404);
  // like the neighbours: a body that is not JSON (or not an object) is 400, before any budget is used or the API is asked
  const data = await ctx.readJson(req);
  if (!data) return err("bad_request", 400);
  const after = data.after === undefined || data.after === null ? 0 : int(data.after);
  const waitRaw = data.wait === undefined || data.wait === null ? 0 : data.wait;
  if (after === null || typeof waitRaw !== "number" || !Number.isInteger(waitRaw) || waitRaw < 0) return err("bad_request", 400);
  const wait = Math.min(waitRaw, MAX_WAIT_S);

  const { device } = ctx;
  // one long poll per device: refused at once, without touching the budget or the API
  if (state.active.has(device)) return err("busy", 429, { "Retry-After": "2" });
  if (!state.polls(device, ctx.deps.now())) return err("rate_limited", 429, { "Retry-After": "20" });
  state.active.add(device);
  try {
    const r = await ctx.deps.callBackend({ path: "/internal/v1/basht/events", method: "POST", body: { after, wait }, account: ctx.account, env: ctx.deps.env,
      timeoutMs: wait * 1000 + MARGIN_MS, maxBytes: 512 * 1024, signal: req.signal });
    if (req.signal.aborted) return err("aborted", 499); // nobody is listening any more
    if (r.kind === "ok" && r.status === 200) return json(feedView(obj(r.json)));
    if (r.kind === "ok" && r.status === 404) return err("not_found", 404); // an API without the feed (flag off / older)
    if (r.kind === "ok" && r.status === 429) return err("rate_limited", 429, { "Retry-After": "20" });
    if (r.kind === "unavailable" && r.status === 429) return err("rate_limited", 429, { "Retry-After": "20" });
    if (r.kind === "rejected" && r.status === 403) return err("owner_session_required", 403);
    return err("unavailable", 503);
  } finally { state.active.delete(device); }
}
