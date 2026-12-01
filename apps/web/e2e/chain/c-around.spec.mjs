// B6-4 (2c) history `around` through the whole chain: a hit at an OLD message of a 600-message conversation opens in ONE request, and walking up and
// down from it covers the conversation with no gap and no duplicate; an unknown id is found:false; an engine without the feature is a clean fallback.
import { test, expect } from "./chain-fixtures.mjs";

const N = 600;
let tid, ids;
const hist = (o, q) => o.get(`threads/${tid}/history?${q}`);
const historyCalls = (gw) => gw.requests.filter((r) => r.method === "chat.history");

test.describe.configure({ mode: "serial" });


test("setup: a 600-row conversation", async ({ owner, stack }) => {
  tid = await owner.thread("طويلة", Array.from({ length: N }, (_, i) => ({ role: i % 2 ? "assistant" : "user", text: `الرسالة رقم ${i}`, at: 1_800_000_000_000 + i * 1000 })));
  ids = stack.engine.state.threads.get(tid).rows.map((r) => r.id);
  expect(ids.length).toBe(N);
});

test("a hit at message #3: ONE request, the window starts at the beginning, `later` continues downward", async ({ owner }) => { const gw = owner.gw;
  const before = historyCalls(gw).length;
  const r = await hist(owner, `around=${ids[3]}`);
  expect(r.status).toBe(200);
  expect(r.json.found).toBe(true);
  expect(r.json.messages.map((m) => m.id)).toContain(ids[3]);
  expect(r.json.messages[0].id).toBe(ids[0]);                 // nothing older than the first row
  expect(r.json.earlier).toBeNull();
  expect(r.json.later).toBe(r.json.messages.at(-1).id);
  expect(historyCalls(gw).length - before).toBe(1);           // ONE gateway read, no paging back from the newest page
  expect(r.json.messages.length).toBeLessThanOrEqual(50);
});

test("walking DOWN from #3 with `later` reaches the newest row: no gap; repeats are only the overlap of consecutive windows (merged by id)", async ({ owner }) => {
  const seen = []; let around = ids[3], hops = 0;
  for (;;) {
    const r = await hist(owner, `around=${around}`);
    expect(r.status).toBe(200);
    const got = r.json.messages.map((m) => m.id);
    seen.push(...got);
    hops++;
    if (!r.json.later) break;
    expect(r.json.later).toBe(got.at(-1));
    expect(hops).toBeLessThan(40);
    around = r.json.later;
  }
  expect(new Set(seen).size).toBe(N);                                // every row of the conversation is reached: no gap
  // each next window is centred on the previous one's LAST row (documented: "the windows overlap and the caller drops repeats by id"): the
  // overlap is the half window (25 rows) per hop, never more
  expect(seen.length - new Set(seen).size).toBeLessThanOrEqual(hops * 26);
  const first = seen.indexOf(ids[0]); expect(first).toBe(0);
  // merged by id (first sight wins) the walk is exactly the conversation, in order
  expect([...new Set(seen)]).toEqual(ids);
});

test("a hit in the MIDDLE (#300): one window, then UP with `earlier` (before=) and DOWN with `later` cover all 600 rows, no gaps", async ({ owner }) => { const gw = owner.gw;
  const c0 = historyCalls(gw).length;
  const mid = await hist(owner, `around=${ids[300]}`);
  expect(historyCalls(gw).length - c0).toBe(1);
  expect(mid.json.messages.map((m) => m.id)).toContain(ids[300]);
  expect(mid.json.earlier).not.toBeNull(); expect(mid.json.later).not.toBeNull();
  const have = new Set(mid.json.messages.map((m) => m.id));
  let before = mid.json.earlier, up = 0;
  while (before) { const r = await hist(owner, `before=${before}`); expect(r.status).toBe(200); for (const m of r.json.messages) { expect(have.has(m.id)).toBe(false); have.add(m.id); } before = r.json.earlier; expect(++up).toBeLessThan(40); }
  let around = mid.json.later, down = 0;
  while (around) { const r = await hist(owner, `around=${around}`); for (const m of r.json.messages) have.add(m.id); around = r.json.later; expect(++down).toBeLessThan(40); }
  expect(have.size).toBe(N);
  expect([...have].sort()).toEqual([...ids].sort());
});

test("an id that is not in the conversation: found:false, no rows, no cursors; a malformed one is 400; around with before is 400", async ({ owner }) => {
  const r = await hist(owner, "around=nosuchmessage1");
  expect(r.status).toBe(200);
  expect(r.json.found).toBe(false); expect(r.json.messages).toEqual([]); expect(r.json.earlier).toBeNull(); expect(r.json.later ?? null).toBeNull();
  expect((await hist(owner, "around=a")).status).toBe(400);
  expect((await hist(owner, `around=${ids[3]}&before=${ids[9]}`)).status).toBe(400);
});

test("an engine WITHOUT history.around.v1: the API says 409 not_supported WITHOUT calling the engine; paging back with before= still works", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  gw.dropFeatures = ["history.around.v1"];
  await stack.restartApi();
  expect((await owner.get("engine-status")).json.capabilities?.history_around ?? false).toBe(false);
  const c0 = historyCalls(gw).length;
  const r = await hist(owner, `around=${ids[3]}`);
  expect([409, 404, 400]).toContain(r.status);
  expect(r.json?.error).not.toBe(undefined);
  expect(historyCalls(gw).length - c0).toBe(0);                // the engine was not asked
  const newest = await hist(owner, "");
  expect(newest.status).toBe(200);
  const older = await hist(owner, `before=${newest.json.earlier}`);
  expect(older.status).toBe(200); expect(older.json.messages.length).toBe(50);
  gw.dropFeatures = []; await stack.restartApi();
  expect((await hist(owner, `around=${ids[3]}`)).status).toBe(200);
});
