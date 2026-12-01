/**
 * Where the chat log scrolls after a render (B1). A focus request (a search hit, the first row of an earlier page) scrolls
 * to its message ONCE, as soon as that message is on screen; later renders (a streaming reply, a poll) never pull the
 * owner back to it. Without a focus, the log follows the newest message while the owner is at the bottom, and clearing a
 * focus («العودة إلى الأحدث», a send, a refresh) returns to the end.
 */
export type FocusScroll = { last: string | null; pending: string | null };

export const newFocusScroll = (): FocusScroll => ({ last: null, pending: null });

export function nextScroll(
  s: FocusScroll,
  focusId: string | null,
  onScreen: (id: string) => boolean,
  following: boolean,
): { to: "focus"; id: string } | { to: "bottom" } | null {
  const unfocused = s.last !== null && focusId === null;
  if (focusId !== s.last) s.pending = focusId; // a new focus request (or none)
  s.last = focusId;
  if (s.pending !== null) {
    const id = s.pending;
    s.pending = null; // honoured once, or dropped: a focus with no row on screen must never hold the log (rows and focus land together)
    if (onScreen(id)) return { to: "focus", id };
  }
  return following || unfocused ? { to: "bottom" } : null;
}

/** The focus key the screen feeds to nextScroll: the request number makes picking the same message again a NEW request. */
export const focusKey = (id: string | null, req: number) => (id ? `${req}:${id}` : null);
/** The message id inside a focus key. */
export const focusTarget = (key: string) => key.slice(key.indexOf(":") + 1);

// ── B5 (P2-B5-6) the reading position ────────────────────────────────────────────────────────────────────────────────────────────
/** Within this distance of the end the reader is «at the bottom» and the log follows new content (the value B1 used). */
export const STICK_PX = 80;
export const isAtBottom = (scrollHeight: number, scrollTop: number, clientHeight: number) => scrollHeight - scrollTop - clientHeight < STICK_PX;

/** The reading anchor: the first message (an element with an id) whose bottom is below the top of the log, and its offset from it. */
export type Anchor = { id: string; offset: number };
export function pickAnchor(rows: { id: string; top: number; bottom: number }[], logTop: number): Anchor | null {
  const r = rows.find((x) => x.id && x.bottom > logTop + 1);
  return r ? { id: r.id, offset: r.top - logTop } : null;
}
/** How much to scroll so the anchor is back where it was (rows were added above it, a picture loaded above it…). 0 = nothing. */
export function anchorCorrection(anchor: Anchor | null, nowTop: number | null, logTop: number): number {
  if (!anchor || nowTop === null) return 0;
  const d = nowTop - logTop - anchor.offset;
  return Math.abs(d) < 0.5 ? 0 : d;
}

/** Where each conversation was read (memory only, this page): at the bottom, or an anchor. */
export type Position = { atBottom: boolean; anchor: Anchor | null };
export function createPositions() {
  const m = new Map<string, Position>();
  return { get: (k: string) => m.get(k) ?? null, set: (k: string, p: Position) => { m.set(k, p); }, size: () => m.size };
}
export const positions = createPositions();

/** «أحدث الرسائل»: shown when the reader is more than a screen from the end, or new rows arrived while away from it. */
export const jumpVisible = (gap: number, clientHeight: number, newRows: number) => gap > clientHeight || (newRows > 0 && gap > STICK_PX);
/** New rows since the reader left the bottom (a count, never negative; reset at the bottom). `prepended`: rows that landed ABOVE
 *  (an older page) — they are not new (review I-4). */
export const countNew = (prev: number, rowsBefore: number, rowsNow: number, atBottom: boolean, prepended = 0) =>
  (atBottom ? 0 : prev + Math.max(0, rowsNow - rowsBefore - prepended));
/** How many rows landed before the one that was first (its index now; 0 when it is still first or gone). */
export const prependedCount = (ids: string[], previousFirst: string | null) => (previousFirst ? Math.max(0, ids.indexOf(previousFirst)) : 0);
/** The jump: instant over a long distance (a smooth scroll over a long log lags on a phone) or with reduced motion. */
export const jumpBehavior = (gap: number, clientHeight: number, reducedMotion: boolean): "instant" | "smooth" => (reducedMotion || gap > 2 * clientHeight ? "instant" : "smooth");
