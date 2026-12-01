"use client";
/**
 * B4 (P2-B4-4): the owner's list of independent conversations, from the API's database only (never the engine's session list).
 * Three tabs — «النشطة» (the pinned ones first, then by last activity), «المؤرشفة», «المحذوفة مؤخرًا» — read when the list is shown and
 * again on focus / when the tab becomes visible (a conversation created on another device appears then; nothing is polled). The
 * engine's own state (archived after 30 days idle, a run going) is read for the visible page only.
 *
 * `available` = the API answered the list (true), refused it for good (false: no owner session, or an engine without threads — the
 * chat then keeps the legacy UI), or has not answered yet (null).
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ThreadError, threadErrorText, threadsClient, type BashtThread, type ThreadEngineState, type ThreadsClient, type ThreadTab } from "@/lib/basht-threads";

const FOCUS_MIN_MS = 1500;
export const RECHECK_MS = 60_000;
export type ThreadListApi = ReturnType<typeof useThreadList>;

/**
 * `unreadOn` (B6-4, the `read_state` capability): the API says which conversations have activity the owner has not read (`unread`).
 * Opening one clears it at once on screen (optimistic), then `threads/read` confirms it; the mark is monotonic — it only ever moves
 * forward, a stale answer is ignored, and activity that arrives AFTER the mark shows as unread again. Without the capability nothing
 * here changes: no dot, no call.
 */
export function useThreadList(enabled: boolean, client: ThreadsClient = threadsClient, unreadOn = false) {
  const [tab, setTab] = useState<ThreadTab>("active");
  const [lists, setLists] = useState<Record<ThreadTab, BashtThread[] | null>>({ active: null, archived: null, hidden: null });
  const [cursors, setCursors] = useState<Record<ThreadTab, string | null>>({ active: null, archived: null, hidden: null });
  const [engine, setEngine] = useState<Record<string, ThreadEngineState>>({});
  const [available, setAvailable] = useState<boolean | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const gens = useRef<Record<ThreadTab, number>>({ active: 0, archived: 0, hidden: 0 });
  const lastRead = useRef(0);
  /** B6-4: per conversation, the activity time (the API's own clock) that had been seen when the owner opened it. Monotonic. */
  const [seen, setSeen] = useState<Record<string, number>>({});
  const seenRef = useRef<Record<string, number>>({});
  const readSeq = useRef<Record<string, number>>({});

  const readState = useCallback(async (threads: BashtThread[]) => {
    const tids = threads.slice(0, 100).map((t) => t.tid);
    if (!tids.length) return;
    try { const st = await client.state(tids); setEngine((e) => ({ ...e, ...st })); } catch { /* the list still works without the engine's view */ }
  }, [client]);

  const reload = useCallback(async (which: ThreadTab, more = false) => {
    const gen = ++gens.current[which];
    try {
      const page = await client.list(which, more ? cursors[which] : null);
      if (gen !== gens.current[which]) return;
      setLists((l) => ({ ...l, [which]: more && l[which] ? [...l[which]!, ...page.threads.filter((t) => !l[which]!.some((x) => x.tid === t.tid))] : page.threads }));
      setCursors((c) => ({ ...c, [which]: page.nextCursor }));
      setAvailable(true); setError("");
      if (which === "active") void readState(page.threads);
    } catch (e) {
      if (gen !== gens.current[which]) return;
      if (e instanceof ThreadError && (e.code === "owner_session_required" || e.code === "threads_unavailable" || (e.code === "not_found" && e.httpStatus === 404))) setAvailable(false);
      setError(e instanceof Error ? e.message : threadErrorText("unavailable"));
      setLists((l) => ({ ...l, [which]: l[which] ?? [] }));
    }
  }, [client, cursors, readState]);

  useEffect(() => { if (enabled) { lastRead.current = Date.now(); void reload("active"); } }, [enabled]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (enabled && tab !== "active" && lists[tab] === null) void reload(tab); }, [enabled, tab]); // eslint-disable-line react-hooks/exhaustive-deps
  // another device created, renamed or archived something: read again when the owner comes back to this one (focus / visible)
  const tabRef = useRef(tab);
  tabRef.current = tab;
  useEffect(() => {
    if (!enabled) return;
    const again = () => {
      if (document.visibilityState === "hidden" || Date.now() - lastRead.current < FOCUS_MIN_MS) return;
      lastRead.current = Date.now();
      void reload("active");
      if (tabRef.current !== "active") void reload(tabRef.current);
    };
    window.addEventListener("focus", again);
    document.addEventListener("visibilitychange", again);
    return () => { window.removeEventListener("focus", again); document.removeEventListener("visibilitychange", again); };
  }, [enabled, reload]);

  // review m10: «not available» is never final — a rollback window, a session being renewed: asked again every minute (and on focus)
  useEffect(() => {
    if (!enabled || available !== false) return;
    const t = setInterval(() => { if (document.visibilityState !== "hidden") void reload("active"); }, RECHECK_MS);
    return () => clearInterval(t);
  }, [enabled, available, reload]);

  const all = useMemo(() => [...(lists.active ?? []), ...(lists.archived ?? []), ...(lists.hidden ?? [])], [lists]);
  const byTid = useCallback((tid: string) => all.find((t) => t.tid === tid) ?? null, [all]);
  /** After a change: the tabs it may have moved the conversation between. */
  const refreshAll = useCallback(async () => { await Promise.all((["active", "archived", "hidden"] as const).filter((t) => t === "active" || lists[t] !== null).map((t) => reload(t))); }, [lists, reload]);

  /** One change; a refusal is thrown with its Arabic text (pin_limit says exactly «يمكن تثبيت 5 محادثات…»). A version conflict re-reads. */
  const act = useCallback(async <T,>(f: () => Promise<T>): Promise<T> => {
    setBusy(true);
    try { const r = await f(); await refreshAll(); return r; }
    catch (e) { if (e instanceof ThreadError && (e.code === "version_conflict" || e.code === "not_found")) await refreshAll(); throw e; }
    finally { setBusy(false); }
  }, [refreshAll]);
  const create = useCallback((title?: string) => act(async () => (await client.create(title ? { title } : {})).thread), [act, client]);
  const rename = useCallback((t: BashtThread, title: string) => act(() => client.patch(t.tid, { version: t.version, title })), [act, client]);
  const pin = useCallback((t: BashtThread, on: boolean) => act(() => client.patch(t.tid, { pinned: on })), [act, client]);
  const archive = useCallback((t: BashtThread, on: boolean) => act(() => client.patch(t.tid, { version: t.version, archived: on })), [act, client]);
  const hide = useCallback((t: BashtThread, on: boolean) => act(() => client.patch(t.tid, { version: t.version, hidden: on })), [act, client]);
  /** A conversation the ENGINE archived (30 days idle) back to active (the owner's «استعادة»). */
  const restoreEngine = useCallback((tid: string) => act(async () => {
    const r = await client.restore(tid);
    setEngine((e) => ({ ...e, [tid]: { ...(e[tid] ?? { unknown: false, exists: true, archiveReason: null, lastActivityAt: null, hasActiveRun: false }), archived: false } }));
    return r;
  }), [act, client]);
  const markRead = useCallback((t: BashtThread) => { void client.patch(t.tid, { read: true }).catch(() => {}); }, [client]);
  /** Is there activity in `t` the owner has not seen? (the server's word, minus what this device already marked read) */
  const isUnread = useCallback((t: BashtThread) => unreadOn && t.unread === true && (t.lastActivityAt ?? 0) > (seen[t.tid] ?? -1), [unreadOn, seen]);
  /**
   * Marks a conversation read: optimistic at once, then `threads/read`. A failed call takes the mark back ONLY if no newer mark of the
   * same conversation was made meanwhile (a stale answer never undoes a newer one). The server never moves a mark backwards either.
   */
  const markReadNow = useCallback((t: BashtThread) => {
    if (!unreadOn) return;
    const activity = t.lastActivityAt ?? 0;
    if (!t.unread || (seenRef.current[t.tid] ?? -1) >= activity) return; // nothing new to mark
    const prev = seenRef.current[t.tid];
    const seq = (readSeq.current[t.tid] ?? 0) + 1;
    readSeq.current[t.tid] = seq;
    seenRef.current = { ...seenRef.current, [t.tid]: activity };
    setSeen(seenRef.current);
    client.read(t.tid).catch(() => {
      if (readSeq.current[t.tid] !== seq) return; // a newer mark exists: this failure is stale
      const next = { ...seenRef.current };
      if (prev === undefined) delete next[t.tid]; else next[t.tid] = prev;
      seenRef.current = next; setSeen(next);
    });
  }, [client, unreadOn]);
  const pinnedCount = (lists.active ?? []).filter((t) => t.pinned).length;

  return { tab, setTab, lists, engine, available, error, busy, byTid, reload, refreshAll, more: (w: ThreadTab) => reload(w, true), hasMore: (w: ThreadTab) => cursors[w] !== null,
    create, rename, pin, archive, hide, restoreEngine, markRead, pinnedCount, isUnread, markReadNow, unreadOn };
}
