// @vitest-environment happy-dom
/**
 * B5 (P2-B5-2) the composer: the main button's states, the Enter policy (touch / fine pointer / IME), the growth limit, the
 * composer's markup, and «إيقاف» reading the stopped run at once (F1). Mutants killed here (plan §8): the IME guard removed;
 * enterKeyHint="send" on touch; «إرسال» while a reply runs; the stop waiting for POLL_MS; growth without a limit.
 */
import { act, createElement, createRef } from "react";
import { createRoot, type Root } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/basht-client", async (orig) => {
  const m = await orig<typeof import("@/lib/basht-client")>();
  return { ...m, bashtClient: { ...m.bashtClient, status: async () => ({ enabled: true, authenticated: true }), sessions: async () => [] } };
});

import { composerPrimary, enterKeyHintFor, enterPolicy, PRIMARY_LABEL } from "@/lib/composer-state";
import { draftHeight, maxDraftHeight, MAX_LINES } from "@/lib/autosize";
import Composer, { type ComposerProps } from "@/features/chat/composer";
import { drafts } from "@/lib/drafts";
import { pollPause, useBashtThread, wakePoll } from "@/features/chat/use-basht";
import { createThreadSlots, type ThreadsClient } from "@/lib/basht-threads";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const src = (p: string) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

describe("composerPrimary: the one main button", () => {
  const base = { running: false, hasContent: false };
  it.each([
    [{ running: true }, "stop", false],
    [{ running: true, stopping: true }, "stopping", true],
    [{ running: true, hasContent: true }, "stop", false], // never «إرسال» while a reply runs
    [{ preparing: true, hasContent: true }, "preparing", true],
    [{ hasContent: true }, "send", false],
    [{ hasContent: true, blocked: true }, "send", true],
    [{ voice: true }, "voice", false],
    [{ voice: true, hasContent: true }, "send", false],
    [{}, "send", true],
  ])("%o → %s (disabled %s)", (over, kind, disabled) => {
    const p = composerPrimary({ ...base, ...over });
    expect(p.kind).toBe(kind);
    expect(p.disabled).toBe(disabled);
    expect(p.label).toBe(PRIMARY_LABEL[kind as keyof typeof PRIMARY_LABEL]);
  });
  it("the labels say what the button does (visible name = accessible name)", () => {
    expect(PRIMARY_LABEL).toMatchObject({ stop: "إيقاف الرد", stopping: "يوقف…", send: "إرسال" });
    expect(PRIMARY_LABEL.voice).toContain("محادثة صوتية");
  });
});

describe("enterPolicy: Return never sends while an input method composes", () => {
  it.each([
    [{ key: "Enter" }, true, "send"],
    [{ key: "Enter", shiftKey: true }, true, "newline"],
    [{ key: "Enter" }, false, "newline"], // a touch keyboard: the button sends
    [{ key: "Enter", isComposing: true }, true, "newline"],
    [{ key: "Enter", keyCode: 229 }, true, "newline"],
    [{ key: "Enter", isComposing: true }, false, "newline"],
    [{ key: "a" }, true, "ignore"],
  ])("%o, fine pointer %s → %s", (e, fine, want) => expect(enterPolicy(e, fine)).toBe(want));
  it("the Return key says «إرسال» only where Enter sends", () => {
    expect(enterKeyHintFor(true)).toBe("send");
    expect(enterKeyHintFor(false)).toBe("enter");
  });
});

describe("the draft grows to 6 lines or 35% of the visible screen", () => {
  it("max = min(6 lines + padding, 35% of the viewport)", () => {
    expect(MAX_LINES).toBe(6);
    expect(maxDraftHeight(24, 20, 844)).toBe(164);
    expect(maxDraftHeight(24, 20, 400)).toBe(140); // the keyboard is open: 35% of what is left
  });
  it("beyond the max the draft scrolls inside", () => {
    expect(draftHeight(80, 44, 164)).toEqual({ height: 80, scroll: false });
    expect(draftHeight(30, 44, 164)).toEqual({ height: 44, scroll: false });
    expect(draftHeight(400, 44, 164)).toEqual({ height: 164, scroll: true });
  });
});

const noop = () => {};
let convN = 0;
/** `draft`: the text the conversation's draft holds (lib/drafts, memory: no owner scope in a test). */
const props = ({ draft = "", ...over }: Partial<ComposerProps> & { draft?: string } = {}): ComposerProps => {
  const conv = `test-${++convN}`;
  if (draft) drafts().set(conv, draft);
  return { conv, inputRef: createRef<HTMLTextAreaElement>(), onSend: noop, onStop: noop, running: false, stopping: false, blocked: false,
  hasAttachments: false, preparing: false, voice: true, onVoice: noop, attach: null, error: "",
  mic: { noteMode: false, recorder: { phase: "idle", recording: false, starting: false, elapsed: 0, supported: true, error: "", stop: noop, cancel: noop, record: async () => ({ audio: null, ended: "cancel" }) } as never,
    dictation: { listening: false, supported: true, error: "", start: noop, stop: noop, abort: noop } as never, noteBusy: false, live: false, recordNote: noop },
  ...over,
  };
};
describe("the composer's markup", () => {
  it("the draft keeps its writing direction per text, Return is a new line on touch, the button is the voice entry when empty", () => {
    const html = renderToStaticMarkup(createElement(Composer, props()));
    expect(html).toMatch(/<textarea[^>]*dir="auto"/);
    expect(html).toMatch(/<textarea[^>]*enterKeyHint="enter"/i);
    expect(html).toContain('data-kind="voice"');
    expect(html).toContain(`aria-label="${PRIMARY_LABEL.voice}"`);
    expect(html).not.toContain("scaleX(-1)"); // the arrow points up: nothing to mirror in RTL
  });
  it("with text it is «إرسال»; while a reply runs it is «إيقاف الرد», never «إرسال»", () => {
    expect(renderToStaticMarkup(createElement(Composer, props({ draft: "مرحبا" })))).toContain('aria-label="إرسال"');
    const running = renderToStaticMarkup(createElement(Composer, props({ draft: "مرحبا", running: true })));
    expect(running).toContain('aria-label="إيقاف الرد"');
    expect(running).not.toContain('aria-label="إرسال"');
    expect(renderToStaticMarkup(createElement(Composer, props({ running: true, stopping: true })))).toMatch(/aria-label="يوقف…"[^>]*|disabled=""[^>]*aria-label="يوقف…"/);
  });
  it("each mic's name contains its visible tag as a word (WCAG 2.5.3, axe label-content-name-mismatch)", () => {
    const base = props();
    const engine = renderToStaticMarkup(createElement(Composer, { ...base, mic: { ...base.mic, noteMode: true } }));
    expect(engine).toMatch(/aria-label="[^"]*(^|\s)باشت(\s|")/);
    const dict = renderToStaticMarkup(createElement(Composer, base));
    expect(dict).toMatch(/aria-label="[^"]*إملاء[^"]*"/);
  });
  it("one error line, ABOVE the draft (the keyboard never hides it)", () => {
    const html = renderToStaticMarkup(createElement(Composer, props({ error: "تعذّر الإرسال" })));
    expect(html.indexOf('role="alert"')).toBeGreaterThan(-1);
    expect(html.indexOf('role="alert"')).toBeLessThan(html.indexOf("<textarea"));
  });
  it("«إرسال» keeps the focus in the draft (pointer/mouse down are prevented for send only)", () => {
    const c = src("features/chat/composer.tsx");
    expect(c).toMatch(/onPointerDown=\{\(e\) => \{ if \(primary\.kind === "send"\) e\.preventDefault\(\); \}\}/);
    expect(c).toMatch(/onMouseDown=\{\(e\) => \{ if \(primary\.kind === "send"\) e\.preventDefault\(\); \}\}/);
  });
  it("a keystroke-composed Enter (IME) does not call send (rendered)", async () => {
    const sent = vi.fn();
    const host = document.createElement("div"); document.body.append(host);
    let root!: Root;
    Object.defineProperty(window, "matchMedia", { configurable: true, value: (q: string) => ({ matches: q.includes("pointer: fine"), media: q, addEventListener: noop, removeEventListener: noop, addListener: noop, removeListener: noop }) });
    await act(async () => { root = createRoot(host); root.render(createElement(Composer, props({ draft: "سلام", onSend: sent }))); });
    const ta = host.querySelector("textarea")!;
    await act(async () => { ta.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, isComposing: true })); });
    expect(sent).not.toHaveBeenCalled();
    await act(async () => { ta.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
    expect(sent).toHaveBeenCalledTimes(1); // a fine pointer: Enter sends
    await act(async () => { root.unmount(); });
    host.remove();
  });  it("Codex P2: a viewport resize (keyboard over a multi-line draft, rotation) measures the 35% limit again, without a text change", async () => {
    const host = document.createElement("div"); document.body.append(host);
    let root!: Root;
    Object.defineProperty(window, "matchMedia", { configurable: true, value: (q: string) => ({ matches: false, media: q, addEventListener: noop, removeEventListener: noop, addListener: noop, removeListener: noop }) });
    const raf = vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb: FrameRequestCallback) => { cb(0); return 1; });
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 844 });
    await act(async () => { root = createRoot(host); root.render(createElement(Composer, props({ draft: "سطر\nسطر\nسطر\nسطر" }))); });
    const ta = host.querySelector("textarea")!;
    const before = ta.style.maxHeight;
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 400 }); // the keyboard took the lower half
    await act(async () => { window.dispatchEvent(new Event("resize")); });
    expect(before).not.toBe("");
    expect(ta.style.maxHeight).not.toBe(before);
    expect(parseFloat(ta.style.maxHeight)).toBeLessThanOrEqual(Math.round(400 * 0.35));
    await act(async () => { root.unmount(); });
    raf.mockRestore();
    host.remove();
  });
});

describe("F1: «إيقاف» reads the stopped run at once, not after the poll interval", () => {
  afterEach(() => vi.useRealTimers());
  it("wakePoll ends a pause now", async () => {
    const t0 = Date.now();
    const p = pollPause(5000);
    wakePoll();
    await p;
    expect(Date.now() - t0).toBeLessThan(100);
  });
  it("the thread hook's stop: the engine is asked to stop, then the run is read again immediately", async () => {
    const A = "0123456789abcdef0123456789abcdef", K = "d65fc949-4113-4cbe-a1a1-29f47545d14c";
    let stopped = false;
    const client = {
      history: vi.fn(async () => ({ messages: [], earlier: null })), pendingSends: vi.fn(async () => []),
      run: vi.fn(async () => ({ status: stopped ? "stopped" : "running", text: "", failed: false, steps: [], state: "accepted", interrupted: false, resumed: null, located: true })),
      stop: vi.fn(async () => { stopped = true; return true; }),
    } as unknown as ThreadsClient & { run: ReturnType<typeof vi.fn> };
    const slots = createThreadSlots();
    slots.update(A, () => ({ activeRun: { id: K, tid: A, prompt: "مهمة طويلة", at: Date.now() } }));
    const out = { current: undefined as unknown as ReturnType<typeof useBashtThread> };
    function C() { out.current = useBashtThread(true, A, { slots, client }); return null; }
    const host = document.createElement("div");
    let root!: Root;
    await act(async () => { root = createRoot(host); root.render(createElement(C)); });
    for (let i = 0; i < 20 && !out.current.live; i++) await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
    expect(out.current.live?.runId).toBe(K);
    const before = client.run.mock.calls.length;
    const t0 = Date.now();
    await act(async () => { await out.current.stop(); });
    for (let i = 0; i < 40 && out.current.live; i++) await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
    expect(client.run.mock.calls.length).toBeGreaterThan(before);
    expect(out.current.live).toBeNull();
    expect(Date.now() - t0).toBeLessThan(1000); // < POLL_MS (1200 ms): the pause was woken
    await act(async () => { root.unmount(); });
  });
});
