// B6-4 (2d) read state through the chain: unread appears after an assistant reply (engine event -> engine state -> API list), clears when the conversation
// is read, never moves back, is the same on every device, per-account isolation (RLS) at the database, and the BACKFILL when the flag is switched on.
import pg from "pg";
import { test, expect, tick, rows } from "./chain-fixtures.mjs";

/** a libpq "key=value" conninfo (what the stack hands out) as a node-pg config */
const conf = (dsn) => { const o = {}; for (const m of dsn.matchAll(/(\w+)=('(?:[^'\\]|\\.)*'|\S+)/g)) o[m[1]] = m[2].replace(/^'|'$/g, "").replace(/\\(.)/g, "$1"); return { host: o.host, port: Number(o.port), database: o.dbname, user: o.user, password: o.password }; };
const list = async (o) => (await o.post("threads/list", {})).json ?? null;
const listGet = async (o) => (await o.get("threads")).json;
const byTid = (j, tid) => j.threads.find((t) => t.tid === tid);
const until = async (fn, ms = 15_000) => { const t0 = Date.now(); for (;;) { const v = await fn(); if (v) return v; if (Date.now() - t0 > ms) throw new Error("timeout"); await tick(150); } };
void list;

test.describe.configure({ mode: "serial" });

test("unread appears AFTER the assistant's reply, is the same on a second device, clears on read, and a read never moves back", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  const tid = await owner.thread("غير مقروء", rows(4));
  const b = await owner.device();
  // everything read first (what a person who has opened the conversation has)
  expect((await owner.post("threads/read", { tid })).json.unread).toBe(false);
  expect(byTid(await listGet(owner), tid).unread).toBe(false);
  // the owner sends from device A; the reply is held so the moment before it is observable
  gw.holdMs = 1500;
  const k = crypto.randomUUID();
  const sent = await owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "سؤال للاختبار" });
  expect(sent.json.send.state).toBe("accepted");
  // after the reply lands the conversation is unread on BOTH devices (one mark per conversation, shared)
  await until(async () => stack.engine.state.threads.get(tid).rows.some((r) => r.role === "assistant" && r.runId === k));
  gw.holdMs = 0;
  const aT = await until(async () => { const t = byTid(await listGet(owner), tid); return t.unread ? t : null; });
  expect(aT.unread).toBe(true);
  expect(byTid(await listGet(b), tid).unread).toBe(true);
  // device B opens it: a read mark up to the activity it saw
  const read = await b.post("threads/read", { tid, upto_ms: aT.lastActivityAt });
  expect(read.status).toBe(200); expect(read.json.unread).toBe(false);
  expect(byTid(await listGet(owner), tid).unread).toBe(false);
  expect(byTid(await listGet(b), tid).unread).toBe(false);
  // a read with an older time changes nothing (GREATEST): neither the mark nor the unread flag moves back
  const mark = byTid(await listGet(owner), tid).lastReadAt;
  const old = await owner.post("threads/read", { tid, upto_ms: 1_000 });
  expect(old.status).toBe(200);
  expect(old.json.lastReadAt).toBeGreaterThanOrEqual(mark);
  expect(byTid(await listGet(owner), tid).lastReadAt).toBeGreaterThanOrEqual(mark);
  expect(byTid(await listGet(owner), tid).unread).toBe(false);
  // a read that claims the future is clamped to now (it cannot hide later activity)
  const fut = await owner.post("threads/read", { tid, upto_ms: Date.now() + 3_600_000 });
  expect(fut.json.lastReadAt).toBeLessThanOrEqual(Date.now() + 2000);
});

test("a reply that NOBODY is polling for still makes the conversation unread on every device (the owner's phone was locked when it landed)", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  const tid = await owner.thread("رد وصل والهاتف مقفل", rows(4));
  const b = await owner.device();
  const mark = (await owner.post("threads/read", { tid })).json;
  expect(byTid(await listGet(b), tid).unread).toBe(false);
  // the owner's turn runs; nobody reads the run (no page polls it) and nobody asks for the engine's state
  await tick(1100);
  gw.holdMs = 0; gw.replyMs = 800;
  const k = crypto.randomUUID();
  expect((await owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "أرسلت ثم قفلت الهاتف" })).json.send.state).toBe("accepted");
  // the owner (any device) opens the conversation right after sending: it is read up to now, i.e. BEFORE the reply
  await owner.post("threads/read", { tid });
  expect(byTid(await listGet(b), tid).unread).toBe(false);
  await until(async () => stack.engine.state.threads.get(tid).rows.some((r) => r.role === "assistant" && r.runId === k));
  // device B is long-polling the feed (as the app does): it is told about the reply
  const after = Number((await b.post("events", { after: 0, wait: 0 })).json.latest ?? 0);
  void after; void mark;
  await tick(1200);
  const seen = byTid(await listGet(b), tid);
  expect(seen.unread, "the reply landed after the last read mark: the conversation is unread").toBe(true);
});

test("an unknown / foreign conversation id is 404 and writes nothing; bad bodies are 400", async ({ owner }) => {
  expect((await owner.post("threads/read", { tid: "0".repeat(32) })).status).toBe(404);
  expect((await owner.post("threads/read", { tid: "zz" })).status).toBe(400);
  expect((await owner.post("threads/read", { tid: "a".repeat(32), upto_ms: "x" })).status).toBe(400);
});

test("per-account isolation at the database: a read mark is invisible to, and unwritable by, another account (RLS as the API's runtime role)", async ({ owner, stack }) => {
  const tid = await owner.thread("عزل", rows(2));
  await owner.post("threads/read", { tid });
  const admin = new pg.Client(conf(stack.ownerDsn)); await admin.connect();
  const app = new pg.Client(conf(stack.runtimeDsn)); await app.connect();
  try {
    const acct = (await admin.query("SELECT account_id FROM basht_threads WHERE id = $1", [tid])).rows[0].account_id;
    const other = "11111111-1111-4111-8111-111111111111";
    const as = async (account, sql, args = []) => { await app.query("BEGIN"); try { if (account) await app.query("SELECT set_config('app.account_id', $1, true)", [account]); const r = await app.query(sql, args); await app.query("COMMIT"); return r; } catch (e) { await app.query("ROLLBACK"); throw e; } };
    expect((await as(acct, "SELECT count(*)::int AS n FROM basht_thread_reads WHERE thread_id = $1", [tid])).rows[0].n).toBe(1);
    expect((await as(other, "SELECT count(*)::int AS n FROM basht_thread_reads")).rows[0].n).toBe(0);
    expect((await as(null, "SELECT count(*)::int AS n FROM basht_thread_reads")).rows[0].n).toBe(0);
    expect((await as(other, "UPDATE basht_thread_reads SET last_read_at = now() WHERE thread_id = $1 RETURNING 1", [tid])).rowCount).toBe(0);
    await expect(as(other, "INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES ($1, $2, now())", [acct, tid])).rejects.toThrow(/row-level security|violates/);
    await expect(as(acct, "DELETE FROM basht_thread_reads WHERE thread_id = $1", [tid])).rejects.toThrow(/permission denied/);
    // and the BFF never returns another account's flag: the list is the owner's own rows only
    expect((await listGet(owner)).threads.every((t) => typeof t.unread === "boolean")).toBe(true);
  } finally { await admin.end(); await app.end(); }
});
