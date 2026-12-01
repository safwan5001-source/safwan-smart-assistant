// P2-B5-4 the «+» sheet in WebKit: opens and closes by its button, Esc, the backdrop and a drag; the focus goes back to «+»; «الصور»
// opens the chooser from inside the tap; the camera input asks for the camera; a quick command fills only; axe with the sheet open.
import { test, expect, axe, openChat, historyRows, tick } from "./fixtures.mjs";

test("«+»: open/close four ways, focus back to «+», the chooser from the tap, quick fill, axe", async ({ owner, page }) => {
  const tid = await owner.api.thread("إضافة", historyRows(2));
  await openChat(page, owner.web, tid);
  const plus = page.getByRole("button", { name: "إضافة إلى الرسالة" });
  const sheet = page.locator("dialog[open].bottom-dialog");
  const isPlusFocused = () => page.evaluate(() => document.activeElement?.getAttribute("aria-label") === "إضافة إلى الرسالة");

  await plus.click(); await expect(sheet).toBeVisible();
  for (const scheme of ["light", "dark"]) { await page.emulateMedia({ colorScheme: scheme }); expect(await axe(page)).toEqual([]); }
  await sheet.getByRole("button", { name: "إغلاق" }).click(); await expect(sheet).toHaveCount(0);
  expect(await isPlusFocused()).toBe(true);

  await plus.click(); await expect(sheet).toBeVisible();
  await page.keyboard.press("Escape"); await expect(sheet).toHaveCount(0);
  expect(await isPlusFocused()).toBe(true);

  await plus.click(); await expect(sheet).toBeVisible();
  await page.mouse.click(20, 40); // the backdrop above the sheet
  await expect(sheet).toHaveCount(0);

  await plus.click(); await expect(sheet).toBeVisible();
  const grip = await sheet.locator(".bsheet-drag").boundingBox();
  await page.mouse.move(grip.x + grip.width / 2, grip.y + 10); await page.mouse.down();
  await page.mouse.move(grip.x + grip.width / 2, grip.y + 60, { steps: 4 });
  await page.mouse.move(grip.x + grip.width / 2, grip.y + 180, { steps: 6 }); await page.mouse.up();
  await expect(sheet).toHaveCount(0);

  // «الصور»: the file chooser opens from inside the tap
  await plus.click(); await expect(sheet).toBeVisible();
  const chooser = page.waitForEvent("filechooser", { timeout: 5000 });
  await sheet.getByRole("button", { name: /^الصور/ }).click();
  const fc = await chooser;
  expect(fc.isMultiple()).toBe(true);
  await expect(page.locator('input[aria-label="التقاط صورة"]')).toHaveAttribute("capture", "environment");
  await expect(page.locator('input[aria-label="التقاط صورة"]')).toHaveAttribute("accept", "image/*");

  // a quick command fills the draft and sends nothing
  const sends = owner.engine.sendCalls();
  await plus.click(); await expect(sheet).toBeVisible();
  await sheet.getByRole("button", { name: /\/مهمة/ }).click();
  await expect(sheet).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: "اكتب رسالة" })).toHaveValue("/مهمة ");
  await tick(800);
  expect(owner.engine.sendCalls()).toBe(sends);
});
