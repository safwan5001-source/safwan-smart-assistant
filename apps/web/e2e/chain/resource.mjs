// B6-4 (task 4) RESOURCE and SECURITY measurements on the real chain. A node script (not a Playwright spec): it measures for minutes and prints JSON.
//
//   BASHT_ENGINE_DIR=<engine> SAFWAN_TEST_DATABASE_URL=<disposable DSN> PYTHON=<python> node e2e/chain/resource.mjs [poll|leak|search|logs|all|a,b] [--out file.json]
//
//   poll    3 devices long-poll for 2 minutes: PostgreSQL connections of the API role (never `active` / `idle in transaction` during a wait), the API's
//           threads (/proc), and the latency of ordinary API calls WHILE the polls wait
//   leak    kills the client mid-poll 50 times (raw sockets destroyed), plus a timeout, plus an API outage mid-poll: a fresh poll of every device is accepted
//           afterwards (the busy slot never leaks) and a concurrent second poll of one device is still refused (the control)
//   search  ~490 conversations (the database's own cap is 500 visible) in the fake gateway, 20 searches a minute with 4 Arabic variants each: p50/p95 latency, engine and gateway call counts
//           (run twice: a gateway that answers at once, and one that takes 100 ms per call)
//   logs    after everything above: planted query / snippet / message / tid / clientMsgId markers are searched for in the captured API and web logs
import { readdirSync, readFileSync, writeFileSync } from "node:fs";
import net from "node:net";
import pg from "pg";
import { startThreadsStack } from "../threads-stack.mjs";
import { engineDirFromEnv } from "../chain-engine.mjs";
import { newDevice } from "./chain-fixtures.mjs";

const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const arg = process.argv[2] && !process.argv[2].startsWith("--") ? process.argv[2] : "all";
const want = (n) => arg === "all" || arg.split(",").includes(n);
const outIdx = process.argv.indexOf("--out"); const OUT = outIdx > 0 ? process.argv[outIdx + 1] : null;
const q = (a, p) => { const s = [...a].sort((x, y) => x - y); return s.length ? s[Math.min(s.length - 1, Math.floor((p / 100) * s.length))] : null; };
const stats = (a) => ({ n: a.length, p50: q(a, 50), p95: q(a, 95), max: a.length ? Math.max(...a) : null, min: a.length ? Math.min(...a) : null });
const conf = (dsn) => { const o = {}; for (const m of dsn.matchAll(/(\w+)=('(?:[^'\\]|\\.)*'|\S+)/g)) o[m[1]] = m[2].replace(/^'|'$/g, "").replace(/\\(.)/g, "$1"); return { host: o.host, port: Number(o.port), database: o.dbname, user: o.user, password: o.password }; };
const threadsOf = (pid) => readdirSync(`/proc/${pid}/task`).length;

const markers = { query: `QRYMARK${Date.now().toString(36)}`, snippet: `SNIPMARK${Date.now().toString(36)}`, message: `MSGMARK${Date.now().toString(36)}` };
const result = { machine: { loadavg: readFileSync("/proc/loadavg", "utf8").trim(), cpus: (readFileSync("/proc/cpuinfo", "utf8").match(/^processor/gm) ?? []).length }, startedAt: new Date().toISOString() };

const stack = await startThreadsStack({ dsn: process.env.SAFWAN_TEST_DATABASE_URL, chain: true, engineDir: engineDirFromEnv(), apiLogLevel: "info" });
const admin = new pg.Client(conf(stack.ownerDsn)); await admin.connect();
const role = conf(stack.runtimeDsn).user;
const conns = async () => (await admin.query("SELECT state, count(*)::int AS n FROM pg_stat_activity WHERE usename = $1 AND pid <> pg_backend_pid() GROUP BY state", [role])).rows;
const sumState = (rows, st) => rows.filter((r) => (r.state ?? "none") === st).reduce((a, r) => a + r.n, 0);

try {
  const owner = await newDevice(stack);
  const dev = [owner, await newDevice(stack), await newDevice(stack)];
  // `after` = the feed's newest id: a poll only WAITS when there is nothing newer (after 0 it answers at once with the ring)
  const latestId = async () => (await (await newDevice(stack)).post("events", { after: 0, wait: 0 })).json?.latest ?? 0;
  const LATEST = await latestId();
  const tid = (await owner.post("threads", { title: "مراقبة" })).json.thread.tid;
  stack.engine.seed(tid, Array.from({ length: 6 }, (_, i) => ({ role: i % 2 ? "assistant" : "user", text: `${markers.message} رسالة ${i}`, at: Date.now() - (6 - i) * 60_000 })));
  stack.engine.gw.leak = [];

  // ───────────────────────────── poll ─────────────────────────────
  if (want("poll")) {
    const POLL_MS = 120_000;
    await tick(12_000); // the API's idle worker threads time out (10 s): a true baseline
    const baseThreads = threadsOf(stack.apiPid()), baseConns = await conns();
    const t0 = Date.now(); const samples = []; const api = []; let stop = false; const pollStatus = [];
    const loop = async (d, i) => { while (!stop) { const t = Date.now(); const r = await d.post("events", { after: LATEST, wait: 20 }); pollStatus.push({ d: i, status: r.status, ms: Date.now() - t }); if (r.status !== 200) await tick(5000); } };
    const loops = dev.map(loop);
    const sampler = (async () => { while (Date.now() - t0 < POLL_MS) { const c = await conns(); samples.push({ t: Date.now() - t0, threads: threadsOf(stack.apiPid()), total: c.reduce((a, r) => a + r.n, 0), active: sumState(c, "active"), idleInTx: sumState(c, "idle in transaction") }); await tick(2000); } })();
    // ordinary calls while the three polls are waiting: their latency is the proof that nothing shared is held
    const prober = (async () => { while (Date.now() - t0 < POLL_MS) { const t = Date.now(); const r = await owner.get("threads"); api.push({ status: r.status, ms: Date.now() - t }); await tick(1500); } })();
    await Promise.all([sampler, prober]); stop = true;
    await Promise.race([Promise.all(loops), tick(25_000)]);
    result.poll = {
      devices: 3, seconds: POLL_MS / 1000, baseline: { apiThreads: baseThreads, connections: baseConns },
      apiThreads: { max: Math.max(...samples.map((s) => s.threads)), min: Math.min(...samples.map((s) => s.threads)) },
      pgConnections: { maxTotal: Math.max(...samples.map((s) => s.total)), maxActive: Math.max(...samples.map((s) => s.active)), maxIdleInTransaction: Math.max(...samples.map((s) => s.idleInTx)) },
      concurrentApiCalls: { ...stats(api.map((a) => a.ms)), nonOk: api.filter((a) => a.status !== 200).length },
      polls: { count: pollStatus.length, byStatus: pollStatus.reduce((m, p) => ((m[p.status] = (m[p.status] ?? 0) + 1), m), {}), medianMs: q(pollStatus.filter((p) => p.status === 200).map((p) => p.ms), 50) },
      note: "apiThreads rises by one per poll in flight: the API's /events is a synchronous endpoint (one anyio worker thread blocks in the engine long poll); PostgreSQL connections are not held during the wait",
      samples: samples.filter((_, i) => i % 5 === 0),
    };
  }

  // ───────────────────────────── leak ─────────────────────────────
  if (want("leak")) {
    const url = new URL(stack.web);
    /** a raw HTTP/1.1 POST over a socket that is destroyed `afterMs` later: the client is killed mid-poll */
    const killedPoll = (d, afterMs) => new Promise((resolve) => {
      const body = JSON.stringify({ after: LATEST, wait: 20 });
      const s = net.connect(Number(url.port), url.hostname, () => {
        s.write(`POST /api/basht/events HTTP/1.1\r\nhost: ${url.host}\r\ncookie: ${d.cookie}\r\norigin: ${stack.web}\r\nsec-fetch-site: same-origin\r\ncontent-type: application/json\r\ncontent-length: ${Buffer.byteLength(body)}\r\nconnection: close\r\n\r\n${body}`);
        setTimeout(() => { s.destroy(); resolve(); }, afterMs);
      });
      s.on("error", () => resolve());
    });
    const devices = []; for (let i = 0; i < 10; i++) devices.push(await newDevice(stack));
    let kills = 0; const fresh = [];
    for (const d of devices) {
      for (let i = 0; i < 5; i++) { await killedPoll(d, 150 + Math.floor(Math.random() * 500)); kills++; await tick(250); }
    }
    await tick(1500);
    // every device: a fresh poll is accepted (not `busy`), proving no slot leaked; (5 kills + this = 6 = the per-minute budget)
    for (const d of devices) { const r = await d.post("events", { after: LATEST, wait: 0 }); fresh.push(r.status === 200 ? "ok" : `${r.status}:${r.json?.error}`); }
    // control: while one poll is really in flight a second concurrent one of the same device IS refused (busy), and ends when the first ends
    const c = await newDevice(stack);
    const first = c.post("events", { after: LATEST, wait: 3 });
    await tick(400);
    const second = await c.post("events", { after: LATEST, wait: 0 });
    const firstR = await first;
    const afterBoth = await c.post("events", { after: LATEST, wait: 0 });
    // a poll that times out on its own (wait 1 s, nothing to report) and a poll that fails (the API is killed mid-poll): the slot is freed in both
    const t = await newDevice(stack);
    const latest = LATEST;
    const timeoutPoll = await t.post("events", { after: latest, wait: 1 });
    const timeoutThenFresh = await t.post("events", { after: latest, wait: 0 });
    const e = await newDevice(stack);
    const errPoll = e.post("events", { after: latest, wait: 20 });
    await tick(500);
    process.kill(stack.apiPid(), "SIGKILL");
    const errR = await errPoll;
    await stack.restartApi();
    const errThenFresh = await e.post("events", { after: latest, wait: 0 });
    result.leak = { clientsKilledMidPoll: kills, devices: devices.length, freshPollAfterKills: { ok: fresh.filter((x) => x === "ok").length, of: fresh.length, others: fresh.filter((x) => x !== "ok") },
      control: { secondConcurrentPoll: second.status + ":" + second.json?.error, firstPoll: firstR.status, pollAfterBoth: afterBoth.status },
      timeout: { poll: timeoutPoll.status, thenFresh: timeoutThenFresh.status }, apiKilledMidPoll: { poll: errR.status + ":" + (errR.json?.error ?? JSON.stringify(errR.json).slice(0, 120)), thenFresh: errThenFresh.status } };
  }

  // ───────────────────────────── search ─────────────────────────────
  if (want("search")) {
    const acct = (await admin.query("SELECT account_id FROM basht_threads LIMIT 1")).rows[0].account_id;
    const WORDS = ["الأسبوع", "مستشفى", "الاجتماع", "المشروع"];
    const now = Date.now();
    // 500 conversations: rows straight into the database (the API's 30-a-day creation limit is a production limit) and into the fake gateway
    await admin.query("INSERT INTO basht_threads (account_id, id, title) SELECT $1, ('00000000-0000-4000-8000-' || lpad(to_hex(g), 12, '0'))::uuid, 'محادثة ' || g FROM generate_series(1, 490) g ON CONFLICT DO NOTHING", [acct]);
    const tids = (await admin.query("SELECT replace(id::text, '-', '') AS t FROM basht_threads WHERE account_id = $1 AND NOT legacy", [acct])).rows.map((r) => r.t).filter((t) => t.startsWith("00000000"));
    for (const [i, t] of tids.entries()) {
      const w = WORDS[i % 4], v = ["أسبوع", "المستشفى", "اجتماع", "مشروع"][i % 4];
      stack.engine.seed(t, [{ role: "user", text: `نص رقم ${i} عن ${w} ${markers.snippet}`, at: now - i * 1000 }, { role: "assistant", text: `ورد ${v} في الجواب ${i}`, at: now - i * 1000 + 500 }, ...Array.from({ length: 4 }, (_, j) => ({ role: "user", text: `سطر عادي ${i}-${j}`, at: now - i * 1000 - j }))]);
    }
    result.search = { conversationsInGateway: stack.engine.state.threads.size };
    const run = async (label, delayMs, perMin, minutes) => {
      const gw = stack.engine.gw; gw.searchDelayMs = delayMs; await stack.engine.restart(); // a fresh engine budget
      gw.searches.length = 0; stack.engine.state.calls.length = 0;
      const lat = [], statuses = {}; const spacing = 60_000 / perMin; const total = perMin * minutes;
      let variantsPerSearch = [];
      for (let i = 0; i < total; i++) {
        const t0 = Date.now(), g0 = gw.searches.length;
        const r = await owner.post("threads/search", { q: `${WORDS[i % 4]} ${markers.query}`.replace(` ${markers.query}`, i % 7 === 0 ? ` ${markers.query}` : "") });
        lat.push(Date.now() - t0); statuses[r.status] = (statuses[r.status] ?? 0) + 1;
        variantsPerSearch.push(new Set(gw.searches.slice(g0).map((s) => s.query)).size);
        const wait = spacing - (Date.now() - t0); if (wait > 0) await tick(wait);
      }
      const engineHttp = stack.engine.state.calls.filter((c) => c.method === "POST" && c.path === "/threads/search").length;
      result.search[label] = { gatewayDelayMs: delayMs, searches: total, perMinute: perMin, latencyMs: stats(lat), statuses, engineSearchCalls: engineHttp, engineCallsPerSearch: +(engineHttp / total).toFixed(2),
        gatewaySessionsSearchCalls: gw.searches.length, gatewayCallsPerSearch: +(gw.searches.length / total).toFixed(2), maxKeysPerGatewayCall: Math.max(...gw.searches.map((s) => s.keys.length)), distinctVariantsPerSearch: stats(variantsPerSearch) };
    };
    await run("instant", 0, 20, 1);
    await run("slow100", 100, 20, 2);
  }

  // ───────────────────────────── logs ─────────────────────────────
  if (want("logs")) {
    // a last round of traffic that carries the markers: a search with the query marker, a send with the message marker, a read, a history call
    const d = await newDevice(stack);
    const t2 = tid; // (the conversation made at the start: creating 490 more conversations above used the database cap of 500 visible)
    await tick(3300);
    const k = crypto.randomUUID();
    await d.post(`threads/${t2}/send`, { clientMsgId: k, message: `${markers.message} للسجلات` });
    await tick(1500);
    await d.post("threads/search", { q: `الأسبوع ${markers.query}` });
    await d.post("threads/read", { tid: t2 });
    await d.get(`threads/${t2}/history`);
    await d.post("events", { after: 0, wait: 0 });
    await tick(500);
    const logs = { ...stack.fullLogs(), engineBridge: stack.engine.gw.logs.join("\n") };
    const needles = { ...markers, tid: t2, clientMsgId: k, "snippet text": "ورد المستشفى في الجواب", "owner code": stack.ownerCode };
    const found = {};
    for (const [label, text] of Object.entries(logs)) for (const [name, needle] of Object.entries(needles)) if (text.includes(needle)) (found[label] ??= []).push(name);
    result.logs = { scanned: Object.fromEntries(Object.entries(logs).map(([k2, v]) => [k2, v.length])), needles: Object.keys(needles), foundIn: found, clean: Object.keys(found).length === 0,
      apiAccessLinesSample: logs.api.split("\n").filter((l) => /threads\/search|events/.test(l)).slice(0, 3) };
  }
} finally {
  result.finishedAt = new Date().toISOString();
  await admin.end().catch(() => {});
  await stack.stop();
  const text = JSON.stringify(result, null, 2);
  if (OUT) writeFileSync(OUT, text + "\n");
  console.log(text);
}
