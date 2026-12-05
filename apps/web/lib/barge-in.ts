"use client";
/**
 * Barge-in (B8-2): the owner starts talking while BASHT is speaking → BASHT stops and the live loop listens again.
 *
 * Client-side only (no engine call, nothing recorded or uploaded): while BASHT speaks, the microphone level is watched with a
 * WebAudio AnalyserNode and a small state machine decides when it is the OWNER'S voice and not BASHT's own voice leaking back.
 *
 *  calibrating → armed → speech → triggered
 *   - calibrating: the first ~0.6 s of playback. The level seen here is the echo of BASHT's own voice (plus the room): it sets the
 *     bar. Nothing can trigger during it. It runs AGAIN at the start of every chunk of the reply (`recalibrate`): chunks are separate
 *     audio files and can be louder than the first one — a step like that would otherwise look like speech.
 *   - armed: waits for a level above the bar (`on`). The bar only ever rises while armed (slow average of what stays below it), so
 *     a slowly louder passage of BASHT's reply does not become a false trigger. (A SUDDEN jump inside one chunk is
 *     indistinguishable from the owner's voice; that is the known limit — see the notes.)
 *   - speech: hysteresis — it stays while the level is above `off` (= 60 % of `on`); a dip longer than `hangMs` falls back to armed.
 *   - triggered: speech lasted `sustainMs` (default 350 ms) — a click, a cough or a door does not interrupt BASHT.
 *
 * The microphone is opened with the browser's echo cancellation and noise suppression ON (AGC off: it amplifies the residual
 * echo). Fail-safe: no microphone, no running audio context, a thrown error — the monitor simply does not exist and the live loop
 * works exactly as without it (the Stop button remains). It is OFF by default and a settings toggle (see voice-prefs).
 *
 * Known limits (documented in docs/verification/b8/B8-2-NOTES.md): without a headset the speaker can still be louder than the bar;
 * iOS flips the audio session to play-and-record while the microphone is open, which makes playback quieter; the first ~0.3–0.5 s of
 * the owner's interruption is not part of the next recording.
 */

export type BargeState = "idle" | "calibrating" | "armed" | "speech" | "triggered";
export type BargeOpts = {
  /** echo/room calibration window after the monitor starts (ms) */
  calibrateMs: number;
  /** the lowest bar ever used (RMS 0..1) */
  minOn: number;
  /** the bar never exceeds this (a very loud echo must not make interruption impossible) */
  maxOn: number;
  /** bar = max(minOn, calibrated average × floorMul, calibrated peak × peakMul) */
  floorMul: number;
  peakMul: number;
  /** leave `speech` when the level is below on × offRatio */
  offRatio: number;
  /** speech this long (continuous, hysteresis applied) triggers */
  sustainMs: number;
  /** a dip below `off` shorter than this does not end the speech */
  hangMs: number;
};
export const BARGE_DEFAULTS: BargeOpts = { calibrateMs: 600, minOn: 0.05, maxOn: 0.35, floorMul: 3, peakMul: 1.5, offRatio: 0.6, sustainMs: 350, hangMs: 200 };

/** The pure state machine. Feed it `tick(level, nowMs)` at a steady rate (≈ every 50 ms); it never reads a clock or a device itself. */
export function createBargeInDetector(o: Partial<BargeOpts> = {}) {
  const c: BargeOpts = { ...BARGE_DEFAULTS, ...o };
  let state: BargeState = "idle";
  let t0 = 0, sum = 0, n = 0, peak = 0;
  let on = c.minOn, floor = 0, speechAt = 0, lastLoud = 0;
  const off = () => on * c.offRatio;
  const start = (now: number) => { state = "calibrating"; t0 = now; sum = 0; n = 0; peak = 0; on = c.minOn; floor = 0; speechAt = 0; lastLoud = 0; };
  return {
    /** (Re)starts from calibration. */
    start,
    /**
     * A new chunk of BASHT's voice began: calibrate again over its first moments. Only from `armed`: while calibrating it is already
     * doing that, and while the owner is speaking (or has triggered) their voice must not be absorbed into the bar.
     */
    recalibrate(now: number) { if (state === "armed") start(now); },
    stop() { state = "idle"; },
    tick(level: number, now: number): BargeState {
      if (state === "idle" || state === "triggered") return state;
      const v = Number.isFinite(level) ? Math.max(0, level) : 0;
      if (state === "calibrating") {
        sum += v; n++; if (v > peak) peak = v;
        if (now - t0 >= c.calibrateMs) {
          const avg = n ? sum / n : 0;
          on = Math.min(c.maxOn, Math.max(c.minOn, avg * c.floorMul, peak * c.peakMul));
          floor = avg;
          state = "armed";
        }
        return state;
      }
      if (state === "armed") {
        if (v >= on) { state = "speech"; speechAt = now; lastLoud = now; return state; }
        floor = floor * 0.95 + v * 0.05; // what stays below the bar is the echo/room: the bar follows it upwards only
        on = Math.min(c.maxOn, Math.max(on, floor * c.floorMul));
        return state;
      }
      // speech
      if (v >= off()) lastLoud = now;
      if (now - lastLoud > c.hangMs) { state = "armed"; return state; }
      if (now - speechAt >= c.sustainMs) state = "triggered";
      return state;
    },
    state: () => state,
    /** the current bar (for tests and the notes) */
    threshold: () => on,
  };
}
export type BargeDetector = ReturnType<typeof createBargeInDetector>;

// ── the monitor: a detector driven by the microphone ───────────────────────────────────────────────────────────────────
export type LevelSource = { read: () => number; close: () => void };
export type BargeEnv = {
  /** opens the microphone (echo cancellation + noise suppression) and a level reader; rejects/returns null when it cannot */
  open: () => Promise<LevelSource | null>;
  every: (f: () => void, ms: number) => () => void;
  now: () => number;
};
export const BARGE_TICK_MS = 50;
export type BargeMonitor = { stop: () => void; recalibrate: () => void };

/**
 * Starts watching. Resolves with a handle (`stop()` is idempotent and releases the microphone), or null when it could not start —
 * the caller carries on without barge-in. `onBarge` fires at most once, and never after `stop()`.
 */
export async function startBargeMonitor(env: BargeEnv, onBarge: () => void, opts: Partial<BargeOpts> = {}, live: () => boolean = () => true): Promise<BargeMonitor | null> {
  let src: LevelSource | null = null;
  try { src = await env.open(); } catch { src = null; }
  if (!src) return null;
  if (!live()) { try { src.close(); } catch { /* gone */ } return null; } // the session ended while the microphone was opening
  const det = createBargeInDetector(opts);
  let done = false, cancel: (() => void) | null = null;
  const stop = () => {
    if (done) return;
    done = true; det.stop();
    try { cancel?.(); } catch { /* best effort */ }
    try { src?.close(); } catch { /* best effort */ }
  };
  det.start(env.now());
  cancel = env.every(() => {
    if (done) return;
    if (!live()) return stop();
    let s: BargeState;
    try { s = det.tick(src!.read(), env.now()); } catch { return stop(); } // a failing probe turns the monitor off, never the session
    if (s === "triggered") { stop(); try { onBarge(); } catch { /* the caller's problem, not the monitor's */ } }
  }, BARGE_TICK_MS);
  if (done) cancel?.(); // stopped synchronously before `every` returned
  return { stop, recalibrate: () => { if (!done) det.recalibrate(env.now()); } };
}

/** The browser's environment: getUserMedia with echo cancellation/noise suppression, and an AnalyserNode on the page's audio context. */
export function browserBargeEnv(ctx: () => AudioContext | null): BargeEnv {
  return {
    now: () => Date.now(),
    every: (f, ms) => { const id = setInterval(f, ms); return () => clearInterval(id); },
    open: async () => {
      if (typeof navigator === "undefined" || !navigator.mediaDevices?.getUserMedia) return null;
      const c = ctx();
      if (!c || c.state !== "running") return null; // iOS cannot restart a suspended context outside a tap: no monitor rather than a silent one
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: false } });
      try {
        const source = c.createMediaStreamSource(stream);
        const analyser = c.createAnalyser(); analyser.fftSize = 1024; source.connect(analyser);
        const buf = new Float32Array(analyser.fftSize);
        const closeAll = () => {
          try { source.disconnect(); } catch { /* gone */ }
          try { analyser.disconnect(); } catch { /* gone */ }
          for (const t of stream.getTracks()) { try { t.stop(); } catch { /* gone */ } }
        };
        return {
          read: () => { analyser.getFloatTimeDomainData(buf); let sum = 0; for (const x of buf) sum += x * x; return Math.sqrt(sum / buf.length); },
          close: closeAll,
        };
      } catch (e) { for (const t of stream.getTracks()) { try { t.stop(); } catch { /* gone */ } } throw e; }
    },
  };
}
