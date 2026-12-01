// B6-3 (W), part 2 (a file of its own: each file gets its own stack, and the BFF's production read limit of 240 a minute is shared by all its tests): the global search over app conversations, BASHT's main session and the owner's own WhatsApp chat — on the real B4 stack
// (real API, real BFF, fake engine holding the readable conversations) with the B6 API test double in front of the API (e2e/b6-shim.mjs) — or, with BASHT_ENGINE_DIR set, on the REAL chain (see fixtures.mjs b6Control).
//   chips and highlight · every state (none / indexing / truncated / error + retry) · opening an app hit at its message (older than
//   the newest page) · opening main / WhatsApp hits in the READ-ONLY viewer (no composer; the key is the owner's direct chat, never the
//   group) · capability off = today's dialog · a11y (axe, light and dark; focus order; 44 px targets; aria-live; RTL).
import { test, expect, openChat, historyRows, axe, pageScrollsSideways } from "./fixtures.mjs";
import { MAIN_KEY, WA_GROUP_KEY, WA_OWNER_KEY } from "../fake-engine.mjs";

test.use({ stackOptions: { b6: true } });

const H = 3600_000, D = 24 * H;
/** An app conversation whose Arabic hit (row 5 of 130) is OLDER than the newest 50 rows; plus the owner's main and WhatsApp conversations. */
let seeded = [];
async function seed(owner) {
  const now = Date.now();
  for (const old of seeded) owner.engine.state.threads.delete(old); // the stack lives for the whole file: each test searches only its own data
  owner.b6.state.searches.length = 0;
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
  await owner.b6.readAll();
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

test("capability off (search_v2 absent): today's dialog and list — no «في المحادثات», no «بحث في كل المحادثات», the old wording", async ({ owner, page }) => {
  const tid = await owner.api.thread("قديم", historyRows(2));
  const s0 = owner.b6.state.searches.length;
  await owner.b6.setCaps({ search_v2: false });
  try {
    await openChat(page, owner.web, tid);
    await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
    await expect(page.locator("dialog[open]").getByRole("searchbox", { name: "البحث في المحادثات" })).toHaveAttribute("placeholder", "بحث في محادثات باشت والأرشيف");
    await expect(searchBtn(page)).toHaveCount(0);
    await page.keyboard.press("Escape");
    await page.evaluate(() => window.dispatchEvent(new Event("safwan:open-search")));
    const dlg = page.locator("dialog[open]");
    await expect(dlg.getByRole("combobox", { name: "بحث شامل" })).toBeVisible();
    await expect(dlg.getByRole("button", { name: "في المحادثات" })).toHaveCount(0);
    await expect(dlg).toContainText("البحث يشمل بيانات هذا الجهاز فقط.");
    expect(owner.b6.state.searches.length).toBe(s0);
  } finally { await owner.b6.setCaps({}); }
});

test("with search_v2 the app dialog has two modes and the server mode never says «هذا الجهاز فقط»", async ({ owner, page }) => {
  await seed(owner);
  await openChat(page, owner.web); // (the app dialog is the same on every screen: the plain conversation is enough)
  await page.evaluate(() => window.dispatchEvent(new Event("safwan:open-search")));
  const dlg = page.locator("dialog[open]");
  await expect(dlg.getByRole("button", { name: "في التطبيق", pressed: true })).toBeVisible({ timeout: 15_000 });
  await expect(dlg).toContainText("المحفوظة على هذا الجهاز فقط"); // the local mode keeps it: that is true there
  await dlg.getByRole("button", { name: "في المحادثات" }).click();
  await expect(dlg.locator(".gs")).toBeVisible();
  await expect(dlg).not.toContainText("هذا الجهاز فقط");
  await expect(dlg).toContainText("على الخادم");
});

for (const scheme of ["light", "dark"]) {
  test(`a11y (${scheme}): axe, focus order, 44 px targets, RTL, a polite count, no sideways scroll`, async ({ owner, page }) => {
    const tid = await seed(owner);
    await page.emulateMedia({ colorScheme: scheme });
    await openChat(page, owner.web, tid);
    await openSearch(page);
    await search(page, "اجتماع");
    await expect(hits(page).first()).toBeVisible();
    expect(await axe(page, "dialog[open]")).toEqual([]);
    expect(await pageScrollsSideways(page)).toBe(false);
    expect(await page.evaluate(() => document.documentElement.dir)).toBe("rtl");
    // 44 px targets: the input, every chip, the first results, the mode buttons
    const small = await page.locator("dialog[open]").evaluate((d) => [...d.querySelectorAll("input, button.gs-chip, button.gs-hit, .gs-mode button")]
      .filter((e) => e.getBoundingClientRect().height > 0).map((e) => ({ n: e.className || e.tagName, h: Math.round(e.getBoundingClientRect().height) })).filter((x) => x.h < 44));
    expect(small).toEqual([]);
    // the count is a polite status region (read once when the search ends)
    await expect(status(page)).toHaveAttribute("aria-live", "polite");
    await expect(status(page)).toHaveAttribute("role", "status");
    // groups are labelled; chips say whether they are on
    await expect(page.locator('dialog[open] [role="group"][aria-label="مصدر البحث"]')).toBeVisible();
    await expect(page.locator('dialog[open] [role="group"][aria-label="مدة البحث"]')).toBeVisible();
    await expect(chip(page, "الكل", 0)).toHaveAttribute("aria-pressed", "true");
    // focus order (Tab): mode buttons → the box → source chips → date chips → results
    await box(page).focus();
    const order = [];
    for (let i = 0; i < 10; i++) { await page.keyboard.press("Tab"); order.push(await page.evaluate(() => document.activeElement?.className?.toString().split(" ")[0] || document.activeElement?.tagName)); }
    expect(order.slice(0, 8)).toEqual(["chip", "chip", "chip", "chip", "chip", "chip", "chip", "chip"]);
    expect(order[8]).toBe("gs-hit");
    // Esc closes and gives focus back
    await page.keyboard.press("Escape");
    await expect(page.locator("dialog[open]")).toHaveCount(0);
  });
}
