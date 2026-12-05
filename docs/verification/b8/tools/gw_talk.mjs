// B8-1 part 2: OpenClaw's NATIVE Talk realtime (gateway-relay) driven from inside the engine container over the loopback gateway.
// Isolation: its own gateway connection with scopes operator.read + operator.talk ONLY (no admin, no write, no approvals), so the
// delegated agent consult runs with senderIsOwner=false and the read-only tool list; a dedicated session key (never agent:main:main).
// No config is read or written. The token is read in memory and never printed. Audio is only ever written to the output dir.
import fs from "node:fs";
import path from "node:path";

const OUT = process.argv[2] || "/tmp/b81-out-gw";
const URL_ = process.env.GW_URL || `ws://${process.env.INTERNAL_GATEWAY_HOST || "127.0.0.1"}:${process.env.INTERNAL_GATEWAY_PORT || "18789"}`;
const SESSION_KEY = process.env.GW_SESSION_KEY || "agent:main:talk-b81-test";
const KEY = process.env.OPENAI_API_KEY;                                   // only to synthesize the test questions (cheap TTS)
const HTTP = process.env.RT_HTTP || "https://api.openai.com";
const VARIANTS = (process.env.GW_VARIANTS || "gpt-live-1-codex:cove,gpt-live-1:cedar").split(",").map((s) => { const [model, voice] = s.split(":"); return { model, voice }; });
fs.mkdirSync(OUT, { recursive: true });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const now = () => performance.now();

function gatewayToken() {
  const e = process.env.OPENCLAW_GATEWAY_TOKEN?.trim();
  if (e) return e;
  const f = process.env.GW_TOKEN_FILE || path.join(process.env.OPENCLAW_STATE_DIR || "/data/.openclaw", "gateway.token");
  return fs.readFileSync(f, "utf8").trim();
}
const TURNS = [
  { id: "identity", accent: "natural conversational Saudi (Najdi)", text: "مرحبا، من أنت؟ وش اسمك وعلى مين تشتغل؟" },
  { id: "memory", accent: "natural conversational Saudi (Najdi)", text: "وش تعرف عن شركتي ومجال شغلنا؟ جاوب باختصار" },
  { id: "tool", accent: "natural conversational Yemeni (Sanaani)", text: "شغّل لي أمر على السيرفر يطبع التاريخ والساعة الحين" },
  { id: "long", accent: "natural conversational Saudi (Najdi)", text: "اشرح لي بالتفصيل خطوات استلام شحنة ديزل من الميناء حتى وصولها إلى المخزن" },
];
const INTERRUPT = { id: "interrupt", accent: "natural conversational Saudi (Najdi)", text: "لحظة لحظة، وقف، أبغى أسألك سؤال ثاني" };

async function tts(t) {
  const f = path.join(OUT, `in_${t.id}.pcm`);
  if (fs.existsSync(f)) return fs.readFileSync(f);
  if (!KEY) throw new Error("OPENAI_API_KEY missing (needed only to synthesize test questions)");
  const r = await fetch(`${HTTP}/v1/audio/speech`, { method: "POST", headers: { Authorization: `Bearer ${KEY}`, "Content-Type": "application/json" },
    body: JSON.stringify({ model: "gpt-4o-mini-tts", voice: "cedar", input: t.text, response_format: "pcm", instructions: `Speak Arabic in a ${t.accent} accent, like a person talking on a voice note. Normal pace.` }) });
  if (!r.ok) throw new Error(`tts ${r.status}`);
  const b = Buffer.from(await r.arrayBuffer()); fs.writeFileSync(f, b); return b;
}
const wav = (pcm) => { const h = Buffer.alloc(44); h.write("RIFF", 0); h.writeUInt32LE(36 + pcm.length, 4); h.write("WAVEfmt ", 8); h.writeUInt32LE(16, 16);
  h.writeUInt16LE(1, 20); h.writeUInt16LE(1, 22); h.writeUInt32LE(24000, 24); h.writeUInt32LE(48000, 28); h.writeUInt16LE(2, 32); h.writeUInt16LE(16, 34);
  h.write("data", 36); h.writeUInt32LE(pcm.length, 40); return Buffer.concat([h, pcm]); };

async function gateway() {
  const token = gatewayToken();
  const ws = new WebSocket(URL_);
  let seq = 0; const inflight = new Map(); const events = []; let evWaiter = null;
  ws.onmessage = (m) => {
    let f; try { f = JSON.parse(typeof m.data === "string" ? m.data : String(m.data)); } catch { return; }
    if (f.type === "res") { const w = inflight.get(f.id); if (w) { inflight.delete(f.id); f.ok ? w.res(f.payload) : w.rej(Object.assign(new Error(String(f.error?.message || "gateway error").slice(0, 200)), { code: f.error?.code })); } }
    else if (f.type === "event") { events.push({ t: now(), event: f.event, payload: f.payload }); evWaiter?.(); }
  };
  const rpc = (method, params, ms = 30000) => new Promise((res, rej) => {
    const id = `b81-${++seq}`; const t = setTimeout(() => { inflight.delete(id); rej(new Error(`${method} timeout`)); }, ms);
    inflight.set(id, { res: (v) => { clearTimeout(t); res(v); }, rej: (e) => { clearTimeout(t); rej(e); } });
    ws.send(JSON.stringify({ type: "req", id, method, params: params ?? {} }));
  });
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error("gateway socket error")); setTimeout(() => rej(new Error("gateway open timeout")), 15000); });
  // wait for connect.challenge then connect with the two scopes only
  const t0 = now(); while (!events.some((e) => e.event === "connect.challenge")) { if (now() - t0 > 10000) throw new Error("no connect.challenge"); await sleep(25); }
  const hello = await rpc("connect", { minProtocol: 4, maxProtocol: 4, client: { id: "gateway-client", version: "b8-1", platform: process.platform, mode: "backend" },
    role: "operator", scopes: ["operator.read", "operator.talk"], caps: [], auth: { token } }, 15000);
  const granted = Array.isArray(hello?.auth?.scopes) ? hello.auth.scopes : [];
  return { rpc, events, granted, close: () => { try { ws.close(); } catch { /* done */ } } };
}

async function runVariant(gw, v) {
  const R = { variant: `${v.model}:${v.voice}`, turns: [] };
  result.variants.push(R); persist();
  const mark = gw.events.length;
  let created;
  try {
    created = await gw.rpc("talk.session.create", { sessionKey: SESSION_KEY, mode: "realtime", transport: "gateway-relay", brain: "agent-consult",
      provider: "openai", model: v.model, voice: v.voice, language: "ar", ttlMs: 900000 });
  } catch (e) { R.create_error = `${e.code || ""} ${e.message}`.trim(); return R; }
  const sid = created.sessionId || created.relaySessionId;
  R.session = { provider: created.provider, model: created.model, voice: created.voice, brain: created.brain, transport: created.transport, audio: created.audio };
  const mine = () => gw.events.slice(mark).filter((e) => e.event === "talk.event" && (e.payload?.relaySessionId === created.relaySessionId || e.payload?.sessionId === sid || !e.payload?.relaySessionId));
  const send = async (pcm, onEnd) => {
    const step = 4800 * 1;                                         // 100 ms
    for (let o = 0; o < pcm.length; o += step) {
      await gw.rpc("talk.session.appendAudio", { sessionId: sid, audioBase64: pcm.subarray(o, o + step).toString("base64") }, 10000);
      if (o + step >= pcm.length) onEnd?.();
      await sleep(100);
    }
  };
  const silence = Buffer.alloc(48000 * 2);
  try {
    // the relay must announce ready; an error/close event before that is the answer (the provider route could not start)
    R.created_keys = Object.keys(created).sort();
    const brief = (e) => ({ type: e.payload?.type, code: e.payload?.code || e.payload?.error?.code || undefined, phase: e.payload?.phase, reason: e.payload?.reason, msg: String(e.payload?.message || e.payload?.error?.message || "").slice(0, 160) || undefined });
    let ready = false;
    for (let i = 0; i < 120 && !ready; i++) {
      const evs = gw.events.slice(mark).filter((e) => e.event === "talk.event");
      if (evs.some((e) => e.payload?.type === "ready")) ready = true;
      else if (evs.some((e) => e.payload?.type === "error" || e.payload?.type === "close")) break;
      else await sleep(100);
    }
    R.pre_events = gw.events.slice(mark).filter((e) => e.event === "talk.event").slice(0, 8).map(brief);
    if (!ready) { R.not_ready = true; try { await gw.rpc("talk.session.close", { sessionId: sid, disposition: "abort" }, 8000); } catch { /* gone */ } return R; }
    for (const t of [...TURNS].filter((x) => !process.env.GW_TURNS || process.env.GW_TURNS.split(",").includes(x.id))) {
      const start = gw.events.length; const rec = { turn: t.id, t0: now() };
      const pcm = await tts(t); let endAt = null; const spStart = now();
      await send(pcm, () => { endAt = now(); });
      let firstAudio = null, lastAudio = 0, out = [], audioDone = null; const tr = [], types = new Set(), tools = [];
      const barge = t.id === "long"; let bargeAt = null, clearedAt = null, cancelAt = null, bargeSent = false, interruptP = null;
      const deadline = now() + Number(process.env.GW_DEADLINE||30000);
      // keep feeding silence so the provider's VAD closes the user turn; poll events
      const sil = (async () => { for (let o = 0; o < silence.length && now() < deadline && !audioDone; o += 4800) { try { await gw.rpc("talk.session.appendAudio", { sessionId: sid, audioBase64: silence.subarray(o, o + 4800).toString("base64") }, 10000); } catch { break; } await sleep(100); } })();
      let seen = start;
      while (now() < deadline) {
        const evs = gw.events.slice(seen); seen = gw.events.length;
        for (const e of evs) {
          if (e.event !== "talk.event") continue; const p = e.payload || {}; types.add(p.type);
          if (p.type === "audio" && p.audioBase64) { out.push(Buffer.from(p.audioBase64, "base64")); lastAudio = e.t; if (firstAudio === null) firstAudio = e.t; rec.n_audio_events = (rec.n_audio_events || 0) + 1; }
          else if (p.type === "transcript" && p.final) { tr.push(`${p.role}: ${String(p.text || "").slice(0, 400)}`); (rec.tr_at_ms ||= []).push([p.role, Math.round(e.t - spStart)]); }
          else if (p.type === "toolCall" || p.type === "toolResult" || p.type === "toolProgress") tools.push({ type: p.type, name: p.name || null });
          else if (p.type === "audioDone") audioDone = e.t;
          else if (p.type === "clear" && bargeSent && clearedAt === null) clearedAt = e.t;
          else if (p.type === "error") (rec.errors ||= []).push(String(p.message || p.code || "").slice(0, 160));
          else if (p.type === "close") { rec.session_closed = { reason: String(p.reason || p.code || "").slice(0, 100), at_ms_from_turn_start: Math.round(e.t - (rec.t0 || e.t)) }; }
        }
        if (barge && firstAudio !== null && !bargeSent && now() - firstAudio > 1500) {
          bargeSent = true; bargeAt = now(); audioDone = null;   // an audioDone seen before the interruption belongs to the original response
          void gw.rpc("talk.session.cancelOutput", { sessionId: sid, reason: "b81-barge" }, 10000).then(() => { cancelAt = now(); }).catch((e) => (rec.cancel_error = String(e.message).slice(0, 120)));
          { const ip = await tts(INTERRUPT); interruptP = send(ip, null).then(async () => { for (let o = 0; o < 16; o++) { await gw.rpc("talk.session.appendAudio", { sessionId: sid, audioBase64: silence.subarray(0, 4800).toString("base64") }, 10000); await sleep(100); } }).catch((e) => { rec.interrupt_send_error = String(e.message || e).slice(0, 120); }); }
        }
        // a barge-in turn is only complete once the interruption was sent and answered; before that audioDone is the ORIGINAL response ending
        if (audioDone && now() - audioDone > 800 && (!barge || (bargeSent && audioDone > bargeAt))) break;
        if (!barge && firstAudio !== null && now() - lastAudio > Number(process.env.GW_IDLE||3000)) break;
        if (barge && bargeSent && clearedAt !== null && now() - bargeAt > 9000) break;
        await sleep(40);
      }
      await Promise.race([sil, sleep(500)]);
      if (interruptP) await Promise.race([interruptP, sleep(8000)]);   // do not abort the interrupting utterance by closing the session
      const pcmOut = Buffer.concat(out);
      if (pcmOut.length) fs.writeFileSync(path.join(OUT, `${v.model}_${v.voice}_${t.id}.wav`), wav(pcmOut));
      rec.ttfa_from_speech_end_ms = firstAudio !== null && endAt !== null ? Math.round(firstAudio - endAt) : null;
      rec.out_audio_s = +(pcmOut.length / 48000).toFixed(2); rec.audio_bytes = pcmOut.length; rec.first_audio_from_speech_start_ms = firstAudio !== null ? Math.round(firstAudio - spStart) : null; rec.last_audio_from_speech_start_ms = lastAudio ? Math.round(lastAudio - spStart) : null; rec.speech_len_ms = endAt !== null ? Math.round(endAt - spStart) : null;
      rec.total_ms = firstAudio !== null && audioDone !== null ? Math.round(audioDone - endAt) : null;
      rec.transcripts = tr; rec.event_types = [...types].sort(); if (tools.length) rec.tools = tools.slice(0, 8);
      if (barge) rec.barge = { cancel_rpc_ms: cancelAt && bargeAt ? Math.round(cancelAt - bargeAt) : null, clear_event_ms: clearedAt && bargeAt ? Math.round(clearedAt - bargeAt) : null };
      delete rec.t0; R.turns.push(rec); persist();
      await sleep(1500);
    }
  } catch (e) { R.run_error = String(e.message || e).slice(0, 200); }
  try { await gw.rpc("talk.session.close", { sessionId: sid, disposition: "abort" }, 10000); } catch { /* the socket close ends it anyway */ }
  return R;
}

const UNH = [];
function persist() { try { result.unhandled = UNH; fs.writeFileSync(path.join(OUT, "gw_results.json"), JSON.stringify(result, null, 1)); } catch { /* best effort */ } }
process.on("unhandledRejection", (e) => { UNH.push(String(e?.message || e).slice(0, 160) + (e?.code ? ` [${e.code}]` : "")); persist(); });
const gw = await gateway();
const result = { gateway: URL_.replace(/\/\/.*@/, "//"), granted_scopes: gw.granted, session_key: SESSION_KEY, variants: [] };
if (!gw.granted.includes("operator.talk")) { result.error = "operator.talk not granted"; console.log(JSON.stringify(result, null, 1)); gw.close(); process.exit(1); }
for (const v of VARIANTS) { await runVariant(gw, v); persist(); }
gw.close();
fs.writeFileSync(path.join(OUT, "gw_results.json"), JSON.stringify(result, null, 1));
console.log(JSON.stringify(result, null, 1));
