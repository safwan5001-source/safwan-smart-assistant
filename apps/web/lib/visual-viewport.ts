"use client";
/**
 * B5 (P2-B5-1) the iPhone keyboard. iOS Safari does not shrink `100dvh` when the keyboard opens; it shrinks (and scrolls) the VISUAL
 * viewport. The conversation root follows the visual viewport instead: `--vvh` (its height) and `--vv-top` (its offsetTop) are set on
 * the root, and `data-kb="open"` while the keyboard takes more than KB_MIN_PX of the screen. Without `window.visualViewport` nothing is
 * set and the CSS falls back to `100dvh` / `0`, and `data-kb="open"` follows the composer's focus. One update per animation frame.
 */
import { useEffect, type RefObject } from "react";

/** A difference smaller than this is browser chrome (the URL bar), not a keyboard. */
export const KB_MIN_PX = 140;

export type ViewportBox = { height: number; offsetTop: number };
export type ViewportVars = { vvh: string; top: string; kb: boolean };

/** What the root gets for a visual viewport, or null when there is none (the CSS fallback stays). Pure. */
export function viewportVars(vv: ViewportBox | null | undefined, innerHeight: number): ViewportVars | null {
  if (!vv || !(vv.height > 0)) return null;
  return { vvh: `${Math.round(vv.height)}px`, top: `${Math.max(0, Math.round(vv.offsetTop))}px`, kb: innerHeight - vv.height > KB_MIN_PX };
}

/** Writes the vars on `el` (or removes them). Returns whether the keyboard is open. */
export function applyViewportVars(el: HTMLElement, v: ViewportVars | null): boolean {
  if (!v) { el.style.removeProperty("--vvh"); el.style.removeProperty("--vv-top"); delete el.dataset.kb; return false; }
  el.style.setProperty("--vvh", v.vvh);
  el.style.setProperty("--vv-top", v.top);
  if (v.kb) el.dataset.kb = "open"; else delete el.dataset.kb;
  return v.kb;
}

/**
 * Keeps `ref`'s element sized to the visual viewport while mounted. `onChange` runs after each applied update (the message list uses it
 * to stay at the bottom when the owner was there). `enabled` false (a desktop layout) removes the vars.
 */
export function useVisualViewport(ref: RefObject<HTMLElement | null>, { enabled = true, onChange }: { enabled?: boolean; onChange?: (kb: boolean) => void } = {}) {
  useEffect(() => {
    const el = ref.current;
    const vv = typeof window !== "undefined" ? window.visualViewport : null;
    if (!el) return;
    if (!enabled) { applyViewportVars(el, null); delete el.dataset.vv; return; }
    if (!vv) {
      // no visual viewport: the keyboard is taken as open while the composer is focused (perf, verifier round 2 — this was a
      // `:has(.composer textarea:focus)` rule on the page and on <body>, re-checked on every change of the conversation's DOM)
      applyViewportVars(el, null); delete el.dataset.vv;
      const typing = () => { const t = document.activeElement; if (t instanceof HTMLTextAreaElement && t.closest(".composer") && el.contains(t)) el.dataset.kb = "open"; else delete el.dataset.kb; };
      el.addEventListener("focusin", typing); el.addEventListener("focusout", typing);
      return () => { el.removeEventListener("focusin", typing); el.removeEventListener("focusout", typing); delete el.dataset.kb; };
    }
    el.dataset.vv = "on"; // the layout follows the keyboard (data-kb), not the focus
    let frame = 0;
    const update = () => {
      frame = 0;
      const kb = applyViewportVars(el, viewportVars(vv, window.innerHeight));
      onChange?.(kb);
    };
    const schedule = () => { if (!frame) frame = requestAnimationFrame(update); };
    update();
    vv.addEventListener("resize", schedule);
    vv.addEventListener("scroll", schedule);
    return () => {
      if (frame) cancelAnimationFrame(frame);
      vv.removeEventListener("resize", schedule);
      vv.removeEventListener("scroll", schedule);
      applyViewportVars(el, null);
      delete el.dataset.vv;
    };
  }, [ref, enabled, onChange]);
}

/**
 * The bottom navigation's real height (it grows with the BASHT orb and the safe area) as `--nav-h` on `ref`'s element, so the
 * conversation ends exactly above it. Nothing without ResizeObserver (the CSS falls back to --bottom-nav-h + the safe area).
 */
export function useNavHeight(ref: RefObject<HTMLElement | null>, enabled = true) {
  useEffect(() => {
    const el = ref.current;
    const nav = typeof document !== "undefined" ? document.querySelector<HTMLElement>(".bottom-nav") : null;
    if (!el || !nav || !enabled || typeof ResizeObserver === "undefined") return;
    const set = () => { const h = nav.getBoundingClientRect().height; if (h > 0) el.style.setProperty("--nav-h", `${Math.ceil(h)}px`); };
    const ro = new ResizeObserver(set);
    ro.observe(nav); set();
    return () => { ro.disconnect(); el.style.removeProperty("--nav-h"); };
  }, [ref, enabled]);
}
