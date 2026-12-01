/**
 * BASHT B6 (W): the sync controller (lib/basht-sync) with fake time and a hand-driven client — baseline, delivery by id, stop when
 * inactive, resume, epoch change, backoff with jitter, quiet busy, pacing, and "no permanent timers".
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  backoffMs, BACKOFF_MAX_MS, createEventsClient, createSyncController, MAX_POLLS_PER_MIN, parseFeed, RATE_LIMITED_MS, RESUME_AFTER_MS, SyncError, UNAVAILABLE_MS, WAIT_S,
  type SyncEvent, type SyncFeed, type SyncHandlers,
} from "@/lib/basht-sync";

const T1 = "0123456789abcdef0123456789abcdef";
const feed = (over: Partial<SyncFeed> = {}): SyncFeed => ({ available: true, events: [], epoch: "aaaaaa01", latest: 0, nextAfter: null, more: false, truncated: false, ...over });
const ev = (id: number, type = "chat.final", thread: string | null = T1): SyncEvent => ({ id, type, at: 1, thread });
const tick = () => new Promise<void>((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };

type Poll = { after: number; wait: number; signal?: AbortSignal; resolve: (f: SyncFeed) => void; reject: (e: unknown) => void };
function harness(random = () => 0.5) {
  let t = 1_000_000;
  const polls: Poll[] = [];
  const sleeps: number[] = [];
  const sleepers: { done: () => void; ms: number }[] = [];
  const delivered: SyncEvent[][] = [];
  const resyncs: string[] = [];
  const stops: string[] = [];
  const handlers: SyncHandlers = { onEvents: (e) => delivered.push(e), onResync: (r) => resyncs.push(r), onStop: (r) => stops.push(r) };
  const client = { poll: (after: number, wait: number, signal?: AbortSignal) => new Promise<SyncFeed>((resolve, reject) => {
    const p: Poll = { after, wait, signal, resolve, reject };
    polls.push(p);
    signal?.addEventListener("abort", () => reject(new SyncError("network", null, true)));
  }) };
  const sleep = (ms: number, cancel: (w: () => void) => void) => new Promise<void>((resolve) => { sleeps.push(ms); sleepers.push({ done: resolve, ms }); cancel(resolve); });
  const c = createSyncController({ client, now: () => t, random, sleep }, handlers);
  return {
    c, polls, sleeps, delivered, resyncs, stops,
    advance: (ms: number) => { t += ms; },
    /** Ends the oldest pause (time passed). */
    wakeSleep: async () => { const s = sleepers.shift(); if (s) { t += s.ms; s.done(); } await settle(); },
    /** Answers the newest poll. */
    answer: async (f: SyncFeed) => { polls.at(-1)!.resolve(f); await settle(); },
    fail: async (e: unknown) => { polls.at(-1)!.reject(e); await settle(); },
    start: async () => { c.setActive(true); await settle(); },
  };
}
afterEach(() => { vi.useRealTimers(); });

describe("baseline and delivery", () => {
  it("the first poll is a BASELINE (wait 0, after 0): old events are never replayed; the cursor is the feed's latest", async () => {
    const h = harness();
    await h.start();
    expect(h.polls).toHaveLength(1);
    expect(h.polls[0]).toMatchObject({ after: 0, wait: 0 });
    await h.answer(feed({ events: [ev(3), ev(7)], latest: 7, nextAfter: 7, more: false }));
    expect(h.delivered).toEqual([]);
    expect(h.c.state.cursor).toBe(7);
    expect(h.polls).toHaveLength(2);
    expect(h.polls[1]).toMatchObject({ after: 7, wait: WAIT_S });
  });
  it("new events are delivered ONCE, in order, by id: a repeat of an id (or an older one) is ignored", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 7 }));
    await h.answer(feed({ events: [ev(8), ev(9, "chat.error")], nextAfter: 9, latest: 9 }));
    expect(h.delivered.map((b) => b.map((e) => e.id))).toEqual([[8, 9]]);
    expect(h.polls.at(-1)).toMatchObject({ after: 9 });
    await h.answer(feed({ events: [ev(9), ev(8), ev(10)], nextAfter: 10, latest: 10 }));
    expect(h.delivered.map((b) => b.map((e) => e.id))).toEqual([[8, 9], [10]]);
    await h.answer(feed({ events: [ev(10)], nextAfter: 10 }));
    expect(h.delivered).toHaveLength(2);
  });
  it("the cursor follows nextAfter even when the API dropped malformed records, so nothing is asked twice", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 5 }));
    await h.answer(feed({ events: [ev(6)], nextAfter: 9, latest: 9 }));
    expect(h.polls.at(-1)).toMatchObject({ after: 9 });
  });
  it("a long poll that ends with nothing keeps polling from the same cursor", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 4 }));
    await h.answer(feed({ latest: 4, nextAfter: 4 }));
    expect(h.polls.at(-1)).toMatchObject({ after: 4, wait: WAIT_S });
    expect(h.delivered).toEqual([]);
  });
  it("a feed that says `truncated` (records the cursor needed are gone) asks for a re-read, and still delivers what it has", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 5 }));
    await h.answer(feed({ events: [ev(60)], nextAfter: 60, latest: 60, truncated: true }));
    expect(h.resyncs).toEqual(["gap"]);
    expect(h.delivered).toHaveLength(1);
  });
});

describe("the engine restarts: epoch", () => {
  it("a new epoch restarts the cursor at the new latest, delivers none of the old numbering, and asks for a full re-read", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 500, epoch: "aaaaaa01" }));
    await h.answer(feed({ events: [ev(3), ev(4)], nextAfter: 4, latest: 4, epoch: "bbbbbb02" })); // ids start over
    expect(h.resyncs).toEqual(["epoch"]);
    expect(h.delivered).toEqual([]);
    expect(h.c.state.epoch).toBe("bbbbbb02");
    expect(h.polls.at(-1)).toMatchObject({ after: 4 });
    await h.answer(feed({ events: [ev(5)], nextAfter: 5, latest: 5, epoch: "bbbbbb02" }));
    expect(h.delivered.map((b) => b.map((e) => e.id))).toEqual([[5]]);
    expect(h.resyncs).toEqual(["epoch"]);
  });
  it("a feed without an epoch never counts as a change", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 5, epoch: "aaaaaa01" }));
    await h.answer(feed({ events: [ev(6)], nextAfter: 6, latest: 6, epoch: null }));
    expect(h.resyncs).toEqual([]);
    expect(h.delivered).toHaveLength(1);
  });
});

describe("active / inactive (visible and online)", () => {
  it("going inactive aborts the request in flight at once and polls no more; no pause is left running", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 5 }));
    const inflight = h.polls.at(-1)!;
    expect(inflight.signal!.aborted).toBe(false);
    h.c.setActive(false);
    await settle();
    expect(inflight.signal!.aborted).toBe(true);
    expect(h.polls).toHaveLength(2);
    expect(h.sleeps).toEqual([]);
    expect(h.stops).toEqual([]);
    expect(h.c.state.active).toBe(false);
    // an answer arriving late for an aborted poll delivers nothing
    inflight.resolve(feed({ events: [ev(9)], nextAfter: 9, latest: 9 }));
    await settle();
    expect(h.delivered).toEqual([]);
  });
  it("coming back after a while re-reads the screen (visible) and continues from the SAME cursor (the gap's events still come)", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 5 }));
    h.c.setActive(false);
    h.advance(RESUME_AFTER_MS + 1);
    h.c.setActive(true);
    await settle();
    expect(h.resyncs).toEqual(["visible"]);
    expect(h.polls.at(-1)).toMatchObject({ after: 5, wait: WAIT_S }); // not a new baseline
    await h.answer(feed({ events: [ev(6), ev(7)], nextAfter: 7, latest: 7 }));
    expect(h.delivered.map((b) => b.map((e) => e.id))).toEqual([[6, 7]]);
  });
  it("a flick away and back (under 3 s) re-reads nothing", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 5 }));
    h.c.setActive(false);
    h.advance(RESUME_AFTER_MS - 100);
    h.c.setActive(true);
    await settle();
    expect(h.resyncs).toEqual([]);
  });
  it("hidden before the baseline came back: no cursor, so coming back is a baseline, not a re-read", async () => {
    const h = harness();
    await h.start();
    h.c.setActive(false);
    h.advance(60_000);
    h.c.setActive(true);
    await settle();
    expect(h.resyncs).toEqual([]);
    expect(h.polls.at(-1)).toMatchObject({ after: 0, wait: 0 });
  });
  it("off and on in the SAME task: the replaced loop's end never clears the new poll's abort handle (the new poll stays abortable)", async () => {
    const h = harness();
    await h.start();                                  // poll 1 in flight
    h.c.setActive(false); h.c.setActive(true);        // replaced before anything settled
    await settle();
    expect(h.polls).toHaveLength(2);
    expect(h.polls[0].signal!.aborted).toBe(true);
    expect(h.polls[1].signal!.aborted).toBe(false);
    h.c.setActive(false);                             // the owner leaves the page: the NEW request must be dropped
    await settle();
    expect(h.polls[1].signal!.aborted).toBe(true);
    expect(h.polls).toHaveLength(2);
  });
  it("the same for the wake-up of a pause: a replaced loop's pause end does not clear the new loop's wake-up", async () => {
    const h = harness();
    await h.start();
    await h.fail(new SyncError("unavailable", 503));  // loop 1 is in a backoff pause
    h.c.setActive(false); h.c.setActive(true);        // replaced: its pause is woken, a new baseline poll starts
    await settle();
    await h.fail(new SyncError("unavailable", 503));  // loop 2 pauses
    h.c.setActive(false);                             // must wake loop 2's pause (not be left sleeping)
    await settle();
    h.c.setActive(true);
    await settle();
    expect(h.polls.length).toBeGreaterThanOrEqual(3);
    expect(h.polls.at(-1)!.signal!.aborted).toBe(false);
  });
  it("setActive is idempotent; dispose ends everything", async () => {
    const h = harness();
    await h.start();
    h.c.setActive(true); h.c.setActive(true);
    await settle();
    expect(h.polls).toHaveLength(1);
    h.c.dispose();
    await settle();
    expect(h.polls[0].signal!.aborted).toBe(true);
    h.c.setActive(true);
    await settle();
    expect(h.polls).toHaveLength(1);
  });
  it("the engine link is down (`available: false`): the cursor stays, the next look is later (not at once), and the baseline waits for a real answer", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ available: false, epoch: null, latest: null }));
    expect(h.c.state.cursor).toBeNull();
    expect(h.sleeps).toHaveLength(1);
    expect(h.sleeps[0]).toBeGreaterThanOrEqual(UNAVAILABLE_MS * 0.7);
    expect(h.sleeps[0]).toBeLessThanOrEqual(UNAVAILABLE_MS * 1.3);
    await h.wakeSleep();
    expect(h.polls.at(-1)).toMatchObject({ after: 0, wait: 0 }); // still a baseline
  });
});

describe("errors: backoff with jitter, quiet busy, stops", () => {
  it("exponential backoff 2, 4, 8 … capped at 60 s, each wait drawn from [½·d, d]; a success resets it", async () => {
    const h = harness(() => 1); // the top of every range
    await h.start();
    await h.answer(feed({ latest: 5 }));
    const want = [2000, 4000, 8000, 16000, 32000, 60000, 60000];
    for (const w of want) {
      await h.fail(new SyncError("unavailable", 503));
      expect(h.sleeps.at(-1)).toBe(w);
      h.advance(60_000); // (the pacing window is its own test: time passes here so only the backoff shows)
      await h.wakeSleep();
    }
    await h.answer(feed({ latest: 5 })); // a success
    await h.fail(new SyncError("network", null, true));
    expect(h.sleeps.at(-1)).toBe(2000); // reset
    expect(h.stops).toEqual([]);
  });
  it("backoffMs: jitter stays inside [½·d, d]; the cap holds for any attempt", () => {
    for (const r of [0, 0.25, 0.5, 0.99, 1]) {
      for (let n = 1; n <= 12; n++) {
        const d = Math.min(BACKOFF_MAX_MS, 2000 * 2 ** (n - 1)), v = backoffMs(n, () => r);
        expect(v).toBeGreaterThanOrEqual(d / 2 - 1);
        expect(v).toBeLessThanOrEqual(d);
      }
    }
    expect(backoffMs(1, () => 0)).toBe(1000);
    expect(backoffMs(40, () => 1)).toBe(BACKOFF_MAX_MS);
  });
  it("429 busy (another tab holds the poll): a short quiet retry, no stop, no error escalation", async () => {
    const h = harness(() => 0);
    await h.start();
    await h.answer(feed({ latest: 5 }));
    await h.fail(new SyncError("busy", 429));
    expect(h.sleeps.at(-1)).toBe(1000);
    await h.wakeSleep();
    await h.fail(new SyncError("busy", 429));
    expect(h.sleeps.at(-1)).toBe(2000);
    expect(h.stops).toEqual([]);
    expect(h.c.state.errors).toBe(0);
    expect(h.c.state.busy).toBe(2);
    await h.wakeSleep();
    for (let i = 0; i < 6; i++) { await h.fail(new SyncError("busy", 429)); h.advance(60_000); await h.wakeSleep(); }
    expect(Math.max(...h.sleeps)).toBeLessThanOrEqual(15_000);
    await h.answer(feed({ events: [ev(6)], nextAfter: 6, latest: 6 }));
    expect(h.delivered).toHaveLength(1);
  });
  it("429 rate_limited waits at least 20 s", async () => {
    const h = harness(() => 0);
    await h.start();
    await h.answer(feed({ latest: 5 }));
    await h.fail(new SyncError("rate_limited", 429));
    expect(h.sleeps.at(-1)).toBeGreaterThanOrEqual(RATE_LIMITED_MS);
  });
  it("401 / 403 stop for good (the owner must sign in again) and say why; polling resumes only after setActive off → on", async () => {
    const h = harness();
    await h.start();
    await h.answer(feed({ latest: 5 }));
    await h.fail(new SyncError("unauthorized", 401));
    expect(h.stops).toEqual(["unauthorized"]);
    expect(h.polls).toHaveLength(2);
    await settle();
    expect(h.polls).toHaveLength(2);
    h.c.setActive(false); h.c.setActive(true);
    await settle();
    expect(h.polls).toHaveLength(3);
  });
  it("404 (the API has no feed: capability off) stops too, as `unsupported`", async () => {
    const h = harness();
    await h.start();
    await h.fail(new SyncError("not_found", 404));
    expect(h.stops).toEqual(["unsupported"]);
    expect(h.polls).toHaveLength(1);
  });
});

describe("self-pacing: never more than 5 polls in any 60 s", () => {
  it("the sixth poll within a minute is held back until the first one leaves the window", async () => {
    const h = harness(() => 0);
    await h.start();                                   // poll 1 (baseline)
    for (let i = 1; i < MAX_POLLS_PER_MIN; i++) await h.answer(feed({ latest: i, nextAfter: i })); // polls 2..5 start
    expect(h.polls).toHaveLength(MAX_POLLS_PER_MIN);
    h.advance(1000);
    await h.answer(feed({ latest: 9, nextAfter: 9 })); // the fifth answered: the sixth must wait
    expect(h.polls).toHaveLength(MAX_POLLS_PER_MIN);
    expect(h.sleeps).toHaveLength(1);
    expect(h.sleeps[0]).toBeGreaterThan(50_000);
    expect(h.sleeps[0]).toBeLessThanOrEqual(60_000);
    h.advance(60_000);
    await h.wakeSleep();
    expect(h.polls).toHaveLength(MAX_POLLS_PER_MIN + 1);
  });
});

describe("no permanent timers", () => {
  it("with the real pause: while a long poll is in flight there is NO timer at all; a pause exists only during a backoff and is cleared when inactive", async () => {
    vi.useFakeTimers();
    const polls: { reject: (e: unknown) => void; resolve: (f: SyncFeed) => void; signal?: AbortSignal }[] = [];
    const client = { poll: (_a: number, _w: number, signal?: AbortSignal) => new Promise<SyncFeed>((resolve, reject) => { polls.push({ resolve, reject, signal }); signal?.addEventListener("abort", () => reject(new SyncError("network", null, true))); }) };
    const c = createSyncController({ client }, { onEvents: () => {}, onResync: () => {} });
    c.setActive(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(vi.getTimerCount()).toBe(0);                // the baseline is in flight: no timer
    polls[0].resolve(feed({ latest: 3 }));
    await vi.advanceTimersByTimeAsync(0);
    expect(polls).toHaveLength(2);
    expect(vi.getTimerCount()).toBe(0);                // the long poll is in flight: still none
    polls[1].reject(new SyncError("unavailable", 503));
    await vi.advanceTimersByTimeAsync(0);
    expect(vi.getTimerCount()).toBe(1);                // the backoff pause (and only that)
    c.setActive(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(vi.getTimerCount()).toBe(0);                // inactive: nothing left running
    c.dispose();
  });
});

describe("parseFeed and the events client", () => {
  it("keeps only valid fields", () => {
    expect(parseFeed(null)).toEqual({ available: true, events: [], epoch: null, latest: null, nextAfter: null, more: false, truncated: false });
    const f = parseFeed({ available: false, epoch: "abcdef01", latest: 5, nextAfter: -1, more: true, events: [{ id: 1, type: "chat.final", at: 2, thread: T1 }, { id: -1, type: "x" }, { id: 2, type: 5 },
      { id: 3, type: "chat.error", thread: "../bad" }, "junk"] });
    expect(f).toEqual({ available: false, epoch: "abcdef01", latest: 5, nextAfter: null, more: true, truncated: false,
      events: [{ id: 1, type: "chat.final", at: 2, thread: T1 }, { id: 3, type: "chat.error", at: null, thread: null }] });
  });
  it("POSTs {after, wait} (never in the URL) with the abort signal, and maps failures", async () => {
    const seen: [string, RequestInit][] = [];
    const ctl = new AbortController();
    const ok = createEventsClient(async (url, init) => { seen.push([String(url), init!]); return new Response(JSON.stringify({ events: [], epoch: "abcdef01", latest: 4 }), { status: 200 }); });
    expect((await ok.poll(3, 20, ctl.signal)).latest).toBe(4);
    expect(seen[0][0]).toBe("/api/basht/events");
    expect(seen[0][1].method).toBe("POST");
    expect(JSON.parse(String(seen[0][1].body))).toEqual({ after: 3, wait: 20 });
    expect(seen[0][1].signal).toBe(ctl.signal);
    const busy = createEventsClient(async () => new Response(JSON.stringify({ error: "busy" }), { status: 429 }));
    await expect(busy.poll(0, 0)).rejects.toMatchObject({ code: "busy", httpStatus: 429 });
    const html = createEventsClient(async () => new Response("<html>", { status: 502 }));
    await expect(html.poll(0, 0)).rejects.toMatchObject({ code: "unavailable", httpStatus: 502 });
    const down = createEventsClient(async () => { throw new TypeError("offline"); });
    await expect(down.poll(0, 0)).rejects.toMatchObject({ code: "network", transport: true });
  });
});
