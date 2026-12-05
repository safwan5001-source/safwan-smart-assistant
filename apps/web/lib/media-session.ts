"use client";
/**
 * MediaSession for BASHT's voice (B8-2, iPhone/PWA): the lock screen / control centre shows «باشت» instead of an anonymous sound, and
 * its pause/stop button stops the reply. Feature-detected and best effort — a browser without MediaSession is simply unaffected.
 * Only while BASHT is audible: the metadata and handlers are set when playback starts and cleared when it ends.
 */
export type MediaSessionLike = {
  metadata: unknown;
  playbackState: string;
  setActionHandler: (action: string, handler: (() => void) | null) => void;
};
type Controls = { stop: () => void; canResume: () => boolean; resume: () => void };

const ACTIONS = ["play", "pause", "stop"] as const;

/** Binds `controls` to `session` while `phase` says BASHT is playing. Returns an `update(phase)` function. */
export function createMediaSessionBinder(
  get: () => MediaSessionLike | null,
  meta: (title: string, artist: string) => unknown,
  controls: Controls,
) {
  let bound = false;
  const bind = (s: MediaSessionLike) => {
    try { s.metadata = meta("باشت", "المساعد الشخصي"); } catch { /* optional */ }
    try { s.playbackState = "playing"; } catch { /* optional */ }
    for (const a of ACTIONS) {
      try {
        s.setActionHandler(a, a === "play" ? () => { if (controls.canResume()) controls.resume(); } : () => controls.stop());
      } catch { /* action not supported on this browser */ }
    }
    bound = true;
  };
  const unbind = (s: MediaSessionLike) => {
    try { s.playbackState = "none"; } catch { /* optional */ }
    for (const a of ACTIONS) { try { s.setActionHandler(a, null); } catch { /* optional */ } }
    try { s.metadata = null; } catch { /* optional */ }
    bound = false;
  };
  return {
    update(phase: string) {
      let s: MediaSessionLike | null = null;
      try { s = get(); } catch { s = null; }
      if (!s) return;
      if (phase === "playing") { if (bound) { try { s.playbackState = "playing"; } catch { /* optional */ } } else bind(s); }
      else if (phase === "error" && bound) { try { s.playbackState = "paused"; } catch { /* optional */ } } // blocked/interrupted: «play» can continue it
      else if (phase === "idle" && bound) unbind(s);
    },
  };
}

export const browserMediaSession = (): MediaSessionLike | null =>
  typeof navigator !== "undefined" && "mediaSession" in navigator ? (navigator as unknown as { mediaSession: MediaSessionLike }).mediaSession : null;
export const browserMediaMetadata = (title: string, artist: string): unknown =>
  typeof MediaMetadata !== "undefined" ? new MediaMetadata({ title, artist, album: "محادثة صوتية" }) : null;
