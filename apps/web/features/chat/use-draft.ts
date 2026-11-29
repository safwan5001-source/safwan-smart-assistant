"use client";
/**
 * B5 (P2-B5-3) the composer's draft for one conversation (lib/drafts: per owner and per conversation, on this device). The text lives
 * OUTSIDE the screen's state: a keystroke re-renders the composer only, never the conversation (plan §7: ≤ 15 components a keystroke).
 */
import { useCallback, useEffect, useSyncExternalStore } from "react";
import { drafts, DRAFTS_KEY, DRAFTS_WIPED_KEY, onDraftFail } from "@/lib/drafts";
import { subscribeOwnerScope } from "@/lib/owner-scope";

const subscribe = (l: () => void) => { const a = drafts().subscribe(l); const b = subscribeOwnerScope(l); return () => { a(); b(); }; };

export function useDraft(conv: string) {
  // (the composer is drawn only after hydration — chat-screen waits for useHydrated — so the server snapshot may read the store too)
  const text = useSyncExternalStore(subscribe, () => drafts().get(conv), () => drafts().get(conv));
  const restored = useSyncExternalStore(subscribe, () => drafts().wasRestored(conv), () => drafts().wasRestored(conv));
  const set = useCallback((t: string) => drafts().set(conv, t), [conv]);
  return { text, set, restored };
}

/** The page's side of the drafts: written at once when the page is hidden or left; another tab's change taken over; a refusal of
 *  the device told once (`onFail`). Mounted once by the conversation screen. */
export function useDraftLifecycle(onFail: (message: string) => void) {
  useEffect(() => {
    const d = drafts();
    const flush = () => d.flush();
    const hidden = () => { if (document.visibilityState === "hidden") d.flush(); };
    // decided from the EVENT (review I-B): what the storage holds by the time it is handled may already be this tab's own write
    const storage = (e: StorageEvent) => { if (e.key === DRAFTS_KEY || e.key === DRAFTS_WIPED_KEY || e.key === null) d.fromOtherTab({ key: e.key, newValue: e.newValue }); };
    const off = onDraftFail(onFail);
    window.addEventListener("pagehide", flush);
    document.addEventListener("visibilitychange", hidden);
    window.addEventListener("storage", storage);
    return () => { off(); d.flush(); window.removeEventListener("pagehide", flush); document.removeEventListener("visibilitychange", hidden); window.removeEventListener("storage", storage); };
  }, [onFail]);
}
