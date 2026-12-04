// B7 (W): documents to BASHT, end to end in WebKit iPhone emulation (SE / 13 / 15 Pro Max) — NO test double between the browser and the
// engine: the real BFF (its STREAMED upload route), the REAL API with BASHT_FILES on (its streamed signature check, migration 0009,
// RLS, the library, names in history, search by name) and the fake engine's document store (e2e/fake-engine.mjs `files: true`).
// The API must carry the B7 routes: this repository's after the merge, or B7_API_DIR=<a checkout with them> before it (skipped otherwise).
//   upload happy path (progress → «يقرأ باشت الملف…» → ready, warnings BEFORE the send) · send · the message chip after (original name,
//   notes) · download · cancel · retry with the same Idempotency-Key · offline mid-upload → «أكمل الرفع» · /files tabs, search with Arabic
//   folding, filters, delete with confirmation · global search «ملفات» · capability off = today's sheet and /files · axe light/dark.
// Screenshots (small PNGs, CSS pixels) go to docs/verification/b7/ when B7_SHOTS=1.
import { mkdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { test, expect, openChat, historyRows, axe, pageScrollsSideways, tick } from "./fixtures.mjs";
import { apiHasFiles, root } from "../threads-stack.mjs";

test.use({ stackOptions: { b6: true, b7: true } });
test.skip(!apiHasFiles(), "the API has no B7 routes here: set B7_API_DIR to a checkout that has them");
/** The owner's library through the BFF (what the API stored: names, states). */
const library = async (owner, body = {}) => owner.api.post("files/list", body);
const engineUploads = (owner) => owner.engine.state.fileUploads;

const SHOTS = process.env.B7_SHOTS === "1" ? join(root, "docs", "verification", "b7") : null;
if (SHOTS) mkdirSync(SHOTS, { recursive: true });
const shot = async (page, name, testInfo, locator) => {
  if (!SHOTS || testInfo.project.name !== "iphone-13") return;
  await (locator ?? page).screenshot({ path: join(SHOTS, `${name}.png`), scale: "css", animations: "disabled", caret: "hide" });
};
/** `marker`: what the fake engine's extractor «finds» (LONGDOC: pages and text cut; SCANNED: OCR). */
const pdf = (name, kb = 300, marker = "") => ({ name, mimeType: "application/pdf", buffer: Buffer.concat([Buffer.from(`%PDF-1.7\n${marker}\n`), Buffer.alloc(kb * 1024, 0x41)]) });
const csv = (name) => ({ name, mimeType: "text/csv", buffer: Buffer.from("الاسم,المبلغ\nسالم,1200\nنورة,900\n") });
const plus = (page) => page.getByRole("button", { name: "إضافة إلى الرسالة" });
const sheet = (page) => page.locator("dialog[open].bottom-dialog");
async function pickToBasht(page, files) {
  await plus(page).click();
  await expect(sheet(page)).toBeVisible();
  const chooser = page.waitForEvent("filechooser", { timeout: 5000 });
  await sheet(page).getByRole("button", { name: /^إلى باشت/ }).click();
  await (await chooser).setFiles(files);
}
const chip = (page, name) => page.locator(".fchip", { hasText: name });
/** The name this browser gives a plain `<a download=name>` of a blob (the platform's own behaviour: the app can be no better or worse than it). */
async function platformSavedName(page, name) {
  const dl = page.waitForEvent("download");
  await page.evaluate((n) => { const u = URL.createObjectURL(new Blob(["%PDF-1.7"], { type: "application/pdf" })); const a = document.createElement("a"); a.href = u; a.download = n; document.body.appendChild(a); a.click(); a.remove(); }, name);
  return (await dl).suggestedFilename();
}

test("upload → warnings before the send → send → the document on the message (original name, notes), download; axe", async ({ owner, page }, testInfo) => {
  owner.engine.state.fileDelayMs = 25; // slow enough to watch the progress bar
  const tid = await owner.api.thread("مستندات", historyRows(2));
  await openChat(page, owner.web, tid);
  await pickToBasht(page, [pdf("تقرير الربع طويل.pdf", 9000, "LONGDOC")]);
  const c = chip(page, "تقرير الربع طويل.pdf");
  await expect(c).toBeVisible();
  await expect(c.getByRole("progressbar")).toBeVisible();
  await expect(page.locator(".primary-btn")).toHaveAttribute("aria-label", "انتظر اكتمال رفع الملفات");
  await shot(page, "b7-1-uploading", testInfo, page.locator(".composer"));
  await expect(c).toHaveAttribute("data-phase", "ready", { timeout: 60_000 });
  // the extractor's warnings are shown BEFORE the send
  await expect(c.locator(".file-notes")).toContainText("قرأ باشت 20 من 30 صفحة فقط.");
  await expect(c.locator(".file-notes")).toContainText("قُصَّ النص عند 60,000 حرف من 150,128");
  await expect(c).toContainText("جاهز · مع ملاحظات");
  await shot(page, "b7-2-ready-with-warnings", testInfo, page.locator(".composer"));
  for (const scheme of ["light", "dark"]) { await page.emulateMedia({ colorScheme: scheme }); expect(await axe(page)).toEqual([]); }
  await page.emulateMedia({ colorScheme: "light" });
  expect(await pageScrollsSideways(page)).toBe(false);
  // 44 pt targets on the chip
  for (const b of await c.locator("button").all()) { const r = await b.boundingBox(); expect(r.width).toBeGreaterThanOrEqual(44); expect(r.height).toBeGreaterThanOrEqual(44); }
  owner.engine.state.fileDelayMs = 0;
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("لخّص التقرير");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(c).toHaveCount(0, { timeout: 20_000 }); // the document now belongs to the message
  // after the reply: the history row carries the document with its ORIGINAL name and the notes
  const msgFile = page.locator("article.bubble.user .msg-file", { hasText: "تقرير الربع طويل.pdf" });
  await expect(msgFile).toBeVisible({ timeout: 30_000 });
  await expect(msgFile.locator(".file-notes")).toContainText("قرأ باشت 20 من 30 صفحة فقط.");
  await expect(page.locator("[data-doc-guard]")).toContainText("ابدأ محادثة جديدة"); // the conversation with a document stays protected: said once, calmly
  await expect(page.locator("article.bubble.assistant").last()).toContainText("رد باشت على: لخّص التقرير", { timeout: 20_000 });
  await shot(page, "b7-3-message-document", testInfo, msgFile.locator("xpath=ancestor::article"));
  // The download, on EVERY browser (WebKit is the product's; Chromium must not be waved through): (1) what the APP hands the browser — the anchor's
  // `download` is exactly the original name and it is a blob of the downloaded bytes; (2) how the browser saves it — the same name as a plain anchor
  // with that name gets in this very browser (this headless Chromium saves ANY all-Arabic anchor name as «download», with or without the app); on
  // WebKit the name is also asserted outright; (3) the bytes saved are the bytes that were uploaded.
  const ORIGINAL = "تقرير الربع طويل.pdf";
  const platform = await platformSavedName(page, ORIGINAL);
  await page.evaluate(() => {
    window.__dl = [];
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function (...a) { if (this.download) window.__dl.push({ name: this.download, blob: this.href.startsWith("blob:") }); return click.apply(this, a); };
  });
  const dl = page.waitForEvent("download");
  await msgFile.getByRole("button", { name: "تنزيل " + ORIGINAL }).click();
  const d = await dl;
  expect(await page.evaluate(() => window.__dl)).toEqual([{ name: ORIGINAL, blob: true }]);
  expect(d.suggestedFilename()).toBe(platform);
  if (testInfo.project.use.browserName === "webkit" || !process.env.CHAT_UI_BROWSER || process.env.CHAT_UI_BROWSER === "webkit") expect(d.suggestedFilename().replace(/_/g, " ")).toBe(ORIGINAL); // (WebKit writes spaces as _ in a saved name)
  expect(engineUploads(owner).at(-1).status).toBe("complete"); // the API's streamed signature check passed and the bytes reached the store
  expect(statSync(await d.path()).size).toBe(engineUploads(owner).at(-1).bytes); // the saved file is the uploaded one, byte for byte in size
});

test("cancel mid-upload; retry after «busy» keeps the SAME Idempotency-Key; offline mid-upload → «أكمل الرفع»", async ({ owner, page, context }) => {
  const tid = await owner.api.thread("رفع متقطع", historyRows(2));
  await openChat(page, owner.web, tid);
  // ── cancel ──
  owner.engine.state.fileDelayMs = 60;
  const before = engineUploads(owner).length;
  await pickToBasht(page, [pdf("ملغى.pdf", 12000)]);
  const c1 = chip(page, "ملغى.pdf");
  await expect.poll(() => engineUploads(owner).length).toBeGreaterThan(before);
  await expect.poll(() => engineUploads(owner).at(-1).bytes).toBeGreaterThan(0);
  await c1.getByRole("button", { name: "إلغاء رفع ملغى.pdf" }).click();
  await expect(c1).toHaveCount(0);
  // mid-body: BFF → API → engine torn down («aborted»); after the last byte left the phone: the server's copy is deleted once it answers
  await expect.poll(() => engineUploads(owner).at(-1).status, { timeout: 60_000 }).toMatch(/^(aborted|complete)$/);
  await expect.poll(async () => (await library(owner)).items.some((f) => f.name === "ملغى.pdf"), { timeout: 20_000 }).toBe(false); // nothing kept
  // ── retry ──
  owner.engine.state.fileDelayMs = 0;
  owner.engine.state.fileFailNext.push({ status: 429, error: "busy", retryAfterMs: 2000 });
  await pickToBasht(page, [csv("مصاريف.csv")]);
  const c2 = chip(page, "مصاريف.csv");
  await expect(c2).toHaveAttribute("data-phase", "failed", { timeout: 20_000 });
  await expect(c2).toContainText("باشت يقرأ ملفًا آخر الآن");
  await c2.getByRole("button", { name: "إعادة المحاولة" }).click();
  await expect(c2).toHaveAttribute("data-phase", "ready", { timeout: 20_000 });
  const tries = engineUploads(owner).slice(-2);
  expect(tries.map((u) => u.status)).toEqual(["busy", "complete"]);
  expect(tries[0].idem).toBe(tries[1].idem); // the API's file id = uuid5(account, Idempotency-Key): the SAME key was sent again
  // ── offline mid-upload ──
  owner.engine.state.fileDelayMs = 60;
  const before3 = engineUploads(owner).length;
  await pickToBasht(page, [pdf("انقطاع.pdf", 12000)]);
  const c3 = chip(page, "انقطاع.pdf");
  await expect.poll(() => engineUploads(owner).length).toBeGreaterThan(before3);
  await expect.poll(() => engineUploads(owner).at(-1).bytes).toBeGreaterThan(0);
  const idem = engineUploads(owner).at(-1).idem;
  await context.setOffline(true);
  await expect(c3).toHaveAttribute("data-phase", "paused", { timeout: 20_000 });
  await expect(c3.getByRole("button", { name: "أكمل الرفع" })).toBeVisible();
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("هل وصل؟");
  await page.getByRole("button", { name: "إرسال", exact: true }).click(); // nothing goes while a document is stuck: a clear line, the draft stays
  await expect(page.locator(".composer-error")).toContainText("ملف لم يكتمل رفعه");
  await expect(page.getByRole("textbox", { name: "اكتب رسالة" })).toHaveValue("هل وصل؟");
  await context.setOffline(false);
  owner.engine.state.fileDelayMs = 0;
  await c3.getByRole("button", { name: "أكمل الرفع" }).click();
  await expect(c3).toHaveAttribute("data-phase", "ready", { timeout: 60_000 });
  // the same key again: stored once (a first attempt whose bytes had all left before the cut may have reached the store: then «replayed»)
  expect(engineUploads(owner).at(-1).idem).toBe(idem);
  expect(engineUploads(owner).at(-1).status).toMatch(/^(complete|replayed)$/);
  expect((await library(owner)).items.filter((f) => f.name === "انقطاع.pdf")).toHaveLength(1);
  // device pre-checks: a macro workbook and a 4th file are refused here, by name, in Arabic
  await pickToBasht(page, [{ name: "ماكرو.xlsm", mimeType: "application/vnd.ms-excel.sheet.macroEnabled.12", buffer: Buffer.from("PK\u0003\u0004") }, csv("ثالث.csv"), csv("رابع.csv")]);
  await expect(page.locator(".composer-error")).toContainText("«ماكرو.xlsm»: ملف بوحدات ماكرو");
  await expect(page.locator(".composer-error")).toContainText("«رابع.csv»: حتى 3 ملفات");
});

test("/files: «على جهازك» unchanged, «مع باشت» lists, searches (Arabic folding), filters, previews, deletes; global search «ملفات»", async ({ owner, page }, testInfo) => {
  // (the stack lives for the whole file and all three phones: a clean library first, through the owner's own delete)
  for (const f of (await library(owner)).items) await owner.api.post("files/delete", { id: f.id });
  const tid = await owner.api.thread("مكتبة", historyRows(2));
  await openChat(page, owner.web, tid);
  await pickToBasht(page, [pdf("إقرار ضريبي.pdf", 50), csv("مبيعات الربع.csv")]);
  await expect(page.locator('.fchip[data-phase="ready"]')).toHaveCount(2, { timeout: 30_000 });
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".fchip")).toHaveCount(0, { timeout: 20_000 });
  // one more, uploaded but never sent (staged): the library labels it «لم تُرسل بعد» with its expiry and an easy delete
  await pickToBasht(page, [{ name: "مسودة.md", mimeType: "text/markdown", buffer: Buffer.from("# مسودة") }]);
  await expect(chip(page, "مسودة.md")).toHaveAttribute("data-phase", "ready", { timeout: 30_000 });
  await page.goto(`${owner.web}/files`);
  const tabs = page.getByRole("tablist", { name: "مكان الملفات" });
  await expect(tabs).toBeVisible({ timeout: 20_000 });
  await expect(page.getByRole("tab", { name: "على جهازك" })).toHaveAttribute("aria-selected", "true");
  await expect(page.locator("#files-panel-device .dropzone")).toBeVisible();
  await page.getByRole("tab", { name: "مع باشت" }).click();
  const panel = page.locator("#files-panel-basht");
  await expect(panel.locator("li.file")).toHaveCount(3, { timeout: 20_000 });
  const draft = panel.locator("li.file", { hasText: "مسودة.md" });
  await expect(draft.locator(".file-staged")).toContainText("لم تُرسل بعد");
  await expect(draft.getByRole("button", { name: "احذفه الآن" })).toBeVisible();
  await expect(panel.locator(".file-staged")).toHaveCount(1);
  await expect(panel.getByRole("progressbar", { name: "نسبة المساحة المستخدمة على الخادم" })).toBeVisible(); // files.usage (the API passes it on)
  await expect(panel.getByRole("progressbar")).toHaveCount(1);
  await shot(page, "b7-4-files-basht-tab", testInfo);
  for (const scheme of ["light", "dark"]) { await page.emulateMedia({ colorScheme: scheme }); expect(await axe(page)).toEqual([]); }
  await page.emulateMedia({ colorScheme: "light" });
  expect(await pageScrollsSideways(page)).toBe(false);
  // search: «اقرار» finds «إقرار» (the API's folding)
  await panel.getByRole("searchbox", { name: "البحث بالاسم في ملفات باشت" }).fill("اقرار");
  await expect(panel.locator("li.file")).toHaveCount(1);
  await expect(panel.locator("li.file")).toContainText("إقرار ضريبي.pdf");
  await panel.getByRole("searchbox", { name: "البحث بالاسم في ملفات باشت" }).fill("");
  const kindsAsked = page.waitForRequest((r) => r.url().endsWith("/api/basht/files/list") && Array.isArray(r.postDataJSON()?.kinds));
  await panel.getByRole("button", { name: "جداول" }).click();
  expect((await kindsAsked).postDataJSON().kinds).toEqual(["csv", "xlsx", "xls"]); // the API's `kinds`
  await expect(panel.locator("li.file")).toHaveCount(1);
  // text preview: a table, never HTML
  await panel.getByRole("button", { name: "معاينة مبيعات الربع.csv" }).click();
  const tp = page.locator("dialog[open] .tp");
  await expect(tp.locator("th").first()).toHaveText("الاسم");
  await expect(tp.locator("td").first()).toHaveText("سالم");
  await shot(page, "b7-5-csv-preview", testInfo, tp);
  await tp.getByRole("button", { name: "إغلاق المعاينة" }).click();
  // delete with confirmation
  await panel.getByRole("button", { name: "الكل" }).first().click();
  await panel.getByRole("button", { name: "حذف مبيعات الربع.csv من باشت" }).click();
  await page.locator("dialog[open]").getByRole("button", { name: "حذف" }).click();
  await expect(panel.locator("li.file")).toHaveCount(2);
  expect((await library(owner)).items.map((f) => f.name).sort()).toEqual(["إقرار ضريبي.pdf", "مسودة.md"].sort());
  await draft.getByRole("button", { name: "احذفه الآن" }).click();
  await page.locator("dialog[open]").getByRole("button", { name: "حذف" }).click();
  await expect(panel.locator("li.file")).toHaveCount(1);
  // global search: «ملفات» by name opens the library on it
  await openChat(page, owner.web, tid);
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await page.getByRole("button", { name: "بحث في كل المحادثات" }).click();
  await page.locator("dialog[open] .gs").waitFor();
  await page.locator("dialog[open] button.gs-chip", { hasText: /^ملفات$/ }).click();
  await page.locator("dialog[open]").getByRole("searchbox", { name: "ابحث في المحادثات" }).fill("ضريبي");
  const asked = page.waitForRequest((r) => r.url().endsWith("/api/basht/threads/search") && r.postDataJSON()?.q === "ضريبي");
  const hit = page.locator('dialog[open] button.gs-hit[data-type="file"]');
  await expect(hit).toContainText("إقرار ضريبي.pdf", { timeout: 15_000 });
  expect((await asked).postDataJSON()).toMatchObject({ q: "ضريبي", types: ["files"] });
  await hit.click();
  await expect(page).toHaveURL(/\/files\?tab=basht$/);
  await expect(page.locator("#files-panel-basht li.file")).toHaveCount(1, { timeout: 20_000 });
  await expect(page.locator("#files-panel-basht").getByRole("searchbox")).toHaveValue("إقرار ضريبي.pdf");
});


test("only in independent conversations; the 7,000-character cap with documents; «لم تصل المرفقات» keeps everything; a transcoded note", async ({ owner, page }) => {
  // the legacy conversation never offers «إلى باشت» (and has no document picker at all)
  await openChat(page, owner.web, "legacy");
  await plus(page).click();
  await expect(sheet(page)).toContainText("يُحفظ على جهازك فقط");
  await expect(sheet(page).getByRole("button", { name: /^إلى باشت/ })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page.locator('input[aria-label="ملفات إلى باشت"]')).toHaveCount(0);
  // an independent conversation
  const tid = await owner.api.thread("حدود", historyRows(2));
  await openChat(page, owner.web, tid);
  await pickToBasht(page, [{ name: "نص قديم.txt", mimeType: "text/plain", buffer: Buffer.from("TRANSCODED نص") }]);
  const c = chip(page, "نص قديم.txt");
  await expect(c).toHaveAttribute("data-phase", "ready", { timeout: 30_000 });
  await expect(c.locator(".file-notes")).toContainText("حُوّل ترميز الملف إلى UTF-8.");
  await expect(c).toContainText("جاهز للإرسال"); // a neutral note, not a warning
  // the cap: a counter near it, a clear refusal over it, nothing sent
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  const sends = owner.engine.sendCalls();
  await box.fill("ب".repeat(7001));
  await expect(page.locator(".composer")).toContainText("7,001 / 7,000");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".composer-error").first()).toContainText("7,000 حرف على الأكثر");
  expect(owner.engine.sendCalls()).toBe(sends);
  // the engine takes the turn without its documents: «لم تصل المرفقات، أعد المحاولة», the draft and the chip stay
  owner.engine.state.dropFileEcho = true;
  await box.fill("لخّص الملف");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".composer-error")).toContainText("لم تصل المرفقات، أعد المحاولة", { timeout: 20_000 });
  await expect(box).toHaveValue("لخّص الملف");
  await expect(c).toHaveAttribute("data-phase", "ready");
  owner.engine.state.dropFileEcho = false;
  await tick(2500); // (the turn the engine did take ends first)
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(c).toHaveCount(0, { timeout: 20_000 }); // sent again with the same ids (the API staged them again)
});
