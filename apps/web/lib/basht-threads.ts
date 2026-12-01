/**
 * BASHT batch 4 (P2-B4-3): independent conversations ("threads") in the browser — the client for /api/basht/threads/*, the client
 * side of the send state machine (plan v2.2 §4.4), and the per-conversation state (§3.6). Nothing here is used unless the engine,
 * through the API, offers `sessions.multi.v1` + `send.ws.v1` (lib/engine-status threadsSupported): with the flag off the app runs
 * exactly the legacy code paths.
 *
 * Send rules (A1, as the client applies them):
 *  - every owner message carries a client message id K (a lowercase UUID) generated HERE, once;
 *  - ONE automatic retry with the same K, and ONLY when the request got no HTTP answer at all (a transport failure). The API turns
 *    a repeated K into a read of the stored state and never calls the engine again for it;
 *  - never a retry after ANY HTTP answer (4xx or 5xx): a 5xx may well have reached the engine, so it is `unknown`, shown as such;
 *  - `unknown` / `interrupted` are settled only by the owner («أرسل الآن» = the API's resend route, «تجاهل» = abandon) or by a
 *    read-only status check; the app never resends by itself.
 * Every failure becomes an Arabic message; upstream text never reaches the UI.
 */
import { BashtError, BASHT_ERROR_TEXT, type BashtImage, type BashtMessage, type BashtModelState, type BashtStep } from "./basht-client";
import type { PreparedImage } from "./image-prep";
import type { SentFile } from "./file-upload";

export const LEGACY_TID = "legacy";
/** A conversation id as the API names it: "legacy" or exactly 32 lowercase hex. Anything else is refused, never repaired. */
export const TID_RE = /^(?:legacy|[0-9a-f]{32})$/;
export const isTid = (v: unknown): v is string => typeof v === "string" && TID_RE.test(v);
/** A client message id: a lowercase UUID (the API refuses uppercase, braces, URNs). It is also the engine's run id. */
export const CLIENT_MSG_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
export const newClientMsgId = (): string => crypto.randomUUID().toLowerCase();
/** A new conversation's id, chosen by the client (32 lowercase hex) so a retried create is idempotent. */
export const newTid = (): string => crypto.randomUUID().replace(/-/g, "").toLowerCase();
/** The key the media/viewer layer uses for a thread's messages (never an engine session key: the BFF builds nothing from it). */
export const threadMediaKey = (tid: string) => `thread:${tid}`;
export const LEGACY_TITLE = "المحادثة الأساسية";
/** Plan §12, exactly as the API words it (409 pin_limit). */
export const PIN_LIMIT_TEXT = "يمكن تثبيت 5 محادثات كحد أقصى. ألغِ تثبيت إحداها أولًا";
export const MAX_PINS = 5;

export type ThreadTab = "active" | "archived" | "hidden";
export type BashtThread = {
  tid: string; legacy: boolean; title: string; titleSource: "default" | "owner" | "auto";
  pinned: boolean; pinnedAt: number | null; archived: boolean; archivedAt: number | null; hidden: boolean; hiddenAt: number | null;
  lastActivityAt: number | null; lastReadAt: number | null; createdAt: number | null; version: number;
  /** B6 (read_state capability only; absent otherwise): there is activity in this conversation the owner has not read yet. */
  unread?: boolean;
};
/** What the engine says about one conversation (the visible page only, cached 15 s by the API). */
export type ThreadEngineState = { unknown: boolean; exists: boolean; archived: boolean; archiveReason: string | null; lastActivityAt: number | null; hasActiveRun: boolean;
  /** PR #72: how long before the API answered the engine was read for this row (0 = for this request); null/absent = not said. */
  ageMs?: number | null };
/** The API's cache of the engine's state (app/basht_threads.py STATE_TTL). */
export const STATE_TTL_MS = 15_000;
export type SendState = "reserved" | "accepted" | "rejected" | "unknown" | "superseded" | "done" | "failed" | "stopped" | "interrupted" | "abandoned";
export const SEND_STATES: readonly SendState[] = ["reserved", "accepted", "rejected", "unknown", "superseded", "done", "failed", "stopped", "interrupted", "abandoned"];
export type SendView = {
  clientMsgId: string; tid: string; state: SendState; runId: string | null; refusal: string | null;
  /** This send replaced a refused one (the API's resend of a definite refusal) / was replaced by this one (`superseded`). */
  supersedes: string | null; supersededBy: string | null;
  /** The engine said a resend of this id can never succeed: «أرسل الآن» is never offered again. */
  resendClosed: string | null;
  /** Until when «أرسل الآن» may be offered (the API's 24 h window); null = not offered. */
  resendUntil: number | null;
  createdAt: number | null; busyThread: string | null; reason: string | null;
  /** false: the engine answered but the API could not write the outcome (round-2 I-B): the row turns `unknown` and is reconciled later. */
  recorded: boolean; existing: boolean;
};
export type ThreadRun = { status: "running" | "done" | "error" | "stopped" | "unknown"; text: string; failed: boolean; errorCode?: string; steps: BashtStep[];
  state: SendState | null; interrupted: boolean; resumed: { runId: string; text: string } | null; located: boolean };
export type ThreadHit = { tid: string; messageId: string; role: "user" | "assistant"; at: number; snippet: string };
/** B6-3: where a global search hit lives. `app` = an independent conversation of the app (has a tid); the other two are the owner's
 *  own readable engine conversations (read-only here): BASHT's main session and the owner's direct WhatsApp chat. Never a group. */
export type SearchSource = "app" | "main" | "whatsapp_owner";
export type GlobalHit = { source: SearchSource; tid: string | null; messageId: string; role: "user" | "assistant"; at: number; snippet: string };
/** B7 `types`: messages and/or files (files by NAME only); absent = messages, as before. */
export type GlobalSearchBody = { q: string; sources?: SearchSource[]; fromMs?: number; toMs?: number; types?: ("messages" | "files")[] };
export type GlobalSearchResult = { results: GlobalHit[]; truncated: boolean; indexing: boolean; files?: import("./basht-files").FileHit[] };
export type ReadAnswer = { tid: string; lastReadAt: number | null; unread: boolean };
export type HistoryOpts = { before?: string | null; around?: string | null };

// ── texts ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
export const THREAD_ERROR_TEXT: Record<string, string> = {
  ...BASHT_ERROR_TEXT,
  owner_session_required: "المحادثات المستقلة تتطلب تسجيل دخول المالك.",
  threads_unavailable: "المحادثات المستقلة غير متاحة في نسخة المحرك الحالية.",
  not_found: "المحادثة غير متاحة.",
  thread_limit: "بلغت الحد الأقصى لعدد المحادثات (500). احذف بعضها أولًا.",
  tid_taken: "تعذّر إنشاء المحادثة. أعد المحاولة.",
  version_conflict: "تغيّرت هذه المحادثة من جهاز آخر. حُدّثت القائمة؛ أعد المحاولة.",
  pin_limit: PIN_LIMIT_TEXT,
  legacy_not_hideable: "لا يمكن حذف المحادثة الأساسية.",
  not_active: "استعد المحادثة أولًا ثم ثبّتها.",
  thread_archived: "هذه المحادثة مؤرشفة. ألغِ الأرشفة أولًا لترسل فيها.",
  archived: "أُرشفت هذه المحادثة تلقائيًا. استعدها أولًا لترسل فيها.",
  busy: "باشت يرد الآن في محادثة أخرى؛ انتظر حتى يكتمل.",
  conflict: "تعارض في هذه الرسالة؛ لم تُرسل.",
  command_not_allowed: "لا تُرسل إلى باشت من هنا رسالة تبدأ بـ «/» أو «!».",
  file_not_found: "لم يعد أحد الملفات موجودًا؛ أزله واختره من جديد.",
  message_too_long_with_files: "مع الملفات يمكن أن تكون رسالتك 7,000 حرف على الأكثر.",
  files_not_delivered: "لم تصل المرفقات، أعد المحاولة.",
  file_unavailable: "أحد الملفات لم يعد متاحًا للإرسال (أُرسل أو حُذف أو انتهت صلاحيته)؛ اختره من جديد.",
  resend_not_allowed: "لا يمكن إعادة إرسال هذه الرسالة. انسخ النص إلى المسودة إن أردت إرسالها من جديد.",
  not_abandonable: "لم تعد هذه الرسالة بحاجة إلى قرار.",
  not_supported: "هذا الإصدار لا يفتح الرسالة مباشرة؛ تُقرأ الرسائل السابقة.",
  unresolved_sends: "في المحادثة الأساسية رسالة لم يتأكد وصولها بعد. راجعها أولًا ثم أعد الضبط.",
  not_started: "هذه المحادثة لم تبدأ بعد؛ أرسل أول رسالة ثم غيّر الإعداد.",
  use_legacy_reset: "إعادة ضبط المحادثة الأساسية من قائمتها فقط.",
  link_down: "الاتصال بالمحرك منقطع الآن.",
  outcome_unknown: "لم نتأكد هل وصلت الرسالة.",
  // B4-sec M-1: a photo over the conversation's limit (6 MB each, 14 MB together): refused before anything was sent
  too_large: "الصورة أكبر من الحد المسموح في المحادثة (6 ميجابايت للصورة)؛ لم تُرسل الرسالة.",
};
export const threadErrorText = (code: string) => THREAD_ERROR_TEXT[code] ?? THREAD_ERROR_TEXT.unavailable;
export const SEND_BUBBLE_TEXT = {
  unknown: "لم نتأكد هل وصلت الرسالة",
  interrupted: "انقطع التشغيل بسبب إعادة تشغيل باشت؛ قد يكمل باشت تلقائيًا — راجع قبل الإعادة",
  rejected: "لم تصل هذه الرسالة إلى باشت",
  view: "عرض المحادثة", sendNow: "أرسل الآن", ignore: "تجاهل", copy: "انسخ النص إلى المسودة",
  noText: "نص هذه الرسالة غير محفوظ على هذا الجهاز",
} as const;
export const RESUMED_TAG = "تابع باشت بعد إعادة التشغيل";

export class ThreadError extends BashtError {
  /** A 429's `Retry-After`, in seconds, when the server said (the search retries once by itself after it). */
  retryAfterS: number | null = null;
  /** `transport`: no HTTP answer at all (the only case the send path may retry, once). `extra`: allow-listed fields of the refusal. */
  constructor(code: string, public extra: { busyThread?: string; reason?: string; version?: number; hidden?: boolean; state?: string } = {}, public transport = false, public httpStatus: number | null = null) {
    super(code);
    this.message = threadErrorText(code);
    this.name = "ThreadError";
  }
}

// ── parsing (the BFF already validated; this is the browser's second pair of eyes) ────────────────────────────────────────────
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});
const num = (v: unknown): number | null => (typeof v === "number" && Number.isSafeInteger(v) && v >= 0 ? v : null);
const str = (v: unknown, max = 200): string | null => (typeof v === "string" && v ? v.slice(0, max) : null);
const TOKEN = /^[a-z][a-z0-9_]{0,39}$/;
const tok = (v: unknown): string | null => (typeof v === "string" && TOKEN.test(v) ? v : null);

export function parseThread(v: unknown): BashtThread | null {
  const o = obj(v);
  if (!isTid(o.tid)) return null;
  const src = o.titleSource === "owner" || o.titleSource === "auto" ? o.titleSource : "default";
  return { tid: o.tid, legacy: o.tid === LEGACY_TID, title: str(o.title, 200) ?? (o.tid === LEGACY_TID ? LEGACY_TITLE : "محادثة"), titleSource: src,
    pinned: o.pinned === true, pinnedAt: num(o.pinnedAt), archived: o.archived === true, archivedAt: num(o.archivedAt), hidden: o.hidden === true,
    hiddenAt: num(o.hiddenAt), lastActivityAt: num(o.lastActivityAt), lastReadAt: num(o.lastReadAt), createdAt: num(o.createdAt), version: num(o.version) ?? 1,
    ...(typeof o.unread === "boolean" ? { unread: o.unread } : {}) };
}
export function parseSend(v: unknown, recorded = true): SendView | null {
  const o = obj(v);
  if (typeof o.clientMsgId !== "string" || !CLIENT_MSG_ID_RE.test(o.clientMsgId) || !isTid(o.tid) || !SEND_STATES.includes(o.state as SendState)) return null;
  const id = (x: unknown) => (typeof x === "string" && CLIENT_MSG_ID_RE.test(x) ? x : null);
  return { clientMsgId: o.clientMsgId, tid: o.tid, state: o.state as SendState, runId: id(o.runId), refusal: tok(o.refusal), supersedes: id(o.supersedes),
    supersededBy: id(o.supersededBy), resendClosed: tok(o.resendClosed), resendUntil: num(o.resendUntil), createdAt: num(o.createdAt),
    busyThread: isTid(o.busyThread) ? o.busyThread : null, reason: tok(o.reason), recorded: recorded && o.recorded !== false, existing: o.existing === true };
}
export function parseEngineState(v: unknown): ThreadEngineState {
  const o = obj(v);
  if (o.unknown === true) return { unknown: true, exists: true, archived: false, archiveReason: null, lastActivityAt: null, hasActiveRun: false };
  return { unknown: false, exists: o.exists !== false, archived: o.archived === true, archiveReason: tok(o.archiveReason), lastActivityAt: num(o.lastActivityAt), hasActiveRun: o.hasActiveRun === true,
    ageMs: num(o.ageMs) };
}
/** «[embed …]» and «<details>» (the engine's webchat sections on this send path, lab L1(a)): never shown as markup or an embed. */
export function stripWebchatMarkup(text: string): string {
  if (!text) return text;
  return text
    .replace(/\[embed\b[^\]\n]*\]/gi, "")
    .replace(/\[embed\b[^\]\n]*$/i, "") // one still arriving at the end of a stream
    .replace(/<summary\b[^>]*>([\s\S]*?)<\/summary>/gi, (_m, s: string) => (s.trim() ? `**${s.trim()}**\n` : ""))
    .replace(/<\/?(?:details|summary)\b[^>]*>/gi, "")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

// ── the HTTP client ──────────────────────────────────────────────────────────────────────────────────────────────────────────
type Fetch = typeof fetch;
/** B7 `files`: library ids of staged documents (≤ 3) riding on the same message. */
export type SendBody = { message: string; images?: BashtImage[]; files?: string[]; clientMsgId: string };

export function createThreadsClient(fetchImpl: Fetch = (...a) => fetch(...a)) {
  const call = async <T>(path: string, init?: RequestInit): Promise<T> => {
    let res: Response;
    try { res = await fetchImpl(`/api/basht/threads${path}`, { credentials: "same-origin", cache: "no-store", ...init }); }
    catch { throw new ThreadError("network", {}, true); }
    let body: unknown = null;
    try { body = await res.json(); } catch { /* not JSON */ }
    if (!res.ok) {
      const b = obj(body);
      const extra = { ...(isTid(b.busyThread) ? { busyThread: b.busyThread } : {}), ...(tok(b.reason) ? { reason: tok(b.reason)! } : {}),
        ...(num(b.version) !== null ? { version: num(b.version)! } : {}), ...(b.hidden === true ? { hidden: true } : {}), ...(tok(b.state) ? { state: tok(b.state)! } : {}) };
      const e = new ThreadError(typeof b.error === "string" ? b.error : "unavailable", extra, false, res.status);
      const ra = Number(res.headers.get("retry-after"));
      if (Number.isFinite(ra) && ra > 0) e.retryAfterS = ra;
      throw e;
    }
    return body as T;
  };
  const post = (body: unknown): RequestInit => ({ method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
  const threads = (j: unknown) => (Array.isArray(obj(j).threads) ? (obj(j).threads as unknown[]).map(parseThread).filter((t): t is BashtThread => !!t) : []);
  const one = (j: unknown) => { const t = parseThread(obj(j).thread); if (!t) throw new ThreadError("unavailable"); return t; };
  const sendOf = (j: unknown) => { const o = obj(j); const s = parseSend(o.send, o.recorded !== false); if (!s) throw new ThreadError("unavailable"); return { ...s, existing: o.existing === true }; };
  return {
    list: async (tab: ThreadTab, cursor?: string | null) => {
      const j = await call<unknown>(`?tab=${tab}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`);
      return { threads: threads(j), nextCursor: str(obj(j).nextCursor, 200) };
    },
    get: async (tid: string) => one(await call(`/${tid}`)),
    /** Idempotent (review m7): the tid is chosen HERE, so a retry after a transport failure returns the same conversation. */
    create: async (b: { title?: string; tid?: string } = {}) => {
      const body = { ...b, tid: b.tid ?? newTid() };
      let j: unknown;
      try { j = await call<unknown>("", post(body)); }
      catch (e) { if (!(e instanceof ThreadError && e.transport)) throw e; j = await call<unknown>("", post(body)); } // one retry, same tid
      return { thread: one(j), created: obj(j).created === true };
    },
    patch: async (tid: string, fields: { version?: number; title?: string; pinned?: boolean; archived?: boolean; hidden?: boolean; read?: boolean }) => one(await call(`/${tid}`, post(fields))),
    /** ONE attempt (the retry rule lives in `sendWithRetry`). */
    sendOnce: async (tid: string, b: SendBody) => sendOf(await call(`/${tid}/send`, post(b))),
    sendStatus: async (tid: string, k: string) => { const j = await call<unknown>(`/${tid}/sends/${k}`); return { send: sendOf(j), reconcile: obj(obj(j).reconcile) }; },
    resend: async (tid: string, k: string, b: { message: string; images?: BashtImage[]; files?: string[] }) => { const j = await call<unknown>(`/${tid}/sends/${k}/resend`, post(b)); return { send: sendOf(j), resent: obj(j).resent === true }; },
    abandon: async (tid: string, k: string) => sendOf(await call(`/${tid}/sends/${k}/abandon`, post({}))),
    /** The account's unsettled sends in its visible conversations (after a reload; the API keeps no text). */
    pendingSends: async (): Promise<SendView[]> => {
      const j = obj(await call("/sends/pending"));
      return (Array.isArray(j.sends) ? j.sends : []).map((x) => parseSend(x)).filter((x): x is SendView => !!x);
    },
    run: async (tid: string, runId: string): Promise<ThreadRun> => {
      const j = obj(await call(`/${tid}/runs/${runId}`));
      const status = (["running", "done", "error", "stopped", "unknown"] as const).find((s) => s === j.status) ?? "unknown";
      const resumed = obj(j.resumed);
      return { status, text: typeof j.text === "string" ? j.text : "", failed: status === "error", ...(tok(j.errorCode) ? { errorCode: tok(j.errorCode)! } : {}),
        steps: Array.isArray(j.steps) ? (j.steps as BashtStep[]) : [], state: SEND_STATES.includes(j.state as SendState) ? (j.state as SendState) : null,
        interrupted: j.interrupted === true, resumed: typeof resumed.runId === "string" ? { runId: resumed.runId, text: typeof resumed.text === "string" ? resumed.text : "" } : null,
        located: j.located !== false };
    },
    stop: async (tid: string, runId: string) => obj(await call(`/${tid}/runs/${runId}/stop`, post({}))).aborted === true,
    /** `opts` as a string is `before` (the older cursor). B6: `around` asks for the window of a message (a search hit). */
    history: async (tid: string, opts?: string | HistoryOpts | null): Promise<{ messages: BashtMessage[]; earlier: string | null; later?: string | null; found?: boolean }> => {
      const o = typeof opts === "string" ? { before: opts } : opts ?? {};
      const q = o.before ? `?before=${encodeURIComponent(o.before)}` : o.around ? `?around=${encodeURIComponent(o.around)}` : "";
      const j = obj(await call(`/${tid}/history${q}`));
      return { messages: Array.isArray(j.messages) ? (j.messages as BashtMessage[]) : [], earlier: str(j.earlier, 210), later: str(j.later, 100), found: j.found !== false };
    },
    state: async (tids: string[]): Promise<Record<string, ThreadEngineState>> => {
      const j = obj(obj(await call(`/state?tids=${tids.join(",")}`)).threads);
      return Object.fromEntries(Object.entries(j).filter(([k]) => isTid(k)).map(([k, v]) => [k, parseEngineState(v)]));
    },
    /** B6 (m-d): the query travels in the BODY, never in a URL (it would reach access logs and the browser history). */
    search: async (q: string): Promise<ThreadHit[]> => {
      const j = obj(await call("/search", post({ q })));
      return (Array.isArray(j.results) ? j.results : []).map(obj).filter((r) => isTid(r.tid) && typeof r.messageId === "string")
        .map((r) => ({ tid: r.tid as string, messageId: r.messageId as string, role: r.role === "assistant" ? "assistant" : "user", at: num(r.at) ?? 0, snippet: str(r.snippet, 300) ?? "" }));
    },
    /** B6-3: the global search (behind the `search_v2` capability): sources and dates in the body. Its parsing lives in the search chunk. */
    searchAll: async (b: GlobalSearchBody, signal?: AbortSignal): Promise<GlobalSearchResult> =>
      (await import("./global-search-client")).searchAll(call, post, b, signal),
    /** B6-4: marks a conversation read (monotonic on the server: it never moves back). `uptoMs` defaults to now, on the server. */
    read: async (tid: string, uptoMs?: number): Promise<ReadAnswer> => {
      const j = obj(await call("/read", post({ tid, ...(uptoMs !== undefined ? { upto_ms: uptoMs } : {}) })));
      return { tid: isTid(j.tid) ? j.tid : tid, lastReadAt: num(j.lastReadAt), unread: j.unread === true };
    },
    modelState: async (tid: string) => modelStateOf(await call(`/${tid}/model`)),
    setModel: async (tid: string, model: string) => { await call(`/${tid}/model`, post({ model })); },
    setThinking: async (tid: string, level: string) => { await call(`/${tid}/thinking`, post({ level })); },
    setFast: async (tid: string, mode: "on" | "off" | "default") => { await call(`/${tid}/fast`, post({ mode })); },
    restore: async (tid: string) => obj(await call(`/${tid}/restore`, post({}))).restored === true,
    legacyReset: () => call<{ at: number | null; earlier: boolean }>("/legacy/reset", post({})),
  };
}
export type ThreadsClient = ReturnType<typeof createThreadsClient>;
export const threadsClient = createThreadsClient();

/** The per-conversation settings (`/threads/:tid/model`) in the legacy model panel's shape. A new conversation: «افتراضي». */
export function modelStateOf(j: unknown): BashtModelState & { started: boolean; archived: boolean } {
  const o = obj(j), m = obj(o.model), th = obj(o.thinking), f = obj(o.fast);
  const source = m.source === "override" || m.source === "fallback" ? m.source : "default";
  const level = str(th.level, 40), def = str(th.default, 40);
  return {
    started: o.started === true, archived: o.archived === true,
    model: { id: str(m.id, 200), provider: null, source },
    thinking: { level, default: def, effective: level ?? def, levels: Array.isArray(th.levels) ? th.levels.filter((x): x is string => typeof x === "string").slice(0, 16) : [] },
    fast: { supported: null, enabled: typeof f.enabled === "boolean" ? f.enabled : null },
    usage: { input_tokens: null, output_tokens: null, context_tokens: null, context_window: null }, last_reply: null, fallback: null, last_run: null,
  };
}

// ── the client send state machine (§4.4) ─────────────────────────────────────────────────────────────────────────────────────
/** HTTP refusals that mean "nothing was reserved, nothing was sent" (the API answers them BEFORE a row exists). */
export const DEFINITE_SEND_REFUSALS = new Set(["bad_request", "command_not_allowed", "too_large", "too_many_images", "image_too_large", "images_too_large",
  "unsupported_image", "conflict", "busy", "thread_archived", "not_found", "rate_limited", "owner_session_required", "threads_unavailable",
  "forbidden", "unauthorized", "disabled", "file_not_found", "file_unavailable", "message_too_long_with_files", "files_not_delivered"]);
export type SendOutcome =
  | { kind: "accepted"; send: SendView }
  | { kind: "interrupted"; send: SendView }
  | { kind: "pending"; send: SendView }
  | { kind: "refused"; code: string; send: SendView | null; busyThread: string | null; reason?: string | null }
  | { kind: "unknown"; send: SendView | null; reason: string }
  | { kind: "final"; send: SendView };

/** A stored send (from send / status / resend) as what the UI must do with it. */
export function outcomeOf(s: SendView): SendOutcome {
  if (!s.recorded && s.state !== "rejected") return { kind: "unknown", send: s, reason: "unrecorded" };
  switch (s.state) {
    case "accepted": return { kind: "accepted", send: s };
    case "reserved": return { kind: "pending", send: s };
    case "rejected": return { kind: "refused", code: s.refusal ?? "unavailable", send: s, busyThread: s.busyThread };
    case "unknown": return { kind: "unknown", send: s, reason: s.reason ?? "unknown" };
    // the run of this id was cut by an engine restart (§4.2): terminal for the id, but the owner must see the §4.4 text (review m1)
    case "interrupted": return { kind: "interrupted", send: s };
    default: return { kind: "final", send: s };
  }
}

/**
 * One owner message into one conversation: ONE automatic retry with the same id, only after a transport failure (no HTTP answer).
 * Any HTTP answer is final for this call: a listed 4xx is a definite refusal (nothing was sent); anything else is `unknown`.
 */
export async function sendWithRetry(client: Pick<ThreadsClient, "sendOnce">, tid: string, body: SendBody): Promise<SendOutcome> {
  for (let attempt = 1; ; attempt++) {
    try {
      return outcomeOf(await client.sendOnce(tid, body));
    } catch (e) {
      if (e instanceof ThreadError && e.transport) {
        if (attempt < 2) continue; // the same clientMsgId: the API answers the stored state, never a second engine call
        return { kind: "unknown", send: null, reason: "no_answer" };
      }
      // (files_not_delivered is a 502 that is still definite for the documents: the API staged them again; the composer keeps everything)
      if (e instanceof ThreadError && e.httpStatus !== null && (e.httpStatus < 500 || e.code === "files_not_delivered") && DEFINITE_SEND_REFUSALS.has(e.code)) {
        return { kind: "refused", code: e.code, send: null, busyThread: e.extra.busyThread ?? null, ...(e.extra.reason ? { reason: e.extra.reason } : {}) };
      }
      return { kind: "unknown", send: null, reason: e instanceof ThreadError ? e.code : "unexpected" };
    }
  }
}

// ── per-conversation state (§3.6): Map<tid, {activeRun, lastTurn, failedTurn, pendingSends}> ───────────────────────────────────
export type LiveImage = { name: string; previewUrl: string; blob?: Blob };
export type ThreadActiveRun = { id: string; tid: string; prompt: string; at: number; images?: LiveImage[]; files?: SentFile[] };
export type ThreadTurn = { text: string; images: PreparedImage[]; clientMsgId?: string; files?: SentFile[] };
/** A message whose fate needs the owner: `unknown`, `interrupted`, or `rejected` (a later status read showed it was refused). */
export type PendingSend = { clientMsgId: string; tid: string; text: string; images: PreparedImage[]; files?: SentFile[]; createdAt: number;
  state: "unknown" | "interrupted" | "rejected"; send: SendView | null; reason: string | null;
  /** Read back from the API after a reload (/threads/sends/pending): the API keeps no text, so this device may not know it. */
  restored?: boolean };
export type ThreadSlot = { activeRun: ThreadActiveRun | null; lastTurn: ThreadTurn | null; failedTurn: { text: string; images: number; files?: number } | null; pendingSends: PendingSend[] };
const EMPTY: ThreadSlot = Object.freeze({ activeRun: null, lastTurn: null, failedTurn: null, pendingSends: [] }) as ThreadSlot;

export function createThreadSlots() {
  const slots = new Map<string, ThreadSlot>();
  const subs = new Set<() => void>();
  let version = 0;
  const emit = () => { version++; subs.forEach((f) => f()); };
  return {
    /** The state of ONE conversation (a fresh, empty one for a conversation never touched). */
    get: (tid: string): ThreadSlot => slots.get(tid) ?? EMPTY,
    update(tid: string, f: (s: ThreadSlot) => Partial<ThreadSlot>): ThreadSlot {
      const cur = slots.get(tid) ?? EMPTY;
      const next = { ...cur, ...f(cur) };
      slots.set(tid, next); emit();
      return next;
    },
    /** The conversation BASHT is replying in right now from this device (for «باشت يرد الآن في …»), if any. */
    runningIn: (): string | null => { for (const [tid, s] of slots) if (s.activeRun) return tid; return null; },
    subscribe(f: () => void) { subs.add(f); return () => { subs.delete(f); }; },
    version: () => version,
    clear() { slots.clear(); emit(); },
  };
}
export type ThreadSlots = ReturnType<typeof createThreadSlots>;
/** The app's one store (module scope: a run in flight survives client-side navigation; never persisted). */
export const threadSlots = createThreadSlots();

/** Retry («إعادة المحاولة») is offered only for the OPEN conversation's own failed turn, and never while it has a run. */
export const retryFor = (slots: ThreadSlots, tid: string): ThreadTurn | null => {
  const s = slots.get(tid);
  return s.activeRun || !s.failedTurn ? null : s.lastTurn;
};
/** «إيقاف» stops the OPEN conversation's own run only. */
export const stopTargetFor = (slots: ThreadSlots, tid: string): ThreadActiveRun | null => slots.get(tid).activeRun;
/** Adds or replaces a pending send (by id) in its own conversation. */
export function putPending(slots: ThreadSlots, p: PendingSend): void {
  slots.update(p.tid, (s) => ({ pendingSends: [...s.pendingSends.filter((x) => x.clientMsgId !== p.clientMsgId), p] }));
}
export function dropPending(slots: ThreadSlots, tid: string, k: string): void {
  slots.update(tid, (s) => ({ pendingSends: s.pendingSends.filter((x) => x.clientMsgId !== k) }));
}
/** «أرسل الآن» may be offered for this bubble right now (the API's window and rules; never for an interrupted run). */
export const canSendNow = (p: PendingSend, now: number): boolean =>
  p.state !== "interrupted" && !p.restored && !!p.send && p.send.resendUntil !== null && p.send.resendUntil > now && !p.send.resendClosed;
/** «أرسل الآن» on a bubble whose id the API never recorded: the SAME id through the ordinary send route (nothing was sent). */
export const canSendNever = (p: PendingSend): boolean => p.reason === "never_reserved" && !p.restored;
/**
 * Review B1: ONLY the API's explicit 404 `no_send` (the conversation is there and has no record of this id) proves nothing was
 * reserved, so nothing was sent. A bare 404 is a hidden / unknown conversation or the flag switched off (a rollback): the message
 * may well have been delivered, so the bubble stays «لم نتأكد…».
 */
export const neverReserved = (e: unknown): boolean => e instanceof ThreadError && e.code === "not_found" && e.httpStatus === 404 && e.extra.reason === "no_send";
