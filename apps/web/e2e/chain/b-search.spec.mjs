// B6-4 (2b) search through the whole chain: browser-facing BFF -> real API (Arabic variants, redaction) -> REAL engine bridge (scope, batches, redaction, rate limit)
// -> fake gateway. Whatever the fake gateway returns, the browser only ever gets the owner's own conversations.
import { test, expect, DAY, tick } from "./chain-fixtures.mjs";
import { MAIN_KEY, WA_OWNER_KEY, WA_GROUP_KEY, WA_OTHER_KEY, OTHER_AGENT_KEY, OTHER_AGENT_OWNER_DM_KEY, CRON_KEY } from "../chain-engine.mjs";

const NOW = Date.now();
const ASK = (o, q, extra = {}) => o.post("threads/search", { q, ...extra });
// markers that must NEVER reach the browser (nor a log)
const FOREIGN = ["GROUPMARK-9f3a", "OTHERCONTACT-4b21", "OTHERAGENT-77c0", "OTHERAGENT-DM-12ee", "CRONMARK-55d1", "FORGEDTID-aa09"];
let tidApp, tidB;


async function seed(o, stack) {
  const e = stack.engine;
  tidApp = await o.thread("اجتماعات الأسبوع", [
    { role: "user", text: "هل تم تحديد موعد الاجتماع في الأسبوع القادم؟", at: NOW - 3 * DAY },
    { role: "assistant", text: "نعم، الموعد بعد أسبوع من اليوم في المستشفى الكبير.", at: NOW - 2 * DAY },
    { role: "user", text: "اعتمد على الخطة الجديدة", at: NOW - 5 * DAY },
    { role: "assistant", text: "اتصل بعلي غدًا بخصوص الخطة", at: NOW - 6 * DAY },
    { role: "assistant", text: "مقتطف قديم عن الأسبوع الماضي", at: NOW - 40 * DAY },
  ]);
  tidB = await o.thread("محادثة ثانية", [{ role: "user", text: "كلام آخر عن مستشفى الأطفال", at: NOW - 1 * DAY }]);
  e.seedKey(MAIN_KEY, [{ role: "user", text: "ذكّرني بموعد مستشفى الأسنان في الأسبوع القادم", at: NOW - 4 * DAY }, { role: "assistant", text: "تم، سأذكّرك على الموعد", at: NOW - 4 * DAY + 1000 }]);
  e.seedKey(WA_OWNER_KEY, [{ role: "user", text: "الأسبوع القادم عندي موعد في المستشفى", at: NOW - 1.5 * DAY }]);
  e.seedKey(WA_GROUP_KEY, [{ role: "user", text: `الأسبوع مستشفى ${FOREIGN[0]}`, at: NOW - 3600_000 }]);
  e.seedKey(WA_OTHER_KEY, [{ role: "user", text: `الأسبوع مستشفى ${FOREIGN[1]}`, at: NOW - 3600_000 }]);
  e.seedKey(OTHER_AGENT_KEY, [{ role: "user", text: `الأسبوع مستشفى ${FOREIGN[2]}`, at: NOW - 3600_000 }]);
  e.seedKey(OTHER_AGENT_OWNER_DM_KEY, [{ role: "user", text: `الأسبوع مستشفى ${FOREIGN[3]}`, at: NOW - 3600_000 }]);
  e.seedKey(CRON_KEY, [{ role: "user", text: `الأسبوع مستشفى ${FOREIGN[4]}`, at: NOW - 3600_000 }]);
  // the gateway "answers" for every one of those keys even though nobody asked (and for a forged app tid): the bridge must drop them all
  const leakRow = (sessionKey, i, mark) => ({ sessionKey, messageId: `leak${String(i).padStart(6, "0")}`, role: "user", timestamp: NOW - 1000, snippet: `الأسبوع مستشفى ${mark}` });
  e.gw.leak = [leakRow(WA_GROUP_KEY, 1, FOREIGN[0]), leakRow(WA_OTHER_KEY, 2, FOREIGN[1]), leakRow(OTHER_AGENT_KEY, 3, FOREIGN[2]), leakRow(OTHER_AGENT_OWNER_DM_KEY, 4, FOREIGN[3]),
    leakRow(CRON_KEY, 5, FOREIGN[4]), leakRow(`agent:main:app:owner:${"f".repeat(32)}`, 6, FOREIGN[5]), leakRow("agent:main:whatsapp:group:direct:+966500000000", 7, FOREIGN[0])];
}
const noForeign = (r) => { for (const m of FOREIGN) expect(r.text).not.toContain(m); expect(r.text).not.toContain("agent:"); expect(r.text).not.toContain("@g.us"); expect(r.text).not.toContain("966511111111"); };

test.describe.configure({ mode: "serial" });

test("the three sources are labelled right; the group / another contact / another agent / cron / a forged tid NEVER reach the browser", async ({ owner, stack }) => {
  await seed(owner, stack);
  const gw = stack.engine.gw; gw.searches.length = 0;
  const r = await ASK(owner, "الأسبوع");
  expect(r.status).toBe(200);
  noForeign(r);
  const by = (s) => r.json.results.filter((x) => x.source === s);
  expect(by("app").length).toBeGreaterThanOrEqual(2);
  expect(by("app").every((x) => [tidApp, tidB].includes(x.tid))).toBe(true);
  expect(by("main").length).toBe(1);                      expect(by("main")[0].tid).toBeNull();
  expect(by("whatsapp_owner").length).toBe(1);            expect(by("whatsapp_owner")[0].tid).toBeNull();
  expect(r.json.results.every((x) => ["app", "main", "whatsapp_owner"].includes(x.source))).toBe(true);
  expect(by("main")[0].snippet).toContain("الأسبوع");
  // what the engine was ASKED: the owner's app keys, main and the owner's DM, and nothing else, whichever variant it was
  const asked = new Set(gw.searches.flatMap((s) => s.keys));
  for (const k of asked) expect(k === MAIN_KEY || k === WA_OWNER_KEY || /^agent:main:app:owner(:[0-9a-f]{32})?$/.test(k)).toBe(true);
  for (const k of [WA_GROUP_KEY, WA_OTHER_KEY, OTHER_AGENT_KEY, OTHER_AGENT_OWNER_DM_KEY, CRON_KEY]) expect(asked.has(k)).toBe(false);
  // ids are plain message ids; no key leaves the bridge
  expect(r.json.results.every((x) => /^[A-Za-z0-9_-]{6,100}$/.test(x.messageId))).toBe(true);
});

test("each source chip asks only for that source (and the group still never appears)", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  for (const [src, n] of [["main", 1], ["whatsapp_owner", 1]]) {
    gw.searches.length = 0;
    const r = await ASK(owner, "الأسبوع", { sources: [src] });
    expect(r.status).toBe(200); noForeign(r);
    expect(r.json.results.length).toBe(n);
    expect(r.json.results.every((x) => x.source === src)).toBe(true);
    const keys = new Set(gw.searches.flatMap((s) => s.keys));
    expect([...keys]).toEqual([src === "main" ? MAIN_KEY : WA_OWNER_KEY]);
  }
  const app = await ASK(owner, "الأسبوع", { sources: ["app"] });
  expect(app.json.results.every((x) => x.source === "app")).toBe(true); noForeign(app);
});

test("Arabic variants end to end: «الأسبوع» finds «أسبوع», «مستشفى» finds «المستشفى», «على» stays one call and never becomes the name «علي»", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  gw.searches.length = 0;
  const a = await ASK(owner, "الأسبوع", { sources: ["app"] });
  const texts = a.json.results.map((x) => x.snippet);
  expect(texts.some((t) => t.includes("أسبوع من اليوم"))).toBe(true);     // typed «الأسبوع» matched «بعد أسبوع»: the prefix-stripped variant
  expect(gw.searches.length).toBeGreaterThan(1);
  expect(gw.searches.length).toBeLessThanOrEqual(4);                    // typed + at most three variants
  expect(gw.searches[0].query).toBe("الأسبوع");                          // typed first
  // typed-query matches rank before variant-only matches
  const firstVariantOnly = a.json.results.findIndex((x) => !x.snippet.includes("الأسبوع"));
  const lastTyped = a.json.results.map((x) => x.snippet.includes("الأسبوع")).lastIndexOf(true);
  if (firstVariantOnly >= 0) expect(lastTyped).toBeLessThan(firstVariantOnly);
  gw.searches.length = 0;
  const m = await ASK(owner, "مستشفى", { sources: ["app"] });
  expect(m.json.results.some((x) => x.snippet.includes("المستشفى الكبير"))).toBe(true); // «مستشفى» -> «المستشفى»
  expect(m.json.results.some((x) => x.snippet.includes("مستشفى الأطفال"))).toBe(true);
  gw.searches.length = 0;
  const w = await ASK(owner, "على", { sources: ["app"] });
  expect(w.json.results.some((x) => x.snippet.includes("اعتمد على الخطة"))).toBe(true);
  expect(w.json.results.some((x) => x.snippet.includes("بعلي"))).toBe(false);     // «علي» is a name: «على» is never respelled
  expect(gw.searches.length).toBe(1);                                              // a function word gets no variants
  // order is deterministic: the same question twice gives the same answer
  const a2 = await ASK(owner, "الأسبوع", { sources: ["app"] });
  expect(a2.json.results.map((x) => x.messageId)).toEqual(a.json.results.map((x) => x.messageId));
});

test("date filters narrow the answer by the message time; the 40-day-old row is outside «30 days»", async ({ owner }) => {
  const all = await ASK(owner, "الأسبوع", { sources: ["app"] });
  expect(all.json.results.some((x) => x.snippet.includes("الماضي"))).toBe(true);
  const month = await ASK(owner, "الأسبوع", { sources: ["app"], from_ms: NOW - 30 * DAY });
  expect(month.json.results.some((x) => x.snippet.includes("الماضي"))).toBe(false);
  expect(month.json.results.length).toBeGreaterThan(0);
  expect(month.json.results.every((x) => x.at >= NOW - 30 * DAY)).toBe(true);
  const win = await ASK(owner, "الأسبوع", { from_ms: NOW - 2.2 * DAY, to_ms: NOW - 1.2 * DAY });
  expect(win.json.results.length).toBeGreaterThan(0);
  expect(win.json.results.every((x) => x.at >= NOW - 2.2 * DAY && x.at <= NOW - 1.2 * DAY)).toBe(true);
  expect((await ASK(owner, "الأسبوع", { from_ms: NOW, to_ms: NOW - 1 })).status).toBe(400);
});

test("indexing and truncated come from the engine through both tiers", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  gw.indexing = true;
  try { const r = await ASK(owner, "الأسبوع", { sources: ["app"] }); expect(r.json.indexing).toBe(true); } finally { gw.indexing = false; }
  expect((await ASK(owner, "الأسبوع", { sources: ["app"] })).json.indexing).toBe(false);
  // more matches than one answer holds: truncated
  const many = await owner.thread("كثير", Array.from({ length: 40 }, (_, i) => ({ role: "user", text: `رسالة كثيرة رقم ${i} عن التقرير`, at: NOW - i * 1000 })));
  expect(many).toMatch(/^[0-9a-f]{32}$/);
  // app only = the engine's B4 body (no `include`): its limit is 20; with the owner's other sources in play the extended body's limit is 25
  const t = await ASK(owner, "التقرير", { sources: ["app"] });
  expect(t.json.results.length).toBe(20);
  const t2 = await ASK(owner, "التقرير");
  expect(t2.json.results.length).toBe(25);
  expect(t2.json.truncated).toBe(true);
  const small = await ASK(owner, "مستشفى", { sources: ["whatsapp_owner"] });
  expect(small.json.truncated).toBe(false);
});

test("snippets are redacted end to end: container paths, tokens and secrets never reach the browser", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  const SECRETS = ["sk-live-abcdef0123456789abcdef0123456789", "ghp_0123456789abcdefghijklmnopqrstuvwxyz12", "Bearer eyJhbGciOiJIUzI1NiJ9.payloadpayload.sigsigsig", "/data/.openclaw/state/credentials.json",
    "/app/secret-config.js", "API_KEY=hunter2hunter2", "password: S3cr3tValue!", "0123456789abcdef0123456789abcdef0123456789abcdef", "ملف:/data/workspace/x.txt"];
  const text = `الأسبوع PLANTED ${SECRETS.join(" | ")}`;
  const keys = (await ASK(owner, "ignored")).status; void keys;
  gw.searchRows = (_q, keysAsked) => keysAsked.filter((k) => k === WA_OWNER_KEY || k.startsWith("agent:main:app:owner:")).slice(0, 2)
    .map((k, i) => ({ sessionKey: k, messageId: `plant${String(i).padStart(6, "0")}`, role: "assistant", timestamp: NOW - i, snippet: text }));
  try {
    const r = await ASK(owner, "الأسبوع PLANTED");
    expect(r.status).toBe(200);
    expect(r.json.results.length).toBeGreaterThan(0);
    for (const s of ["sk-live", "ghp_", "eyJhbGci", "credentials.json", "/data/", "/app/", "hunter2", "S3cr3tValue", "0123456789abcdef0123456789abcdef"]) expect(r.text).not.toContain(s);
    expect(r.json.results.every((x) => x.snippet.length <= 400)).toBe(true);
  } finally { gw.searchRows = null; }
});

test("the engine's own rate limit (120 a minute for the extended body) is a 429 rate_limited through both tiers, and clears", async ({ owner, stack }) => {
  const gw = stack.engine.gw; gw.searches.length = 0;
  let first429 = -1, status = [];
  for (let i = 0; i < 135 && first429 < 0; i++) {
    const r = await ASK(owner, "على", { sources: ["app"] });   // a function word: exactly one engine call per search
    status.push(r.status);
    if (r.status === 429) { first429 = i; expect(r.json.error).toBe("rate_limited"); expect(r.headers.get("retry-after")).toBe("15"); }
  }
  expect(first429).toBeGreaterThan(0);
  expect(status.slice(0, first429).every((s) => s === 200)).toBe(true);
  expect(gw.searches.length).toBeLessThanOrEqual(120);          // the engine refused BEFORE calling the gateway
});

test("a failing gateway search is a clean 502 for the typed query (no engine text); a slow one is cut by the API's budget; a failing variant keeps what was found", async ({ owner, stack }) => {
  const gw = stack.engine.gw;
  await stack.engine.restart();                                  // a fresh engine process: the previous test used this minute's rate-limit budget
  gw.failSearch = 1;
  const r = await ASK(owner, "الأسبوع", { sources: ["app"] });
  expect([502, 503]).toContain(r.status);
  expect(r.text).not.toMatch(/search unavailable|agent:|gateway/i);
  expect((await ASK(owner, "الأسبوع", { sources: ["app"] })).status).toBe(200);
  // a gateway that hangs: the API gives up inside its ~4 s budget (the typed query gets at most 8 s), never the engine's 25 s
  gw.searchDelayMs = 12_000;
  const t0 = Date.now();
  const slow = await ASK(owner, "الأسبوع", { sources: ["app"] });
  const took = Date.now() - t0;
  gw.searchDelayMs = 0;
  expect([502, 503, 200]).toContain(slow.status);
  expect(took).toBeLessThan(10_000);
  // the typed query answers, then a variant fails: the answer keeps what was found and says truncated
  await tick(100);
  gw.searches.length = 0;
  gw.searchRows = () => { if (gw.searches.length >= 2) throw Object.assign(new Error("boom"), { code: "unavailable" }); return null; };
  try {
    const part = await ASK(owner, "الأسبوع", { sources: ["app"] });
    expect(part.status).toBe(200);
    expect(part.json.results.length).toBeGreaterThan(0);
    expect(part.json.truncated).toBe(true);
  } finally { gw.searchRows = null; }
});

test("the group and every other key are also closed on the READ route (the read-only viewer)", async ({ owner }) => {
  for (const key of [WA_GROUP_KEY, WA_OTHER_KEY, OTHER_AGENT_KEY, OTHER_AGENT_OWNER_DM_KEY, CRON_KEY]) {
    const r = await owner.get(`history?key=${encodeURIComponent(key)}`);
    expect([400, 403, 404]).toContain(r.status);
    for (const m of FOREIGN) expect(r.text).not.toContain(m);
  }
  const v = await owner.get("viewer?source=whatsapp_owner");
  expect(v.status).toBe(200); expect(v.json.key).toBe(WA_OWNER_KEY);
  expect((await owner.get("viewer?source=main")).json.key).toBe(MAIN_KEY);
  const h = await owner.get(`history?key=${encodeURIComponent(WA_OWNER_KEY)}`);
  expect(h.status).toBe(200);
});
