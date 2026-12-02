"use client";
/**
 * The live conversation with BASHT (the engine) inside the app's single chat — BASHT Core C2 + C4, used by features/chat/chat-screen.
 *
 * - Writes go only to the app's own engine session (`app:owner`); the owner's other engine conversations are read-only.
 * - A turn runs on the server: this hook polls its text, survives leaving the screen (module-scope run) and never runs two pollers.
 * - Nothing here ever pretends a message reached BASHT: `send` resolves only after the engine accepted the turn.
 */
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { bashtClient, BashtError, bashtErrorText, isDefiniteRefusal, type BashtMessage, type BashtSession, type BashtStep } from "@/lib/basht-client";
import type { PreparedImage } from "@/lib/image-prep";
import type { SentFile } from "@/lib/file-upload";
import { turnPreviews } from "@/lib/composer-photos";
import { localAttachments, sendWithLocalCopy, toStoredImage } from "@/lib/local-attachments";
import { turnOutcome } from "@/lib/turn-outcome";
import { refreshInto } from "@/lib/history-reload";
import { dropPending, LEGACY_TID, neverReserved, newClientMsgId, outcomeOf, putPending, retryFor, sendWithRetry, stopTargetFor, stripWebchatMarkup, threadErrorText,
  ThreadError, threadSlots, STATE_TTL_MS, threadsClient, type PendingSend, type SendOutcome, type ThreadActiveRun, type ThreadSlots, type ThreadsClient } from "@/lib/basht-threads";

const urlsOf = (t: { images: PreparedImage[] } | null) => (t ? t.images.map((i) => i.previewUrl) : []);
import { setAgentPhase } from "@/lib/agent-activity";

export const APP_SESSION_KEY = "agent:main:app:owner";
const POLL_MS = 1200;
/** B5 (F1): the pollers' pause between two reads; «إيقاف» wakes it, so the stopped run is read at once instead of after POLL_MS. */
const sleepers = new Set<() => void>();
export function pollPause(ms: number): Promise<void> {
  return new Promise((resolve) => {
    const done = () => { clearTimeout(t); sleepers.delete(done); resolve(); };
    const t = setTimeout(done, ms);
    sleepers.add(done);
  });
}
/** Ends every pause now (the next read happens at once). */
export function wakePoll(): void { for (const f of [...sleepers]) f(); }

// The run in flight survives client-side navigation (module scope, never persisted). Only ONE polling loop may exist:
// each new loop (or leaving the conversation / the screen) bumps the generation and the older loop exits.
type ActiveRun = { id: string; prompt: string; at: number; images?: LiveImage[] };
let activeRun: ActiveRun | null = null;
let pollGen = 0;
/** Who waits for a turn to end (the live voice session speaks the reply): resolved by the poller with the final text. */
export type RunEnd = { status: "done" | "error" | "stopped" | "lost"; text: string };
const waiters = new Map<string, (r: RunEnd) => void>();
const ended = new Map<string, RunEnd>(); // a turn that ended before anyone waited for it (last few only)
const settle = (id: string, r: RunEnd) => {
  const w = waiters.get(id);
  if (w) { waiters.delete(id); w(r); return; }
  ended.set(id, r); while (ended.size > 5) ended.delete(ended.keys().next().value!);
};
/** B1 Retry: the last owner turn that failed or was stopped (text + its photos, in memory only). */
let lastTurn: { text: string; images: PreparedImage[]; clientMsgId?: string } | null = null;

export type BashtGate = "checking" | "disabled" | "locked" | "open";
/** `blob`: the same bytes that were sent (the viewer shares/downloads them without fetching a blob: URL). */
export type LiveImage = { name: string; previewUrl: string; blob?: Blob };
export type BashtLive = { prompt: string; text: string; at: number; images?: LiveImage[]; steps?: BashtStep[]; runId?: string;
  /** B7: the documents that went with the owner's turn (shown on the live bubble until the history has the row). */
  files?: SentFile[] };
/** Where older rows come from: an `earlier` cursor (also across «محادثة جديدة») or the engine's offset paging. */
type Older = { before: string } | { offset: number } | null;
const olderOf = (p: { earlier: string | null; hasMore: boolean; nextOffset: number | null }): Older =>
  p.earlier ? { before: p.earlier } : p.hasMore && p.nextOffset !== null ? { offset: p.nextOffset } : null;
/** An older page may land only while the cursor it was requested with is still the view's cursor (same value). */
export const sameOlder = (a: Older, b: Older) => JSON.stringify(a) === JSON.stringify(b);
const rowKey = (m: BashtMessage) => m.id ?? `${m.role}:${m.at}:${m.text.slice(0, 40)}`;
export const mergeRows = (a: BashtMessage[], b: BashtMessage[]) => {
  const seen = new Set<string>(); const out: BashtMessage[] = [];
  for (const m of [...a, ...b]) { const k = rowKey(m); if (seen.has(k)) continue; seen.add(k); out.push(m); }
  return out;
};
/**
 * After a refresh, the newest page moved forward (a turn added rows): rows of the previous newest page that are no longer in it
 * sit between the earlier rows already paged in and the new page — keep them there, so nothing loaded disappears. Without
 * earlier rows paged in, the page's own cursor still reaches them, so nothing is kept.
 */
/**
 * Earlier rows after loading the newest page. From a search window (turn completion, refresh, «العودة إلى الأحدث») the
 * anchored state is reset entirely — the window and its earlier pages belong to another place in the conversation — and only
 * the newest page is shown (its own cursor reaches everything older). From the newest page, rows that slid off are kept.
 */
export function rowsAfterLoad(windowed: boolean, olderRows: BashtMessage[], prevLatest: BashtMessage[] | null, nextLatest: BashtMessage[]):
  { olderRows: BashtMessage[]; leftWindow: boolean } {
  if (windowed) return { olderRows: olderRows.length ? [] : olderRows, leftWindow: true };
  return { olderRows: reconcileOlder(olderRows, prevLatest, nextLatest), leftWindow: false };
}

export function reconcileOlder(olderRows: BashtMessage[], prevLatest: BashtMessage[] | null, nextLatest: BashtMessage[]): BashtMessage[] {
  if (!olderRows.length || !prevLatest?.length) return olderRows;
  const next = new Set(nextLatest.map(rowKey));
  const dropped = prevLatest.filter((m) => !next.has(rowKey(m)));
  return dropped.length ? mergeRows(olderRows, dropped) : olderRows;
}
const errText = (e: unknown) => (e instanceof BashtError ? e.message : bashtErrorText("unavailable"));

/** `enabled` = the server says the BASHT chat is configured (/api/health features.basht_chat). `key` = engine conversation on screen. */
export function useBashtConversation(enabled: boolean, key: string | null) {
  const [gate, setGate] = useState<BashtGate>("checking");
  const [sessions, setSessions] = useState<BashtSession[]>([]);
  const [messages, setMessages] = useState<BashtMessage[] | null>(null);
  const [live, setLive] = useState<BashtLive | null>(null);
  const [error, setError] = useState("");
  /** The history itself could not be read (review I-C): only load()'s failure sets it — never a refused stop, send or poll. */
  const [loadError, setLoadError] = useState(false);
  // B1: rows paged in above the newest page (kept across refreshes), where the next older page comes from, a search-hit window
  const [olderRows, setOlderRows] = useState<BashtMessage[]>([]);
  const [older, setOlderState] = useState<Older>(null);
  const olderRef = useRef<Older>(null); // the cursor now in force, for responses that arrive later
  const setOlder = useCallback((o: Older) => { olderRef.current = o; setOlderState(o); }, []);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [focusId, setFocusId] = useState<string | null>(null);
  // every deliberate focus request (a search pick, an earlier page) gets its own number: picking the same hit again scrolls again
  const [focusReq, setFocusReq] = useState(0);
  const requestFocus = useCallback((id: string) => { setFocusId(id); setFocusReq((n) => n + 1); }, []);
  const [windowed, setWindowed] = useState(false);
  const [failedTurn, setFailedTurn] = useState<{ text: string; images: number } | null>(lastTurn ? { text: lastTurn.text, images: lastTurn.images.length } : null);
  const [resetting, setResetting] = useState(false);
  const olderRowsRef = useRef<BashtMessage[]>([]);
  olderRowsRef.current = olderRows;
  const messagesRef = useRef<BashtMessage[] | null>(null);
  messagesRef.current = messages;
  const keyRef = useRef(key);
  keyRef.current = key;
  const loadGen = useRef(0);
  const jumpGen = useRef(0); // the latest search-hit pick: an earlier pick's window never lands after it
  // B1: which history VIEW is on screen. Opening a conversation, «العودة إلى الأحدث» / refresh, «محادثة جديدة» and a search
  // window each start a new view; an older page requested for an abandoned view is dropped when it arrives.
  const viewGen = useRef(0);
  const windowedRef = useRef(false); // a search window (not the newest page) is on screen

  // Only the latest load for the conversation still on screen may write: a slower, older response is dropped.
  const load = useCallback(async (k: string, keepError = false) => {
    const gen = ++loadGen.current;
    const current = () => gen === loadGen.current && keyRef.current === k;
    try {
      const [list, page] = await Promise.all([bashtClient.sessions(), bashtClient.historyPage(k)]);
      if (!current()) return;
      const next = rowsAfterLoad(windowedRef.current, olderRowsRef.current, messagesRef.current, page.messages);
      if (next.leftWindow) { windowedRef.current = false; viewGen.current++; setFocusId(null); }
      if (next.olderRows !== olderRowsRef.current) { olderRowsRef.current = next.olderRows; setOlderRows(next.olderRows); }
      setSessions(list); setMessages(page.messages); setWindowed(false);
      // older rows already paged in stay above; the cursor continues from them, else from this page
      if (!olderRowsRef.current.length) setOlder(olderOf(page));
      setLoadError(false);
      if (!keepError) setError("");
    } catch (e) {
      if (!current()) return;
      if (e instanceof BashtError && e.code === "unauthorized") setGate("locked");
      setMessages((m) => m ?? []); setError(errText(e)); setLoadError(true);
    }
  }, [setOlder]);

  const poll = useCallback(async (run: ActiveRun) => {
    const gen = ++pollGen;
    const mine = () => gen === pollGen && activeRun?.id === run.id;
    setLive({ prompt: run.prompt, text: "", at: run.at, images: run.images, runId: run.id });
    // the finished turn belongs to the App session: refresh it only if that is still the conversation on screen
    // the live bubble stays until the refreshed history is on screen, so the reply never blinks out in between
    const finish = async () => { if (keyRef.current === APP_SESSION_KEY) await load(APP_SESSION_KEY, true); setLive(null); };
    let first = true;
    while (mine()) {
      try {
        const r = await bashtClient.run(run.id);
        if (!mine()) return;
        if (first && r.text) { first = false; setAgentPhase("responding"); }
        setLive({ prompt: run.prompt, text: r.text, at: run.at, images: run.images, steps: r.steps ?? [], runId: run.id });
        if (r.status !== "running") {
          activeRun = null;
          // a finished turn needs its photo previews no more (its bubble is replaced by the engine's copy below); a failed or
          // stopped one keeps them for «إعادة المحاولة»; a rate limit keeps nothing (a resend would only hit the limit again)
          const out = turnOutcome(r, lastTurn);
          const finished = out.finished;
          lastTurn = out.nextLastTurn;
          setFailedTurn(out.failed ? { text: out.failed.text, images: out.failed.images.length } : null);
          localAttachments().markDone(run.id, r.status === "done" ? "done" : r.status === "stopped" ? "stopped" : "error"); // how the turn ended decides what a text match may do
          settle(run.id, { status: r.status, text: out.endText });
          setAgentPhase(r.status === "done" ? "replied" : r.status === "stopped" ? "stopped" : "reply_failed");
          if (out.error) setError(out.error);
          await finish();
          if (finished) turnPreviews.release(urlsOf(finished));
          return;
        }
      } catch (e) {
        if (!mine()) return;
        if (e instanceof BashtError && e.code === "not_found") { activeRun = null; settle(run.id, { status: "lost", text: "" }); await finish(); return; }
        // session expired / code rotated: back to the unlock form; activeRun is kept, so the reply resumes after unlocking
        if (e instanceof BashtError && e.code === "unauthorized") { setLive(null); setGate("locked"); return; }
        setError(errText(e));
      }
      await pollPause(POLL_MS);
    }
  }, [load]);

  useEffect(() => {
    if (!enabled) { setGate("disabled"); return; }
    let alive = true;
    void bashtClient.status().then((s) => { if (alive) setGate(!s.enabled ? "disabled" : s.authenticated ? "open" : "locked"); });
    return () => { alive = false; };
  }, [enabled]);

  useEffect(() => {
    if (gate !== "open" || !key) return;
    messagesRef.current = null; olderRowsRef.current = []; // a new conversation on screen: nothing to reconcile with
    viewGen.current++;
    windowedRef.current = false;
    setMessages(null); setOlderRows([]); setOlder(null); setFocusId(null); setWindowed(false); setLoadError(false);
    void load(key);
    if (activeRun && key === APP_SESSION_KEY) void poll(activeRun);
    else setLive(null);
    return () => { pollGen++; }; // leaving the App conversation or the screen stops this consumer; the turn keeps running server-side
  }, [gate, key, load, poll, setOlder]);

  /** After the unified owner sign-in (A1): the session cookie is set, so the gate is re-read from the server — never assumed. */
  const recheck = useCallback(async () => {
    const s = await bashtClient.status();
    setGate(!s.enabled ? "disabled" : s.authenticated ? "open" : "locked");
    if (s.authenticated) setError("");
  }, []);

  const unlock = useCallback(async (code: string) => {
    const ok = await bashtClient.unlock(code);
    if (ok) { setError(""); setGate("open"); }
    return ok;
  }, []);

  /** Starts one owner turn and returns its run id. Throws BashtError (Arabic message) if the engine did not accept it — the caller
   *  keeps the draft. B2: `images` (already downscaled, EXIF-free) ride on the same turn. */
  const send = useCallback(async (text: string, images: PreparedImage[] = [], opts: { supersedes?: string | null; tid?: string | null } = {}) => { // (`tid`: thread hook only)
    // R5: the photos stay on this device too (IndexedDB; memory-only where that is unavailable) so the message keeps its picture
    // after the history reloads (lib/local-attachments: registered before the request, forgotten if the engine refuses the turn).
    const stored = images.map(toStoredImage);
    let clientMsgId: string | undefined;
    try {
      let id: string;
      if (images.length) {
        const sent = await sendWithLocalCopy(localAttachments(), { text, images: stored, supersedes: opts.supersedes, isRefusal: isDefiniteRefusal,
          post: () => bashtClient.sendMedia(text, images.map((i) => ({ mime: i.mime, data: i.data }))) });
        id = sent.runId; clientMsgId = sent.clientMsgId;
      } else id = await bashtClient.send(text);
      setError(""); setFailedTurn(null); setFocusId(null);
      setAgentPhase("thinking");
      const prev = lastTurn;
      lastTurn = { text, images, clientMsgId };
      turnPreviews.adopt(urlsOf(lastTurn));
      if (prev) turnPreviews.release(urlsOf(prev), urlsOf(lastTurn)); // a newer turn replaced it (a retry keeps the same photos)
      activeRun = { id, prompt: text, at: Date.now(), images: images.map((i, k) => ({ name: i.name, previewUrl: i.previewUrl, blob: stored[k]?.blob })) };
      void poll(activeRun);
      return id;
    } catch (e) {
      if (e instanceof BashtError && e.code === "unauthorized") setGate("locked");
      throw e instanceof BashtError ? e : new BashtError("unavailable");
    }
  }, [poll]);

  /** Resolves when that turn has ended (its final text), as the poller sees it. Gives up after the engine's own turn limit. */
  const waitRun = useCallback((id: string) => new Promise<RunEnd>((resolve) => {
    const done = ended.get(id);
    if (done) { ended.delete(id); resolve(done); return; }
    const t = setTimeout(() => settle(id, { status: "lost", text: "" }), 15 * 60_000);
    waiters.set(id, (r) => { clearTimeout(t); resolve(r); });
  }), []);

  /** «إيقاف»: true once the engine took the request (or nothing runs); false when it failed — the button must let the owner retry. */
  const stop = useCallback(async (): Promise<boolean> => { if (activeRun) { try { await bashtClient.stop(activeRun.id); wakePoll(); } catch (e) { setError(errText(e)); return false; } } return true; }, []);
  // the old cursor goes too: «عرض الرسائل السابقة» waits for the refreshed page's own cursor (a request on the discarded one
  // would land rows before a gap that paging can never fill)
  const refresh = useCallback(() => { if (keyRef.current) { viewGen.current++; olderRowsRef.current = []; setOlderRows([]); setOlder(null); setFocusId(null); void load(keyRef.current); } }, [load, setOlder]);

  /** B1 Retry: re-sends the last failed/stopped owner turn through the same send path (same text, same photos). */
  const retry = useCallback(async () => {
    const t = lastTurn;
    if (!t || activeRun) return;
    try { await send(t.text, t.images, { supersedes: t.clientMsgId }); } catch (e) { setError(errText(e)); }
  }, [send]);

  /** B1 «محادثة جديدة»: the engine starts a fresh context for the app conversation; every earlier message stays readable. */
  const newConversation = useCallback(async (): Promise<string | null> => {
    if (activeRun) return bashtErrorText("busy");
    setResetting(true);
    try {
      await bashtClient.newConversation();
      turnPreviews.release(urlsOf(lastTurn)); lastTurn = null; setFailedTurn(null);
      // only the app conversation was reset: another conversation on screen keeps its history, earlier rows and cursor
      if (keyRef.current === APP_SESSION_KEY) {
        viewGen.current++; olderRowsRef.current = []; setOlderRows([]); setOlder(null); setFocusId(null);
        await load(APP_SESSION_KEY);
      }
      return null;
    } catch (e) {
      if (e instanceof BashtError && e.code === "unauthorized") setGate("locked");
      return errText(e);
    } finally { setResetting(false); }
  }, [load, setOlder]);

  /** B1: the next older page (offset paging, then across «محادثة جديدة»); keeps the reading position on the first old row. */
  const loadEarlier = useCallback(async () => {
    const k = keyRef.current;
    if (!k || !older || loadingOlder) return;
    const view = viewGen.current;
    const cursor = older;
    setLoadingOlder(true);
    try {
      const page = await bashtClient.historyPage(k, cursor);
      // the view it belonged to was left meanwhile, or its cursor was replaced (a refresh, a newer page): dropped
      if (keyRef.current !== k || view !== viewGen.current || !sameOlder(cursor, olderRef.current)) return;
      // B5 (A12): the reading position is kept by the message list's anchor (features/chat/message-list), not by focusing the first
      // older row (that centred it, so the reading jumped); a search hit is the only focus request left
      setOlderRows((o) => mergeRows(page.messages, o));
      setOlder(olderOf(page));
    } catch (e) { setError(errText(e)); } finally { setLoadingOlder(false); }
  }, [older, loadingOlder, setOlder]);

  /** B1 search hit: the message itself if it is on screen, else a window around it (read-only until «العودة إلى الأحدث»). */
  const jumpTo = useCallback(async (messageId: string) => {
    const k = keyRef.current;
    if (!k) return;
    const pick = ++jumpGen.current; // a hit picked later (even one already on screen) supersedes this one
    if ([...olderRows, ...(messages ?? [])].some((m) => m.id === messageId)) { requestFocus(messageId); return; }
    const gen = ++loadGen.current; // a plain load still in flight for this conversation must not replace the window
    viewGen.current++; // nor may an older page requested for the previous view land in this window
    try {
      const page = await bashtClient.historyPage(k, { around: messageId });
      if (keyRef.current !== k || gen !== loadGen.current || pick !== jumpGen.current) return;
      viewGen.current++; // an older page requested while this window loaded belongs to the previous view: it is dropped
      olderRowsRef.current = []; windowedRef.current = true;
      setMessages(page.messages); setOlderRows([]); setOlder(olderOf(page)); setWindowed(true); requestFocus(messageId);
    } catch (e) { setError(errText(e)); }
  }, [olderRows, messages, setOlder, requestFocus]);
  /**
   * A picture's «إعادة المحاولة»: refreshes the affected MESSAGE wherever it lives (newest page, search window, rows paged in through
   * «عرض الرسائل السابقة») by replacing only its media metadata (lib/history-reload). The view never changes: window, focus, cursor
   * and paged-in extent stay. A row without an engine id (or a pending bubble) falls back to the ordinary newest-page load, but only
   * when no search window is open (it would leave the window).
   */
  const refreshMedia = useCallback(async (messageId?: string | null) => {
    const k = keyRef.current;
    if (!k) return;
    try {
      const out = await refreshInto({ id: messageId, fetchAround: (id) => bashtClient.historyPage(k, { around: id }),
        startedAt: loadGen.current, now: () => (keyRef.current === k ? loadGen.current : -1), // a load meanwhile (or another conversation) carries newer data
        setMessages, setOlderRows });
      if (out === "no-id" && !windowedRef.current) void load(k, true);
    } catch (e) { if (keyRef.current === k) setError(errText(e)); }
  }, [load]);
  const backToLatest = useCallback(() => { setFocusId(null); refresh(); }, [refresh]);

  // one array per real change of the history: a new array on every render would re-run the screen's scroll effect (e.g. on each
  // keystroke) and pull the owner back to the focused message while reading elsewhere
  const shown = useMemo(() => (messages === null ? null : olderRows.length ? mergeRows(olderRows, messages) : messages), [olderRows, messages]);
  return { gate, sessions, messages: shown, live, error, loadError, unlock, recheck, send, waitRun, stop, refresh,
    retry, failedTurn, newConversation, resetting, loadEarlier, hasEarlier: older !== null, loadingOlder, jumpTo, focusId, focusReq, setFocusId, windowed, backToLatest, refreshMedia,
    // the readable-key viewer (main / WhatsApp) windows end at the window's own newest row: no downward continuation here
    hasLater: false, loadingLater: false, loadLater: async () => {}, laterFailed: false };
}

// ══ B4 (P2-B4-3): an independent conversation ("thread") ═══════════════════════════════════════════════════════════════════════
// Used ONLY when the engine offers the thread capabilities (chat-screen decides). Everything above (the legacy conversation hook,
// its module-scope run and retry) is untouched and is what the app runs with the flag off.
//
// Per-conversation state lives in lib/basht-threads `threadSlots` (Map<tid, {activeRun, lastTurn, failedTurn, pendingSends}>):
// a failure in A never offers «إعادة المحاولة» in B, «إيقاف» stops the open conversation's own run only, and an unknown send stays
// with the conversation it was sent in.
let threadPollGen = 0;
/** Status checks of an unknown send: read-only, every 10 s while its conversation is open, for its first 3 minutes. */
const CHECK_MS = 10_000, CHECK_FOR_MS = 3 * 60_000;
const MAX_JUMP_PAGES = 8; // B6-3: a search hit older than the newest page: how many earlier pages (of 50) are read back to find it
const UNKNOWN_POLLS_MAX = 8; // a run the engine cannot place, ~10 s: stop polling and show the history
/** B4-sec M-5: a turn of THIS conversation running from another device: its history is re-read every 4 s (and the engine's state,
 *  cached 15 s by the API, says when it ended), for at most the engine's own turn limit. */
export const ELSEWHERE_MS = 4_000, ELSEWHERE_FOR_MS = 15 * 60_000;

/** Assistant rows on the thread path may carry the engine's webchat markup («[embed …]», «<details>»): never shown as such. */
export const threadRows = (rows: BashtMessage[]): BashtMessage[] =>
  rows.map((m) => (m.role === "assistant" && m.text && /\[embed|<\/?(?:details|summary)/i.test(m.text) ? { ...m, text: stripWebchatMarkup(m.text) } : m));

export function useBashtThread(enabled: boolean, tid: string | null, deps: { slots?: ThreadSlots; client?: ThreadsClient; historyAround?: boolean } = {}) {
  const slots = deps.slots ?? threadSlots;
  const client = deps.client ?? threadsClient;
  useSyncExternalStore(slots.subscribe, slots.version, slots.version); // re-render on every slot change
  const slot = tid ? slots.get(tid) : null;
  const [gate, setGate] = useState<BashtGate>("checking");
  const [sessions, setSessions] = useState<BashtSession[]>([]);
  const [messages, setMessages] = useState<BashtMessage[] | null>(null);
  const [olderRows, setOlderRows] = useState<BashtMessage[]>([]);
  const [earlier, setEarlier] = useState<string | null>(null);
  const earlierRef = useRef<string | null>(null);
  earlierRef.current = earlier;
  /** The conversation whose newest page is on screen (set when its load lands, cleared on a switch): a search hit that arrives together
   *  with a conversation switch must not read a cursor or rows that still belong to the conversation just left. */
  const loadedTid = useRef<string | null>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [live, setLive] = useState<BashtLive | null>(null);
  const [error, setError] = useState("");
  /** The history itself could not be read (review I-C): only load()'s failure sets it — never a refused stop, send or poll. */
  const [loadError, setLoadError] = useState(false);
  /** B6-3: a search window (the rows around a hit) is on screen instead of the newest page: «العودة إلى الأحدث» leaves it. */
  const [windowed, setWindowed] = useState(false);
  const windowedRef = useRef(false);
  const jumpGen = useRef(0);
  /** A jump to a search hit is being worked out: a sync re-read must not start meanwhile (it would replace what the jump builds). */
  const jumpPending = useRef(false);
  /** E2 (history_around): the message id to continue DOWNWARD from while a search window is on screen (null: the window reaches the newest
   *  row, or no window), the read in flight, and whether the last one failed (then nothing retries by itself: the button does). */
  const [later, setLaterState] = useState<string | null>(null);
  const laterRef = useRef<string | null>(null);
  const setLater = useCallback((v: string | null) => { laterRef.current = v; setLaterState(v); }, []);
  const [loadingLater, setLoadingLater] = useState(false);
  const loadingLaterRef = useRef(false);
  const [laterFailed, setLaterFailed] = useState(false);
  const historyAroundRef = useRef(deps.historyAround === true);
  historyAroundRef.current = deps.historyAround === true;
  /** «باشت يرد الآن في …», PER conversation (review I2): the conversation the engine said it is busy in (a tid, "legacy", or
   *  "other") when a send of THIS conversation was refused, until its next send. */
  const [busyMap, setBusyMap] = useState<Record<string, string | null>>({});
  const setBusy = useCallback((t: string, v: string | null) => setBusyMap((m) => (m[t] === v ? m : { ...m, [t]: v })), []);
  /** Which conversation the shared agent phase (header orb, «يفكّر…») was last set for (review I6): another one shows neutral. */
  const [phaseTid, setPhaseTid] = useState<string | null>(null);
  const phase = useCallback((t: string, p: Parameters<typeof setAgentPhase>[0]) => { setAgentPhase(p); setPhaseTid(t); }, []);
  const [resetting, setResetting] = useState(false);
  const [focusId, setFocusId] = useState<string | null>(null);
  const [focusReq, setFocusReq] = useState(0);
  const requestFocus = useCallback((id: string) => { setFocusId(id); setFocusReq((n) => n + 1); }, []);
  const tidRef = useRef(tid);
  tidRef.current = tid;
  const loadGen = useRef(0);
  const messagesRef = useRef<BashtMessage[] | null>(null);
  messagesRef.current = messages;
  const olderRowsRef = useRef<BashtMessage[]>([]);
  olderRowsRef.current = olderRows;

  /** `withSessions` false (B6 sync): ONLY the newest page — the list of readable conversations is not re-read on every event. */
  const load = useCallback(async (t: string, keepError = false, withSessions = true) => {
    const gen = ++loadGen.current;
    const current = () => gen === loadGen.current && tidRef.current === t;
    try {
      const [list, page] = await Promise.all([withSessions ? bashtClient.sessions().catch(() => null) : Promise.resolve(null), client.history(t)]);
      if (!current()) return;
      const rows = threadRows(page.messages);
      // B6-3: from a search window the anchored state is reset (the window and its earlier pages belong to another place); from the
      // newest page, rows that slid off it are kept (B5), so a merge by message id never loses or duplicates a row
      const next = rowsAfterLoad(windowedRef.current, olderRowsRef.current, messagesRef.current, rows);
      if (next.leftWindow) { windowedRef.current = false; setWindowed(false); setFocusId(null); setLater(null); setLaterFailed(false); }
      const older = next.olderRows;
      if (older !== olderRowsRef.current) { olderRowsRef.current = older; setOlderRows(older); }
      if (list) setSessions(list);
      setMessages(rows);
      if (!olderRowsRef.current.length) { earlierRef.current = page.earlier; setEarlier(page.earlier); }
      loadedTid.current = t;
      setLoadError(false);
      if (!keepError) setError("");
    } catch (e) {
      if (!current()) return;
      if (e instanceof BashtError && e.code === "unauthorized") setGate("locked");
      setMessages((m) => m ?? []); setError(errText(e)); setLoadError(true);
    }
  }, [client, setLater]);

  /** The ONE poller: follows the run in flight (at most one, the engine's global cap), whichever conversation it belongs to; the live
   *  bubble shows only in its own conversation. Leaving the screen stops it; the run keeps going on the server. */
  const poll = useCallback(async (run: ThreadActiveRun) => {
    const gen = ++threadPollGen;
    const mine = () => gen === threadPollGen && slots.get(run.tid).activeRun?.id === run.id;
    const show = (b: BashtLive | null) => { if (tidRef.current === run.tid) setLive(b); };
    show({ prompt: run.prompt, text: "", at: run.at, images: run.images, runId: run.id, ...(run.files?.length ? { files: run.files } : {}) });
    let first = true, unknowns = 0;
    const end = async (status: "done" | "error" | "stopped" | "lost" | "interrupted", r: { text: string; errorCode?: string } = { text: "" }) => {
      const s = slots.get(run.tid);
      if (status === "interrupted") {
        // terminal for this id (plan §4.2): the engine may continue on its own under another run; nothing is re-sent
        putPending(slots, { clientMsgId: run.id, tid: run.tid, text: run.prompt, images: s.lastTurn?.clientMsgId === run.id ? s.lastTurn.images : [], createdAt: run.at,
          ...(run.files?.length ? { files: run.files } : {}), state: "interrupted", send: null, reason: null });
        slots.update(run.tid, () => ({ activeRun: null, failedTurn: null }));
        settle(run.id, { status: "lost", text: "" });
        phase(run.tid, "reply_failed");
      } else if (status === "lost") {
        slots.update(run.tid, () => ({ activeRun: null }));
        settle(run.id, { status: "lost", text: "" });
      } else {
        const out = turnOutcome({ status, text: r.text, errorCode: r.errorCode }, s.lastTurn);
        // B7: a failed turn that carried documents is retried as its TEXT (its documents are already in the conversation from the original
        // send); one that was documents only has nothing to resend
        const f = out.failed;
        const retryable = !!f && (!!f.text.trim() || f.images.length > 0);
        slots.update(run.tid, () => ({ activeRun: null, lastTurn: out.nextLastTurn,
          failedTurn: f && retryable ? { text: f.text, images: f.images.length, ...(f.files?.length ? { files: f.files.length } : {}) } : null }));
        localAttachments().markDone(run.id, status);
        settle(run.id, { status, text: out.endText });
        phase(run.tid, status === "done" ? "replied" : status === "stopped" ? "stopped" : "reply_failed");
        if (out.error && tidRef.current === run.tid) setError(out.error);
        if (out.finished) turnPreviews.release(urlsOf(out.finished));
      }
      if (tidRef.current === run.tid) await load(run.tid, true);
      show(null);
    };
    while (mine()) {
      try {
        const r = await client.run(run.tid, run.id);
        if (!mine()) return;
        const text = stripWebchatMarkup(r.text);
        if (first && text) { first = false; phase(run.tid, "responding"); }
        show({ prompt: run.prompt, text, at: run.at, images: run.images, steps: r.steps, runId: run.id, ...(run.files?.length ? { files: run.files } : {}) });
        if (r.status === "done" || r.status === "error" || r.status === "stopped") { await end(r.status, r); return; }
        if (r.interrupted || r.state === "interrupted") { await end("interrupted"); return; }
        if (r.status === "unknown") { if (++unknowns >= UNKNOWN_POLLS_MAX) { await end("lost"); return; } } else unknowns = 0;
      } catch (e) {
        if (!mine()) return;
        if (e instanceof BashtError && e.code === "not_found") { await end("lost"); return; }
        if (e instanceof BashtError && e.code === "unauthorized") { show(null); setGate("locked"); return; }
        if (tidRef.current === run.tid) setError(errText(e));
      }
      await pollPause(POLL_MS);
    }
  }, [client, load, slots, phase]);

  useEffect(() => {
    if (!enabled) { setGate("disabled"); return; }
    let alive = true;
    void bashtClient.status().then((s) => { if (alive) setGate(!s.enabled ? "disabled" : s.authenticated ? "open" : "locked"); });
    return () => { alive = false; };
  }, [enabled]);

  useEffect(() => {
    if (gate !== "open" || !tid) return;
    messagesRef.current = null; olderRowsRef.current = []; windowedRef.current = false; jumpGen.current++; jumpPending.current = false;
    loadedTid.current = null; earlierRef.current = null;
    setMessages(null); setOlderRows([]); setEarlier(null); setFocusId(null); setLive(null); setError(""); setLoadError(false); setWindowed(false);
    setLater(null); setLaterFailed(false); loadingLaterRef.current = false; setLoadingLater(false);
    void load(tid);
    const running = slots.runningIn();
    const run = running ? slots.get(running).activeRun : null;
    if (run) void poll(run);
    return () => { threadPollGen++; };
  }, [gate, tid, load, poll, slots, setLater]);

  /** Read-only status check of one pending send (never sends anything). */
  const check = useCallback(async (p: PendingSend) => {
    try {
      const { send: s } = await client.sendStatus(p.tid, p.clientMsgId);
      const o = outcomeOf(s);
      if (o.kind === "accepted") {
        dropPending(slots, p.tid, p.clientMsgId);
        if (!slots.runningIn() && s.runId) {
          const run: ThreadActiveRun = { id: s.runId, tid: p.tid, prompt: p.text, at: p.createdAt };
          slots.update(p.tid, () => ({ activeRun: run, lastTurn: { text: p.text, images: p.images, clientMsgId: p.clientMsgId } }));
          void poll(run);
        } else if (tidRef.current === p.tid) void load(p.tid, true);
      } else if (o.kind === "final") {
        dropPending(slots, p.tid, p.clientMsgId);
        if (tidRef.current === p.tid) void load(p.tid, true);
      } else if (o.kind === "refused") putPending(slots, { ...p, state: "rejected", send: s, reason: s.refusal });
      else if (o.kind === "interrupted") putPending(slots, { ...p, state: "interrupted", send: s, reason: null });
      else if (o.kind === "unknown") putPending(slots, { ...p, state: "unknown", send: s, reason: o.reason });
    } catch (e) {
      // ONLY the API's explicit «no record of this id in this conversation» (404 no_send) proves nothing was reserved, so nothing
      // was sent (review B1). A bare 404 (the conversation was deleted elsewhere, the flag was switched off) proves nothing:
      // the bubble stays «لم نتأكد…».
      if (neverReserved(e)) putPending(slots, { ...p, state: "rejected", send: null, reason: "never_reserved" });
    }
  }, [client, load, poll, slots]);

  // B4-sec M-5: the engine refused a send here as busy IN THIS VERY conversation while this device runs nothing in it: another
  // device's turn is going on here. Follow it cheaply (history + the engine's state, never the run itself: its id is not ours) so
  // its question and reply appear without a focus or a reload; it stops when the engine says nothing runs here any more.
  const busyHere = !!tid && busyMap[tid] === tid;
  const ownRunHere = !!slot?.activeRun;
  useEffect(() => {
    if (gate !== "open" || !tid || !busyHere || ownRunHere) return;
    const started = Date.now();
    let stopped = false, inFlight = false;
    const timer = setInterval(async () => {
      if (stopped || inFlight || document.visibilityState === "hidden") return;
      inFlight = true;
      try {
        // PR #72 (Codex P2): "idle" ends the follow only when that read is known to postdate the busy refusal — the API cached the
        // engine's state up to STATE_TTL_MS, so an idle cached just before the other device started would stop it too early. Known
        // when the API says how old its read is (ageMs) and it is newer than the refusal, or when the refusal is older than the TTL.
        let idle = false;
        try {
          const asked = Date.now();
          const st = (await client.state([tid]))[tid];
          if (st && !st.unknown && !st.hasActiveRun) {
            const age = typeof st.ageMs === "number" ? st.ageMs : null;
            idle = (age !== null && asked - age > started) || asked - started > STATE_TTL_MS + ELSEWHERE_MS;
          }
        } catch { /* keep following */ }
        if (stopped) return;
        await load(tid, true);
        if (idle || Date.now() - started > ELSEWHERE_FOR_MS) {
          stopped = true; clearInterval(timer);
          if (idle) setBusy(tid, null);
        }
      } finally { inFlight = false; }
    }, ELSEWHERE_MS);
    return () => { stopped = true; clearInterval(timer); };
  }, [gate, tid, busyHere, ownRunHere, client, load, setBusy]);

  // follow-up (a): the account's unsettled sends, read back from the API after a reload (it keeps no text: such a bubble says so)
  const restoredOnce = useRef(false);
  useEffect(() => {
    if (gate !== "open" || !enabled || restoredOnce.current) return;
    restoredOnce.current = true;
    void client.pendingSends().then((list) => {
      for (const s of list) {
        const known = slots.get(s.tid).pendingSends.find((x) => x.clientMsgId === s.clientMsgId);
        if (known || slots.get(s.tid).activeRun?.id === s.clientMsgId) continue;
        putPending(slots, { clientMsgId: s.clientMsgId, tid: s.tid, text: "", images: [], createdAt: s.createdAt ?? Date.now(),
          state: s.state === "interrupted" ? "interrupted" : "unknown", send: s, reason: s.state === "reserved" ? "reserved" : s.reason, restored: true });
      }
    }, () => { restoredOnce.current = false; });
  }, [gate, enabled, client, slots]);

  // unknown sends of the open conversation are re-checked (read-only) for a few minutes, so a late answer settles them by itself
  const pendingHere = slot?.pendingSends ?? [];
  const pendingKey = pendingHere.map((p) => p.clientMsgId + p.state).join(",");
  useEffect(() => {
    if (gate !== "open" || !tid) return;
    const due = () => slots.get(tid).pendingSends.filter((p) => p.state === "unknown" && Date.now() - p.createdAt < CHECK_FOR_MS);
    if (!due().length) return;
    const t = setInterval(() => { for (const p of due()) void check(p); }, CHECK_MS);
    return () => clearInterval(t);
  }, [gate, tid, pendingKey, check, slots]);

  const recheck = useCallback(async () => {
    const s = await bashtClient.status();
    setGate(!s.enabled ? "disabled" : s.authenticated ? "open" : "locked");
    if (s.authenticated) setError("");
  }, []);
  const unlock = useCallback(async (code: string) => {
    const ok = await bashtClient.unlock(code);
    if (ok) { setError(""); setGate("open"); }
    return ok;
  }, []);

  /** What an answer of the send state machine means for conversation `t` (captured when the send started: review I2 — whatever is
   *  open when the answer comes back, the answer belongs to `t`). Returns the client message id, or throws (the draft stays). */
  const settleSend = useCallback((t: string, k: string, text: string, images: PreparedImage[], stored: ReturnType<typeof toStoredImage>[], o: SendOutcome, at: number, supersedes?: string | null, files: SentFile[] = []): string => {
    const withFiles = files.length ? { files } : {};
    const mgr = localAttachments();
    const here = () => tidRef.current === t;
    if (o.kind === "accepted" || o.kind === "pending") {
      if (images.length) { mgr.attachRun(k, o.send.runId ?? k); if (supersedes) mgr.supersede(supersedes); }
      if (here()) { setError(""); setFocusId(null); }
      setBusy(t, null);
      phase(t, "thinking");
      const prev = slots.get(t).lastTurn;
      const turn = { text, images, clientMsgId: k, ...withFiles };
      turnPreviews.adopt(urlsOf(turn));
      if (prev) turnPreviews.release(urlsOf(prev), urlsOf(turn));
      const run: ThreadActiveRun = { id: o.send.runId ?? o.send.clientMsgId, tid: t, prompt: text, at, images: images.map((i, n) => ({ name: i.name, previewUrl: i.previewUrl, blob: stored[n]?.blob })), ...withFiles };
      slots.update(t, () => ({ lastTurn: turn, failedTurn: null, activeRun: o.kind === "accepted" ? run : null }));
      if (o.kind === "accepted") void poll(run);
      else putPending(slots, { clientMsgId: k, tid: t, text, images, ...withFiles, createdAt: at, state: "unknown", send: o.send, reason: "reserved" });
      return k;
    }
    if (o.kind === "refused") {
      if (images.length) mgr.discard(k); // a definite refusal: nothing was sent, no copy is kept
      if (o.code === "busy") setBusy(t, o.busyThread ?? "other");
      if (o.code === "unauthorized") setGate("locked");
      throw new ThreadError(o.code, { ...(o.busyThread ? { busyThread: o.busyThread } : {}), ...(o.reason ? { reason: o.reason } : {}) });
    }
    if (o.kind === "unknown" || o.kind === "interrupted") {
      if (images.length) mgr.markUncertain(k); // may have reached the engine: the copy is kept
      putPending(slots, { clientMsgId: k, tid: t, text, images, ...withFiles, createdAt: at, state: o.kind === "interrupted" ? "interrupted" : "unknown", send: o.send,
        reason: o.kind === "unknown" ? o.reason : null });
      settle(k, { status: "lost", text: "" }); // (no «تعذّر» phase: it may well have been delivered)
      return k;
    }
    if (here()) void load(t, true);
    return k;
  }, [load, poll, slots, setBusy, phase]);

  /** One owner message (the client state machine: lib/basht-threads sendWithRetry) into the OPEN conversation, or into `opts.tid`
   *  (a voice session stays bound to the conversation it was opened in: review I3). Throws ThreadError on a definite refusal (the
   *  caller keeps the draft); an unknown outcome returns normally and leaves an «غير مؤكدة» bubble in ITS conversation. */
  const send = useCallback(async (text: string, images: PreparedImage[] = [], opts: { supersedes?: string | null; tid?: string | null; files?: SentFile[] } = {}) => {
    const t = opts.tid ?? tidRef.current;
    if (!t) throw new ThreadError("not_found");
    const k = newClientMsgId();
    const at = Date.now();
    const stored = images.map(toStoredImage);
    const files = opts.files ?? [];
    if (images.length) localAttachments().register({ clientMsgId: k, text, sentAt: at, images: stored, threadId: t });
    const o = await sendWithRetry(client, t, { message: text, clientMsgId: k, ...(images.length ? { images: images.map((i) => ({ mime: i.mime, data: i.data })) } : {}),
      ...(files.length ? { files: files.map((f) => f.id) } : {}) });
    return settleSend(t, k, text, images, stored, o, at, opts.supersedes, files);
  }, [client, settleSend]);

  /** Bubbles with an owner action in flight: a second click never starts a second action (review m2). */
  const [acting, setActing] = useState<ReadonlySet<string>>(() => new Set());
  const actingRef = useRef(new Set<string>());
  const begin = useCallback((k: string): boolean => {
    if (actingRef.current.has(k)) return false;
    actingRef.current.add(k); setActing(new Set(actingRef.current)); return true;
  }, []);
  const finish = useCallback((k: string) => { actingRef.current.delete(k); setActing(new Set(actingRef.current)); }, []);

  /** «أرسل الآن» on an unknown / refused bubble: the API's resend route (its own rules), or — when the API proved it never recorded
   *  the id (404 no_send) — the SAME id through the ordinary send route (nothing was sent, so the same id is safe). Never automatic. */
  const sendNow = useCallback(async (k: string) => {
    const t = tidRef.current;
    const p = t ? slots.get(t).pendingSends.find((x) => x.clientMsgId === k) : undefined;
    if (!t || !p || p.restored || !begin(k)) return;
    const body = { message: p.text, ...(p.images.length ? { images: p.images.map((i) => ({ mime: i.mime, data: i.data })) } : {}), ...(p.files?.length ? { files: p.files.map((f) => f.id) } : {}) };
    const say = (m: string) => { if (tidRef.current === t) setError(m); };
    try {
      if (p.reason === "never_reserved") {
        const o = await sendWithRetry(client, t, { ...body, clientMsgId: k });
        if (o.kind === "refused") {
          // review I4: a refusal keeps the bubble (nothing was sent); «أرسل الآن» is not offered again, «انسخ النص إلى المسودة» is
          putPending(slots, { ...p, state: "rejected", send: o.send, reason: o.code });
          if (o.code === "busy") setBusy(t, o.busyThread ?? "other");
          say(threadErrorText(o.code));
          return;
        }
        dropPending(slots, t, k); // accepted, pending, unknown (re-added by settleSend) or final
        settleSend(t, k, p.text, p.images, p.images.map(toStoredImage), o, p.createdAt, null, p.files ?? []);
        return;
      }
      const { send: s } = await client.resend(t, k, body);
      const o = outcomeOf(s);
      if (o.kind === "accepted" || o.kind === "pending") {
        dropPending(slots, t, k);
        // review m3: a refused send goes again as a SUCCESSOR with its own id: the device's photo copy follows it (exact match)
        if (s.clientMsgId !== k && p.images.length) localAttachments().attachRun(k, s.runId ?? s.clientMsgId);
        settleSend(t, s.clientMsgId, p.text, p.images, [], o, p.createdAt, null, p.files ?? []);
      } else if (o.kind === "refused") {
        // a successor (the resend of a refused send) refused again: it stands in for the original from now on
        dropPending(slots, t, k);
        putPending(slots, { ...p, clientMsgId: s.clientMsgId, state: "rejected", send: s, reason: s.refusal });
        if (s.refusal === "busy") setBusy(t, s.busyThread ?? "other");
        say(threadErrorText(s.refusal ?? "unavailable"));
      } else if (o.kind === "unknown" || o.kind === "interrupted") {
        putPending(slots, { ...p, state: o.kind === "interrupted" ? "interrupted" : "unknown", send: s, reason: o.kind === "unknown" ? o.reason : null });
        say(threadErrorText("outcome_unknown"));
      } else { dropPending(slots, t, k); if (tidRef.current === t) void load(t, true); }
    } catch (e) {
      if (e instanceof ThreadError && e.code === "resend_not_allowed") {
        if (e.extra.reason === "state") void check(p); // a race (another device/click moved it on): read it again, never «closed»
        else putPending(slots, { ...p, send: p.send ? { ...p.send, resendUntil: null, resendClosed: e.extra.reason ?? "closed" } : null, reason: e.extra.reason ?? "closed" });
      }
      if (e instanceof ThreadError && e.code === "busy") setBusy(t, e.extra.busyThread ?? "other");
      say(errText(e));
    } finally { finish(k); }
  }, [client, load, settleSend, slots, begin, finish, setBusy, check]);

  /** «تجاهل»: the owner gives up on this message (final; nothing is sent). */
  const ignore = useCallback(async (k: string) => {
    const t = tidRef.current;
    if (!t || !begin(k)) return;
    try {
      const p = slots.get(t).pendingSends.find((x) => x.clientMsgId === k);
      try { if (p?.reason !== "never_reserved") await client.abandon(t, k); }
      catch (e) { if (!(e instanceof ThreadError && (e.code === "not_found" || e.code === "not_abandonable"))) { setError(errText(e)); return; } }
      dropPending(slots, t, k);
    } finally { finish(k); }
  }, [client, slots, begin, finish]);

  const waitRun = useCallback((id: string) => new Promise<RunEnd>((resolve) => {
    const done = ended.get(id);
    if (done) { ended.delete(id); resolve(done); return; }
    const timer = setTimeout(() => settle(id, { status: "lost", text: "" }), 15 * 60_000);
    waiters.set(id, (r) => { clearTimeout(timer); resolve(r); });
  }), []);

  /** «إيقاف»: the OPEN conversation's own run only. */
  const stop = useCallback(async (): Promise<boolean> => {
    const t = tidRef.current;
    const run = t ? stopTargetFor(slots, t) : null;
    if (run) { try { await client.stop(run.tid, run.id); wakePoll(); } catch (e) { setError(errText(e)); return false; } }
    return true;
  }, [client, slots]);
  /** «إعادة المحاولة»: the OPEN conversation's own failed turn only (a new message with a new id: the earlier run really ended). */
  const retry = useCallback(async () => {
    const t = tidRef.current;
    const turn = t ? retryFor(slots, t) : null;
    if (!t || !turn || !begin(`retry:${t}`)) return; // one retry at a time (review m2)
    // B7: never the documents again (they were sent with the original message and are `sent`): the text only
    try { await send(turn.text, turn.images, { supersedes: turn.clientMsgId, tid: t }); } catch (e) { if (tidRef.current === t) setError(errText(e)); }
    finally { finish(`retry:${t}`); }
  }, [send, slots, begin, finish]);
  const refresh = useCallback(() => { const t = tidRef.current; if (t) { olderRowsRef.current = []; setOlderRows([]); setFocusId(null); void load(t); for (const p of slots.get(t).pendingSends) void check(p); } }, [load, check, slots]);
  const loadEarlier = useCallback(async () => {
    const t = tidRef.current;
    if (!t || !earlier || loadingOlder) return;
    const cursor = earlier;
    setLoadingOlder(true);
    try {
      const page = await client.history(t, cursor);
      if (tidRef.current !== t) return;
      setOlderRows((o) => mergeRows(threadRows(page.messages), o)); // B5: the message list's anchor keeps the reading position
      setEarlier(page.earlier);
    } catch (e) { setError(errText(e)); } finally { setLoadingOlder(false); }
  }, [client, earlier, loadingOlder]);
  /**
   * A search hit (B6-3): the message itself when it is on screen; else the window around it (read-only until «العودة إلى الأحدث»).
   * E2 (the `history_around` capability): ONE `around` request answers the window with `earlier` (up) and `later` (down) cursors, however
   * old the message is. Without the capability, or when that request fails (an engine that cannot), the earlier pages are read back (at
   * most MAX_JUMP_PAGES of 50 rows) until the message appears, and the rows paged in stay (the reading position is the message list's anchor).
   */
  const jumpTo = useCallback(async (hitId: string) => {
    const t = tidRef.current;
    if (!t) return;
    const has = () => loadedTid.current === t && [...olderRowsRef.current, ...(messagesRef.current ?? [])].some((m) => m.id === hitId);
    if (has()) { requestFocus(hitId); return; }
    const pick = ++jumpGen.current; // a hit picked later supersedes this one
    // the whole jump is "pending" (a sync re-read must not start meanwhile): set before the first await, cleared in every exit path
    jumpPending.current = true;
    const alive = () => tidRef.current === t && pick === jumpGen.current;
    try {
      if (loadedTid.current !== t) { // opened together with a switch: this conversation's own newest page first (its cursor, its rows)
        await load(t, true);
        if (tidRef.current !== t || pick !== jumpGen.current || loadedTid.current !== t) return;
        if (has()) { requestFocus(hitId); return; }
      }
      ++loadGen.current; // a plain load still in flight for this conversation must not replace what the jump builds
      // the jump has its OWN generation: a sync re-read or another load never silently cancels it (they are held back while it is pending)
      if (historyAroundRef.current) {
        let page: Awaited<ReturnType<ThreadsClient["history"]>> | null = null;
        try { page = await client.history(t, { around: hitId }); } catch (e) {
          if (e instanceof BashtError && e.code === "unauthorized") throw e; // anything else (an engine that cannot): the paging fallback below
        }
        if (!alive()) return;
        if (page && page.found === false) { setError("الرسالة لم تعد في هذه المحادثة."); return; }
        if (page) {
          const rows = threadRows(page.messages);
          if (rows.some((m) => m.id === hitId)) {
            loadGen.current++;
            windowedRef.current = true; olderRowsRef.current = []; setOlderRows([]);
            const lt = page.later ?? null; setLaterFailed(false); setLater(lt === hitId ? null : lt);
            setMessages(rows); setEarlier(page.earlier); setWindowed(true); requestFocus(hitId);
            return;
          }
        }
      }
      let cursor = earlierRef.current, acc = olderRowsRef.current;
      for (let i = 0; i < MAX_JUMP_PAGES && cursor; i++) {
        const p = await client.history(t, cursor);
        if (!alive()) return;
        acc = mergeRows(threadRows(p.messages), acc);
        cursor = p.earlier;
        olderRowsRef.current = acc; setOlderRows(acc); setEarlier(cursor);
        if (has()) { requestFocus(hitId); return; }
      }
      setError("الرسالة في جزء أقدم من المحادثة؛ اعرض الرسائل السابقة للوصول إليها.");
    } catch (e) { if (alive()) setError(errText(e)); }
    finally { if (pick === jumpGen.current) jumpPending.current = false; }
  }, [client, load, requestFocus, setLater]);
  /**
   * E2: scrolling DOWN from a search window. `later` is the newest row of what is on screen: the window around it is read and what
   * is new is appended below (a merge by message id: no repeat, no gap, the rows above never move). The new `later` ends the walk
   * at the newest row; a read that brings nothing new ends it too (never a loop). A failure keeps the cursor and stops the automatic
   * retries: the button below the log tries again.
   */
  const loadLater = useCallback(async () => {
    const t = tidRef.current, cursor = laterRef.current;
    if (!t || !cursor || loadingLaterRef.current || !windowedRef.current) return;
    const pick = jumpGen.current;
    const alive = () => tidRef.current === t && pick === jumpGen.current && windowedRef.current;
    loadingLaterRef.current = true; setLoadingLater(true);
    try {
      const page = await client.history(t, { around: cursor });
      if (!alive()) return;
      const have = new Set([...olderRowsRef.current, ...(messagesRef.current ?? [])].map((m) => m.id).filter(Boolean));
      const rows = threadRows(page.messages);
      const fresh = rows.filter((m) => !m.id || !have.has(m.id));
      if (fresh.length) { const merged = mergeRows(messagesRef.current ?? [], fresh); messagesRef.current = merged; setMessages(merged); }
      setLaterFailed(false);
      setLater(!fresh.length || !page.later || page.later === cursor ? null : page.later);
    } catch (e) {
      if (!alive()) return;
      if (e instanceof BashtError && e.code === "unauthorized") setGate("locked");
      setLaterFailed(true); setError(errText(e));
    } finally { loadingLaterRef.current = false; if (tidRef.current === t) setLoadingLater(false); }
  }, [client, setLater]);
  /** B6-2: an event said this conversation changed (a reply from another device, a turn that ended): the NEWEST page only, merged by
   *  message id. Not while this device's own run polls it (that run reloads when it ends), nor from a search window. */
  const syncLatest = useCallback(async () => {
    const t = tidRef.current;
    if (!t || windowedRef.current || jumpPending.current || loadingLaterRef.current || slots.get(t).activeRun) return;
    await load(t, true, false);
  }, [load, slots]);
  const refreshMedia = useCallback(async () => { const t = tidRef.current; if (t) await load(t, true); }, [load]);
  /** «إعادة ضبط السياق» of the legacy conversation (its menu only, after a confirmation). Returns an error text or null. */
  const resetLegacy = useCallback(async (): Promise<string | null> => {
    if (slots.get(LEGACY_TID).activeRun) return bashtErrorText("busy");
    setResetting(true);
    try {
      await client.legacyReset();
      slots.update(LEGACY_TID, () => ({ lastTurn: null, failedTurn: null }));
      if (tidRef.current === LEGACY_TID) { olderRowsRef.current = []; setOlderRows([]); await load(LEGACY_TID); }
      return null;
    } catch (e) {
      if (e instanceof BashtError && e.code === "unauthorized") setGate("locked");
      return errText(e);
    } finally { setResetting(false); }
  }, [client, load, slots]);

  const shown = useMemo(() => (messages === null ? null : olderRows.length ? mergeRows(olderRows, messages) : messages), [olderRows, messages]);
  return { gate, sessions, messages: shown, live,
    error, loadError, unlock, recheck, send, waitRun, stop, refresh, retry, failedTurn: slot && !slot.activeRun ? slot.failedTurn : null,
    newConversation: async () => null as string | null, resetting, loadEarlier, hasEarlier: earlier !== null, loadingOlder, jumpTo, focusId, focusReq, setFocusId,
    windowed, backToLatest: refresh, syncLatest, refreshMedia, pending: pendingHere, sendNow, ignore, acting,
    hasLater: windowed && later !== null, loadingLater, loadLater, laterFailed,
    busyIn: tid ? busyMap[tid] ?? null : null, clearBusy: () => { if (tid) setBusy(tid, null); }, resetLegacy, phaseTid,
    runningIn: slots.runningIn() };
}
