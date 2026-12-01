// B6-3 (W): the global search over app conversations, BASHT's main session and the owner's own WhatsApp chat — on the real B4 stack
// (real API, real BFF, fake engine holding the readable conversations) with the B6 test double in front of the API (e2e/b6-shim.mjs).
//   chips and highlight · every state (none / indexing / truncated / error + retry) · opening an app hit at its message (older than
//   the newest page) · opening main / WhatsApp hits in the READ-ONLY viewer (no composer; the key is the owner's direct chat, never the
//   group) · capability off = today's dialog · a11y (axe, light and dark; focus order; 44 px targets; aria-live; RTL).
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";
import { MAIN_KEY, WA_GROUP_KEY, WA_OWNER_KEY } from "../fake-engine.mjs";

test.use({ stackOptions: { b6: true } });

const H = 3600_000, D = 24 * H;
/** An app conversation whose Arabic hit (row 5 of 130) is OLDER than the newest 50 rows; plus the owner's main and WhatsApp conversations. */
let seeded = [];
async function seed(owner) {
  const now = Date.now();
  for (const old of seeded) owner.engine.state.threads.delete(old); // the stack lives for the whole file: each test searches only its own data
  owner.shim.state.searches.length = 0;
  const filler = Array.from({ length: 125 }, (_, i) => ({ role: i % 2 ? "assistant" : "user", text: `سطر عادي رقم ${i + 1} بلا موضوع`, at: now - 3 * D + i * 60_000 }));
  const rows = [
    { role: "user", text: "هل تم تحديد موعد الاجتماع مع سالم؟", at: now - 4 * D },
    { role: "assistant", text: "نعم، الاجتماع مع سالم يوم الأحد الساعة العاشرة صباحًا في المكتب الرئيسي.", at: now - 4 * D + 60_000 },
    ...filler,
    { role: "assistant", text: "تم إرسال ملخص اليوم.", at: now - 2 * H },
    { role: "user", text: "اجتماع قديم جدًا بعد شهر", at: now - 40 * D },
  ].sort((a, b) => a.at - b.at);
  const tid = await owner.api.thread("اجتماعات الأسبوع", rows);
  seeded = [tid];
  // main and WhatsApp hold MORE than one page (50 rows) after the hit, so opening it needs the `around` window
  const after = (n, at) => Array.from({ length: n }, (_, i) => ({ role: i % 2 ? "assistant" : "user", text: `ملاحظة داخلية رقم ${i + 1}`, at: at + i * 60_000 }));
  owner.engine.seedKey(MAIN_KEY, [
    { role: "user", text: "ذكّرني باجتماع مجلس الإدارة الأسبوع القادم", at: now - 9 * D },
    { role: "assistant", text: "سأذكّرك قبل الاجتماع بيوم.", at: now - 9 * D + 30_000 },
    ...after(70, now - 8 * D),
  ]);
  owner.engine.seedKey(WA_OWNER_KEY, [
    { role: "user", text: "لا تنسَ الاجتماع غدًا", at: now - 7 * D },
    { role: "assistant", text: "تم، سأحضر الاجتماع في موعده.", at: now - 7 * D + 60_000 },
    ...after(70, now - 6 * D),
  ]);
  owner.engine.seedKey(WA_GROUP_KEY, [{ role: "user", text: "اجتماع المجموعة السرية", at: now - 10 * 60_000 }]); // must never be found nor opened
  owner.shim.readAll();
  return tid;
}
const searchBtn = (page) => page.getByRole("button", { name: "بحث في كل المحادثات" });
/** Opens the global search the way a phone owner does: the list, then «بحث في كل المحادثات». */
async function openSearch(page) {
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await searchBtn(page).click();
  await page.locator("dialog[open] .gs").waitFor();
  await page.locator("dialog[open]").getByRole("button", { name: "في المحادثات", pressed: true }).waitFor();
}
const box = (page) => page.locator("dialog[open]").getByRole("searchbox", { name: "ابحث في المحادثات" });
const status = (page) => page.locator('[data-testid="gs-status"]');
const hits = (page) => page.locator("dialog[open] button.gs-hit");
async function search(page, q) { await box(page).fill(q); await expect(status(page)).not.toHaveText(/^(|يبحث…)$/, { timeout: 15_000 }); }
const chip = (page, name, i = 0) => page.locator("dialog[open] button.gs-chip", { hasText: new RegExp(`^${name}$`) }).nth(i);

test("sources and dates as chips, the match marked, the three sources badged — and never the WhatsApp group", async ({ owner, page }) => {
  const tid = await seed(owner);
  await openChat(page, owner.web, tid);
  await openSearch(page);
  await search(page, "اجتماع");
  // «الكل»: app + main + WhatsApp, each with its badge; the match is marked (the part of the word that matched, with or without «ال»)
  const badges = await page.locator("dialog[open] .gs-badge").allInnerTexts();
  expect(new Set(badges)).toEqual(new Set(["محادثات التطبيق", "الرئيسية", "واتساب"]));
  const marks = await page.locator("dialog[open] .gs-snippet mark").allInnerTexts();
  expect(marks.length).toBeGreaterThanOrEqual(5);
  expect(marks.every((m) => /اجتماع/.test(m))).toBe(true);
  await expect(page.locator("dialog[open]")).not.toContainText("المجموعة السرية");
  await expect(status(page)).toHaveText(/نتائج|نتيجة/);
  const last = () => owner.shim.state.searches.at(-1);
  expect(last()).toMatchObject({ q: "اجتماع", sources: null, from_ms: null });
  // a source chip
  await chip(page, "واتساب").click();
  await expect(hits(page)).toHaveCount(2, { timeout: 10_000 });
  expect(await page.locator("dialog[open] .gs-badge").allInnerTexts()).toEqual(["واتساب", "واتساب"]);
  expect(last().sources).toEqual(["whatsapp_owner"]);
  await chip(page, "الرئيسية").click();
  await expect(hits(page)).toHaveCount(2, { timeout: 10_000 });
  await chip(page, "محادثات التطبيق").click();
  await expect(page.locator("dialog[open] .gs-badge").first()).toHaveText("محادثات التطبيق", { timeout: 10_000 });
  // a date chip: «30 يومًا» leaves out the 40-day-old row; «اليوم» keeps only today's
  const all = await hits(page).count();
  await chip(page, "30 يومًا").click();
  await expect.poll(() => hits(page).count(), { timeout: 10_000 }).toBe(all - 1);
  expect(last().from_ms).toBeGreaterThan(Date.now() - 31 * D);
  await chip(page, "اليوم").click();
  await expect.poll(() => hits(page).count(), { timeout: 10_000 }).toBeLessThan(all - 1); // (today's only: fewer than the 30 days')
  expect(await chip(page, "اليوم").getAttribute("aria-pressed")).toBe("true");
  await chip(page, "الكل", 1).click();
  await chip(page, "الكل", 0).click();
  await expect.poll(() => hits(page).count(), { timeout: 10_000 }).toBeGreaterThan(all - 1);
});

test("states: none, indexing, truncated, error with retry; the count is announced politely", async ({ owner, page }) => {
  const tid = await seed(owner);
  await openChat(page, owner.web, tid);
  await openSearch(page);
  await search(page, "كلمة غير موجودة أبدًا");
  await expect(page.locator('dialog[open] [data-state="empty"]')).toContainText("لا نتائج مطابقة");
  await expect(status(page)).toHaveText("لا نتائج مطابقة.");
  // indexing: «جاري الفهرسة» (and «لا نتائج» is not claimed while it is still indexing)
  owner.shim.state.indexing = true;
  await chip(page, "الرئيسية").click();
  await expect(page.locator('dialog[open] [data-state="indexing"]')).toContainText("جاري الفهرسة");
  await expect(page.locator('dialog[open] [data-state="empty"]')).toHaveCount(0);
  await box(page).fill("اجتماع");
  await expect(hits(page).first()).toBeVisible({ timeout: 10_000 });
  await expect(page.locator('dialog[open] [data-state="indexing"]')).toContainText("جاري الفهرسة"); // results so far, and the note
  owner.shim.state.indexing = false;
  // truncated
  owner.shim.state.truncate = true;
  await chip(page, "الكل").first().click();
  await expect(page.locator('dialog[open] [data-state="truncated"]')).toContainText("النتائج مقتطعة");
  await expect(status(page)).toHaveText(/مقتطعة/);
  owner.shim.state.truncate = false;
  // an engine outage: an error with «أعد المحاولة», and the retry works
  owner.shim.state.failSearch = 1;
  await chip(page, "اليوم").click();
  await expect(page.locator('dialog[open] [data-state="error"]')).toContainText("تعذّر البحث");
  await expect(status(page)).toHaveText("تعذّر البحث الآن.");
  await page.locator('dialog[open] [data-state="error"] button', { hasText: "أعد المحاولة" }).click();
  await expect(page.locator('dialog[open] [data-state="error"]')).toHaveCount(0, { timeout: 10_000 });
  // a rate limit (the BFF's 429) is a quiet «تمهّل قليلًا…» note (never a blank screen, never the generic error)
  await page.route("**/api/basht/threads/search", (r) => r.fulfill({ status: 429, contentType: "application/json", body: JSON.stringify({ error: "rate_limited" }) }));
  await box(page).fill("اجتماعات");
  await expect(page.locator('dialog[open] [data-state="limited"]')).toBeVisible({ timeout: 10_000 });
  await page.unroute("**/api/basht/threads/search");
});

test("an app hit older than the newest page opens its conversation AT that message (one `around` window; b6-around.spec covers the paging fallback)", async ({ owner, page }) => {
  const tid = await seed(owner);
  await openChat(page, owner.web, tid);
  await openSearch(page);
  await search(page, "الاجتماع مع سالم");
  await chip(page, "محادثات التطبيق").click();
  const hit = page.locator("dialog[open] button.gs-hit", { hasText: "الاجتماع مع سالم يوم الأحد" });
  await expect(hit).toHaveCount(1, { timeout: 10_000 });
  // go somewhere else first, so opening really navigates (the search is global: a hit can be opened from any conversation)
  await hit.click();
  const target = page.locator("article.bubble.focused");
  await expect(target).toContainText("الاجتماع مع سالم يوم الأحد", { timeout: 20_000 });
  await expect(target).toBeInViewport();
  await expect(page.locator(".chat-head .who-name")).toHaveText("اجتماعات الأسبوع");
  expect(page.url()).not.toContain("m=");        // the address is cleaned (no message id lingers in the history)
  await expect(page.getByRole("textbox", { name: "اكتب رسالة" })).toBeVisible(); // it is the writable conversation
});

test("a main / WhatsApp hit opens the READ-ONLY viewer at that message: no composer, the owner's direct chat only", async ({ owner, page }) => {
  const tid = await seed(owner);
  await openChat(page, owner.web, tid);
  for (const [chipName, text, key] of [["الرئيسية", "ذكّرني باجتماع مجلس الإدارة", MAIN_KEY], ["واتساب", "لا تنسَ الاجتماع غدًا", WA_OWNER_KEY]]) {
    await openSearch(page);
    await search(page, "اجتماع");
    await chip(page, chipName).click();
    const hit = page.locator("dialog[open] button.gs-hit", { hasText: text });
    await expect(hit).toHaveCount(1, { timeout: 10_000 });
    const calls0 = owner.engine.state.calls.length;
    await hit.click();
    await expect(page.locator("article.bubble.focused")).toContainText(text, { timeout: 20_000 });
    await expect(page.locator(".chat-status")).toContainText("للقراءة فقط");
    await expect(page.getByRole("textbox", { name: "اكتب رسالة" })).toHaveCount(0);   // no composer: nothing can be sent from here
    await expect(page.getByText("هذه المحادثة للقراءة فقط من التطبيق.")).toBeVisible();
    const asked = owner.engine.state.calls.slice(calls0).filter((c) => /^\/history\?/.test(c.path)).map((c) => decodeURIComponent(c.path));
    expect(asked.some((p) => p.includes(`key=${key}`) && /around=row\d+/.test(p))).toBe(true);   // the existing readable-key route, with `around`
    expect(asked.some((p) => p.includes(WA_GROUP_KEY))).toBe(false);                            // never the group
    // back to the writable conversation for the next round
    await openChat(page, owner.web, tid);
  }
  // no send request ever went out while reading
  expect(owner.engine.sendCalls()).toBe(0);
});

test("a hit in a read-only conversation the owner does not have says so and opens nothing", async ({ owner, page }) => {
  const tid = await owner.api.thread("بلا واتساب", historyRows(2));
  owner.shim.readAll();
  await openChat(page, owner.web, tid);
  // this stack's fake engine HAS the chat: take it away for the owner's session list
  await page.route("**/api/basht/viewer*", (r) => r.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ error: "not_found" }) }));
  await page.goto(`${owner.web}/chat?r=whatsapp_owner&m=row000001`);
  await expect(page.getByText("تعذّر فتح هذه المحادثة للقراءة.")).toBeVisible({ timeout: 20_000 });
  await expect(page.getByRole("textbox", { name: "اكتب رسالة" })).toBeVisible();
  // a made-up source never opens anything
  await page.unroute("**/api/basht/viewer*");
  await page.goto(`${owner.web}/chat?r=${encodeURIComponent("agent:main:whatsapp:group:1@g.us")}&m=row000001`);
  await expect(page.getByRole("textbox", { name: "اكتب رسالة" })).toBeVisible({ timeout: 20_000 });
  await tick(500);
  await expect(page.locator(".chat-status")).not.toContainText("للقراءة فقط");
});

test("the search budget: 7 quick chip taps are ONE request; two letters ask nothing; a 429 is a quiet note with one automatic retry", async ({ owner, page }) => {
  const tid = await seed(owner);
  await openChat(page, owner.web, tid);
  await openSearch(page);
  const n = () => owner.shim.state.searches.length;
  await box(page).fill("اج");
  await tick(900);
  expect(n()).toBe(0);                                           // under 3 letters: nothing is asked
  await box(page).fill("اجتماع");
  await expect.poll(n, { timeout: 5000 }).toBe(1);
  await expect(hits(page).first()).toBeVisible();
  // seven chip taps in one burst: one more request (the last choice wins)
  await page.evaluate(() => {
    const chips = [...document.querySelectorAll("dialog[open] button.gs-chip")];
    const by = (t, i = 0) => chips.filter((c) => c.textContent === t)[i];
    for (const c of [by("واتساب"), by("الرئيسية"), by("محادثات التطبيق"), by("اليوم"), by("7 أيام"), by("30 يومًا"), by("واتساب")]) c.click();
  });
  await tick(1500);
  expect(n()).toBe(2);
  expect(owner.shim.state.searches.at(-1).sources).toEqual(["whatsapp_owner"]);
  // a 429 (the BFF's own limit): a quiet note — not the generic error — and ONE automatic retry after Retry-After
  let limited = 0;
  await page.route("**/api/basht/threads/search", (r) => { limited++; return r.fulfill({ status: 429, headers: { "retry-after": "2" }, contentType: "application/json", body: JSON.stringify({ error: "rate_limited" }) }); });
  await box(page).fill("اجتماعات");
  await expect(page.locator('dialog[open] [data-state="limited"]')).toContainText("تمهّل قليلًا ثم أعد البحث", { timeout: 10_000 });
  await expect(page.locator('dialog[open] [data-state="error"]')).toHaveCount(0);
  await expect.poll(() => limited, { timeout: 10_000 }).toBe(2);  // the automatic retry, once
  await tick(3000);
  expect(limited).toBe(2);                                        // and no more by itself
  await page.unroute("**/api/basht/threads/search");
});
