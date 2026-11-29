// @vitest-environment happy-dom
/**
 * Review of b43-app: the thread hooks RENDERED (react-dom in happy-dom), so the wiring — not only the pure helpers — is under test:
 * useBashtThread's check / sendNow / settleSend / poll and useBashtModel's reset on a conversation change. Each case names the review
 * finding it pins (B1, I2, I4, I6, m1, m2, m4) or the mutant it kills («أرسل الآن» on never_reserved with a NEW id; any 404 ⇒
 * never reserved; the model's state or error following the owner into another conversation).
 */
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/basht-client", async (orig) => {
  const m = await orig<typeof import("@/lib/basht-client")>();
  return { ...m, bashtClient: { ...m.bashtClient, status: async () => ({ enabled: true, authenticated: true }), sessions: async () => [],
    models: async () => [], modelState: async () => { throw new Error("legacy model state must not be read for a thread"); } } };
});
const threadsMock = vi.hoisted(() => ({ modelState: vi.fn(), setModel: vi.fn(), setThinking: vi.fn(), setFast: vi.fn() }));
vi.mock("@/lib/basht-threads", async (orig) => {
  const m = await orig<typeof import("@/lib/basht-threads")>();
  return { ...m, threadsClient: { ...m.threadsClient, ...threadsMock } };
});

import { useBashtThread } from "@/features/chat/use-basht";
import { useBashtModel } from "@/features/chat/use-basht-model";
import { createComposerSet, useComposerImages } from "@/features/chat/composer-images";
import { createThreadSlots, modelStateOf, ThreadError, type SendView, type ThreadsClient } from "@/lib/basht-threads";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const A = "0123456789abcdef0123456789abcdef", B = "fedcba9876543210fedcba9876543210";
const K = "d65fc949-4113-4cbe-a1a1-29f47545d14c";
const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

function render<P, R>(hook: (p: P) => R, props: P) {
  const out = { current: undefined as unknown as R, props };
  function C() { out.current = hook(out.props); return null; }
  const el = document.createElement("div");
  let root!: Root;
  act(() => { root = createRoot(el); root.render(createElement(C)); });
  return { out, rerender: async (p: P) => { out.props = p; await act(async () => { root.render(createElement(C)); }); }, unmount: () => act(() => root.unmount()) };
}
const view = (over: Partial<SendView> = {}): SendView => ({ clientMsgId: K, tid: A, state: "unknown", runId: null, refusal: null, supersedes: null, supersededBy: null,
  resendClosed: null, resendUntil: Date.now() + 60_000, createdAt: Date.now(), busyThread: null, reason: null, recorded: true, existing: false, ...over });
function fakeClient(over: Partial<ThreadsClient> = {}) {
  const c = {
    history: vi.fn(async () => ({ messages: [], earlier: null })),
    pendingSends: vi.fn(async () => [] as SendView[]),
    sendOnce: vi.fn(async (): Promise<SendView> => view({ state: "accepted", runId: K })),
    sendStatus: vi.fn(async () => ({ send: view(), reconcile: {} })),
    resend: vi.fn(async () => ({ send: view({ state: "accepted", runId: K }), resent: true })),
    abandon: vi.fn(async () => view({ state: "abandoned" })),
    run: vi.fn(async () => ({ status: "running" as const, text: "", failed: false, steps: [], state: "accepted" as const, interrupted: false, resumed: null, located: true })),
    stop: vi.fn(async () => true),
    ...over,
  };
  return c as unknown as ThreadsClient & typeof c;
}
const pending = (tid = A, over = {}) => ({ clientMsgId: K, tid, text: "جهّز التقرير", images: [], createdAt: Date.now(), state: "unknown" as const, send: view({ tid }), reason: null, ...over });
let unmounts: (() => void)[] = [];
afterEach(() => { for (const u of unmounts) u(); unmounts = []; vi.useRealTimers(); });
beforeEach(() => { threadsMock.modelState.mockReset(); });

async function mountThread(client: ThreadsClient, tid: string | null = A) {
  const slots = createThreadSlots();
  const r = render((p: { tid: string | null }) => useBashtThread(true, p.tid, { slots, client }), { tid });
  unmounts.push(r.unmount);
  await tick(); await tick();
  return { ...r, slots };
}

describe("B1: only the API's explicit no_send makes a bubble «never sent»", () => {
  it("a bare 404 (the conversation was deleted on another device, or the flag was switched off) keeps it «لم نتأكد…»", async () => {
    const client = fakeClient({ sendStatus: vi.fn(async () => { throw new ThreadError("not_found", {}, false, 404); }) });
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ pendingSends: [pending()] })); });
    await act(async () => { h.out.current.refresh(); }); await tick();
    expect(client.sendStatus).toHaveBeenCalled();
    expect(h.slots.get(A).pendingSends[0]).toMatchObject({ state: "unknown", reason: null });
  });
  it("404 not_found {reason: no_send} → «never reserved»: the same id may go again", async () => {
    const client = fakeClient({ sendStatus: vi.fn(async () => { throw new ThreadError("not_found", { reason: "no_send" }, false, 404); }) });
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ pendingSends: [pending()] })); });
    await act(async () => { h.out.current.refresh(); }); await tick();
    expect(h.slots.get(A).pendingSends[0]).toMatchObject({ state: "rejected", reason: "never_reserved" });
  });
  it("an outage or a refusal of the read is not «never sent» either", async () => {
    for (const e of [new ThreadError("unavailable", {}, false, 503), new ThreadError("network", {}, true), new ThreadError("threads_unavailable", {}, false, 404)]) {
      const client = fakeClient({ sendStatus: vi.fn(async () => { throw e; }) });
      const h = await mountThread(client);
      act(() => { h.slots.update(A, () => ({ pendingSends: [pending()] })); });
      await act(async () => { h.out.current.refresh(); }); await tick();
      expect(h.slots.get(A).pendingSends[0].reason, e.code).toBeNull();
    }
  });
  it("m1: an interrupted send shows the interrupted bubble, it is not dropped as «final»", async () => {
    const client = fakeClient({ sendStatus: vi.fn(async () => ({ send: view({ state: "interrupted", runId: K }), reconcile: {} })) });
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ pendingSends: [pending()] })); });
    await act(async () => { h.out.current.refresh(); }); await tick();
    expect(h.slots.get(A).pendingSends).toHaveLength(1);
    expect(h.slots.get(A).pendingSends[0].state).toBe("interrupted");
  });
});

describe("«أرسل الآن» (I4, m2, and the mutant «a NEW id on never_reserved»)", () => {
  it("never_reserved goes again with the SAME clientMsgId through the send route, never the resend route", async () => {
    const client = fakeClient();
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ pendingSends: [pending(A, { state: "rejected", send: null, reason: "never_reserved" })] })); });
    await act(async () => { await h.out.current.sendNow(K); }); await tick();
    expect(client.sendOnce).toHaveBeenCalledTimes(1);
    expect(((client.sendOnce as unknown as { mock: { calls: unknown[][] } }).mock.calls[0])[1]).toMatchObject({ clientMsgId: K, message: "جهّز التقرير" });
    expect(client.resend).not.toHaveBeenCalled();
    expect(h.slots.get(A).pendingSends).toHaveLength(0);
    expect(h.slots.get(A).activeRun?.id).toBe(K);
  });
  it("I4: a refusal keeps the bubble (nothing was sent), now offering «انسخ النص إلى المسودة» instead", async () => {
    const client = fakeClient({ sendOnce: vi.fn(async () => { throw new ThreadError("busy", { busyThread: B }, false, 409); }) });
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ pendingSends: [pending(A, { state: "rejected", send: null, reason: "never_reserved" })] })); });
    await act(async () => { await h.out.current.sendNow(K); }); await tick();
    const p = h.slots.get(A).pendingSends;
    expect(p).toHaveLength(1);
    expect(p[0]).toMatchObject({ clientMsgId: K, state: "rejected", reason: "busy", text: "جهّز التقرير" });
    expect(h.out.current.busyIn).toBe(B);
  });
  it("m2: a second click while the first is in flight starts nothing", async () => {
    let release!: () => void;
    const client = fakeClient({ resend: vi.fn(() => new Promise<{ send: SendView; resent: boolean }>((r) => { release = () => r({ send: view({ state: "accepted", runId: K }), resent: true }); })) });
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ pendingSends: [pending()] })); });
    let first!: Promise<void>;
    await act(async () => { first = h.out.current.sendNow(K); });
    expect(h.out.current.acting.has(K)).toBe(true);
    await act(async () => { await h.out.current.sendNow(K); await h.out.current.ignore(K); });
    expect(client.resend).toHaveBeenCalledTimes(1);
    expect(client.abandon).not.toHaveBeenCalled();
    await act(async () => { release(); await first; });
    expect(h.out.current.acting.has(K)).toBe(false);
  });
  it("m2: resend_not_allowed {reason: state} (a race) re-reads, it does not close the bubble", async () => {
    const client = fakeClient({ resend: vi.fn(async () => { throw new ThreadError("resend_not_allowed", { reason: "state" }, false, 409); }) });
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ pendingSends: [pending()] })); });
    await act(async () => { await h.out.current.sendNow(K); }); await tick();
    expect(client.sendStatus).toHaveBeenCalled();
    expect(h.slots.get(A).pendingSends[0].send?.resendClosed ?? null).toBeNull();
  });
  it("a final refusal of the resend (session_changed) closes it for good", async () => {
    const client = fakeClient({ resend: vi.fn(async () => { throw new ThreadError("resend_not_allowed", { reason: "session_changed" }, false, 409); }) });
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ pendingSends: [pending()] })); });
    await act(async () => { await h.out.current.sendNow(K); });
    expect(h.slots.get(A).pendingSends[0].send?.resendClosed).toBe("session_changed");
  });
});

describe("I2 / I6: an answer belongs to the conversation it was sent from", () => {
  it("a send from A answered while B is open: the bubble and the busy line go to A; B shows neither", async () => {
    let answer!: (v: SendView) => void;
    const client = fakeClient({ sendOnce: vi.fn(() => new Promise<SendView>((r) => { answer = r; })) });
    const h = await mountThread(client);
    let p!: Promise<unknown>;
    await act(async () => { p = h.out.current.send("سؤال A"); });
    await h.rerender({ tid: B }); await tick();
    await act(async () => { answer(view({ state: "unknown", tid: A, reason: "ack_lost" })); await p; });
    expect(h.slots.get(A).pendingSends.map((x) => x.text)).toEqual(["سؤال A"]);
    expect(h.slots.get(B).pendingSends).toEqual([]);
    expect(h.out.current.pending).toEqual([]);
    expect(h.out.current.error).toBe("");
  });
  it("a busy refusal of A's send marks A, not the conversation open when it came back", async () => {
    let fail!: () => void;
    const client = fakeClient({ sendOnce: vi.fn(() => new Promise<SendView>((_r, j) => { fail = () => j(new ThreadError("busy", { busyThread: "legacy" }, false, 409)); })) });
    const h = await mountThread(client);
    let p!: Promise<unknown>;
    await act(async () => { p = h.out.current.send("x").catch(() => null); });
    await h.rerender({ tid: B }); await tick();
    await act(async () => { fail(); await p; });
    expect(h.out.current.busyIn).toBeNull(); // B
    await h.rerender({ tid: A }); await tick();
    expect(h.out.current.busyIn).toBe("legacy");
  });
  it("send(…, {tid}) goes to that conversation even when another is open (a voice session's own conversation)", async () => {
    const client = fakeClient();
    const h = await mountThread(client, B);
    await act(async () => { await h.out.current.send("صوت", [], { tid: A }); });
    expect(((client.sendOnce as unknown as { mock: { calls: unknown[][] } }).mock.calls[0])[0]).toBe(A);
    expect(h.slots.get(A).activeRun?.tid).toBe(A);
  });
  it("poll: A's live bubble never shows in B, and the phase is labelled with A", async () => {
    const client = fakeClient({ run: vi.fn(async () => ({ status: "running" as const, text: "جزء من الرد", failed: false, steps: [], state: "accepted" as const, interrupted: false, resumed: null, located: true })) });
    const h = await mountThread(client);
    await act(async () => { await h.out.current.send("سؤال"); });
    await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
    expect(h.out.current.live?.prompt).toBe("سؤال");
    expect(h.out.current.phaseTid).toBe(A);
    await h.rerender({ tid: B }); await tick();
    expect(h.out.current.live).toBeNull();
    expect(h.out.current.runningIn).toBe(A);
    expect(h.out.current.failedTurn).toBeNull();
  });
});

describe("I6: the agent phase belongs to the run's own conversation", () => {
  it("A's reply starting to stream while B is open labels the phase with A, not with B", async () => {
    let text = "";
    const client = fakeClient({ run: vi.fn(async () => ({ status: "running" as const, text, failed: false, steps: [], state: "accepted" as const, interrupted: false, resumed: null, located: true })) });
    const h = await mountThread(client);
    await act(async () => { await h.out.current.send("سؤال"); });
    await h.rerender({ tid: B }); await tick();
    text = "أول الرد";
    await act(async () => { await new Promise((r) => setTimeout(r, 1500)); }); // the next poll (1.2 s) sees the first text
    expect((client.run as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBeGreaterThan(1);
    expect(h.out.current.phaseTid).toBe(A);
  });
});

describe("follow-up (a): unsettled sends survive a reload", () => {
  it("they are read once and shown in THEIR conversation, without text (the API keeps none) and without «أرسل الآن»", async () => {
    const client = fakeClient({ pendingSends: vi.fn(async () => [view({ tid: B, state: "unknown" }), view({ clientMsgId: "a4e6f1b2-0c3d-4e5f-8a9b-0c1d2e3f4a5b", tid: A, state: "interrupted" })]) });
    const h = await mountThread(client);
    expect(client.pendingSends).toHaveBeenCalledTimes(1);
    expect(h.slots.get(B).pendingSends[0]).toMatchObject({ restored: true, text: "", state: "unknown" });
    expect(h.out.current.pending.map((p) => p.state)).toEqual(["interrupted"]);
    await act(async () => { await h.out.current.sendNow(h.slots.get(B).pendingSends[0].clientMsgId); });
    expect(client.resend).not.toHaveBeenCalled();
  });
});

describe("m4 / mutant M6: the model panel never carries one conversation's settings or error into another", () => {
  it("a tid change clears the state and the error, and reads the new conversation", async () => {
    threadsMock.modelState.mockImplementation(async (tid: string) => {
      if (tid === A) throw new ThreadError("unavailable", {}, false, 503);
      return modelStateOf({ started: true, model: { id: "mock/echo", source: "override" } });
    });
    const r = render((p: { tid: string }) => useBashtModel(true, false, p.tid), { tid: A });
    unmounts.push(r.unmount);
    await tick(); await tick();
    expect(r.out.current.error).not.toBe("");
    let resolveB!: () => void;
    threadsMock.modelState.mockImplementation(() => new Promise((res) => { resolveB = () => res(modelStateOf({ started: false, model: { id: null, source: "default" } })); }));
    await r.rerender({ tid: B });
    expect(r.out.current.error).toBe("");      // A's error is gone at once
    expect(r.out.current.state).toBeNull();    // and nothing of A is shown while B is read
    await act(async () => { resolveB(); }); await tick();
    expect(r.out.current.state?.model.source).toBe("default");
  });
});

describe("I1: composer photos belong to their conversation", () => {
  it("the rendered composer switches with the conversation and keeps each one's own content", async () => {
    const r = render((p: { key: string }) => useComposerImages(p.key), { key: A });
    unmounts.push(r.unmount);
    await act(async () => { r.out.current.setError("صورة كبيرة"); });
    expect(r.out.current.error).toBe("صورة كبيرة");
    await r.rerender({ key: B });
    expect(r.out.current.error).toBe("");
    await r.rerender({ key: A });
    expect(r.out.current.error).toBe("صورة كبيرة");
  });
  it("one store per conversation: what is in A's composer is not in B's, and A keeps it", async () => {
    const set = createComposerSet();
    const a = set.of(A), b = set.of(B);
    expect(a).not.toBe(b);
    expect(set.of(A)).toBe(a); // the same conversation finds its own composer again
    a.setError("صورة كبيرة");
    expect(a.getSnapshot().error).toBe("صورة كبيرة");
    expect(b.getSnapshot().error).toBe("");
    expect(createComposerSet().of("main")).not.toBe(a); // (the legacy app: one key, "main")
  });
});

describe("B4-sec M-5: a turn of THIS conversation from another device shows up without a focus", () => {
  const busyIn = (where: string) => vi.fn(async (): Promise<SendView> => { throw new ThreadError("busy", { busyThread: where }, false, 409); });
  it("busy in the open conversation (not this device's run): its history and state are re-read until the engine says it ended", async () => {
    let running = true;
    const state = vi.fn(async (tids: string[]) => Object.fromEntries(tids.map((t) => [t, { unknown: false, exists: true, archived: false, archiveReason: null, lastActivityAt: null, hasActiveRun: running, ageMs: 0 }])));
    const history = vi.fn(async () => ({ messages: [], earlier: null }));
    const client = fakeClient({ sendOnce: busyIn(A), state, history } as Partial<ThreadsClient>);
    const h = await mountThread(client);
    vi.useFakeTimers();
    await act(async () => { await h.out.current.send("سؤال").catch(() => {}); });
    expect(h.out.current.busyIn).toBe(A);
    const reads = history.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(4_000); });
    expect(state).toHaveBeenCalledWith([A]);
    expect(history.mock.calls.length).toBe(reads + 1);
    await act(async () => { await vi.advanceTimersByTimeAsync(8_000); });
    expect(history.mock.calls.length).toBe(reads + 3);
    running = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(4_000); });
    expect(h.out.current.busyIn).toBeNull(); // ended: the busy line goes, the final history is on screen
    const after = history.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(history.mock.calls.length).toBe(after); // and it stops
  });
  it("PR #72: an idle the API cached BEFORE the busy refusal never ends the follow; a fresh idle does; an older API waits out the TTL", async () => {
    const answers: { hasActiveRun: boolean; ageMs?: number }[] = [];
    const state = vi.fn(async (tids: string[]) => { const a = answers.shift() ?? { hasActiveRun: false, ageMs: 0 };
      return Object.fromEntries(tids.map((t) => [t, { unknown: false, exists: true, archived: false, archiveReason: null, lastActivityAt: null, ...a }])); });
    const history = vi.fn(async () => ({ messages: [], earlier: null }));
    const client = fakeClient({ sendOnce: busyIn(A), state, history } as Partial<ThreadsClient>);
    const h = await mountThread(client);
    vi.useFakeTimers();
    await act(async () => { await h.out.current.send("سؤال").catch(() => {}); });
    answers.push({ hasActiveRun: false, ageMs: 10_000 }, { hasActiveRun: false, ageMs: 12_000 }); // cached 10 s / 12 s ago: before the refusal
    await act(async () => { await vi.advanceTimersByTimeAsync(8_000); });
    expect(state).toHaveBeenCalledTimes(2);
    expect(h.out.current.busyIn).toBe(A); // still following
    answers.push({ hasActiveRun: true, ageMs: 0 }, { hasActiveRun: false, ageMs: 0 }); // the run, then a fresh idle
    await act(async () => { await vi.advanceTimersByTimeAsync(4_000); });
    expect(h.out.current.busyIn).toBe(A);
    await act(async () => { await vi.advanceTimersByTimeAsync(4_000); });
    expect(h.out.current.busyIn).toBeNull();
    const n = history.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(12_000); });
    expect(history.mock.calls.length).toBe(n); // stopped
  });
  it("PR #72: an older API (no ageMs): an idle ends the follow only once the refusal is older than the cache TTL", async () => {
    const state = vi.fn(async (tids: string[]) => Object.fromEntries(tids.map((t) => [t, { unknown: false, exists: true, archived: false, archiveReason: null, lastActivityAt: null, hasActiveRun: false }])));
    const history = vi.fn(async () => ({ messages: [], earlier: null }));
    const client = fakeClient({ sendOnce: busyIn(A), state, history } as Partial<ThreadsClient>);
    const h = await mountThread(client);
    vi.useFakeTimers();
    await act(async () => { await h.out.current.send("سؤال").catch(() => {}); });
    await act(async () => { await vi.advanceTimersByTimeAsync(16_000); });
    expect(h.out.current.busyIn).toBe(A); // idle answers, but possibly cached before the refusal
    await act(async () => { await vi.advanceTimersByTimeAsync(8_000); });
    expect(h.out.current.busyIn).toBeNull();
  });
  it("W10: busy here while THIS device has its own run here: its own poller follows it, the elsewhere-follow does not start", async () => {
    const state = vi.fn(async () => ({}));
    const history = vi.fn(async () => ({ messages: [], earlier: null }));
    const run = vi.fn(() => new Promise<never>(() => {})); // the device's own run poll: pending (it is running)
    const client = fakeClient({ sendOnce: busyIn(A), state, history, run } as Partial<ThreadsClient>);
    const h = await mountThread(client);
    act(() => { h.slots.update(A, () => ({ activeRun: { id: K, tid: A, prompt: "سؤالي", at: Date.now() } })); });
    vi.useFakeTimers();
    await act(async () => { await h.out.current.send("سؤال آخر").catch(() => {}); });
    expect(h.out.current.busyIn).toBe(A);
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(state).not.toHaveBeenCalled();
  });
  it("busy in ANOTHER conversation: nothing is polled here", async () => {
    const state = vi.fn(async () => ({}));
    const history = vi.fn(async () => ({ messages: [], earlier: null }));
    const client = fakeClient({ sendOnce: busyIn(B), state, history } as Partial<ThreadsClient>);
    const h = await mountThread(client);
    vi.useFakeTimers();
    await act(async () => { await h.out.current.send("سؤال").catch(() => {}); });
    expect(h.out.current.busyIn).toBe(B);
    const reads = history.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(state).not.toHaveBeenCalled();
    expect(history.mock.calls.length).toBe(reads);
  });
});
