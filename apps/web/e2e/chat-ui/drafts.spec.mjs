// P2-B5-3 drafts in WebKit: per conversation (A → B → A), across a reload (with the tag), cleared by a send, cleared by an «unknown»
// send while the text stays in its bubble, gone after sign-out; a photo picked in A is not in B's composer.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";

const PNG = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEUlEQVR4nGOosDmBFTEMLQkACvNfAewFCf4AAAAASUVORK5CYII=", "base64");

test("a draft belongs to its conversation and survives a reload; a send clears it", async ({ owner, page }) => {
  const A = await owner.api.thread("مسودة أ", historyRows(2));
  const B = await owner.api.thread("مسودة ب", historyRows(2));
  await openChat(page, owner.web, A);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  await box.fill("نص كتبته في أ ولم أرسله");
  await openChat(page, owner.web, B);
  await expect(page.locator(".chat-head .who-name")).toHaveText("مسودة ب");
  await expect(box).toHaveValue("");
  await box.fill("وهذا في ب");
  await openChat(page, owner.web, A);
  await expect(page.locator(".chat-head .who-name")).toHaveText("مسودة أ");
  await expect(box).toHaveValue("نص كتبته في أ ولم أرسله");
  await expect(page.locator(".draft-tag")).toHaveText("مسودة محفوظة على هذا الجهاز");
  await openChat(page, owner.web, A); // a full reload of the conversation (B4: /chat alone opens the legacy one)
  await expect(box).toHaveValue("نص كتبته في أ ولم أرسله");
  // the draft is never sent by itself
  await tick(1500);
  expect(owner.engine.state.threads.get(A)?.rows.some((r) => r.text.includes("نص كتبته"))).toBe(false);
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".chat-log")).toContainText("رد باشت على: نص كتبته في أ ولم أرسله", { timeout: 20_000 });
  await expect(box).toHaveValue("");
  await openChat(page, owner.web, A); await tick(800);
  await expect(box).toHaveValue("");
});

test("an «unknown» send: the composer is empty and the text lives in its bubble (no double send through the draft)", async ({ owner, page }) => {
  const A = await owner.api.thread("غير مؤكدة", historyRows(2));
  await openChat(page, owner.web, A);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  await box.fill("أرسل الفاتورة #cut");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  const bubble = page.locator(".bubble.send-pending");
  await bubble.waitFor({ timeout: 20_000 });
  await expect(bubble).toContainText("أرسل الفاتورة #cut");
  await expect(box).toHaveValue("");
  await openChat(page, owner.web, A); await tick(800);
  await expect(box).toHaveValue("");
});

test("a photo picked in one conversation is not in another's composer", async ({ owner, page }) => {
  const A = await owner.api.thread("صورة أ", historyRows(2));
  const B = await owner.api.thread("صورة ب", historyRows(2));
  await openChat(page, owner.web, A);
  await page.locator('input[type=file][aria-label="إضافة مرفقات من الجهاز"]').setInputFiles({ name: "p.png", mimeType: "image/png", buffer: PNG });
  await expect(page.locator(".composer img")).toHaveCount(1, { timeout: 15_000 });
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await page.locator("dialog[open] .thread-item", { hasText: "صورة ب" }).locator(".thread-open").click();
  await expect(page.locator(".chat-head .who-name")).toHaveText("صورة ب");
  await expect(page.locator(".composer img")).toHaveCount(0);
  void B;
});

test("sign-out wipes the drafts on this device", async ({ owner, page }) => {
  const A = await owner.api.thread("قبل الخروج", historyRows(2));
  await openChat(page, owner.web, A);
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("مسودة سرية");
  await page.getByRole("textbox", { name: "اكتب رسالة" }).blur();
  await tick(600);
  expect(await page.evaluate(() => localStorage.getItem("safwan-drafts-v1") ?? "")).toContain("مسودة سرية");
  await page.goto(`${owner.web}/settings`);
  await page.getByRole("button", { name: "خروج", exact: true }).first().click();
  await page.locator("dialog[open]").getByRole("button", { name: "خروج", exact: true }).click();
  await page.waitForURL(/\/login/, { timeout: 20_000 });
  expect(await page.evaluate(() => localStorage.getItem("safwan-drafts-v1"))).toBeNull();
});
