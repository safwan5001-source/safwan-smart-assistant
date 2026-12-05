import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BashtError } from "@/lib/basht-client";
import {
  createLiveSession, createVoicePlayer, voiceAvailability, type LiveDeps, type LivePhase, type LiveStep, type PlayerPhase, type PlayResult, type RecordResult, type StreamSpeaker,
} from "@/lib/basht-voice";
import { deferred, FakeEl, flush } from "./voice-fakes";

const sentence = (len: number, w = "كلمة") => { let s = ""; while (s.length + w.length + 1 < len) s += (s ? " " : "") + w; return s + "."; };

// ── the player: a reply spoken while it is still being written ─────────────────────────────────────────────────────────
function playerRig(opts: { fastStart?: boolean } = {}) {
  const el = new FakeEl();
  const asked: string[] = [], signals: AbortSignal[] = [];
  const pending: ReturnType<typeof deferred<Blob>>[] = [];
  const made: string[] = [];
  const p = createVoicePlayer({
    speak: (t, s) => { asked.push(t); signals.push(s); const d = deferred<Blob>(); pending.push(d); return d.promise; },
    audio: () => el,
    url: { create: () => { const u = "blob:" + made.length; made.push(u); return u; }, revoke: () => {} },
    fastStart: () => !!opts.fastStart,
  });
  const states: PlayerPhase[] = [];
  p.subscribe(() => { const ph = p.getSnapshot().phase; if (states.at(-1) !== ph) states.push(ph); });
  /** the chunk at `i` arrives and plays to its end */
  const playChunk = async (i: number) => { pending[i].resolve(new Blob(["a"])); await flush(); el.emit("playing"); };
  return { p, el, asked, signals, pending, states, playChunk };
}

beforeEach(() => { voiceAvailability.reset(); vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); });

describe("player.playStream: speaks chunks as they are pushed", () => {
  it("nothing is touched or requested before the first chunk; the first push starts the voice", async () => {
    const r = playerRig();
    const sp = r.p.playStream("live");
    expect(r.p.getSnapshot().phase).toBe("idle");
    expect(r.asked).toEqual([]);
    sp.push("الجملة الأولى.");
    expect(r.asked).toEqual(["الجملة الأولى."]);
    expect(r.p.getSnapshot()).toMatchObject({ id: "live", phase: "preparing" });
    sp.abort();
  });

  it("the next chunk is requested the moment it is pushed while the previous one plays; chunks play in order, one at a time", async () => {
    const r = playerRig();
    const sp = r.p.playStream("live");
    sp.push("أولى."); await r.playChunk(0);
    expect(r.p.getSnapshot().phase).toBe("playing");
    expect(r.asked).toEqual(["أولى."]);
    sp.push("ثانية."); // arrives while the first is audible → asked for at once (prefetch)
    expect(r.asked).toEqual(["أولى.", "ثانية."]);
    r.pending[1].resolve(new Blob(["b"])); await flush();
    expect(r.el.src).toBe("blob:0"); // the second does not start before the first ended
    r.el.emit("ended"); await flush();
    expect(r.el.src).toBe("blob:1");
    r.el.emit("playing");
    sp.end();
    r.el.emit("ended");
    expect(await sp.result).toBe("done");
    expect(r.p.getSnapshot().phase).toBe("idle");
  });

  it("when the audio runs out before the next chunk is written, the player waits (preparing) — it neither ends nor errors", async () => {
    const r = playerRig();
    const sp = r.p.playStream("live");
    sp.push("أولى."); await r.playChunk(0);
    r.el.emit("ended"); await flush();
    expect(r.p.getSnapshot().phase).toBe("preparing");
    await vi.advanceTimersByTimeAsync(20_000); // a slow model: no watchdog fires while it waits for text
    expect(r.p.getSnapshot().phase).toBe("preparing");
    sp.push("ثانية."); await flush();
    expect(r.asked).toEqual(["أولى.", "ثانية."]);
    await r.playChunk(1);
    sp.end(); r.el.emit("ended");
    expect(await sp.result).toBe("done");
  });

  it("end() with nothing pushed settles done without a request; abort() before the start settles stopped", async () => {
    const r = playerRig();
    const a = r.p.playStream("live"); a.end();
    expect(await a.result).toBe("done");
    const b = r.p.playStream("live"); b.abort();
    expect(await b.result).toBe("stopped");
    expect(r.asked).toEqual([]);
    expect(r.p.getSnapshot().phase).toBe("idle");
  });

  it("stop() mid-stream settles stopped, aborts the fetches and ignores every later push", async () => {
    const r = playerRig();
    const sp = r.p.playStream("live");
    sp.push("أولى."); await r.playChunk(0);
    r.p.stop();
    expect(await sp.result).toBe("stopped");
    expect(r.signals[0].aborted).toBe(true);
    sp.push("متأخرة."); sp.end();
    expect(r.asked).toEqual(["أولى."]);
    expect(r.p.getSnapshot().phase).toBe("idle");
  });

  it("an engine refusal ends the stream honestly (voice_unavailable) and later pushes are not requested", async () => {
    const r = playerRig();
    const sp = r.p.playStream("live");
    sp.push("أولى.");
    r.pending[0].reject(new BashtError("voice_unavailable", "provider_error")); await flush();
    expect(await sp.result).toBe("error");
    expect(r.p.getSnapshot()).toMatchObject({ phase: "error", code: "voice_unavailable" });
    sp.push("ثانية."); sp.end();
    expect(r.asked).toEqual(["أولى."]);
  });

  it("blocked playback keeps taking chunks: the tap that resumes it plays the ones written meanwhile", async () => {
    const r = playerRig();
    r.el.play.mockRejectedValueOnce(Object.assign(new Error("blocked"), { name: "NotAllowedError" }));
    const sp = r.p.playStream("live");
    sp.push("أولى."); r.pending[0].resolve(new Blob(["a"])); await flush();
    expect(await sp.result).toBe("error");
    expect(r.p.getSnapshot()).toMatchObject({ phase: "error", errorKind: "playback_blocked", canResume: true });
    sp.push("ثانية."); sp.end(); // still alive: the job waits for the tap
    const again = r.p.resume();
    await flush(); r.el.emit("playing"); r.el.emit("ended"); await flush();
    r.pending[1]?.resolve(new Blob(["b"])); await flush();
    r.el.emit("playing"); r.el.emit("ended");
    expect(await again).toBe("done");
    expect(r.asked).toEqual(["أولى.", "ثانية."]); // the first chunk was NOT requested again
  });

  it("a chunk above the engine limit is split before it is requested", async () => {
    const r = playerRig();
    const sp = r.p.playStream("live");
    sp.push(Array.from({ length: 6 }, () => sentence(400)).join(" "));
    expect(r.asked.every((t) => t.length <= 1500)).toBe(true);
    sp.abort();
  });
});

describe("player.play with fast start: a short first chunk", () => {
  const reply = sentence(70) + " " + Array.from({ length: 6 }, () => sentence(150)).join(" ");
  it("on: the first request is one short sentence (≤ 120 chars); off: the classic first chunk carries the whole reply", () => {
    const on = playerRig({ fastStart: true });
    void on.p.play("m", reply);
    expect(on.asked[0].length).toBeLessThanOrEqual(120);
    on.p.stop();
    const off = playerRig({ fastStart: false });
    void off.p.play("m", reply);
    expect(off.asked).toHaveLength(1);
    expect(off.asked[0].length).toBeGreaterThan(900);
    off.p.stop();
  });
});

// ── the live loop with a streaming reply ───────────────────────────────────────────────────────────────────────────────
const audio: RecordResult = { audio: new Blob([new Uint8Array(2000)]), ended: "silence", ms: 1500 };

function liveRig(over: Partial<LiveDeps> = {}) {
  const records: { d: ReturnType<typeof deferred<RecordResult>>; started: (handsFree: boolean) => void }[] = [];
  const asks: { text: string; onPartial: (t: string) => void; d: ReturnType<typeof deferred<string>> }[] = [];
  const speakers: { pushed: string[]; ended: boolean; aborted: boolean; onPlayer: (p: PlayerPhase) => void; d: ReturnType<typeof deferred<PlayResult>> }[] = [];
  const plays: { text: string; d: ReturnType<typeof deferred<PlayResult>> }[] = [];
  const log: string[] = [];
  const seen: { phase: LivePhase; step: LiveStep }[] = [];
  const errors: string[] = [];
  const cue = vi.fn((_k?: string) => false as boolean | void);
  const d: LiveDeps = {
    record: (onStarted) => { const x = deferred<RecordResult>(); records.push({ d: x, started: onStarted }); log.push("record"); return x.promise; },
    cancelRecord: vi.fn(),
    transcribe: async () => "سؤال",
    ask: () => { throw new Error("classic ask must not be used while streaming"); },
    askStream: (text, onPartial) => { const x = deferred<string>(); asks.push({ text, onPartial, d: x }); log.push("askStream"); return x.promise; },
    speakStream: (onPlayer) => {
      const x = deferred<PlayResult>();
      const s = { pushed: [] as string[], ended: false, aborted: false, onPlayer, d: x };
      speakers.push(s); log.push("speakStream");
      const sp: StreamSpeaker = { started: () => true, push: (t) => { s.pushed.push(t); }, end: () => { s.ended = true; }, abort: () => { s.aborted = true; x.resolve("stopped"); }, result: x.promise };
      return sp;
    },
    fastStart: () => true,
    play: (text) => { const x = deferred<PlayResult>(); plays.push({ text, d: x }); log.push("play"); return x.promise; },
    stopPlay: vi.fn(() => { log.push("stopPlay"); speakers.at(-1)?.d.resolve("stopped"); }),
    playError: () => "تعذّر تشغيل الصوت.", recordError: () => "",
    afterCapture: vi.fn(async () => {}), beforeCapture: vi.fn(),
    onPhase: (phase, step) => seen.push({ phase, step }),
    onHeard: vi.fn(), onReply: vi.fn(), onError: (m) => { if (m) errors.push(m); }, onEnd: vi.fn(),
    cue,
    ...over,
  };
  const s = createLiveSession(d);
  const last = () => seen.at(-1)!;
  return { s, d, records, asks, speakers, plays, log, seen, errors, last, cue };
}
/** a turn up to BASHT starting to write its reply */
async function toAsk(t: ReturnType<typeof liveRig>, n = 0) {
  await flush(); t.records[n].started(true); t.records[n].d.resolve(audio); await flush(); await flush();
}
const A = "أهلًا، فهمت أنك تريد معرفة وضع الشحنة المتجهة إلى جدة.";
const B = "الشاحنة غادرت المستودع صباح اليوم وتتوقع الوصول مساءً بإذن الله.";

describe("live loop: the first sentence is spoken while the reply is still being written", () => {
  it("speaks the first confirmed sentence before the reply is done, then the rest; one speaker, ended once, then listens again", async () => {
    const t = liveRig();
    t.s.start(); await toAsk(t);
    expect(t.asks).toHaveLength(1);
    expect(t.last()).toEqual({ phase: "thinking", step: "waiting" });
    t.asks[0].onPartial(A.slice(0, 20));
    expect(t.speakers).toHaveLength(0); // an unfinished sentence is never spoken
    t.asks[0].onPartial(A + " " + B.slice(0, 12)); await flush();
    expect(t.speakers).toHaveLength(1);
    expect(t.speakers[0].pushed).toEqual([A]);
    expect(t.last()).toEqual({ phase: "thinking", step: "voice" });
    t.speakers[0].onPlayer("playing");
    expect(t.last().phase).toBe("speaking"); // while the reply is STILL being written
    expect(t.d.onReply).not.toHaveBeenCalled();
    t.asks[0].d.resolve(A + " " + B); await flush();
    expect(t.d.onReply).toHaveBeenCalledWith(A + " " + B);
    expect(t.speakers).toHaveLength(1);
    expect(t.speakers[0].pushed).toEqual([A, B]);
    expect(t.speakers[0].ended).toBe(true);
    expect(t.plays).toHaveLength(0); // never the whole-reply path
    t.speakers[0].d.resolve("done"); await flush();
    expect(t.records).toHaveLength(2);
  });

  it("a reply that arrives all at once (no partials) is still spoken, with the short first chunk, through the same speaker", async () => {
    const t = liveRig();
    t.s.start(); await toAsk(t);
    t.asks[0].d.resolve(A + " " + B); await flush();
    expect(t.speakers).toHaveLength(1);
    expect(t.speakers[0].pushed.join(" ")).toBe(A + " " + B);
    expect(t.speakers[0].ended).toBe(true);
  });

  it("fast start off: the classic path — the whole reply is asked first, then spoken by play()", async () => {
    const ask = vi.fn(() => Promise.resolve("الرد."));
    const t = liveRig({ fastStart: () => false, ask });
    t.s.start(); await flush();
    t.records[0].started(true); t.records[0].d.resolve(audio); await flush(); await flush();
    expect(t.asks).toHaveLength(0);
    expect(ask).toHaveBeenCalledTimes(1);
    await flush();
    expect(t.plays.map((p) => p.text)).toEqual(["الرد."]);
    expect(t.speakers).toHaveLength(0);
  });

  it("the final text rewrote what was already spoken: the speaker is dropped and the final text is spoken from its start", async () => {
    const t = liveRig();
    t.s.start(); await toAsk(t);
    t.asks[0].onPartial(A + " " + B.slice(0, 12)); await flush();
    expect(t.speakers[0].pushed).toEqual([A]);
    t.asks[0].d.resolve("إجابة مختلفة بعد إعادة الصياغة. " + B); await flush();
    expect(t.speakers[0].aborted).toBe(true);
    expect(t.plays).toHaveLength(1);
    expect(t.plays[0].text).toBe("إجابة مختلفة بعد إعادة الصياغة. " + B);
  });

  it("the owner interrupts while it speaks mid-reply: BASHT stops, the rest of the reply stays text, the loop waits for the reply then listens", async () => {
    const t = liveRig();
    t.s.start(); await toAsk(t);
    t.asks[0].onPartial(A + " " + B.slice(0, 12)); await flush();
    t.speakers[0].onPlayer("playing");
    t.s.interrupt();
    expect(t.d.stopPlay).toHaveBeenCalled();
    expect(t.last()).toEqual({ phase: "thinking", step: "waiting" }); // nothing audible; the reply is awaited (a run cannot be cancelled here)
    t.asks[0].onPartial(A + " " + B); await flush();
    t.asks[0].d.resolve(A + " " + B); await flush();
    expect(t.speakers).toHaveLength(1); // no new speaker, no more chunks
    expect(t.speakers[0].pushed).toEqual([A]);
    expect(t.plays).toHaveLength(0);
    expect(t.d.onReply).toHaveBeenCalled();
    expect(t.records).toHaveLength(2); // listening again
  });

  it("speaker muted: nothing is requested at all; reply stays text", async () => {
    const t = liveRig();
    t.s.setSpeakerMuted(true);
    t.s.start(); await toAsk(t);
    t.asks[0].onPartial(A + " " + B.slice(0, 12)); await flush();
    t.asks[0].d.resolve(A + " " + B); await flush();
    expect(t.speakers).toHaveLength(0);
    expect(t.plays).toHaveLength(0);
    expect(t.records).toHaveLength(2);
  });

  it("the audio route is not settled yet: chunks wait, then go out in order", async () => {
    const settle = deferred<void>();
    const t = liveRig({ afterCapture: vi.fn(() => settle.promise) });
    t.s.start(); await toAsk(t);
    t.asks[0].onPartial(A + " " + B.slice(0, 12)); await flush();
    expect(t.speakers).toHaveLength(0); // the route switch after the microphone turn is still going on
    settle.resolve(); await flush();
    expect(t.speakers).toHaveLength(1);
    expect(t.speakers[0].pushed).toEqual([A]);
  });

  it("a failed ask stops anything already spoken and ends the session with the reason", async () => {
    const t = liveRig();
    t.s.start(); await toAsk(t);
    t.asks[0].onPartial(A + " " + B.slice(0, 12)); await flush();
    t.asks[0].d.reject(new Error("تعذّر الحصول على رد باشت.")); await flush();
    expect(t.speakers[0].aborted).toBe(true);
    expect(t.errors).toEqual(["تعذّر الحصول على رد باشت."]);
    expect(t.last().phase).toBe("idle");
  });

  it("a stream error from the player ends the session with the player's message (honest), after the reply has finished", async () => {
    const t = liveRig({ playError: () => "صوت باشت غير مفعّل في المحرك الآن؛ الرد مكتوب في المحادثة." });
    t.s.start(); await toAsk(t);
    t.asks[0].onPartial(A + " " + B.slice(0, 12)); await flush();
    t.speakers[0].d.resolve("error"); await flush();
    t.asks[0].d.resolve(A + " " + B); await flush();
    expect(t.errors).toEqual(["صوت باشت غير مفعّل في المحرك الآن؛ الرد مكتوب في المحادثة."]);
  });
});

// ── barge-in inside the live loop ──────────────────────────────────────────────────────────────────────────────────────
describe("live loop: barge-in (client-side voice detection)", () => {
  function bargeRig(over: Partial<LiveDeps> = {}) {
    const stops: ReturnType<typeof vi.fn>[] = [];
    let fire: (() => void) | null = null;
    const bargeIn = vi.fn((onBarge: () => void) => { fire = onBarge; const stop = vi.fn(); stops.push(stop); return Promise.resolve(stop as () => void); });
    const t = liveRig({ bargeEnabled: () => true, bargeIn, ...over });
    return { t, bargeIn, stops, fire: () => fire?.() };
  }
  const speak = async (t: ReturnType<typeof liveRig>) => {
    t.s.start(); await toAsk(t);
    t.asks[0].onPartial(A + " " + B.slice(0, 12)); await flush();
    t.speakers[0].onPlayer("playing"); await flush();
  };

  it("off by default: no monitor is ever started", async () => {
    const r = bargeRig({ bargeEnabled: () => false });
    await speak(r.t);
    expect(r.bargeIn).not.toHaveBeenCalled();
    const r2 = bargeRig({ bargeEnabled: undefined, bargeIn: undefined });
    await speak(r2.t);
    expect(r2.t.last().phase).toBe("speaking");
  });

  it("starts when BASHT is audible (once, not per chunk) and the owner's voice stops BASHT and reopens the microphone without the start cue", async () => {
    const r = bargeRig();
    await speak(r.t);
    expect(r.bargeIn).toHaveBeenCalledTimes(1);
    r.t.speakers[0].onPlayer("preparing"); r.t.speakers[0].onPlayer("playing"); await flush();
    expect(r.bargeIn).toHaveBeenCalledTimes(1);
    r.t.cue.mockClear();
    r.fire(); await flush();
    expect(r.t.d.stopPlay).toHaveBeenCalled();
    expect(r.stops[0]).toHaveBeenCalled(); // the monitor's microphone is released before the recorder opens
    r.t.asks[0].d.resolve(A + " " + B); await flush(); await flush();
    expect(r.t.records).toHaveLength(2);
    expect(r.t.cue).not.toHaveBeenCalledWith("start"); // the owner is already talking: no cue, no delay
    expect(r.t.plays).toHaveLength(0);
  });

  it("the monitor is released when the reply ends normally and when the session ends", async () => {
    const r = bargeRig();
    await speak(r.t);
    r.t.asks[0].d.resolve(A + " " + B); await flush();
    r.t.speakers[0].d.resolve("done"); await flush();
    expect(r.stops[0]).toHaveBeenCalled();
    const r2 = bargeRig();
    await speak(r2.t);
    r2.t.s.end(); await flush();
    expect(r2.stops[0]).toHaveBeenCalled();
  });

  it("a monitor that could not start (null) leaves everything as before and says so once per session", async () => {
    const onBargeOff = vi.fn();
    const r = bargeRig({ bargeIn: vi.fn(() => Promise.resolve(null)), onBargeOff });
    await speak(r.t);
    expect(onBargeOff).toHaveBeenCalledTimes(1);
    expect(r.t.last().phase).toBe("speaking"); // BASHT keeps speaking; the Stop button still works
    r.t.speakers[0].onPlayer("preparing"); r.t.speakers[0].onPlayer("playing"); await flush();
    expect(onBargeOff).toHaveBeenCalledTimes(1);
  });

  it("a monitor that throws is fail-safe: no crash, the session carries on", async () => {
    const r = bargeRig({ bargeIn: vi.fn(() => { throw new Error("no mic"); }) });
    await speak(r.t);
    expect(r.t.last().phase).toBe("speaking");
    r.t.asks[0].d.resolve(A + " " + B); await flush();
    r.t.speakers[0].d.resolve("done"); await flush();
    expect(r.t.records).toHaveLength(2);
  });

  it("a monitor that finishes opening after the reply ended is stopped at once (never left listening)", async () => {
    const gate = deferred<() => void>();
    const stop = vi.fn();
    const r = bargeRig({ bargeIn: vi.fn(() => gate.promise) });
    await speak(r.t);
    r.t.asks[0].d.resolve(A + " " + B); await flush();
    r.t.speakers[0].d.resolve("done"); await flush();
    gate.resolve(stop); await flush();
    expect(stop).toHaveBeenCalledTimes(1);
  });

  it("a barge-in after the session ended does nothing", async () => {
    const r = bargeRig();
    await speak(r.t);
    const stopCalls = (r.t.d.stopPlay as ReturnType<typeof vi.fn>).mock.calls.length;
    r.t.s.end(); await flush();
    const after = (r.t.d.stopPlay as ReturnType<typeof vi.fn>).mock.calls.length;
    r.fire(); await flush();
    expect((r.t.d.stopPlay as ReturnType<typeof vi.fn>).mock.calls.length).toBe(after);
    expect(after).toBeGreaterThanOrEqual(stopCalls);
  });
});
