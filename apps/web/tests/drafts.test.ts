// @vitest-environment happy-dom
/**
 * B5 (P2-B5-3) drafts per owner and per conversation, on this device, never sent by themselves. Mutants killed here (plan §8): the
 * owner scope dropped from the key; the draft cleared before the send is recorded; a send on restore; the draft kept after an
 * «unknown» send (a double send through the draft); no wipe on sign-out.
 */
import { act, createElement, createRef } from "react";
import { createRoot } from "react-dom/client";
import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";
import { createDrafts, DRAFT_LIMITS, DRAFT_SAVE_FAILED, DRAFTS_KEY, parseDrafts, putDraft, serializeDrafts } from "@/lib/drafts";
import { KEYS } from "@/lib/stores";

const OWNER_A = "aaaaaaaaaaaaaaaa", OWNER_B = "bbbbbbbbbbbbbbbb";
const src = (p: string) => readFileSync(new URL("../" + p, import.meta.url), "utf8");
function memStorage() {
  const m = new Map<string, string>();
  return { m, setItem: vi.fn((k: string, v: string) => { m.set(k, v); }), getItem: (k: string) => m.get(k) ?? null, removeItem: vi.fn((k: string) => { m.delete(k); }) };
}
function rig({ scope = OWNER_A as string | null, storage = memStorage() } = {}) {
  let now = Date.UTC(2026, 10, 29, 9, 0);
  let sc = scope;
  const timers: { f: () => void; ms: number }[] = [];
  const onFail = vi.fn();
  const d = createDrafts({ storage: () => storage, now: () => now, scope: () => sc, setTimer: (f, ms) => { timers.push({ f, ms }); return timers.length; }, clearTimer: () => { timers.length = 0; }, onFail });
  return { d, storage, timers, onFail, run: () => { const t = timers.splice(0); t.forEach((x) => x.f()); }, at: (ms: number) => { now = ms; }, now: () => now, scope: (s: string | null) => { sc = s; } };
}
const stored = (s: { m: Map<string, string> }) => JSON.parse(s.m.get(DRAFTS_KEY) ?? "null");

describe("one key, one shape", () => {
  it("lives under safwan-drafts-v1 (the stores' key)", () => {
    expect(DRAFTS_KEY).toBe("safwan-drafts-v1");
    expect(KEYS.drafts).toBe(DRAFTS_KEY);
  });
  it("{v:1, scopes:{owner:{conversation:{t, at}}}} — text only", () => {
    const r = rig();
    r.d.set("tidA", "مسودة"); r.d.flush();
    expect(stored(r.storage)).toEqual({ v: 1, scopes: { [OWNER_A]: { tidA: { t: "مسودة", at: r.now() } } } });
  });
});

describe("isolation: per owner AND per conversation", () => {
  it("two owners on one device never see each other's drafts", () => {
    const storage = memStorage();
    const a = rig({ storage }); a.d.set("legacy", "سر المالك أ"); a.d.flush();
    const b = rig({ scope: OWNER_B, storage });
    expect(b.d.get("legacy")).toBe("");
    b.d.set("legacy", "للمالك ب"); b.d.flush();
    const again = rig({ storage });
    expect(again.d.get("legacy")).toBe("سر المالك أ");
    expect(Object.keys(stored(storage).scopes).sort()).toEqual([OWNER_A, OWNER_B]);
  });
  it("conversations keep their own drafts", () => {
    const r = rig();
    r.d.set("A", "نص أ"); r.d.set("B", "نص ب");
    expect([r.d.get("A"), r.d.get("B")]).toEqual(["نص أ", "نص ب"]);
  });
  it("an unknown owner (scope null) is memory only: nothing is ever written", () => {
    const r = rig({ scope: null });
    r.d.set("legacy", "بلا مالك"); r.d.flush(); r.run();
    expect(r.d.get("legacy")).toBe("بلا مالك");
    expect(r.storage.setItem).not.toHaveBeenCalled();
  });
  it("text typed before the owner's scope was read joins THAT owner's drafts once known, never overwriting one", () => {
    const storage = memStorage();
    const first = rig({ storage }); first.d.set("B", "مسودة ب المخزنة"); first.d.flush();
    const r = rig({ scope: null, storage });
    r.d.set("A", "كتبت قبل معرفة المالك"); r.d.set("B", "لا تكتب فوق ب");
    r.scope(OWNER_A);
    expect(r.d.get("A")).toBe("كتبت قبل معرفة المالك");
    expect(r.d.get("B")).toBe("مسودة ب المخزنة");
    r.d.flush();
    expect(stored(storage).scopes[OWNER_A].A.t).toBe("كتبت قبل معرفة المالك");
  });
  it("after a sign-out (scope back to null) nothing of the owner shows", () => {
    const r = rig(); r.d.set("A", "للمالك");
    r.scope(null);
    expect(r.d.get("A")).toBe("");
  });
});

describe("limits: 30 days, 50 drafts an owner, 8000 characters, a size guard", () => {
  it("a draft older than 30 days is gone on read", () => {
    const t0 = Date.UTC(2026, 9, 1);
    const raw = JSON.stringify({ v: 1, scopes: { [OWNER_A]: { old: { t: "قديم", at: t0 }, fresh: { t: "جديد", at: t0 + 20 * 864e5 } } } });
    expect(parseDrafts(raw, t0 + 31 * 864e5).scopes[OWNER_A]).toEqual({ fresh: { t: "جديد", at: t0 + 20 * 864e5 } });
  });
  it("at most 50 an owner: the oldest goes", () => {
    let doc = { v: 1 as const, scopes: {} };
    for (let i = 0; i < 55; i++) doc = putDraft(doc, OWNER_A, "c" + i, "x", i);
    const keys = Object.keys(doc.scopes[OWNER_A as keyof typeof doc.scopes]);
    expect(keys).toHaveLength(DRAFT_LIMITS.perOwner);
    expect(keys).not.toContain("c0");
    expect(keys).toContain("c54");
  });
  it("8000 characters a draft; the stored JSON stays under 200 KB", () => {
    const r = rig();
    r.d.set("A", "ب".repeat(9000));
    expect(r.d.get("A")).toHaveLength(8000);
    let doc = { v: 1 as const, scopes: {} };
    for (let i = 0; i < 50; i++) doc = putDraft(doc, OWNER_A, "c" + i, "ن".repeat(8000), i);
    expect(serializeDrafts(doc).length * 2).toBeLessThanOrEqual(DRAFT_LIMITS.bytes);
  });
  it("junk in the key is ignored, never thrown", () => {
    expect(parseDrafts("{not json", 0)).toEqual({ v: 1, scopes: {} });
    expect(parseDrafts(JSON.stringify({ v: 2, scopes: {} }), 0)).toEqual({ v: 1, scopes: {} });
    expect(parseDrafts(JSON.stringify({ v: 1, scopes: { "not-a-scope": { a: { t: "x", at: 1 } } } }), 1)).toEqual({ v: 1, scopes: {} });
  });
});

describe("writes: at most one per 400 ms, at once on flush", () => {
  it("many keystrokes, one scheduled write", () => {
    const r = rig();
    for (const t of ["م", "مر", "مرح", "مرحب", "مرحبا"]) r.d.set("A", t);
    expect(r.timers).toHaveLength(1);
    expect(r.timers[0].ms).toBe(400);
    expect(r.storage.setItem).not.toHaveBeenCalled();
    r.run();
    expect(r.storage.setItem).toHaveBeenCalledTimes(1);
    expect(stored(r.storage).scopes[OWNER_A].A.t).toBe("مرحبا");
  });
  it("flush (pagehide, hidden, a conversation switch) writes now", () => {
    const r = rig();
    r.d.set("A", "قبل الإخفاء");
    r.d.flush();
    expect(r.storage.setItem).toHaveBeenCalledTimes(1);
  });
  it("a full device: the draft stays in memory and the owner is told once", () => {
    const storage = memStorage();
    storage.setItem.mockImplementation(() => { throw new DOMException("full", "QuotaExceededError"); });
    const r = rig({ storage });
    r.d.set("A", "نص"); r.d.flush(); r.d.set("A", "نص 2"); r.d.flush();
    expect(r.d.get("A")).toBe("نص 2");
    expect(r.onFail).toHaveBeenCalledTimes(1);
    expect(r.onFail).toHaveBeenCalledWith(DRAFT_SAVE_FAILED);
  });
});

describe("restore, append, consume", () => {
  it("a stored draft comes back after a reload, tagged until it is edited", () => {
    const storage = memStorage();
    const a = rig({ storage }); a.d.set("A", "مسودة محفوظة"); a.d.flush();
    const b = rig({ storage });
    expect(b.d.get("A")).toBe("مسودة محفوظة");
    expect(b.d.wasRestored("A")).toBe(true);
    b.d.set("A", "مسودة محفوظة!");
    expect(b.d.wasRestored("A")).toBe(false);
  });
  it("?draft=, «استخدم النص» and «انسخ النص إلى المسودة» add after a new line, never replace", () => {
    const r = rig();
    r.d.set("A", "ما كتبته");
    r.d.append("A", "نص مضاف");
    expect(r.d.get("A")).toBe("ما كتبته\nنص مضاف");
    r.d.append("B", "  وحده  ");
    expect(r.d.get("B")).toBe("وحده");
  });
  it("consume: the sent text leaves the draft at once (written now); text typed after it meanwhile stays", () => {
    const r = rig();
    r.d.set("A", "أرسل هذا"); r.run();
    r.d.consume("A", "أرسل هذا");
    expect(r.d.get("A")).toBe("");
    expect(stored(r.storage)).toEqual({ v: 1, scopes: {} }); // nothing left (an empty document: a removed key means a wipe)
    r.d.set("A", "أولى ثم"); r.d.set("A", "أولى ثم ثانية");
    r.d.consume("A", "أولى ثم");
    expect(r.d.get("A")).toBe("ثانية");
  });
  it("another tab's change is taken over, except in the conversation being typed in here", () => {
    const storage = memStorage();
    const here = rig({ storage }); here.d.set("A", "هنا"); here.d.set("B", "ب هنا"); here.d.flush();
    const other = rig({ storage }); other.d.set("A", "من التبويب الآخر"); other.d.set("B", "ب من الآخر"); other.d.flush();
    here.d.typing("A");
    here.d.fromOtherTab();
    expect(here.d.get("A")).toBe("هنا");
    expect(here.d.get("B")).toBe("ب من الآخر");
  });
  it("sign-out wipes every owner's drafts, memory and device", () => {
    const r = rig(); r.d.set("A", "سر"); r.d.flush();
    expect(r.d.wipe()).toBe(true);
    expect(r.d.get("A")).toBe("");
    expect(r.storage.removeItem).toHaveBeenCalledWith(DRAFTS_KEY);
  });
});

describe("review fixes (I-1, M-1, M-6)", () => {
  it("I-1: a legacy draft kept under the old key «main» comes back under «legacy» (one key in both modes)", () => {
    const storage = memStorage();
    storage.m.set(DRAFTS_KEY, JSON.stringify({ v: 1, scopes: { [OWNER_A]: { main: { t: "من قبل", at: Date.UTC(2026, 10, 29, 8, 0) } } } }));
    const r = rig({ storage });
    expect(r.d.get("legacy")).toBe("من قبل");
    expect(r.d.get("main")).toBe("");
    r.d.flush();
    expect(Object.keys(stored(storage).scopes[OWNER_A])).toEqual(["legacy"]);
  });
  it("I-1: the screen keys the legacy conversation «legacy» in both modes", () => {
    const chat = src("features/chat/chat-screen.tsx");
    expect(chat).toMatch(/const convKey = threadsOn \? tid : LEGACY_TID;/);
    expect(chat).not.toMatch(/: "main";/);
  });
  it("M-1: a sign-out in another tab (the key removed) wipes this tab's drafts and nothing is written again", () => {
    const storage = memStorage();
    const r = rig({ storage });
    r.d.set("A", "مسودة"); r.d.flush();
    storage.m.delete(DRAFTS_KEY); // the other tab wiped
    r.d.fromOtherTab();
    expect(r.d.get("A")).toBe("");
    r.d.set("A", "كتبت بعد الخروج"); r.d.flush(); r.run();
    expect(storage.m.has(DRAFTS_KEY)).toBe(false);
    r.scope(OWNER_B); // a new owner read: writing resumes for that scope
    r.d.set("A", "مالك جديد"); r.d.flush();
    expect(stored(storage).scopes[OWNER_B].A.t).toBe("مالك جديد");
  });
  it("M-1: emptying the last draft writes an empty document, never removes the key (removal means a wipe)", () => {
    const r = rig(); r.d.set("A", "x"); r.d.flush(); r.d.consume("A", "x");
    expect(stored(r.storage)).toEqual({ v: 1, scopes: {} });
  });
  it("M-6: expired drafts leave the device on the first read", () => {
    const storage = memStorage();
    const now = Date.UTC(2026, 10, 29, 9, 0);
    storage.m.set(DRAFTS_KEY, JSON.stringify({ v: 1, scopes: { [OWNER_A]: { old: { t: "قديمة", at: now - 40 * 864e5 }, A: { t: "حديثة", at: now - 864e5 } } } }));
    const r = rig({ storage });
    r.d.get("A");
    expect(Object.keys(stored(storage).scopes[OWNER_A])).toEqual(["A"]);
  });
});

describe("the screen's rules (never sent by itself; cleared only once the text is a send record)", () => {
  const chat = src("features/chat/chat-screen.tsx");
  it("the drafts module never sends anything", () => {
    expect(src("lib/drafts.ts")).not.toMatch(/send\(|fetch\(|basht/);
    expect(src("features/chat/use-draft.ts")).not.toMatch(/send\(/);
  });
  it("the draft is consumed only AFTER basht.send resolved (accepted, or recorded as unknown/interrupted); a refusal throws first", () => {
    const send = chat.slice(chat.indexOf("const send = async () => {"), chat.indexOf("/** A voice note: recorded here"));
    const call = send.indexOf("try { await basht.send(text, photos,");
    expect(call).toBeGreaterThan(-1);
    expect(send.indexOf("clearSent();", call)).toBeGreaterThan(call);
    const catchBlock = send.slice(send.indexOf("catch (e) { pics.unlock("), send.indexOf("} else if (id) {"));
    expect(catchBlock).not.toMatch(/clearSent|consume/);
    // refused up front (offline, locked, archived, busy): returns before anything clears
    expect(send.indexOf("if (!quick.handled && (text || photos.length) && !ready) {")).toBeLessThan(call);
  });
  it("sign-out wipes the drafts (lib/sign-out) and says so when it could not", async () => {
    const so = src("lib/sign-out.ts");
    expect(so).toMatch(/const draftsCleared = wipeDrafts\(\);/);
    const { wipeLeftovers } = await import("@/lib/sign-out");
    expect(wipeLeftovers({ filesCleared: true, serverErased: true, attachmentsCleared: true, draftsCleared: false })).toEqual(["مسودات الرسائل على هذا الجهاز"]);
  });
  it("restoring a draft never sends it (the composer renders it; send is not called)", async () => {
    const { drafts } = await import("@/lib/drafts");
    const { setOwnerScope } = await import("@/lib/owner-scope");
    const { default: Composer } = await import("@/features/chat/composer");
    // a draft on the device for this owner: it comes back on its own (restored), and still nothing is sent
    localStorage.setItem(DRAFTS_KEY, JSON.stringify({ v: 1, scopes: { cccccccccccccccc: { "restore-test": { t: "نص مستعاد", at: Date.now() } } } }));
    setOwnerScope("cccccccccccccccc");
    expect(drafts().wasRestored("restore-test")).toBe(true);
    const onSend = vi.fn();
    const noop = () => {};
    const host = document.createElement("div");
    const root = createRoot(host);
    await act(async () => {
      root.render(createElement(Composer, { conv: "restore-test", inputRef: createRef<HTMLTextAreaElement>(), onSend, onStop: noop, running: false, stopping: false, blocked: false,
        hasAttachments: false, preparing: false, voice: true, onVoice: noop, attach: null, error: "",
        mic: { noteMode: false, recorder: { phase: "idle", recording: false, starting: false, elapsed: 0, supported: true, error: "", stop: noop, cancel: noop } as never,
          dictation: { listening: false, supported: true, error: "", start: noop, stop: noop, abort: noop } as never, noteBusy: false, live: false, recordNote: noop } }));
    });
    await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
    expect(host.querySelector("textarea")?.value).toBe("نص مستعاد");
    expect(host.textContent).toContain("مسودة محفوظة على هذا الجهاز");
    expect(onSend).not.toHaveBeenCalled();
    await act(async () => { root.unmount(); });
  });
});
