"use client";
/**
 * B7: the coarse state of conversation `conv`'s documents (count, busy, blocked) for the screen that holds the composer — re-rendered on
 * phase changes only, never on progress. Light on purpose (types only): the queue itself comes from the files kit, loaded with files_v1.
 */
import { useEffect, useSyncExternalStore } from "react";
import type { QueueSummary, UploadQueue } from "@/lib/file-upload";

const EMPTY_SUMMARY: QueueSummary = { count: 0, bytes: 0, busy: false, blocked: false, ready: 0, version: 0 };
const NOOP = () => () => {};

export function useComposerFiles(conv: string, queueFor: ((conv: string) => UploadQueue) | null): { queue: UploadQueue | null; summary: QueueSummary } {
  const queue = queueFor ? queueFor(conv) : null;
  const summary = useSyncExternalStore(queue ? queue.subscribe : NOOP, () => (queue ? queue.summary() : EMPTY_SUMMARY), () => EMPTY_SUMMARY);
  // going offline pauses the upload under way; going to the background is remembered, so a connection the system cuts reads as a pause («أكمل الرفع»), not a failure; coming
  // back never restarts an upload by itself (the owner taps «أكمل الرفع»)
  useEffect(() => {
    if (!queue) return;
    const vis = () => { if (document.visibilityState === "hidden") queue.noteHidden(); };
    const offline = () => queue.pauseAll(); // offline: paused gently, «أكمل الرفع» once the owner is back
    document.addEventListener("visibilitychange", vis);
    window.addEventListener("pagehide", vis);
    window.addEventListener("offline", offline);
    return () => { document.removeEventListener("visibilitychange", vis); window.removeEventListener("pagehide", vis); window.removeEventListener("offline", offline); };
  }, [queue]);
  return { queue, summary };
}
