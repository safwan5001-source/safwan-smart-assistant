"use client";
/**
 * B6-2: the live sync hook — runs lib/basht-sync's long poll while the page is VISIBLE and ONLINE and `enabled` (the `sync_v1`
 * capability, an open owner session, independent conversations on). Hidden or offline: the request in flight is aborted and nothing
 * runs; back: the screen is re-read and the poll continues from where it was. No timer exists besides a backoff pause.
 *
 * The caller decides what an event means (chat-screen): refresh the conversation list on any conversation event, re-read the OPEN
 * conversation's newest page when it is the one that changed, a full re-read on a new engine epoch.
 */
import { useEffect, useRef } from "react";
import { createEventsClient, createSyncController, type EventsClient, type SyncHandlers } from "@/lib/basht-sync";

const defaultClient = createEventsClient();

export function useBashtSync(enabled: boolean, handlers: SyncHandlers, client: EventsClient = defaultClient) {
  const latest = useRef(handlers);
  latest.current = handlers; // the controller always calls the newest closures, without being rebuilt
  useEffect(() => {
    if (!enabled) return;
    // one controller per enabled period (a new owner session / capability read starts with a baseline again)
    const c = createSyncController({ client }, {
      onEvents: (e) => latest.current.onEvents(e),
      onResync: (r) => latest.current.onResync(r),
      onStop: (r) => latest.current.onStop?.(r),
    });
    const update = () => c.setActive(document.visibilityState === "visible" && navigator.onLine !== false);
    const off = () => c.setActive(false);
    update();
    document.addEventListener("visibilitychange", update);
    window.addEventListener("online", update);
    window.addEventListener("offline", off);
    window.addEventListener("pageshow", update);
    window.addEventListener("pagehide", off);
    return () => {
      document.removeEventListener("visibilitychange", update);
      window.removeEventListener("online", update);
      window.removeEventListener("offline", off);
      window.removeEventListener("pageshow", update);
      window.removeEventListener("pagehide", off);
      c.dispose();
    };
  }, [enabled, client]);
}
