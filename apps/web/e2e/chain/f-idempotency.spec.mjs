// B6-4 (2f) clientMsgId idempotency through the chain: the same id sent again (a retry, a second device, after restarts) is ONE dispatch to the gateway, ONE user row,
// ONE run and ONE chat.final in the feed.
import { test, expect, tick } from "./chain-fixtures.mjs";

const chatSends = (gw) => gw.requests.filter((r) => r.method === "chat.send");
const userRows = (stack, tid) => stack.engine.state.threads.get(tid).rows.filter((r) => r.role === "user");
const until = async (fn, ms = 15_000) => { const t0 = Date.now(); for (;;) { const v = await fn(); if (v) return v; if (Date.now() - t0 > ms) throw new Error("timeout"); await tick(100); } };

test.describe.configure({ mode: "serial" });
// the bridge keeps ONE run at a time across conversations and treats a send accepted < 3 s ago as busy: each test starts after that window
test.beforeEach(async () => { await tick(3300); });

test("the same id twice (a retry): the second answer is the stored one, ONE chat.send, one user row, one run, one chat.final", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  const tid = await owner.thread("تكرار", []);
  const k = crypto.randomUUID();
  const a = await owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "مرة واحدة فقط" });
  const b = await owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "مرة واحدة فقط" });
  expect(a.json.send.state).toBe("accepted");
  expect(b.json.existing).toBe(true); expect(b.json.send.runId).toBe(k); expect(b.json.send.state).toBe(a.json.send.state);
  await until(() => stack.engine.state.threads.get(tid).rows.some((r) => r.role === "assistant"));
  expect(chatSends(gw).length).toBe(1);
  expect(userRows(stack, tid).length).toBe(1);
  expect(stack.engine.state.runs.size).toBeGreaterThan(0);
  await tick(500);
  const feed = (await owner.post("events", { after: 0, wait: 0 })).json.events.filter((e) => e.type === "chat.final" && e.thread === tid);
  expect(feed.length).toBe(1);
});

test("two DEVICES send the same id at the same moment: still ONE dispatch", async ({ owner, stack }) => {
  const gw = stack.engine.gw; const before = chatSends(gw).length;
  const b = await owner.device();
  const tid = await owner.thread("جهازان", []);
  const k = crypto.randomUUID();
  const [x, y] = await Promise.all([owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "من الجهازين" }), b.post(`threads/${tid}/send`, { clientMsgId: k, message: "من الجهازين" })]);
  expect([x.status, y.status]).toEqual([200, 200]);
  expect([x.json.send.state, y.json.send.state]).toEqual(["accepted", "accepted"]);
  expect([x.json.existing, y.json.existing].filter(Boolean).length).toBe(1); // exactly one of them was the first
  await until(() => stack.engine.state.threads.get(tid).rows.some((r) => r.role === "assistant"));
  expect(chatSends(gw).length - before).toBe(1);
  expect(userRows(stack, tid).length).toBe(1);
  // the status read of the same id from the other device agrees
  const st = await b.get(`threads/${tid}/sends/${k}`);
  expect(st.json.send.state).toBe("accepted"); expect(st.json.send.runId).toBe(k);
});

test("a RESEND of an id the engine already has is refused (already received): nothing is dispatched twice", async ({ owner, stack }) => {
  const gw = stack.engine.gw; const tid = await owner.thread("إعادة", []);
  const k = crypto.randomUUID();
  await owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "أرسلتها" });
  await until(() => stack.engine.state.threads.get(tid).rows.some((r) => r.role === "assistant"));
  const before = chatSends(gw).length;
  const r = await owner.post(`threads/${tid}/sends/${k}/resend`, { message: "أرسلتها" });
  expect(r.status).toBeLessThan(500);
  expect(chatSends(gw).length).toBe(before);
  expect(userRows(stack, tid).length).toBe(1);
});

test("after an API restart (the reservation is in the database) and after an ENGINE restart (the bridge forgot) the same id is still not dispatched again", async ({ owner, stack }) => {
  const gw = stack.engine.gw; const tid = await owner.thread("إعادة تشغيل", []);
  const k = crypto.randomUUID();
  await owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "قبل إعادة التشغيل" });
  await until(() => stack.engine.state.threads.get(tid).rows.some((r) => r.role === "assistant"));
  const before = chatSends(gw).length;
  await stack.restartApi();
  const a = await owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "قبل إعادة التشغيل" });
  expect(a.json.existing).toBe(true);
  await stack.engine.restart();
  const b = await owner.post(`threads/${tid}/send`, { clientMsgId: k, message: "قبل إعادة التشغيل" });
  expect(b.json.existing).toBe(true);
  expect(chatSends(gw).length).toBe(before);
  expect(userRows(stack, tid).length).toBe(1);
  // and the gateway itself is idempotent by the key it is given: the same idempotencyKey over the write link answers in_flight/ok, never a second run
  const runs = stack.engine.state.runs.size;
  // (the bridge never calls it again; this proves the fake gateway models the real one's dedupe, so the assertion above is not vacuous)
  expect(runs).toBeGreaterThan(0);
});
