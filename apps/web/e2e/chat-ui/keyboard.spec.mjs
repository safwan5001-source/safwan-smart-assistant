// B5 the iOS keyboard, EMULATED: WebKit here has no virtual keyboard, so window.visualViewport is replaced by a stand-in that shrinks
// like iOS does (innerHeight stays, the visual viewport loses ~336 px). The conversation follows it: --vvh, data-kb, the bottom
// bar hidden, the composer right above the keyboard, the log still at its end. The real keyboard is on the owner's device list.
import { test, expect, openChat, historyRows, tick } from "./fixtures.mjs";

const FAKE_VV = () => {
  const listeners = { resize: new Set(), scroll: new Set() };
  let kb = 0;
  const vv = { get height() { return window.innerHeight - kb; }, get width() { return window.innerWidth; }, offsetTop: 0, offsetLeft: 0, pageTop: 0, scale: 1,
    addEventListener: (t, f) => listeners[t]?.add(f), removeEventListener: (t, f) => listeners[t]?.delete(f) };
  Object.defineProperty(window, "visualViewport", { configurable: true, get: () => vv });
  window.__kb = (h) => { kb = h; listeners.resize.forEach((f) => f()); };
};

test("keyboard open (emulated): the composer sits on the keyboard, the bottom bar hides, the end of the log stays in view", async ({ owner, page }) => {
  await page.addInitScript(FAKE_VV);
  const tid = await owner.api.thread("لوحة المفاتيح", historyRows(20));
  await openChat(page, owner.web, tid);
  const root = page.locator(".chat-page");
  await expect(root).toHaveAttribute("data-vv", "on");
  await page.getByRole("textbox", { name: "اكتب رسالة" }).click();
  const vh = page.viewportSize().height;
  await page.evaluate(() => window.__kb(336)); await tick(300);
  await expect(root).toHaveAttribute("data-kb", "open");
  await expect(page.locator(".bottom-nav")).toBeHidden();
  const comp = await page.locator(".composer").boundingBox();
  expect(Math.abs(comp.y + comp.height - (vh - 336))).toBeLessThanOrEqual(2); // right above the keyboard
  const gap = await page.locator(".chat-log").evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
  expect(gap).toBeLessThan(80);
  const head = await page.locator(".chat-head").boundingBox();
  expect(head.y).toBeLessThanOrEqual(1); // the header stays at the top of what is visible
  await page.evaluate(() => window.__kb(0)); await tick(300);
  await expect(root).not.toHaveAttribute("data-kb", "open");
  await expect(page.locator(".bottom-nav")).toBeVisible();
});
