// B7 (W) with the files capability OFF — the rollback path: the REAL API with BASHT_FILES off (the engine still offers files.v1): the
// «+» sheet and /files are exactly today's, the document picker is not even in the page, and the BFF's document routes answer 404
// files_unavailable without calling anything.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";

test.use({ stackOptions: { b6: true, b7: true, flags: { BASHT_FILES: false } } });
const plus = (page) => page.getByRole("button", { name: "إضافة إلى الرسالة" });
const sheet = (page) => page.locator("dialog[open].bottom-dialog");

test("capability off: the «+» sheet and /files are today's (no «إلى باشت», no tabs); the message input never offers documents", async ({ owner, page }) => {
  const st = await owner.api.get("engine-status");
  expect(st.capabilities?.files_v1).toBeUndefined();
  const tid = await owner.api.thread("بلا ملفات", historyRows(2));
  await openChat(page, owner.web, tid);
  await plus(page).click();
  await expect(sheet(page)).toContainText("يُحفظ على جهازك فقط");
  await expect(sheet(page).getByRole("button", { name: /^إلى باشت/ })).toHaveCount(0);
  await expect(sheet(page).locator(".plus-tile")).toHaveCount(3);
  await expect(sheet(page)).toContainText("وإرسالها إلى باشت قريبًا");
  await page.keyboard.press("Escape");
  await expect(page.locator('input[aria-label="ملفات إلى باشت"]')).toHaveCount(0);
  await page.goto(`${owner.web}/files`);
  await expect(page.getByRole("heading", { name: "ملفاتي" })).toBeVisible();
  await tick(1500);
  await expect(page.getByRole("tablist")).toHaveCount(0);
  await expect(page.locator(".dropzone")).toBeVisible();
  const r = await page.request.post(`${owner.web}/api/basht/files/list`, { headers: { origin: owner.web, "sec-fetch-site": "same-origin" }, data: {} });
  expect(r.status()).toBe(404);
  expect(owner.engine.state.fileUploads).toEqual([]);
});
