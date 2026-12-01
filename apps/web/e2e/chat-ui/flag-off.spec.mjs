// B5 with the B4 flag OFF (BASHT_THREADS unset on the API: the legacy single conversation, the rollback path): the same header,
// composer, «+» and model chip work; the legacy list and its «محادثة جديدة» are there; no thread route is ever called.
import { test, expect, axe, tick } from "./fixtures.mjs";

test.use({ stackOptions: { apiThreads: false } });

test("flag off: «باشت», the legacy list, the chip on the legacy model state, a send, «+», axe", async ({ owner, page }) => {
  const status = page.waitForResponse((r) => r.url().includes("/api/auth/status"));
  await page.goto(`${owner.web}/chat`); await status;
  await expect(page.locator(".chat-head .who-name")).toHaveText("باشت", { timeout: 20_000 });
  await expect(page.locator("h1")).toHaveText("باشت");
  await expect(page.locator(".model-chip")).toBeVisible();
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  // the fake engine has no legacy send route: the honest path shows — the engine refuses, nothing is claimed, the draft stays
  await box.fill("مرحبا من الوضع القديم");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".composer [role=alert]")).toBeVisible({ timeout: 20_000 });
  await expect(box).toHaveValue("مرحبا من الوضع القديم");
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await expect(page.locator("dialog[open]")).toContainText("المحادثة الرئيسية");
  await expect(page.locator("dialog[open] .thread-list")).toHaveCount(0);
  await expect(page.locator("dialog[open]").getByRole("button", { name: "محادثة جديدة" })).toHaveCount(1);
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "إضافة إلى الرسالة" }).click();
  await expect(page.locator("dialog[open].bottom-dialog")).toContainText("يُحفظ على جهازك فقط");
  expect(await axe(page)).toEqual([]);
  await page.keyboard.press("Escape");
  await tick(300);
  expect(owner.engine.state.calls.some((c) => c.path.startsWith("/threads"))).toBe(false);
});
