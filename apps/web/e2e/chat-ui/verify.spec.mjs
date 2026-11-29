// B5 verifier round 2 (PR #73 at 1713874), in the real stack: the verifier's probes K2, D3, M5b and A1 kept as regression tests, plus
// m-2 (an approval said once) and m-4 (the chip's level readable at 390 and 430 px). Each failed at 1713874.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";

const KEY = "safwan-drafts-v1";
const box = (page) => page.getByRole("textbox", { name: "اكتب رسالة" });
const ls = (page) => page.evaluate((k) => localStorage.getItem(k), KEY);
const status = (page) => page.locator("[role=status].sr-only");
const scrollLog = (page, top) => page.locator(".chat-log").evaluate((el, v) => { el.scrollTop = v; el.dispatchEvent(new Event("scroll")); }, top);
/** Everything the status region says from now on (an in-page MutationObserver). */
const listen = (page) => page.evaluate(() => { window.__said = []; new MutationObserver(() => window.__said.push(document.querySelector("[role=status].sr-only").textContent))
  .observe(document.querySelector("[role=status].sr-only"), { childList: true, subtree: true, characterData: true }); });
const heard = (page) => page.evaluate(() => window.__said);
const switchTo = async (page, title) => {
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await page.locator("dialog[open] .thread-item", { hasText: title }).locator(".thread-open").click();
  await expect(page.locator(".chat-head .who-name")).toHaveText(title, { timeout: 20_000 });
};

test("B-1 (K2): a run with a tool-use preamble and a final answer — after an older page loads, each row is in the DOM once", async ({ owner, page }) => {
  const K = "11111111-1111-4111-8111-111111111112";
  const at = Date.UTC(2026, 10, 28, 9, 0);
  const rows = [...historyRows(80, { endAt: at - 10 * 60_000 }),
    { role: "user", text: "ابحث عن الطلبات المتأخرة", at: at - 5 * 60_000, runId: K },
    { role: "assistant", text: "تمهيد: سأبحث في دفترة أولًا.", at: at - 4 * 60_000, runId: K, provider: "anthropic", model: "claude-opus-4-5" },
    { role: "assistant", text: "الجواب النهائي: ثلاثة طلبات متأخرة.", at: at - 3 * 60_000, runId: K, provider: "anthropic", model: "claude-opus-4-5" }];
  const tid = await owner.api.thread("ToolRun", rows);
  const errors = [];
  page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
  await openChat(page, owner.web, tid); await tick(1000);
  await scrollLog(page, 600); await tick(200); await scrollLog(page, 0);
  await expect.poll(() => page.locator("article[id]").count(), { timeout: 15_000 }).toBe(83);
  await tick(1200);
  expect(await page.locator(".chat-log article").count()).toBe(83);
  expect(await page.locator(".chat-log article", { hasText: "تمهيد: سأبحث في دفترة أولًا." }).count()).toBe(1);
  expect(await page.locator(".chat-log article", { hasText: "الجواب النهائي: ثلاثة طلبات متأخرة." }).count()).toBe(1);
  const ids = await page.evaluate(() => [...document.querySelectorAll(".chat-log article[id]")].map((a) => a.id));
  expect(ids.filter((x, i) => ids.indexOf(x) !== i)).toEqual([]);
  expect(errors.filter((e) => /same key/i.test(e))).toEqual([]);
  // a send after it: still once each, and the new reply once
  await page.locator(".chat-jump").click().catch(() => {}); await tick(400);
  await box(page).fill("سؤال بعد الأداة");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator(".chat-log")).toContainText("رد باشت على: سؤال بعد الأداة", { timeout: 20_000 });
  await tick(1200);
  expect(await page.locator(".chat-log article", { hasText: "تمهيد: سأبحث في دفترة أولًا." }).count()).toBe(1);
  expect(await page.locator(".chat-log article", { hasText: "رد باشت على: سؤال بعد الأداة" }).count()).toBe(1);
});

test("I-A (D3): «مسح البيانات» in another tab while still signed in — this tab forgets, then keeps saving drafts", async ({ owner, page, context }) => {
  const A = await owner.api.thread("مسح", historyRows(2));
  await openChat(page, owner.web, A);
  await box(page).fill("قبل المسح"); await tick(700);
  const p2 = await context.newPage();
  await p2.goto(`${owner.web}/settings`); await p2.waitForTimeout(1500);
  await p2.evaluate((k) => { localStorage.setItem("safwan-drafts-wiped", String(Date.now())); localStorage.removeItem(k); }, KEY); // what clearPrivateData does
  await expect(box(page)).toHaveValue("", { timeout: 5000 });
  await box(page).click(); await box(page).fill("بعد المسح، ما زلت مسجلًا");
  await expect.poll(() => ls(page), { timeout: 10_000 }).toContain("بعد المسح، ما زلت مسجلًا"); // saving resumed (same owner)
  // a reload of /chat opens the legacy conversation (B4): the draft is read back by opening A again on the fresh page
  await page.reload(); await box(page).waitFor(); await tick(1000);
  await openChat(page, owner.web, A);
  await expect(box(page)).toHaveValue("بعد المسح، ما زلت مسجلًا");
});

test("I-B: a sign-out in another tab while a draft write is pending here — no draft is left on the device", async ({ owner, page, context }) => {
  const A = await owner.api.thread("خروج", historyRows(2));
  await openChat(page, owner.web, A);
  await box(page).fill("سرّي"); await tick(700);
  await box(page).fill("سرّي جدًا"); // a write is pending (400 ms)
  const p2 = await context.newPage();
  await p2.goto(`${owner.web}/settings`);
  await p2.getByRole("button", { name: "خروج", exact: true }).first().click();
  await p2.locator("dialog[open]").getByRole("button", { name: "خروج", exact: true }).click();
  await p2.waitForURL(/\/login/, { timeout: 20_000 });
  await tick(1200);
  await page.evaluate(() => window.dispatchEvent(new Event("pagehide"))).catch(() => {});
  expect(await ls(page).catch(() => null)).toBeNull();
});

test("I-C (M5b): a refused stop in a NEW, empty conversation is the composer's error — never «تعذّر تحميل المحادثة»", async ({ owner, page }) => {
  const tid = await owner.api.thread("جديدة فارغة");
  await openChat(page, owner.web, tid);
  await page.route(/\/runs\/[^/]+\/stop/, (r) => r.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ error: "unavailable" }) }));
  // the banner must never appear, not even for a moment: recorded in the page
  await page.evaluate(() => { window.__banner = 0; new MutationObserver(() => { if (document.querySelector(".load-failed")) window.__banner++; }).observe(document.body, { subtree: true, childList: true }); });
  await box(page).fill("مهمة طويلة #slow");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  const stop = page.getByRole("button", { name: "إيقاف الرد", exact: true });
  await stop.waitFor({ timeout: 15_000 }); await tick(400);
  await stop.click();
  await expect(page.locator(".composer-error")).not.toBeEmpty({ timeout: 5000 });
  await tick(1500);
  await expect(page.locator(".load-failed")).toHaveCount(0);
  expect(await page.evaluate(() => window.__banner)).toBe(0);
  // the engine runs one turn at a time: let this one end before the next test sends
  await page.unroute(/\/runs\/[^/]+\/stop/);
  await expect(page.locator(".primary-btn[data-kind=stop], .primary-btn[data-kind=stopping]")).toHaveCount(0, { timeout: 20_000 });
});

test("m-1 (A1): 4 s after the jump's count the status region is empty — «اكتمل رد باشت» is not said again", async ({ owner, page }) => {
  const tid = await owner.api.thread("إعلان", historyRows(30));
  await openChat(page, owner.web, tid);
  await box(page).fill("اكتب تقريرًا #stream");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(status(page)).toHaveText("باشت يكتب الرد", { timeout: 10_000 });
  await tick(800);
  await scrollLog(page, 400); await tick(200);
  await expect(status(page)).toHaveText("اكتمل رد باشت", { timeout: 40_000 });
  await listen(page);
  await page.locator(".chat-jump").click();
  await tick(5500);
  const seq = await heard(page);
  expect(seq.filter((t) => t.includes("اكتمل رد باشت"))).toEqual([]);
  expect(seq.at(-1) ?? "").toBe("");
  expect(await status(page).textContent()).toBe("");
});

test("m-2: an approval request is said once — coming back to its conversation does not say it again", async ({ owner, page }) => {
  const A = await owner.api.thread("موافقة أ", historyRows(4));
  await owner.api.thread("أخرى ب", historyRows(2));
  await openChat(page, owner.web, A); await tick(1000);
  owner.engine.state.approvals.push({ id: "plugin:8b6f4a3d-4e5f-4a71-8c1d-d4e5f6a7b8c9", kind: "plugin", summary: "إرسال رسالة", title: "إرسال رسالة",
    session: "app", isApp: true, createdAt: Date.now(), expiresAt: Date.now() + 30 * 60_000, decisions: ["allow-once", "deny"], thread: A, severity: "normal", toolName: "message" });
  await page.locator(".approval-card").waitFor({ timeout: 30_000 });
  await expect(status(page)).toHaveText("طلب ينتظر موافقتك", { timeout: 3000 });
  await switchTo(page, "أخرى ب"); await tick(800);
  await listen(page);
  await switchTo(page, "موافقة أ");
  await page.locator(".approval-card").waitFor({ timeout: 30_000 }); await tick(1500);
  // (a repeat of the same words carries an invisible mark so the region changes: compare by content)
  expect((await heard(page)).filter((t) => t.includes("طلب ينتظر موافقتك"))).toEqual([]);
  owner.engine.state.approvals = [];
});

test("m-4: the model chip shows its level whole where there is room (390 and 430 px), never a cut mark", async ({ owner, page }, info) => {
  const tid = await owner.api.thread("شريحة", historyRows(2));
  await openChat(page, owner.web, tid);
  const chip = page.locator(".model-chip");
  await expect(chip).toContainText("Opus 4.5", { timeout: 15_000 });
  const level = chip.locator('.model-chip-detail[data-n="0"]');
  if (info.project.name === "iphone-se") { await expect(level).toBeHidden(); return; }
  await expect(level).toBeVisible();
  await expect(level).toHaveText(/عالٍ$/);
  const r = await page.evaluate(() => {
    const c = document.querySelector(".model-chip").getBoundingClientRect(), d = document.querySelector('.model-chip-detail[data-n="0"]');
    const b = d.getBoundingClientRect(), t = document.querySelector(".model-chip-text");
    // vertically too: the Arabic level keeps its full height (a clipped line cut «عالٍ» to its lower half), centred in the chip
    const n = document.querySelector(".model-chip-name").getBoundingClientRect();
    return { inside: b.left >= c.left - 0.5 && b.right <= c.right + 0.5, whole: d.scrollWidth <= d.clientWidth + 1, textFits: t.scrollWidth <= t.clientWidth + 1,
      tall: b.top >= c.top && b.bottom <= c.bottom, notClipped: getComputedStyle(t).overflowY === "visible", aligned: Math.abs((b.top + b.bottom) / 2 - (n.top + n.bottom) / 2) < 6 };
  });
  expect(r).toEqual({ inside: true, whole: true, textFits: true, tall: true, notClipped: true, aligned: true });
});
