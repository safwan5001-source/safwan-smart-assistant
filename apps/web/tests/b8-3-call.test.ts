import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CONNECT_TIMEOUT_MS, CONSULT_TOOL, CALL_ERROR_TEXT, CALL_REASON_TEXT, CallError, DISCONNECT_GRACE_MS, INITIAL_VIEW, REALTIME_CALLS_URL, TOOL_FAILURE_OUTPUT, TOOL_UNKNOWN_OUTPUT,
  WARN_BEFORE_END_MS, callFailure, callText, createVoiceCall, createVoiceCallApi, exchangeSdpWithProvider, phaseAfter,
  type CallDeps, type CallStart, type DataChannelLike, type PcLike, type StreamLike, type TrackLike,
} from "@/lib/voice-call";

// B8-3: the whole call, driven with fakes (RTCPeerConnection, microphone, the provider's data channel, the BFF, the clock).
const SECRET = "ek_SECRET_0123456789abcdefghijklmnop";
const START: CallStart = { sessionId: "call_0123456789abcdef", clientSecret: SECRET, offerUrl: REALTIME_CALLS_URL, model: "gpt-realtime-2.1", voice: "cedar", maxDurationSec: 120 };
const tick = () => new Promise<void>((r) => setTimeout(r, 0));

class FakeDc implements DataChannelLike {
  readyState = "connecting"; sent: Record<string, unknown>[] = [];
  onopen: (() => void) | null = null; onmessage: ((e: { data: unknown }) => void) | null = null; onclose: (() => void) | null = null; onerror: (() => void) | null = null;
  send(d: string) { this.sent.push(JSON.parse(d)); }
  close() { this.readyState = "closed"; }
  open() { this.readyState = "open"; this.onopen?.(); }
  emit(e: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(e) }); }
}
class FakePc implements PcLike {
  connectionState = "new"; dc = new FakeDc(); tracks: TrackLike[] = []; closed = false; remote: { type: string; sdp: string } | null = null; autoOpen = true;
  ontrack: PcLike["ontrack"] = null; onconnectionstatechange: (() => void) | null = null;
  createDataChannel(label: string) { expect(label).toBe("oai-events"); return this.dc; }
  addTrack(t: TrackLike) { this.tracks.push(t); return {}; }
  async createOffer() { return { type: "offer", sdp: "v=0\r\no=offer" }; }
  async setLocalDescription() {}
  async setRemoteDescription(d: { type: "answer"; sdp: string }) { this.remote = d; if (this.autoOpen) queueMicrotask(() => this.dc.open()); }
  close() { this.closed = true; }
  state(s: string) { this.connectionState = s; this.onconnectionstatechange?.(); }
}
const track = (): TrackLike & { stopped: boolean } => { const t = { enabled: true, stopped: false, stop() { t.stopped = true; } }; return t; };
const stream = (t: TrackLike): StreamLike => ({ getTracks: () => [t], getAudioTracks: () => [t] });

function rig(over: Partial<CallDeps> = {}, startAnswer: CallStart | Error = START) {
  const mic = track(), pc = new FakePc();
  let now = 1_000_000;
  const timers = new Map<number, { f: () => void; ms: number; every: boolean }>();
  let nextId = 1;
  const api = {
    start: vi.fn(async () => { if (startAnswer instanceof Error) throw startAnswer; return startAnswer; }),
    tool: vi.fn(async (_a: unknown, _s?: AbortSignal) => "الجواب من باشت"),
    end: vi.fn(async (_id: string, _o?: { keepalive?: boolean }) => {}),
  };
  const deps: CallDeps = {
    api, getMic: async () => stream(mic), createPc: () => pc,
    exchangeSdp: vi.fn(async () => "v=0\r\no=answer"),
    playAudio: vi.fn(async () => true), stopAudio: vi.fn(),
    now: () => now,
    setInterval: (f, ms) => { const id = nextId++; timers.set(id, { f, ms, every: true }); return id; }, clearInterval: (h) => { timers.delete(h as number); },
    setTimeout: (f, ms) => { const id = nextId++; timers.set(id, { f, ms, every: false }); return id; }, clearTimeout: (h) => { timers.delete(h as number); },
    enterSession: vi.fn(() => "tok"), leaveSession: vi.fn(),
    ...over,
  };
  const call = createVoiceCall(deps);
  const advance = (ms: number) => { now += ms; for (const [id, t] of [...timers]) if (t.every) t.f(); else if (t.ms <= ms) { timers.delete(id); t.f(); } };
  const fire = (ms: number) => { for (const [id, t] of [...timers]) if (!t.every && t.ms === ms) { timers.delete(id); t.f(); } };
  const live = async () => { await call.start(); await tick(); expect(call.get().phase).toBe("listening"); };
  return { call, mic, pc, api, deps, advance, fire, timers, live };
}

const logs: unknown[][] = [];
beforeEach(() => { logs.length = 0; for (const m of ["log", "info", "warn", "error", "debug"] as const) vi.spyOn(console, m).mockImplementation((...a) => { logs.push(a); }); });
afterEach(() => { vi.restoreAllMocks(); });

describe("B8-3 call: start", () => {
  it("microphone first, then the engine's one-shot secret, then the provider; live = listening", async () => {
    const order: string[] = [];
    const r = rig({ getMic: async () => { order.push("mic"); return stream(track()); } });
    r.api.start.mockImplementation(async () => { order.push("start"); return START; });
    (r.deps.exchangeSdp as ReturnType<typeof vi.fn>).mockImplementation(async () => { order.push("sdp"); return "v=0 answer"; });
    const c = createVoiceCall(r.deps);
    const p = c.start();
    expect(c.get().phase).toBe("connecting");
    await p; await tick();
    expect(order).toEqual(["mic", "start", "sdp"]);
    expect(c.get()).toMatchObject({ phase: "listening", maxMs: 120_000, error: null });
    expect(r.deps.enterSession).toHaveBeenCalledTimes(1);
  });

  it("the offer goes with the secret and model, once; the answer is applied; mic is sent", async () => {
    const r = rig();
    await r.live();
    expect(r.deps.exchangeSdp).toHaveBeenCalledTimes(1);
    expect(vi.mocked(r.deps.exchangeSdp).mock.calls[0][0]).toMatchObject({ model: "gpt-realtime-2.1", secret: SECRET, sdp: "v=0\r\no=offer" });
    expect(r.pc.remote).toEqual({ type: "answer", sdp: "v=0\r\no=answer" });
    expect(r.pc.tracks).toEqual([r.mic]);
    expect(r.api.start).toHaveBeenCalledTimes(1);
    await r.call.start(); // a second start() on the same object does nothing
    expect(r.api.start).toHaveBeenCalledTimes(1);
  });

  it("the secret is never in the view, the logs or any error, in any state", async () => {
    const seen: string[] = [];
    const r = rig();
    r.call.subscribe(() => seen.push(JSON.stringify(r.call.get())));
    await r.live();
    r.pc.dc.emit({ type: "error", error: { message: `provider said ${SECRET}` } });
    await r.call.end();
    const bad = rig({}, START); (bad.deps.exchangeSdp as ReturnType<typeof vi.fn>).mockRejectedValue(new Error(`boom ${SECRET}`));
    bad.call.subscribe(() => seen.push(JSON.stringify(bad.call.get())));
    await bad.call.start(); await tick();
    expect(bad.call.get().phase).toBe("error");
    expect(seen.length).toBeGreaterThan(3);
    expect(seen.join("\n")).not.toContain(SECRET);
    expect(JSON.stringify(logs)).not.toContain(SECRET);
    expect(logs).toEqual([]); // nothing is ever logged
  });

  it("a denied or missing microphone is its own honest error and nothing is requested from the engine", async () => {
    for (const [name, code, fallback] of [["NotAllowedError", "mic_denied", false], ["NotFoundError", "mic_missing", false], ["SomethingElse", "mic_denied", false]] as const) {
      const r = rig({ getMic: async () => { throw { name }; } });
      await r.call.start();
      expect(r.call.get().phase).toBe("error");
      expect(r.call.get().error).toMatchObject({ code, fallback, text: CALL_ERROR_TEXT[code] });
      expect(r.api.start).not.toHaveBeenCalled();
      expect(r.deps.leaveSession).toHaveBeenCalledWith("tok");
    }
  });

  it("an unsupported browser says so (and offers the turn-by-turn voice)", async () => {
    const r = rig({ supported: () => false });
    await r.call.start();
    expect(r.call.get()).toMatchObject({ phase: "error", error: { code: "unsupported", fallback: true } });
    expect(r.api.start).not.toHaveBeenCalled();
  });

  it.each([
    [new CallError("voice_call_unavailable", "disabled"), CALL_REASON_TEXT.disabled],
    [new CallError("voice_call_unavailable", "provider_error"), CALL_REASON_TEXT.provider_error],
    [new CallError("busy", "busy"), CALL_REASON_TEXT.busy],
    [new CallError("limit_reached", "budget"), CALL_REASON_TEXT.budget],
    [new CallError("rate_limited"), CALL_ERROR_TEXT.rate_limited],
    [new CallError("network"), CALL_ERROR_TEXT.network],
    [new Error("weird"), CALL_ERROR_TEXT.unavailable],
  ])("an engine refusal (%#) is an honest Arabic error, the mic is released and the fallback is offered", async (err, text) => {
    const r = rig({}, err);
    await r.call.start();
    expect(r.call.get()).toMatchObject({ phase: "error", error: { text, fallback: true } });
    expect(r.mic.stopped).toBe(true);
    expect(r.deps.exchangeSdp).not.toHaveBeenCalled();
    expect(r.api.end).not.toHaveBeenCalled(); // there is no session to end
  });

  it("the provider refusing the offer ends the engine's session, closes everything", async () => {
    const r = rig();
    (r.deps.exchangeSdp as ReturnType<typeof vi.fn>).mockRejectedValue(new CallError("provider_rejected"));
    await r.call.start(); await tick();
    expect(r.call.get()).toMatchObject({ phase: "error", endedBy: "error", error: { code: "provider_rejected", text: CALL_ERROR_TEXT.provider_rejected } });
    expect(r.api.end).toHaveBeenCalledWith(START.sessionId, {});
    expect(r.pc.closed).toBe(true); expect(r.mic.stopped).toBe(true);
    expect(r.deps.leaveSession).toHaveBeenCalledWith("tok");
  });

  it("a data channel that never opens times out honestly", async () => {
    const r = rig(); r.pc.autoOpen = false;
    const p = r.call.start();
    await tick(); await tick();
    r.fire(CONNECT_TIMEOUT_MS);
    await p; await tick();
    expect(r.call.get()).toMatchObject({ phase: "error", error: { code: "connect_timeout" } });
    expect(r.api.end).toHaveBeenCalledTimes(1);
  });

  it("a stalled SDP request is under the same deadline: aborted, mic stopped, peer closed, engine session ended, no unhandled rejection", async () => {
    const unhandled: unknown[] = [];
    const on = (e: unknown) => { unhandled.push(e); };
    process.on("unhandledRejection", on);
    try {
      let sig: AbortSignal | undefined;
      const r = rig({ exchangeSdp: vi.fn((a: { signal: AbortSignal }) => new Promise<string>((_, rej) => { sig = a.signal; a.signal.addEventListener("abort", () => rej(new CallError("provider_rejected"))); })) });
      const p = r.call.start();
      await tick(); await tick();
      expect(r.call.get().phase).toBe("connecting");
      expect(sig?.aborted).toBe(false);
      r.fire(CONNECT_TIMEOUT_MS);
      await p; await tick(); await tick();
      expect(sig?.aborted).toBe(true);
      expect(r.call.get()).toMatchObject({ phase: "error", error: { code: "connect_timeout" } });
      expect(r.mic.stopped).toBe(true); expect(r.pc.closed).toBe(true);
      expect(r.api.end).toHaveBeenCalledTimes(1); expect(r.api.end).toHaveBeenCalledWith(START.sessionId, {});
      expect(r.deps.leaveSession).toHaveBeenCalledWith("tok");
      await new Promise((res) => setTimeout(res, 10));
      expect(unhandled).toEqual([]);
    } finally { process.off("unhandledRejection", on); }
  });

  it("ending while still connecting frees the slot once the engine answers, and never builds the call", async () => {
    let release!: (s: CallStart) => void;
    const r = rig();
    r.api.start.mockImplementation(() => new Promise<CallStart>((res) => { release = res; }));
    const p = r.call.start();
    await tick();
    await r.call.end();
    expect(r.call.get().phase).toBe("ended");
    release(START);
    await p; await tick();
    expect(r.api.end).toHaveBeenCalledWith(START.sessionId);
    expect(r.deps.exchangeSdp).not.toHaveBeenCalled();
    expect(r.mic.stopped).toBe(true);
  });
});

describe("B8-3 call: phases and transcript", () => {
  it("phaseAfter: only live phases move, barge-in goes back to listening", () => {
    const ctx = (phase: "listening" | "thinking" | "speaking" | "connecting" | "ended" | "error", consulting = false) => ({ phase, consulting });
    expect(phaseAfter(ctx("speaking"), "input_audio_buffer.speech_started")).toBe("listening");
    expect(phaseAfter(ctx("listening"), "input_audio_buffer.speech_stopped")).toBe("thinking");
    expect(phaseAfter(ctx("thinking"), "output_audio_buffer.started")).toBe("speaking");
    expect(phaseAfter(ctx("speaking"), "response.created")).toBeNull();
    expect(phaseAfter(ctx("speaking"), "output_audio_buffer.stopped")).toBe("listening");
    expect(phaseAfter(ctx("speaking"), "output_audio_buffer.cleared")).toBe("listening");
    expect(phaseAfter(ctx("speaking", true), "output_audio_buffer.stopped")).toBe("thinking"); // the ack ended, the consult is still running
    expect(phaseAfter(ctx("listening"), "session.created")).toBeNull();
    for (const p of ["connecting", "ended", "error"] as const) expect(phaseAfter(ctx(p), "output_audio_buffer.started")).toBeNull();
  });

  it("follows a whole turn: listening → thinking → speaking → listening", async () => {
    const r = rig(); await r.live();
    const seen: string[] = [];
    r.call.subscribe(() => { const p = r.call.get().phase; if (seen.at(-1) !== p) seen.push(p); });
    for (const type of ["input_audio_buffer.speech_started", "input_audio_buffer.speech_stopped", "response.created", "output_audio_buffer.started", "output_audio_buffer.stopped"]) r.pc.dc.emit({ type });
    expect(seen).toEqual(["listening", "thinking", "speaking", "listening"].slice(1));
    expect(r.call.get().phase).toBe("listening");
  });

  it("a reply with no audio (an empty turn) does not leave it «thinking»", async () => {
    const r = rig(); await r.live();
    r.pc.dc.emit({ type: "input_audio_buffer.speech_stopped" });
    expect(r.call.get().phase).toBe("thinking");
    r.pc.dc.emit({ type: "response.done", response: { output: [] } });
    expect(r.call.get().phase).toBe("listening");
  });

  it("builds the transcript from both GA and beta event names, bounded", async () => {
    const r = rig(); await r.live();
    r.pc.dc.emit({ type: "input_audio_buffer.committed", item_id: "u1" });
    r.pc.dc.emit({ type: "conversation.item.input_audio_transcription.completed", item_id: "u1", transcript: " كم فاتورة اليوم؟ " });
    r.pc.dc.emit({ type: "response.output_audio_transcript.delta", item_id: "a1", delta: "حاضر، " });
    r.pc.dc.emit({ type: "response.output_audio_transcript.delta", item_id: "a1", delta: "أراجع" });
    expect(r.call.get().lines).toEqual([{ id: "u1", role: "user", text: "كم فاتورة اليوم؟", final: true }, { id: "a1", role: "assistant", text: "حاضر، أراجع", final: false }]);
    r.pc.dc.emit({ type: "response.audio_transcript.done", item_id: "a1", transcript: "حاضر، أراجع الآن." });
    expect(r.call.get().lines[1]).toEqual({ id: "a1", role: "assistant", text: "حاضر، أراجع الآن.", final: true });
    for (let i = 0; i < 60; i++) r.pc.dc.emit({ type: "response.output_audio_transcript.done", item_id: `x${i}`, transcript: "س".repeat(5000) });
    expect(r.call.get().lines.length).toBeLessThanOrEqual(40);
    expect(Math.max(...r.call.get().lines.map((l) => l.text.length))).toBeLessThanOrEqual(2000);
    r.pc.dc.emit({ type: "conversation.item.input_audio_transcription.completed", item_id: "../bad id", transcript: "x" }); // malformed ids are dropped
    for (const bad of ["not json", "{}", '{"type":5}', "[]", "x".repeat(300_000)]) r.pc.dc.onmessage?.({ data: bad });
    r.pc.dc.onmessage?.({ data: 42 });
    expect(r.call.get().phase).toBe("listening");
  });

  it("a provider error event is a quiet note with no provider text; the call goes on", async () => {
    const r = rig(); await r.live();
    r.pc.dc.emit({ type: "error", error: { message: "internal detail 10.0.0.5" } });
    expect(r.call.get().phase).toBe("listening");
    expect(r.call.get().notice).not.toContain("10.0.0.5");
    expect(r.call.get().notice).not.toBe("");
  });
});

describe("B8-3 call: the consult tool (spoken ack, then the real answer)", () => {
  const fn = (over: Record<string, unknown> = {}) => ({ type: "response.function_call_arguments.done", call_id: "call_abc-1", name: CONSULT_TOOL, arguments: JSON.stringify({ question: "كم فاتورة اليوم؟" }), ...over });

  it("forwards the consult, then sends function_call_output and response.create, in that order", async () => {
    const r = rig(); await r.live();
    let finish!: (s: string) => void;
    r.api.tool.mockImplementation(() => new Promise<string>((res) => { finish = res; }));
    r.pc.dc.emit(fn());
    await tick();
    expect(r.call.get().consulting).toBe(true);
    expect(callText(r.call.get())).toMatchObject({ title: "يتحقق من بيانات عملك…" });
    expect(r.api.tool).toHaveBeenCalledTimes(1);
    expect(r.api.tool.mock.calls[0][0]).toEqual({ sessionId: START.sessionId, callId: "call_abc-1", args: { question: "كم فاتورة اليوم؟" } });
    expect(r.pc.dc.sent).toEqual([]); // nothing is sent back before the answer
    // the provider's spoken acknowledgement ends while the consult runs: still "thinking", never "listening"
    r.pc.dc.emit({ type: "output_audio_buffer.started" }); r.pc.dc.emit({ type: "output_audio_buffer.stopped" });
    expect(r.call.get().phase).toBe("thinking");
    finish("لديك ٣ فواتير اليوم");
    await tick();
    expect(r.pc.dc.sent).toEqual([
      { type: "conversation.item.create", item: { type: "function_call_output", call_id: "call_abc-1", output: "لديك ٣ فواتير اليوم" } },
      { type: "response.create" },
    ]);
    expect(r.call.get().consulting).toBe(false);
  });

  it("the same call arriving in two events (args.done and response.done) is answered once", async () => {
    const r = rig(); await r.live();
    r.pc.dc.emit(fn());
    r.pc.dc.emit({ type: "response.done", response: { output: [{ type: "function_call", call_id: "call_abc-1", name: CONSULT_TOOL, arguments: "{}" }] } });
    await tick();
    expect(r.api.tool).toHaveBeenCalledTimes(1);
    expect(r.pc.dc.sent.filter((e) => e.type === "response.create")).toHaveLength(1);
  });

  it("a call known only from response.done is handled (and does not flip to listening)", async () => {
    const r = rig(); await r.live();
    r.pc.dc.emit({ type: "input_audio_buffer.speech_stopped" });
    r.pc.dc.emit({ type: "response.done", response: { output: [{ type: "function_call", call_id: "c9", name: CONSULT_TOOL, arguments: '{"question":"x"}' }] } });
    expect(r.call.get().phase).toBe("thinking");
    await tick();
    expect(r.api.tool).toHaveBeenCalledTimes(1);
  });

  it("when BASHT cannot be reached the provider is told the truth, never a guess", async () => {
    const r = rig(); await r.live();
    r.api.tool.mockRejectedValue(new CallError("unavailable"));
    r.pc.dc.emit(fn()); await tick();
    expect(r.pc.dc.sent[0]).toMatchObject({ item: { call_id: "call_abc-1", output: TOOL_FAILURE_OUTPUT } });
    expect(r.pc.dc.sent[1]).toEqual({ type: "response.create" });
    expect(r.call.get().consulting).toBe(false);
  });

  it("any other tool is never forwarded", async () => {
    const r = rig(); await r.live();
    r.pc.dc.emit(fn({ name: "exec", call_id: "c2" })); await tick();
    expect(r.api.tool).not.toHaveBeenCalled();
    expect(r.pc.dc.sent[0]).toMatchObject({ item: { call_id: "c2", output: TOOL_UNKNOWN_OUTPUT } });
  });

  it("broken or oversized arguments get the honest failure, not a request", async () => {
    const r = rig(); await r.live();
    r.pc.dc.emit(fn({ call_id: "c3", arguments: "{not json" })); await tick();
    r.pc.dc.emit(fn({ call_id: "c4", arguments: JSON.stringify({ q: "x".repeat(20_000) }) })); await tick();
    r.pc.dc.emit(fn({ call_id: "c5", arguments: "[1,2]" })); await tick();
    expect(r.api.tool).not.toHaveBeenCalled();
    expect(r.pc.dc.sent.filter((e) => e.type === "conversation.item.create")).toHaveLength(3);
  });

  it("ending the call during a consult aborts it and sends nothing afterwards", async () => {
    const r = rig(); await r.live();
    let signal: AbortSignal | undefined;
    r.api.tool.mockImplementation((_a, s) => new Promise<string>((res) => { signal = s; setTimeout(() => res("late"), 5); }));
    r.pc.dc.emit(fn()); await tick();
    await r.call.end();
    expect(signal?.aborted).toBe(true);
    await new Promise((r2) => setTimeout(r2, 15));
    expect(r.pc.dc.sent).toEqual([]);
    expect(r.call.get().consulting).toBe(false);
  });
});

describe("B8-3 call: limits, mute, end", () => {
  it("shows the timer, warns before the end and ends at the maximum duration, telling the engine", async () => {
    const r = rig(); await r.live();
    r.advance(30_000);
    expect(r.call.get()).toMatchObject({ elapsedMs: 30_000, nearLimit: false, phase: "listening" });
    r.advance(120_000 - WARN_BEFORE_END_MS - 30_000 + 1000);
    expect(r.call.get().nearLimit).toBe(true);
    r.advance(30_000);
    await tick();
    expect(r.call.get()).toMatchObject({ phase: "ended", endedBy: "limit", error: null });
    expect(r.api.end).toHaveBeenCalledWith(START.sessionId, {});
    expect(r.call.timer()).toMatch(/\d:\d\d \/ 2:00/);
  });

  it("mute turns the microphone track off and back on", async () => {
    const r = rig(); await r.live();
    r.call.setMuted(true); expect(r.mic.enabled).toBe(false); expect(r.call.get().muted).toBe(true);
    r.call.setMuted(false); expect(r.mic.enabled).toBe(true); expect(r.call.get().muted).toBe(false);
  });

  it("end: idempotent; stops the mic, closes the connection, releases audio and tells the engine once (keepalive when the page leaves)", async () => {
    const r = rig(); await r.live();
    await r.call.end("user", { keepalive: true });
    await r.call.end(); await r.call.end("network");
    expect(r.call.get()).toMatchObject({ phase: "ended", endedBy: "user", consulting: false });
    expect(r.api.end).toHaveBeenCalledTimes(1);
    expect(r.api.end).toHaveBeenCalledWith(START.sessionId, { keepalive: true });
    expect(r.mic.stopped).toBe(true); expect(r.pc.closed).toBe(true); expect(r.pc.dc.readyState).toBe("closed");
    expect(r.deps.stopAudio).toHaveBeenCalled(); expect(r.deps.leaveSession).toHaveBeenCalledWith("tok");
    expect(r.timers.size).toBe(0); // no timer outlives the call
  });

  it("a connection that drops ends the call after a short grace; one that recovers does not", async () => {
    const r = rig(); await r.live();
    r.pc.state("disconnected"); r.pc.state("connected");
    r.fire(DISCONNECT_GRACE_MS);
    expect(r.call.get().phase).toBe("listening");
    r.pc.state("disconnected");
    r.fire(DISCONNECT_GRACE_MS); await tick();
    expect(r.call.get()).toMatchObject({ phase: "error", endedBy: "network", error: { code: "connection_lost" } });
    expect(r.api.end).toHaveBeenCalledTimes(1);
    const r2 = rig(); await r2.live();
    r2.pc.state("failed"); await tick();
    expect(r2.call.get()).toMatchObject({ phase: "error", error: { code: "connection_lost" } });
  });

  it("a closed data channel ends the call; a blocked autoplay offers one tap to resume", async () => {
    const r = rig({ playAudio: vi.fn(async () => false) }); await r.live();
    r.pc.ontrack?.({ streams: [stream(track())] }); await tick();
    expect(r.call.get().audioBlocked).toBe(true);
    vi.mocked(r.deps.playAudio).mockResolvedValue(true);
    await r.call.resumeAudio();
    expect(r.call.get().audioBlocked).toBe(false);
    r.pc.dc.onclose?.(); await tick();
    expect(r.call.get()).toMatchObject({ phase: "error", error: { code: "connection_lost" } });
  });
});

describe("B8-3 call: texts and fallbacks", () => {
  it("every phase has Arabic text; an error shows its own text", () => {
    for (const phase of ["idle", "connecting", "listening", "thinking", "speaking", "ended"] as const) {
      const t = callText({ phase, consulting: false, error: null });
      expect(t.title).toMatch(/[\u0600-\u06FF]/);
    }
    expect(callText({ phase: "error", consulting: false, error: callFailure("busy", "busy") }).sub).toBe(CALL_REASON_TEXT.busy);
  });
  it("only configuration-free failures offer the turn-by-turn voice; a refused microphone does not", () => {
    expect(callFailure("voice_call_unavailable", "disabled").fallback).toBe(true);
    expect(callFailure("mic_denied").fallback).toBe(false);
    expect(callFailure("unauthorized").fallback).toBe(false);
    expect(callFailure("anything_new").text).toBe(CALL_ERROR_TEXT.unavailable);
    expect(callFailure("busy", "<script>").text).toBe(CALL_ERROR_TEXT.busy); // an unknown reason never becomes text
    expect(INITIAL_VIEW.phase).toBe("idle");
  });
});

// ── the app's own door and the provider exchange ────────────────────────────────────────────────────────────────────────────────────────────
const j = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
describe("B8-3 call: the BFF client", () => {
  it("start/tool/end hit the fixed routes with fixed bodies; the consult tool name is always the one tool", async () => {
    const calls: { url: string; init: RequestInit }[] = [];
    const f = vi.fn(async (url: unknown, init?: RequestInit) => {
      calls.push({ url: String(url), init: init! });
      return String(url).endsWith("/tool") ? j({ result: "نتيجة" }) : String(url).endsWith("/start") ? j(START) : j({ ok: true });
    }) as unknown as typeof fetch;
    const api = createVoiceCallApi(f);
    expect(await api.start()).toEqual(START);
    expect(await api.tool({ sessionId: "s1", callId: "c1", args: { question: "x" } })).toBe("نتيجة");
    await api.end("s1", { keepalive: true });
    expect(calls.map((c) => c.url)).toEqual(["/api/basht/voice-call/start", "/api/basht/voice-call/tool", "/api/basht/voice-call/end"]);
    expect(JSON.parse(calls[0].init.body as string)).toEqual({});
    expect(JSON.parse(calls[1].init.body as string)).toEqual({ sessionId: "s1", callId: "c1", name: CONSULT_TOOL, args: { question: "x" } });
    expect(calls[2].init.keepalive).toBe(true);
    for (const c of calls) expect(c.init).toMatchObject({ method: "POST", credentials: "same-origin", cache: "no-store" });
  });
  it("errors keep the fixed code and reason only; end never throws", async () => {
    const api = createVoiceCallApi((async () => j({ error: "busy", reason: "busy", message: "secret detail" }, 409)) as unknown as typeof fetch);
    const e = await api.start().catch((x: unknown) => x);
    expect(e).toBeInstanceOf(CallError);
    expect(e).toMatchObject({ code: "busy", reason: "busy" });
    expect(String((e as Error).message)).not.toContain("secret detail");
    expect(await api.end("s1")).toBeUndefined();
    const offline = createVoiceCallApi((async () => { throw new TypeError("offline"); }) as unknown as typeof fetch);
    expect(await offline.start().catch((x: CallError) => x.code)).toBe("network");
    expect(await offline.end("s1")).toBeUndefined();
    const html = createVoiceCallApi((async () => new Response("<html>", { status: 502 })) as unknown as typeof fetch);
    expect(await html.start().catch((x: CallError) => x.code)).toBe("unavailable");
    const noResult = createVoiceCallApi((async () => j({})) as unknown as typeof fetch);
    expect(await noResult.tool({ sessionId: "s", callId: "c", args: {} }).catch((x: CallError) => x.code)).toBe("unavailable");
  });
});

describe("B8-3 call: the provider exchange", () => {
  it("posts the offer to the one provider URL with the secret in one Authorization header and nothing else", async () => {
    const f = vi.fn(async (_u: unknown, _i?: RequestInit) => new Response("v=0\r\nanswer", { status: 201 }));
    const sdp = await exchangeSdpWithProvider({ model: "gpt-realtime-2.1", secret: SECRET, sdp: "v=0 offer", signal: new AbortController().signal }, f as unknown as typeof fetch);
    expect(sdp).toBe("v=0\r\nanswer");
    const [url, init] = f.mock.calls[0];
    expect(String(url)).toBe(`${REALTIME_CALLS_URL}?model=gpt-realtime-2.1`);
    expect(new URL(String(url)).origin).toBe("https://api.openai.com");
    expect(init).toMatchObject({ method: "POST", body: "v=0 offer", credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer" });
    expect(init!.headers).toEqual({ Authorization: `Bearer ${SECRET}`, "Content-Type": "application/sdp" });
  });
  it("uses the engine's offer URL and the one allowed provider header; a foreign URL is refused before ANY request, the secret never leaves", async () => {
    const f = vi.fn(async (_u: unknown, _i?: RequestInit) => new Response("v=0\r\nanswer", { status: 201 }));
    const base = { model: "gpt-realtime-2.1", secret: SECRET, sdp: "v=0 offer", signal: new AbortController().signal };
    await exchangeSdpWithProvider({ ...base, offerUrl: "https://api.openai.com/v1/realtime/calls", offerHeaders: { "OpenAI-Beta": "realtime=v1", Authorization: "Bearer x", "X-Other": "y" } }, f as unknown as typeof fetch);
    expect(f.mock.calls[0][1]!.headers).toEqual({ "OpenAI-Beta": "realtime=v1", Authorization: `Bearer ${SECRET}`, "Content-Type": "application/sdp" });
    for (const bad of ["http://api.openai.com/x", "https://evil.example/v1/realtime/calls", "https://api.openai.com.evil.example/x", "https://u:p@api.openai.com/x", "https://api.openai.com:444/x", "not a url", ""]) {
      const g = vi.fn();
      expect(await exchangeSdpWithProvider({ ...base, offerUrl: bad }, g as unknown as typeof fetch).catch((e: CallError) => e.code)).toBe("provider_rejected");
      expect(g).not.toHaveBeenCalled();
    }
  });
  it("the controller hands the engine's offer URL and headers to the exchange", async () => {
    const r = rig({}, { ...START, offerHeaders: { "OpenAI-Beta": "realtime=v1" } });
    await r.live();
    expect(vi.mocked(r.deps.exchangeSdp).mock.calls[0][0]).toMatchObject({ offerUrl: REALTIME_CALLS_URL, offerHeaders: { "OpenAI-Beta": "realtime=v1" } });
  });
  it("a refusal, a network error or a non-SDP answer is provider_rejected, and the provider's text is never read", async () => {
    const body = new Response("provider says: " + SECRET, { status: 401 });
    const text = vi.spyOn(body, "text");
    const a = { model: "m", secret: SECRET, sdp: "v=0", signal: new AbortController().signal };
    expect(await exchangeSdpWithProvider(a, (async () => body) as unknown as typeof fetch).catch((e: CallError) => e)).toMatchObject({ code: "provider_rejected" });
    expect(text).not.toHaveBeenCalled();
    expect(await exchangeSdpWithProvider(a, (async () => { throw new TypeError("x"); }) as unknown as typeof fetch).catch((e: CallError) => e.code)).toBe("provider_rejected");
    expect(await exchangeSdpWithProvider(a, (async () => new Response("<html>", { status: 200 })) as unknown as typeof fetch).catch((e: CallError) => e.code)).toBe("provider_rejected");
  });
});

describe("B8-3 call: review fixes (hang-up time, a session the engine ended, a cancelled call never touches a newer one)", () => {
  it("the hang-up time is fixed when the engine answers, not when the data channel opens", async () => {
    const r = rig(); r.pc.autoOpen = false;
    const p = r.call.start();
    await tick(); await tick();
    r.advance(15_000);            // the provider connection took 15 s
    r.pc.dc.open(); await p; await tick();
    expect(r.call.get()).toMatchObject({ phase: "listening", maxMs: 105_000 }); // 120 s from the engine's answer, not from the open
    r.advance(104_000); await tick();
    expect(r.call.get().phase).toBe("listening");
    r.advance(1_000); await tick();
    expect(r.call.get()).toMatchObject({ phase: "ended", endedBy: "limit" });
    expect(r.api.end).toHaveBeenCalledWith(START.sessionId, {});
  });

  it("hangs up at the engine's endsAt when that is earlier, and ignores an implausible one", async () => {
    const early = rig({}, { ...START, endsAt: 1_000_000 + 60_000 }); await early.live();
    expect(early.call.get().maxMs).toBe(60_000);
    early.advance(60_000); await tick();
    expect(early.call.get()).toMatchObject({ phase: "ended", endedBy: "limit" });
    for (const endsAt of [1_000_000 - 5_000, 1_000_000 + 3_000, 1_000_000 + 120_000 + 31_000, Number.NaN, 5]) {
      const r = rig({}, { ...START, endsAt }); await r.live();
      expect(r.call.get().maxMs, String(endsAt)).toBe(120_000); // a skewed clock cannot end the call at once or stretch it
    }
  });

  it("a tool answer saying the session is over hangs up locally: peer closed, mic stopped, engine told", async () => {
    const r = rig(); await r.live();
    r.api.tool.mockRejectedValue(new CallError("session_ended", "session_expired"));
    r.pc.dc.emit({ type: "response.function_call_arguments.done", call_id: "call_x", name: CONSULT_TOOL, arguments: JSON.stringify({ question: "س" }) });
    await tick(); await tick();
    expect(r.call.get()).toMatchObject({ phase: "error", error: { code: "session_ended" } });
    expect(r.pc.closed).toBe(true); expect(r.mic.stopped).toBe(true);
    expect(r.api.end).toHaveBeenCalledWith(START.sessionId, {});
    expect(r.pc.dc.sent).toEqual([]); // nothing is said into a dead call
  });
  it("any other tool failure keeps the call going", async () => {
    const r = rig(); await r.live();
    r.api.tool.mockRejectedValue(new CallError("unavailable"));
    r.pc.dc.emit({ type: "response.function_call_arguments.done", call_id: "call_y", name: CONSULT_TOOL, arguments: JSON.stringify({ question: "س" }) });
    await tick(); await tick();
    expect(r.call.get().phase).not.toBe("error"); expect(r.pc.closed).toBe(false);
  });

  it("a call ended while its microphone is pending releases ONLY that stream and never the playback of a newer call", async () => {
    const stopAudio = vi.fn();
    let grant!: (s: StreamLike) => void;
    const lateMic = track();
    const first = rig({ stopAudio, getMic: () => new Promise<StreamLike>((res) => { grant = res; }) });
    const p1 = first.call.start();
    await tick();
    await first.call.end(); // the user cancelled while the permission prompt was open
    expect(first.call.get().phase).toBe("ended");
    const second = rig({ stopAudio }); await second.live();   // a NEW call starts and plays audio
    stopAudio.mockClear();
    grant(stream(lateMic));                                    // the first prompt resolves late
    await p1; await tick();
    expect(lateMic.stopped).toBe(true);                        // its own microphone is released
    expect(stopAudio).not.toHaveBeenCalled();                  // the shared audio element is not touched
    expect(second.call.get().phase).toBe("listening");
    expect(second.mic.stopped).toBe(false); expect(second.pc.closed).toBe(false);
    expect(first.call.get().phase).toBe("ended");              // the cancelled call is not turned into an error either
    expect(first.api.start).not.toHaveBeenCalled();
  });
  it("a late microphone refusal or engine refusal of a cancelled call changes nothing", async () => {
    const stopAudio = vi.fn();
    let deny!: (e: unknown) => void;
    const a = rig({ stopAudio, getMic: () => new Promise<StreamLike>((_, rej) => { deny = rej; }) });
    const pa = a.call.start(); await tick(); await a.call.end();
    stopAudio.mockClear();
    deny({ name: "NotAllowedError" }); await pa; await tick();
    expect(a.call.get()).toMatchObject({ phase: "ended", error: null }); expect(stopAudio).not.toHaveBeenCalled();
    let fail!: (e: unknown) => void;
    const b = rig({ stopAudio }); b.api.start.mockImplementation(() => new Promise<CallStart>((_, rej) => { fail = rej; }));
    const pb = b.call.start(); await tick(); await b.call.end(); stopAudio.mockClear();
    fail(new CallError("busy")); await pb; await tick();
    expect(b.call.get()).toMatchObject({ phase: "ended", error: null }); expect(stopAudio).not.toHaveBeenCalled();
  });
});
