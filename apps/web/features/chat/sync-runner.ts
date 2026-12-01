/**
 * B6-2: the running part of the live sync (see use-basht-sync.ts): the leader election between tabs (Web Locks), the visibility / online
 * listeners, the controller and the nudge. Loaded on demand, only once sync is on — with `sync_v1` absent none of this is fetched.
 */
import { createEventsClient, createSyncController, type EventsClient, type SyncHandlers } from "@/lib/basht-sync";

const defaultClient = createEventsClient();
export const LOCK_NAME = "basht-sync";
export const CHANNEL_NAME = "basht-sync";
export const NUDGE = "events-arrived";

type LockOpts = { ifAvailable?: boolean; signal?: AbortSignal };
export type LocksLike = { request: (name: string, opts: LockOpts, cb: (lock: unknown) => unknown) => Promise<unknown> };
export type ChannelLike = { postMessage: (m: unknown) => void; close: () => void; onmessage: ((e: { data: unknown }) => void) | null };
export type SyncEnv = { client?: EventsClient; locks?: LocksLike | null; channel?: ChannelLike | null };

const browserLocks = (): LocksLike | null => (typeof navigator !== "undefined" && (navigator as unknown as { locks?: LocksLike }).locks) || null;
const browserChannel = (): ChannelLike | null => { try { return typeof BroadcastChannel !== "undefined" ? (new BroadcastChannel(CHANNEL_NAME) as unknown as ChannelLike) : null; } catch { return null; } };

export function startSync(latest: { current: SyncHandlers }, resync: boolean, env: SyncEnv): () => void {
  const client = env.client ?? defaultClient;
  // the capability came back after having been off: nothing seen meanwhile is trusted — the screen is re-read
  if (resync) latest.current.onResync("epoch");
  const locks = env.locks !== undefined ? env.locks : browserLocks();
  const chan = env.channel !== undefined ? env.channel : browserChannel();
  let leader = false, disposed = false, wasFollower = false, wasHidden = false;
  let release: (() => void) | null = null;
  let queued: AbortController | null = null;
  const c = createSyncController({ client }, {
    onEvents: (e) => { latest.current.onEvents(e); try { chan?.postMessage(NUDGE); } catch { /* the other tabs refresh when they come back */ } },
    onResync: (r) => latest.current.onResync(r),
    onStop: (r) => latest.current.onStop?.(r),
  });
  const want = () => document.visibilityState === "visible" && navigator.onLine !== false;
  const takeOver = () => {
    if (disposed || !want()) return undefined;
    leader = true;
    if (wasFollower) { wasFollower = false; latest.current.onResync("visible"); } // what this tab did not see while another one polled
    c.setActive(true);
    return new Promise<void>((resolve) => { release = () => { leader = false; release = null; resolve(); }; });
  };
  const follow = () => {
    if (queued || disposed) return;
    wasFollower = true;
    if (wasHidden) { wasHidden = false; latest.current.onResync("visible"); } // this tab was away: it reads again, the leader polls
    const ac = new AbortController();
    queued = ac;
    // queued: this tab becomes the leader by itself the moment the current one releases the lock
    void Promise.resolve(locks!.request(LOCK_NAME, { signal: ac.signal }, () => { queued = null; return takeOver(); })).catch(() => { queued = null; });
  };
  const acquire = () => {
    if (!locks) { c.setActive(true); return; } // no Web Locks: every visible tab polls (the old behaviour)
    if (leader || queued) return;
    void Promise.resolve(locks.request(LOCK_NAME, { ifAvailable: true }, (lock) => (lock ? takeOver() : (follow(), undefined))))
      .catch(() => { if (!disposed && want()) c.setActive(true); }); // a lock manager that throws: back to the old behaviour
  };
  const stop = () => { c.setActive(false); release?.(); queued?.abort(); queued = null; };
  const update = () => { if (want()) acquire(); else { wasHidden = true; stop(); } };
  const off = () => { wasHidden = true; stop(); };
  if (chan) chan.onmessage = (e) => { if (e.data === NUDGE && !leader && document.visibilityState === "visible") latest.current.onNudge?.(); };
  update();
  document.addEventListener("visibilitychange", update);
  window.addEventListener("online", update);
  window.addEventListener("offline", off);
  window.addEventListener("pageshow", update);
  window.addEventListener("pagehide", off);
  return () => {
    disposed = true;
    document.removeEventListener("visibilitychange", update);
    window.removeEventListener("online", update);
    window.removeEventListener("offline", off);
    window.removeEventListener("pageshow", update);
    window.removeEventListener("pagehide", off);
    stop();
    if (chan) { chan.onmessage = null; try { chan.close(); } catch { /* closed */ } }
    c.dispose();
  };
}
