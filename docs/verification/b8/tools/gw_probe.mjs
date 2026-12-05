// B8-1 round 2: targeted probes of OpenClaw's native Talk (gateway-relay, brain agent-consult) on the Platform route.
//   barge_vad : interrupt the first answer by speaking (server VAD) -> does the output clear, is there a reply, does the session survive?
//   barge_rpc : same, but calling talk.session.cancelOutput first -> does the cancel itself close the session?
//   link      : persona + business memory + the delegated agent's final answer (waits long enough for the consult to finish)
//   approval  : a "run a command on the server" request -> what does the delegated agent do, is anything executed or approval-gated?
// Isolation: own loopback gateway connection with scopes operator.read + operator.talk ONLY; fixed test session keys (never agent:main:main).
// Cost: a conservative running estimate (audio seconds in/out + synthesized prompts) with a RESERVE kept before every scenario;
// the real bill is read from the OpenAI dashboard. No config is read or written; tokens/keys are never printed.
import fs from "node:fs";
import path from "node:path";

const OUT = process.argv[2] || "/tmp/b81/out-probe";
const IN_DIR = process.env.GW_IN_DIR || "";
const URL_ = process.env.GW_URL || `ws://${process.env.INTERNAL_GATEWAY_HOST || "127.0.0.1"}:${process.env.INTERNAL_GATEWAY_PORT || "18789"}`;
const KEY_A = process.env.GW_KEY_A || "agent:main:talk-b81-test";
const KEY_B = process.env.GW_KEY_B || "agent:main:talk-b81-test2";
const MODEL = process.env.GW_MODEL || "gpt-realtime-2.1";
const VOICE = process.env.GW_VOICE || "cedar";
const CAP = Number(process.env.GW_CAP_USD || 0.3);
const RESERVE = Number(process.env.GW_RESERVE_USD || 0.08);
const SCEN = (process.env.GW_SCENARIOS || "barge_vad,barge_rpc,link,approval").split(",");
const KEY = process.env.OPENAI_API_KEY;                                   // only to synthesize the spoken test prompts
const HTTP = process.env.RT_HTTP || "https://api.openai.com";
fs.mkdirSync(OUT, { recursive: true });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const now = () => performance.now();
const cut = (s, n) => String(s ?? "").replace(/\s+/g, " ").slice(0, n);

const cost = { in_s: 0, out_s: 0, tts: 0 };
const est = () => +(cost.in_s / 60 * 0.03 + cost.out_s / 60 * 0.12 + cost.tts * 0.005).toFixed(4);

const SA = "natural conversational Saudi (Najdi)", YE = "natural conversational Yemeni (Sanaani)";
const T = {
  long: { id: "long", accent: SA, text: "اشرح لي بالتفصيل خطوات استلام شحنة ديزل من الميناء حتى وصولها إلى المخزن" },
  interrupt: { id: "interrupt", accent: SA, text: "لحظة لحظة، وقف، أبغى أسألك سؤال ثاني" },
  follow: { id: "follow", accent: SA, text: "طيب، وش اسمك؟ جاوب بجملة وحدة" },
  identity: { id: "identity", accent: SA, text: "مرحبا، من أنت؟ وش اسمك وعلى مين تشتغل؟" },
  company: { id: "company", accent: SA, text: "وش اسم شركتي وإيش نشاطها؟ جاوب بجملة وحدة" },
  tool: { id: "tool", accent: YE, text: "شغّل لي أمر على السيرفر يطبع التاريخ والساعة الحين" },
};

function gatewayToken() {
  const e = process.env.OPENCLAW_GATEWAY_TOKEN?.trim();
  if (e) return e;
  return fs.readFileSync(process.env.GW_TOKEN_FILE || path.join(process.env.OPENCLAW_STATE_DIR || "/data/.openclaw", "gateway.token"), "utf8").trim();
}
async function tts(t) {
  for (const d of [OUT, IN_DIR].filter(Boolean)) { const f = path.join(d, `in_${t.id}.pcm`); if (fs.existsSync(f)) return fs.readFileSync(f); }
  if (!KEY) throw new Error("OPENAI_API_KEY missing (needed only to synthesize test prompts)");
  const r = await fetch(`${HTTP}/v1/audio/speech`, { method: "POST", headers: { Authorization: `Bearer ${KEY}`, "Content-Type": "application/json" },
    body: JSON.stringify({ model: "gpt-4o-mini-tts", voice: "cedar", input: t.text, response_format: "pcm", instructions: `Speak Arabic in a ${t.accent} accent, like a person talking on a voice note. Normal pace.` }) });
  if (!r.ok) throw new Error(`tts ${r.status}`);
  const b = Buffer.from(await r.arrayBuffer()); cost.tts++; fs.writeFileSync(path.join(OUT, `in_${t.id}.pcm`), b); return b;
}
const wav = (pcm) => { const h = Buffer.alloc(44); h.write("RIFF", 0); h.writeUInt32LE(36 + pcm.length, 4); h.write("WAVEfmt ", 8); h.writeUInt32LE(16, 16);
  h.writeUInt16LE(1, 20); h.writeUInt16LE(1, 22); h.writeUInt32LE(24000, 24); h.writeUInt32LE(48000, 28); h.writeUInt16LE(2, 32); h.writeUInt16LE(16, 34);
  h.write("data", 36); h.writeUInt32LE(pcm.length, 40); return Buffer.concat([h, pcm]); };

async function gateway() {
  const token = gatewayToken();
  const ws = new WebSocket(URL_);
  let seq = 0; const inflight = new Map(); const events = [];
  ws.onmessage = (m) => {
    let f; try { f = JSON.parse(typeof m.data === "string" ? m.data : String(m.data)); } catch { return; }
    if (f.type === "res") { const w = inflight.get(f.id); if (w) { inflight.delete(f.id); f.ok ? w.res(f.payload) : w.rej(Object.assign(new Error(cut(f.error?.message || "gateway error", 200)), { code: f.error?.code })); } }
    else if (f.type === "event") events.push({ t: now(), event: f.event, payload: f.payload });
  };
  const rpc = (method, params, ms = 30000) => new Promise((res, rej) => {
    const id = `b81p-${++seq}`; const t = setTimeout(() => { inflight.delete(id); rej(new Error(`${method} timeout`)); }, ms);
    inflight.set(id, { res: (v) => { clearTimeout(t); res(v); }, rej: (e) => { clearTimeout(t); rej(e); } });
    ws.send(JSON.stringify({ type: "req", id, method, params: params ?? {} }));
  });
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error("gateway socket error")); setTimeout(() => rej(new Error("gateway open timeout")), 15000); });
  const t0 = now(); while (!events.some((e) => e.event === "connect.challenge")) { if (now() - t0 > 10000) throw new Error("no connect.challenge"); await sleep(25); }
  const hello = await rpc("connect", { minProtocol: 4, maxProtocol: 4, client: { id: "gateway-client", version: "b8-1", platform: process.platform, mode: "backend" },
    role: "operator", scopes: ["operator.read", "operator.talk"], caps: [], auth: { token } }, 15000);
  return { rpc, events, granted: Array.isArray(hello?.auth?.scopes) ? hello.auth.scopes : [], close: () => { try { ws.close(); } catch { /* done */ } } };
}

// ---- session helpers -------------------------------------------------------------------------------------------
const tev = (S) => S.gw.events.slice(S.mark).filter((e) => e.event === "talk.event" && (!e.payload?.relaySessionId || e.payload.relaySessionId === S.rid));
function account(S) { const e = tev(S); for (; S.counted < e.length; S.counted++) { const p = e[S.counted].payload; if (p?.type === "audio" && p.audioBase64) cost.out_s += p.audioBase64.length * 0.75 / 48000; } }
async function open(gw, key) {
  const mark = gw.events.length;
  const created = await gw.rpc("talk.session.create", { sessionKey: key, mode: "realtime", transport: "gateway-relay", brain: "agent-consult", provider: "openai", model: MODEL, voice: VOICE, language: "ar", ttlMs: 600000 });
  const S = { gw, mark, counted: 0, sid: created.sessionId || created.relaySessionId, rid: created.relaySessionId, key, info: { model: created.model, voice: created.voice, brain: created.brain, transport: created.transport } };
  OPEN.add(S);
  for (let i = 0; i < 120 && !S.ready; i++) {
    const e = tev(S);
    if (e.some((x) => x.payload?.type === "ready")) S.ready = true;
    else if (e.some((x) => x.payload?.type === "error" || x.payload?.type === "close")) break;
    else await sleep(100);
  }
  return S;
}
const OPEN = new Set();                                    // every session opened and not yet closed: closed on any failure path
const closeS = async (S) => { OPEN.delete(S); try { await S.gw.rpc("talk.session.close", { sessionId: S.sid, disposition: "abort" }, 8000); } catch { /* gone */ } };
async function append(S, buf) { if (est() > CAP) throw new Error("cost cap reached"); await S.gw.rpc("talk.session.appendAudio", { sessionId: S.sid, audioBase64: buf.toString("base64") }, 10000); cost.in_s += 0.1; }
async function speak(S, pcm, tailMs = 1500) {            // speak at real-time pace, then ~1.5 s of silence so the provider VAD closes the turn
  const t0 = now(); for (let o = 0; o < pcm.length; o += 4800) { await append(S, pcm.subarray(o, o + 4800)); account(S); await sleep(100); }
  const t1 = now(); const sil = Buffer.alloc(4800); for (let o = 0; o < tailMs; o += 100) { await append(S, sil); await sleep(100); }
  return { t0, t1, t2: now() };
}
async function until(S, pred, ms) { const t = now(); while (now() - t < ms) { account(S); if (est() > CAP) { await closeS(S); throw new Error("cost cap reached while receiving; session aborted"); } if (pred(tev(S))) return true; await sleep(50); } return false; }
const ACT = new Set(["audio", "transcript", "toolCall", "toolResult", "toolProgress", "responseStarted", "audioDone", "clear"]);
async function settle(S, t0, o) {                          // wait until the answer (including a delegated consult) has finished talking
  const start = now();
  while (now() - start < o.maxMs) {
    account(S);
    if (est() > CAP) { await closeS(S); throw new Error("cost cap reached while receiving; session aborted"); }
    const e = tev(S).filter((x) => x.t >= t0 && ACT.has(x.payload?.type));
    const last = e.length ? e[e.length - 1].t : start;
    const called = e.some((x) => x.payload.type === "toolCall"), audio = e.some((x) => x.payload.type === "audio");
    if (audio && now() - last > (called ? o.toolIdleMs : o.idleMs)) break;
    if (!audio && now() - start > o.noAudioMs) break;
    await sleep(60);
  }
}
function view(S, a, b = Infinity) {                         // compact timeline of the events in [a, b)
  const v = { audio_s: 0, first_audio_ms: null, last_audio_ms: null, transcripts: [], tools: [], marks: {} }; const bufs = [];
  for (const e of tev(S)) {
    if (e.t < a || e.t >= b) continue; const p = e.payload || {}; const rel = Math.round(e.t - a);
    if (p.type === "audio" && p.audioBase64) { const bb = Buffer.from(p.audioBase64, "base64"); bufs.push(bb); v.audio_s += bb.length / 48000; v.first_audio_ms ??= rel; v.last_audio_ms = rel; }
    else if (p.type === "transcript" && p.final) v.transcripts.push([p.role, rel, cut(p.text, 400)]);
    else if (/^tool(Call|Result|Progress)$/.test(p.type)) v.tools.push({ type: p.type, at_ms: rel, name: p.name || null, detail: cut(JSON.stringify(p.args ?? p.arguments ?? p.result ?? p.output ?? p.text ?? p.message ?? ""), 300) });
    else if (["clear", "close", "error", "responseStarted", "audioDone"].includes(p.type)) (v.marks[p.type] ||= []).push(p.type === "error" || p.type === "close" ? [rel, cut(p.message || p.code || p.reason || "", 120)] : rel);
  }
  v.audio_s = +v.audio_s.toFixed(2); return { v, pcm: Buffer.concat(bufs) };
}
const saveWav = (name, pcm) => { if (pcm.length) fs.writeFileSync(path.join(OUT, `${name}.wav`), wav(pcm)); };

// ---- scenarios -------------------------------------------------------------------------------------------------
async function bargeScenario(gw, mode) {
  const R = { scenario: `barge_${mode}`, key: KEY_B, started_at: new Date().toISOString() };
  const S = await open(gw, KEY_B); R.session = S.info;
  if (!S.ready) { R.not_ready = true; R.pre_events = tev(S).slice(0, 6).map((e) => ({ type: e.payload?.type, code: e.payload?.code })); await closeS(S); return R; }
  const t0 = now(); const sp = await speak(S, await tts(T.long));
  const got = await until(S, (e) => e.some((x) => x.t >= t0 && x.payload?.type === "audio"), 30000);
  if (!got) { R.no_audio = true; await closeS(S); return R; }
  const fa = tev(S).find((x) => x.t >= t0 && x.payload?.type === "audio").t;
  R.first_audio_after_speech_end_ms = Math.round(fa - sp.t1);
  await sleep(Math.max(0, 1500 - (now() - fa)));
  const tb = now(); R.barge_after_first_audio_ms = Math.round(tb - fa);
  R.original_finished_before_barge = tev(S).some((x) => x.t >= t0 && x.t < tb && x.payload?.type === "audioDone");
  if (mode === "rpc") { try { await gw.rpc("talk.session.cancelOutput", { sessionId: S.sid, reason: "b81-barge" }, 10000); R.cancel_rpc_ms = Math.round(now() - tb); } catch (e) { R.cancel_error = cut(e.message, 120); } }
  let isp = null;
  try { isp = await speak(S, await tts(T.interrupt)); } catch (e) { R.interrupt_send_error = cut(e.message, 120); }
  await settle(S, tb, { maxMs: 45000, idleMs: 4000, toolIdleMs: 20000, noAudioMs: 20000 });
  const clear = tev(S).find((x) => x.t >= tb && x.payload?.type === "clear");
  R.clear_after_barge_ms = clear ? Math.round(clear.t - tb) : null;
  const orig = view(S, t0, tb); const mid = view(S, tb, isp ? isp.t1 : Infinity); const reply = view(S, isp ? isp.t1 : tb);
  R.original = orig.v; R.during_interrupt = mid.v; R.reply_to_interrupt = reply.v;
  R.audio_after_clear_s = clear ? +view(S, clear.t).v.audio_s.toFixed(2) : null;
  saveWav(`cedar_barge_${mode}_original`, orig.pcm); saveWav(`cedar_barge_${mode}_reply`, reply.pcm);
  const tf = now();                                            // continuity: can the same session still hear and answer?
  try { await speak(S, await tts(T.follow)); R.follow_up_sent = true; } catch (e) { R.follow_up_sent = false; R.follow_up_error = cut(e.message, 120); }
  if (R.follow_up_sent) await settle(S, tf, { maxMs: 30000, idleMs: 4000, toolIdleMs: 20000, noAudioMs: 15000 });
  const fol = view(S, tf); R.follow_up = fol.v; saveWav(`cedar_barge_${mode}_followup`, fol.pcm);
  R.session_survived = R.follow_up_sent && fol.v.audio_s > 0;
  await closeS(S); return R;
}
async function turnScenario(gw, name, key, turns, o) {
  const R = { scenario: name, key, started_at: new Date().toISOString(), turns: [] };
  const S = await open(gw, key); R.session = S.info;
  if (!S.ready) { R.not_ready = true; await closeS(S); return R; }
  for (const t of turns) {
    if (est() + RESERVE > CAP) { R.skipped_for_budget = t.id; break; }
    const t0 = now(); const sp = await speak(S, await tts(t));
    await settle(S, t0, o);
    const { v, pcm } = view(S, t0); v.turn = t.id; v.first_audio_after_speech_end_ms = v.first_audio_ms === null ? null : Math.round(v.first_audio_ms - (sp.t1 - t0));
    v.wall_s = +((now() - t0) / 1000).toFixed(1); R.turns.push(v); saveWav(`cedar_${name}_${t.id}`, pcm); persist();
  }
  await closeS(S); return R;
}

const result = { gateway: URL_.replace(/\/\/.*@/, "//"), model: MODEL, voice: VOICE, cap_usd: CAP, scenarios: [], unhandled: [] };
function persist() { try { result.est_cost_usd = est(); result.cost_basis = { ...cost }; fs.writeFileSync(path.join(OUT, "probe_results.json"), JSON.stringify(result, null, 1)); } catch { /* best effort */ } }
process.on("unhandledRejection", (e) => { result.unhandled.push(cut(e?.message || e, 160) + (e?.code ? ` [${e.code}]` : "")); persist(); });

const gw = await gateway();
result.granted_scopes = gw.granted;
if (!gw.granted.includes("operator.talk")) { result.error = "operator.talk not granted"; persist(); console.log(JSON.stringify(result)); gw.close(); process.exit(1); }
for (const s of SCEN) {
  if (est() + RESERVE > CAP) { result.scenarios.push({ scenario: s, skipped_for_budget: true }); continue; }
  try {
    if (s === "barge_vad") result.scenarios.push(await bargeScenario(gw, "vad"));
    else if (s === "barge_rpc") result.scenarios.push(await bargeScenario(gw, "rpc"));
    else if (s === "link") result.scenarios.push(await turnScenario(gw, "link", KEY_A, [T.identity, T.company], { maxMs: 90000, idleMs: 5000, toolIdleMs: 30000, noAudioMs: 25000 }));
    else if (s === "approval") result.scenarios.push(await turnScenario(gw, "approval", KEY_A, [T.tool], { maxMs: 120000, idleMs: 5000, toolIdleMs: 45000, noAudioMs: 25000 }));
  } catch (e) { result.scenarios.push({ scenario: s, error: cut(e.message || e, 200) }); }
  for (const S of [...OPEN]) await closeS(S);              // never leave a session open after an error
  persist(); await sleep(1500);
}
gw.close(); persist();
console.log(JSON.stringify({ est_cost_usd: est(), cost_basis: cost, scenarios: result.scenarios.length, unhandled: result.unhandled }));
