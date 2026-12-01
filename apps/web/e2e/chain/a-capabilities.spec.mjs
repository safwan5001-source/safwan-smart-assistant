// B6-4 (2a) /status features -> API capabilities, through the real chain: search_v2 / history_around / read_state / sync_v1 appear EXACTLY when
// the API flag AND the engine feature say so; with the engine feature missing the API falls back and says so (capabilities false).
import { test, expect, DAY } from "./chain-fixtures.mjs";

const caps = async (o) => (await o.get("engine-status")).json.capabilities ?? null;
const FULL = { search_v2: true, sync_v1: true, read_state: true, history_around: true };
// the API reads the engine's /status once per 30 s; a fresh API process reads it again, so a changed engine / flag = restart the API
const reset = async (stack, o) => { stack.engine.gw.dropFeatures = []; await stack.restartApi({ env: { BASHT_READ_STATE: "on", BASHT_SEARCH_V2: "on", BASHT_SYNC: "on" } }); return o; };

test.describe.configure({ mode: "serial" });

test("everything on: flags on and the real engine advertises search.scope.v2, events.thread.v1 and history.around.v1", async ({ owner, stack }) => {
  const c = await caps(owner);
  expect(c).toEqual(FULL); // the BFF/API pass booleans; the web wire keeps only `true` ones, so equality is the exact set
  expect(stack.engine.gw.requests.length).toBeGreaterThan(0); // (it really went through the engine bridge, to the gateway)
});

for (const [flag, cap] of [["BASHT_SEARCH_V2", "search_v2"], ["BASHT_SYNC", "sync_v1"], ["BASHT_READ_STATE", "read_state"]]) {
  test(`${flag} off: only ${cap} disappears (the engine still advertises everything)`, async ({ owner, stack }) => {
    await stack.restartApi({ env: { [flag]: null } });
    const c = await caps(owner);
    expect(c?.[cap] ?? false).toBe(false);
    for (const [k, v] of Object.entries(FULL)) if (k !== cap) expect(c?.[k]).toBe(v);
    await reset(stack, owner);
  });
}

for (const [feature, cap] of [["search.scope.v2", "search_v2"], ["events.thread.v1", "sync_v1"], ["history.around.v1", "history_around"]]) {
  test(`engine without ${feature}: ${cap} is false, nothing else changes`, async ({ owner, stack }) => {
    stack.engine.gw.dropFeatures = [feature];
    await stack.restartApi();
    const c = await caps(owner);
    expect(c?.[cap] ?? false).toBe(false);
    for (const [k, v] of Object.entries(FULL)) if (k !== cap) expect(c?.[k]).toBe(v);
    await reset(stack, owner);
  });
}

test("the engine feature alone is not enough: with every flag off no capability is on (history_around needs no flag)", async ({ owner, stack }) => {
  await stack.restartApi({ env: { BASHT_READ_STATE: null, BASHT_SEARCH_V2: null, BASHT_SYNC: null } });
  expect(await caps(owner)).toEqual({ history_around: true });
  await reset(stack, owner);
});

test("without the engine's search.scope.v2 the API falls back to the B4 body: apps only, ONE engine call, other sources dropped, and it says so", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  const tid = await owner.thread("بحث قديم", [{ role: "user", text: "اجتماع الأسبوع القادم", at: Date.now() - DAY }]);
  stack.engine.seedKey("agent:main:main", [{ role: "user", text: "اجتماع من الرئيسية", at: Date.now() - DAY }]);
  gw.dropFeatures = ["search.scope.v2"];
  await stack.restartApi();
  expect((await caps(owner)).search_v2 ?? false).toBe(false);
  gw.searches.length = 0;
  const r = await owner.post("threads/search", { q: "اجتماع" });
  expect(r.status).toBe(200);
  expect(r.json.results.map((x) => x.tid)).toEqual([tid]);                 // the app conversation only: main is not searched
  expect(r.json.results.every((x) => x.source === "app" || x.source === undefined)).toBe(true);
  expect(gw.searches.length).toBe(1);                                       // no Arabic variants without v2
  expect(gw.searches[0].keys.every((k) => k.startsWith("agent:main:app:owner"))).toBe(true);
  // a source the engine cannot search is dropped with NO engine call
  gw.searches.length = 0;
  const w = await owner.post("threads/search", { q: "اجتماع", sources: ["whatsapp_owner"] });
  expect(w.status).toBe(200); expect(w.json.results).toEqual([]);
  expect(gw.searches.length).toBe(0);
  // the viewer route (search_v2 only) is not there either
  expect((await owner.get("viewer?source=main")).status).toBe(404);
  await reset(stack, owner);
});
