/**
 * B8-3: the native realtime voice call. A WebRTC call from THIS browser straight to the realtime provider (OpenAI Realtime, voice Cedar),
 * opened with a ONE-SHOT ephemeral client secret that the BASHT engine issues (through the API and the BFF, only in the `start` answer).
 *
 *   browser ──start──▶ BFF ▶ API ▶ engine  →  { sessionId, clientSecret (60 s, one use), model, voice, maxDurationSec }
 *   browser ──SDP offer + secret──▶ api.openai.com/v1/realtime/calls ──▶ audio both ways (never through this app's servers)
 *   provider tool call `openclaw_agent_consult` ──data channel──▶ browser ──tool──▶ BFF ▶ API ▶ engine (the real agent, read-only consult)
 *                            ◀── function_call_output + response.create ◀── the result text, which the provider then speaks
 *
 * Everything the browser does is here and injectable (RTCPeerConnection, microphone, fetch, clock) so a test drives a whole call with fakes:
 *  - the secret lives in one local variable of `start()`, used once for the SDP offer, then dropped; it is never part of the view, a log
 *    line, a thrown error, storage or the DOM;
 *  - the tool name is checked here too (only the one read-only consult is ever forwarded; anything else gets an honest "not available");
 *  - every failure ends in an honest Arabic state; provider text and server text never reach the screen;
 *  - this is NOT BASHT's own voice (the engine's `tts` agent voice): the screen says so. Approvals and commands stay in the app, in text.
 */
import { clock } from "./basht-voice";

export const REALTIME_CALLS_URL = "https://api.openai.com/v1/realtime/calls";
export const CONSULT_TOOL = "openclaw_agent_consult";
/** Provider events the UI follows. Both the GA (`output_audio_transcript`) and the beta (`audio_transcript`) names are accepted. */
const OUT_DELTA = new Set(["response.output_audio_transcript.delta", "response.audio_transcript.delta"]);
const OUT_DONE = new Set(["response.output_audio_transcript.done", "response.audio_transcript.done"]);

export type CallPhase = "idle" | "connecting" | "listening" | "thinking" | "speaking" | "ended" | "error";
export type EndReason = "user" | "limit" | "network" | "error";
export type CallLine = { id: string; role: "user" | "assistant"; text: string; final: boolean };
export type CallFailure = { code: string; reason?: string; text: string; /** the turn-by-turn voice loop (B8-2) can still be offered instead */ fallback: boolean };
export type CallView = {
  phase: CallPhase; muted: boolean; elapsedMs: number; maxMs: number; nearLimit: boolean;
  /** a consult with the real BASHT agent is running (the provider has said its short acknowledgement and waits for the result) */
  consulting: boolean; lines: CallLine[]; error: CallFailure | null; endedBy: EndReason | null;
  /** the browser blocked the call audio (autoplay): one tap resumes it */
  audioBlocked: boolean;
  /** a provider-side hiccup that did not end the call (shown as a quiet note) */
  notice: string;
};
export const INITIAL_VIEW: CallView = { phase: "idle", muted: false, elapsedMs: 0, maxMs: 0, nearLimit: false, consulting: false, lines: [], error: null, endedBy: null, audioBlocked: false, notice: "" };

// ── texts (Arabic) ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
export const CALL_REASON_TEXT: Record<string, string> = {
  disabled: "المكالمة الفورية غير مفعّلة في المحرك الآن.",
  unconfigured: "المكالمة الفورية لم تُضبط بعد في المحرك.",
  provider_error: "مزوّد الصوت اللحظي رفض الطلب أو تعذّر الآن (قد يكون الرصيد أو الحصة).",
  timeout: "تأخّر المزوّد في الرد فانتهت المهلة.",
  link_down: "الاتصال بمحرك باشت منقطع الآن.",
  busy: "هناك مكالمة أخرى جارية الآن؛ أنهِها ثم أعد المحاولة.",
  per_minute: "محاولات كثيرة في الدقيقة؛ انتظر قليلًا ثم أعد المحاولة.",
  daily_limit: "بلغت الحد اليومي للمكالمات الفورية.",
  budget: "بلغت حد ميزانية المكالمات الفورية.",
  session_unknown: "انتهت المكالمة أو لم تعد موجودة.",
  session_expired: "انتهت مدة المكالمة.",
  tool_failed: "تعذّر على باشت إكمال هذا الطلب أثناء المكالمة.",
  engine_error: "تعذّر على محرك باشت إتمام المكالمة الآن.",
  bad_request: "طلب غير صالح.",
  guards_missing: "ضمانات أمان المكالمة غير مكتملة الإعداد في المحرك، فلا تبدأ المكالمة.",
  guard_failed: "تعذّر تفعيل حماية المكالمة، فلم تبدأ. أعد المحاولة لاحقًا.",
  token_missing: "مفتاح الصوت المخصّص للمكالمات (للقراءة والتحدّث فقط) غير مضبوط في المحرك، فلا تبدأ المكالمة.",
};
export const CALL_ERROR_TEXT: Record<string, string> = {
  voice_call_unavailable: "المكالمة الفورية غير متاحة الآن.",
  busy: CALL_REASON_TEXT.busy, session_ended: CALL_REASON_TEXT.session_unknown, limit_reached: "بلغت حد المكالمات الفورية.",
  rate_limited: CALL_REASON_TEXT.per_minute, bad_request: CALL_REASON_TEXT.bad_request, too_large: "الطلب أكبر من الحد المسموح.",
  unauthorized: "يلزم فتح جلسة باشت أولًا.", forbidden: "غير مصرّح بهذا الطلب.", disabled: "محادثة باشت غير مفعّلة على الخادم.",
  unavailable: "تعذّر الوصول إلى محرك باشت الآن.", network: "انقطع الاتصال بالخادم.",
  mic_denied: "لم يُسمح باستخدام الميكروفون. اسمح به من إعدادات المتصفح ثم أعد المحاولة.",
  mic_missing: "لا يوجد ميكروفون متاح على هذا الجهاز.",
  unsupported: "هذا المتصفح لا يدعم المكالمات الفورية (WebRTC).",
  provider_rejected: "رفض مزوّد الصوت اللحظي بدء المكالمة.",
  connect_timeout: "تأخّر الاتصال بمزوّد الصوت اللحظي فأُلغيت المكالمة.",
  connection_lost: "انقطع اتصال المكالمة.",
};
export const callFailure = (code: string, reason?: string): CallFailure => ({
  code, ...(reason ? { reason } : {}),
  text: (reason && CALL_REASON_TEXT[reason]) || CALL_ERROR_TEXT[code] || CALL_ERROR_TEXT.unavailable,
  fallback: code !== "mic_denied" && code !== "mic_missing" && code !== "unauthorized" && code !== "forbidden",
});

// ── the app's own door (BFF) ─────────────────────────────────────────────────────────────────────────────────────────────────────
export type CallStart = { sessionId: string; clientSecret: string; offerUrl: string; offerHeaders?: Record<string, string>; model: string; voice: string; maxDurationSec: number; expiresAt?: number | string; /** the engine's hard end, epoch ms */ endsAt?: number };
/** The one place the SDP offer (and so the ephemeral secret) may go: https on the provider's own host. Anything else is refused (null). */
export function safeOfferUrl(v: unknown): URL | null {
  if (typeof v !== "string" || v.length > 300) return null;
  try {
    const u = new URL(v);
    return u.protocol === "https:" && u.hostname === "api.openai.com" && !u.username && !u.password && !u.port && !u.hash ? u : null;
  } catch { return null; }
}
export class CallError extends Error {
  constructor(public code: string, public reason?: string) { super(code); this.name = "CallError"; }
}
type Fetch = typeof fetch;
export function createVoiceCallApi(fetchImpl: Fetch = (...a) => fetch(...a)) {
  const post = async <T,>(path: string, body: unknown, init: RequestInit = {}): Promise<T> => {
    let res: Response;
    try {
      res = await fetchImpl(`/api/basht/voice-call/${path}`, { method: "POST", credentials: "same-origin", cache: "no-store", headers: { "content-type": "application/json" }, body: JSON.stringify(body), ...init });
    } catch { throw new CallError("network"); }
    let j: unknown = null;
    try { j = await res.json(); } catch { /* not JSON */ }
    if (!res.ok) {
      const o = (j && typeof j === "object" ? j : {}) as { error?: unknown; reason?: unknown };
      throw new CallError(typeof o.error === "string" ? o.error : "unavailable", typeof o.reason === "string" ? o.reason : undefined);
    }
    return j as T;
  };
  return {
    start: () => post<CallStart>("start", {}), // nothing about the call is the page's to choose: the engine fixes model, voice, language and limits
    /** The provider's consult question -> the real agent's answer text (what the provider then speaks). */
    tool: async (a: { sessionId: string; callId: string; args: Record<string, unknown> }, signal?: AbortSignal): Promise<string> => {
      const r = await post<{ result?: unknown }>("tool", { sessionId: a.sessionId, callId: a.callId, name: CONSULT_TOOL, args: a.args }, { signal });
      if (typeof r.result !== "string") throw new CallError("unavailable");
      return r.result;
    },
    /** `keepalive`: the page is going away (pagehide) — the request still completes. Never throws. */
    end: async (sessionId: string, opts: { keepalive?: boolean } = {}): Promise<void> => {
      try { await post("end", { sessionId }, opts.keepalive ? { keepalive: true } : {}); } catch { /* the engine's own duration cap ends it */ }
    },
  };
}
export type VoiceCallApi = ReturnType<typeof createVoiceCallApi>;

// ── the browser pieces (all injectable) ────────────────────────────────────────────────────────────────────────────────────────
export type DataChannelLike = {
  readyState: string; send: (data: string) => void; close: () => void;
  onopen: (() => void) | null; onmessage: ((e: { data: unknown }) => void) | null; onclose: (() => void) | null; onerror: (() => void) | null;
};
export type TrackLike = { enabled: boolean; stop: () => void };
export type StreamLike = { getTracks: () => TrackLike[]; getAudioTracks: () => TrackLike[] };
export type PcLike = {
  connectionState: string;
  createDataChannel: (label: string) => DataChannelLike;
  addTrack: (track: TrackLike, stream: StreamLike) => unknown;
  createOffer: () => Promise<{ type?: string; sdp?: string }>;
  setLocalDescription: (d: { type?: string; sdp?: string }) => Promise<void>;
  setRemoteDescription: (d: { type: "answer"; sdp: string }) => Promise<void>;
  close: () => void;
  ontrack: ((e: { streams: StreamLike[] }) => void) | null;
  onconnectionstatechange: (() => void) | null;
};
export type CallDeps = {
  api: Pick<VoiceCallApi, "start" | "tool" | "end">;
  /** Inside the tap. Rejects with a DOMException-like `{name}` (NotAllowedError / NotFoundError). */
  getMic: () => Promise<StreamLike>;
  createPc: () => PcLike;
  /** POST the offer SDP with the secret; resolves with the answer SDP. Must reject with a CallError. */
  exchangeSdp: (a: { model: string; secret: string; sdp: string; signal: AbortSignal; offerUrl?: string; offerHeaders?: Record<string, string> }) => Promise<string>;
  /** Plays the provider's audio; resolves false when the browser blocked it (autoplay). */
  playAudio: (stream: StreamLike | null) => Promise<boolean>;
  stopAudio: () => void;
  now: () => number;
  setInterval: (f: () => void, ms: number) => unknown; clearInterval: (h: unknown) => void;
  setTimeout: (f: () => void, ms: number) => unknown; clearTimeout: (h: unknown) => void;
  /** the audio-session owner (iOS): entered in the tap, left when the call ends */
  enterSession?: () => unknown; leaveSession?: (token: unknown) => void;
  supported?: () => boolean;
};
export const CONNECT_TIMEOUT_MS = 20_000;
export const DISCONNECT_GRACE_MS = 6_000;
export const WARN_BEFORE_END_MS = 30_000;
const MIN_CALL_MS = 10_000, END_SLACK_MS = 30_000;
export const MAX_LINES = 40, MAX_LINE_CHARS = 2000, MAX_ARGS_CHARS = 16_000;
/** What the provider is told when the app cannot get an answer from BASHT: honest, spoken, never invented. */
export const TOOL_FAILURE_OUTPUT = "تعذّر الوصول إلى باشت الآن، فلا أستطيع التأكد من هذه المعلومة. أخبر المستخدم بذلك بصراحة واقترح عليه إعادة المحاولة.";
export const TOOL_UNKNOWN_OUTPUT = "هذه الأداة غير متاحة في المكالمة.";

// ── the phase from the provider's events (pure) ────────────────────────────────────────────────────────────────────────────────
export type PhaseCtx = { phase: CallPhase; consulting: boolean };
/** Provider event type -> the phase it implies. `null` = no change. Only live phases move; connecting/ended/error/idle never do. */
export function phaseAfter(ctx: PhaseCtx, type: string): CallPhase | null {
  if (ctx.phase !== "listening" && ctx.phase !== "thinking" && ctx.phase !== "speaking") return null;
  switch (type) {
    case "input_audio_buffer.speech_started": return "listening";                  // the user talks (also over the provider: barge-in)
    case "input_audio_buffer.speech_stopped": return "thinking";
    case "response.created": return ctx.phase === "speaking" ? null : "thinking";
    case "output_audio_buffer.started": return "speaking";
    case "output_audio_buffer.stopped":
    case "output_audio_buffer.cleared": return ctx.consulting ? "thinking" : "listening";
    default: return null;
  }
}

const isObj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const str = (v: unknown, max = 500): string => (typeof v === "string" ? v.slice(0, max) : "");
const sid = (v: unknown): string => (typeof v === "string" && /^[A-Za-z0-9_.:-]{1,120}$/.test(v) ? v : "");

export function createVoiceCall(deps: CallDeps) {
  let view: CallView = INITIAL_VIEW;
  const subs = new Set<() => void>();
  const set = (patch: Partial<CallView>) => { view = { ...view, ...patch }; subs.forEach((f) => f()); };

  let pc: PcLike | null = null, dc: DataChannelLike | null = null, mic: StreamLike | null = null, remote: StreamLike | null = null;
  let sessionId = "", startedAt = 0, deadlineAt = 0, ticker: unknown = null, connectTimer: unknown = null, graceTimer: unknown = null, sessionToken: unknown = null;
  let begun = false, over = false, startAbort: AbortController | null = null;
  const toolAborts = new Set<AbortController>();
  const handled = new Set<string>();   // provider call ids already answered (the same call arrives in two events)
  let pendingTools = 0;
  let consulting = false;

  const live = () => view.phase === "listening" || view.phase === "thinking" || view.phase === "speaking";
  const sendEvent = (e: Record<string, unknown>): boolean => {
    try { if (dc && dc.readyState === "open") { dc.send(JSON.stringify(e)); return true; } } catch { /* closed meanwhile */ }
    return false;
  };
  const setPhase = (p: CallPhase) => { if (view.phase !== p && live()) set({ phase: p }); };

  function upsertLine(id: string, role: CallLine["role"], f: (old: CallLine | undefined) => Partial<CallLine>) {
    const i = view.lines.findIndex((l) => l.id === id && l.role === role);
    const old = i >= 0 ? view.lines[i] : undefined;
    const next: CallLine = { id, role, text: "", final: false, ...old, ...f(old) };
    next.text = next.text.slice(0, MAX_LINE_CHARS);
    const lines = i >= 0 ? view.lines.map((l, k) => (k === i ? next : l)) : [...view.lines, next];
    set({ lines: lines.slice(-MAX_LINES) });
  }

  async function runTool(callId: string, name: string, rawArgs: string) {
    if (handled.has(callId)) return;
    handled.add(callId);
    pendingTools++; consulting = true; set({ consulting: true });
    let output = TOOL_FAILURE_OUTPUT;
    const ctl = new AbortController(); toolAborts.add(ctl);
    try {
      if (name !== CONSULT_TOOL) output = TOOL_UNKNOWN_OUTPUT;   // never forwarded: only the one read-only consult exists
      else {
        let args: unknown = {};
        try { args = rawArgs ? JSON.parse(rawArgs) : {}; } catch { args = null; }
        if (!isObj(args) || rawArgs.length > MAX_ARGS_CHARS) output = TOOL_FAILURE_OUTPUT;
        else output = (await deps.api.tool({ sessionId, callId, args }, ctl.signal)) || TOOL_FAILURE_OUTPUT;
      }
    } catch (e) {
      // honest by design: the provider is told the truth (it could not reach BASHT) and says so; never a guess
      output = TOOL_FAILURE_OUTPUT;
      // the engine says the call is over (its deadline, a drop): hang up here too (peer connection, mic) instead of talking into nothing
      if (e instanceof CallError && e.code === "session_ended" && !over) void finish("error", callFailure("session_ended", e.reason));
    } finally { toolAborts.delete(ctl); }
    pendingTools = Math.max(0, pendingTools - 1);
    consulting = pendingTools > 0; if (!over) set({ consulting });
    if (over) return;
    sendEvent({ type: "conversation.item.create", item: { type: "function_call_output", call_id: callId, output } });
    sendEvent({ type: "response.create" });
  }

  function onProviderEvent(raw: unknown) {
    if (over || typeof raw !== "string" || raw.length > 256 * 1024) return;
    let ev: unknown;
    try { ev = JSON.parse(raw); } catch { return; }
    if (!isObj(ev) || typeof ev.type !== "string") return;
    const type = ev.type;
    const next = phaseAfter({ phase: view.phase, consulting }, type);
    if (next) setPhase(next);

    if (type === "input_audio_buffer.committed") { const id = sid(ev.item_id); if (id) upsertLine(id, "user", () => ({})); return; }
    if (type === "conversation.item.input_audio_transcription.completed") {
      const id = sid(ev.item_id), t = str(ev.transcript, MAX_LINE_CHARS).trim();
      if (id && t) upsertLine(id, "user", () => ({ text: t, final: true }));
      return;
    }
    if (OUT_DELTA.has(type)) { const id = sid(ev.item_id); if (id) upsertLine(id, "assistant", (o) => ({ text: (o?.text ?? "") + str(ev.delta, 400), final: false })); return; }
    if (OUT_DONE.has(type)) { const id = sid(ev.item_id), t = str(ev.transcript, MAX_LINE_CHARS).trim(); if (id) upsertLine(id, "assistant", (o) => ({ text: t || o?.text || "", final: true })); return; }
    if (type === "response.function_call_arguments.done") {
      const id = sid(ev.call_id);
      if (id) void runTool(id, str(ev.name, 80), typeof ev.arguments === "string" ? ev.arguments : "");
      return;
    }
    if (type === "response.done") {
      const out = isObj(ev.response) && Array.isArray(ev.response.output) ? ev.response.output : [];
      for (const it of out) {
        if (isObj(it) && it.type === "function_call") { const id = sid(it.call_id); if (id) void runTool(id, str(it.name, 80), typeof it.arguments === "string" ? it.arguments : ""); }
      }
      // a reply that ended without audio (a tool turn, or an empty one): back to listening unless a consult is running
      if (view.phase === "thinking" && !consulting && !out.some((it) => isObj(it) && it.type === "function_call")) set({ phase: "listening" });
      return;
    }
    if (type === "error") {
      // provider text never reaches the screen; the call goes on (a failed consult already reports itself honestly)
      set({ notice: "حدث خطأ عابر في الاتصال الصوتي." });
      return;
    }
  }

  function cleanup() {
    for (const h of [ticker, connectTimer, graceTimer]) { try { deps.clearInterval(h); deps.clearTimeout(h); } catch { /* ignore */ } }
    ticker = connectTimer = graceTimer = null;
    toolAborts.forEach((c) => c.abort()); toolAborts.clear();
    startAbort?.abort(); startAbort = null;
    if (dc) { dc.onopen = dc.onmessage = dc.onclose = dc.onerror = null; try { dc.close(); } catch { /* closed */ } }
    if (pc) { pc.ontrack = null; pc.onconnectionstatechange = null; try { pc.close(); } catch { /* closed */ } }
    for (const t of mic?.getTracks() ?? []) { try { t.stop(); } catch { /* ended */ } }
    try { deps.stopAudio(); } catch { /* ignore */ }
    if (deps.leaveSession && sessionToken !== null) { try { deps.leaveSession(sessionToken); } catch { /* ignore */ } }
    pc = null; dc = null; mic = null; remote = null; sessionToken = null;
  }

  /** Ends the call (idempotent). The engine is told (frees the one slot); `failure` makes it an error screen instead of «انتهت المكالمة». */
  async function finish(by: EndReason, failure: CallFailure | null, opts: { keepalive?: boolean } = {}) {
    if (over) return;
    over = true;
    const id = sessionId;
    cleanup();
    set({ phase: failure ? "error" : "ended", endedBy: by, error: failure, consulting: false, nearLimit: false, audioBlocked: false });
    if (id) await deps.api.end(id, opts);
  }

  return {
    get: () => view,
    subscribe(f: () => void) { subs.add(f); return () => { subs.delete(f); }; },

    /** Call INSIDE the tap (the microphone permission and the audio session need it). One call per object; a new call = a new object. */
    async start(): Promise<void> {
      if (begun) return;
      begun = true; over = false;
      if (deps.supported && !deps.supported()) { over = true; set({ phase: "error", error: callFailure("unsupported") }); return; }
      set({ ...INITIAL_VIEW, phase: "connecting" });
      try { sessionToken = deps.enterSession?.() ?? null; } catch { sessionToken = null; }
      // 1) the microphone FIRST (a permission prompt can take long; the secret lives only 60 s and is not requested yet)
      let late: StreamLike;
      try { late = await deps.getMic(); }
      catch (e) {
        if (over) return; // cancelled meanwhile: finish() already cleaned this call up, and nothing here may touch a newer call's shared audio
        const name = isObj(e) ? String(e.name ?? "") : "";
        over = true; cleanup();
        set({ phase: "error", error: callFailure(name === "NotFoundError" || name === "OverconstrainedError" ? "mic_missing" : "mic_denied") });
        return;
      }
      if (over) { // cancelled while the permission prompt / device was pending: release ONLY this stream (never the shared playback of a newer call)
        for (const t of late.getTracks()) { try { t.stop(); } catch { /* ended */ } }
        return;
      }
      mic = late;
      // 2) the engine issues the one-shot secret
      let secret = "";
      let model = "";
      let offerUrl: string | undefined;
      let offerHeaders: Record<string, string> | undefined;
      let maxMs = 0;
      try {
        const s = await deps.api.start();
        secret = s.clientSecret; model = s.model; sessionId = s.sessionId; maxMs = s.maxDurationSec * 1000; offerUrl = s.offerUrl; offerHeaders = s.offerHeaders;
        // the hang-up time is fixed HERE (not when the data channel opens, up to 20 s later): the engine's `endsAt` when it is plausible, never later than maxDurationSec from now
        const got = deps.now();
        deadlineAt = got + maxMs;
        if (typeof s.endsAt === "number" && Number.isFinite(s.endsAt)) {
          const left = s.endsAt - got;
          if (left >= MIN_CALL_MS && left <= maxMs + END_SLACK_MS) deadlineAt = Math.min(deadlineAt, s.endsAt); // a skewed clock cannot end the call at once
        }
      } catch (e) {
        if (over) return;
        over = true; cleanup();
        const ce = e instanceof CallError ? e : new CallError("unavailable");
        set({ phase: "error", error: callFailure(ce.code, ce.reason) });
        return;
      }
      if (over) { secret = ""; await deps.api.end(sessionId); return; }
      set({ maxMs: deadlineAt - deps.now() });
      // 3) the WebRTC call to the provider
      startAbort = new AbortController();
      try {
        pc = deps.createPc();
        pc.ontrack = (e) => {
          remote = e.streams[0] ?? null;
          void deps.playAudio(remote).then((ok) => { if (!over) set({ audioBlocked: !ok }); }, () => { if (!over) set({ audioBlocked: true }); });
        };
        pc.onconnectionstatechange = () => {
          const st = pc?.connectionState;
          if (over || !st) return;
          if (st === "failed" || st === "closed") void finish("network", callFailure("connection_lost"));
          else if (st === "disconnected") { graceTimer ??= deps.setTimeout(() => { graceTimer = null; if (pc?.connectionState === "disconnected") void finish("network", callFailure("connection_lost")); }, DISCONNECT_GRACE_MS); }
          else if (st === "connected" && graceTimer !== null) { deps.clearTimeout(graceTimer); graceTimer = null; }
        };
        dc = pc.createDataChannel("oai-events");
        dc.onmessage = (e) => onProviderEvent(e.data);
        dc.onclose = () => { if (!over && live()) void finish("network", callFailure("connection_lost")); };
        for (const t of mic.getAudioTracks()) pc.addTrack(t, mic);
        const opened = new Promise<void>((resolve, reject) => {
          dc!.onopen = () => resolve();
          dc!.onerror = () => reject(new CallError("connection_lost"));
        });
        // ONE deadline for the WHOLE connection (offer, the provider's SDP request, the answer, the data channel): a stalled SDP request must
        // end the call too. The failure path below aborts that request, stops the mic, closes the peer connection and ends the engine session.
        const deadline = new Promise<never>((_, reject) => { connectTimer = deps.setTimeout(() => reject(new CallError("connect_timeout")), CONNECT_TIMEOUT_MS); });
        const sequence = (async () => {
          const offer = await pc!.createOffer();
          await pc!.setLocalDescription(offer);
          const answer = await deps.exchangeSdp({ model, secret, sdp: offer.sdp ?? "", signal: startAbort!.signal, offerUrl, offerHeaders });
          secret = ""; // used once; gone
          if (over) return;
          await pc!.setRemoteDescription({ type: "answer", sdp: answer });
          await opened;
        })();
        opened.catch(() => {}); sequence.catch(() => {}); deadline.catch(() => {}); // the race below is the one place these are handled
        await Promise.race([sequence, deadline]);
        if (over) return;
        deps.clearTimeout(connectTimer); connectTimer = null;
      } catch (e) {
        secret = "";
        if (over) return;
        const ce = e instanceof CallError ? e : new CallError("provider_rejected");
        await finish("error", callFailure(ce.code, ce.reason));
        return;
      }
      // 4) live
      startedAt = deps.now();
      set({ phase: "listening", elapsedMs: 0, maxMs: Math.max(0, deadlineAt - startedAt) });
      ticker = deps.setInterval(() => {
        if (over) return;
        const t = deps.now(), elapsed = t - startedAt, left = deadlineAt - t;
        set({ elapsedMs: elapsed, nearLimit: left <= WARN_BEFORE_END_MS });
        if (left <= 0) void finish("limit", null);
      }, 1000);
    },

    /** The end button / closing the screen / the pagehide. */
    end: (by: EndReason = "user", opts: { keepalive?: boolean } = {}) => finish(by, null, opts),
    setMuted(m: boolean) {
      for (const t of mic?.getAudioTracks() ?? []) t.enabled = !m;
      set({ muted: m });
    },
    /** One tap after the browser blocked the audio. */
    async resumeAudio() { const ok = await deps.playAudio(remote).catch(() => false); if (!over) set({ audioBlocked: !ok }); },
    /** a tiny helper for the screen */
    timer: () => `${clock(view.elapsedMs)}${view.maxMs ? " / " + clock(view.maxMs) : ""}`,
  };
}
export type VoiceCall = ReturnType<typeof createVoiceCall>;

// ── the real browser ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
/** The OpenAI Realtime SDP exchange: the ephemeral secret goes in ONE Authorization header, to this one host, once. */
export async function exchangeSdpWithProvider(a: { model: string; secret: string; sdp: string; signal: AbortSignal; offerUrl?: string; offerHeaders?: Record<string, string> }, fetchImpl: Fetch = (...x) => fetch(...x)): Promise<string> {
  // the engine names the URL; this page still sends the secret ONLY to the provider's own host (a foreign URL is refused before any request)
  const url = a.offerUrl === undefined ? safeOfferUrl(REALTIME_CALLS_URL) : safeOfferUrl(a.offerUrl);
  if (!url) throw new CallError("provider_rejected");
  url.searchParams.set("model", a.model);
  const extra: Record<string, string> = {};
  for (const [k, v] of Object.entries(a.offerHeaders ?? {})) if (k.toLowerCase() === "openai-beta" && typeof v === "string" && /^[\x20-\x7e]{1,200}$/.test(v)) extra[k] = v;
  let res: Response;
  try {
    res = await fetchImpl(url.href, {
      method: "POST", body: a.sdp, signal: a.signal, credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer",
      headers: { ...extra, Authorization: `Bearer ${a.secret}`, "Content-Type": "application/sdp" },
    });
  } catch { throw new CallError("provider_rejected"); }
  if (!res.ok) { await res.body?.cancel().catch(() => {}); throw new CallError("provider_rejected"); } // the provider's text is never read
  const sdp = await res.text().catch(() => "");
  if (!sdp.startsWith("v=")) throw new CallError("provider_rejected");
  return sdp;
}

export function browserCallDeps(api: Pick<VoiceCallApi, "start" | "tool" | "end"> = createVoiceCallApi(), audio?: () => HTMLAudioElement | null): CallDeps {
  return {
    api,
    supported: () => typeof RTCPeerConnection !== "undefined" && !!navigator.mediaDevices?.getUserMedia,
    getMic: () => navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } }) as unknown as Promise<StreamLike>,
    createPc: () => new RTCPeerConnection() as unknown as PcLike,
    exchangeSdp: (a) => exchangeSdpWithProvider(a),
    playAudio: async (stream) => {
      const el = audio?.();
      if (!el || !stream) return false;
      el.srcObject = stream as unknown as MediaStream;
      try { await el.play(); return true; } catch { return false; }
    },
    stopAudio: () => { const el = audio?.(); if (el) { try { el.pause(); } catch { /* ignore */ } el.srcObject = null; } },
    now: Date.now,
    setInterval: (f, ms) => setInterval(f, ms), clearInterval: (h) => clearInterval(h as ReturnType<typeof setInterval>),
    setTimeout: (f, ms) => setTimeout(f, ms), clearTimeout: (h) => clearTimeout(h as ReturnType<typeof setTimeout>),
  };
}

/** Arabic label of each live phase (the screen's headline). */
export const CALL_PHASE_TEXT: Record<CallPhase, { title: string; sub: string }> = {
  idle: { title: "مكالمة فورية مع باشت", sub: "اضغط «ابدأ المكالمة» وتحدّث بشكل طبيعي. يمكنك مقاطعته في أي لحظة." },
  connecting: { title: "يتصل…", sub: "يُفتح الميكروفون ثم يُنشأ اتصال مباشر بمزوّد الصوت. لم يبدأ التسجيل بعد." },
  listening: { title: "يستمع…", sub: "تحدّث بالعربية. يمكنك مقاطعة باشت بالكلام." },
  thinking: { title: "يفكّر…", sub: "يعالج كلامك." },
  speaking: { title: "يتحدّث…", sub: "ابدأ الكلام لمقاطعته." },
  ended: { title: "انتهت المكالمة", sub: "لا يُحفظ الصوت. ما قيل يبقى هنا حتى تغادر الشاشة فقط." },
  error: { title: "توقّفت المكالمة", sub: "" },
};
export const CONSULT_TEXT = { title: "يتحقق من بيانات عملك…", sub: "يستشير باشت الحقيقي (قراءة فقط). قد يستغرق بضع ثوانٍ." };
export const callText = (v: Pick<CallView, "phase" | "consulting" | "error">) =>
  v.phase === "error" && v.error ? { title: CALL_PHASE_TEXT.error.title, sub: v.error.text } : v.consulting && (v.phase === "thinking" || v.phase === "listening") ? CONSULT_TEXT : CALL_PHASE_TEXT[v.phase];
/** The honest footer: what this call is and is not. */
export const CALL_NOTE = "مكالمة لحظية بصوت «سيدار» من OpenAI — ليست صوت باشت المعتمد. للمعلومات والأوامر يستشير باشت الحقيقي (قراءة فقط)؛ الموافقات والتنفيذ يبقيان كتابةً في المحادثة.";
