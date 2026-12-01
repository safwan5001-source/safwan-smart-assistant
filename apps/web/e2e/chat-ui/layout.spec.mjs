// P2-B5-1 the structure: one header (the h1), the app's top bar hidden on /chat only, the composer inside the screen, nothing
// scrolls sideways at 320/375/390/430, axe clean (no serious/critical), light and dark.
import { test, expect, axe, openChat, pageScrollsSideways, historyRows } from "./fixtures.mjs";

test("one header: the title is the h1; the app's top bar is hidden here and shown elsewhere", async ({ owner, page }) => {
  const tid = await owner.api.thread("خطة توزيع الأسبوع", historyRows(8));
  await openChat(page, owner.web, tid);
  await expect(page.locator("h1")).toHaveCount(1);
  await expect(page.locator("h1")).toHaveText("خطة توزيع الأسبوع");
  await expect(page.locator(".topbar")).toBeHidden();
  const head = await page.locator(".chat-head").boundingBox();
  expect(head.y).toBeLessThanOrEqual(1);
  expect(head.height).toBeGreaterThanOrEqual(56);
  expect(head.height).toBeLessThanOrEqual(64);
  await expect(page.locator(".chat-head small")).toHaveCount(1);
  // the composer is fully inside the screen, above the bottom bar
  const vp = page.viewportSize();
  const comp = await page.locator(".composer").boundingBox();
  const nav = await page.locator(".bottom-nav").boundingBox();
  expect(comp.y + comp.height).toBeLessThanOrEqual(nav.y + 1);
  expect(comp.y).toBeGreaterThan(head.y + head.height);
  expect(nav.y + nav.height).toBeLessThanOrEqual(vp.height + 1);
  // another route keeps the app's top bar
  await page.goto(`${owner.web}/tasks`);
  await expect(page.locator(".topbar")).toBeVisible();
});

test("the composer stays in place when focus moves to one of its buttons (no first-tap loss)", async ({ owner, page }) => {
  const tid = await owner.api.thread("ثبات المحرّر", historyRows(4));
  await openChat(page, owner.web, tid);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  const before = await page.locator(".composer").boundingBox();
  await box.click();
  const focused = await page.locator(".composer").boundingBox();
  expect(Math.abs(focused.y - before.y)).toBeLessThanOrEqual(1);
});

for (const width of [320, 375, 390, 430]) {
  test(`nothing scrolls the page sideways at ${width} px, light and dark, and axe finds no serious issue`, async ({ owner, page }) => {
    await page.setViewportSize({ width, height: 800 });
    const tid = await owner.api.thread(`عرض ${width} بعنوان طويل جدًا لاختبار القطع في الرأس`, historyRows(6));
    owner.engine.seed(tid, [{ role: "assistant", text: "| a | b | c | d | e | f | g |\n|---|---|---|---|---|---|---|\n| 1,240 | 2 | 3 | 4 | 5 | 6 | long cell text here |", at: Date.UTC(2026, 10, 28, 9, 1), provider: "anthropic", model: "claude-opus-4-5" }]);
    await openChat(page, owner.web, tid);
    for (const scheme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: scheme }); // the app follows the system theme live (no reload)
      await expect(page.locator("html")).toHaveAttribute("data-theme", scheme);
      await expect(page.locator(".md-table")).toBeVisible();
      expect(await pageScrollsSideways(page)).toBe(false);
      const headRight = await page.locator(".chat-head").evaluate((el) => el.scrollWidth <= el.clientWidth + 1);
      expect(headRight).toBe(true);
      expect(await axe(page)).toEqual([]);
    }
  });
}
