import { describe, expect, it, vi } from "vitest";
import { BARGE_DEFAULTS, BARGE_TICK_MS, createBargeInDetector, startBargeMonitor, type BargeEnv, type LevelSource } from "@/lib/barge-in";
import { createMediaSessionBinder, type MediaSessionLike } from "@/lib/media-session";
import { routeMediaResume, setVoiceResumeRoute } from "@/lib/basht-voice";

/** Drives a detector with a scripted level (one value per 50 ms tick) and returns the state after each tick. */
const run = (levels: number[], o = {}) => {
  const d = createBargeInDetector(o);
  d.start(0);
  return levels.map((l, i) => d.tick(l, (i + 1) * BARGE_TICK_MS));
};
const rep = (v: number, ms: number) => Array.from({ length: Math.round(ms / BARGE_TICK_MS) }, () => v);

describe("barge-in detector (state machine)", () => {
  it("calibrates first: nothing can trigger during the first 0.6 s, even a loud level", () => {
    const states = run(rep(0.3, 550));
    expect(new Set(states)).toEqual(new Set(["calibrating"]));
  });

  it("BASHT's own echo (steady level) never triggers; the bar sits above the calibrated echo", () => {
    const d = createBargeInDetector();
    d.start(0);
    let t = 0, last = "";
    for (let i = 0; i < 160; i++) { t += BARGE_TICK_MS; last = d.tick(0.04 + (i % 3) * 0.004, t); } // 8 s of echo around 0.04–0.05
    expect(last).toBe("armed");
    expect(d.threshold()).toBeGreaterThan(0.05);
    expect(d.threshold()).toBeLessThanOrEqual(BARGE_DEFAULTS.maxOn);
  });

  it("the bar only rises while armed: a SLOWLY rising echo (a ramp) of BASHT's reply does not become a false trigger", () => {
    const d = createBargeInDetector();
    d.start(0);
    let t = 0;
    const feed = (v: number, ms: number) => { let s = ""; for (let i = 0; i < ms / BARGE_TICK_MS; i++) { t += BARGE_TICK_MS; s = d.tick(v, t); } return s; };
    feed(0.02, 650); // calibrated quiet echo → bar = 3 × the average (0.06), above minOn
    const bar0 = d.threshold();
    expect(bar0).toBeCloseTo(0.06, 3);
    for (let v = 0.025; v <= 0.055; v += 0.005) feed(v, 400); // the echo grows slowly, still below the bar
    expect(d.threshold()).toBeGreaterThanOrEqual(bar0); // never lower
    expect(d.state()).toBe("armed");
  });

  it("a STEP change (a sudden jump above the bar) is the owner's speech to the detector — unless it lands on a chunk boundary, where the bar is re-measured", () => {
    const mk = () => {
      const d = createBargeInDetector(); d.start(0);
      let t = 0;
      const feed = (v: number, ms: number) => { let s = ""; for (let i = 0; i < ms / BARGE_TICK_MS; i++) { t += BARGE_TICK_MS; s = d.tick(v, t); } return s; };
      return { d, feed, now: () => t };
    };
    // inside one chunk: the echo jumps from 0.02 (bar 0.06) to 0.1 and stays — indistinguishable from speech; this is the documented limit
    const inChunk = mk();
    inChunk.feed(0.02, 650);
    expect(inChunk.feed(0.1, 500)).toBe("triggered");
    // the same jump, but it is the next chunk starting (a louder passage / file): recalibrate first, and it never triggers
    const boundary = mk();
    boundary.feed(0.02, 650);
    boundary.d.recalibrate(boundary.now());
    expect(boundary.d.state()).toBe("calibrating");
    expect(boundary.feed(0.1, 600)).toBe("armed"); // calibrated on the louder chunk: bar = 3 × 0.1
    expect(boundary.d.threshold()).toBeCloseTo(0.3, 3);
    expect(boundary.feed(0.1, 5000)).toBe("armed"); // and stays quiet for as long as that chunk plays
    expect(boundary.feed(0.6, 500)).toBe("triggered"); // the owner talking over it still counts
  });

  it("recalibrate does nothing while calibrating, while the owner is speaking, after a trigger or when stopped", () => {
    const d = createBargeInDetector();
    d.recalibrate(0); expect(d.state()).toBe("idle"); // not started
    d.start(0);
    let t = 0;
    const feed = (v: number, ms: number) => { let s = ""; for (let i = 0; i < ms / BARGE_TICK_MS; i++) { t += BARGE_TICK_MS; s = d.tick(v, t); } return s; };
    feed(0.02, 300);
    d.recalibrate(t); // still calibrating: the first window is not restarted
    expect(feed(0.02, 350)).toBe("armed"); // (calibrated 650 ms after the start, not 650 after the call)
    feed(0.3, 150);
    expect(d.state()).toBe("speech");
    d.recalibrate(t); expect(d.state()).toBe("speech"); // the owner's voice is not absorbed into the bar
    expect(feed(0.3, 300)).toBe("triggered");
    d.recalibrate(t); expect(d.state()).toBe("triggered");
  });

  it("the owner talking over BASHT triggers after the sustain time, not before", () => {
    const quiet = rep(0.02, 650);
    const talk = rep(0.2, 300); // 300 ms < 350 ms sustain
    expect(run([...quiet, ...talk]).at(-1)).toBe("speech");
    const talk2 = rep(0.2, 500);
    const states = run([...quiet, ...talk2]);
    expect(states.at(-1)).toBe("triggered");
    expect(states.indexOf("triggered")).toBeGreaterThan(quiet.length); // only once speech was sustained
  });

  it("a click or cough (short burst) is forgiven: back to armed, never triggered", () => {
    const states = run([...rep(0.02, 650), ...rep(0.4, 150), ...rep(0.02, 400), ...rep(0.4, 100), ...rep(0.02, 300)]);
    expect(states).not.toContain("triggered");
    expect(states.at(-1)).toBe("armed");
  });

  it("hysteresis: dips between the off and on levels (and short dips below off) do not end real speech", () => {
    const d = createBargeInDetector();
    d.start(0);
    let t = 0, s = "";
    const feed = (v: number, ms: number) => { for (let i = 0; i < ms / BARGE_TICK_MS; i++) { t += BARGE_TICK_MS; s = d.tick(v, t); } };
    feed(0.02, 650);
    feed(0.2, 100);
    expect(s).toBe("speech");
    feed(0.04, 100); // above off (= 0.6 × bar = 0.03) though below the bar
    expect(s).toBe("speech");
    feed(0.01, 150); // below off for less than the hang time
    feed(0.2, 100);
    expect(s).toBe("triggered"); // the whole utterance counted
  });

  it("a hanging bar ceiling: even a very loud echo leaves the bar at maxOn, so a clear interruption can still trigger", () => {
    const d = createBargeInDetector();
    d.start(0);
    let t = 0, s = "";
    for (let i = 0; i < 14; i++) { t += BARGE_TICK_MS; s = d.tick(0.6, t); } // loud echo in calibration
    expect(d.threshold()).toBeLessThanOrEqual(BARGE_DEFAULTS.maxOn);
    for (let i = 0; i < 4; i++) { t += BARGE_TICK_MS; s = d.tick(0.8, t); }
    expect(s).toBe("speech");
    for (let i = 0; i < 6; i++) { t += BARGE_TICK_MS; s = d.tick(0.8, t); }
    expect(s).toBe("triggered");
  });

  it("garbage levels (NaN, negative, Infinity) never throw and never trigger by themselves", () => {
    const states = run([...rep(0.02, 650), NaN, -1, Infinity, 0, 0]);
    expect(states).not.toContain("triggered");
  });

  it("once triggered it stays triggered (it fires once) until restarted; stop() returns to idle", () => {
    const d = createBargeInDetector();
    d.start(0);
    let t = 0;
    for (let i = 0; i < 12; i++) { t += BARGE_TICK_MS; d.tick(0.02, t); }
    for (let i = 0; i < 12; i++) { t += BARGE_TICK_MS; d.tick(0.3, t); }
    expect(d.state()).toBe("triggered");
    expect(d.tick(0.02, t + 50)).toBe("triggered");
    d.stop(); expect(d.state()).toBe("idle");
    d.start(t); expect(d.state()).toBe("calibrating");
  });
});

// ── the monitor on a fake analyser ─────────────────────────────────────────────────────────────────────────────────────
function monitorRig(script: (tick: number) => number, openResult: "ok" | "null" | "throw" = "ok") {
  let tick = 0, ticks: (() => void) | null = null, cleared = 0, closed = 0, now = 0;
  const src: LevelSource = { read: () => script(tick), close: () => { closed++; } };
  const env: BargeEnv = {
    open: async () => { if (openResult === "throw") throw new Error("NotAllowedError"); return openResult === "null" ? null : src; },
    every: (f) => { ticks = f; return () => { cleared++; ticks = null; }; },
    now: () => now,
  };
  const step = (n = 1) => { for (let i = 0; i < n; i++) { tick++; now += BARGE_TICK_MS; ticks?.(); } };
  return { env, step, stats: () => ({ cleared, closed, ticking: !!ticks }) };
}

describe("barge-in monitor (fake analyser)", () => {
  it("fires onBarge exactly once when the owner talks over the reply, then releases the microphone", async () => {
    const r = monitorRig((t) => (t < 14 ? 0.02 : 0.25));
    const onBarge = vi.fn();
    const m = await startBargeMonitor(r.env, onBarge);
    expect(m).not.toBeNull();
    r.step(13); expect(onBarge).not.toHaveBeenCalled();
    r.step(12);
    expect(onBarge).toHaveBeenCalledTimes(1);
    expect(r.stats()).toEqual({ cleared: 1, closed: 1, ticking: false });
    r.step(5); expect(onBarge).toHaveBeenCalledTimes(1);
  });

  it("stop() releases the microphone and silences the callback; it is idempotent", async () => {
    const r = monitorRig(() => 0.3);
    const onBarge = vi.fn();
    const m = await startBargeMonitor(r.env, onBarge);
    m!.stop(); m!.stop();
    r.step(40);
    expect(onBarge).not.toHaveBeenCalled();
    expect(r.stats()).toEqual({ cleared: 1, closed: 1, ticking: false });
  });

  it("fail-safe: no microphone, a refused permission or a rejected open → null, nothing throws, nothing is left open", async () => {
    for (const how of ["null", "throw"] as const) {
      const r = monitorRig(() => 0.3, how);
      expect(await startBargeMonitor(r.env, vi.fn())).toBeNull();
      expect(r.stats().closed).toBe(0);
    }
  });

  it("a session that ended while the microphone was opening closes the stream at once and never starts", async () => {
    const r = monitorRig(() => 0.3);
    const m = await startBargeMonitor(r.env, vi.fn(), {}, () => false);
    expect(m).toBeNull();
    expect(r.stats().closed).toBe(1);
  });

  it("a probe that throws turns the monitor off (never the session); a session that ends mid-way stops it", async () => {
    const bad = monitorRig(() => { throw new Error("probe"); });
    const onBarge = vi.fn();
    await startBargeMonitor(bad.env, onBarge);
    bad.step(2);
    expect(bad.stats()).toEqual({ cleared: 1, closed: 1, ticking: false });
    expect(onBarge).not.toHaveBeenCalled();
    const r = monitorRig(() => 0.02);
    let alive = true;
    await startBargeMonitor(r.env, vi.fn(), {}, () => alive);
    r.step(3); alive = false; r.step(1);
    expect(r.stats()).toEqual({ cleared: 1, closed: 1, ticking: false });
  });

  it("recalibrate() at a chunk boundary: the louder next chunk does not trigger; without it the same step does", async () => {
    const script = (t: number) => (t < 20 ? 0.02 : 0.1); // the echo steps up at tick 20 (the next chunk is louder)
    const plain = monitorRig(script);
    const onPlain = vi.fn();
    await startBargeMonitor(plain.env, onPlain);
    plain.step(50);
    expect(onPlain).toHaveBeenCalledTimes(1); // the step alone is taken for the owner (documented limit)
    const r = monitorRig(script);
    const onBarge = vi.fn();
    const m = await startBargeMonitor(r.env, onBarge);
    r.step(19); m!.recalibrate(); // the new chunk starts just before the step
    r.step(60);
    expect(onBarge).not.toHaveBeenCalled();
    expect(r.stats().ticking).toBe(true); // still watching
    m!.stop(); m!.recalibrate(); // after stop it is inert
    expect(r.stats()).toEqual({ cleared: 1, closed: 1, ticking: false });
  });

  it("an onBarge that throws does not break the monitor's cleanup", async () => {
    const r = monitorRig((t) => (t < 14 ? 0.02 : 0.25));
    await startBargeMonitor(r.env, () => { throw new Error("boom"); });
    expect(() => r.step(30)).not.toThrow();
    expect(r.stats().closed).toBe(1);
  });
});

// ── MediaSession (iPhone/PWA lock screen) ──────────────────────────────────────────────────────────────────────────────
describe("MediaSession binder", () => {
  const rig = () => {
    const handlers = new Map<string, (() => void) | null>();
    const s: MediaSessionLike = { metadata: undefined, playbackState: "none", setActionHandler: (a, h) => { handlers.set(a, h); } };
    const controls = { stop: vi.fn(), canResume: vi.fn(() => false), resume: vi.fn() };
    const b = createMediaSessionBinder(() => s, (title, artist) => ({ title, artist }), controls);
    return { s, handlers, controls, b };
  };

  it("sets BASHT's title and the stop/pause/play controls only while BASHT is audible, and clears them after", () => {
    const r = rig();
    r.b.update("preparing");
    expect(r.s.metadata).toBeUndefined(); // nothing yet: no sound
    r.b.update("playing");
    expect(r.s.metadata).toMatchObject({ title: "باشت" });
    expect(r.s.playbackState).toBe("playing");
    r.handlers.get("pause")!(); r.handlers.get("stop")!();
    expect(r.controls.stop).toHaveBeenCalledTimes(2);
    r.handlers.get("play")!(); expect(r.controls.resume).not.toHaveBeenCalled(); // nothing to resume
    r.controls.canResume.mockReturnValue(true); r.handlers.get("play")!(); expect(r.controls.resume).toHaveBeenCalledTimes(1);
    r.b.update("playing"); // a second «playing» (the next chunk) does not rebind
    r.b.update("error"); expect(r.s.playbackState).toBe("paused"); // blocked/interrupted: the lock screen shows it paused, «play» continues it
    r.b.update("playing"); expect(r.s.playbackState).toBe("playing");
    r.b.update("idle");
    expect(r.s.metadata).toBeNull(); expect(r.s.playbackState).toBe("none");
    expect(r.handlers.get("stop")).toBeNull();
  });

  it("the «play» action goes to the live session first (its loop waits for its own resume); with none, to the player directly", () => {
    const direct = vi.fn();
    routeMediaResume(direct); expect(direct).toHaveBeenCalledTimes(1); // no route registered
    const route = vi.fn(() => true);
    const off = setVoiceResumeRoute(route);
    routeMediaResume(direct);
    expect(route).toHaveBeenCalledTimes(1); expect(direct).toHaveBeenCalledTimes(1); // the route took the press
    route.mockReturnValueOnce(false); routeMediaResume(direct); expect(direct).toHaveBeenCalledTimes(2); // it declined
    route.mockImplementationOnce(() => { throw new Error("boom"); }); routeMediaResume(direct); expect(direct).toHaveBeenCalledTimes(3); // it threw
    const other = vi.fn(() => true);
    const off2 = setVoiceResumeRoute(other);
    off(); // a stale unregister (an older screen closing) must not remove the newer route
    routeMediaResume(direct); expect(other).toHaveBeenCalledTimes(1); expect(direct).toHaveBeenCalledTimes(3);
    off2(); routeMediaResume(direct); expect(direct).toHaveBeenCalledTimes(4);
  });

  it("is a no-op where MediaSession does not exist or throws", () => {
    const none = createMediaSessionBinder(() => null, () => null, { stop: vi.fn(), canResume: () => false, resume: vi.fn() });
    expect(() => { none.update("playing"); none.update("idle"); }).not.toThrow();
    const angry: MediaSessionLike = { metadata: undefined, playbackState: "none", setActionHandler: () => { throw new Error("unsupported action"); } };
    const b = createMediaSessionBinder(() => angry, () => ({}), { stop: vi.fn(), canResume: () => false, resume: vi.fn() });
    expect(() => { b.update("playing"); b.update("idle"); }).not.toThrow();
  });
});

