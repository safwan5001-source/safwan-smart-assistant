// @vitest-environment happy-dom
// Codex P2 (PR #73): a conversation that opens with its top sentinel already inside the observer margin must still page older messages
// once the reader scrolls up (the observer reported "intersecting" BEFORE loading was eligible, and reports no change afterwards).
import { act, createElement, type ComponentProps } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import MessageList from "@/features/chat/message-list";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("automatic paging after a restore near the top (Codex P2)", () => {
  it("the first upward scroll loads older messages when the sentinel is already near the top; once only", async () => {
    const reports: ((es: { isIntersecting: boolean }[]) => void)[] = [];
    vi.stubGlobal("IntersectionObserver", class { constructor(cb: (es: { isIntersecting: boolean }[]) => void) { reports.push(cb); } observe() {} disconnect() {} });
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    const onLoadEarlier = vi.fn();
    const host = document.createElement("div"); document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => {
      // the list's props type requires children; they are passed as createElement's third argument (react/no-children-prop)
      const props = { listKey: "c:A", rows: 3, ready: true, focusId: null, focusReq: 0, hasEarlier: true, loadingOlder: false, onLoadEarlier, announce: "" } as unknown as ComponentProps<typeof MessageList>;
      root.render(createElement(MessageList, props, createElement("article", { id: "m-1" }, "x")));
    });
    const log = host.querySelector(".chat-log") as HTMLElement;
    // the observer's first report: the top is already within the margin, but the reader has not scrolled up yet → nothing
    await act(async () => { reports.at(-1)!([{ isIntersecting: true }]); });
    expect(onLoadEarlier).not.toHaveBeenCalled();
    // the reader scrolls up (away from the bottom): no new observer report, yet older messages load
    Object.defineProperty(log, "scrollHeight", { configurable: true, value: 3000 });
    Object.defineProperty(log, "clientHeight", { configurable: true, value: 600 });
    log.scrollTop = 100;
    await act(async () => { log.dispatchEvent(new Event("scroll")); });
    expect(onLoadEarlier).toHaveBeenCalledTimes(1);
    log.scrollTop = 50;
    await act(async () => { log.dispatchEvent(new Event("scroll")); });
    expect(onLoadEarlier).toHaveBeenCalledTimes(1); // not again on every scroll (the observer drives the rest)
    await act(async () => { root.unmount(); });
    vi.unstubAllGlobals();
  });
});
