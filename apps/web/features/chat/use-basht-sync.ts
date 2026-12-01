"use client";
/**
 * B6-2: the live sync hook — runs lib/basht-sync's long poll while the page is VISIBLE and ONLINE and `enabled` (the `sync_v1` capability,
 * an open owner session, independent conversations on). Hidden or offline: the request in flight is aborted and nothing runs; back: the
 * screen is re-read and the poll continues from where it was. No timer exists besides a backoff pause.
 *
 * ONE polling tab per device (the server allows one long poll per session): tabs elect a leader with the Web Locks API — the visible tab
 * that holds the lock `basht-sync` polls; the others do not poll at all, refresh when they become visible, and are nudged by the leader
 * through a BroadcastChannel (one message type, «events-arrived») when events came in. A leader that goes hidden releases the lock, so a
 * visible tab takes over (and re-reads). Where Web Locks are not available the hook behaves as before (every visible tab polls; the server's
 * 429 «busy» is handled quietly by the controller).
 *
 * When the capability goes away and comes back (an outage of the engine) the next start re-baselines and re-reads the screen.
 *
 * The caller decides what an event means (chat-screen): refresh the conversation list on any conversation event, re-read the OPEN
 * conversation's newest page when it is the one that changed, a full re-read on a new engine epoch.
 */
import { useEffect, useRef } from "react";
import type { SyncHandlers } from "@/lib/basht-sync";
import type { SyncEnv } from "./sync-runner";

export type { ChannelLike, LocksLike, SyncEnv } from "./sync-runner";

export function useBashtSync(enabled: boolean, handlers: SyncHandlers, env: SyncEnv = {}) {
  const latest = useRef(handlers);
  latest.current = handlers; // the controller always calls the newest closures, without being rebuilt
  const everOn = useRef(false);
  useEffect(() => {
    if (!enabled) return;
    let dead = false, stop: (() => void) | null = null;
    const resync = everOn.current;
    everOn.current = true;
    // the runner is a separate chunk: with sync_v1 absent (`enabled` never true) it is never fetched
    void import("./sync-runner").then((m) => { if (!dead) stop = m.startSync(latest, resync, env); });
    return () => { dead = true; stop?.(); };
  }, [enabled, env.client, env.locks, env.channel]); // eslint-disable-line react-hooks/exhaustive-deps -- env is fixed per mount
}
