// @vitest-environment happy-dom
/**
 * B5 (P2-B5-1) the conversation's structure: one header (the page's h1), one banner by a fixed priority, the iPhone keyboard through
 * the visual viewport, and the app's top bar hidden on /chat on a phone only. Mutants this file kills (plan §8): the top bar hidden on
 * every route; offsetTop ignored; «مقفل» and «مشغول» swapped; the h1 dropped.
 */
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { BANNER_ORDER, pickBanner } from "@/lib/chat-banner";
import { applyViewportVars, KB_MIN_PX, useVisualViewport, viewportVars } from "@/lib/visual-viewport";
import ChatHeader from "@/features/chat/chat-header";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const WEB = resolve(__dirname, "..");
const src = (p: string) => readFileSync(join(WEB, p), "utf8");

describe("pickBanner: one banner, a fixed priority", () => {
  it("the order is the plan's: locked, offline, not configured, archived (auto, owner), busy elsewhere, search window, load failure", () => {
    expect(BANNER_ORDER).toEqual(["locked", "offline", "notConfigured", "autoArchived", "ownerArchived", "busyElsewhere", "searchWindow", "loadFailed"]);
  });
  it("each condition alone shows itself; nothing shows nothing", () => {
    for (const k of BANNER_ORDER) expect(pickBanner({ [k]: true })).toBe(k);
    expect(pickBanner({})).toBeNull();
  });
  it("with several at once the higher one wins (locked over busy; offline over archived; archived over busy; busy over a search window)", () => {
    expect(pickBanner({ locked: true, busyElsewhere: true })).toBe("locked");
    expect(pickBanner({ busyElsewhere: true, locked: true, offline: true })).toBe("locked");
    expect(pickBanner({ autoArchived: true, offline: true })).toBe("offline");
    expect(pickBanner({ busyElsewhere: true, ownerArchived: true })).toBe("ownerArchived");
    expect(pickBanner({ searchWindow: true, busyElsewhere: true, loadFailed: true })).toBe("busyElsewhere");
  });
});

describe("the iPhone keyboard: the root follows the visual viewport", () => {
  it("height and offsetTop become --vvh / --vv-top; the keyboard is «open» above the threshold only", () => {
    expect(viewportVars({ height: 500, offsetTop: 120 }, 844)).toEqual({ vvh: "500px", top: "120px", kb: true });
    expect(viewportVars({ height: 844, offsetTop: 0 }, 844)).toEqual({ vvh: "844px", top: "0px", kb: false });
    expect(viewportVars({ height: 844 - KB_MIN_PX, offsetTop: 0 }, 844)?.kb).toBe(false); // browser chrome, not a keyboard
    expect(viewportVars({ height: 844 - KB_MIN_PX - 1, offsetTop: 0 }, 844)?.kb).toBe(true);
    expect(viewportVars({ height: 600, offsetTop: -3 }, 844)?.top).toBe("0px");
    expect(viewportVars(null, 844)).toBeNull();
    expect(viewportVars({ height: 0, offsetTop: 0 }, 844)).toBeNull();
  });
  it("applies and removes the vars and data-kb", () => {
    const el = document.createElement("div");
    expect(applyViewportVars(el, { vvh: "400px", top: "90px", kb: true })).toBe(true);
    expect(el.style.getPropertyValue("--vvh")).toBe("400px");
    expect(el.style.getPropertyValue("--vv-top")).toBe("90px");
    expect(el.dataset.kb).toBe("open");
    applyViewportVars(el, null);
    expect(el.style.getPropertyValue("--vvh")).toBe("");
    expect(el.dataset.kb).toBeUndefined();
  });
  it("the hook follows a (fake) visualViewport, and does nothing without one", async () => {
    const listeners: Record<string, () => void> = {};
    const vv = { height: 844, offsetTop: 0, addEventListener: (t: string, f: () => void) => { listeners[t] = f; }, removeEventListener: (t: string) => { delete listeners[t]; } };
    Object.defineProperty(window, "visualViewport", { value: vv, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: 844, configurable: true });
    const el = document.createElement("div");
    const ref = { current: el };
    function C() { useVisualViewport(ref); return null; }
    const host = document.createElement("div");
    const root = createRoot(host);
    await act(async () => { root.render(createElement(C)); });
    expect(el.style.getPropertyValue("--vvh")).toBe("844px");
    vv.height = 480; vv.offsetTop = 260;
    await act(async () => { listeners.resize(); await new Promise((r) => requestAnimationFrame(() => r(null))); });
    expect(el.style.getPropertyValue("--vvh")).toBe("480px");
    expect(el.style.getPropertyValue("--vv-top")).toBe("260px");
    expect(el.dataset.kb).toBe("open");
    await act(async () => { root.unmount(); });
    expect(el.style.getPropertyValue("--vvh")).toBe(""); // removed when the screen goes
    expect(listeners.resize).toBeUndefined();
    Object.defineProperty(window, "visualViewport", { value: null, configurable: true });
    const el2 = document.createElement("div"); const ref2 = { current: el2 };
    function D() { useVisualViewport(ref2); return null; }
    const r2 = createRoot(document.createElement("div"));
    await act(async () => { r2.render(createElement(D)); });
    expect(el2.getAttribute("style")).toBeNull(); // no visualViewport: the CSS fallback (100dvh) stays
    // …and the keyboard is taken as open while the composer is focused (the old :has(textarea:focus) rule, now an attribute)
    document.body.appendChild(el2);
    el2.innerHTML = '<form class="composer"><textarea></textarea></form><button>x</button>';
    el2.querySelector("textarea")!.focus();
    expect(el2.dataset.kb).toBe("open");
    el2.querySelector("button")!.focus();
    expect(el2.dataset.kb).toBeUndefined();
    await act(async () => { r2.unmount(); });
    el2.remove();
  });
  it("the CSS sizes the phone root from the vars, with the old 100dvh as the fallback", () => {
    const css = src("features/chat/chat.css");
    expect(css).toMatch(/\.chat-page \{ position: fixed; inset-inline: 0; inset-block-start: var\(--vv-top, 0px\); block-size: var\(--vvh, 100dvh\);/);
    expect(css).toMatch(/\.chat-page\[data-kb="open"\] \{ padding-block-end: 0; \}/);
    // perf (verifier round 2): no `:has(… textarea:focus)` — re-checked on every DOM change of the conversation; the fallback is JS
    expect(css + src("app/globals.css")).not.toMatch(/:has\([^)]*:focus/);
    expect(src("lib/visual-viewport.ts")).toMatch(/el\.addEventListener\("focusin", typing\); el\.addEventListener\("focusout", typing\);/);
    // the bottom bar goes with the KEYBOARD (data-kb) where the viewport is followed; on focus only without it (no layout jump on a tap)
    expect(src("app/globals.css")).toContain('body:has(.chat-page[data-kb="open"]) .bottom-nav { display: none; }');
  });
});

describe("one header: the page's h1 is the conversation's title", () => {
  it("renders the title as the h1, one status line, the list button and «محادثة جديدة»", () => {
    const html = renderToStaticMarkup(createElement(ChatHeader, { title: "خطة الأسبوع", status: "جاهز", tone: "ok", onOpenThreads: () => {}, onOpenActions: () => {}, onNewThread: () => {} }));
    expect(html).toMatch(/<h1 class="chat-h1"><button type="button" class="chat-title-btn" aria-haspopup="dialog"[^>]*><span class="who-name"><bdi>خطة الأسبوع<\/bdi><\/span><\/button><\/h1>/);
    expect(html.match(/<small/g)).toHaveLength(1); // the B4 tests read `.chat-head small`
    expect(html).toContain('<small class="chat-status" data-tone="ok">');
    expect(html).toContain('aria-label="المحادثات والأرشيف"');
    expect(html).toContain('aria-label="محادثة جديدة"');
    expect(html.startsWith('<header class="chat-head">')).toBe(true);
  });
  it("without actions the title is plain text (still the h1)", () => {
    const html = renderToStaticMarkup(createElement(ChatHeader, { title: "الأرشيف", status: "للقراءة فقط" }));
    expect(html).toContain('<h1 class="chat-h1"><span class="who-name"><bdi>الأرشيف</bdi></span></h1>');
    expect(html).not.toContain("button");
  });
  it("the screen has no other (hidden, fixed) h1 once it is drawn", () => {
    const chat = src("features/chat/chat-screen.tsx");
    const main = chat.slice(chat.indexOf('<div className="page chat-page" ref={root}>'));
    expect(main).not.toMatch(/<h1/);
    expect(chat).toMatch(/<ChatHeader title=\{title\}/);
  });
});

describe("the app's top bar: hidden on /chat on a phone, nowhere else", () => {
  it("app-shell marks the conversation route only", () => {
    expect(src("components/app-shell.tsx")).toMatch(/className=\{"shell" \+ \(isActive\(pathname, "\/chat"\) \? " route-chat" : ""\)\}/);
  });
  it("the only rule that hides .topbar itself (not a child, not in print) is scoped to .route-chat inside max-width: 899px", () => {
    const css = src("app/globals.css");
    const lines = css.split("\n").filter((l) => /(^|[\s,{])\.topbar\s*(,|\{)[^}]*display:\s*none/.test(l) && !/@media print/.test(l));
    expect(lines).toEqual(["@media (max-width: 899px) { .route-chat .topbar { display: none; } }"]);
    expect(src("features/chat/chat.css")).not.toMatch(/\.topbar/);
  });
});
