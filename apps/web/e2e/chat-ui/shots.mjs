// B5 final screenshots of the REAL implementation (not the mockup): the main states at 375, 390 and 430 px, light and dark, @2x,
// WebKit with iPhone emulation, on the real B4 stack with the fake engine's contract-shaped data. Test data only.
//
//   SAFWAN_TEST_DATABASE_URL=<disposable DSN> node e2e/chat-ui/shots.mjs <outDir>
// (Build with NEXT_PUBLIC_HQ_ENABLED=1 to show the bottom navigation with «المقر».)
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { webkit, chromium, devices } from "playwright";
import { startThreadsStack } from "../threads-stack.mjs";
import { historyRows, TABLE_REPLY } from "../chat-fixtures.mjs";

const out = process.argv[2] ?? "e2e-output/chat-final";
mkdirSync(out, { recursive: true });
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const SIZES = [{ w: 375, h: 667, name: "se" }, { w: 390, h: 844, name: "390" }, { w: 430, h: 932, name: "430" }];
const at = Date.UTC(2026, 10, 28, 6, 0);
const seeded = () => [...historyRows(6, { endAt: at }),
  { role: "user", text: "وزّع السائقين على أيام الأسبوع حسب متوسط الطلبات", at: at + 60_000 },
  { role: "assistant", text: TABLE_REPLY, at: at + 120_000, provider: "anthropic", model: "claude-opus-4-5" }];
// emulated keyboard: a visualViewport stand-in that shrinks like iOS's (plus a drawn placeholder where the keyboard would be)
const FAKE_VV = () => {
  const ls = new Set(); let kb = 0;
  const vv = { get height() { return window.innerHeight - kb; }, get width() { return window.innerWidth; }, offsetTop: 0, offsetLeft: 0, pageTop: 0, scale: 1,
    addEventListener: (t, f) => { if (t === "resize") ls.add(f); }, removeEventListener: (t, f) => ls.delete(f) };
  Object.defineProperty(window, "visualViewport", { configurable: true, get: () => vv });
  window.__kb = (h) => {
    kb = h; ls.forEach((f) => f());
    let k = document.getElementById("__kb"); if (!k) { k = document.createElement("div"); k.id = "__kb"; document.body.append(k); }
    k.style.cssText = `position:fixed;inset-inline:0;bottom:0;height:${h}px;z-index:99999;background:repeating-linear-gradient(90deg,#c9c6d4 0 34px,#d9d6e2 34px 38px);display:${h ? "grid" : "none"};place-items:center;font:600 15px system-ui;color:#4a4560`;
    k.textContent = "لوحة المفاتيح (محاكاة)";
  };
};

const s = await startThreadsStack({ dsn: process.env.SAFWAN_TEST_DATABASE_URL, rich: true });
let browser; try { browser = await webkit.launch(); } catch { browser = await chromium.launch({ args: ["--no-sandbox"] }); }
const done = [];
try {
  for (const size of SIZES) for (const scheme of ["light", "dark"]) {
    const ctx = await browser.newContext({ ...devices["iPhone 13"], viewport: { width: size.w, height: size.h }, screen: { width: size.w, height: size.h }, deviceScaleFactor: 2,
      locale: "ar", timezoneId: "Asia/Riyadh", colorScheme: scheme, reducedMotion: "reduce" });
    await ctx.addInitScript(FAKE_VV);
    const h = { origin: s.web, "sec-fetch-site": "same-origin" };
    await ctx.request.post(`${s.web}/api/auth/login/code`, { headers: h, data: { code: s.ownerCode, remember: true } });
    await ctx.addCookies((await ctx.cookies()).map((c) => ({ ...c, secure: false })));
    const mk = async (title, rows = []) => { const t = (await (await ctx.request.post(`${s.web}/api/basht/threads`, { headers: h, data: { title } })).json()).thread.tid; if (rows.length) s.engine.seed(t, rows); return t; };
    const page = await ctx.newPage();
    const box = page.getByRole("textbox", { name: "اكتب رسالة" });
    const open = async (tid) => {
      const st = page.waitForResponse((r) => r.url().includes("/api/auth/status")).catch(() => null);
      await page.goto(`${s.web}/chat?c=${tid}`); await st; await box.waitFor({ timeout: 30_000 });
      const title = (await (await page.request.get(`${s.web}/api/basht/threads/${tid}`)).json()).thread?.title;
      await page.locator(".chat-head .who-name", { hasText: title }).waitFor({ timeout: 20_000 }); await tick(1500);
    };
    const shot = async (name) => { await page.evaluate(() => document.fonts.ready); await tick(500); const f = join(out, `${name}-${size.name}-${scheme}.png`); await page.screenshot({ path: f }); done.push(f); };
    const send = async (t) => { await box.fill(t); await page.getByRole("button", { name: "إرسال", exact: true }).click(); };

    const plan = await mk("خطة توزيع الأسبوع", seeded());
    await open(plan);
    await shot("01-chat-table");
    await page.getByRole("button", { name: "إضافة إلى الرسالة" }).click(); await page.locator("dialog[open] .plus-tiles").waitFor(); await tick(500);
    await shot("03-plus-sheet"); await page.keyboard.press("Escape"); await tick(400);
    await page.locator(".model-chip").click(); await page.locator("dialog[open] [role=radiogroup]").waitFor(); await tick(800);
    await shot("04-model-sheet"); await page.keyboard.press("Escape"); await tick(400);

    // the long report: its beginning on screen
    await send("التقرير الأسبوعي الكامل #report");
    await page.locator("article.bubble.assistant:not(.streaming)", { hasText: "ملخص الأسبوع" }).waitFor({ timeout: 20_000 }); await tick(800);
    await page.locator("article.bubble.assistant:not(.streaming)", { hasText: "ملخص الأسبوع" }).evaluate((el) => el.scrollIntoView({ block: "start" }));
    await tick(400);
    await shot("02-long-report");

    // «أحدث الرسائل» with its count: a reply lands while the reader is far up
    await page.locator(".chat-log").evaluate((el) => { el.scrollTop = el.scrollHeight; });
    await send("لخّص الأسبوع في سطرين #slow");
    await tick(1500);
    await page.locator(".chat-log").evaluate((el) => { el.scrollTop = Math.max(0, el.scrollHeight - el.clientHeight * 3.2); el.dispatchEvent(new Event("scroll")); });
    await page.locator(".jump-count").waitFor({ timeout: 20_000 }); await tick(600);
    await shot("06-jump-latest");

    // the «unknown» bubble
    await page.locator(".chat-log").evaluate((el) => { el.scrollTop = el.scrollHeight; });
    await send("أرسل الجدول لمشرف الفترة المسائية #cut");
    await page.locator(".bubble.send-pending").waitFor({ timeout: 20_000 }); await box.blur(); await tick(800);
    await shot("07-unknown-bubble");

    // the resume-guard approval card (critical), in its own conversation
    s.engine.state.approvals.push({ id: `plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5${String(done.length % 10)}${size.w % 10}`, kind: "plugin", summary: "تشغيل مستأنف بعد إعادة التشغيل", title: "تشغيل مستأنف بعد إعادة التشغيل",
      session: "app", isApp: true, createdAt: Date.now(), expiresAt: Date.now() + 30 * 60_000, decisions: ["allow-once", "deny"], thread: plan, severity: "critical", toolName: "daftra-mcp__execute_tools" });
    await page.locator(".approval-card.critical").waitFor({ timeout: 30_000 }).catch(() => {});
    await page.locator(".approval-card.critical").scrollIntoViewIfNeeded().catch(() => {}); await tick(600);
    await shot("08-approval-card");
    s.engine.state.approvals = [];

    // a draft restored (written in another visit, back on the device)
    const draftT = await mk("مسودة محفوظة", historyRows(4, { endAt: at }));
    await open(draftT);
    await box.fill("جهّز قائمة السائقين الاحتياطيين ليوم الخميس، مع أرقام التواصل");
    await box.blur(); await tick(600);
    await open(plan); await open(draftT);
    await page.locator(".draft-tag").waitFor({ timeout: 10_000 });
    await shot("05-draft-restored");

    // keyboard open (emulated)
    await box.click(); await page.evaluate(() => window.__kb(Math.round(window.innerHeight * 0.4))); await tick(800);
    await shot("09-keyboard-open");
    await page.evaluate(() => window.__kb(0)); await box.blur(); await tick(400);

    // a new conversation, with the bottom navigation (HQ build)
    const fresh = await mk("محادثة جديدة");
    await open(fresh);
    await shot("10-new-and-nav");
    await ctx.close();
  }
  console.log(JSON.stringify({ browser: `${browser.browserType().name()} ${browser.version()}`, files: done.length }));
} finally { await browser.close(); await s.stop(); }
