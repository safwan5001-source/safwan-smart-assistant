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
  it("text typed before the owner's scope was read joins THAT owner's drafts once known, AFTER a stored one (never replacing or dropping it)", () => {
    const storage = memStorage();
    const first = rig({ storage }); first.d.set("B", "مسودة ب المخزنة"); first.d.flush();
    const r = rig({ scope: null, storage });
    r.d.set("A", "كتبت قبل معرفة المالك"); r.d.set("B", "لا تكتب فوق ب");
    r.scope(OWNER_A);
    expect(r.d.get("A")).toBe("كتبت قبل معرفة المالك");
    expect(r.d.get("B")).toBe("مسودة ب المخزنة\nلا تكتب فوق ب");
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
    r.scope(OWNER_B); r.at(r.now() + 1000); r.d.ownerConfirmed(); // the server confirms an owner: writing resumes for that scope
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

describe("verifier round 2 (I-A, I-B, m-3): a wipe in another tab, then the owner confirmed again", () => {
  const ev = (key: string | null, newValue: string | null) => ({ key, newValue });
  it("R1 / I-B: a pending write that fires after another tab's sign-out never re-creates the key; the event decides", () => {
    const storage = memStorage();
    const r = rig({ storage });
    r.d.set("A", "مسودة"); r.d.flush();
    r.d.set("A", "مسودة سرّية"); // a write is pending (400 ms)
    const other = rig({ storage }); other.d.wipe(); // the other tab signs out: marker + key removed
    r.run(); // our pending write fires BEFORE the storage event arrives
    expect(storage.m.has(DRAFTS_KEY)).toBe(false);
    r.d.fromOtherTab(ev(DRAFTS_KEY, null));
    expect(r.d.get("A")).toBe("");
    expect(storage.m.has(DRAFTS_KEY)).toBe(false);
  });
  it("R1 / I-B: a write of ours that landed first is undone when the removal event arrives", () => {
    const storage = memStorage();
    const r = rig({ storage });
    r.d.set("A", "مسودة"); r.d.flush();
    storage.m.delete(DRAFTS_KEY); // an old tab removed the key (no marker)
    r.d.set("A", "مسودة ثانية"); // …and our write raced it: the key is absent, it was there → treated as a wipe, nothing written
    r.d.flush();
    expect(storage.m.has(DRAFTS_KEY)).toBe(false);
    expect(r.d.get("A")).toBe("");
    // the event itself (newValue null) wipes even when the key is back by the time it is handled (our raced write)
    const s2 = memStorage(); const t = rig({ storage: s2 });
    t.d.set("A", "x"); t.d.flush();
    t.d.fromOtherTab(ev(DRAFTS_KEY, null)); // the stored key still holds OUR text: it is removed
    expect(s2.m.has(DRAFTS_KEY)).toBe(false);
  });
  it("R2 / I-A: «مسح البيانات» elsewhere while still signed in: memory cleared, then saving resumes once the server confirms the SAME owner", () => {
    const storage = memStorage();
    const recheck = vi.fn();
    let now = Date.UTC(2026, 10, 29, 9, 0);
    const d = createDrafts({ storage: () => storage, now: () => now, scope: () => OWNER_A, setTimer: () => 1, clearTimer: () => {}, recheck });
    d.set("A", "قبل المسح"); d.flush();
    storage.m.set("safwan-drafts-wiped", String(now)); storage.m.delete(DRAFTS_KEY);
    d.fromOtherTab(ev(DRAFTS_KEY, null));
    expect(d.get("A")).toBe("");
    expect(recheck).toHaveBeenCalledTimes(1); // the gate is asked who is signed in now
    d.set("A", "بعد المسح"); d.flush();
    expect(storage.m.has(DRAFTS_KEY)).toBe(false); // not before the confirmation
    now += 500; d.ownerConfirmed(); d.flush();
    expect(stored(storage).scopes[OWNER_A].A.t).toBe("بعد المسح");
  });
  it("I-A: the wipe marker alone (the key absent in the first place) stops writes until a confirmation after it", () => {
    const storage = memStorage();
    const r = rig({ storage });
    r.d.ownerConfirmed();
    storage.m.set("safwan-drafts-wiped", String(r.now() + 10)); // another tab wiped later (it had no drafts: no removal event)
    r.d.set("A", "بعد خروج تبويب آخر"); r.d.flush();
    expect(storage.m.has(DRAFTS_KEY)).toBe(false);
    r.at(r.now() + 60_000); r.d.ownerConfirmed(); r.d.flush();
    expect(stored(storage).scopes[OWNER_A].A.t).toBe("بعد خروج تبويب آخر");
  });
  it("I-A: a confirmation writes only the confirmed owner's text (another owner's pending text is dropped)", () => {
    const storage = memStorage();
    let sc: string | null = OWNER_A; let now = Date.UTC(2026, 10, 29, 9, 0);
    const d = createDrafts({ storage: () => storage, now: () => now, scope: () => sc, setTimer: () => 1, clearTimer: () => {} });
    d.set("A", "قبل"); d.flush();
    d.fromOtherTab(ev(null, null)); // the whole storage cleared elsewhere
    d.set("A", "كتبه المالك أ بعد المسح");
    sc = OWNER_B; now += 1000; d.ownerConfirmed(); d.flush();
    expect(storage.m.has(DRAFTS_KEY)).toBe(false);
  });
  it("this tab's own wipe (sign-out, «مسح البيانات») writes the marker first, then removes the key, and asks the gate", () => {
    const storage = memStorage(); const recheck = vi.fn();
    const d = createDrafts({ storage: () => storage, now: () => 1234, scope: () => OWNER_A, setTimer: () => 1, clearTimer: () => {}, recheck });
    d.set("A", "x"); d.flush();
    const order: string[] = [];
    storage.setItem.mockImplementation((k: string, v: string) => { order.push("set " + k); storage.m.set(k, v); });
    storage.removeItem.mockImplementation((k: string) => { order.push("remove " + k); storage.m.delete(k); });
    expect(d.wipe()).toBe(true);
    expect(order).toEqual(["set safwan-drafts-wiped", "remove " + DRAFTS_KEY]);
    expect(storage.m.get("safwan-drafts-wiped")).toBe("1234");
    expect(recheck).toHaveBeenCalled();
  });
  it("R3 / m-3: ?draft= text that arrives before the owner is known is ADDED after a stored draft of the same conversation", () => {
    const storage = memStorage();
    const first = rig({ storage }); first.d.set("legacy", "مسودة سابقة"); first.d.flush();
    const r = rig({ scope: null, storage });
    r.d.append("legacy", "نص من مركز القيادة");
    r.scope(OWNER_A);
    expect(r.d.get("legacy")).toBe("مسودة سابقة\nنص من مركز القيادة");
    r.d.flush();
    expect(stored(storage).scopes[OWNER_A].legacy.t).toBe("مسودة سابقة\nنص من مركز القيادة");
  });
  it("owner-scope: every authenticated answer CONFIRMS (even the same scope); an unknown one does not; the gate's check runs on demand", async () => {
    const os = await import("@/lib/owner-scope");
    os.resetOwnerScopeForTests();
    const seen = vi.fn(); os.onOwnerConfirmed(seen);
    os.confirmOwnerScope(OWNER_A); os.confirmOwnerScope(OWNER_A);
    expect(seen).toHaveBeenCalledTimes(2); // the same owner twice: confirmed twice (a scope change is NOT required — review I-A)
    os.confirmOwnerScope("not-a-scope");
    expect(seen).toHaveBeenCalledTimes(2);
    expect(os.getOwnerScope()).toBeNull();
    const check = vi.fn(); const off = os.setOwnerCheck(check);
    os.requestOwnerCheck(); expect(check).toHaveBeenCalledTimes(1);
    off(); os.requestOwnerCheck(); expect(check).toHaveBeenCalledTimes(1);
    os.resetOwnerScopeForTests();
  });
  it("the gate confirms the owner on every authenticated answer, and the drafts listen to it", () => {
    const gate = src("components/owner-gate.tsx");
    expect(gate).toMatch(/if \(s\.authenticated\) confirmOwnerScope\(s\.owner_scope\); else setOwnerScope\(null\);/);
    expect(gate).toMatch(/setOwnerCheck\(\(\) => void check\(\)\)/);
    expect(src("lib/drafts.ts")).toMatch(/onOwnerConfirmed\(\(\) => shared\?\.ownerConfirmed\(\)\)/);
    expect(src("lib/drafts.ts")).toMatch(/d\.fromOtherTab\(\{ key: e\.key, newValue: e\.newValue \}\)/);
    expect(src("features/chat/use-draft.ts")).toMatch(/d\.reconcile\(\);/);
  });
  it("Codex P2: a wipe whose storage event was never delivered (the tab was elsewhere) is caught by the marker: no erased draft comes back", () => {
    const storage = memStorage();
    let now = Date.UTC(2026, 11, 1, 9, 0);
    const recheck = vi.fn();
    const d = createDrafts({ storage: () => storage, now: () => now, scope: () => OWNER_A, setTimer: () => 1, clearTimer: () => {}, recheck });
    d.ownerConfirmed();
    d.set("legacy", "سر قبل المسح"); d.flush();
    // the other tab wipes; THIS tab gets no storage event
    now += 1000; storage.m.set("safwan-drafts-wiped", String(now)); storage.m.delete(DRAFTS_KEY);
    now += 1000; d.ownerConfirmed(); // the gate confirms the same owner again
    expect(d.get("legacy")).toBe("");
    // entering the screen (reconcile) also catches it, and the next keystroke too
    const e = createDrafts({ storage: () => storage, now: () => now, scope: () => OWNER_A, setTimer: () => 1, clearTimer: () => {}, recheck });
    e.ownerConfirmed(); e.set("legacy", "قديم"); e.flush();
    now += 1000; storage.m.set("safwan-drafts-wiped", String(now)); storage.m.delete(DRAFTS_KEY);
    expect(e.reconcile()).toBe(true);
    expect(e.get("legacy")).toBe("");
    expect(e.reconcile()).toBe(false);
    const f = createDrafts({ storage: () => storage, now: () => now, scope: () => OWNER_A, setTimer: () => 1, clearTimer: () => {}, recheck });
    f.ownerConfirmed(); f.set("A", "أ"); f.set("B", "ب"); f.flush();
    now += 1000; storage.m.set("safwan-drafts-wiped", String(now)); storage.m.delete(DRAFTS_KEY);
    f.set("A", "بعد المسح");
    expect(f.get("B")).toBe("");
    expect(f.get("A")).toBe("بعد المسح");
    // this page's OWN wipe is not mistaken for a missed one
    const g = createDrafts({ storage: () => storage, now: () => now, scope: () => OWNER_A, setTimer: () => 1, clearTimer: () => {}, recheck });
    const rc = vi.fn();
    const h = createDrafts({ storage: () => storage, now: () => now, scope: () => OWNER_A, setTimer: () => 1, clearTimer: () => {}, recheck: rc });
    h.ownerConfirmed(); now += 1000; h.wipe(); h.set("A", "بعد مسح البيانات هنا");
    expect(rc).toHaveBeenCalledTimes(1); // its own wipe asked once; the next keystroke does not treat it as a missed wipe
    expect(h.get("A")).toBe("بعد مسح البيانات هنا");
    g.ownerConfirmed(); now += 1000; g.wipe(); now += 1000; g.ownerConfirmed(); g.set("A", "بعد خروجي"); g.flush();
    expect(g.reconcile()).toBe(false);
    expect(stored(storage).scopes[OWNER_A].A.t).toBe("بعد خروجي");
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
    // (B7: documents count as content too; the refusal still comes before the send)
    const refusedAt = send.indexOf("if (!quick.handled && (text || photos.length || docFiles.length) && !ready) {");
    expect(refusedAt).toBeGreaterThan(-1);
    expect(refusedAt).toBeLessThan(call);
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

describe("Codex P2: the store starts after the gate confirmed the owner", () => {
  it("with a wipe marker on the device, starting the store asks the gate again, and its answer lets writing resume", async () => {
    vi.resetModules();
    const os2 = await import("@/lib/owner-scope");
    const lib = await import("@/lib/drafts");
    window.localStorage.clear();
    window.localStorage.setItem("safwan-drafts-wiped", String(Date.now() - 60_000)); // an earlier sign-out on this device
    os2.confirmOwnerScope("0123456789abcdef"); // the gate confirmed BEFORE the store existed (another route first)
    const check = vi.fn(() => os2.confirmOwnerScope("0123456789abcdef"));
    os2.setOwnerCheck(check);
    const d = lib.drafts();
    expect(check).toHaveBeenCalledTimes(1);
    d.set("A", "بعد الدخول"); d.flush();
    expect(JSON.parse(window.localStorage.getItem(lib.DRAFTS_KEY) ?? "{}").scopes?.["0123456789abcdef"]?.A?.t).toBe("بعد الدخول");
    window.localStorage.clear(); os2.resetOwnerScopeForTests();
  });
  it("no wipe marker: no extra check", async () => {
    vi.resetModules();
    const os2 = await import("@/lib/owner-scope");
    const lib = await import("@/lib/drafts");
    window.localStorage.clear();
    const check = vi.fn(); os2.setOwnerCheck(check);
    lib.drafts();
    expect(check).not.toHaveBeenCalled();
    os2.resetOwnerScopeForTests();
  });
});

describe("verifier m-a: one wipe in another tab asks the owner again once", () => {
  it("the marker event then the key-removal event: one recheck; a later, new wipe asks again", () => {
    const storage = memStorage(); const recheck = vi.fn(); let now = Date.UTC(2026, 11, 1, 9, 0);
    const d = createDrafts({ storage: () => storage, now: () => now, scope: () => OWNER_A, setTimer: () => 1, clearTimer: () => {}, recheck });
    d.ownerConfirmed(); d.set("A", "x"); d.flush();
    now += 1000; storage.m.set("safwan-drafts-wiped", String(now)); storage.m.delete(DRAFTS_KEY);
    d.fromOtherTab({ key: "safwan-drafts-wiped", newValue: String(now) });
    d.fromOtherTab({ key: DRAFTS_KEY, newValue: null });
    expect(recheck).toHaveBeenCalledTimes(1);
    now += 1000; d.ownerConfirmed();
    now += 1000; storage.m.set("safwan-drafts-wiped", String(now));
    d.fromOtherTab({ key: "safwan-drafts-wiped", newValue: String(now) });
    expect(recheck).toHaveBeenCalledTimes(2);
  });
});
