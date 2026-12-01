// P2-B5-0: the harness itself — the conversation screen opens on the real stack at every width, with the engine's data, in both
// themes; nothing scrolls the page sideways. (The B5 behaviour is tested in the step files next to this one.)
import { test, expect, openChat, pageScrollsSideways, historyRows } from "./fixtures.mjs";

test("the conversation opens with seeded history, light and dark, without sideways scrolling", async ({ owner, page }) => {
  const tid = await owner.api.thread("دخان", historyRows(6));
  await openChat(page, owner.web, tid);
  for (const scheme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: scheme });
    await expect(page.locator("article").filter({ hasText: "إجابة تجريبية رقم 6" })).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("data-theme", scheme);
    expect(await pageScrollsSideways(page)).toBe(false);
  }
});
