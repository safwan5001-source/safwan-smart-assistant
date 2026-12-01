// E2: a search hit in an OLD part of a conversation opens AT its message in ONE request (history.around.v1, the `history_around`
// capability): the API's `around` window over the fake engine's thread history. Up and down continue without gaps or repeats
// (`earlier` / `later`); with the capability absent (or the engine refusing) the old paging fallback still opens the hit.
// A file of its own: each file gets its own stack (the BFF's production read limit is shared by all its tests).
import { test, expect } from "./fixtures.mjs";

test.use({ stackOptions: { b6: true } });

const N = 600;
let seeded = [];
/** A 600-row conversation; returns { tid, ids } (ids[i] = engine id of message #i+1). */
async function seed(owner) {
  for (const old of seeded) owner.engine.state.threads.delete(old);
  const now = Date.now();
  const rows = Array.from({ length: N }, (_, i) => ({ role: i % 2 ? "assistant" : "user", text: `رسالة رقم ${i + 1}`, at: now - (N - i) * 60_000 }));
  const tid = await owner.api.thread("جلسة طويلة", rows);
  seeded = [tid];
  const ids = owner.engine.state.threads.get(tid).rows.map((r) => r.id);
  order = new Map(ids.map((id, i) => [id, i + 1]));
  owner.shim.readAll();
  mark = owner.engine.state.calls.length;
  return { tid, ids };
}
let mark = 0; // the engine's calls before the test's own page opened (the stack lives for the whole file)
const aroundCalls = (owner) => owner.engine.state.calls.slice(mark).filter((c) => /\/history\?/.test(c.path) && /[?&]around=/.test(c.path));
const beforeCalls = (owner) => owner.engine.state.calls.slice(mark).filter((c) => /\/history\?/.test(c.path) && /[?&]before=/.test(c.path));
/** The numbers of the messages on screen, in order (from the row ids: "m-<engine id>" -> its number in the seeded conversation). */
let order = new Map();
const numbers = (page) => page.locator("article.bubble[id^='m-']").evaluateAll((els) => els.map((e) => e.id.slice(2))).then((idl) => idl.map((id) => order.get(id) ?? 0).filter(Boolean));
const noGapsNoRepeats = (nums) => { for (let i = 1; i < nums.length; i++) if (nums[i] !== nums[i - 1] + 1) return false; return true; };
const log = (page) => page.locator(".chat-log");

test("a hit at message #3 of a 600-message conversation opens AT it with ONE window request; down continues to the end, no gaps, no repeats", async ({ owner, page }) => {
  const { tid, ids } = await seed(owner);
  await page.goto(`${owner.web}/chat?c=${tid}&m=${ids[2]}`);
  const target = page.locator("article.bubble.focused");
  await expect(target).toContainText("رسالة رقم 3", { timeout: 30_000 });
  await expect(target).toBeInViewport();
  expect(aroundCalls(owner).length).toBe(1);
  expect(beforeCalls(owner).length).toBe(0); // no paging back to find it
  await expect(page.locator(".window-banner")).toBeVisible(); // the read-only window, with «العودة إلى الأحدث»
  // the window starts at the conversation's first message (#3 is near the start): nothing above it to load
  await expect(page.getByRole("button", { name: "عرض الرسائل السابقة" })).toHaveCount(0);
  // read down: scroll the log to its end again and again; the rows below load by themselves
  for (let i = 0; i < 40; i++) {
    await log(page).evaluate((el) => { el.scrollTop = el.scrollHeight; });
    const nums = await numbers(page);
    if (nums.at(-1) === N) break;
    await page.waitForTimeout(150);
  }
  const nums = await numbers(page);
  expect(nums[0]).toBe(1);
  expect(nums.at(-1)).toBe(N);
  expect(nums.length).toBe(N); // all 600 once: no repeat (a repeat would add) and no gap (a gap would subtract)
  expect(noGapsNoRepeats(nums)).toBe(true);
  expect(aroundCalls(owner).length).toBeGreaterThan(1);
  expect(owner.engine.state.calls.length - mark).toBeLessThan(120);
});

test("a hit in the middle: scrolling up continues with `earlier`, scrolling down with `later`; the reading position holds", async ({ owner, page }) => {
  const { tid, ids } = await seed(owner);
  await page.goto(`${owner.web}/chat?c=${tid}&m=${ids[299]}`);
  const target = page.locator("article.bubble.focused");
  await expect(target).toContainText("رسالة رقم 300", { timeout: 30_000 });
  await expect(target).toBeInViewport();
  expect(aroundCalls(owner).length).toBe(1);
  const first = await numbers(page);
  expect(first[0]).toBeGreaterThan(250); expect(first.at(-1)).toBeLessThan(350);
  // down: the bottom sentinel reads the next window by itself; the hit stays where it was on screen
  await log(page).evaluate((el) => { el.scrollTop = el.scrollHeight; });
  await expect.poll(async () => (await numbers(page)).at(-1), { timeout: 15_000 }).toBeGreaterThan(first.at(-1));
  // up: the top sentinel reads the page before by itself
  await log(page).evaluate((el) => { el.scrollTop = 0; });
  await expect.poll(async () => (await numbers(page))[0], { timeout: 15_000 }).toBeLessThan(first[0]);
  const nums = await numbers(page);
  expect(noGapsNoRepeats(nums)).toBe(true);
  expect(new Set(nums).size).toBe(nums.length);
  expect(beforeCalls(owner).length).toBeGreaterThan(0); // up used `earlier` (before=)
});

test("the capability off (history_around absent): the old paging fallback still opens the hit — and `around` is never asked", async ({ owner, page }) => {
  const { tid, ids } = await seed(owner);
  owner.shim.state.caps.history_around = false;
  try {
    await page.goto(`${owner.web}/chat?c=${tid}&m=${ids[N - 120]}`); // 120 rows back: inside the fallback's 8 pages
    const target = page.locator("article.bubble.focused");
    await expect(target).toContainText(`رسالة رقم ${N - 119}`, { timeout: 30_000 });
    await expect(target).toBeInViewport();
    expect(aroundCalls(owner).length).toBe(0);
    expect(beforeCalls(owner).length).toBeGreaterThan(0);
  } finally { owner.shim.state.caps.history_around = true; }
});

test("the capability on but the engine refuses `around`: the same paging fallback opens the hit", async ({ owner, page }) => {
  const { tid, ids } = await seed(owner);
  owner.engine.state.aroundFails = true;
  try {
    await page.goto(`${owner.web}/chat?c=${tid}&m=${ids[N - 120]}`);
    const target = page.locator("article.bubble.focused");
    await expect(target).toContainText(`رسالة رقم ${N - 119}`, { timeout: 30_000 }).catch((e) => { console.log(JSON.stringify(owner.engine.state.calls.filter((c) => /history/.test(c.path)).map((c) => c.path))); throw e; });
    await expect(target).toBeInViewport();
    expect(aroundCalls(owner).length).toBeGreaterThan(0);
    expect(beforeCalls(owner).length).toBeGreaterThan(0);
  } finally { owner.engine.state.aroundFails = false; }
});

test("a hit that is no longer in the conversation says so and changes nothing", async ({ owner, page }) => {
  const { tid } = await seed(owner);
  await page.goto(`${owner.web}/chat?c=${tid}&m=row999999`);
  await expect(page.getByText("لم تعد في هذه المحادثة")).toBeVisible({ timeout: 30_000 });
  await expect(page.locator("article.bubble.focused")).toHaveCount(0);
});
