// B6-2 / B6-4 (W): live sync across TWO devices of the same owner, on the real B4 stack (real API, real BFF, fake engine) with the B6 test
// double in front of the API (e2e/b6-shim.mjs). Two browser contexts = two sessions = two devices.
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
  const r = await ctx.request.post(`${owner.web}/api/auth/login/code`, { headers, data: { code: owner.stack.ownerCode, remember: true } });
  if (r.status() !== 200) throw new Error(`login ${r.status()}`);
  await plainHttpCookies(ctx);
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror (B):", e.message));
  return { ctx, page };
}
const polls = (engine) => engine.state.calls.filter((c) => c.method === "GET" && /^\/events\?/.test(c.path));
const longPolls = (engine) => polls(engine).filter((c) => /wait=20/.test(c.path));
// the fake engine answers «رد باشت على: <the question>», so a question's text is in TWO rows: ask for the owner's row or the reply's
const userRow = (page, text) => page.locator('article.bubble.user[id^="m-"]', { hasText: text });
const replyRow = (page, text) => page.locator('article.bubble.assistant[id^="m-"]', { hasText: "رد باشت على: " + text });
/** The engine's request log is cumulative across the tests of this file: take a mark BEFORE the page opens, then wait for a NEW long poll
 *  (wait 20 = past the baseline, so an event emitted now is one the page will see). */
const mark = (engine) => longPolls(engine).length;
const polling = (engine, since) => expect.poll(() => longPolls(engine).length, { timeout: 25_000 }).toBeGreaterThan(since);

// (second half of the sync tests: a file of its own, because each file gets its own stack and the BFF's production read limit of 240 a minute is shared by all the tests of a file)
test("unread: appears on B when A's reply lands in another conversation, clears at once when B opens it, A sees it read at its next refresh", async ({ owner, page, browser }, testInfo) => {
  const t1 = await owner.api.thread("الأولى", historyRows(2));
  const t2 = await owner.api.thread("الثانية", historyRows(2));
  owner.shim.readAll();
  await openChat(page, owner.web, t1);
  const b = await secondDevice(browser, owner, testInfo);
  try {
    const m = mark(owner.engine);
    await openChat(b.page, owner.web, t2);               // B reads the OTHER conversation
    await polling(owner.engine, m);
    const sheet = (p) => p.getByRole("button", { name: "المحادثات والأرشيف" });
    const row = (p, tid) => p.locator(`dialog[open] li.thread-item[data-tid="${tid}"]`);
    // A asks in the first conversation (a slow reply) and moves on to the second one before it lands
    await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("سؤال طويل #slow");
    await page.getByRole("button", { name: "إرسال", exact: true }).click();
    await sheet(page).click();
    await page.locator('dialog[open] li.thread-item[data-tid="' + t2 + '"] .thread-open').click();
    await page.locator(".chat-head .who-name", { hasText: "الثانية" }).waitFor();

    // the reply lands (≈6 s): B's list comes back from the API saying the first conversation is unread (B did not poll the list itself:
    // the sync event made it) — then the sheet shows a dot, a bolder title, and «غير مقروءة» for a screen reader
    await b.page.waitForResponse(async (r) => {
      if (!/\/api\/basht\/threads\?tab=active/.test(r.url())) return false;
      try { return (await r.json()).threads.some((t) => t.tid === t1 && t.unread === true); } catch { return false; }
    }, { timeout: 40_000 });
    // (A's own page is still reading the finished turn's result for a moment, and the API counts that as activity: let it settle, so
    //  what B reads below is really the last activity of this conversation)
    await tick(2500);
    await sheet(b.page).click();
    await expect(row(b.page, t1).locator(".thread-dot")).toHaveCount(1);
    await expect(row(b.page, t1)).toContainText("غير مقروءة");
    await expect(row(b.page, t2)).not.toHaveAttribute("data-unread", "true"); // the one B is reading is never unread
    expect(await row(b.page, t1).locator("strong").evaluate((e) => Number(getComputedStyle(e).fontWeight))).toBeGreaterThanOrEqual(700);

    // B opens it: the dot goes at once (before any answer), threads/read confirms ONCE
    const reads0 = owner.shim.state.readCalls.length;
    await row(b.page, t1).locator(".thread-open").click();
    await b.page.locator(".chat-head .who-name", { hasText: "الأولى" }).waitFor();
    await sheet(b.page).click();
    await expect(row(b.page, t1)).not.toHaveAttribute("data-unread", "true");
    await b.page.keyboard.press("Escape");
    await expect.poll(() => owner.shim.state.readCalls.length - reads0).toBe(1);
    expect(owner.shim.state.readCalls.at(-1).tid).toBe(t1);

    // A has not looked since: its list still says unread until it refreshes (focus / visible / any conversation event) — then it is read.
    // (the list re-reads on focus at most every 1.5 s: coming back to the page is tried a few times, as a person would)
    let cleared = false;
    for (let i = 0; i < 5 && !cleared; i++) {
      await tick(1700);
      const answer = page.waitForResponse((r) => /\/api\/basht\/threads\?tab=active/.test(r.url()), { timeout: 5000 }).catch(() => null);
      await page.evaluate(() => { window.dispatchEvent(new Event("focus")); });
      const r = await answer;
      cleared = !!r && (await r.json()).threads.some((t) => t.tid === t1 && t.unread === false);
    }
    expect(cleared).toBe(true);
    await sheet(page).click();
    await expect(page.locator(`dialog[open] li.thread-item[data-tid="${t1}"]`)).not.toHaveAttribute("data-unread", "true", { timeout: 10_000 });
  } finally { await b.ctx.close(); }
});

test("a hidden tab stops polling (the request in flight is dropped); coming back re-reads the conversation and polls again", async ({ owner, page, browser }, testInfo) => {
  const tid = await owner.api.thread("مخفي", historyRows(2));
  owner.shim.readAll();
  await openChat(page, owner.web, tid);
  const b = await secondDevice(browser, owner, testInfo);
  try {
    const m = mark(owner.engine);
    const bRequests = [];
    b.page.on("request", (r) => { if (r.url().includes("/api/basht/events")) bRequests.push(Date.now()); });
    await openChat(b.page, owner.web, tid);
    await polling(owner.engine, m);
    const hide = (v) => b.page.evaluate((state) => { Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state }); document.dispatchEvent(new Event("visibilitychange")); }, v);
    await hide("hidden");
    await tick(500);
    const seen = bRequests.length; // (A keeps polling too: only B's own requests are counted)
    // A answers something while B is hidden: B must not poll, so it does not learn of it yet
    await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("وأنت مخفي");
    await page.getByRole("button", { name: "إرسال", exact: true }).click();
    await expect(replyRow(page, "وأنت مخفي")).toHaveCount(1, { timeout: 20_000 });
    await tick(2500);
    expect(bRequests.length).toBe(seen);                                                  // no new request from B while hidden
    await expect(userRow(b.page, "وأنت مخفي")).toHaveCount(0);
    // back on screen (after a while): the conversation is re-read and the poll resumes
    await tick(3200);
    await hide("visible");
    await expect(replyRow(b.page, "وأنت مخفي")).toHaveCount(1, { timeout: 15_000 });
    await expect.poll(() => bRequests.length, { timeout: 15_000 }).toBeGreaterThan(seen);
  } finally { await b.ctx.close(); }
});

test("a second concurrent poll of one device gets 429 busy, and the page handles it quietly", async ({ owner, page, context }) => {
  const tid = await owner.api.thread("مشغول", historyRows(2));
  owner.shim.readAll();
  const m = mark(owner.engine);
  await openChat(page, owner.web, tid);
  await polling(owner.engine, m);
  const headers = { origin: owner.web, "sec-fetch-site": "same-origin" };
  // the same cookies = the same device: its long poll is in flight, so a second one is refused at once
  const r = await context.request.post(`${owner.web}/api/basht/events`, { headers, data: { after: 0, wait: 20 } });
  expect(r.status()).toBe(429);
  expect(await r.json()).toEqual({ error: "busy" });
  // a second TAB of the same device: its poll is refused too — nothing is shown, nothing breaks
  const errors = [];
  const tab = await context.newPage();
  const tabPolls = [];
  tab.on("request", (r) => { if (r.url().includes("/api/basht/events")) tabPolls.push(r.url()); });
  tab.on("pageerror", (e) => errors.push(e.message));
  tab.on("console", (m) => { if (m.type() === "error" && !/429|Failed to load resource/.test(m.text())) errors.push(m.text()); });
  await openChat(tab, owner.web, tid);
  await tick(3000);
  expect(errors).toEqual([]);
  expect(tabPolls).toEqual([]); // the leader (the first tab, holding the Web Lock) polls; this tab does not even ask — no busy loop
  await expect(tab.locator('[role="alert"]:not(:empty)')).toHaveCount(0); // (the toast region is always there, empty)
  await expect(tab.getByRole("textbox", { name: "اكتب رسالة" })).toBeEnabled();
  await tab.close();
  // the first page still works and still polls
  await expect(page.locator('[role="alert"]:not(:empty)')).toHaveCount(0);
});

test("the capability off (sync_v1 and read_state absent): no poll, no dot — the screen is what it was", async ({ owner, page }) => {
  const tid = await owner.api.thread("بلا مزامنة", historyRows(2));
  owner.shim.state.caps.sync_v1 = false; owner.shim.state.caps.read_state = false; owner.shim.state.caps.search_v2 = false;
  owner.shim.markUnread(tid);
  const eventRequests = [];
  page.on("request", (r) => { if (r.url().includes("/api/basht/events")) eventRequests.push(r.url()); });
  await tick(800); // (a page of an earlier test may still be closing its poll)
  const e0 = owner.shim.state.eventCalls, r0 = owner.shim.state.readCalls.length;
  await openChat(page, owner.web, tid);
  await tick(3000);
  expect(eventRequests).toEqual([]);
  expect(owner.shim.state.eventCalls).toBe(e0);
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await expect(page.locator("dialog[open] .thread-dot")).toHaveCount(0);
  await expect(page.locator("dialog[open] li.thread-item[data-unread]")).toHaveCount(0);
  expect(owner.shim.state.readCalls.length).toBe(r0);
  owner.shim.state.caps.sync_v1 = true; owner.shim.state.caps.read_state = true; owner.shim.state.caps.search_v2 = true;
});
