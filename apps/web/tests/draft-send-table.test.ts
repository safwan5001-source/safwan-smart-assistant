// @vitest-environment happy-dom
/**
 * B5 (P2-B5-3) the clear/keep table (plan §4.6) at the hook the screen calls: the draft is consumed when `send` RESOLVES — the API
 * accepted the text, or recorded it as unknown / interrupted (it then lives in the «غير مؤكدة» bubble) — and kept when `send` THROWS
 * (a definite refusal before anything was reserved: validation, busy, rate limit, archived). The screen's side (clearSent only after
 * the await) is pinned in drafts.test.ts.
 */
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/basht-client", async (orig) => {
  const m = await orig<typeof import("@/lib/basht-client")>();
  return { ...m, bashtClient: { ...m.bashtClient, status: async () => ({ enabled: true, authenticated: true }), sessions: async () => [] } };
});
import { useBashtThread } from "@/features/chat/use-basht";
import { createThreadSlots, ThreadError, type SendView, type ThreadsClient } from "@/lib/basht-threads";
import { createDrafts } from "@/lib/drafts";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const A = "0123456789abcdef0123456789abcdef";
const view = (over: Partial<SendView>): SendView => ({ clientMsgId: "k", tid: A, state: "unknown", runId: null, refusal: null, supersedes: null, supersededBy: null,
  resendClosed: null, resendUntil: Date.now() + 60_000, createdAt: Date.now(), busyThread: null, reason: null, recorded: true, existing: false, ...over });

async function sendWith(answer: () => Promise<SendView>) {
  const client = {
    history: vi.fn(async () => ({ messages: [], earlier: null })), pendingSends: vi.fn(async () => []),
    sendOnce: vi.fn(answer), sendStatus: vi.fn(async () => ({ send: view({}), reconcile: {} })),
    run: vi.fn(async () => ({ status: "running", text: "", failed: false, steps: [], state: "accepted", interrupted: false, resumed: null, located: true })),
    stop: vi.fn(async () => true),
  } as unknown as ThreadsClient;
  const out = { current: undefined as unknown as ReturnType<typeof useBashtThread> };
  const slots = createThreadSlots();
  function C() { out.current = useBashtThread(true, A, { slots, client }); return null; }
  const root = createRoot(document.createElement("div"));
  await act(async () => { root.render(createElement(C)); });
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  // the screen's own sequence (chat-screen send): the draft is consumed after `await send` only
  const d = createDrafts({ storage: () => null, now: () => 1, scope: () => null });
  d.set(A, "أرسل التقرير");
  const raw = d.get(A);
  let threw = false;
  await act(async () => { try { await out.current.send(raw.trim()); d.consume(A, raw); } catch { threw = true; } });
  const pending = out.current.pending.length;
  await act(async () => { root.unmount(); });
  return { draft: d.get(A), threw, pending };
}

describe("clear / keep the draft, by what happened to the send", () => {
  it("accepted → cleared", async () => {
    expect(await sendWith(async () => view({ state: "accepted", runId: "k" }))).toMatchObject({ draft: "", threw: false });
  });
  it("reserved (pending) → cleared: the text is in the «غير مؤكدة» bubble", async () => {
    expect(await sendWith(async () => view({ state: "reserved" }))).toMatchObject({ draft: "", threw: false, pending: 1 });
  });
  it("unknown (no answer after the one retry) → cleared, the bubble holds the text (never a second send with a new id)", async () => {
    expect(await sendWith(async () => { throw new ThreadError("network", {}, true); })).toMatchObject({ draft: "", threw: false, pending: 1 });
  });
  it("interrupted → cleared, the interrupted bubble holds it", async () => {
    expect(await sendWith(async () => view({ state: "interrupted" }))).toMatchObject({ draft: "", threw: false, pending: 1 });
  });
  it.each(["busy", "rate_limited", "bad_request", "thread_archived"])("refused before any reservation (%s) → kept", async (code) => {
    expect(await sendWith(async () => { throw new ThreadError(code, {}, false, code === "rate_limited" ? 429 : code === "busy" ? 409 : 400); }))
      .toMatchObject({ draft: "أرسل التقرير", threw: true, pending: 0 });
  });
});
