// @vitest-environment happy-dom
/** BASHT B7 (W): the thread hook with documents — retry sends the text only; files_not_delivered / message_too_long_with_files are definite. */
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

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
import { createThreadSlots, ThreadError, type SendView, type ThreadsClient } from "@/lib/basht-threads";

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


async function mountThread(client: ThreadsClient, tid: string | null = A) {
  const slots = createThreadSlots();
  const r = render((p: { tid: string | null }) => useBashtThread(true, p.tid, { slots, client }), { tid });
  unmounts.push(r.unmount);
  await tick(); await tick();
  return { ...r, slots };
}


const FILE = { id: "11111111-2222-4333-8444-555555555555", name: "عقد.pdf", kind: "pdf" as const, size: 900, extract: null };

describe("B7: a failed turn that carried documents", () => {
  it("is retried as its TEXT only (the documents stay in the conversation from the original send); the bar knows it had files", async () => {
    let n = 0;
    const client = fakeClient({ run: vi.fn(async () => ({ status: (n++ ? "running" : "error") as "error", text: "", failed: true, steps: [], state: "accepted" as const, interrupted: false, resumed: null, located: true })) });
    const h = await mountThread(client);
    await act(async () => { await h.out.current.send("لخّص العقد", [], { tid: A, files: [FILE] }); });
    expect(((client.sendOnce as unknown as ReturnType<typeof vi.fn>).mock.calls[0] as unknown[])[1]).toMatchObject({ message: "لخّص العقد", files: [FILE.id] });
    for (let i = 0; i < 6 && !h.out.current.failedTurn; i++) await act(async () => { await new Promise((r) => setTimeout(r, 300)); });
    expect(h.out.current.failedTurn).toEqual({ text: "لخّص العقد", images: 0, files: 1 });
    await act(async () => { await h.out.current.retry(); });
    const second = ((client.sendOnce as unknown as ReturnType<typeof vi.fn>).mock.calls[1] as unknown[])[1] as Record<string, unknown>;
    expect(second.message).toBe("لخّص العقد");
    expect("files" in second).toBe(false); // never the `sent` ids again
  });
  it("files_not_delivered (502, definite for the documents) is a refusal: thrown, nothing pending, the caller keeps the composer", async () => {
    const client = fakeClient({ sendOnce: vi.fn(async () => { throw new ThreadError("files_not_delivered", {}, false, 502); }) });
    const h = await mountThread(client);
    let caught: unknown = null;
    await act(async () => { try { await h.out.current.send("x", [], { tid: A, files: [FILE] }); } catch (e) { caught = e; } });
    expect(caught).toBeInstanceOf(ThreadError);
    expect((caught as ThreadError).code).toBe("files_not_delivered");
    expect(client.sendOnce).toHaveBeenCalledTimes(1); // no automatic second attempt
    expect(h.slots.get(A).pendingSends).toEqual([]);
  });
  it("message_too_long_with_files is definite too", async () => {
    const client = fakeClient({ sendOnce: vi.fn(async () => { throw new ThreadError("message_too_long_with_files", {}, false, 400); }) });
    const h = await mountThread(client);
    await expect(act(async () => { await h.out.current.send("x".repeat(7001), [], { tid: A, files: [FILE] }); })).rejects.toMatchObject({ code: "message_too_long_with_files" });
  });
});
