// B5 review fixes, in the real stack (WebKit and Chromium): each test failed on d3db1dd and passes with its fix.
//   I-1 ?draft= on a fresh load (threads on) · I-2 a refused stop · I-3 «ملف» keeps a picture on the device · I-4 an older page is
//   not «new» · I-5 announcements after a jump · I-6 a new approval is announced · M-1 sign-out in another tab · M-3 leaving a
//   conversation is not «اكتمل» · M-5 a conversation that could not be read shows «تعذّر تحميل المحادثة» with a retry.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";

const PNG = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEUlEQVR4nGOosDmBFTEMLQkACvNfAewFCf4AAAAASUVORK5CYII=", "base64");
const scrollLog = (page, top) => page.locator(".chat-log").evaluate((el, v) => { el.scrollTop = v; el.dispatchEvent(new Event("scroll")); }, top);
const status = (page) => page.locator("[role=status].sr-only");

test("I-1: /chat?draft= on a fresh load (conversations on) lands in the composer and stays there", async ({ owner, page }) => {
  await page.goto(`${owner.web}/chat?draft=${encodeURIComponent("نص من مركز القيادة")}`);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  await box.waitFor({ timeout: 30_000 });
  await expect(box).toHaveValue(/نص من مركز القيادة/, { timeout: 10_000 });
  await tick(2500); // the engine's capability (threads on) is known by now: the composer still reads the same key
  await expect(box).toHaveValue(/نص من مركز القيادة/);
  const stored = await page.evaluate(() => JSON.parse(localStorage.getItem("safwan-drafts-v1") ?? "{}"));
  expect(Object.values(stored.scopes ?? {}).flatMap((s) => Object.keys(s))).toEqual(["legacy"]);
  // never sent by itself
  expect(owner.engine.state.threads.get("legacy")?.rows?.some((r) => r.text.includes("نص من مركز القيادة")) ?? false).toBe(false);
});

test("I-2: a stop the engine refuses (503) gives «إيقاف الرد» back at once, with the error shown", async ({ owner, page }) => {
  const tid = await owner.api.thread("إيقاف فاشل", historyRows(2));
  await openChat(page, owner.web, tid);
  await page.route(/\/runs\/[^/]+\/stop/, (r) => r.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ error: "unavailable" }) }));
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("مهمة طويلة #slow");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  const stop = page.getByRole("button", { name: "إيقاف الرد", exact: true });
  await stop.waitFor({ timeout: 15_000 });
  await tick(400);
  await stop.click();
  // back to a usable «إيقاف الرد» within a second (never stuck on «يوقف…» until the run ends by itself)
  await expect(page.locator(".primary-btn")).toHaveAttribute("data-kind", "stop", { timeout: 2000 });
  await expect(page.locator(".primary-btn")).toBeEnabled();
  await expect(page.locator(".composer-error")).not.toBeEmpty();
  await page.unroute(/\/runs\/[^/]+\/stop/);
  await stop.click(); // and the next try really stops it
  await expect(page.locator(".primary-btn[data-kind=stop], .primary-btn[data-kind=stopping]")).toHaveCount(0, { timeout: 15_000 });
});

test("I-3: a picture picked through «ملف · يُحفظ على جهازك فقط» stays on the device and is never sent", async ({ owner, page, browserName }) => {
  const tid = await owner.api.thread("ملف", historyRows(2));
  await openChat(page, owner.web, tid);
  const sent = [];
  page.on("request", (r) => { if (r.method() === "POST" && /\/send$|\/messages$|\/turns?$/.test(new URL(r.url()).pathname)) sent.push(r.url()); });
  await page.getByRole("button", { name: "إضافة إلى الرسالة" }).click();
  const chooser = page.waitForEvent("filechooser");
  await page.locator("dialog[open] .plus-tile", { hasText: "ملف" }).click();
  await (await chooser).setFiles({ name: "receipt.png", mimeType: "image/png", buffer: PNG });
  if (browserName === "webkit") {
    // Playwright's WebKit context is ephemeral and its IndexedDB refuses Blobs: the local copy fails («تعذر حفظ المرفق محلياً»),
    // which still proves the picture took the local path and not BASHT's (the chip itself is checked in Chromium)
    await expect(page.getByText(/حُفظ على جهازك فقط \(ملفاتي\)؛ لا يُرسل إلى باشت\.|تعذر حفظ المرفق محلياً/)).toBeVisible({ timeout: 10_000 });
  } else {
    await expect(page.locator(".attach-chip", { hasText: "receipt.png" })).toHaveCount(1, { timeout: 10_000 });
    await expect(page.getByText("حُفظ على جهازك فقط (ملفاتي)؛ لا يُرسل إلى باشت.")).toBeVisible();
  }
  await expect(page.locator(".composer img")).toHaveCount(0); // not in the photo strip that goes to BASHT
  await tick(800);
  expect(sent).toEqual([]);
});

test("I-4: older messages that load above while reading are not counted as new", async ({ owner, page }) => {
  const tid = await owner.api.thread("أقدم", historyRows(130));
  await openChat(page, owner.web, tid);
  await expect(page.locator("article[id]")).toHaveCount(50, { timeout: 20_000 });
  await scrollLog(page, 600); await tick(200);
  await scrollLog(page, 0);
  await expect.poll(() => page.locator("article[id]").count(), { timeout: 10_000 }).toBeGreaterThan(50);
  await tick(1200);
  await expect(page.locator(".chat-jump .jump-count")).toHaveCount(0);
  const label = await page.locator(".chat-jump").getAttribute("aria-label").catch(() => null);
  expect(label ?? "").not.toMatch(/جديد/);
});

test("I-5: after «أحدث الرسائل» said its count, the next reply's announcements are heard again", async ({ owner, page }) => {
  const tid = await owner.api.thread("بث", historyRows(30));
  await openChat(page, owner.web, tid);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  await box.fill("اكتب تقريرًا #stream");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(status(page)).toHaveText("باشت يكتب الرد", { timeout: 10_000 });
  await tick(800);
  await scrollLog(page, 400); await tick(200);
  await expect(status(page)).toHaveText("اكتمل رد باشت", { timeout: 40_000 });
  await page.locator(".chat-jump").click(); await tick(600);
  await box.fill("سؤال ثان");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".chat-log")).toContainText("رد باشت على: سؤال ثان", { timeout: 20_000 });
  await expect(status(page)).toHaveText("اكتمل رد باشت", { timeout: 5000 });
});

test("I-6: a new approval request in this conversation is announced («طلب ينتظر موافقتك»)", async ({ owner, page }) => {
  const tid = await owner.api.thread("موافقة", historyRows(4));
  await openChat(page, owner.web, tid);
  await tick(1500);
  await expect(status(page)).not.toHaveText("طلب ينتظر موافقتك");
  owner.engine.state.approvals.push({ id: "plugin:7a5e3f2c-3d4e-4f60-9b0c-c3d4e5f6a7b8", kind: "plugin", summary: "تشغيل مستأنف بعد إعادة التشغيل", title: "تشغيل مستأنف بعد إعادة التشغيل",
    session: "app", isApp: true, createdAt: Date.now(), expiresAt: Date.now() + 30 * 60_000, decisions: ["allow-once", "deny"], thread: tid, severity: "critical", toolName: "daftra-mcp__execute_tools" });
  await page.locator(".approval-card").waitFor({ timeout: 30_000 });
  await expect(status(page)).toHaveText("طلب ينتظر موافقتك", { timeout: 3000 });
  owner.engine.state.approvals = [];
});

test("M-1: signing out in another tab wipes this tab's drafts, and typing here writes nothing to the device", async ({ owner, page, context }) => {
  const A = await owner.api.thread("تبويبان", historyRows(2));
  await openChat(page, owner.web, A);
  const box = page.getByRole("textbox", { name: "اكتب رسالة" });
  await box.click(); await box.fill("مسودة في التبويب الثاني");
  await tick(700);
  expect(await page.evaluate(() => localStorage.getItem("safwan-drafts-v1"))).toContain("مسودة في التبويب الثاني");
  const p2 = await context.newPage();
  await p2.goto(`${owner.web}/settings`);
  await p2.getByRole("button", { name: "خروج", exact: true }).first().click();
  await p2.locator("dialog[open]").getByRole("button", { name: "خروج", exact: true }).click();
  await p2.waitForURL(/\/login/, { timeout: 20_000 });
  expect(await page.evaluate(() => localStorage.getItem("safwan-drafts-v1"))).toBeNull();
  if (await box.isVisible().catch(() => false)) { await box.press("End"); await page.keyboard.type(" مزيد"); }
  await tick(1200);
  expect(await page.evaluate(() => localStorage.getItem("safwan-drafts-v1"))).toBeNull();
});

test("M-3: leaving a conversation while its reply runs is not announced as «اكتمل رد باشت»", async ({ owner, page }) => {
  const A = await owner.api.thread("يعمل", historyRows(2));
  const B = await owner.api.thread("آخر", historyRows(2));
  await openChat(page, owner.web, A);
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("مهمة طويلة #slow");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(status(page)).toHaveText("باشت يكتب الرد", { timeout: 10_000 });
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await page.locator("dialog[open] .thread-item", { hasText: "آخر" }).locator(".thread-open").click();
  await expect(page.locator(".chat-head .who-name")).toHaveText("آخر", { timeout: 20_000 });
  for (let i = 0; i < 8; i++) { await expect(status(page)).not.toHaveText("اكتمل رد باشت"); await tick(250); }
  void B;
});

test("M-5: a conversation that could not be read says so, with «أعد المحاولة»", async ({ owner, page }) => {
  const tid = await owner.api.thread("لم تُقرأ", historyRows(3));
  await page.route(new RegExp(`/threads/${tid}/history`), (r) => r.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ error: "unavailable" }) }));
  await openChat(page, owner.web, tid);
  const banner = page.locator(".load-failed[role=alert]");
  await expect(banner).toContainText("تعذّر تحميل المحادثة", { timeout: 20_000 });
  await page.unroute(new RegExp(`/threads/${tid}/history`));
  await banner.getByRole("button", { name: "أعد المحاولة" }).click();
  await expect(page.locator("article[id]")).toHaveCount(3, { timeout: 20_000 });
  await expect(banner).toHaveCount(0);
});
