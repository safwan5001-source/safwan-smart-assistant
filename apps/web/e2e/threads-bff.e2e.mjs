// B4 (P2-B4-3) BFF end to end (plan v2.2 §10): REAL processes — browser-side HTTP ──owner session──▶ next start (BFF) ──HMAC +
// account──▶ uvicorn API (BASHT_THREADS=on, PostgreSQL 0007, runtime role) ──▶ the fake engine over HTTPS.
// Proves: create, send, a cut reply ("#cut": the engine accepted, the answer was lost) is `unknown` and NOT re-sent by a repeated
// POST (same clientMsgId), the read-only reconciliation turns it `accepted`, and the reply arrives; plus the flag-off contract.
//
//   SAFWAN_TEST_DATABASE_URL=<disposable superuser DSN> node apps/web/e2e/threads-bff.e2e.mjs      (run by scripts/e2e-bff.sh)
import { randomUUID } from "node:crypto";
import { startThreadsStack } from "./threads-stack.mjs";

const dsn = process.env.SAFWAN_TEST_DATABASE_URL;
if (!dsn) { console.error("set SAFWAN_TEST_DATABASE_URL to a disposable PostgreSQL superuser DSN"); process.exit(2); }
let fails = 0, passes = 0;
const check = (name, ok, detail = "") => { if (ok) passes++; else fails++; console.log(`${ok ? "PASS" : "FAIL"}  ${name}${!ok && detail ? `  → ${detail}` : ""}`); };
const tick = (ms) => new Promise((r) => setTimeout(r, ms));

async function run(stack, label, fn) {
  try { await fn(); } catch (e) { check(`${label}: no exception`, false, e?.stack ?? String(e)); console.log(JSON.stringify(stack.logs(), null, 1).slice(0, 4000)); }
}

const s = await startThreadsStack({ dsn });
await run(s, "threads", async () => {
  const cookie = await s.login();
  const H = { cookie, origin: s.web, "sec-fetch-site": "same-origin" };
  const get = async (p) => { const r = await fetch(`${s.web}/api/basht/${p}`, { headers: H }); return { status: r.status, j: await r.json().catch(() => null) }; };
  const post = async (p, b) => { const r = await fetch(`${s.web}/api/basht/${p}`, { method: "POST", headers: { ...H, "content-type": "application/json" }, body: JSON.stringify(b) }); return { status: r.status, j: await r.json().catch(() => null) }; };

  console.log("── capability and list");
  const es = await get("engine-status");
  check("engine-status passes the thread capabilities (API flag on)", es.j?.features?.includes("sessions.multi.v1") && es.j.features.includes("send.ws.v1"), JSON.stringify(es.j?.features));
  let l = await get("threads?tab=active");
  check("list → 200 with the legacy conversation claimed for the owner", l.status === 200 && l.j.threads.some((t) => t.tid === "legacy" && t.legacy), JSON.stringify(l.j));
  check("no session → 401, the API is never asked", (await fetch(`${s.web}/api/basht/threads?tab=active`)).status === 401);

  console.log("── create");
  const c = await post("threads", {});
  const tid = c.j?.thread?.tid;
  check("create → a new conversation with the default title «محادثة · …»", c.status === 200 && /^[0-9a-f]{32}$/.test(tid ?? "") && c.j.thread.title.startsWith("محادثة ·"), JSON.stringify(c.j));
  check("the engine was NOT called to create it", !s.engine.state.calls.some((x) => x.path.includes(tid)));
  l = await get("threads?tab=active");
  check("it appears in the list", l.j.threads.some((t) => t.tid === tid));

  console.log("── send");
  const k1 = randomUUID();
  const s1 = await post(`threads/${tid}/send`, { message: "مرحبا يا باشت", clientMsgId: k1 });
  check("send → accepted, run id = clientMsgId", s1.status === 200 && s1.j.send.state === "accepted" && s1.j.send.runId === k1, JSON.stringify(s1.j));
  check("the engine got exactly one send with that id", s.engine.sendCalls() === 1 && s.engine.state.calls.some((x) => x.body?.clientMsgId === k1));
  let run;
  for (let i = 0; i < 20; i++) { run = await get(`threads/${tid}/runs/${k1}`); if (run.j?.status === "done") break; await tick(300); }
  check("the run finishes with the reply text", run.j?.status === "done" && run.j.text.includes("مرحبا يا باشت"), JSON.stringify(run.j));
  const again = await post(`threads/${tid}/send`, { message: "مرحبا يا باشت", clientMsgId: k1 });
  check("a repeated POST with the same id → the stored state (existing), NO second engine call", again.j?.existing === true && s.engine.sendCalls() === 1, JSON.stringify(again.j));
  const hist = await get(`threads/${tid}/history`);
  check("history: the owner row and the reply carry runId = clientMsgId", hist.j?.messages?.filter((m) => m.runId === k1).length === 2, JSON.stringify(hist.j));
  const legacy = await get("threads/legacy/history");
  check("the legacy conversation does not see the new conversation's rows", !(legacy.j?.messages ?? []).some((m) => m.runId === k1));

  console.log("── a cut reply: the engine accepted, the answer was lost");
  const k2 = randomUUID();
  const before = s.engine.sendCalls();
  const s2 = await post(`threads/${tid}/send`, { message: "جهّز التقرير #cut", clientMsgId: k2 });
  check("cut reply → 200 with state unknown (never «not sent»)", s2.status === 200 && s2.j.send.state === "unknown", JSON.stringify(s2.j));
  check("…and no resend offered as «not sent» (it may have been delivered)", s2.j.send.refusal == null);
  const rows = JSON.parse(s.sql(`select state from basht_sends where client_msg_id = '${k2}'`));
  check("the database row is unknown", rows[0]?.[0] === "unknown", JSON.stringify(rows));
  const s2b = await post(`threads/${tid}/send`, { message: "جهّز التقرير #cut", clientMsgId: k2 });
  check("the client's one automatic retry (same id) is a read: no second engine call", s2b.j?.existing === true && s.engine.sendCalls() === before + 1, `${s.engine.sendCalls()} vs ${before + 1}`);
  const conflict = await post(`threads/${tid}/send`, { message: "نص آخر", clientMsgId: k2 });
  check("the same id with another body → 409 conflict, nothing sent", conflict.status === 409 && conflict.j?.error === "conflict" && s.engine.sendCalls() === before + 1);

  console.log("── reconcile (read-only)");
  const st = await get(`threads/${tid}/sends/${k2}`);
  check("status of the unknown send reconciles it: accepted (the engine has <K>:user)", st.j?.send?.state === "accepted" && st.j.reconcile?.found === true, JSON.stringify(st.j));
  check("reconciliation sent nothing", s.engine.sendCalls() === before + 1 && !s.engine.state.calls.some((x) => x.path.endsWith(`/sends/${k2}/resend`)));
  for (let i = 0; i < 20; i++) { run = await get(`threads/${tid}/runs/${k2}`); if (run.j?.status === "done") break; await tick(300); }
  check("its reply arrives", run.j?.status === "done", JSON.stringify(run.j));

  console.log("── isolation and refusals");
  const other = await post("threads", {});
  const k3 = randomUUID();
  const slow = await post(`threads/${other.j.thread.tid}/send`, { message: "مهمة طويلة #slow", clientMsgId: k3 });
  check("a slow run in B is accepted", slow.j?.send?.state === "accepted");
  const busy = await post(`threads/${tid}/send`, { message: "سؤال", clientMsgId: randomUUID() });
  check("a send to A while B runs → busy naming B (a definite refusal)", (busy.status === 409 && busy.j?.busyThread === other.j.thread.tid) || (busy.j?.send?.state === "rejected" && busy.j.send.busyThread === other.j.thread.tid), JSON.stringify(busy.j));
  check("stop from A does not stop B's run", (await post(`threads/${tid}/runs/${k3}/stop`, {})).status === 404);
  check("B's run read from A → 404 (runs are bound to their conversation)", (await get(`threads/${tid}/runs/${k3}`)).status === 404);
  check("a malformed tid → 400 before the API", (await get("threads/LEGACY/history")).status === 400);
  const pinned = [];
  for (let i = 0; i < 5; i++) { const t = await post("threads", {}); pinned.push(t.j.thread.tid); }
  let pinRes;
  for (const t of pinned) pinRes = await post(`threads/${t}`, { pinned: true });
  const sixth = await post(`threads/${tid}`, { pinned: true });
  check("pin limit: the 6th pin → 409 pin_limit", pinRes.status === 200 && sixth.status === 409 && sixth.j?.error === "pin_limit", JSON.stringify(sixth.j));
  const hidden = await post(`threads/${pinned[0]}`, { hidden: true, version: 2 });
  check("hide (delete) → into «recently deleted», pin cleared", hidden.status === 200 && hidden.j.thread.hidden === true && hidden.j.thread.pinned === false, JSON.stringify(hidden.j));
  const g = await get(`threads/${pinned[0]}`);
  check("?c= of a hidden conversation → 404 with hidden:true", g.status === 404 && g.j?.hidden === true, JSON.stringify(g.j));
  const never = await get(`threads/${tid}/sends/${randomUUID()}`);
  check("review B1: an id this conversation never recorded → 404 not_found {reason: no_send}", never.status === 404 && never.j?.reason === "no_send", JSON.stringify(never.j));
  const hid = await get(`threads/${pinned[0]}/sends/${randomUUID()}`);
  check("review B1: a hidden conversation → a bare 404 (never no_send)", hid.status === 404 && hid.j?.reason === undefined, JSON.stringify(hid.j));
  const pend = await get("threads/sends/pending");
  check("follow-up (a): the unsettled sends list (here: none left) answers, with the account", pend.status === 200 && Array.isArray(pend.j?.sends), JSON.stringify(pend.j));
  check("the legacy conversation cannot be hidden", (await post("threads/legacy", { hidden: true, version: 1 })).j?.error === "legacy_not_hideable");
  await tick(6500);
});
await s.stop();

// ── flag off: the same stack without BASHT_THREADS — every thread route 404, capabilities absent, legacy unchanged ──
const off = await startThreadsStack({ dsn, apiThreads: false });
await run(off, "flag off", async () => {
  const cookie = await off.login();
  const H = { cookie, origin: off.web, "sec-fetch-site": "same-origin" };
  const es = await (await fetch(`${off.web}/api/basht/engine-status`, { headers: H })).json();
  check("flag off: engine-status has NO thread capability (the app keeps the legacy UI)", !es.features.includes("sessions.multi.v1") && !es.features.includes("send.ws.v1"), JSON.stringify(es.features));
  check("flag off: the thread list → 404", (await fetch(`${off.web}/api/basht/threads?tab=active`, { headers: H })).status === 404);
  check("flag off: the engine saw no thread call at all", !off.engine.state.calls.some((x) => x.path.startsWith("/threads")));
  check("flag off: the legacy sessions route works as before", (await fetch(`${off.web}/api/basht/sessions`, { headers: H })).status === 200);
});
await off.stop();
console.log(`\n${passes} passed, ${fails} failed`);
if (fails) { console.log("THREADS BFF E2E FAILED"); process.exit(1); }
console.log("THREADS BFF E2E PASSED");
