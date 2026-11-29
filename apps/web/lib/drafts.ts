/**
 * B5 (P2-B5-3) drafts per conversation, kept on this device (D-B5-5 + the owner's amendment): one draft per OWNER (lib/owner-scope)
 * and per conversation, in localStorage under one key, text only (photos are never stored), for 30 days at most, wiped on sign-out
 * (lib/sign-out), and NEVER sent by itself — restoring a draft only puts text back in the composer.
 *
 *   localStorage "safwan-drafts-v1" = { v: 1, scopes: { [ownerScope]: { [conversation]: { t: text, at: ms } } } }
 *
 * - Unknown owner (scope null: not signed in, the gate off, status not read yet): memory only — never an unscoped fallback. Text typed
 *   before the scope was read joins the signed-in owner's drafts once it is known (never overwriting one).
 * - Limits: 8000 characters a draft (the composer's maxLength), 50 drafts an owner (the oldest goes), 30 days, a 200 KB guard.
 * - Writes: at most one localStorage write per 400 ms (the first change schedules it, later ones join it); flushed at once on
 *   pagehide / hidden / a conversation switch, and when a draft is cleared (a sent text must not come back after a reload).
 * - A full storage: the draft stays in memory, and the owner is told once («تعذّر حفظ المسودة على هذا الجهاز»).
 * - Another tab: its change is taken over here unless this tab is typing in that conversation right now.
 *
 * Everything that touches the outside (storage, clock, owner scope, timers) is injected, so the rules are tested as they are.
 */
import { getOwnerScope } from "./owner-scope";

export const DRAFTS_KEY = "safwan-drafts-v1";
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
};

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
  const notify = () => { version++; listeners.forEach((l) => l()); };
  let lastScope: string | null = null;
  /** The current scope. Text typed in the first moment of the page, before the owner's scope was read (null), joins THAT owner's
   *  drafts once known (never overwriting one): the page belongs to one signed-in owner. A sign-out (back to null) starts empty. */
  const key = () => {
    const sc = deps.scope();
    if (sc && lastScope === null && mem.get(MEM)?.size) {
      const early = mem.get(MEM)!; mem.delete(MEM);
      const m = scoped(sc);
      for (const [k, t] of early) if (!m.get(k)) { m.set(k, t); schedule(sc, k); }
    }
    if (!sc && lastScope) mem.delete(MEM);
    lastScope = sc;
    return sc ?? MEM;
  };
  const read = (): DraftDoc => { try { return parseDrafts(deps.storage()?.getItem(DRAFTS_KEY) ?? null, deps.now()); } catch { return { v: 1, scopes: {} }; } };

  /** The scope's drafts, loaded from the device the first time this scope is used. */
  const scoped = (scope: string): Map<string, string> => {
    let m = mem.get(scope);
    if (m) return m;
    m = new Map();
    if (scope !== MEM) {
      const stored = read().scopes[scope] ?? {};
      const r = new Set<string>();
      for (const [k, e] of Object.entries(stored)) { m.set(k, e.t); r.add(k); }
      restored.set(scope, r);
    }
    mem.set(scope, m);
    return m;
  };

  const write = () => {
    if (timer !== null) { clearTimer(timer); timer = null; }
    if (!dirty.size) return;
    const st = deps.storage();
    let doc = read();
    for (const [scope, convs] of dirty) for (const k of convs) doc = putDraft(doc, scope, k, mem.get(scope)?.get(k) ?? "", deps.now());
    dirty.clear();
    if (!st) return;
    try {
      if (Object.keys(doc.scopes).length) st.setItem(DRAFTS_KEY, serializeDrafts(doc)); else st.removeItem(DRAFTS_KEY);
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

  const api = {
    get: (conv: string): string => scoped(key()).get(conv) ?? "",
    /** True while the conversation shows a draft that came back from the device (until the owner edits it). */
    wasRestored: (conv: string): boolean => { const k = key(); scoped(k); return !!restored.get(k)?.has(conv) && !!api.get(conv); },
    set(conv: string, text: string) {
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
      dirty.clear(); mem.clear(); restored.clear(); failed = false;
      notify();
      try { deps.storage()?.removeItem(DRAFTS_KEY); return true; } catch { return false; }
    },
    /** The conversation whose draft has the focus in this tab (another tab's change never overwrites it). */
    typing(conv: string | null) { typingIn = conv; },
    /** Another tab changed the drafts: take over its text for every conversation not being typed in here. */
    fromOtherTab() {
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
  });
  return shared;
}
/** Sign-out: wipes the drafts (the module may not have been used on this page: the key is removed either way). */
export function wipeDrafts(): boolean {
  if (shared) return shared.wipe();
  try { if (typeof window !== "undefined") window.localStorage.removeItem(DRAFTS_KEY); return true; } catch { return false; }
}
