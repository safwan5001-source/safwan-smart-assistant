import "server-only";
/**
 * /api/basht/threads/* — BASHT batch 4 (P2-B4-3): independent conversations, behind the SAME owner door as the rest of /api/basht
 * (handleBashtChat: owner session, same-origin writes, the door's read/write limiters). Called only after those checks passed.
 *
 *   browser ──owner session──▶ this handler ──HMAC + the session's ACCOUNT──▶ API /internal/v1/basht/threads/<route> ──▶ engine
 *
 * - Every call carries `access.account` (the API answers 403 owner_session_required without one: the legacy BASHT cookie alone
 *   never reaches a conversation). The browser never names an engine session key: only a tid ("legacy" or 32 lowercase hex) and a
 *   client message id (a lowercase UUID), both REFUSED (400) when malformed, never repaired.
 * - Fixed paths + JSON bodies to the API (callBackend never takes a query string). Answers are rebuilt from allow-listed fields
 *   (camelCase for the browser); refusals are the API's fixed codes; upstream text never passes.
 * - The send route never retries and never classifies by itself beyond the API's answer: any answer it cannot read is
 *   `outcome_unknown` (502) — the message may have reached the engine, so the browser must show it as unknown, not as unsent.
 */
import { readConfig } from "./backend";
import { signedHeaders } from "./service-signature";
import { checkImages, MAX_MEDIA_BYTES, MAX_SEND_MEDIA_BODY, THREAD_MAX_IMAGE_BYTES } from "./basht-extras";
import type { Deps } from "./basht-chat";
import { FILE_DEFAULTS, isFileId, parseExtractWire, parseFileHit } from "@/lib/basht-files";

const API = "/internal/v1/basht/threads";
export const TID = /^(?:legacy|[0-9a-f]{32})$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CURSOR = /^[A-Za-z0-9_-]{1,200}$/;
const HISTORY_CURSOR = /^[A-Za-z0-9_-]{6,100}(?:\.[A-Za-z0-9_-]{6,100})?$/;
const MSG = /^[A-Za-z0-9_-]{6,100}$/;
const REF = /^[0-9a-f]{32}$/;
const TOKEN = /^[a-z][a-z0-9_]{0,39}$/;
const MODEL_REF = /^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$/;
const LEVEL = /^[a-z][a-z0-9_-]{0,39}$/;
const MAX_MESSAGE = 8000, MAX_TITLE = 80;
const SEND_MS = 70_000; // the API's whole send call is bounded at 50 s (SEND_DEADLINE)
const SETTINGS_MS = 45_000;

/** The API's refusal codes the browser may see, with the status it gets. Anything else: 502 unavailable. */
export const THREAD_CODES: Record<string, number> = {
  bad_request: 400, command_not_allowed: 400, owner_session_required: 403, forbidden: 403, not_found: 404, threads_unavailable: 404,
  thread_limit: 409, tid_taken: 409, version_conflict: 409, pin_limit: 409, legacy_not_hideable: 409, not_active: 409, thread_archived: 409,
  busy: 409, conflict: 409, resend_not_allowed: 409, not_abandonable: 409, unresolved_sends: 409, not_started: 409, use_legacy_reset: 409,
  link_down: 409, archived: 409, too_large: 413, rate_limited: 429, not_supported: 409,
  unknown_model: 400, model_unavailable: 400, model_not_selectable: 400, unsupported_level: 400, fast_mode_unsupported: 400, rejected: 400,
  model_control_unavailable: 400,
  // B7: documents on a send (docs/BASHT-B7-API.md §2): all refused before anything is reserved
  file_not_found: 404, file_unavailable: 409, message_too_long_with_files: 400,
  // the engine took the turn but did not echo its documents: they did not arrive (the API stages them again)
  files_not_delivered: 502,
};
/** Allow-listed `reason`s (bad_request reasons, resend refusals, send reasons). Anything else is dropped. */
const REASONS = new Set(["bad_tid", "bad_client_msg_id", "bad_message", "too_many_images", "unsupported_image", "bad_image", "image_too_large",
  "images_too_large", "bad_cursor", "around_and_before", "nothing_to_change", "version_required", "auto_titles_off", "refusal_final", "window", "session_changed",
  "reconcile_incomplete", "already_received", "other_thread", "precheck_failed", "state", "closed", "attempts", "successor_taken", "engine",
  "already_sent", "no_answer", "unexpected_answer", "ack_lost", "ack_timeout", "not_written", "precheck_refused", "unrecorded",
  // review b43: B1 «no record of this id in this conversation» (the only proof of "never sent"), m9 a refused title
  "no_send", "bad_title",
  // B4-sec I-1: a refused TCP connection to the engine (nothing written): a definite not_written
  "connect_refused",
  // B7: documents on a send (the API's closed list: an id that is not the account's, not staged, expired, or too many / too large together)
  "too_many_files", "duplicate_file", "bad_file_id", "files_too_large", "files_unavailable", "deleted", "sent", "expired", "failed", "other_send"]);
const SEND_STATES = new Set(["reserved", "accepted", "rejected", "unknown", "superseded", "done", "failed", "stopped", "interrupted", "abandoned"]);

const HEADERS = { "Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8", "X-Content-Type-Options": "nosniff" } as const;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: HEADERS });
const err = (code: string, status: number, extra: Record<string, unknown> = {}) => json({ error: code, ...extra }, status);

const num = (v: unknown): number | null => (typeof v === "number" && Number.isSafeInteger(v) && v >= 0 ? v : null);
const tok = (v: unknown): string | null => (typeof v === "string" && TOKEN.test(v) ? v : null);
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});
const tidOr = (v: unknown): string | null => (typeof v === "string" && TID.test(v) ? v : null);
const idOr = (v: unknown): string | null => (typeof v === "string" && UUID.test(v) ? v : null);
const text = (v: unknown, max: number): string => (typeof v === "string" ? v.slice(0, max) : "");
/** B4-sec M-3, m-2: a title must show something: at least one character that is not whitespace, a control or format character
 *  (\p{Cf}), a Default_Ignorable_Code_Point (joiners, bidi marks, variation selectors, Hangul fillers, tags…), a combining mark
 *  (Mn, Me) or the Braille blank U+2800 (the API's visible_char applies the same rule). It is stored as typed otherwise. */
const INVISIBLE = /[\s\p{Cc}\p{Cf}\p{Default_Ignorable_Code_Point}\p{Mn}\p{Me}\u115F\u1160\u3164\uFFA0\u2800]/gu;
const titleOk = (t: string) => !!t && t.length <= MAX_TITLE && t.replace(INVISIBLE, "") !== "";

export function threadView(v: unknown): Record<string, unknown> | null {
  const t = obj(v);
  const tid = tidOr(t.tid);
  if (!tid) return null;
  return { tid, legacy: tid === "legacy", title: text(t.title, 200), titleSource: t.title_source === "owner" || t.title_source === "auto" ? t.title_source : "default",
    pinned: t.pinned === true, pinnedAt: num(t.pinned_at), archived: t.archived === true, archivedAt: num(t.archived_at), hidden: t.hidden === true,
    hiddenAt: num(t.hidden_at), lastActivityAt: num(t.last_activity_at), lastReadAt: num(t.last_read_at), createdAt: num(t.created_at), version: num(t.version) ?? 1,
    // B6-4 (the API's read_state): present only when the API says it; an older API has no such field and the row is exactly as before
    ...(typeof t.unread === "boolean" ? { unread: t.unread } : {}) };
}
export function sendView(v: unknown): Record<string, unknown> | null {
  const s = obj(v);
  const k = idOr(s.client_msg_id), tid = tidOr(s.tid);
  if (!k || !tid || typeof s.state !== "string" || !SEND_STATES.has(s.state)) return null;
  const reason = typeof s.reason === "string" && REASONS.has(s.reason) ? s.reason : null;
  return { clientMsgId: k, tid, state: s.state, runId: idOr(s.run_id), refusal: tok(s.refusal), supersedes: idOr(s.supersedes), supersededBy: idOr(s.superseded_by),
    resendClosed: tok(s.resend_closed), resendUntil: num(s.resend_until), createdAt: num(s.created_at), busyThread: tidOr(s.busy_thread), reason,
    resendRefusal: tok(s.resend_refusal) };
}
/** An answer carrying one send: `recorded:false` (the API could not write the engine's answer) is passed on as is. */
const sendAnswer = (j: Record<string, unknown>) => {
  const s = sendView(j.send);
  if (!s) return err("outcome_unknown", 502);
  return json({ send: s, recorded: j.recorded !== false, existing: j.existing === true, ...("resent" in j ? { resent: j.resent === true } : {}),
    ...(j.reconcile && typeof j.reconcile === "object" ? { reconcile: { found: obj(j.reconcile).found === true, complete: obj(j.reconcile).complete === true } } : {}) });
};
/** Thread history rows: the legacy row shape plus `runId` (user AND reply rows: = the clientMsgId) and `resumed` on a continued reply. */
export function historyRows(v: unknown): unknown[] {
  return (Array.isArray(v) ? v : []).map((m) => {
    if (!m || typeof m !== "object") return m;
    const { runId, resumed, media, ...rest } = m as Record<string, unknown>;
    return { ...rest, ...(media !== undefined ? { media: Array.isArray(media) ? media.map(fileMedia) : media } : {}),
      ...(idOr(runId) ? { runId } : {}), ...(resumed === true && (m as { role?: unknown }).role === "assistant" ? { resumed: true } : {}) };
  });
}
/** B7: a document of the owner (or one BASHT made) in a history row: the API adds its library id (`file_id`) and what the extractor read
 *  (`extract`), re-validated here; every other media item passes as before (nothing is added to it). */
function fileMedia(v: unknown): unknown {
  const o = obj(v);
  if (o.kind !== "file" || (o.file_id === undefined && o.fileId === undefined && o.extract === undefined)) return v;
  const { file_id, fileId, extract, ...rest } = o;
  const id = isFileId(fileId) ? fileId : isFileId(file_id) ? file_id : null;
  const e = parseExtractWire(extract);
  return { ...rest, ...(id ? { fileId: id } : {}), ...(e ? { extract: e } : {}) };
}
/** B7: the documents of a send — at most 3 distinct library ids (the API checks ownership, state, expiry and the 18 MiB total). */
function filesOf(raw: unknown): string[] | "bad" | null {
  if (raw === undefined || (Array.isArray(raw) && raw.length === 0)) return null;
  if (!Array.isArray(raw) || raw.length > FILE_DEFAULTS.maxFiles || !raw.every(isFileId) || new Set(raw).size !== raw.length) return "bad";
  return raw as string[];
}
const steps = (v: unknown) => (Array.isArray(v) ? v : []).filter((s) => s && typeof s === "object" && typeof (s as { tool?: unknown }).tool === "string")
  .slice(0, 8).map((s) => ({ tool: String((s as { tool: string }).tool).slice(0, 64), done: (s as { done?: unknown }).done === true }));
export function runView(v: unknown): Record<string, unknown> {
  const j = obj(v);
  const status = ["running", "queued", "done", "error", "stopped", "unknown"].includes(String(j.status)) ? String(j.status) : "unknown";
  const res = obj(j.resumed);
  return { status: status === "queued" ? "running" : status, text: typeof j.text === "string" ? j.text : "", failed: status === "error",
    ...(tok(j.error_code) ? { errorCode: j.error_code } : {}), steps: steps(j.steps), state: typeof j.state === "string" && SEND_STATES.has(j.state) ? j.state : null,
    interrupted: j.interrupted === true, located: j.located !== false, textPending: j.text_pending === true,
    resumed: typeof res.run_id === "string" ? { runId: String(res.run_id).slice(0, 100), text: typeof res.text === "string" ? res.text : "" } : null };
}
const stateRow = (v: unknown) => {
  const s = obj(v);
  if (s.unknown === true) return { unknown: true };
  if (s.exists === false) return { exists: false };
  return { exists: true, archived: s.archived === true, archiveReason: tok(s.archive_reason), lastActivityAt: num(s.last_activity_at), hasActiveRun: s.has_active_run === true,
    ...(num(s.age_ms) !== null ? { ageMs: num(s.age_ms) } : {}) }; // PR #72: how old the API's cached read is (absent from an older API)
};
const settingsView = (v: unknown) => {
  const j = obj(v), m = obj(j.model), th = obj(j.thinking), f = obj(j.fast);
  return { tid: tidOr(j.tid), started: j.started === true, archived: j.archived === true,
    model: { id: typeof m.id === "string" && MODEL_REF.test(m.id) ? m.id : null, source: m.source === "override" || m.source === "fallback" ? m.source : "default" },
    thinking: { level: typeof th.level === "string" ? th.level.slice(0, 40) : null, default: typeof th.default === "string" ? th.default.slice(0, 40) : null,
      levels: (Array.isArray(th.levels) ? th.levels : []).filter((x): x is string => typeof x === "string" && LEVEL.test(x)).slice(0, 16) },
    fast: { enabled: typeof f.enabled === "boolean" ? f.enabled : null } };
};

/** B6: the sources a global search may ask for (the API/engine decide what each one means; never a key from the browser). */
const SOURCES = new Set(["app", "main", "whatsapp_owner"]);
/** Search hits in the fixed shape the browser reads. A hit that does not fit the contract is DROPPED (an `app` hit needs a tid, the
 *  others have none; a source outside the three is never shown), so nothing out of scope can reach the screen even from a newer API. */
export function searchHits(v: unknown): Record<string, unknown>[] {
  const out: Record<string, unknown>[] = [];
  for (const raw of Array.isArray(v) ? v : []) {
    const r = obj(raw);
    const source = typeof r.source === "string" && SOURCES.has(r.source) ? r.source : r.source === undefined ? "app" : null; // an API from before B6: app only
    if (!source || typeof r.message_id !== "string" || !MSG.test(r.message_id)) continue;
    if (source === "app" ? !tidOr(r.tid) : r.tid !== null && r.tid !== undefined) continue;
    out.push({ source, tid: source === "app" ? r.tid : null, messageId: r.message_id, role: r.role === "assistant" ? "assistant" : "user", at: num(r.at) ?? 0, snippet: text(r.snippet, 400) });
  }
  return out.slice(0, 25);
}
/** B7: the file hits of a search (by name), in the browser's shape; anything else in the list is not a file hit and is skipped. */
export function fileHits(v: unknown): Record<string, unknown>[] {
  return (Array.isArray(v) ? v : []).filter((r) => obj(r).type === "file").map(parseFileHit).filter((h): h is NonNullable<typeof h> => !!h).slice(0, 25);
}
/** The pre-B6 hit shape (tid, messageId, role, at, snippet): app hits only. */
const legacyHits = (v: unknown) => searchHits(v).filter((h) => h.source === "app").map(({ source: _s, ...h }) => h);

export type ThreadsCtx = {
  deps: Deps & { fetchImpl?: typeof fetch };
  account: string | null;
  readJson: (req: Request) => Promise<Record<string, unknown> | undefined>;
  readJsonCapped: (req: Request, max: number) => Promise<Record<string, unknown> | undefined>;
  /** The browser's own abort (B6): passed to the API call of a SEARCH only, so a search the owner abandoned stops costing engine calls.
   *  Never passed to a send or any write: an abort there must not cancel work that may already be under way. */
  signal?: AbortSignal;
};

/** Bytes of one thread message's media (an image/file), through the API, signed WITH the account; capped, never redirected. */
async function threadMedia(ctx: ThreadsCtx, body: { tid: string; msg: string; ref: string }): Promise<Response> {
  const cfg = readConfig(ctx.deps.env);
  if (!cfg) return err("unavailable", 503);
  const url = new URL(cfg.base.href.replace(/\/+$/, "") + `${API}/media`);
  const raw = JSON.stringify(body);
  const headers = { accept: "*/*", "content-type": "application/json", ...signedHeaders(cfg.secret, { method: "POST", target: url.pathname + url.search, body: raw, account: ctx.account, now: ctx.deps.now }) };
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 50_000);
  try {
    const res = await (ctx.deps.fetchImpl ?? fetch)(url, { method: "POST", headers, body: raw, redirect: "manual", cache: "no-store", signal: ctl.signal });
    if (res.status !== 200 || !res.body) {
      await res.body?.cancel().catch(() => {});
      const m: Record<number, [number, string]> = { 400: [400, "bad_request"], 403: [403, "owner_session_required"], 404: [404, "not_found"], 413: [413, "too_large"], 415: [415, "unsupported"], 422: [400, "bad_request"], 429: [429, "rate_limited"] };
      const e = m[res.status]; return e ? err(e[1], e[0]) : err("unavailable", 503);
    }
    const type = (res.headers.get("content-type") ?? "").split(";")[0].trim().toLowerCase();
    if (!/^(?:image\/(?:png|jpeg|gif|webp|heic|heif)|application\/pdf|text\/(?:plain|markdown|csv)|application\/json|audio\/(?:mpeg|mp4|ogg|wav)|video\/mp4|application\/vnd\.openxmlformats-officedocument\.(?:wordprocessingml\.document|spreadsheetml\.sheet|presentationml\.presentation))$/.test(type)) {
      await res.body.cancel().catch(() => {}); return err("unsupported", 415);
    }
    const reader = res.body.getReader(); const chunks: Uint8Array[] = []; let total = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_MEDIA_BYTES) { await reader.cancel().catch(() => {}); return err("too_large", 413); }
      chunks.push(value);
    }
    const disp = /filename\*=UTF-8''([^;\s]+)/i.exec(res.headers.get("content-disposition") ?? "")?.[1] ?? "file";
    return new Response(Buffer.concat(chunks), { status: 200, headers: { "Content-Type": type, "Content-Length": String(total),
      "Content-Disposition": `attachment; filename*=UTF-8''${disp.replace(/[^A-Za-z0-9%._~-]/g, "_").slice(0, 400)}`, "X-Content-Type-Options": "nosniff",
      "Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin" } });
  } catch { return err("unavailable", 503); }
  finally { clearTimeout(timer); }
}

/** Photos refused here, before the API (nothing reserved): a definite refusal, 400 bad_request or 413 too_large with the reason
 *  (B4-sec M-1: one over the conversation's 6 MiB is answered here, never sent on to come back as an unreadable answer). */
const imageRefusal = (code: string) => (code === "bad_request" ? err("bad_request", 400) : err("too_large", 413, { reason: code }));

/** Returns a Response for a `threads` route, or null when `route` is not one. */
export async function handleBashtThreads(req: Request, route: string, ctx: ThreadsCtx): Promise<Response | null> {
  if (route !== "threads" && !route.startsWith("threads/")) return null;
  const parts = route.split("/").slice(1);
  const { deps } = ctx;
  /** One signed call WITH the account. `send`: an unreadable outcome is `outcome_unknown` (it may have reached the engine). */
  const api = async (p: string, body: unknown, pick: (j: Record<string, unknown>) => Response, o: { timeoutMs?: number; send?: boolean; signal?: AbortSignal } = {}) => {
    const r = await deps.callBackend({ path: `${API}/${p}`, method: "POST", body, account: ctx.account, env: deps.env, timeoutMs: o.timeoutMs ?? 20_000, maxBytes: 512 * 1024,
      ...(o.signal ? { signal: o.signal } : {}), ...(o.send ? { read502: true } : {}) });
    if (r.kind === "ok" && r.status === 200) return pick(obj(r.json));
    if (r.kind === "ok") {
      const d = obj(obj(r.json).detail);
      const code = typeof d.code === "string" ? d.code : "";
      const status = r.status === 422 ? 400 : THREAD_CODES[code];
      if (status !== undefined && (r.status === status || r.status === 422 || (r.status === 400 && status === 400) || (code === "files_not_delivered" && r.status === 409))) {
        const extra: Record<string, unknown> = {};
        if (code === "busy" && tidOr(d.busy_thread)) extra.busyThread = d.busy_thread;
        if (typeof d.reason === "string" && REASONS.has(d.reason)) extra.reason = d.reason;
        if (code === "version_conflict" && num(d.version) !== null) extra.version = d.version;
        if (code === "not_found" && d.hidden === true) extra.hidden = true;
        if (code === "not_abandonable" && tok(d.state)) extra.state = d.state;
        return err(r.status === 422 ? "bad_request" : code, status, extra);
      }
      if (r.status === 404) return err("not_found", 404);
      // (a 502 read for a send: anything but files_not_delivered stays «outcome unknown», as before)
      // B4-sec M-1: the API answers 413 only BEFORE anything is reserved (its body limit, or its photo check): a definite refusal
      if (r.status === 413) return err("too_large", 413);
      return o.send ? err("outcome_unknown", 502) : err("unavailable", 502);
    }
    // 401/403 on the internal hop: the session carries no account the API accepts (or a signature problem): never "sent"
    if (r.kind === "rejected" && r.status === 403) return err("owner_session_required", 403);
    if (r.kind === "unavailable" && r.status === 429) return err("rate_limited", 429);
    return o.send ? err("outcome_unknown", 502) : err("unavailable", 503);
  };
  const ok = (j: unknown) => json(j);
  const write = req.method === "POST";

  // ── collection routes ───────────────────────────────────────────────────────────────────────────────────────────────────────
  if (parts.length === 0) {
    if (req.method === "GET") {
      const u = new URL(req.url);
      const tab = u.searchParams.get("tab") ?? "active";
      const cursor = u.searchParams.get("cursor");
      if (!["active", "archived", "hidden"].includes(tab) || (cursor !== null && !CURSOR.test(cursor))) return err("bad_request", 400);
      return api("list", { tab, limit: 30, ...(cursor ? { cursor } : {}) }, (j) => ok({ tab, threads: (Array.isArray(j.threads) ? j.threads : []).map(threadView).filter(Boolean),
        nextCursor: typeof j.next_cursor === "string" && CURSOR.test(j.next_cursor) ? j.next_cursor : null }));
    }
    if (write) {
      const data = await ctx.readJson(req);
      if (!data) return err("bad_request", 400);
      const title = typeof data.title === "string" ? data.title.trim() : undefined;
      if (title !== undefined && !titleOk(title)) return err("bad_request", 400, { reason: "bad_title" });
      if (data.tid !== undefined && (typeof data.tid !== "string" || !/^[0-9a-f]{32}$/.test(data.tid))) return err("bad_request", 400);
      return api("create", { ...(data.tid ? { tid: data.tid } : {}), ...(title ? { title } : {}) }, (j) => {
        const t = threadView(j.thread); return t ? ok({ thread: t, created: j.created === true }) : err("unavailable", 502);
      });
    }
    return err("not_found", 404);
  }
  if (parts.length === 1 && parts[0] === "state" && req.method === "GET") {
    // a READ (the door's read budget): the list re-reads it on every focus, and must never use up the owner's send budget
    const raw = new URL(req.url).searchParams.get("tids") ?? "";
    const tids = raw ? raw.split(",") : [];
    if (!tids.length || tids.length > 100 || !tids.every((t) => TID.test(t))) return err("bad_request", 400);
    return api("state", { tids }, (j) => ok({ threads: Object.fromEntries(Object.entries(obj(j.threads)).filter(([k]) => TID.test(k)).map(([k, v]) => [k, stateRow(v)])) }));
  }
  if (parts.length === 2 && parts[0] === "sends" && parts[1] === "pending" && req.method === "GET") {
    // the account's unsettled sends in its visible conversations (a read; the API keeps no text)
    return api("sends/pending", { limit: 100 }, (j) => ok({ sends: (Array.isArray(j.sends) ? j.sends : []).map(sendView).filter(Boolean) }));
  }
  if (parts.length === 1 && parts[0] === "search" && (req.method === "POST" || req.method === "GET")) {
    // B6 (review m-d): the query travels in the BODY. The GET ?q= form is a COMPATIBILITY SHIM for a page cached before this release
    // (old scripts only ask {q}; the answer keeps their shape: app hits with a tid). The new client never sends it. Removed one release
    // after the cache of the previous script is gone. Neither form logs the query, and nothing but fixed fields leaves this function.
    const legacy = req.method === "GET";
    const data = legacy ? { q: new URL(req.url).searchParams.get("q") } : await ctx.readJsonCapped(req, 8192);
    if (!data) return err("bad_request", 400);
    const q = (typeof data.q === "string" ? data.q : "").trim();
    if (!q || q.length > 200) return err("bad_request", 400);
    const body: Record<string, unknown> = { q };
    if (!legacy) {
      const sources = data.sources;
      if (sources !== undefined) {
        if (!Array.isArray(sources) || sources.length === 0 || sources.length > 3 || !sources.every((x) => typeof x === "string" && SOURCES.has(x))) return err("bad_request", 400);
        body.sources = [...new Set(sources as string[])];
      }
      for (const [k, apiKey] of [["from_ms", "from_ms"], ["to_ms", "to_ms"]] as const) {
        if (data[k] === undefined) continue;
        if (num(data[k]) === null) return err("bad_request", 400);
        body[apiKey] = data[k];
      }
      if (typeof body.from_ms === "number" && typeof body.to_ms === "number" && body.from_ms > body.to_ms) return err("bad_request", 400);
      // B7: `types` (messages / files): files are searched by NAME only; absent = messages, exactly as before
      const types = data.types;
      if (types !== undefined) {
        if (!Array.isArray(types) || types.length === 0 || types.length > 2 || !types.every((x) => x === "messages" || x === "files")) return err("bad_request", 400);
        body.types = [...new Set(types as string[])];
      }
    }
    const res = await api("search", body, (j) => ok({ results: legacy ? legacyHits(j.results) : searchHits(j.results), truncated: j.truncated === true,
      ...(legacy ? {} : { indexing: j.indexing === true }),
      // B7: file hits ({type:"file", file_id, name, kind, tid, at}) only when files were asked for; never mixed into `results`
      ...(Array.isArray(body.types) && body.types.includes("files") ? { files: fileHits([...(Array.isArray(j.results) ? j.results : []), ...(Array.isArray(j.files) ? j.files.map((f) => ({ type: "file", ...obj(f) })) : [])]) } : {}) }), { timeoutMs: 35_000, ...(ctx.signal ? { signal: ctx.signal } : {}) });
    if (legacy) res.headers.set("Deprecation", "true");
    if (res.status === 429) res.headers.set("Retry-After", "15"); // the browser retries once by itself after this (its cap is 60 s)
    return res;
  }
  if (parts.length === 1 && parts[0] === "read" && write) {
    // B6-4: mark a conversation read (monotonic on the server; the browser never names a time that moves it backwards)
    const data = await ctx.readJson(req);
    const tid = typeof data?.tid === "string" ? data.tid : "";
    if (!data || !TID.test(tid)) return err("bad_request", 400);
    if (data.upto_ms !== undefined && num(data.upto_ms) === null) return err("bad_request", 400);
    return api("read", { tid, ...(data.upto_ms !== undefined ? { upto_ms: data.upto_ms } : {}) }, (j) => ok({ tid: tidOr(j.tid) ?? tid, lastReadAt: num(j.last_read_at), unread: j.unread === true }));
  }
  if (parts.length === 2 && parts[0] === "legacy" && parts[1] === "reset" && write) {
    return api("legacy/reset", {}, (j) => ok({ at: num(j.at), earlier: j.earlier === true }), { timeoutMs: 70_000 });
  }

  // ── one conversation ────────────────────────────────────────────────────────────────────────────────────────────────────────
  const tid = parts[0];
  if (!TID.test(tid)) return err("bad_request", 400);
  const rest = parts.slice(1).join("/");
  if (rest === "") {
    if (req.method === "GET") return api("get", { tid }, (j) => { const t = threadView(j.thread); return t ? ok({ thread: t }) : err("unavailable", 502); });
    if (write) {
      const data = await ctx.readJson(req);
      if (!data) return err("bad_request", 400);
      const body: Record<string, unknown> = { tid };
      if (data.version !== undefined) { if (num(data.version) === null || (data.version as number) < 1) return err("bad_request", 400); body.version = data.version; }
      if (data.title !== undefined) {
        const t = typeof data.title === "string" ? data.title.trim() : "";
        if (!titleOk(t)) return err("bad_request", 400, { reason: "bad_title" });
        body.title = t;
      }
      for (const k of ["pinned", "archived", "hidden", "read"] as const) {
        if (data[k] === undefined) continue;
        if (typeof data[k] !== "boolean") return err("bad_request", 400);
        body[k] = data[k];
      }
      if (Object.keys(body).length === 1) return err("bad_request", 400);
      return api("patch", body, (j) => { const t = threadView(j.thread); return t ? ok({ thread: t }) : err("unavailable", 502); });
    }
    return err("not_found", 404);
  }
  if (rest === "send" && write) {
    const data = await ctx.readJsonCapped(req, MAX_SEND_MEDIA_BODY);
    if (!data) return err("bad_request", 400);
    const message = typeof data.message === "string" ? data.message : "";
    const k = data.clientMsgId;
    if (typeof k !== "string" || !UUID.test(k) || message.length > MAX_MESSAGE) return err("bad_request", 400);
    let images: { mime: string; data: string }[] = [];
    if (data.images !== undefined && !(Array.isArray(data.images) && data.images.length === 0)) {
      const checked = checkImages(data.images, THREAD_MAX_IMAGE_BYTES);
      if ("error" in checked) return imageRefusal(checked.error);
      images = checked.images;
    }
    const files = filesOf(data.files);
    if (files === "bad") return err("bad_request", 400, { reason: "too_many_files" });
    if (!message.trim() && !images.length && !files) return err("bad_request", 400);
    return api("send", { tid, client_msg_id: k, message, ...(images.length ? { images } : {}), ...(files ? { files } : {}) }, sendAnswer, { timeoutMs: SEND_MS, send: true });
  }
  const sendRef = /^sends\/([0-9a-f-]{36})(?:\/(resend|abandon))?$/.exec(rest);
  if (sendRef && UUID.test(sendRef[1])) {
    const k = sendRef[1];
    if (!sendRef[2] && req.method === "GET") return api("sends/status", { tid, client_msg_id: k }, sendAnswer, { timeoutMs: 20_000 });
    if (sendRef[2] === "abandon" && write) return api("sends/abandon", { tid, client_msg_id: k }, sendAnswer);
    if (sendRef[2] === "resend" && write) {
      const data = await ctx.readJsonCapped(req, MAX_SEND_MEDIA_BODY);
      if (!data) return err("bad_request", 400);
      const message = typeof data.message === "string" ? data.message : "";
      if (message.length > MAX_MESSAGE) return err("bad_request", 400);
      let images: { mime: string; data: string }[] = [];
      if (data.images !== undefined && !(Array.isArray(data.images) && data.images.length === 0)) {
        const checked = checkImages(data.images, THREAD_MAX_IMAGE_BYTES);
        if ("error" in checked) return imageRefusal(checked.error);
        images = checked.images;
      }
      const files = filesOf(data.files);
      if (files === "bad") return err("bad_request", 400, { reason: "too_many_files" });
      return api("sends/resend", { tid, client_msg_id: k, message, ...(images.length ? { images } : {}), ...(files ? { files } : {}) }, sendAnswer, { timeoutMs: SEND_MS, send: true });
    }
    return err("not_found", 404);
  }
  const run = /^runs\/([0-9a-f-]{36})(\/stop)?$/.exec(rest);
  if (run && UUID.test(run[1])) {
    if (!run[2] && req.method === "GET") return api("run", { tid, run_id: run[1] }, (j) => ok(runView(j)));
    if (run[2] && write) return api("stop", { tid, run_id: run[1] }, (j) => ok({ aborted: j.aborted === true }));
    return err("not_found", 404);
  }
  if (rest === "history" && req.method === "GET") {
    const u = new URL(req.url);
    const before = u.searchParams.get("before"), around = u.searchParams.get("around");
    if (before !== null && !HISTORY_CURSOR.test(before)) return err("bad_request", 400);
    // B6-3: the window around one message (a search hit), ids only. An API that does not know `around` answers the newest page; the
    // browser notices the message is not in it and pages back instead (features/chat/use-basht jumpTo).
    if (around !== null && (before !== null || !MSG.test(around))) return err("bad_request", 400);
    // E2 (history_around): with it the API answers ONE window centred on the message and adds `later` (the newest row id of the window
    // while newer rows exist: asking `around` for it again continues downward); an API/engine without it answers 409 not_supported
    return api("history", { tid, limit: 50, ...(before ? { before } : around ? { around } : {}) }, (j) => ok({ tid, messages: historyRows(j.messages),
      earlier: typeof j.earlier === "string" && HISTORY_CURSOR.test(j.earlier) ? j.earlier : null, found: j.found !== false,
      ...(around ? { later: typeof j.later === "string" && MSG.test(j.later) ? j.later : null } : {}) }), { timeoutMs: 35_000 });
  }
  if (rest === "media" && req.method === "GET") {
    const u = new URL(req.url);
    const msg = u.searchParams.get("msg") ?? "", ref = u.searchParams.get("ref") ?? "";
    if (!MSG.test(msg) || !REF.test(ref)) return err("bad_request", 400);
    return threadMedia(ctx, { tid, msg, ref });
  }
  if (rest === "model" && req.method === "GET") return api("model/get", { tid }, (j) => ok(settingsView(j)));
  if ((rest === "model" || rest === "thinking" || rest === "fast") && write) {
    const data = await ctx.readJson(req);
    if (rest === "model") {
      const model = typeof data?.model === "string" ? data.model.trim() : "";
      if (model !== "default" && !MODEL_REF.test(model)) return err("bad_request", 400);
      return api("model/set", { tid, model }, (j) => ok(settingsView(j)), { timeoutMs: SETTINGS_MS });
    }
    if (rest === "thinking") {
      const level = typeof data?.level === "string" ? data.level.trim() : "";
      if (!LEVEL.test(level)) return err("bad_request", 400);
      return api("thinking", { tid, level }, (j) => ok({ tid, level: typeof j.level === "string" ? j.level : null }), { timeoutMs: SETTINGS_MS });
    }
    const mode = data?.mode;
    if (mode !== "on" && mode !== "off" && mode !== "default") return err("bad_request", 400);
    return api("fast", { tid, mode }, () => ok({ tid, mode }), { timeoutMs: SETTINGS_MS });
  }
  if (rest === "restore" && write) return api("restore", { tid }, (j) => ok({ tid, restored: j.restored === true }), { timeoutMs: SETTINGS_MS });
  return err("not_found", 404);
}
