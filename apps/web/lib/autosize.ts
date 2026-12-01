/**
 * B5 (P2-B5-2) the draft grows with its text, up to the smaller of 6 lines and 35% of the visible screen; beyond that it scrolls
 * inside. CSS `field-sizing: content` does it where supported; elsewhere (older iOS Safari) this measures `scrollHeight` once per
 * input, in one animation frame. Pure parts are tested; `autosize` touches the element only.
 */
export const MAX_LINES = 6;
export const MAX_SCREEN_SHARE = 0.35;

/** The largest height the draft may take: 6 lines (plus its vertical padding) or 35% of the visible viewport, whichever is smaller. */
export function maxDraftHeight(lineHeight: number, paddingBlock: number, viewportHeight: number): number {
  return Math.round(Math.min(MAX_LINES * lineHeight + paddingBlock, viewportHeight * MAX_SCREEN_SHARE));
}

/** The height to set for `scrollHeight` of content (at least `min`), and whether the draft must scroll inside. */
export function draftHeight(scrollHeight: number, min: number, max: number): { height: number; scroll: boolean } {
  const h = Math.max(min, scrollHeight);
  return h > max ? { height: max, scroll: true } : { height: h, scroll: false };
}

export const supportsFieldSizing = (): boolean => typeof CSS !== "undefined" && typeof CSS.supports === "function" && CSS.supports("field-sizing", "content");

/** Resizes a textarea to its content within the limits (no-op where CSS field-sizing does it). */
export function autosize(el: HTMLTextAreaElement, viewportHeight: number): void {
  const cs = getComputedStyle(el);
  const line = parseFloat(cs.lineHeight) || 24;
  const pad = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
  const max = maxDraftHeight(line, pad, viewportHeight);
  el.style.maxHeight = `${max}px`;
  if (supportsFieldSizing()) return;
  el.style.height = "auto";
  const { height, scroll } = draftHeight(el.scrollHeight, parseFloat(cs.minHeight) || 44, max);
  el.style.height = `${height}px`;
  el.style.overflowY = scroll ? "auto" : "hidden";
}
