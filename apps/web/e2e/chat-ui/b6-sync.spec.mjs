// B6-2 / B6-4 (W): live sync across TWO devices of the same owner, on the real B4 stack (real API, real BFF, fake engine) with the B6 test
// double in front of the API (e2e/b6-shim.mjs), or the REAL chain with BASHT_ENGINE_DIR (fixtures.mjs b6Control). Two browser contexts = two sessions = two devices.
//   · a message answered on A appears on B within the poll window, once, without a reload
//   · unread appears on B (a dot), clears when B opens the conversation, and A sees it read at its next refresh
//   · a hidden tab stops polling; coming back re-reads and continues
//   · a second concurrent poll of one device gets 429 busy and the page handles it quietly
//   · the capability off: no poll, no dot (today's behaviour)
import { test, expect, openChat, historyRows, plainHttpCookies, tick } from "./fixtures.mjs";

test.use({ stackOptions: { b6: true } });

/** A second device: a new context (its own cookies) with the project's phone settings, signed in as the same owner. */
async function secondDevice(browser, owner, testInfo) {
  const u = testInfo.project.use;
  const ctx = await browser.newContext({ viewport: u.viewport, userAgent: u.userAgent, deviceScaleFactor: u.deviceScaleFactor, isMobile: u.isMobile, hasTouch: u.hasTouch,
    locale: u.locale, timezoneId: u.timezoneId, reducedMotion: u.reducedMotion });
  const headers = { origin: owner.web, "sec-fetch-site": "same-origin" };
  owner.b6.watch(ctx);
  const r = await ctx.request.post(`${owner.web}/api/auth/login/code`, { headers, data: { code: owner.stack.ownerCode, remember: true } });
  if (r.status() !== 200) throw new Error(`login ${r.status()}`);
  await plainHttpCookies(ctx);
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror (B):", e.message));
  return { ctx, page };
}
const polls = (engine) => engine.state.calls.filter((c) => c.method === "GET" && /^\/events\?/.test(c.path));
const longPolls = (engine) => polls(engine).filter((c) => /wait=20/.test(c.path));
const engineMessages = (page) => page.locator('article[id^="m-"]');
// the fake engine answers «رد باشت على: <the question>», so a question's text is in TWO rows: ask for the owner's row or the reply's
const userRow = (page, text) => page.locator('article.bubble.user[id^="m-"]', { hasText: text });
const replyRow = (page, text) => page.locator('article.bubble.assistant[id^="m-"]', { hasText: "رد باشت على: " + text });
/** The engine's request log is cumulative across the tests of this file: take a mark BEFORE the page opens, then wait for a NEW long poll
 *  (wait 20 = past the baseline, so an event emitted now is one the page will see). */
const mark = (engine) => longPolls(engine).length;
const polling = (engine, since) => expect.poll(() => longPolls(engine).length, { timeout: 25_000 }).toBeGreaterThan(since);

test("a message answered on A appears on B within the poll window — once, without a reload", async ({ owner, page, browser }, testInfo) => {
  const tid = await owner.api.thread("مشاركة بين الجهازين", historyRows(4));
  await owner.b6.readAll();
  await openChat(page, owner.web, tid);
  const b = await secondDevice(browser, owner, testInfo);
  try {
    const m = mark(owner.engine);
    await openChat(b.page, owner.web, tid);
    await b.page.evaluate(() => { window.__noReload = "same page"; });
    await expect(engineMessages(b.page)).toHaveCount(4, { timeout: 15_000 });
    await polling(owner.engine, m);
    const before = 4;
    const historyCalls = () => owner.engine.state.calls.filter((c) => /^\/threads\/[^/]+\/history/.test(c.path)).length;
    const h0 = historyCalls();

    // device A asks; the engine answers (a chat.final event with this conversation's id reaches the feed)
    await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("سؤال من الجهاز الأول");
    await page.getByRole("button", { name: "إرسال", exact: true }).click();

    await expect(userRow(b.page, "سؤال من الجهاز الأول")).toHaveCount(1, { timeout: 20_000 });
    await expect(replyRow(b.page, "سؤال من الجهاز الأول")).toHaveCount(1, { timeout: 10_000 });
    await expect(engineMessages(b.page)).toHaveCount(before + 2, { timeout: 10_000 }); // the question and the answer: exactly two new rows
    await tick(1500);                                                                   // and nothing more arrives late (no duplicate)
    await expect(engineMessages(b.page)).toHaveCount(before + 2);
    const texts = await engineMessages(b.page).allInnerTexts();
    expect(new Set(texts.map((t) => t.trim())).size).toBe(texts.length);                // every row once
    expect(await b.page.evaluate(() => window.__noReload)).toBe("same page");           // the page itself was never reloaded
    // only the NEWEST page of the open conversation was re-read (50 rows, no cursor), a handful of times at most
    const newCalls = owner.engine.state.calls.filter((c) => /^\/threads\/[^/]+\/history/.test(c.path)).slice(h0);
    expect(newCalls.length).toBeLessThanOrEqual(4);
    expect(newCalls.every((c) => !/before=|around=/.test(c.path))).toBe(true);
    // A's own list/turn is intact too
    await expect(userRow(page, "سؤال من الجهاز الأول")).toHaveCount(1, { timeout: 15_000 });
    await expect(replyRow(page, "سؤال من الجهاز الأول")).toHaveCount(1, { timeout: 15_000 });
  } finally { await b.ctx.close(); }
});

test("reading position: a reply that arrives while B is reading older messages does not move B's scroll", async ({ owner, page, browser }, testInfo) => {
  const tid = await owner.api.thread("موضع القراءة", historyRows(40));
  await owner.b6.readAll();
  await openChat(page, owner.web, tid);
  const b = await secondDevice(browser, owner, testInfo);
  try {
    const m = mark(owner.engine);
    await openChat(b.page, owner.web, tid);
    await polling(owner.engine, m);
    const log = b.page.locator(".chat-log");
    await log.evaluate((el) => { el.scrollTop = Math.max(0, el.scrollHeight / 3); el.dispatchEvent(new Event("scroll")); });
    await tick(1200); // (the list notes «the reader left the bottom» on its next frame: a loaded machine needs a moment)
    await log.evaluate((el) => el.dispatchEvent(new Event("scroll")));
    await tick(500);
    const anchor = b.page.locator('article[id^="m-"]').nth(8);
    const topOf = async () => (await anchor.boundingBox()).y;
    // the position is measured once the page has stopped settling (the conversation's own late layout), never mid-motion
    let y0 = await topOf();
    for (let i = 0; i < 20; i++) { await tick(250); const y = await topOf(); if (Math.abs(y - y0) < 0.5) break; y0 = y; }
    await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("رد أثناء قراءتك");
    await page.getByRole("button", { name: "إرسال", exact: true }).click();
    await expect(replyRow(b.page, "رد أثناء قراءتك")).toHaveCount(1, { timeout: 20_000 });
    expect(Math.abs((await topOf()) - y0)).toBeLessThanOrEqual(2); // the reader stayed exactly where they were
  } finally { await b.ctx.close(); }
});

test("a new engine run (epoch) re-reads the screen: a change made while the feed was restarting still shows up", async ({ owner, page }) => {
  const tid = await owner.api.thread("إعادة تشغيل", historyRows(2));
  await owner.b6.readAll();
  const m = mark(owner.engine);
  await openChat(page, owner.web, tid);
  await polling(owner.engine, m);
  // rows appear in the conversation while the engine restarts: the old ring and its ids are gone, so no event says so
  owner.engine.seed(tid, [{ role: "assistant", text: "رد وصل أثناء إعادة التشغيل", at: Date.now() }]);
  owner.engine.restartFeed("fedcba98");
  await expect(engineMessages(page).filter({ hasText: "رد وصل أثناء إعادة التشغيل" })).toHaveCount(1, { timeout: 20_000 });
});
