// P2-B5-7 messages in WebKit: a wide table scrolls sideways inside itself (never the log, never the page), Arabic and English tables
// keep their direction, numbers read left-to-right, a long report reads as one full-width reply, the first screen fills only.
import { test, expect, axe, openChat, historyRows, pageScrollsSideways, tick } from "./fixtures.mjs";
import { TABLE_REPLY } from "../chat-fixtures.mjs";

const at = Date.UTC(2026, 10, 28, 9, 0);
test("tables: sideways inside their box only; Arabic RTL / English LTR; numeric cells LTR; copy and expand", async ({ owner, page }) => {
  const tid = await owner.api.thread("جداول", [
    { role: "user", text: "جدول التوزيع", at },
    { role: "assistant", text: TABLE_REPLY, at: at + 1000, provider: "anthropic", model: "claude-opus-4-5" },
    { role: "assistant", text: "| Region | Orders | Change |\n|---|---|---|\n| North | 1,240 | -2.5% |\n| South | 980 | +4.0% |", at: at + 2000, provider: "anthropic", model: "claude-opus-4-5" },
  ]);
  await openChat(page, owner.web, tid);
  const ar = page.locator(".md-tablebox").first(), en = page.locator(".md-tablebox").nth(1);
  await expect(ar).toHaveAttribute("dir", "rtl");
  await expect(en).toHaveAttribute("dir", "ltr");
  await expect(ar.locator("td.num").first()).toHaveAttribute("dir", "ltr");
  await expect(ar.locator("td.first").first()).toHaveText("الأحد");
  const region = ar.locator(".md-table");
  const m = await region.evaluate((el) => ({ sw: el.scrollWidth, cw: el.clientWidth, sh: el.scrollHeight, ch: el.clientHeight }));
  expect(m.sw).toBeGreaterThan(m.cw); // wider than the screen: it scrolls sideways…
  expect(m.sh).toBeLessThanOrEqual(m.ch + 1); // …and never vertically inside the log (A16)
  await region.scrollIntoViewIfNeeded();
  const logTop = await page.locator(".chat-log").evaluate((el) => el.scrollTop);
  const box = await region.boundingBox();
  // (mobile WebKit has no wheel and Playwright no swipe: the table is scrolled sideways directly; a real swipe is on the device list)
  await region.evaluate((el) => { el.scrollBy({ left: -300 }); });
  await tick(300);
  expect(await region.evaluate((el) => Math.abs(el.scrollLeft))).toBeGreaterThan(0);
  expect(await page.locator(".chat-log").evaluate((el) => el.scrollTop)).toBe(logTop);
  expect(await pageScrollsSideways(page)).toBe(false);
  // the first column stays in place while the rest moves
  const firstX = await ar.locator("td.first").first().evaluate((el) => el.getBoundingClientRect().x);
  expect(Math.abs(firstX - (box.x + box.width - (await ar.locator("td.first").first().evaluate((el) => el.getBoundingClientRect().width))))).toBeLessThanOrEqual(2);
  await ar.getByRole("button", { name: "توسيع الجدول" }).click();
  await expect(page.locator("dialog[open] .md-table-big")).toBeVisible();
  expect(await axe(page)).toEqual([]);
  await page.keyboard.press("Escape");
});

test("a long report is one full-width reply; long code folds; light and dark pass axe", async ({ owner, page }) => {
  const tid = await owner.api.thread("تقرير", historyRows(2));
  await openChat(page, owner.web, tid);
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("التقرير الأسبوعي #report");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator("article.bubble.assistant:not(.streaming)").filter({ hasText: "ملخص الأسبوع" })).toBeVisible({ timeout: 20_000 });
  await expect(page.locator(".bubble.streaming")).toHaveCount(0, { timeout: 20_000 });
  const reply = page.locator("article.bubble.assistant").filter({ hasText: "ملخص الأسبوع" });
  const w = await reply.evaluate((el) => el.getBoundingClientRect().width);
  const logW = await page.locator(".log-inner").evaluate((el) => el.getBoundingClientRect().width);
  expect(w).toBeGreaterThan(logW - 8);
  await expect(reply.getByRole("button", { name: /عرض الكل \(36 سطرًا\)/ })).toBeVisible();
  await expect(page.locator("article h2.sr-only").first()).toHaveText(/^(أنت|باشت)،/);
  for (const scheme of ["light", "dark"]) { await page.emulateMedia({ colorScheme: scheme }); expect(await axe(page)).toEqual([]); }
});

test("a new conversation: the first screen offers suggestions that only fill the composer", async ({ owner, page }) => {
  const tid = await owner.api.thread("جديدة");
  await openChat(page, owner.web, tid);
  await expect(page.locator(".chat-empty-title")).toHaveText("مرحبًا، بماذا نبدأ؟");
  await expect(page.locator(".suggest-card")).toHaveCount(4);
  const sends = owner.engine.sendCalls();
  await page.locator(".suggest-card", { hasText: "أضف مهمة" }).click();
  await expect(page.getByRole("textbox", { name: "اكتب رسالة" })).toHaveValue("/مهمة ");
  await tick(600);
  expect(owner.engine.sendCalls()).toBe(sends);
});
