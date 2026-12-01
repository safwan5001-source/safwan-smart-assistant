// @vitest-environment happy-dom
/**
 * BASHT B6 (W), RENDERED (react-dom in happy-dom): the sync hook (visible/online only), the open conversation's merge by message id,
 * the search-hit window and its paging fallback, unread marks (optimistic, monotonic, stale answers ignored), and the global search
 * screen (every state, chips, stale answers, match marks, no raw HTML). The capability-off cases pin "absent = today's behaviour".
 */
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { readFileSync } from "node:fs";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/basht-client", async (orig) => {
  const m = await orig<typeof import("@/lib/basht-client")>();
  return { ...m, bashtClient: { ...m.bashtClient, status: async () => ({ enabled: true, authenticated: true }), sessions: sessionsMock } };
});
const sessionsMock = vi.hoisted(() => vi.fn(async () => []));

import { useBashtThread } from "@/features/chat/use-basht";
import { useBashtSync } from "@/features/chat/use-basht-sync";
import { useThreadList } from "@/features/chat/use-thread-list";
import GlobalSearch from "@/features/search/global-search";
import { createThreadSlots, ThreadError, type BashtThread, type GlobalSearchResult, type ThreadsClient } from "@/lib/basht-threads";
import { SyncError, type EventsClient, type SyncFeed } from "@/lib/basht-sync";
import { BashtError, type BashtMessage } from "@/lib/basht-client";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const A = "0123456789abcdef0123456789abcdef", B = "fedcba9876543210fedcba9876543210";
const tick = (ms = 0) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
let unmounts: (() => void)[] = [];
afterEach(() => { for (const u of unmounts) u(); unmounts = []; vi.useRealTimers(); document.body.innerHTML = ""; setVisible("visible"); setOnline(true); });
beforeAll(async () => { await import("@/features/chat/sync-runner"); }); // (the hook loads its runner on demand: warm, so a test's first tick is enough)
beforeEach(() => { sessionsMock.mockClear(); });

function render<P, R>(hook: (p: P) => R, props: P) {
  const out = { current: undefined as unknown as R, props };
  function C() { out.current = hook(out.props); return null; }
  const el = document.createElement("div");
  let root!: Root;
  act(() => { root = createRoot(el); root.render(createElement(C)); });
  const unmount = () => act(() => root.unmount());
  unmounts.push(unmount);
  return { out, rerender: async (p: P) => { out.props = p; await act(async () => { root.render(createElement(C)); }); }, unmount };
}
function setVisible(v: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => v });
  document.dispatchEvent(new Event("visibilitychange"));
}
function setOnline(on: boolean) {
  Object.defineProperty(navigator, "onLine", { configurable: true, get: () => on });
  window.dispatchEvent(new Event(on ? "online" : "offline"));
}

const row = (id: string, role: "user" | "assistant", text: string, at: number): BashtMessage => ({ id, role, text, at });
const feed = (over: Partial<SyncFeed> = {}): SyncFeed => ({ available: true, events: [], epoch: "aaaaaa01", latest: 0, nextAfter: null, more: false, truncated: false, ...over });

// ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("useBashtSync: only while visible and online, and only when enabled", () => {
  function client() {
    const polls: { after: number; wait: number; signal?: AbortSignal; resolve: (f: SyncFeed) => void }[] = [];
    const c: EventsClient = { poll: (after, wait, signal) => new Promise<SyncFeed>((resolve, reject) => {
      polls.push({ after, wait, signal, resolve });
      signal?.addEventListener("abort", () => reject(new SyncError("network", null, true)));
    }) };
    return { c, polls };
  }
  const handlers = () => ({ onEvents: vi.fn(), onResync: vi.fn() });

  it("capability off (enabled=false): no request is ever made, however the page changes", async () => {
    const { c, polls } = client();
    render(() => useBashtSync(false, handlers(), { client: c }), {});
    await tick();
    setVisible("hidden"); setVisible("visible"); setOnline(false); setOnline(true);
    await tick();
    expect(polls).toHaveLength(0);
  });
  it("enabled and visible: a baseline, then long polls; hidden aborts the one in flight and polls nothing; visible resumes and re-reads", async () => {
    const { c, polls } = client();
    const h = handlers();
    render(() => useBashtSync(true, h, { client: c }), {});
    await tick();
    expect(polls).toHaveLength(1);
    polls[0].resolve(feed({ latest: 4 }));
    await tick();
    expect(polls).toHaveLength(2);
    expect(polls[1]).toMatchObject({ after: 4, wait: 20 });
    setVisible("hidden");
    await tick();
    expect(polls[1].signal!.aborted).toBe(true);
    await tick(30);
    expect(polls).toHaveLength(2); // nothing while hidden
    expect(h.onResync).not.toHaveBeenCalled();
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.now() + 10_000);
    setVisible("visible");
    await tick();
    expect(h.onResync).toHaveBeenCalledWith("visible");
    expect(polls).toHaveLength(3);
    expect(polls[2].after).toBe(4); // from the same cursor
  });
  it("offline stops it; online starts it again", async () => {
    const { c, polls } = client();
    render(() => useBashtSync(true, handlers(), { client: c }), {});
    await tick();
    expect(polls).toHaveLength(1);
    setOnline(false);
    await tick();
    expect(polls[0].signal!.aborted).toBe(true);
    setOnline(true);
    await tick();
    expect(polls).toHaveLength(2);
  });
  it("starts hidden → polls nothing until the page is visible", async () => {
    setVisible("hidden");
    const { c, polls } = client();
    render(() => useBashtSync(true, handlers(), { client: c }), {});
    await tick(10);
    expect(polls).toHaveLength(0);
    setVisible("visible");
    await tick();
    expect(polls).toHaveLength(1);
  });
  it("unmount aborts and removes every listener; switching `enabled` off aborts", async () => {
    const { c, polls } = client();
    const r = render((p: { on: boolean }) => useBashtSync(p.on, handlers(), { client: c }), { on: true });
    await tick();
    await r.rerender({ on: false });
    expect(polls[0].signal!.aborted).toBe(true);
    setVisible("hidden"); setVisible("visible");
    await tick();
    expect(polls).toHaveLength(1);
  });
  it("the newest handlers are called without rebuilding the controller", async () => {
    const { c, polls } = client();
    const first = handlers(), second = handlers();
    const r = render((p: { h: ReturnType<typeof handlers> }) => useBashtSync(true, p.h, { client: c }), { h: first });
    await tick();
    polls[0].resolve(feed({ latest: 1 }));
    await tick();
    await r.rerender({ h: second });
    polls[1].resolve(feed({ events: [{ id: 2, type: "chat.final", at: 1, thread: A }], nextAfter: 2, latest: 2 }));
    await tick();
    expect(first.onEvents).not.toHaveBeenCalled();
    expect(second.onEvents).toHaveBeenCalledTimes(1);
    expect(polls).toHaveLength(3);
  });
});

// ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
function fakeThreads(over: Record<string, unknown> = {}) {
  const c = {
    history: vi.fn(async (_tid: string, _o?: unknown) => ({ messages: [] as BashtMessage[], earlier: null as string | null })),
    pendingSends: vi.fn(async () => []),
    run: vi.fn(async () => ({ status: "running" as const, text: "", failed: false, steps: [], state: "accepted" as const, interrupted: false, resumed: null, located: true })),
    ...over,
  };
  return c as unknown as Omit<ThreadsClient, keyof typeof c> & typeof c;
}
async function mountThread(client: unknown, tid: string | null = A, historyAround = false) {
  const slots = createThreadSlots();
  const r = render((p: { tid: string | null }) => useBashtThread(true, p.tid, { slots, client: client as ThreadsClient, historyAround }), { tid });
  await tick(); await tick();
  return { ...r, slots };
}

describe("the open conversation re-reads its NEWEST page on an event and merges by message id (syncLatest)", () => {
  it("a reply from another device appears once; nothing is duplicated; the sessions list is not re-read", async () => {
    const m1 = row("row000001", "user", "سؤال", 1), m2 = row("row000002", "assistant", "جواب", 2), m3 = row("row000003", "user", "تابع", 3), m4 = row("row000004", "assistant", "رد", 4);
    const client = fakeThreads({ history: vi.fn(async () => ({ messages: [m1, m2], earlier: null })) });
    const h = await mountThread(client);
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000001", "row000002"]);
    const sessionsBefore = sessionsMock.mock.calls.length;
    client.history.mockImplementation(async () => ({ messages: [m1, m2, m3, m4], earlier: null }));
    await act(async () => { await h.out.current.syncLatest(); });
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000001", "row000002", "row000003", "row000004"]);
    // the same event again (a repeated delivery): still no duplicate
    await act(async () => { await h.out.current.syncLatest(); await h.out.current.syncLatest(); });
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000001", "row000002", "row000003", "row000004"]);
    expect(sessionsMock.mock.calls.length).toBe(sessionsBefore);
  });
  it("rows that slid off the newest page stay (earlier rows already paged in are never lost)", async () => {
    const mk = (n: number) => row(`row${String(n).padStart(6, "0")}`, n % 2 ? "user" : "assistant", `m${n}`, n);
    const first = Array.from({ length: 4 }, (_, i) => mk(i + 3)); // 3..6, earlier cursor
    const client = fakeThreads({ history: vi.fn(async (_t: string, o?: unknown) => (o === "before000003" ? { messages: [mk(1), mk(2)], earlier: null } : { messages: first, earlier: "before000003" })) });
    const h = await mountThread(client);
    await act(async () => { await h.out.current.loadEarlier(); });
    expect(h.out.current.messages!.map((m) => m.id)).toHaveLength(6);
    // the newest page moves forward by two rows (3 and 4 slide off it)
    client.history.mockImplementation(async () => ({ messages: [mk(5), mk(6), mk(7), mk(8)], earlier: "before000005" }));
    await act(async () => { await h.out.current.syncLatest(); });
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000001", "row000002", "row000003", "row000004", "row000005", "row000006", "row000007", "row000008"]);
  });
  it("not while this device's own run is polling this conversation (it reloads itself when it ends)", async () => {
    const client = fakeThreads();
    const h = await mountThread(client);
    h.slots.update(A, () => ({ activeRun: { id: "d65fc949-4113-4cbe-a1a1-29f47545d14c", tid: A, prompt: "x", at: 1 } }));
    const calls = client.history.mock.calls.length;
    await act(async () => { await h.out.current.syncLatest(); });
    expect(client.history.mock.calls.length).toBe(calls);
  });
  it("a stale answer never lands over a newer one", async () => {
    let release!: (v: { messages: BashtMessage[]; earlier: null }) => void;
    const client = fakeThreads({ history: vi.fn(async () => ({ messages: [row("row000001", "user", "a", 1)], earlier: null })) });
    const h = await mountThread(client);
    client.history.mockImplementationOnce(() => new Promise((res) => { release = res; })); // the slow, older read
    const slow = h.out.current.syncLatest();
    client.history.mockImplementationOnce(async () => ({ messages: [row("row000001", "user", "a", 1), row("row000002", "assistant", "b", 2)], earlier: null }));
    await act(async () => { await h.out.current.syncLatest(); });
    await act(async () => { release({ messages: [row("row000001", "user", "a", 1)], earlier: null }); await slow; });
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000001", "row000002"]);
  });
});

describe("a search hit in an app conversation (jumpTo)", () => {
  const mk = (n: number) => row(`row${String(n).padStart(6, "0")}`, n % 2 ? "user" : "assistant", `m${n}`, n);
  it("the API knows `around` (capability history_around): the window around the hit is shown (read-only banner), focus requested; «العودة إلى الأحدث» leaves it", async () => {
    const newest = [mk(98), mk(99), mk(100)];
    const client = fakeThreads({ history: vi.fn(async (_t: string, o?: unknown) => (o && typeof o === "object" && "around" in o ? { messages: [mk(9), mk(10), mk(11)], earlier: "before000009", later: "row000011" } : { messages: newest, earlier: "before000098" })) });
    const h = await mountThread(client, A, true);
    await act(async () => { await h.out.current.jumpTo("row000010"); });
    expect(client.history).toHaveBeenCalledWith(A, { around: "row000010" });
    expect(h.out.current.windowed).toBe(true);
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000009", "row000010", "row000011"]);
    expect(h.out.current.focusId).toBe("row000010");
    // while the window is on screen a sync event must not pull the reader back to the newest page
    const calls = client.history.mock.calls.length;
    await act(async () => { await h.out.current.syncLatest(); });
    expect(client.history.mock.calls.length).toBe(calls);
    await act(async () => { h.out.current.backToLatest(); }); await tick();
    expect(h.out.current.windowed).toBe(false);
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000098", "row000099", "row000100"]);
  });
  it("without the capability `around` is never asked: earlier pages are read back until the message appears", async () => {
    const pages: Record<string, { messages: BashtMessage[]; earlier: string | null }> = {
      before000098: { messages: [mk(95), mk(96), mk(97)], earlier: "before000095" },
      before000095: { messages: [mk(92), mk(93), mk(94)], earlier: "before000092" },
    };
    const client = fakeThreads({ history: vi.fn(async (_t: string, o?: unknown) => (typeof o === "string" ? pages[o] : { messages: [mk(98), mk(99), mk(100)], earlier: "before000098" })) });
    const h = await mountThread(client);
    await act(async () => { await h.out.current.jumpTo("row000093"); });
    expect(client.history.mock.calls.some((c) => typeof c[1] === "object" && c[1] !== null && "around" in c[1])).toBe(false);
    expect(h.out.current.windowed).toBe(false);
    expect(h.out.current.messages!.map((m) => m.id)).toContain("row000093");
    expect(h.out.current.focusId).toBe("row000093");
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000092", "row000093", "row000094", "row000095", "row000096", "row000097", "row000098", "row000099", "row000100"]);
  });
  it("not found within the bound: says so, keeps what was read", async () => {
    let n = 100;
    const client = fakeThreads({ history: vi.fn(async (_t: string, o?: unknown) => {
      if (typeof o === "string") { n -= 3; return { messages: [mk(n), mk(n + 1), mk(n + 2)], earlier: `before${String(n).padStart(6, "0")}` }; }
      return { messages: [mk(98), mk(99), mk(100)], earlier: "before000098" };
    }) });
    const h = await mountThread(client);
    await act(async () => { await h.out.current.jumpTo("row000001"); });
    expect(h.out.current.error).toContain("جزء أقدم");
    expect(client.history.mock.calls.length).toBeLessThanOrEqual(1 + 1 + 8); // load + around + at most 8 earlier pages
    expect(h.out.current.messages!.length).toBeGreaterThan(3);
  });
  describe("E2: one `around` request, then up with `earlier` and down with `later` (600 rows)", () => {
    const N = 600;
    const id = (n: number) => `row${String(n).padStart(6, "0")}`;
    /** a fake of the API: the newest page, `before` pages and `around` windows of ±W rows over rows 1..N. */
    const api = (W = 10) => vi.fn(async (_t: string, o?: unknown) => {
      const span = (lo: number, hi: number) => Array.from({ length: Math.max(0, hi - lo + 1) }, (_, i) => mk(lo + i));
      if (o && typeof o === "object" && "around" in o) {
        const at = Number(String((o as { around: string }).around).slice(3));
        if (at < 1 || at > N) return { messages: [], earlier: null, later: null, found: false };
        const lo = Math.max(1, at - W), hi = Math.min(N, at + W);
        return { messages: span(lo, hi), earlier: lo > 1 ? id(lo) : null, later: hi < N ? id(hi) : null, found: true };
      }
      if (typeof o === "string") { const at = Number(o.slice(3)); const lo = Math.max(1, at - 2 * W); return { messages: span(lo, at - 1), earlier: lo > 1 ? id(lo) : null }; }
      return { messages: span(N - 2, N), earlier: id(N - 2) };
    });
    const ids = (h: { out: { current: { messages: BashtMessage[] | null } } }) => h.out.current.messages!.map((m) => Number((m.id ?? "").slice(3)));
    it("a hit at message #3: ONE request opens the window at the hit; down continues without gaps or repeats to the newest row", async () => {
      const client = fakeThreads({ history: api() });
      const h = await mountThread(client, A, true);
      const before = client.history.mock.calls.length;
      await act(async () => { await h.out.current.jumpTo(id(3)); });
      expect(client.history.mock.calls.length - before).toBe(1);
      expect(client.history).toHaveBeenLastCalledWith(A, { around: id(3) });
      expect(h.out.current.windowed).toBe(true); expect(h.out.current.focusId).toBe(id(3));
      expect(ids(h)[0]).toBe(1); expect(h.out.current.hasEarlier).toBe(false); expect(h.out.current.hasLater).toBe(true);
      for (let i = 0; i < 100 && h.out.current.hasLater; i++) await act(async () => { await h.out.current.loadLater(); });
      expect(h.out.current.hasLater).toBe(false);
      expect(ids(h)).toEqual(Array.from({ length: N }, (_, i) => i + 1)); // 1..600 once each, in order
      expect(h.out.current.windowed).toBe(true); // still the read-only window: «العودة إلى الأحدث» leaves it
    });
    it("a hit in the middle: up pages prepend (earlier), down pages append (later); no gap, no duplicate, reading order kept", async () => {
      const client = fakeThreads({ history: api() });
      const h = await mountThread(client, A, true);
      await act(async () => { await h.out.current.jumpTo(id(300)); });
      expect(ids(h)).toEqual(Array.from({ length: 21 }, (_, i) => 290 + i));
      await act(async () => { await h.out.current.loadEarlier(); });
      await act(async () => { await h.out.current.loadLater(); });
      await act(async () => { await h.out.current.loadLater(); });
      const got = ids(h);
      expect(got).toEqual([...got].sort((a, b) => a - b));
      expect(new Set(got).size).toBe(got.length);
      expect(got[0]).toBeLessThan(290); expect(got.at(-1)).toBeGreaterThan(310);
      for (let i = 1; i < got.length; i++) expect(got[i]).toBe(got[i - 1] + 1); // contiguous
    });
    it("loadLater does nothing outside a window, while one is in flight, or after «العودة إلى الأحدث»; the newest page then replaces the window", async () => {
      const client = fakeThreads({ history: api() });
      const h = await mountThread(client, A, true);
      const c0 = client.history.mock.calls.length;
      await act(async () => { await h.out.current.loadLater(); });
      expect(client.history.mock.calls.length).toBe(c0);
      await act(async () => { await h.out.current.jumpTo(id(300)); });
      await act(async () => { await Promise.all([h.out.current.loadLater(), h.out.current.loadLater()]); });
      expect(client.history.mock.calls.filter((c) => typeof c[1] === "object" && c[1] !== null && (c[1] as { around: string }).around === id(310)).length).toBe(1);
      await act(async () => { h.out.current.backToLatest(); }); await tick();
      expect(h.out.current.windowed).toBe(false); expect(h.out.current.hasLater).toBe(false);
      expect(ids(h)).toEqual([598, 599, 600]);
    });
    it("a failed read keeps the cursor and says so (laterFailed); the next call retries and continues", async () => {
      const history = api();
      const client = fakeThreads({ history });
      const h = await mountThread(client, A, true);
      await act(async () => { await h.out.current.jumpTo(id(300)); });
      history.mockImplementationOnce(async () => { throw new BashtError("unavailable"); });
      await act(async () => { await h.out.current.loadLater(); });
      expect(h.out.current.laterFailed).toBe(true); expect(h.out.current.hasLater).toBe(true); expect(h.out.current.error).not.toBe("");
      await act(async () => { await h.out.current.loadLater(); });
      expect(h.out.current.laterFailed).toBe(false); expect(ids(h).at(-1)).toBe(320);
    });
    it("a read that brings nothing new ends the walk (never a loop)", async () => {
      const history = api();
      const client = fakeThreads({ history });
      const h = await mountThread(client, A, true);
      await act(async () => { await h.out.current.jumpTo(id(300)); });
      history.mockImplementation(async (_t: string, o?: unknown) => (o && typeof o === "object" ? { messages: [mk(310)], earlier: null, later: id(310), found: true } : { messages: [], earlier: null }));
      await act(async () => { await h.out.current.loadLater(); });
      expect(h.out.current.hasLater).toBe(false);
    });
    it("a newer pick supersedes a read in flight: its rows never land in the other window", async () => {
      const history = api();
      const client = fakeThreads({ history });
      const h = await mountThread(client, A, true);
      await act(async () => { await h.out.current.jumpTo(id(300)); });
      let release!: () => void;
      const real = history.getMockImplementation()!;
      history.mockImplementationOnce(async (t: string, o?: unknown) => { await new Promise<void>((r) => { release = r; }); return real(t, o); });
      let slow!: Promise<void>;
      await act(async () => { slow = h.out.current.loadLater(); await tick(); });
      await act(async () => { await h.out.current.jumpTo(id(50)); });
      await act(async () => { release(); await slow; });
      expect(ids(h)).toEqual(Array.from({ length: 21 }, (_, i) => 40 + i)); // only the window of the newer pick
    });
    it("the capability on but the API/engine refuses (not_supported, or any error): the paging fallback still opens the hit", async () => {
      const pages: Record<string, { messages: BashtMessage[]; earlier: string | null }> = { before000098: { messages: [mk(95), mk(96), mk(97)], earlier: "before000095" }, before000095: { messages: [mk(92), mk(93), mk(94)], earlier: null } };
      const client = fakeThreads({ history: vi.fn(async (_t: string, o?: unknown) => {
        if (o && typeof o === "object") throw new BashtError("not_supported");
        return typeof o === "string" ? pages[o] : { messages: [mk(98), mk(99), mk(100)], earlier: "before000098" };
      }) });
      const h = await mountThread(client, A, true);
      await act(async () => { await h.out.current.jumpTo(id(93)); });
      expect(h.out.current.windowed).toBe(false); expect(h.out.current.focusId).toBe(id(93));
      expect(ids(h)).toContain(93);
    });
    it("found:false: the message is gone from the conversation, says so (no paging back for nothing)", async () => {
      const client = fakeThreads({ history: api() });
      const h = await mountThread(client, A, true);
      const calls = client.history.mock.calls.length;
      await act(async () => { await h.out.current.jumpTo("row999999"); });
      expect(client.history.mock.calls.length - calls).toBe(1);
      expect(h.out.current.error).toContain("لم تعد"); expect(h.out.current.windowed).toBe(false);
    });
  });
  it("a hit already on screen just takes focus (no request)", async () => {
    const client = fakeThreads({ history: vi.fn(async () => ({ messages: [mk(1), mk(2)], earlier: null })) });
    const h = await mountThread(client);
    const calls = client.history.mock.calls.length;
    await act(async () => { await h.out.current.jumpTo("row000002"); });
    expect(client.history.mock.calls.length).toBe(calls);
    expect(h.out.current.focusId).toBe("row000002");
  });
});

// ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
const thread = (tid: string, over: Partial<BashtThread> = {}): BashtThread => ({ tid, legacy: tid === "legacy", title: "محادثة", titleSource: "default", pinned: false, pinnedAt: null,
  archived: false, archivedAt: null, hidden: false, hiddenAt: null, lastActivityAt: 1000, lastReadAt: null, createdAt: 1, version: 1, ...over });
function fakeList(threads: BashtThread[], over: Record<string, unknown> = {}) {
  const c = {
    list: vi.fn(async () => ({ threads, nextCursor: null as string | null })),
    state: vi.fn(async () => ({})),
    read: vi.fn(async (tid: string) => ({ tid, lastReadAt: 2000, unread: false })),
    ...over,
  };
  return c as unknown as Omit<ThreadsClient, keyof typeof c> & typeof c;
}
async function mountList(client: unknown, unreadOn: boolean) {
  const r = render((p: { on: boolean }) => useThreadList(true, client as ThreadsClient, p.on), { on: unreadOn });
  await tick(); await tick();
  return r;
}

describe("unread (read_state): optimistic, monotonic, stale answers ignored", () => {
  it("capability off: no dot for anything, and marking calls nothing (today's behaviour)", async () => {
    const t = thread(A, { unread: true });
    const client = fakeList([t]);
    const h = await mountList(client, false);
    expect(h.out.current.isUnread(t)).toBe(false);
    act(() => h.out.current.markReadNow(t));
    expect(client.read).not.toHaveBeenCalled();
  });
  it("unread → one tap clears it at once, threads/read is called ONCE; a second mark of the same state calls nothing", async () => {
    const t = thread(A, { unread: true });
    const client = fakeList([t]);
    const h = await mountList(client, true);
    expect(h.out.current.isUnread(t)).toBe(true);
    expect(h.out.current.isUnread(thread(B, { unread: false }))).toBe(false);
    act(() => h.out.current.markReadNow(t));
    expect(h.out.current.isUnread(t)).toBe(false); // optimistic, before the answer
    await tick();
    act(() => h.out.current.markReadNow(t)); act(() => h.out.current.markReadNow(t));
    expect(client.read).toHaveBeenCalledTimes(1);
    expect(client.read).toHaveBeenCalledWith(A);
  });
  it("activity AFTER the mark shows as unread again (the list still says unread, with a later time)", async () => {
    const t = thread(A, { unread: true, lastActivityAt: 1000 });
    const client = fakeList([t]);
    const h = await mountList(client, true);
    act(() => h.out.current.markReadNow(t));
    expect(h.out.current.isUnread(thread(A, { unread: true, lastActivityAt: 1000 }))).toBe(false);
    expect(h.out.current.isUnread(thread(A, { unread: true, lastActivityAt: 1001 }))).toBe(true);
    act(() => h.out.current.markReadNow(thread(A, { unread: true, lastActivityAt: 1001 })));
    expect(client.read).toHaveBeenCalledTimes(2);
  });
  it("a failed call takes the mark back; but a stale failure never undoes a newer mark", async () => {
    let failFirst!: (e: unknown) => void;
    const client = fakeList([thread(A)], { read: vi.fn().mockImplementationOnce(() => new Promise((_, rej) => { failFirst = rej; })).mockResolvedValue({ tid: A, lastReadAt: 3, unread: false }) });
    const h = await mountList(client, true);
    const t1 = thread(A, { unread: true, lastActivityAt: 1000 }), t2 = thread(A, { unread: true, lastActivityAt: 2000 });
    act(() => h.out.current.markReadNow(t1));
    act(() => h.out.current.markReadNow(t2));                       // a newer mark while the first is in flight
    await act(async () => { failFirst(new ThreadError("unavailable")); await Promise.resolve(); });
    await tick();
    expect(h.out.current.isUnread(t2)).toBe(false);                  // the stale failure did not undo it
    // and a lone failure reverts
    const client2 = fakeList([thread(B)], { read: vi.fn(async () => { throw new ThreadError("unavailable"); }) });
    const h2 = await mountList(client2, true);
    const tb = thread(B, { unread: true });
    act(() => h2.out.current.markReadNow(tb));
    await tick();
    expect(h2.out.current.isUnread(tb)).toBe(true);
  });
  it("a read conversation (unread false) is never marked", async () => {
    const client = fakeList([thread(A)]);
    const h = await mountList(client, true);
    act(() => h.out.current.markReadNow(thread(A, { unread: false })));
    act(() => h.out.current.markReadNow(thread(A)));
    expect(client.read).not.toHaveBeenCalled();
  });
});

// ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
describe("GlobalSearch (search_v2)", () => {
  const result = (over: Partial<GlobalSearchResult> = {}): GlobalSearchResult => ({ results: [], truncated: false, indexing: false, ...over });
  const hit = (over: Record<string, unknown> = {}) => ({ source: "app" as const, tid: A, messageId: "row000007", role: "assistant" as const, at: Date.now() - 3 * 3600_000, snippet: "موعد الاجتماع غدًا", ...over });
  function fakeSearch(impl: (b: { q: string; sources?: string[]; fromMs?: number }, s?: AbortSignal) => Promise<GlobalSearchResult>) {
    return { searchAll: vi.fn(impl) } as unknown as ThreadsClient & { searchAll: ReturnType<typeof vi.fn> };
  }
  function mount(client: unknown, onOpen = vi.fn()) {
    const el = document.createElement("div");
    document.body.appendChild(el);
    let root!: Root;
    act(() => { root = createRoot(el); root.render(createElement(GlobalSearch, { client: client as ThreadsClient, onOpen })); });
    unmounts.push(() => act(() => root.unmount()));
    return { el, onOpen };
  }
  const type = async (el: HTMLElement, text: string) => {
    const input = el.querySelector("input")!;
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      set.call(input, text); input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  };
  const status = (el: HTMLElement) => el.querySelector('[data-testid="gs-status"]')!.textContent;
  const chip = (el: HTMLElement, label: string) => [...el.querySelectorAll("button.gs-chip")].find((b) => b.textContent === label) as HTMLButtonElement;
  const settle = async (ms = 450) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); };
  beforeEach(() => { vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] }); });

  it("idle under three letters: no request; the four source chips and four date chips are there, «الكل» pressed", async () => {
    const client = fakeSearch(async () => result());
    const { el } = mount(client);
    await type(el, "اج"); await settle();
    expect(client.searchAll).not.toHaveBeenCalled();
    expect(el.textContent).toContain("اكتب 3 أحرف على الأقل");
    expect([...el.querySelectorAll("button.gs-chip")].map((b) => b.textContent)).toEqual(["الكل", "محادثات التطبيق", "الرئيسية", "واتساب", "اليوم", "7 أيام", "30 يومًا", "الكل"]);
    expect([...el.querySelectorAll('button[aria-pressed="true"]')].map((b) => b.textContent)).toEqual(["الكل", "الكل"]);
    expect(el.querySelector("input")!.getAttribute("aria-label")).toBe("ابحث في المحادثات");
    expect(el.querySelectorAll('[role="group"]')).toHaveLength(2);
  });
  it("typing is debounced (one request after the pause), the match is marked, the count is announced, a badge/role/time show", async () => {
    const client = fakeSearch(async () => result({ results: [hit(), hit({ source: "whatsapp_owner", tid: null, messageId: "wa-000001", role: "user", snippet: "الاجتماع مع سالم" })] }));
    const { el } = mount(client);
    await type(el, "اجت"); await type(el, "اجتم"); await type(el, "اجتماع");
    await settle(100);
    expect(client.searchAll).not.toHaveBeenCalled();
    await settle(400);
    expect(client.searchAll).toHaveBeenCalledTimes(1);
    expect(client.searchAll.mock.calls[0][0]).toEqual({ q: "اجتماع" });
    const marks = [...el.querySelectorAll("mark")].map((m) => m.textContent);
    expect(marks).toEqual(["اجتماع", "اجتماع"]); // «الاجتماع» → the part that matches
    expect(status(el)).toBe("نتيجتان");
    const items = [...el.querySelectorAll(".gs-hit")];
    expect(items).toHaveLength(2);
    expect(items[0].querySelector(".gs-badge")!.textContent).toBe("محادثات التطبيق");
    expect(items[0].textContent).toContain("باشت");
    expect(items[1].querySelector(".gs-badge")!.textContent).toBe("واتساب");
    expect(items[1].textContent).toContain("أنت");
    expect(items[0].querySelector("time")!.getAttribute("datetime")).toMatch(/^\d{4}-/);
    expect(el.querySelector("ul.gs-list")!.getAttribute("aria-label")).toBe("نتائج البحث");
  });
  it("a snippet is TEXT: markup in it is shown as text, never run (React elements only)", async () => {
    const evil = '<img src=x onerror="alert(1)"> <b>خطر</b> الاجتماع';
    const client = fakeSearch(async () => result({ results: [hit({ snippet: evil })] }));
    const { el } = mount(client);
    await type(el, "الاجتماع"); await settle();
    expect(el.querySelector(".gs-snippet img")).toBeNull();
    expect(el.querySelector(".gs-snippet b")).toBeNull();
    expect(el.querySelector(".gs-snippet")!.textContent).toBe(evil);
    expect(readFileSync("features/search/global-search.tsx", "utf8")).not.toContain("dangerouslySetInnerHTML");
  });
  it("source and date chips search at once with the contract's fields (sources only when not «الكل»; from_ms from the date)", async () => {
    const client = fakeSearch(async () => result());
    const { el } = mount(client);
    await type(el, "تقرير"); await settle();
    expect(client.searchAll.mock.calls[0][0]).toEqual({ q: "تقرير" });
    await act(async () => { chip(el, "واتساب").click(); }); await settle(350);
    expect(client.searchAll.mock.calls[1][0]).toEqual({ q: "تقرير", sources: ["whatsapp_owner"] });
    await act(async () => { chip(el, "7 أيام").click(); }); await settle(350);
    const b = client.searchAll.mock.calls[2][0];
    expect(b.sources).toEqual(["whatsapp_owner"]);
    expect(Math.abs(Date.now() - b.fromMs - 7 * 86_400_000)).toBeLessThan(2000); // (fake time moved a little while it waited)
    await act(async () => { chip(el, "اليوم").click(); }); await settle(350);
    const t = client.searchAll.mock.calls[3][0];
    expect(new Date(t.fromMs).getHours()).toBe(0);
    expect(chip(el, "اليوم").getAttribute("aria-pressed")).toBe("true");
    expect(chip(el, "7 أيام").getAttribute("aria-pressed")).toBe("false");
  });
  it("no results; indexing («جاري الفهرسة»); truncated («النتائج مقتطعة»); each says so and is announced", async () => {
    let answer: GlobalSearchResult = result();
    const client = fakeSearch(async () => answer);
    const { el } = mount(client);
    await type(el, "لا شيء"); await settle();
    expect(el.querySelector('[data-state="empty"]')!.textContent).toContain("لا نتائج مطابقة");
    expect(status(el)).toBe("لا نتائج مطابقة.");
    answer = result({ indexing: true });
    await act(async () => { chip(el, "الرئيسية").click(); }); await settle(350);
    expect(el.querySelector('[data-state="indexing"]')!.textContent).toContain("جاري الفهرسة");
    expect(el.querySelector('[data-state="empty"]')).toBeNull(); // «لا نتائج» is not said while it is still indexing
    expect(status(el)).toBe("جاري الفهرسة");
    answer = result({ truncated: true, results: [hit(), hit({ messageId: "row000008" })] });
    await act(async () => { chip(el, "الكل").click(); }); await settle(350);
    expect(el.querySelector('[data-state="truncated"]')!.textContent).toContain("النتائج مقتطعة");
    expect(status(el)).toBe("نتيجتان (مقتطعة)");
  });
  it("an error says so and «أعد المحاولة» searches again", async () => {
    let fail = true;
    const client = fakeSearch(async () => { if (fail) throw new ThreadError("rate_limited"); return result({ results: [hit()] }); });
    const { el } = mount(client);
    await type(el, "تقرير"); await settle();
    expect(el.querySelector('[data-state="error"]')!.textContent).toContain("تعذّر البحث");
    expect(status(el)).toBe("تعذّر البحث الآن.");
    fail = false;
    await act(async () => { (el.querySelector('[data-state="error"] button') as HTMLButtonElement).click(); }); await settle(0);
    expect(el.querySelector('[data-state="error"]')).toBeNull();
    expect(el.querySelectorAll(".gs-hit")).toHaveLength(1);
    expect(client.searchAll).toHaveBeenCalledTimes(2);
  });
  it("a stale answer never replaces a newer search, and the older request is aborted", async () => {
    const signals: AbortSignal[] = [];
    let first!: (r: GlobalSearchResult) => void;
    const client = fakeSearch((b, s) => { signals.push(s!); return b.q === "قديم" ? new Promise((res) => { first = res; }) : Promise.resolve(result({ results: [hit({ snippet: "جديد" })] })); });
    const { el } = mount(client);
    await type(el, "قديم"); await settle();
    await type(el, "جديد"); await settle();
    expect(signals[0].aborted).toBe(true);
    await act(async () => { first(result({ results: [hit({ snippet: "نتيجة قديمة" })] })); await Promise.resolve(); });
    expect(el.textContent).toContain("جديد");
    expect(el.textContent).not.toContain("نتيجة قديمة");
  });
  it("clearing the box goes back to idle and drops what was shown", async () => {
    const client = fakeSearch(async () => result({ results: [hit()] }));
    const { el } = mount(client);
    await type(el, "الاجتماع"); await settle();
    expect(el.querySelectorAll(".gs-hit")).toHaveLength(1);
    await type(el, ""); await settle(0);
    expect(el.querySelectorAll(".gs-hit")).toHaveLength(0);
    expect(status(el)).toBe("");
  });
  it("opening a hit hands it to the container; the hit buttons are real buttons (keyboard) and the status line is polite", async () => {
    const onOpen = vi.fn();
    const client = fakeSearch(async () => result({ results: [hit()] }));
    const { el } = mount(client, onOpen);
    await type(el, "الاجتماع"); await settle();
    (el.querySelector("button.gs-hit") as HTMLButtonElement).click();
    expect(onOpen).toHaveBeenCalledWith(expect.objectContaining({ source: "app", tid: A, messageId: "row000007" }), `/chat?c=${A}&m=row000007`);
    const live = el.querySelector('[data-testid="gs-status"]')!;
    expect(live.getAttribute("role")).toBe("status");
    expect(live.getAttribute("aria-live")).toBe("polite");
  });
  it("the scope line never says «هذا الجهاز فقط» (it is a server search)", async () => {
    const { el } = mount(fakeSearch(async () => result()));
    expect(el.textContent).not.toContain("هذا الجهاز فقط");
    expect(el.textContent).toContain("على الخادم");
  });
});


describe("GlobalSearch: the search budget (3 letters, one pause, one request in flight, quiet 429)", () => {
  const result = (over: Partial<GlobalSearchResult> = {}): GlobalSearchResult => ({ results: [], truncated: false, indexing: false, ...over });
  function fakeSearch(impl: (b: { q: string; sources?: string[] }, s?: AbortSignal) => Promise<GlobalSearchResult>) {
    return { searchAll: vi.fn(impl) } as unknown as ThreadsClient & { searchAll: ReturnType<typeof vi.fn> };
  }
  function mount(client: ThreadsClient, props: Record<string, unknown> = {}) {
    const el = document.createElement("div");
    document.body.appendChild(el);
    let root!: Root;
    const render = (p: Record<string, unknown>) => act(() => { root.render(createElement(GlobalSearch, { client, onOpen: vi.fn(), ...p })); });
    act(() => { root = createRoot(el); });
    render(props);
    unmounts.push(() => act(() => root.unmount()));
    return { el, rerender: render };
  }
  const type = async (el: HTMLElement, text: string) => {
    const input = el.querySelector("input")!;
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, text); input.dispatchEvent(new Event("input", { bubbles: true })); });
  };
  const advance = async (ms: number) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); };
  const chip = (el: HTMLElement, label: string, i = 0) => [...el.querySelectorAll("button.gs-chip")].filter((b) => b.textContent === label)[i] as HTMLButtonElement;
  const tap = (b: HTMLButtonElement) => act(() => { b.click(); });
  beforeEach(() => { vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] }); });

  it("two letters ask nothing; three do (after the pause)", async () => {
    const client = fakeSearch(async () => result());
    const { el } = mount(client);
    await type(el, "اج"); await advance(1000);
    expect(client.searchAll).not.toHaveBeenCalled();
    await type(el, "اجت"); await advance(399);
    expect(client.searchAll).not.toHaveBeenCalled();
    await advance(2);
    expect(client.searchAll).toHaveBeenCalledTimes(1);
  });
  it("7 quick chip taps are ONE request (each tap replaces the pending one; the last chips win)", async () => {
    const client = fakeSearch(async () => result());
    const { el } = mount(client);
    await type(el, "اجتماع"); await advance(450);
    expect(client.searchAll).toHaveBeenCalledTimes(1);
    for (const [label, i] of [["واتساب", 0], ["الرئيسية", 0], ["محادثات التطبيق", 0], ["اليوم", 0], ["7 أيام", 0], ["30 يومًا", 0], ["واتساب", 0]] as const) { tap(chip(el, label, i)); await advance(50); }
    await advance(200);
    expect(client.searchAll).toHaveBeenCalledTimes(1); // still the first: the taps' own pause (300 ms) has not ended since the last tap
    await advance(100);
    expect(client.searchAll).toHaveBeenCalledTimes(2); // 7 taps = one more request, with the LAST choices
    expect(client.searchAll.mock.calls[1][0].sources).toEqual(["whatsapp_owner"]);
  });
  it("at most one search in flight: a new one aborts the older request", async () => {
    const signals: AbortSignal[] = [];
    const client = fakeSearch((_b, s) => { signals.push(s!); return new Promise(() => {}); });
    const { el } = mount(client);
    await type(el, "اجتماع"); await advance(450);
    await type(el, "اجتماعات"); await advance(450);
    expect(signals).toHaveLength(2);
    expect(signals[0].aborted).toBe(true);
    expect(signals[1].aborted).toBe(false);
  });
  it("a 429 is a quiet «تمهّل قليلًا ثم أعد البحث», retried ONCE by itself after Retry-After (cap 60 s), then it is up to the owner", async () => {
    let n = 0;
    const err = () => { const e = new ThreadError("rate_limited", {}, false, 429); e.retryAfterS = 7; return e; };
    const client = fakeSearch(async () => { n++; throw err(); });
    const { el } = mount(client);
    await type(el, "اجتماع"); await advance(450);
    expect(n).toBe(1);
    expect(el.querySelector('[data-state="limited"]')!.textContent).toContain("تمهّل قليلًا ثم أعد البحث");
    expect(el.querySelector('[data-state="error"]')).toBeNull();           // not the generic error
    expect(el.querySelector('[data-testid="gs-status"]')!.textContent).toBe("تمهّل قليلًا ثم أعد البحث");
    await advance(6900);
    expect(n).toBe(1);
    await advance(200);                                                     // Retry-After (7 s) passed: one automatic retry
    expect(n).toBe(2);
    await advance(120_000);                                                 // and no more by itself
    expect(n).toBe(2);
    expect(el.querySelector('[data-state="limited"]')!.textContent).not.toContain("سنعيد البحث تلقائيًا");
    await act(async () => { (el.querySelector('[data-state="limited"] button') as HTMLButtonElement).click(); await vi.advanceTimersByTimeAsync(5); });
    expect(n).toBe(3);                                                      // the owner's retry works at once
  });
  it("a Retry-After above a minute is capped at 60 s", async () => {
    let n = 0;
    const client = fakeSearch(async () => { n++; const e = new ThreadError("rate_limited", {}, false, 429); e.retryAfterS = 3600; throw e; });
    const { el } = mount(client);
    await type(el, "اجتماع"); await advance(450);
    await advance(59_000); expect(n).toBe(1);
    await advance(1500); expect(n).toBe(2);
  });
  it("a new search cancels the pending automatic retry", async () => {
    let n = 0;
    const client = fakeSearch(async (b) => { n++; if (b.q === "اجتماع") { const e = new ThreadError("rate_limited", {}, false, 429); e.retryAfterS = 5; throw e; } return result(); });
    const { el } = mount(client);
    await type(el, "اجتماع"); await advance(450);
    await type(el, "تقرير"); await advance(450);
    expect(n).toBe(2);
    await advance(20_000);
    expect(n).toBe(2);
  });
  it("disabled (capability flapping): the box STAYS mounted, switched off, with a note; nothing is asked; it works again when enabled", async () => {
    const client = fakeSearch(async () => result({ results: [] }));
    const { el, rerender } = mount(client);
    const input = el.querySelector("input")!;
    await type(el, "اجتماع"); await advance(450);
    expect(client.searchAll).toHaveBeenCalledTimes(1);
    rerender({ disabled: true });
    expect(el.querySelector("input")).toBe(input);                          // the very same element: not swapped
    expect(input.disabled).toBe(true);
    expect([...el.querySelectorAll("button.gs-chip")].every((b) => (b as HTMLButtonElement).disabled)).toBe(true);
    expect(el.querySelector('[data-state="disabled"]')).not.toBeNull();
    await advance(5000);
    expect(client.searchAll).toHaveBeenCalledTimes(1);
    rerender({ disabled: false });
    expect(el.querySelector("input")).toBe(input);
    expect(input.disabled).toBe(false);
    await advance(450);
    expect(client.searchAll).toHaveBeenCalledTimes(2);                      // the text that was in the box is searched again
  });
});

// ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
type LocksLike = import("@/features/chat/use-basht-sync").LocksLike;
function fakeLocks() {
  const held = new Set<string>();
  const queue: { name: string; run: () => void; drop: () => void }[] = [];
  const grant = (name: string, cb: (l: unknown) => unknown) => { held.add(name); return Promise.resolve(cb({ name })).finally(() => { held.delete(name); const i = queue.findIndex((q) => q.name === name); if (i >= 0) queue.splice(i, 1)[0].run(); }); };
  const locks: LocksLike = {
    request(name, opts, cb) {
      if (!held.has(name)) return grant(name, cb);
      if (opts.ifAvailable) return Promise.resolve(cb(null));
      return new Promise((resolve, reject) => {
        const item = { name, run: () => resolve(grant(name, cb)), drop: () => {} };
        queue.push(item);
        opts.signal?.addEventListener("abort", () => { const i = queue.indexOf(item); if (i >= 0) queue.splice(i, 1); reject(new Error("AbortError")); });
      });
    },
  };
  return { locks, held, queued: () => queue.length };
}
function fakeBus() {
  const chans: { postMessage: (m: unknown) => void; close: () => void; onmessage: ((e: { data: unknown }) => void) | null }[] = [];
  return { make: () => { const c = { onmessage: null as ((e: { data: unknown }) => void) | null, postMessage: (m: unknown) => { for (const o of chans) if (o !== c) o.onmessage?.({ data: m }); }, close: () => { const i = chans.indexOf(c); if (i >= 0) chans.splice(i, 1); } }; chans.push(c); return c; } };
}
function tabClient() {
  const polls: { after: number; wait: number; signal?: AbortSignal; resolve: (f: SyncFeed) => void }[] = [];
  const c: EventsClient = { poll: (after, wait, signal) => new Promise<SyncFeed>((resolve, reject) => { polls.push({ after, wait, signal, resolve }); signal?.addEventListener("abort", () => reject(new SyncError("network", null, true))); }) };
  return { c, polls };
}

describe("one polling tab per device (Web Locks) and the nudge between tabs", () => {
  const hs = () => ({ onEvents: vi.fn(), onResync: vi.fn(), onNudge: vi.fn() });
  it("two visible tabs: ONE polls (the lock holder); the other does not poll at all and never asks the server (no busy loop)", async () => {
    const { locks } = fakeLocks(), bus = fakeBus();
    const a = tabClient(), b = tabClient(), ha = hs(), hb = hs();
    render(() => useBashtSync(true, ha, { client: a.c, locks, channel: bus.make() }), {});
    await tick();
    render(() => useBashtSync(true, hb, { client: b.c, locks, channel: bus.make() }), {});
    await tick(20);
    expect(a.polls.length).toBe(1);
    expect(b.polls).toHaveLength(0);
    await tick(100);
    expect(b.polls).toHaveLength(0);
  });
  it("the leader's events nudge the other tab (one message type: events-arrived); the leader is not nudged itself", async () => {
    const { locks } = fakeLocks(), bus = fakeBus();
    const a = tabClient(), b = tabClient(), ha = hs(), hb = hs();
    render(() => useBashtSync(true, ha, { client: a.c, locks, channel: bus.make() }), {});
    await tick();
    render(() => useBashtSync(true, hb, { client: b.c, locks, channel: bus.make() }), {});
    await tick(20);
    a.polls[0].resolve(feed({ latest: 3 }));   // baseline
    await tick();
    a.polls[1].resolve(feed({ events: [{ id: 4, type: "chat.final", at: 1, thread: A }], nextAfter: 4, latest: 4 }));
    await tick();
    expect(ha.onEvents).toHaveBeenCalledTimes(1);
    expect(hb.onNudge).toHaveBeenCalledTimes(1);
    expect(ha.onNudge).not.toHaveBeenCalled();
    expect(hb.onEvents).not.toHaveBeenCalled();
  });
  it("when the leader goes away the waiting tab takes the lock by itself, polls, and re-reads what it missed", async () => {
    const { locks } = fakeLocks(), bus = fakeBus();
    const a = tabClient(), b = tabClient(), ha = hs(), hb = hs();
    const ra = render(() => useBashtSync(true, ha, { client: a.c, locks, channel: bus.make() }), {});
    await tick();
    render(() => useBashtSync(true, hb, { client: b.c, locks, channel: bus.make() }), {});
    await tick(20);
    expect(b.polls).toHaveLength(0);
    ra.unmount();
    await tick(20);
    expect(a.polls[0].signal!.aborted).toBe(true);
    expect(b.polls).toHaveLength(1);
    expect(hb.onResync).toHaveBeenCalledWith("visible");
  });
  it("all tabs hidden: nobody polls and the lock is free; visible again: exactly one takes it", async () => {
    const { locks, held } = fakeLocks(), bus = fakeBus();
    const a = tabClient(), b = tabClient();
    render(() => useBashtSync(true, hs(), { client: a.c, locks, channel: bus.make() }), {});
    render(() => useBashtSync(true, hs(), { client: b.c, locks, channel: bus.make() }), {});
    await tick(20);
    expect(a.polls.length + b.polls.length).toBe(1);
    setVisible("hidden");
    await tick(20);
    expect(held.size).toBe(0);
    setVisible("visible");
    await tick(20);
    expect(held.size).toBe(1);
    expect(a.polls.filter((p) => !p.signal!.aborted).length + b.polls.filter((p) => !p.signal!.aborted).length).toBe(1);
  });
  it("a nudge reaches a hidden tab as nothing (it refreshes when it comes back instead)", async () => {
    const { locks } = fakeLocks(), bus = fakeBus();
    const a = tabClient(), hb = hs();
    const chanB = bus.make();
    render(() => useBashtSync(true, hs(), { client: a.c, locks, channel: bus.make() }), {});
    await tick();
    render(() => useBashtSync(true, hb, { client: tabClient().c, locks, channel: chanB }), {});
    await tick(20);
    setVisible("hidden");
    chanB.onmessage?.({ data: "events-arrived" });
    expect(hb.onNudge).not.toHaveBeenCalled();
    chanB.onmessage?.({ data: "something-else" });
    setVisible("visible");
    chanB.onmessage?.({ data: "something-else" });
    expect(hb.onNudge).not.toHaveBeenCalled();
  });
  it("no Web Locks (older Safari): every visible tab polls, as before; no channel: no nudge, no error", async () => {
    const a = tabClient(), b = tabClient();
    render(() => useBashtSync(true, hs(), { client: a.c, locks: null, channel: null }), {});
    render(() => useBashtSync(true, hs(), { client: b.c, locks: null, channel: null }), {});
    await tick(20);
    expect(a.polls).toHaveLength(1);
    expect(b.polls).toHaveLength(1);
  });
  it("a lock manager that throws falls back to polling", async () => {
    const a = tabClient();
    const bad: LocksLike = { request: () => Promise.reject(new Error("SecurityError")) };
    render(() => useBashtSync(true, hs(), { client: a.c, locks: bad, channel: null }), {});
    await tick(20);
    expect(a.polls).toHaveLength(1);
  });
});

describe("the capability flaps (an outage): when sync comes back it re-baselines and re-reads", () => {
  it("off → on again: onResync('epoch') once, and a fresh baseline poll; the very first start re-reads nothing", async () => {
    const t = tabClient(), h = { onEvents: vi.fn(), onResync: vi.fn() };
    const r = render((p: { on: boolean }) => useBashtSync(p.on, h, { client: t.c, locks: null, channel: null }), { on: true });
    await tick();
    expect(h.onResync).not.toHaveBeenCalled();
    t.polls[0].resolve(feed({ latest: 9 })); await tick();
    expect(t.polls[1].after).toBe(9);
    await r.rerender({ on: false });
    expect(t.polls[1].signal!.aborted).toBe(true);
    await r.rerender({ on: true });
    await tick();
    expect(h.onResync).toHaveBeenCalledWith("epoch");
    expect(h.onResync).toHaveBeenCalledTimes(1);
    expect(t.polls.at(-1)).toMatchObject({ after: 0, wait: 0 }); // a new baseline, not the old cursor
  });
});

describe("a pending jump to a search hit is never cancelled by a sync event", () => {
  const mk = (n: number) => row(`row${String(n).padStart(6, "0")}`, n % 2 ? "user" : "assistant", `m${n}`, n);
  it("syncLatest does nothing while the jump is pending; the window then lands and stays", async () => {
    let release!: (v: { messages: BashtMessage[]; earlier: string | null }) => void;
    const client = fakeThreads({ history: vi.fn(async (_t: string, o?: unknown) => (o && typeof o === "object" && "around" in o ? new Promise((res) => { release = res as typeof release; }) : { messages: [mk(98), mk(99), mk(100)], earlier: "before000098" })) });
    const h = await mountThread(client, A, true);
    const jump = h.out.current.jumpTo("row000010");
    await tick();
    const calls = client.history.mock.calls.length;
    await act(async () => { await h.out.current.syncLatest(); await h.out.current.syncLatest(); }); // two events while the jump waits
    expect(client.history.mock.calls.length).toBe(calls);
    await act(async () => { release({ messages: [mk(9), mk(10), mk(11)], earlier: "before000009" }); await jump; });
    expect(h.out.current.windowed).toBe(true);
    expect(h.out.current.messages!.map((m) => m.id)).toEqual(["row000009", "row000010", "row000011"]);
    expect(h.out.current.focusId).toBe("row000010");
  });
  it("E2: no sync re-read starts while a `later` read is in flight; an error in the jump clears the pending mark", async () => {
    const mkn = (n: number) => row(`row${String(n).padStart(6, "0")}`, n % 2 ? "user" : "assistant", `m${n}`, n);
    let releaseLater!: () => void;
    const history = vi.fn(async (_t: string, o?: unknown) => {
      if (o && typeof o === "object" && "around" in o) {
        const at = Number(String((o as { around: string }).around).slice(3));
        if (at === 12) await new Promise<void>((r) => { releaseLater = r; });
        return { messages: [mkn(at - 2), mkn(at - 1), mkn(at), mkn(at + 1), mkn(at + 2)], earlier: "before000001", later: at < 12 ? "row000012" : null, found: true };
      }
      return { messages: [mkn(98), mkn(99), mkn(100)], earlier: "before000098" };
    });
    const client = fakeThreads({ history });
    const h = await mountThread(client, A, true);
    await act(async () => { await h.out.current.jumpTo("row000010"); });
    let later!: Promise<void>;
    await act(async () => { later = h.out.current.loadLater(); await tick(); });
    const calls = history.mock.calls.length;
    await act(async () => { await h.out.current.syncLatest(); });
    expect(history.mock.calls.length).toBe(calls); // held back while the read below the window is in flight
    await act(async () => { releaseLater(); await later; });
    history.mockImplementationOnce(async () => { throw new BashtError("unauthorized"); });
    await act(async () => { await h.out.current.jumpTo("row000500"); });
    await act(async () => { h.out.current.backToLatest(); }); await tick();
    const c2 = history.mock.calls.length;
    await act(async () => { await h.out.current.syncLatest(); });
    expect(history.mock.calls.length).toBeGreaterThan(c2); // not stuck pending
  });
  it("a load that started before the jump and lands after it does not cancel it; a hit that cannot be found shows the existing message", async () => {
    let slow!: (v: { messages: BashtMessage[]; earlier: string | null }) => void;
    const client = fakeThreads({ history: vi.fn(async () => ({ messages: [mk(98), mk(99)], earlier: null })) });
    const h = await mountThread(client);
    client.history.mockImplementationOnce(() => new Promise((res) => { slow = res as typeof slow; }));
    const sync = h.out.current.syncLatest();                       // a re-read in flight …
    client.history.mockImplementation(async (_t: string, o?: unknown) => (o && typeof o === "object" ? { messages: [mk(98), mk(99)], earlier: null } : { messages: [mk(98), mk(99)], earlier: null }));
    await act(async () => { await h.out.current.jumpTo("row000001"); }); // … then a jump to a message nobody has
    expect(h.out.current.error).toContain("جزء أقدم");
    await act(async () => { slow({ messages: [mk(98), mk(99)], earlier: null }); await sync; });
    expect(h.out.current.error).toContain("جزء أقدم");              // the message is still said
  });
});
