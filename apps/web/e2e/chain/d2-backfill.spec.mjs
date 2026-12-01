// B6-4 (2d, continued) the BACKFILL when read state is switched on: a fresh stack that starts with BASHT_READ_STATE off (the account has no read row yet).
import { test, expect, tick, rows } from "./chain-fixtures.mjs";

test.use({ stackOptions: { flags: { BASHT_READ_STATE: false } } });
const listGet = async (o) => (await o.get("threads")).json;
const byTid = (j, tid) => j.threads.find((t) => t.tid === tid);
const until = async (fn, ms = 15_000) => { const t0 = Date.now(); for (;;) { const v = await fn(); if (v) return v; if (Date.now() - t0 > ms) throw new Error("timeout"); await tick(150); } };

test("BACKFILL on enabling: with the flag off the list has no read fields; switched on, every existing conversation starts READ and only new activity is unread", async ({ owner, stack }) => {
  expect((await owner.get("engine-status")).json.capabilities?.read_state ?? false).toBe(false);
  const t1 = await owner.thread("قديمة ١", rows(3)), t2 = await owner.thread("قديمة ٢", rows(5));
  // the API learns their activity the way it does in use: the engine's state is read for the visible page
  expect((await owner.get(`threads/state?tids=${t1},${t2}`)).status).toBe(200);
  const off = await listGet(owner);
  expect(byTid(off, t1)).toBeTruthy();
  expect("unread" in byTid(off, t1)).toBe(false);                   // flag off: exactly the old items
  expect((await owner.post("threads/read", { tid: t1 })).status).toBe(404);   // and the route does not exist
  // the owner has been using the app for a while: older conversations have activity the owner already saw
  await tick(1200);
  await stack.restartApi({ env: { BASHT_READ_STATE: "on" } });
  const first = await listGet(owner);                               // the first list with read state: the backfill
  for (const t of first.threads) expect(t.unread, t.title).toBe(false);
  expect(byTid(first, t1).lastReadAt).toBeGreaterThanOrEqual(byTid(first, t1).lastActivityAt);
  // new activity after the backfill: a reply lands (the engine's event reaches the feed the app polls): that conversation is unread, the others stay read
  await tick(1100);
  stack.engine.seed(t2, [{ role: "assistant", text: "رد جديد بعد التفعيل", at: Date.now() }]);
  stack.engine.emit("chat.final", t2);
  expect((await owner.post("events", { after: 0, wait: 0 })).status).toBe(200);
  const after = await listGet(owner);
  expect(byTid(after, t2).unread).toBe(true);
  expect(byTid(after, t1).unread).toBe(false);
  // a conversation created AFTER the switch-on, with a first reply, is unread until it is read
  const t3 = await owner.thread("جديدة", rows(2));
  await tick(1100);
  stack.engine.emit("chat.final", t3);
  await owner.post("events", { after: 0, wait: 0 });
  expect(byTid(await listGet(owner), t3).unread).toBe(true);
  expect((await owner.post("threads/read", { tid: t2 })).json.unread).toBe(false);
  expect(byTid(await listGet(owner), t2).unread).toBe(false);
  // idempotent: another API restart does not backfill over a conversation that is unread
  expect(byTid(await listGet(owner), t3).unread).toBe(true);
  await stack.restartApi();
  expect(byTid(await listGet(owner), t3).unread).toBe(true);
  expect(until).toBeTruthy();
});
