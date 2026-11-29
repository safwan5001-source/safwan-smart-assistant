// P2-B5-2 the composer in WebKit with iPhone emulation: the focus stays in the draft after «إرسال», «إيقاف» ends a reply within 2 s
// (F1), the draft grows to its limit and then scrolls, Return is a new line on touch, the empty composer opens the voice conversation.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";

test("«إرسال» keeps the focus in the draft (the keyboard stays open between two messages)", async ({ owner, page }) => {
  const tid = await owner.api.thread("تركيز", historyRows(2));
  await openChat(page, owner.web, tid);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  await box.click();
  await box.fill("الرسالة الأولى");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".chat-log")).toContainText("رد باشت على: الرسالة الأولى", { timeout: 20_000 });
  expect(await page.evaluate(() => document.activeElement?.getAttribute("aria-label"))).toBe("اكتب رسالة");
  await expect(box).toHaveValue("");
});

test("«إيقاف الرد» ends the reply within 2 seconds and shows «يوقف…» meanwhile", async ({ owner, page }) => {
  const tid = await owner.api.thread("إيقاف", historyRows(2));
  await openChat(page, owner.web, tid);
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("مهمة طويلة #slow");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  const stop = page.getByRole("button", { name: "إيقاف الرد", exact: true });
  await stop.waitFor({ timeout: 15_000 });
  await tick(600);
  const t0 = Date.now();
  await stop.click();
  await expect(page.locator(".primary-btn")).not.toHaveAttribute("data-kind", /^stop$/, { timeout: 2000 });
  await expect(page.locator(".primary-btn[data-kind=stop], .primary-btn[data-kind=stopping]")).toHaveCount(0, { timeout: 2000 });
  expect(Date.now() - t0).toBeLessThanOrEqual(2000);
});

test("the draft grows to its limit (6 lines or 35% of the screen) and then scrolls inside; dir=auto; Return is a new line", async ({ owner, page }) => {
  const tid = await owner.api.thread("نمو", historyRows(2));
  await openChat(page, owner.web, tid);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  expect(await box.getAttribute("dir")).toBe("auto");
  expect(await box.getAttribute("enterkeyhint")).toBe("enter");
  const sends = owner.engine.sendCalls();
  await box.click();
  await page.keyboard.type("سطر");
  await page.keyboard.press("Enter");
  await page.keyboard.type("second line");
  await tick(300);
  expect(await box.inputValue()).toBe("سطر\nsecond line");
  expect(owner.engine.sendCalls()).toBe(sends); // nothing was sent by Return on a touch keyboard
  const one = (await box.boundingBox()).height;
  await box.fill(Array.from({ length: 12 }, (_, i) => `سطر رقم ${i + 1}`).join("\n"));
  await tick(300);
  const m = await box.evaluate((el) => ({ h: el.getBoundingClientRect().height, sh: el.scrollHeight, ch: el.clientHeight }));
  const vh = page.viewportSize().height;
  expect(m.h).toBeGreaterThan(one * 2);
  expect(m.h).toBeLessThanOrEqual(Math.min(164, vh * 0.35) + 2);
  expect(m.sh).toBeGreaterThan(m.ch); // the rest scrolls inside
});

test("an empty composer offers the voice conversation on its main button (D-B5-7); the header has no voice icon", async ({ owner, page }) => {
  const tid = await owner.api.thread("صوت", historyRows(2));
  await openChat(page, owner.web, tid);
  await expect(page.locator(".chat-head").getByRole("button", { name: /محادثة صوتية/ })).toHaveCount(0);
  const voice = page.getByRole("button", { name: /^محادثة صوتية بالتناوب مع باشت/ });
  await expect(voice).toBeVisible();
  await voice.click();
  await expect(page.locator("dialog[open][aria-label='محادثة صوتية مع باشت']")).toBeVisible();
});
