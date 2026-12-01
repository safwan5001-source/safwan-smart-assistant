/**
 * B5 (P2-B5-3) drafts per conversation, kept on this device (D-B5-5 + the owner's amendment): one draft per OWNER (lib/owner-scope)
 * and per conversation, in localStorage under one key, text only (photos are never stored), for 30 days at most, wiped on sign-out
 * (lib/sign-out), and NEVER sent by itself — restoring a draft only puts text back in the composer.
 *
 *   localStorage "safwan-drafts-v1" = { v: 1, scopes: { [ownerScope]: { [conversation]: { t: text, at: ms } } } }
 *
 * - Unknown owner (scope null: not signed in, the gate off, status not read yet): memory only — never an unscoped fallback. Text typed
 *   before the scope was read joins the signed-in owner's drafts once it is known, AFTER a stored one (never replacing it).
 * - A wipe (sign-out, «مسح البيانات») in ANY tab: the wiping tab writes a marker (safwan-drafts-wiped = when) and removes the key.
 *   Every other tab forgets its drafts and writes nothing until the owner is CONFIRMED again by the server after that moment (the
 *   login gate's status check, asked for at once): same owner still signed in → saving resumes; signed out → nothing more.
 * - Limits: 8000 characters a draft (the composer's maxLength), 50 drafts an owner (the oldest goes), 30 days, a 200 KB guard.
 * - Writes: at most one localStorage write per 400 ms (the first change schedules it, later ones join it); flushed at once on
 *   pagehide / hidden / a conversation switch, and when a draft is cleared (a sent text must not come back after a reload).
 * - A full storage: the draft stays in memory, and the owner is told once («تعذّر حفظ المسودة على هذا الجهاز»).
 * - Another tab: its change is taken over here unless this tab is typing in that conversation right now.
 *
 * Everything that touches the outside (storage, clock, owner scope, timers) is injected, so the rules are tested as they are.
 */
import { getOwnerScope, onOwnerConfirmed, requestOwnerCheck } from "./owner-scope";

export const DRAFTS_KEY = "safwan-drafts-v1";
/** When drafts were last wiped on this device (ms, a string): a tab not confirmed by the server since then writes nothing. */
export const DRAFTS_WIPED_KEY = "safwan-drafts-wiped";
export const DRAFT_LIMITS = { chars: 8000, perOwner: 50, maxAgeMs: 30 * 24 * 3600_000, bytes: 200_000, writeMs: 400 } as const;
export const DRAFT_SAVE_FAILED = "تعذّر حفظ المسودة على هذا الجهاز";

type Entry = { t: string; at: number };
export type DraftDoc = { v: 1; scopes: Record<string, Record<string, Entry>> };
type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

const isEntry = (x: unknown): x is Entry => !!x && typeof (x as Entry).t === "string" && typeof (x as Entry).at === "number";
const SCOPE = /^[0-9a-f]{16}$/;

/** A stored document, cleaned: bad shapes dropped, expired and empty drafts removed, each text capped. */
export function parseDrafts(raw: string | null, now: number): DraftDoc {
  const doc: DraftDoc = { v: 1, scopes: {} };
  if (!raw) return doc;
  let j: unknown;
  try { j = JSON.parse(raw); } catch { return doc; }
  const scopes = (j as { v?: unknown; scopes?: unknown })?.scopes;
  if ((j as { v?: unknown })?.v !== 1 || !scopes || typeof scopes !== "object") return doc;
  for (const [scope, convs] of Object.entries(scopes as Record<string, unknown>)) {
    if (!SCOPE.test(scope) || !convs || typeof convs !== "object") continue;
    const out: Record<string, Entry> = {};
    for (const [k, e] of Object.entries(convs as Record<string, unknown>)) {
      if (!isEntry(e) || !e.t || now - e.at > DRAFT_LIMITS.maxAgeMs || k.length > 64) continue;
      out[k] = { t: e.t.slice(0, DRAFT_LIMITS.chars), at: e.at };
    }
    if (Object.keys(out).length) doc.scopes[scope] = out;
  }
  return doc;
}

/** The document with one draft set (empty text = removed); an owner keeps at most 50 (the oldest goes). Pure. */
export function putDraft(doc: DraftDoc, scope: string, conv: string, text: string, now: number): DraftDoc {
  const mine = { ...(doc.scopes[scope] ?? {}) };
  if (text) mine[conv] = { t: text.slice(0, DRAFT_LIMITS.chars), at: now }; else delete mine[conv];
  const keys = Object.keys(mine).sort((a, b) => mine[b].at - mine[a].at);
  for (const k of keys.slice(DRAFT_LIMITS.perOwner)) delete mine[k];
  const scopes = { ...doc.scopes };
  if (Object.keys(mine).length) scopes[scope] = mine; else delete scopes[scope];
  return { v: 1, scopes };
}

/** JSON within the size guard: the oldest drafts (any owner) go first until it fits. */
export function serializeDrafts(doc: DraftDoc): string {
  let d = doc;
  let s = JSON.stringify(d);
  while (s.length * 2 > DRAFT_LIMITS.bytes) {
    const all = Object.entries(d.scopes).flatMap(([sc, m]) => Object.entries(m).map(([k, e]) => ({ sc, k, at: e.at })));
    if (!all.length) break;
    const old = all.reduce((a, b) => (b.at < a.at ? b : a));
    d = putDraft(d, old.sc, old.k, "", 0);
    s = JSON.stringify(d);
  }
  return s;
}

export type DraftsDeps = {
  storage: () => StorageLike | null;
  now: () => number;
  scope: () => string | null;
  setTimer?: (f: () => void, ms: number) => unknown;
  clearTimer?: (t: unknown) => void;
  /** Told once when the device refuses to keep a draft. */
  onFail?: (message: string) => void;
  /** Asks the server now whether an owner is still signed in (the login gate's check); its answer calls `ownerConfirmed`. */
  recheck?: () => void;
};
/** What another tab changed (a StorageEvent, reduced): `key` null = the whole storage was cleared. */
export type OtherTabChange = { key: string | null; newValue: string | null };

export function createDrafts(deps: DraftsDeps) {
  const setTimer = deps.setTimer ?? ((f, ms) => setTimeout(f, ms));
  const clearTimer = deps.clearTimer ?? ((t) => clearTimeout(t as ReturnType<typeof setTimeout>));
  const MEM = "\u0000memory"; // the unknown owner's drafts: this page only
  /** scope → conversation → text (what the composers show). */
  const mem = new Map<string, Map<string, string>>();
  /** Conversations whose current text came back from the device (the «مسودة محفوظة» tag), per scope. */
  const restored = new Map<string, Set<string>>();
  const dirty = new Map<string, Set<string>>();
  const listeners = new Set<() => void>();
  let version = 0;
  let timer: unknown = null;
  let failed = false;
  let typingIn: string | null = null;
  /** A wipe was seen (here or in another tab): nothing is written until the server confirms the owner again (review M-1, I-A, I-B). */
  let wipeSeen = false;
  /** When the server last confirmed a signed-in owner for this page (ms; 0 = not yet). */
  let confirmedAt = 0;
  /** The text this page last wrote: a write of ours that raced another tab's wipe is recognised and undone. */
  let lastWritten: string | null = null;
  /** The key was there when this page last read or wrote it (so its absence now means someone removed it). */
  let seen = false;
  let pruned = false;
  const wipedAt = (): number => { try { return Number(deps.storage()?.getItem(DRAFTS_WIPED_KEY) ?? 0) || 0; } catch { return 0; } };
  /** True while a wipe happened that the server has not confirmed the owner after. */
  const blocked = () => wipeSeen || wipedAt() > confirmedAt;
  /** The wipe marker this page has already acted on (Codex P2: a wipe whose storage event this page missed — it was elsewhere in
   *  the app, frozen, in the back-forward cache — is caught by comparing the marker, before any cached draft is shown or kept). */
  let knownWipe = wipedAt();
  const notify = () => { version++; listeners.forEach((l) => l()); };
  let lastScope: string | null = null;
  /** The current scope. Text typed in the first moment of the page, before the owner's scope was read (null), joins THAT owner's
   *  drafts once known (never overwriting one): the page belongs to one signed-in owner. A sign-out (back to null) starts empty. */
  const key = () => {
    const sc = deps.scope();
    if (sc && lastScope === null && mem.get(MEM)?.size) {
      const early = mem.get(MEM)!; mem.delete(MEM);
      const m = scoped(sc);
      // review m-3 (A8): ?draft= / early typing is ADDED after a stored draft, never dropped and never replacing it
      for (const [k, t] of early) {
        const cur = m.get(k) ?? "";
        if (cur.trim() === t.trim() || cur.includes(t.trim())) continue;
        m.set(k, cur.trim() ? `${cur.replace(/\s+$/, "")}\n${t.trim()}` : t); schedule(sc, k);
      }
    }
    if (!sc && lastScope) mem.delete(MEM);
    lastScope = sc;
    return sc ?? MEM;
  };
  const read = (): DraftDoc => {
    try {
      const raw = deps.storage()?.getItem(DRAFTS_KEY) ?? null;
      if (raw !== null) seen = true;
      const doc = parseDrafts(raw, deps.now());
      // review M-6: expired (or malformed) drafts leave the device the first time they are read, not only when something is written
      if (!pruned && raw !== null) {
        pruned = true;
        const clean = serializeDrafts(doc);
        if (clean !== raw) { try { deps.storage()?.setItem(DRAFTS_KEY, clean); } catch { /* read-only: harmless */ } }
      }
      return doc;
    } catch { return { v: 1, scopes: {} }; }
  };
  /** The legacy conversation had the key "main" while the mode was not known (review I-1): it is "legacy" in both modes now. */
  const LEGACY = "legacy";

  /** The scope's drafts, loaded from the device the first time this scope is used. */
  const scoped = (scope: string): Map<string, string> => {
    let m = mem.get(scope);
    if (m) return m;
    m = new Map();
    if (scope !== MEM) {
      const stored = read().scopes[scope] ?? {};
      const r = new Set<string>();
      for (const [k, e] of Object.entries(stored)) { m.set(k, e.t); r.add(k); }
      if (m.has("main")) { if (!m.get(LEGACY)) { m.set(LEGACY, m.get("main")!); r.add(LEGACY); schedule(scope, LEGACY); } m.delete("main"); schedule(scope, "main"); }
      restored.set(scope, r);
    }
    mem.set(scope, m);
    return m;
  };

  /** A wipe happened elsewhere: forget everything, write nothing, ask the server who is signed in. */
  const onWiped = () => {
    // one wipe elsewhere arrives as two events (the marker, then the key removed): the owner is asked again once (verifier m-a)
    const repeat = wipeSeen && wipedAt() <= knownWipe;
    knownWipe = Math.max(knownWipe, wipedAt());
    if (timer !== null) { clearTimer(timer); timer = null; }
    dirty.clear(); mem.clear(); restored.clear(); wipeSeen = true;
    // our own write that landed after the other tab removed the key (a pending 400 ms write) is undone (review I-B)
    try { const st = deps.storage(); if (st && lastWritten !== null && st.getItem(DRAFTS_KEY) === lastWritten) st.removeItem(DRAFTS_KEY); } catch { /* none */ }
    lastWritten = null; seen = false;
    notify();
    if (!repeat) deps.recheck?.();
  };
  const write = () => {
    if (timer !== null) { clearTimer(timer); timer = null; }
    if (!dirty.size) return;
    if (blocked()) return; // kept in memory (dirty) until the owner is confirmed again
    const st = deps.storage();
    // the key we wrote or read is gone, and not by us: another tab wiped (its storage event may not have arrived yet) — never
    // re-create it (review I-B)
    try { if (st && seen && st.getItem(DRAFTS_KEY) === null) { onWiped(); return; } } catch { /* unreadable */ }
    let doc = read();
    for (const [scope, convs] of dirty) for (const k of convs) doc = putDraft(doc, scope, k, mem.get(scope)?.get(k) ?? "", deps.now());
    dirty.clear();
    if (!st) return;
    try {
      // an empty document is written, never removed: a REMOVED key means a wipe (sign-out, «مسح البيانات») to the other tabs
      const out = serializeDrafts(doc);
      st.setItem(DRAFTS_KEY, out);
      lastWritten = out; seen = true;
    } catch {
      if (!failed) { failed = true; deps.onFail?.(DRAFT_SAVE_FAILED); } // memory only from here; said once
    }
  };
  const schedule = (scope: string, conv: string, now = false) => {
    if (scope === MEM) return; // an unknown owner: never written to the device
    let s = dirty.get(scope); if (!s) { s = new Set(); dirty.set(scope, s); }
    s.add(conv);
    if (now) { write(); return; }
    if (timer === null) timer = setTimer(write, DRAFT_LIMITS.writeMs); // later changes join the pending write
  };

  /** A newer wipe marker than this page acted on: the wipe happened while this page did not hear of it. True when it wiped. */
  const reconcile = (): boolean => {
    if (wipedAt() <= knownWipe) return false;
    onWiped();
    return true;
  };
  const api = {
    get: (conv: string): string => scoped(key()).get(conv) ?? "",
    /** Catches a missed wipe (the screen mounts, the page is shown again): see knownWipe. */
    reconcile,
    /** True while the conversation shows a draft that came back from the device (until the owner edits it). */
    wasRestored: (conv: string): boolean => { const k = key(); scoped(k); return !!restored.get(k)?.has(conv) && !!api.get(conv); },
    set(conv: string, text: string) {
      reconcile();
      const scope = key(), m = scoped(scope);
      const t = text.slice(0, DRAFT_LIMITS.chars);
      if ((m.get(conv) ?? "") === t) return;
      if (t) m.set(conv, t); else m.delete(conv);
      restored.get(scope)?.delete(conv);
      schedule(scope, conv);
      notify();
    },
    /** Adds text after what is there (a new line between), never replacing it: ?draft=, «استخدم النص», «انسخ النص إلى المسودة». */
    append(conv: string, text: string) {
      const add = text.trim(); if (!add) return;
      const cur = api.get(conv);
      api.set(conv, cur.trim() ? `${cur.replace(/\s+$/, "")}\n${add}` : add);
    },
    /** The text became a send record (accepted / unknown / interrupted) or a quick command ran: it leaves the composer, at once.
     *  `sent` is the raw draft that was sent: text typed after it meanwhile stays. */
    consume(conv: string, sent: string) {
      reconcile();
      const cur = api.get(conv);
      const rest = sent && cur.startsWith(sent) ? cur.slice(sent.length).replace(/^\s+/, "") : cur === sent ? "" : cur;
      const scope = key(), m = scoped(scope);
      if (rest) m.set(conv, rest); else m.delete(conv);
      restored.get(scope)?.delete(conv);
      schedule(scope, conv, true);
      notify();
    },
    clear(conv: string) { api.consume(conv, api.get(conv)); },
    /** Writes what is pending now (pagehide, hidden, a conversation switch, leaving the screen). */
    flush: () => write(),
    /** Sign-out / «مسح البيانات»: every owner's drafts, on the device and in memory. Returns false when the device refused. */
    wipe(): boolean {
      if (timer !== null) { clearTimer(timer); timer = null; }
      dirty.clear(); mem.clear(); restored.clear(); failed = false; lastWritten = null; seen = false;
      wipeSeen = true; // this page too writes nothing until the owner is confirmed again (a sign-out leaves; «مسح البيانات» stays)
      notify();
      try {
        const st = deps.storage();
        st?.setItem(DRAFTS_WIPED_KEY, String(deps.now())); // first: a write racing in another tab sees it
        knownWipe = Math.max(knownWipe, wipedAt());
        st?.removeItem(DRAFTS_KEY);
        return true;
      } catch { return false; } finally { deps.recheck?.(); }
    },
    /** The server says an owner is signed in (the login gate's status check, also asked for after a wipe). Writing resumes for
     *  that owner — even the SAME owner after «مسح البيانات» or a quick sign-out/sign-in elsewhere (review I-A). */
    ownerConfirmed() {
      // a wipe this page never heard of: its cached drafts go before writing resumes (Codex P2), with no second owner check
      if (wipedAt() > knownWipe) {
        knownWipe = wipedAt();
        if (timer !== null) { clearTimer(timer); timer = null; }
        dirty.clear(); mem.clear(); restored.clear(); lastWritten = null; seen = false;
        notify();
      }
      confirmedAt = Math.max(deps.now(), wipedAt() + 1);
      wipeSeen = false;
      const sc = deps.scope();
      for (const k of [...dirty.keys()]) if (k !== sc) dirty.delete(k); // only the confirmed owner's text is ever written
      if (dirty.size && timer === null) timer = setTimer(write, DRAFT_LIMITS.writeMs);
    },
    /** The conversation whose draft has the focus in this tab (another tab's change never overwrites it). */
    typing(conv: string | null) { typingIn = conv; },
    /** Another tab changed the drafts: take over its text for every conversation not being typed in here. A wipe there (the key
     *  removed, the storage cleared, the wipe marker) is decided from the EVENT, not from what the storage holds when it is handled:
     *  a pending write of this tab may already have re-created the key (review I-B). */
    fromOtherTab(change?: OtherTabChange) {
      const wiped = change ? change.key === null || change.key === DRAFTS_WIPED_KEY || (change.key === DRAFTS_KEY && change.newValue === null)
        : (() => { try { return deps.storage()?.getItem(DRAFTS_KEY) === null && seen; } catch { return false; } })();
      if (wiped) { onWiped(); return; }
      if (change && change.key !== DRAFTS_KEY) return;
      const scope = deps.scope(); if (!scope) return;
      const m = mem.get(scope); if (!m) return;
      const stored = read().scopes[scope] ?? {};
      let changed = false;
      for (const k of new Set([...m.keys(), ...Object.keys(stored)])) {
        if (k === typingIn || dirty.get(scope)?.has(k)) continue;
        const t = stored[k]?.t ?? "";
        if ((m.get(k) ?? "") !== t) { if (t) m.set(k, t); else m.delete(k); changed = true; }
      }
      if (changed) notify();
    },
    subscribe(l: () => void) { listeners.add(l); return () => { listeners.delete(l); }; },
    version: () => version,
  };
  return api;
}
export type Drafts = ReturnType<typeof createDrafts>;

let shared: Drafts | null = null;
const failListeners = new Set<(m: string) => void>();
/** The screen shows the «could not keep the draft» note (once). */
export const onDraftFail = (f: (m: string) => void) => { failListeners.add(f); return () => { failListeners.delete(f); }; };
/** The page's drafts (browser only): localStorage, the real clock, the signed-in owner's scope. */
export function drafts(): Drafts {
  if (shared) return shared;
  shared = createDrafts({
    storage: () => { try { return typeof window !== "undefined" ? window.localStorage : null; } catch { return null; } },
    now: () => Date.now(),
    scope: getOwnerScope,
    onFail: (m) => failListeners.forEach((f) => f(m)),
    recheck: requestOwnerCheck,
  });
  onOwnerConfirmed(() => shared?.ownerConfirmed());
  // Codex P2: the store may start after the login gate already confirmed the owner (another route first); with a wipe marker on the
  // device it would write nothing until the gate's next periodic check. Ask the gate now; its answer confirms this store.
  try { if (typeof window !== "undefined" && Number(window.localStorage.getItem(DRAFTS_WIPED_KEY) ?? 0) > 0) requestOwnerCheck(); } catch { /* no storage */ }
  // Codex P2: another tab's wipe is heard for the page's whole life, not only while the conversation screen is mounted (the
  // cached drafts outlive the screen); a page shown again (back-forward cache, a frozen tab) checks the marker it may have missed
  if (typeof window !== "undefined") {
    const d = shared;
    window.addEventListener("storage", (e: StorageEvent) => {
      if (e.key === DRAFTS_KEY || e.key === DRAFTS_WIPED_KEY || e.key === null) d.fromOtherTab({ key: e.key, newValue: e.newValue });
    });
    window.addEventListener("pageshow", () => { d.reconcile(); });
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") d.reconcile(); });
  }
  return shared;
}
/** Sign-out: wipes the drafts (the module may not have been used on this page: the key is removed either way). */
export function wipeDrafts(): boolean {
  if (shared) return shared.wipe();
  try {
    if (typeof window !== "undefined") { window.localStorage.setItem(DRAFTS_WIPED_KEY, String(Date.now())); window.localStorage.removeItem(DRAFTS_KEY); }
    return true;
  } catch { return false; }
}
