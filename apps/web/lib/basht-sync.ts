/**
 * B6-2: live sync across devices — the browser's side of POST /api/basht/events (a long poll). Pure TypeScript (no React, no DOM):
 * the controller is driven by `setActive()`, so every rule is testable with fake time.
 *
 * What it does
 *  - polls only while ACTIVE (the page is visible and online, and the `sync_v1` capability is on; the hook sets it);
 *  - the first poll is a BASELINE (wait 0): it only learns where the feed is (`latest`) and its `epoch`; old events are never replayed;
 *  - then one long poll at a time (`wait` 20 s) from the cursor; new events are handed to `onEvents` exactly once (by id);
 *  - an `epoch` that changes (the engine restarted: its ring is new) → the cursor restarts at the new `latest` and `onResync("epoch")`
 *    says "re-read everything on screen"; a feed that dropped records the cursor needed (`truncated`) says the same;
 *  - going inactive aborts the request in flight (the BFF frees the device at once); coming back calls `onResync("visible")` (anything may
 *    have changed meanwhile) and continues from the SAME cursor, so events of the gap that the engine still keeps are delivered too;
 *  - errors: exponential backoff with jitter (2 s … 60 s, reset by a success); a 429 `busy` (another tab of this device polls) retries
 *    quietly after a short jittered wait; 429 `rate_limited` waits ≥ 20 s; 401/403 stop (the owner must sign in again); 404 stops
 *    (the API has no feed: capability off);
 *  - self-pacing: at most 5 polls in any 60 s (the BFF allows 6 per minute per device), so a burst of events never earns a 429;
 *  - NO permanent timers: the only timer is the pause of a backoff / pacing wait, and it is cleared the moment the controller goes
 *    inactive. A long poll in flight holds no timer at all.
 */

export type SyncEvent = { id: number; type: string; at: number | null; thread: string | null };
export type SyncFeed = { available: boolean; events: SyncEvent[]; epoch: string | null; latest: number | null; nextAfter: number | null; more: boolean; truncated: boolean };
export type ResyncReason = "visible" | "epoch" | "gap";
export type StopReason = "unauthorized" | "unsupported";

export class SyncError extends Error {
  constructor(public code: string, public httpStatus: number | null = null, public transport = false) { super(code); this.name = "SyncError"; }
}

const int = (v: unknown): number | null => (typeof v === "number" && Number.isSafeInteger(v) && v >= 0 ? v : null);
const THREAD = /^(?:legacy|unknown|[0-9a-f]{32})$/;
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});

/** The BFF's answer, validated again (a second pair of eyes): anything off is dropped. */
export function parseFeed(v: unknown): SyncFeed {
  const o = obj(v);
  const events: SyncEvent[] = [];
  for (const raw of (Array.isArray(o.events) ? o.events : []).slice(0, 200)) {
    const e = obj(raw);
    const id = int(e.id);
    if (id === null || typeof e.type !== "string" || e.type.length > 40) continue;
    events.push({ id, type: e.type, at: int(e.at), thread: typeof e.thread === "string" && THREAD.test(e.thread) ? e.thread : null });
  }
  return { available: o.available !== false, events, epoch: typeof o.epoch === "string" && /^[0-9a-f]{6,32}$/.test(o.epoch) ? o.epoch : null,
    latest: int(o.latest), nextAfter: int(o.nextAfter), more: o.more === true, truncated: o.truncated === true };
}

export type EventsClient = { poll: (after: number, wait: number, signal?: AbortSignal) => Promise<SyncFeed> };
export function createEventsClient(fetchImpl: typeof fetch = (...a) => fetch(...a)): EventsClient {
  return {
    async poll(after, wait, signal) {
      let res: Response;
      try {
        res = await fetchImpl("/api/basht/events", { method: "POST", credentials: "same-origin", cache: "no-store", headers: { "content-type": "application/json" },
          body: JSON.stringify({ after, wait }), ...(signal ? { signal } : {}) });
      } catch { throw new SyncError("network", null, true); }
      let body: unknown = null;
      try { body = await res.json(); } catch { /* not JSON */ }
      if (!res.ok) throw new SyncError(typeof obj(body).error === "string" ? (obj(body).error as string) : "unavailable", res.status);
      return parseFeed(body);
    },
  };
}

// ── policy (all numbers in one place) ────────────────────────────────────────────────────────────────────────────────────────
export const WAIT_S = 20;
/** At most this many polls in any 60 s (the BFF's limit is 6 a minute per device). */
export const MAX_POLLS_PER_MIN = 5;
export const BACKOFF_BASE_MS = 2_000, BACKOFF_MAX_MS = 60_000;
export const BUSY_BASE_MS = 2_000, BUSY_MAX_MS = 15_000;
export const RATE_LIMITED_MS = 20_000;
/** The engine's link is down (the feed says `available: false`): look again in a while, not at once. */
export const UNAVAILABLE_MS = 15_000;
/** Inactive for less than this: coming back is not worth a re-read of the screen (a flick between apps). */
export const RESUME_AFTER_MS = 3_000;

export type SyncHandlers = {
  onEvents: (events: SyncEvent[]) => void;
  onResync: (reason: ResyncReason) => void;
  onStop?: (reason: StopReason) => void;
  /** Another tab of this device (the one that polls) learned of events: re-read what is on screen. Only the hook calls it. */
  onNudge?: () => void;
};
export type SyncDeps = {
  client: EventsClient;
  now?: () => number;
  random?: () => number;
  /** A pause that `cancel` ends early (the controller wakes it when it goes inactive). */
  sleep?: (ms: number, cancel: (wake: () => void) => void) => Promise<void>;
};
const realSleep = (ms: number, cancel: (wake: () => void) => void) => new Promise<void>((resolve) => {
  const t = setTimeout(resolve, ms);
  cancel(() => { clearTimeout(t); resolve(); });
});

/** Exponential backoff with jitter: attempt 1 → 2 s, 2 → 4 s … capped at 60 s; the wait is drawn from [½·d, d]. */
export const backoffMs = (attempt: number, random: () => number, base = BACKOFF_BASE_MS, max = BACKOFF_MAX_MS) =>
  Math.round(Math.min(max, base * 2 ** Math.max(0, attempt - 1)) * (0.5 + 0.5 * random()));

export function createSyncController(deps: SyncDeps, handlers: SyncHandlers) {
  const now = deps.now ?? (() => Date.now()), random = deps.random ?? Math.random, sleep = deps.sleep ?? realSleep;
  let active = false, gen = 0, running = false, disposed = false;
  let cursor: number | null = null, epoch: string | null = null;
  let abort: AbortController | null = null, wake: (() => void) | null = null;
  let inactiveSince: number | null = null, stopped: StopReason | null = null;
  const starts: number[] = [];
  const stats = { polls: 0, errors: 0, busy: 0, delivered: 0, resyncs: 0 };

  // (identity guards: a loop that was replaced — off/on in one task — must not clear the NEW loop's abort handle or wake-up)
  const pause = async (ms: number, mine: number) => {
    if (gen !== mine) return;
    let w: (() => void) | null = null;
    await sleep(ms, (x) => { w = x; wake = x; });
    if (wake === w) wake = null;
  };
  /** The wait before the next poll so that no 60 s window holds more than MAX_POLLS_PER_MIN starts. */
  const paceMs = () => {
    const t = now();
    while (starts.length && t - starts[0] >= 60_000) starts.shift();
    return starts.length >= MAX_POLLS_PER_MIN ? starts[0] + 60_000 - t + Math.round(random() * 500) : 0;
  };

  function apply(feed: SyncFeed, baseline: boolean) {
    if (!feed.available) return; // the engine's link is down: this answer says nothing about the feed (the cursor stays where it is)
    const next = feed.latest ?? feed.nextAfter ?? feed.events.reduce((m, e) => Math.max(m, e.id), 0);
    if (epoch !== null && feed.epoch !== null && feed.epoch !== epoch) {
      // a new engine run: its ids start over. Nothing of the old feed applies; the screen is re-read in full
      epoch = feed.epoch; cursor = next; stats.resyncs++;
      handlers.onResync("epoch");
      return;
    }
    if (feed.epoch !== null) epoch = feed.epoch;
    if (baseline || cursor === null) { cursor = next; return; } // where the feed is now; the past is not replayed
    const fresh = feed.events.filter((e) => e.id > cursor!);
    cursor = Math.max(cursor, feed.nextAfter ?? 0, ...feed.events.map((e) => e.id));
    if (feed.truncated) { stats.resyncs++; handlers.onResync("gap"); }
    if (fresh.length) { stats.delivered += fresh.length; handlers.onEvents(fresh); }
  }

  async function loop(mine: number) {
    running = true;
    let errors = 0, busy = 0, ctl: AbortController | null = null;
    try {
      while (gen === mine && active && !disposed) {
        const wait = paceMs();
        if (wait > 0) { await pause(wait, mine); continue; }
        ctl = new AbortController();
        abort = ctl;
        const baseline = cursor === null;
        starts.push(now());
        stats.polls++;
        try {
          const feed = await deps.client.poll(cursor ?? 0, baseline ? 0 : WAIT_S, ctl.signal);
          if (gen !== mine) return;
          errors = 0; busy = 0;
          apply(feed, baseline);
          if (!feed.available) await pause(Math.round(UNAVAILABLE_MS * (0.7 + 0.6 * random())), mine); // the engine link is down
        } catch (e) {
          if (gen !== mine || ctl.signal.aborted) return;
          const code = e instanceof SyncError ? e.code : "unavailable";
          const status = e instanceof SyncError ? e.httpStatus : null;
          if (status === 401 || status === 403) { stopped = "unauthorized"; handlers.onStop?.("unauthorized"); return; }
          if (status === 404) { stopped = "unsupported"; handlers.onStop?.("unsupported"); return; }
          if (status === 429 && code === "busy") {
            // another tab of this device holds the poll: a quiet, short retry (never an error, never escalating beyond 15 s)
            stats.busy++; busy++;
            await pause(backoffMs(busy, random, BUSY_BASE_MS, BUSY_MAX_MS), mine);
          } else if (status === 429) {
            stats.errors++;
            await pause(Math.round(RATE_LIMITED_MS * (1 + random() * 0.5)), mine);
          } else {
            stats.errors++; errors++;
            await pause(backoffMs(errors, random), mine);
          }
        }
      }
    } finally { if (gen === mine) running = false; if (abort === ctl) abort = null; }
  }

  return {
    /** Turns polling on or off (visible + online + capability). Idempotent. */
    setActive(on: boolean) {
      if (disposed || on === active) return;
      active = on;
      if (!on) {
        gen++; // the loop that is running ends at its next check; its request is aborted now
        abort?.abort(); abort = null;
        wake?.(); wake = null;
        running = false;
        inactiveSince = now();
        return;
      }
      stopped = null;
      const away = inactiveSince === null ? 0 : now() - inactiveSince;
      inactiveSince = null;
      if (cursor !== null && away >= RESUME_AFTER_MS) { stats.resyncs++; handlers.onResync("visible"); }
      void loop(++gen);
    },
    /** Forget the cursor (a new owner session, a new capability read): the next poll is a baseline again. */
    reset() { cursor = null; epoch = null; stopped = null; },
    dispose() { disposed = true; active = false; gen++; abort?.abort(); wake?.(); },
    get state() { return { active, running, cursor, epoch, stopped, ...stats }; },
  };
}
export type SyncController = ReturnType<typeof createSyncController>;
