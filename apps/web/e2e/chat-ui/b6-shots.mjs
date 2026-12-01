// B6 screenshots of the REAL implementation at iPhone 13 size (390x844, @1x to keep the files small), dark and light, on the real B4 stack
// with the B6 API test double (e2e/b6-shim.mjs) and the fake engine's contract-shaped data. Test data only.
//
//   SAFWAN_TEST_DATABASE_URL=<disposable DSN> node e2e/chat-ui/b6-shots.mjs <outDir>      (docs/verification/b6)
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { webkit, chromium, devices } from "playwright";
import { startThreadsStack } from "../threads-stack.mjs";
import { MAIN_KEY, WA_OWNER_KEY } from "../fake-engine.mjs";
import { historyRows } from "../chat-fixtures.mjs";

const out = process.argv[2] ?? "e2e-output/b6-shots";
mkdirSync(out, { recursive: true });
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const H = 3600_000, D = 24 * H;
const s = await startThreadsStack({ dsn: process.env.SAFWAN_TEST_DATABASE_URL, rich: true, b6: true });
let browser; try { browser = await webkit.launch(); } catch { browser = await chromium.launch({ executablePath: process.env.PW_CHROMIUM_PATH, args: ["--no-sandbox"] }); }
const done = [];
try {
  const now = Date.now();
  const hdr = { origin: s.web, "sec-fetch-site": "same-origin" };
  const seedFor = async (ctx) => {
    const mk = async (title, rows) => { const t = (await (await ctx.request.post(`${s.web}/api/basht/threads`, { headers: hdr, data: { title } })).json()).thread.tid; s.engine.seed(t, rows); return t; };
    const a = await mk("اجتماعات الأسبوع", [...historyRows(4), { role: "user", text: "هل تم تحديد موعد الاجتماع مع سالم؟", at: now - 4 * D }, { role: "assistant", text: "نعم، الاجتماع مع سالم يوم الأحد الساعة العاشرة صباحًا في المكتب الرئيسي.", at: now - 4 * D + 60_000 }].sort((x, y) => x.at - y.at));
    const b = await mk("تقرير المبيعات", historyRows(4));
    const c = await mk("أفكار الإطلاق", historyRows(2));
    s.engine.seedKey(MAIN_KEY, [{ role: "user", text: "ذكّرني باجتماع مجلس الإدارة الأسبوع القادم", at: now - 3 * H }, { role: "assistant", text: "سأذكّرك قبل الاجتماع بيوم.", at: now - 3 * H + 30_000 }]);
    s.engine.seedKey(WA_OWNER_KEY, [{ role: "user", text: "لا تنسَ الاجتماع غدًا", at: now - 20 * 60_000 }, { role: "assistant", text: "تم، سأحضر الاجتماع في موعده.", at: now - 19 * 60_000 }]);
    return { a, b, c };
  };
  for (const scheme of ["dark", "light"]) {
    const ctx = await browser.newContext({ ...Object.fromEntries(Object.entries(devices["iPhone 13"]).filter(([k]) => k !== "defaultBrowserType")), deviceScaleFactor: 1, locale: "ar", timezoneId: "Asia/Riyadh", colorScheme: scheme, reducedMotion: "reduce" });
    await ctx.request.post(`${s.web}/api/auth/login/code`, { headers: hdr, data: { code: s.ownerCode, remember: true } });
    await ctx.addCookies((await ctx.cookies()).map((c) => ({ ...c, secure: false })));
    const page = await ctx.newPage();
    const { a, b, c } = await seedFor(ctx);
    s.shim.readAll();
    s.shim.state.indexing = false;
    const shot = async (name) => { await page.evaluate(() => document.fonts.ready); await tick(400); const f = join(out, `b6-${name}-${scheme}.png`); await page.screenshot({ path: f }); done.push(f); };
    const open = async (tid) => {
      const st = page.waitForResponse((r) => r.url().includes("/api/auth/status")).catch(() => null);
      await page.goto(`${s.web}/chat?c=${tid}`); await st;
      await page.getByRole("textbox", { name: "اكتب رسالة" }).waitFor({ timeout: 30_000 });
      await page.locator(".chat-head .who-name", { hasText: /./ }).waitFor(); await tick(1500);
    };
    // 1: unread dots in the list (another device answered in two conversations)
    await open(c);
    s.engine.thread(a).lastActivityAt = Date.now() + 5; s.engine.emit("chat.final", a);
    s.engine.thread(b).lastActivityAt = Date.now() + 6; s.engine.emit("chat.final", b);
    await tick(2500);
    await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
    await page.locator('dialog[open] li.thread-item[data-unread="true"]').first().waitFor();
    await shot("1-unread-list");
    // 2: the global search with results (three sources, the match marked)
    await page.getByRole("button", { name: "بحث في كل المحادثات" }).click();
    await page.locator("dialog[open] .gs").waitFor();
    await page.locator("dialog[open]").getByRole("searchbox", { name: "ابحث في المحادثات" }).fill("اجتماع");
    await page.locator("dialog[open] button.gs-hit").first().waitFor();
    await shot("2-search-results");
    // 3: indexing, with the results so far
    s.shim.state.indexing = true;
    await page.locator("dialog[open] button.gs-chip", { hasText: /^الرئيسية$/ }).click();
    await page.locator('dialog[open] [data-state="indexing"]').waitFor();
    await shot("3-search-indexing");
    s.shim.state.indexing = false;
    // 4: the read-only viewer of a WhatsApp hit
    await page.locator("dialog[open] button.gs-chip", { hasText: /^واتساب$/ }).click();
    await page.locator("dialog[open] button.gs-hit", { hasText: "لا تنسَ الاجتماع غدًا" }).click();
    await page.locator("article.bubble.focused").waitFor({ timeout: 20_000 }); await tick(800);
    await shot("4-readonly-whatsapp");
    await ctx.close();
  }
} finally { await s.stop(); await browser.close(); }
console.log(done.join("\n"));
