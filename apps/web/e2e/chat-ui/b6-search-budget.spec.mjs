// B6-3 (W): the search BUDGET of the global search dialog — seven quick chip taps are ONE request, two letters ask nothing, a 429 is a quiet note with ONE automatic retry.
// A file of its own (each file gets its own stack): on the real chain the BFF's production read limit (240 a minute, shared by every test of a file) is reached by the
// earlier tests of b6-search.spec when they run back to back, and this test must not meet a rate limit that is not its own.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";
import { MAIN_KEY, WA_OWNER_KEY } from "../fake-engine.mjs";

test.use({ stackOptions: { b6: true } });

const D = 24 * 3600_000;
async function seed(owner) {
  const now = Date.now();
  owner.b6.state.searches.length = 0;
  const tid = await owner.api.thread("اجتماعات الأسبوع", [{ role: "user", text: "هل تم تحديد موعد الاجتماع مع سالم؟", at: now - 4 * D }, { role: "assistant", text: "نعم، الاجتماع مع سالم يوم الأحد.", at: now - 4 * D + 60_000 }, ...historyRows(4)]);
  owner.engine.seedKey(MAIN_KEY, [{ role: "user", text: "ذكّرني باجتماع مجلس الإدارة", at: now - 9 * D }]);
  owner.engine.seedKey(WA_OWNER_KEY, [{ role: "user", text: "لا تنسَ الاجتماع غدًا", at: now - 7 * D }]);
  await owner.b6.readAll();
  return tid;
}
const searchBtn = (page) => page.getByRole("button", { name: "بحث في كل المحادثات" });
async function openSearch(page) {
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await searchBtn(page).click();
  await page.locator("dialog[open] .gs").waitFor();
  await page.locator("dialog[open]").getByRole("button", { name: "في المحادثات", pressed: true }).waitFor();
}
const box = (page) => page.locator("dialog[open]").getByRole("searchbox", { name: "ابحث في المحادثات" });
const hits = (page) => page.locator("dialog[open] button.gs-hit");

test("the search budget: 7 quick chip taps are ONE request; two letters ask nothing; a 429 is a quiet note with one automatic retry", async ({ owner, page }) => {
  const tid = await seed(owner);
  await openChat(page, owner.web, tid);
  await openSearch(page);
  const n = () => owner.b6.state.searches.length;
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
  expect(owner.b6.state.searches.at(-1).sources).toEqual(["whatsapp_owner"]);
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
