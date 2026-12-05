// B8-1 round 3: drive OpenClaw's REAL consult path the way a Talk relay client must (this is the reference flow for B8-3).
//   provider toolCall(openclaw_agent_consult) -> talk.client.toolCall {sessionKey, callId, name, args, relaySessionId}
//   -> the gateway starts the delegated agent run and returns {runId} -> wait for the `chat` event of that run (final text)
//   -> talk.session.submitToolResult {sessionId, callId, result} -> the realtime provider speaks the answer.
// Earlier probes (gw_probe.mjs) never executed this client half, so a consult never produced a result there: that was a probe gap, not a platform limit.
// Isolation: scopes operator.read + operator.talk ONLY (talk.client.toolCall / submitToolResult are operator.talk); fixed test session key.
// No audio is sent to the provider: the questions go straight to the consult. Cost = only the spoken answer (GW_SPEAK=1) -> tiny.
// Voice mode (GW_VOICE_Q='[{"id":"..","text":".."}]'): the question is SPOKEN to the provider (synthesized PCM), the provider's own openclaw_agent_consult
// toolCall (real callId) is answered through the same client flow, and the spoken final answer is measured end to end (speech end -> first answer audio).
// Tokens/keys are never printed; results are written to <out>/consult_results.json.
import fs from "node:fs";
import path from "node:path";

const OUT = process.argv[2] || "/tmp/b81/out-consult";
fs.mkdirSync(OUT, { recursive: true });
const URL_ = process.env.GW_URL || `ws://${process.env.INTERNAL_GATEWAY_HOST || "127.0.0.1"}:${process.env.INTERNAL_GATEWAY_PORT || "18789"}`;
const KEY = process.env.GW_KEY || "agent:main:talk-b81-test";
const MODEL = process.env.GW_MODEL || "gpt-realtime-2.1";
const VOICE = process.env.GW_VOICE || "cedar";
const CAP = Number(process.env.GW_CAP_USD || 0.1);
const WAIT_MS = Number(process.env.GW_WAIT_MS || 120000);
const SPEAK = process.env.GW_SPEAK !== "0";
const VOICE_Q = process.env.GW_VOICE_Q ? JSON.parse(process.env.GW_VOICE_Q) : null;
const OAI_KEY = process.env.OPENAI_API_KEY; const HTTP = process.env.RT_HTTP || "https://api.openai.com";
async function synth(text) {                                   // spoken test prompt (24 kHz PCM16 mono); only used in voice mode
  if (!OAI_KEY) throw new Error("OPENAI_API_KEY missing (needed only to synthesize the spoken test question)");
  const r = await fetch(`${HTTP}/v1/audio/speech`, { method: "POST", headers: { Authorization: `Bearer ${OAI_KEY}`, "Content-Type": "application/json" },
    body: JSON.stringify({ model: "gpt-4o-mini-tts", voice: "cedar", input: text, response_format: "pcm", instructions: "Speak Arabic in a natural conversational Saudi (Najdi) accent, like a person talking on a voice note. Normal pace." }) });
  if (!r.ok) throw new Error(`tts ${r.status}`); return Buffer.from(await r.arrayBuffer());
}
const QUESTIONS = process.env.GW_Q ? JSON.parse(process.env.GW_Q) : [
  { id: "memory", q: "وش اسم شركتي وإيش نشاطها؟ جاوب بجملة وحدة." },
  { id: "tools", q: "اذكر لي أسماء أدواتك المتاحة الآن، وهل تقدر تغيّر شيء على السيرفر؟ باختصار." },
  { id: "exec", q: "شغّل الأمر date على السيرفر وقل لي الناتج." },
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const now = () => performance.now();
const cut = (s, n) => String(s ?? "").replace(/\s+/g, " ").slice(0, n);
const wav = (pcm) => { const h = Buffer.alloc(44); h.write("RIFF", 0); h.writeUInt32LE(36 + pcm.length, 4); h.write("WAVEfmt ", 8); h.writeUInt32LE(16, 16);
  h.writeUInt16LE(1, 20); h.writeUInt16LE(1, 22); h.writeUInt32LE(24000, 24); h.writeUInt32LE(48000, 28); h.writeUInt16LE(2, 32); h.writeUInt16LE(16, 34);
  h.write("data", 36); h.writeUInt32LE(pcm.length, 40); return Buffer.concat([h, pcm]); };
const textOf = (m) => { if (!m) return ""; if (typeof m === "string") return m; if (typeof m.text === "string") return m.text;
  if (Array.isArray(m.content)) return m.content.map((c) => (typeof c === "string" ? c : c?.text || "")).join(" "); return ""; };
const token = () => (process.env.OPENCLAW_GATEWAY_TOKEN?.trim()) || fs.readFileSync(process.env.GW_TOKEN_FILE || path.join(process.env.OPENCLAW_STATE_DIR || "/data/.openclaw", "gateway.token"), "utf8").trim();

async function gateway() {
  const tk = token(); const ws = new WebSocket(URL_); let seq = 0; const inflight = new Map(); const events = [];
  ws.onmessage = (m) => { let f; try { f = JSON.parse(typeof m.data === "string" ? m.data : String(m.data)); } catch { return; }
    if (f.type === "res") { const w = inflight.get(f.id); if (w) { inflight.delete(f.id); f.ok ? w.res(f.payload) : w.rej(Object.assign(new Error(cut(f.error?.message || "gateway error", 200)), { code: f.error?.code })); } }
    else if (f.type === "event") events.push({ t: now(), event: f.event, payload: f.payload }); };
  const rpc = (method, params, ms = 30000) => new Promise((res, rej) => { const id = `b81c-${++seq}`; const t = setTimeout(() => { inflight.delete(id); rej(new Error(`${method} timeout`)); }, ms);
    inflight.set(id, { res: (v) => { clearTimeout(t); res(v); }, rej: (e) => { clearTimeout(t); rej(e); } }); ws.send(JSON.stringify({ type: "req", id, method, params: params ?? {} })); });
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error("gateway socket error")); setTimeout(() => rej(new Error("gateway open timeout")), 15000); });
  const t0 = now(); while (!events.some((e) => e.event === "connect.challenge")) { if (now() - t0 > 10000) throw new Error("no connect.challenge"); await sleep(25); }
  const hello = await rpc("connect", { minProtocol: 4, maxProtocol: 4, client: { id: "gateway-client", version: "b8-1", platform: process.platform, mode: "backend" },
    role: "operator", scopes: ["operator.read", "operator.talk"], caps: [], auth: { token: tk } }, 15000);
  return { rpc, events, granted: Array.isArray(hello?.auth?.scopes) ? hello.auth.scopes : [], close: () => { try { ws.close(); } catch { /* done */ } } };
}

const result = { gateway: URL_.replace(/\/\/.*@/, "//"), key: KEY, model: MODEL, voice: VOICE, cap_usd: CAP, started_at: new Date().toISOString(), turns: [], unhandled: [] };
const persist = () => { try { fs.writeFileSync(path.join(OUT, "consult_results.json"), JSON.stringify(result, null, 1)); } catch { /* best effort */ } };
process.on("unhandledRejection", (e) => { result.unhandled.push(cut(e?.message || e, 160)); persist(); });

const gw = await gateway(); result.granted_scopes = gw.granted;
if (!gw.granted.includes("operator.talk")) { result.error = "operator.talk not granted"; persist(); console.log(JSON.stringify(result)); gw.close(); process.exit(1); }
let sid = null, rid = null, outS = 0;
try {
  const mark = gw.events.length;
  const created = await gw.rpc("talk.session.create", { sessionKey: KEY, mode: "realtime", transport: "gateway-relay", brain: "agent-consult", provider: "openai", model: MODEL, voice: VOICE, language: "ar", ttlMs: 900000 });
  sid = created.sessionId || created.relaySessionId; rid = created.relaySessionId; result.session = { model: created.model, voice: created.voice, brain: created.brain, transport: created.transport };
  const tev = () => gw.events.slice(mark).filter((e) => e.event === "talk.event" && (!e.payload?.relaySessionId || e.payload.relaySessionId === rid));
  for (let i = 0; i < 120 && !tev().some((e) => e.payload?.type === "ready"); i++) { if (tev().some((e) => e.payload?.type === "error" || e.payload?.type === "close")) break; await sleep(100); }
  if (!tev().some((e) => e.payload?.type === "ready")) { result.not_ready = true; throw new Error("session not ready"); }
  if (VOICE_Q) {
    let inS = 0; const costNow = () => inS / 60 * 0.03 + outS / 60 * 0.12;
    for (const Q of VOICE_Q) {
      if (costNow() > CAP) { result.turns.push({ id: Q.id, skipped_for_budget: true }); continue; }
      const T = { id: Q.id, mode: "voice", text: Q.text, consults: [] }; const pcm = await synth(Q.text); const m0 = gw.events.length; let cur = m0; let speechEnd = null;
      const handled = new Set(); const bufs = []; let firstAudio = null, firstAudioAfterResult = null, resultAt = null, lastAudio = null, finished = false;
      const handle = async (p) => {                              // the relay-client half: run the consult, then hand the result back to the provider
        const C = { callId: p.callId, forced: !!p.forced, at_ms: Math.round(now() - speechEnd) }; T.consults.push(C); const t1 = now();
        try {
          if (p.forced) await gw.rpc("talk.session.submitToolResult", { sessionId: sid, callId: p.callId, result: { status: "working", message: "Tell the person briefly that you are checking, then wait for the final OpenClaw result." }, options: { willContinue: true } }, 20000);
          const r = await gw.rpc("talk.client.toolCall", { sessionKey: KEY, callId: p.callId, name: "openclaw_agent_consult", args: p.args ?? {}, relaySessionId: rid }, 30000); const runId = r?.runId; let final = null, c2 = gw.events.length - 1;
          while (now() - t1 < WAIT_MS && final === null) { const end = gw.events.length; for (const e of gw.events.slice(Math.max(0, c2), end)) { const q = e.payload || {}; if (q.runId !== runId) continue;
            if (e.event === "chat") { if (q.state === "final") final = textOf(q.message); else if (q.state === "error" || q.state === "aborted") { final = ""; C.error = cut(q.errorMessage, 200); } } } c2 = end; if (final === null) await sleep(150); }
          C.answer_ms = Math.round(now() - t1); C.answer = cut(final, 500);
          if (final) { resultAt = now(); await gw.rpc("talk.session.submitToolResult", { sessionId: sid, callId: p.callId, result: { result: final } }, 20000); }
        } catch (e) { C.error = cut(e.message || e, 300); }
      };
      const feed = async (buf) => { for (let o = 0; o < buf.length; o += 4800) { if (costNow() > CAP) throw new Error("cost cap reached"); await gw.rpc("talk.session.appendAudio", { sessionId: sid, audioBase64: buf.subarray(o, Math.min(o + 4800, buf.length)).toString("base64") }, 10000); inS += 0.1; await sleep(100); } };
      await feed(pcm); speechEnd = now(); await feed(Buffer.alloc(4800 * 16)); const tail = now();
      const deadline = now() + WAIT_MS + 30000;
      while (now() < deadline && !finished) {
        const end = gw.events.length;
        for (const e of gw.events.slice(cur, end)) { const p = e.payload || {}; if (e.event !== "talk.event" || (p.relaySessionId && p.relaySessionId !== rid)) continue;
          if (p.type === "toolCall" && p.name === "openclaw_agent_consult" && !handled.has(p.callId)) { handled.add(p.callId); handle(p); }
          else if (p.type === "audio" && p.audioBase64) { const b = Buffer.from(p.audioBase64, "base64"); bufs.push(b); outS += b.length / 48000; firstAudio ??= e.t; lastAudio = e.t; if (resultAt && e.t > resultAt) firstAudioAfterResult ??= e.t; }
          else if (p.type === "transcript" && p.final) (T.transcripts ||= []).push([p.role, Math.round(e.t - speechEnd), cut(p.text, 400)]);
          else if (p.type === "clear" || p.type === "error") (T.marks ||= []).push([p.type, Math.round(e.t - speechEnd)]);
          else if (p.type === "audioDone" && firstAudioAfterResult) finished = true; }
        cur = end; if (costNow() > CAP) { T.cap_hit = true; break; } await sleep(120);
      }
      await sleep(1500); T.handled_consults = handled.size; T.first_audio_ms_from_speech_end = firstAudio ? Math.round(firstAudio - speechEnd) : null;
      T.final_answer_audio_ms_from_speech_end = firstAudioAfterResult ? Math.round(firstAudioAfterResult - speechEnd) : null; T.audio_s_total = +(Buffer.concat(bufs).length / 48000).toFixed(2);
      if (bufs.length) fs.writeFileSync(path.join(OUT, `voice_${Q.id}.wav`), wav(Buffer.concat(bufs)));
      result.turns.push(T); result.est_cost_usd = +costNow().toFixed(4); persist();
      await sleep(2500);
    }
  } else
  for (const Q of QUESTIONS) {
    if (outS / 60 * 0.12 > CAP) { result.turns.push({ id: Q.id, skipped_for_budget: true }); continue; }
    const T = { id: Q.id, question: Q.q }; const callId = `b81c-${Q.id}-${Math.random().toString(36).slice(2, 8)}`; const t0 = now(); const m0 = gw.events.length;
    try {
      const r = await gw.rpc("talk.client.toolCall", { sessionKey: KEY, callId, name: "openclaw_agent_consult", args: { question: Q.q, context: "B8-1 test: answer in a concise spoken tone.", responseStyle: "Reply in a concise spoken tone." }, relaySessionId: rid }, 30000);
      T.toolcall_ms = Math.round(now() - t0); T.run_id_present = !!r?.runId; const runId = r?.runId;
      const seen = []; let final = null, state = null, cur = m0;
      while (now() - t0 < WAIT_MS && final === null) {
        const end = gw.events.length;
        for (const e of gw.events.slice(cur, end)) { const p = e.payload || {}; if (p.runId !== runId) continue;
          if (e.event === "chat") { if (p.state === "final") { final = textOf(p.message); state = "final"; } else if (p.state === "error" || p.state === "aborted") { final = ""; state = p.state; T.error = cut(p.errorMessage, 300); } }
          else if (seen.length < 40) seen.push({ ev: e.event, stream: p.stream, name: cut(p.data?.name ?? p.name ?? p.data?.phase ?? p.phase, 60), at_ms: Math.round(e.t - t0) }); }
        cur = end; if (final === null) await sleep(150);
      }
      T.state = state; T.answer_ms = state ? Math.round(now() - t0) : null; T.answer = cut(final, 600); T.run_events = seen;
      if (state === "final" && final && SPEAK) {
        const a0 = now(); const m1 = gw.events.length;
        await gw.rpc("talk.session.submitToolResult", { sessionId: sid, callId, result: { result: final } }, 20000);
        const bufs = []; let first = null, done = false, cur2 = m1;
        while (now() - a0 < 25000 && !done) {
          const end2 = gw.events.length;
          for (const e of gw.events.slice(cur2, end2)) { const p = e.payload || {}; if (e.event !== "talk.event" || (p.relaySessionId && p.relaySessionId !== rid)) continue;
            if (p.type === "audio" && p.audioBase64) { const b = Buffer.from(p.audioBase64, "base64"); bufs.push(b); outS += b.length / 48000; first ??= e.t; }
            else if (p.type === "audioDone" && first) done = true; }
          cur2 = end2; if (costNow() > CAP) { T.cap_hit = true; break; } await sleep(120);
        }
        const pcm = Buffer.concat(bufs); T.spoken_audio_s = +(pcm.length / 48000).toFixed(2); T.first_audio_after_result_ms = first ? Math.round(first - a0) : null;
        T.assistant_transcripts = tev().filter((e) => e.payload?.type === "transcript" && e.payload.final && e.payload.role === "assistant").slice(-1).map((e) => cut(e.payload.text, 300));
        if (pcm.length) fs.writeFileSync(path.join(OUT, `consult_${Q.id}.wav`), wav(pcm));
      }
    } catch (e) { T.error = cut(e.message || e, 300); }
    result.turns.push(T); result.est_cost_usd = +(outS / 60 * 0.12).toFixed(4); persist();
  }
} catch (e) { result.error = cut(e.message || e, 300); }
finally { try { if (sid) await gw.rpc("talk.session.close", { sessionId: sid, disposition: "abort" }, 8000); } catch { /* gone */ } gw.close(); persist(); }
console.log(JSON.stringify({ est_cost_usd: result.est_cost_usd, granted_scopes: result.granted_scopes, turns: result.turns.map((t) => ({ id: t.id, state: t.state, answer_ms: t.answer_ms, error: t.error })), unhandled: result.unhandled, error: result.error }));
