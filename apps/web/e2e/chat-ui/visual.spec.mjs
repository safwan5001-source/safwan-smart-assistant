// P2-B5-8 visual regression (D-B5-6): five states × light/dark × the three iPhone widths, WebKit only, test data only (fixed rows
// and times; what moves — times, the live status, the BASHT tab's orb — is masked). Baselines live in __screenshots__/webkit and
// change only with --update-snapshots, reviewed as images in the pull request.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";
import { TABLE_REPLY } from "../chat-fixtures.mjs";

test.skip(({ browserName }) => browserName !== "webkit", "baselines are WebKit's (Safari's engine)");
const at = Date.UTC(2026, 10, 28, 6, 0);
const seeded = () => [...historyRows(4, { endAt: at }),
  { role: "user", text: "وزّع السائقين على أيام الأسبوع حسب الطلبات", at: at + 60_000 },
  { role: "assistant", text: TABLE_REPLY, at: at + 120_000, provider: "anthropic", model: "claude-opus-4-5" }];
const mask = (page) => [page.locator("time"), page.locator(".chat-status"), page.locator(".bottom-nav .agent-orb"), page.locator(".bsheet-body .model-busy")];
const shot = async (page, name) => {
  await page.evaluate(() => document.fonts.ready);
  await tick(400);
  for (const scheme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: scheme });
    await expect(page.locator("html")).toHaveAttribute("data-theme", scheme);
    await tick(700);
    await expect(page).toHaveScreenshot(`${name}-${scheme}.png`, { mask: mask(page) });
  }
  await page.emulateMedia({ colorScheme: "light" });
};

test("1 a conversation with a table", async ({ owner, page }) => {
  const tid = await owner.api.thread("خطة توزيع الأسبوع", seeded());
  await openChat(page, owner.web, tid);
  await expect(page.locator(".md-tablebox")).toBeVisible();
  await shot(page, "1-chat");
});
test("2 the «+» sheet", async ({ owner, page }) => {
  const tid = await owner.api.thread("خطة توزيع الأسبوع", seeded());
  await openChat(page, owner.web, tid);
  await page.getByRole("button", { name: "إضافة إلى الرسالة" }).click();
  await expect(page.locator("dialog[open] .plus-tiles")).toBeVisible();
  await page.locator("dialog[open] .bsheet-body").focus().catch(() => {});
  await shot(page, "2-plus");
});
test("3 the model sheet", async ({ owner, page }) => {
  const tid = await owner.api.thread("خطة توزيع الأسبوع", seeded());
  await openChat(page, owner.web, tid);
  await page.locator(".model-chip").click();
  await expect(page.locator("dialog[open] [role=radiogroup]")).toBeVisible();
  await shot(page, "3-model");
});
test("4 a new conversation", async ({ owner, page }) => {
  const tid = await owner.api.thread("محادثة جديدة");
  await openChat(page, owner.web, tid);
  await expect(page.locator(".chat-empty")).toBeVisible();
  await shot(page, "4-new");
});
test("5 an «unknown» message", async ({ owner, page }) => {
  const tid = await owner.api.thread("خطة توزيع الأسبوع", seeded());
  await openChat(page, owner.web, tid);
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("أرسل الجدول لمشرف الفترة المسائية #cut");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".bubble.send-pending")).toBeVisible({ timeout: 20_000 });
  await page.getByRole("textbox", { name: "اكتب رسالة" }).blur();
  await shot(page, "5-unknown");
});
