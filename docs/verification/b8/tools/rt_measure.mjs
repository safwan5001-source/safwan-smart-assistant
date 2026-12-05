// B8-1 measurement (Platform Realtime API, direct). One-off, read-only with respect to BASHT: touches no gateway, no config, no
// agent session, no memory. The key is read from OPENAI_API_KEY and never printed. Hard cost cap. Output: JSON summary + WAV files.
// Usage: node rt_measure.mjs [outDir]    (needs Node >= 22: global WebSocket; falls back to the `ws` package)
import fs from "node:fs";
import path from "node:path";

const KEY = process.env.OPENAI_API_KEY;
if (!KEY) { console.error("OPENAI_API_KEY is not set"); process.exit(2); }
const OUT = process.argv[2] || "/tmp/b81-out";
const BASE = process.env.RT_BASE || "wss://api.openai.com";
const HTTP = process.env.RT_HTTP || "https://api.openai.com";
const CAP_USD = Number(process.env.RT_CAP_USD || 0.4);                 // hard stop (owner limit is 1.00)
const MODELS = (process.env.RT_MODELS || "gpt-realtime-2.1,gpt-live-1").split(",");
const VOICE = process.env.RT_VOICE || "cedar";
fs.mkdirSync(OUT, { recursive: true });

// conservative (upper-bound) price table, USD per 1M tokens — the real bill is read from the dashboard, this is only a brake
const RATE = { audio_in: 40, audio_out: 80, text_in: 5, text_out: 20 };
let spent = 0;
const RESERVE_USD = Number(process.env.RT_RESERVE_USD || 0.08);          // headroom kept before starting any paid session
const TTS_EST_USD = 0.005;                                                // synthesized test prompt (gpt-4o-mini-tts), conservative
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const now = () => performance.now();

const PERSONA = "أنت باشت، المساعد الصوتي الشخصي لصاحب شركة خدمات بترولية ولوجستية. أجب بالعربية بإيجاز (جملة إلى ثلاث) وبشكل طبيعي، " +
  "وبلهجة المتحدث نفسها (سعودية أو يمنية) دون مبالغة. لا تخترع أرقامًا أو حقائق عن الشركة؛ إن لم تعرف فقل ذلك.";
const CASES = [
  { id: "S3", dialect: "saudi", accent: "natural conversational Saudi (Najdi)", text: "لو سمحت ذكرني بكرة الساعة تسعة ونص أكلم المورد عن سعر الديزل" },
  { id: "S6", dialect: "saudi", accent: "natural conversational Saudi (Najdi)", text: "الحين الوايت واصل الرياض ولا للحين في الطريق؟" },
  { id: "Y3", dialect: "yemeni", accent: "natural conversational Yemeni (Sanaani)", text: "بغيت أعرف كم سعر الديزل اليوم وكم الكمية المتوفرة عندنا في المخزن" },
  { id: "Y5", dialect: "yemeni", accent: "natural conversational Yemeni (Sanaani)", text: "قل للسواق يوقف عند المحطة ويصور لي الحمولة قبل ما يتحرك" },
];
const LONG = { id: "L1", dialect: "saudi", accent: "natural conversational Saudi (Najdi)", text: "اشرح لي بالتفصيل خطوات استلام شحنة ديزل من الميناء حتى وصولها إلى المخزن" };
const INTERRUPT = { id: "I1", dialect: "saudi", accent: "natural conversational Saudi (Najdi)", text: "لحظة لحظة، وقف، أبغى أسألك سؤال ثاني" };

async function tts(c) {
  const f = path.join(OUT, `in_${c.id}.pcm`);
  if (fs.existsSync(f)) return fs.readFileSync(f);
  const r = await fetch(`${HTTP}/v1/audio/speech`, {
    method: "POST", headers: { Authorization: `Bearer ${KEY}`, "Content-Type": "application/json" },
    body: JSON.stringify({ model: "gpt-4o-mini-tts", voice: "cedar", input: c.text, response_format: "pcm",
      instructions: `Speak Arabic in a ${c.accent} accent, like a person talking on a voice note. Normal pace.` }),
  });
  if (!r.ok) throw new Error(`tts ${r.status}`);
  const b = Buffer.from(await r.arrayBuffer()); spent += TTS_EST_USD;
  fs.writeFileSync(f, b);
  return b;
}
const wav = (pcm) => {
  const h = Buffer.alloc(44);
  h.write("RIFF", 0); h.writeUInt32LE(36 + pcm.length, 4); h.write("WAVEfmt ", 8); h.writeUInt32LE(16, 16); h.writeUInt16LE(1, 20);
  h.writeUInt16LE(1, 22); h.writeUInt32LE(24000, 24); h.writeUInt32LE(48000, 28); h.writeUInt16LE(2, 32); h.writeUInt16LE(16, 34);
  h.write("data", 36); h.writeUInt32LE(pcm.length, 40);
  return Buffer.concat([h, pcm]);
};
const costOf = (u) => {
  if (!u) return 0;
  const i = u.input_token_details || {}, o = u.output_token_details || {};
  const ia = i.audio_tokens || 0, it = i.text_tokens ?? Math.max(0, (u.input_tokens || 0) - ia);
  const oa = o.audio_tokens || 0, ot = o.text_tokens ?? Math.max(0, (u.output_tokens || 0) - oa);
  return (ia * RATE.audio_in + it * RATE.text_in + oa * RATE.audio_out + ot * RATE.text_out) / 1e6;
};

async function openWs(model) {
  const url = `${BASE}/v1/realtime?model=${encodeURIComponent(model)}`;
  // the subprotocol carries the key (the same mechanism browsers use); it is never logged
  const protos = ["realtime", `openai-insecure-api-key.${KEY}`];
  let WS = globalThis.WebSocket;
  if (!WS) WS = (await import("ws")).default;
  const ws = new WS(url, protos);
  const q = []; let waiter = null; let closed = false;
  const push = (m) => { q.push(m); waiter?.(); };
  ws.addEventListener ? ws.addEventListener("message", (e) => push(JSON.parse(typeof e.data === "string" ? e.data : e.data.toString())))
                      : ws.on("message", (d) => push(JSON.parse(d.toString())));
  const onClose = () => { closed = true; waiter?.(); };
  ws.addEventListener ? ws.addEventListener("close", onClose) : ws.on("close", onClose);
  await new Promise((res, rej) => {
    const ok = () => res(); const bad = (e) => rej(new Error("ws error " + (e?.message || "")));
    ws.addEventListener ? (ws.addEventListener("open", ok), ws.addEventListener("error", bad)) : (ws.on("open", ok), ws.on("error", bad));
    setTimeout(() => rej(new Error("ws open timeout")), 30000);
  });
  return {
    send: (o) => ws.send(JSON.stringify(o)),
    next: async (ms) => {
      if (!q.length && !closed) await Promise.race([new Promise((r) => (waiter = r)), sleep(ms)]);
      waiter = null; return q.shift() ?? null;
    },
    close: () => { try { ws.close(); } catch { /* done */ } },
    get closed() { return closed; },
  };
}

async function oneSession(args) {                                           // always close the socket, even when synthesis or any step throws
  const h = {};
  try { return await oneSessionImpl(args, h); }
  finally { if (h.w) h.w.close(); }
}
async function oneSessionImpl({ tag, model, c, barge }, h) {
  let sentS = 0, recvS = 0;                                                // audio seconds sent / received: in-flight cost accounting
  const res = { tag, model, voice: VOICE, case: c.id, dialect: c.dialect, ref: c.text };
  const t0 = now();
  const w = await openWs(model); h.w = w;
  res.connect_ms = Math.round(now() - t0);
  const sessionCfg = { type: "realtime", model, instructions: PERSONA, audio: {
    input: { format: { type: "audio/pcm", rate: 24000 }, transcription: { model: "gpt-4o-transcribe" },
      turn_detection: { type: "server_vad", silence_duration_ms: 400, interrupt_response: true, create_response: true } },
    output: { format: { type: "audio/pcm", rate: 24000 }, voice: VOICE } } };
  // wait for session.created, then configure
  for (let i = 0; i < 100; i++) { const m = await w.next(500); if (m?.type === "session.created") break; if (w.closed) break; }
  w.send({ type: "session.update", session: sessionCfg });
  const inPcm = await tts(c), silence = Buffer.alloc(48000 * 2);          // 2 s of silence closes the user turn
  const chunk = 4800;                                                       // 100 ms @ 24 kHz mono 16-bit
  const out = []; const outTimes = []; let firstAudio = null, speechEnd = null, bargeStart = null, speechStartedAfterBarge = null,
    cancelledAt = null, secondFirstAudio = null, interruptEnd = null, responses = 0, usage = [], tUser = [], tAsst = [], errors = [];
  // in-flight estimate: the larger of the audio-seconds estimate and the reported usage (usage only arrives at response.done)
  const sessCost = () => Math.max(sentS / 60 * 0.03 + recvS / 60 * 0.12, usage.reduce((a, u) => a + costOf(u), 0));
  const sendAudio = async (buf, mark) => {
    for (let o = 0; o < buf.length; o += chunk) {
      sentS += Math.min(chunk, buf.length - o) / 48000;
      w.send({ type: "input_audio_buffer.append", audio: buf.subarray(o, o + chunk).toString("base64") });
      if (mark && o + chunk >= buf.length) mark();
      await sleep(100);
    }
  };
  let failed = false;
  const feeder = (async () => {
    await sleep(500);
    await sendAudio(inPcm, () => { speechEnd = now(); });
    await sendAudio(silence, null);
  })().catch((e) => { errors.push("feeder: " + String(e?.message || e).slice(0, 160)); failed = true; });
  let over = false;
  const bargeTask = barge ? (async () => {
    while (firstAudio === null && !over) await sleep(50);
    if (over) return;
    await sleep(1500);
    if (over) return;
    bargeStart = now();
    await sendAudio(await tts(INTERRUPT), () => { interruptEnd = now(); });
    await sendAudio(silence, null);
  })().catch((e) => { errors.push("barge: " + String(e?.message || e).slice(0, 160)); failed = true; }) : null;
  const deadline = now() + (barge ? 40000 : 25000);
  let settled = false;
  while (now() < deadline && !settled && !failed && !w.closed) {
    if (spent + sessCost() > CAP_USD) { errors.push("cost cap reached"); break; }
    const m = await w.next(500);
    if (!m) continue;
    const t = m.type || "";
    if (/audio\.delta$/.test(t) && /output/.test(t)) {
      const b = Buffer.from(m.delta, "base64"); out.push(b); outTimes.push(now()); recvS += b.length / 48000;
      if (firstAudio === null) firstAudio = now();
      else if (barge && cancelledAt !== null && secondFirstAudio === null) secondFirstAudio = now();
    } else if (t === "input_audio_buffer.speech_started" && bargeStart && speechStartedAfterBarge === null) speechStartedAfterBarge = now();
    else if (t === "conversation.item.input_audio_transcription.completed") tUser.push(m.transcript);
    else if (/audio_transcript\.done$/.test(t)) tAsst.push(m.transcript);
    else if (t === "response.done") {
      responses++;
      const r = m.response || {};
      if (r.usage) usage.push(r.usage);
      if (r.status === "cancelled" && cancelledAt === null) cancelledAt = now();
      if (!barge || responses >= 2) settled = true;     // a barge-in run waits for the interrupting turn's own answer
    } else if (t === "error") errors.push(String(m.error?.message || "").slice(0, 160));
  }
  over = true;
  w.close();
  spent += sessCost();                                                     // charge the session (TTS prompts were charged when synthesized)
  await Promise.race([Promise.allSettled([feeder, bargeTask]), sleep(3000)]);
  const pcm = Buffer.concat(out);
  if (pcm.length) fs.writeFileSync(path.join(OUT, `${tag}.wav`), wav(pcm));
  const ms = (a, b) => (a != null && b != null ? Math.round(a - b) : null);
  res.ttfa_from_speech_end_ms = ms(firstAudio, speechEnd);                   // what the owner feels: end of speech → first sound
  res.out_audio_s = +(pcm.length / 48000).toFixed(2);
  res.user_transcripts = tUser; res.assistant_transcripts = tAsst; res.responses = responses;
  if (barge) res.barge = { speech_started_after_ms: ms(speechStartedAfterBarge, bargeStart), cancelled_after_ms: ms(cancelledAt, bargeStart),
    audio_ms_received_after_barge_start: Math.round(out.filter((_, i) => outTimes[i] > bargeStart).reduce((a, b) => a + b.length / 48, 0)),
    second_first_audio_after_interrupt_end_ms: ms(secondFirstAudio, interruptEnd) };
  res.usage = usage; res.est_cost_usd = +usage.reduce((a, u) => a + costOf(u), 0).toFixed(4);
  if (errors.length) res.errors = errors;
  return res;
}

const results = [];
const save = () => { fs.writeFileSync(path.join(OUT, "results.json"), JSON.stringify(results, null, 1)); console.error(`[progress] ${results.length} sessions, est $${spent.toFixed(3)}`); };
for (const model of MODELS) {
  for (const c of CASES) {
    if (spent + RESERVE_USD > CAP_USD) break;
    try { results.push(await oneSession({ tag: `${model}_${VOICE}_${c.id}`, model, c, barge: false })); }
    catch (e) { results.push({ tag: `${model}_${c.id}`, model, error: String(e.message || e).slice(0, 200) }); }
    save();
  }
  if (spent + RESERVE_USD <= CAP_USD) {
    try { results.push(await oneSession({ tag: `${model}_${VOICE}_barge`, model, c: LONG, barge: true })); }
    catch (e) { results.push({ tag: `${model}_barge`, model, error: String(e.message || e).slice(0, 200) }); }
    save();
  }
}
fs.writeFileSync(path.join(OUT, "results.json"), JSON.stringify(results, null, 1));
console.log(JSON.stringify({ spent_estimate_usd: +spent.toFixed(4), cap_usd: CAP_USD, out_dir: OUT, results }));
