// P2-B5-6 scrolling in WebKit: older messages load without moving the reading (±2 px), each conversation keeps where it was read,
// a streaming reply is followed at the bottom and never pulls a reader who scrolled up, «أحدث الرسائل» counts what arrived, the
// status region speaks once per reply and the log itself is silent.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";

const firstVisible = (page) => page.evaluate(() => {
  const log = document.querySelector(".chat-log"); const t = log.getBoundingClientRect().top;
  const a = [...log.querySelectorAll("article[id]")].find((x) => x.getBoundingClientRect().bottom > t + 1);
  return a ? { id: a.id, y: a.getBoundingClientRect().top - t } : null;
});
const yOf = (page, id) => page.evaluate((i) => { const log = document.querySelector(".chat-log"); const el = document.getElementById(i); return el ? el.getBoundingClientRect().top - log.getBoundingClientRect().top : null; }, id);
const scrollLog = (page, top) => page.locator(".chat-log").evaluate((el, v) => { el.scrollTop = v; el.dispatchEvent(new Event("scroll")); }, top);
const gap = (page) => page.locator(".chat-log").evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);

test("older messages land above without moving the reading position (±2 px), by themselves near the top", async ({ owner, page }) => {
  const tid = await owner.api.thread("أقدم", historyRows(130));
  // older pages answer slowly so the position can be read before they land
  await page.route(/\/api\/basht\/threads\/[0-9a-f]{32}\/history\?before=/, async (r) => { await tick(900); await r.continue(); });
  await openChat(page, owner.web, tid);
  await expect(page.locator("article[id]")).toHaveCount(50, { timeout: 20_000 });
  await scrollLog(page, 600); await tick(200); // the reader moves up…
  await scrollLog(page, 0); await tick(300); // …to the top: the next page is requested by itself (D-B5-8)
  const before = await firstVisible(page);
  await expect(page.locator("article[id]")).toHaveCount(100, { timeout: 10_000 });
  await tick(300);
  expect(Math.abs((await yOf(page, before.id)) - before.y)).toBeLessThanOrEqual(2);
  await expect(page.getByRole("button", { name: "عرض الرسائل السابقة" })).toBeVisible(); // the button stays (keyboard, VoiceOver)
});

test("each conversation returns to where it was read", async ({ owner, page }) => {
  const A = await owner.api.thread("موضع أ", historyRows(50));
  await owner.api.thread("موضع ب", historyRows(6));
  await openChat(page, owner.web, A);
  await expect(page.locator("article[id]")).toHaveCount(50, { timeout: 20_000 });
  await scrollLog(page, 1800); await tick(300);
  const read = await firstVisible(page);
  const openRow = async (title) => {
    await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
    await page.locator("dialog[open] .thread-item", { hasText: title }).locator(".thread-open").click();
    await expect(page.locator(".chat-head .who-name")).toHaveText(title);
  };
  await openRow("موضع ب"); await tick(800);
  expect(await gap(page)).toBeLessThan(80); // B was never read: its end
  await openRow("موضع أ");
  await expect(page.locator("article[id]")).toHaveCount(50, { timeout: 20_000 });
  await tick(600);
  expect(Math.abs((await yOf(page, read.id)) - read.y)).toBeLessThanOrEqual(2);
});

test("a streaming reply is followed at the bottom; a reader who scrolled up stays put; «أحدث الرسائل» counts; announcements", async ({ owner, page }) => {
  const tid = await owner.api.thread("بث", historyRows(30));
  await openChat(page, owner.web, tid);
  await expect(page.locator(".chat-log")).toHaveAttribute("aria-live", "off");
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("اكتب تقريرًا #stream");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await expect(page.locator('[role=status].sr-only')).toHaveText("باشت يكتب الرد", { timeout: 10_000 });
  for (let i = 0; i < 6; i++) { await tick(500); expect(await gap(page)).toBeLessThan(80); } // follows while it grows
  await scrollLog(page, 400); await tick(200);
  const held = await page.locator(".chat-log").evaluate((el) => el.scrollTop);
  for (let i = 0; i < 6; i++) { await tick(500); expect(Math.abs((await page.locator(".chat-log").evaluate((el) => el.scrollTop)) - held)).toBeLessThanOrEqual(1); }
  await expect(page.locator('[role=status].sr-only')).toHaveText("اكتمل رد باشت", { timeout: 40_000 });
  const jump = page.locator(".chat-jump");
  await expect(jump).toBeVisible();
  await expect(jump.locator(".jump-count")).toHaveText("1");
  await jump.click();
  await tick(600);
  expect(await gap(page)).toBeLessThan(80);
  await expect(jump).toHaveCount(0);
});

test("perf: when the reply ends, its text keeps the DOM it streamed into (no second layout of the whole reply)", async ({ owner, page }) => {
  const tid = await owner.api.thread("نفس العقدة", historyRows(4));
  await openChat(page, owner.web, tid);
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("اكتب تقريرًا #stream");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await page.locator(".bubble.streaming .md-body").waitFor({ timeout: 15_000 });
  await page.locator(".bubble.streaming .md-body").evaluate((el) => { el.dataset.mark = "live"; });
  await expect(page.locator(".bubble.streaming")).toHaveCount(0, { timeout: 40_000 });
  const reply = page.locator("article.bubble.assistant[id]").last();
  await expect(reply.locator(".md-body")).toHaveAttribute("data-mark", "live"); // the same node: kept, not rebuilt
});
