// P2-B5-0: screenshots of the chat screen BEFORE B5 (the baseline the redesign is compared with). WebKit when installed, else
// Chromium; iPhone 13 390×844 @2x, light and dark. Test data only (fake engine, rich mode).
//   SAFWAN_TEST_DATABASE_URL=<disposable DSN> node e2e/chat-ui/shots-before.mjs <outDir>
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { webkit, chromium, devices } from "playwright";
import { startThreadsStack } from "../threads-stack.mjs";
import { historyRows } from "../chat-fixtures.mjs";

const out = process.argv[2] ?? "e2e-output/chat-before";
mkdirSync(out, { recursive: true });
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const s = await startThreadsStack({ dsn: process.env.SAFWAN_TEST_DATABASE_URL, rich: true });
let browser;
try { browser = await webkit.launch(); } catch { browser = await chromium.launch({ args: ["--no-sandbox"] }); }
try {
  for (const scheme of ["light", "dark"]) {
    const ctx = await browser.newContext({ ...devices["iPhone 13"], viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, locale: "ar", colorScheme: scheme, reducedMotion: "reduce" });
    const h = { origin: s.web, "sec-fetch-site": "same-origin" };
    await ctx.request.post(`${s.web}/api/auth/login/code`, { headers: h, data: { code: s.ownerCode, remember: true } });
    await ctx.addCookies((await ctx.cookies()).map((c) => ({ ...c, secure: false }))); // WebKit: no Secure cookie over plain http
    const tid = (await (await ctx.request.post(`${s.web}/api/basht/threads`, { headers: h, data: { title: `قبل ${scheme}` } })).json()).thread.tid;
    s.engine.seed(tid, historyRows(12));
    const page = await ctx.newPage();
    await page.goto(`${s.web}/chat?c=${tid}`);
    const box = page.getByRole("textbox", { name: "اكتب رسالة" });
    await box.waitFor({ timeout: 30_000 }); await tick(2500);
    await page.screenshot({ path: join(out, `before-${scheme}-1-chat.png`) });
    await box.fill("جدول التوزيع #table"); await page.getByRole("button", { name: "إرسال", exact: true }).click();
    await page.locator(".md-table").waitFor({ timeout: 20_000 }); await tick(1500);
    await page.screenshot({ path: join(out, `before-${scheme}-2-table.png`) });
    const model = page.getByRole("button", { name: "النموذج والقدرات" });
    if (await model.count()) { await model.click(); await tick(1500); await page.screenshot({ path: join(out, `before-${scheme}-3-model.png`) }); await page.keyboard.press("Escape"); await tick(400); }
    await page.getByRole("button", { name: "المحادثات والأرشيف" }).click(); await tick(1200);
    await page.screenshot({ path: join(out, `before-${scheme}-4-list.png`) });
    await ctx.close();
  }
  console.log("browser:", browser.browserType().name(), browser.version());
} finally { await browser.close(); await s.stop(); }
