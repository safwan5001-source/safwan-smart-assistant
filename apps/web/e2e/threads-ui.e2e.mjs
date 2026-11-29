// B4 (P2-B4-4) the conversation list in a real browser on the REAL stack (threads-stack.mjs: PostgreSQL, API with
// BASHT_THREADS=on, next start, the fake engine). iPhone emulation (390×844, deviceScaleFactor 2, touch, mobile), Arabic RTL.
// Covers: create, switch, rename, pin and its limit (the exact message), archive, delete (hide) and restore from «المحذوفة مؤخرًا»,
// the unknown bubble, the auto-archived banner with restore, empty states, RTL, axe, the resume-guard card, «باشت يرد الآن في …»,
// and two browser contexts: a conversation created in the first appears in the second after focus.
//
//   SAFWAN_TEST_DATABASE_URL=<disposable DSN> node e2e/threads-ui.e2e.mjs      (E2E_SHOTS=dir for screenshots)
// Browser: Playwright's Chromium (PW_CHROMIUM_PATH, or the preinstalled one). WebKit is not installed in this environment.
import { existsSync, mkdirSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { chromium, devices } from "playwright";
import { root, startThreadsStack } from "./threads-stack.mjs";

const dsn = process.env.SAFWAN_TEST_DATABASE_URL;
if (!dsn) { console.error("set SAFWAN_TEST_DATABASE_URL to a disposable PostgreSQL superuser DSN"); process.exit(2); }
const SHOTS = process.env.E2E_SHOTS ?? join(root, "apps", "web", "e2e-output", "threads");
mkdirSync(SHOTS, { recursive: true });
let fails = 0, passes = 0;
const check = (name, ok, detail = "") => { if (ok) passes++; else fails++; console.log(`${ok ? "PASS" : "FAIL"}  ${name}${!ok && detail ? `  → ${detail}` : ""}`); };
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const chromiumPath = process.env.PW_CHROMIUM_PATH || (existsSync(chromium.executablePath()) ? chromium.executablePath()
  : readdirSync("/opt/pw-browsers").filter((d) => d.startsWith("chromium-")).map((d) => `/opt/pw-browsers/${d}/chrome-linux64/chrome`).find(existsSync));
const axeFile = (() => {
  const base = join(root, "node_modules", ".pnpm");
  const d = readdirSync(base).find((x) => x.startsWith("axe-core@"));
  return d ? join(base, d, "node_modules", "axe-core", "axe.min.js") : null;
})();

const s = await startThreadsStack({ dsn });
const browser = await chromium.launch({ executablePath: chromiumPath, args: ["--no-sandbox"] });
const iphone = { ...devices["iPhone 13"], deviceScaleFactor: 2, locale: "ar", colorScheme: "light" };
const newPage = async () => {
  const ctx = await browser.newContext(iphone);
  const r = await ctx.request.post(`${s.web}/api/auth/login/code`, { headers: { origin: s.web, "sec-fetch-site": "same-origin" }, data: { code: s.ownerCode, remember: true } });
  if (r.status() !== 200) throw new Error(`login ${r.status()}`);
  const page = await ctx.newPage();
  page.on("pageerror", (e) => console.log("pageerror:", e.message));
  return { ctx, page };
};
const api = (ctx) => ({
  post: async (p, b) => (await ctx.request.post(`${s.web}/api/basht/${p}`, { headers: { origin: s.web, "sec-fetch-site": "same-origin" }, data: b })).json(),
});
const shot = (page, name) => page.screenshot({ path: join(SHOTS, `${name}.png`) });
const openList = async (page) => {
  if (await page.locator("dialog[open] .thread-list").count()) return;
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await page.locator("dialog[open] .thread-list").waitFor();
};
const closeList = async (page) => { if (await page.locator("dialog[open] .thread-list").count()) await page.locator("dialog[open]").getByRole("button", { name: "إغلاق", exact: true }).click(); };
const sheet = (page) => page.locator("dialog[open] .thread-list");
const rowOf = (page, title) => sheet(page).locator(".thread-item", { hasText: title });
const menuOf = async (page, title) => { await rowOf(page, title).getByRole("button", { name: `خيارات ${title}` }).click(); return sheet(page).getByRole("menu"); };
const header = (page) => page.locator(".chat-head .who-name");
const waitText = async (loc, text, ms = 15_000) => { const t0 = Date.now(); while (Date.now() - t0 < ms) { if ((await loc.innerText().catch(() => "")).includes(text)) return true; await tick(200); } return false; };

let dbg = null;
try {
  const { ctx, page } = await newPage();
  dbg = page;
  await page.goto(`${s.web}/chat`);
  await page.locator(".chat-head").waitFor();
  // the capability arrives with the engine status: the header names the legacy conversation (the legacy UI says «باشت»)
  await page.locator(".chat-head .who-name", { hasText: "المحادثة الأساسية" }).waitFor({ timeout: 20_000 });
  check("RTL: the document is right-to-left, Arabic", await page.evaluate(() => document.documentElement.dir === "rtl" && document.documentElement.lang.startsWith("ar")));
  check("the legacy conversation opens first, as «المحادثة الأساسية»", await waitText(header(page), "المحادثة الأساسية"));

  console.log("── the list, the first-time card, empty states");
  await openList(page);
  check("first-time card with the §12 text", (await sheet(page).locator(".thread-intro").innerText()).includes("محادثتك السابقة محفوظة كاملة كـ«المحادثة الأساسية»"));
  check("the legacy conversation is listed (no «حذف» for it, see below)", await rowOf(page, "المحادثة الأساسية").count() === 1);
  await shot(page, "01-list-first-time");
  await sheet(page).getByRole("button", { name: "المؤرشفة" }).click();
  check("empty state: no archived conversations", await waitText(sheet(page), "لا محادثات مؤرشفة"));
  await sheet(page).getByRole("button", { name: "المحذوفة مؤخرًا" }).click();
  check("empty state: nothing recently deleted, with the restore hint", await waitText(sheet(page), "لا محادثات محذوفة مؤخرًا") && (await sheet(page).innerText()).includes("يمكنك استعادتها"));
  await shot(page, "02-empty-recently-deleted");
  await sheet(page).getByRole("button", { name: "النشطة" }).click();
  await sheet(page).getByRole("button", { name: "فهمت" }).click();
  check("the first-time card goes away once read", await sheet(page).locator(".thread-intro").count() === 0);

  console.log("── create, switch, send");
  await sheet(page).getByRole("button", { name: "محادثة جديدة" }).click();
  check("create: the new conversation opens with the default title", await waitText(header(page), "محادثة ·"));
  const firstTitle = (await header(page).innerText()).trim();
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("مرحبا من المحادثة الجديدة");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  check("send: BASHT's reply arrives in THIS conversation", await waitText(page.locator(".chat-log"), "رد باشت على: مرحبا من المحادثة الجديدة"));
  await shot(page, "03-new-conversation-reply");
  await openList(page);
  await rowOf(page, "المحادثة الأساسية").locator(".thread-open").click();
  check("switch: back in the legacy conversation", await waitText(header(page), "المحادثة الأساسية"));
  check("isolation: the new conversation's messages are not in the legacy one", !(await page.locator(".chat-log").innerText()).includes("مرحبا من المحادثة الجديدة"));

  console.log("── rename, pin and its limit");
  await openList(page);
  await (await menuOf(page, firstTitle)).getByRole("menuitem", { name: "إعادة تسمية" }).click();
  await page.locator("dialog[open] input").last().fill("تقارير الأسبوع");
  await page.getByRole("button", { name: "حفظ" }).click();
  check("rename: the list shows the new name", await waitText(sheet(page), "تقارير الأسبوع"));
  await (await menuOf(page, "تقارير الأسبوع")).getByRole("menuitem", { name: "تثبيت" }).click();
  await rowOf(page, "تقارير الأسبوع").locator(".thread-pin").waitFor({ timeout: 10_000 }).catch(() => {});
  check("pin: a quiet pin icon, at the top", await rowOf(page, "تقارير الأسبوع").locator(".thread-pin").count() === 1 && (await sheet(page).locator(".thread-item").first().innerText()).includes("تقارير الأسبوع"));
  const c = api(ctx);
  for (const name of ["أ", "ب", "ج", "د"]) { const t = await c.post("threads", { title: `مثبتة ${name}` }); await c.post(`threads/${t.thread.tid}`, { pinned: true }); }
  await c.post("threads", { title: "السادسة" });
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await rowOf(page, "السادسة").waitFor();
  await (await menuOf(page, "السادسة")).getByRole("menuitem", { name: "تثبيت" }).click();
  check("pin limit: the exact message «يمكن تثبيت 5 محادثات كحد أقصى. ألغِ تثبيت إحداها أولًا»", await waitText(sheet(page), "يمكن تثبيت 5 محادثات كحد أقصى. ألغِ تثبيت إحداها أولًا"));
  await shot(page, "04-pinned-and-limit");

  console.log("── archive, delete (hide) and restore");
  await (await menuOf(page, "السادسة")).getByRole("menuitem", { name: "أرشفة" }).click();
  await tick(500);
  check("archive: it leaves the active list", await rowOf(page, "السادسة").count() === 0);
  await sheet(page).getByRole("button", { name: "المؤرشفة" }).click();
  check("…and is in «المؤرشفة»", await waitText(sheet(page), "السادسة"));
  await sheet(page).getByRole("button", { name: "النشطة" }).click();
  await (await menuOf(page, "مثبتة د")).getByRole("menuitem", { name: "حذف" }).click();
  await page.getByRole("button", { name: "حذف", exact: true }).click();
  await tick(500);
  check("delete: it leaves the active list", await rowOf(page, "مثبتة د").count() === 0);
  await sheet(page).getByRole("button", { name: "المحذوفة مؤخرًا" }).click();
  await rowOf(page, "مثبتة د").waitFor();
  await shot(page, "05-recently-deleted");
  await rowOf(page, "مثبتة د").getByRole("button", { name: "استعادة مثبتة د" }).click();
  await tick(500);
  check("restore: gone from «المحذوفة مؤخرًا»", await rowOf(page, "مثبتة د").count() === 0);
  await sheet(page).getByRole("button", { name: "النشطة" }).click();
  check("…and back in the active list (restore never re-pins)", await waitText(sheet(page), "مثبتة د") && await rowOf(page, "مثبتة د").locator(".thread-pin").count() === 0);
  check("the legacy conversation has no «حذف», and «إعادة ضبط السياق» in its menu only", await (async () => {
    const m = await menuOf(page, "المحادثة الأساسية"); const t = await m.innerText(); await shot(page, "05b-legacy-menu"); await page.keyboard.press("Escape"); return !t.includes("حذف") && t.includes("إعادة ضبط السياق");
  })());

  console.log("── a second device: created there, seen here after focus");
  const b = await newPage();
  await b.page.goto(`${s.web}/chat`);
  await b.page.locator(".chat-head .who-name", { hasText: "المحادثة الأساسية" }).waitFor({ timeout: 20_000 });
  await openList(b.page);
  await tick(1600); // (focus re-reads are throttled to one per 1.5 s)
  await c.post("threads", { title: "من الجهاز الأول" });
  await b.page.evaluate(() => window.dispatchEvent(new Event("focus")));
  check("two contexts: a conversation created on the first appears on the second after focus", await waitText(sheet(b.page), "من الجهاز الأول"));
  await b.ctx.close();

  console.log("── the unknown bubble (a cut reply)");
  check("Escape closed the menu only, not the list", await sheet(page).count() === 1);
  await openList(page);
  await rowOf(page, "تقارير الأسبوع").locator(".thread-open").click();
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("أرسل الفاتورة #cut");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  const bubble = page.locator(".bubble.send-pending");
  await bubble.waitFor({ timeout: 20_000 });
  check("unknown bubble: «لم نتأكد هل وصلت الرسالة»", (await bubble.innerText()).includes("لم نتأكد هل وصلت الرسالة"));
  check("…with «عرض المحادثة» and «تجاهل», and no automatic resend", (await bubble.innerText()).includes("عرض المحادثة") && (await bubble.innerText()).includes("تجاهل") && s.engine.sendCalls() === 2);
  check("the draft was cleared (the bubble keeps the text)", (await page.getByRole("textbox", { name: "اكتب رسالة" }).inputValue()) === "");
  await bubble.scrollIntoViewIfNeeded();
  await shot(page, "06-unknown-bubble");
  if (axeFile) {
    await tick(800); // (bubble entry animations)
    await page.addScriptTag({ path: axeFile });
    const r = await page.evaluate(async () => (await window.axe.run(document.querySelector(".chat-main"), { runOnly: ["wcag2a", "wcag2aa"] })).violations.map((v) => ({ id: v.id, impact: v.impact, n: v.nodes.length, html: v.nodes.slice(0, 2).map((x) => x.html.slice(0, 120)) })));
    const bad = r.filter((v) => v.impact === "serious" || v.impact === "critical");
    check("axe (WCAG 2 A/AA): no serious or critical violation in the conversation with the unknown bubble", bad.length === 0, JSON.stringify(bad));
  }
  await bubble.getByRole("button", { name: "عرض المحادثة" }).click();
  check("«عرض المحادثة»: a read-only check settles it (accepted) and the reply arrives — still one engine send", await waitText(page.locator(".chat-log"), "رد باشت على: أرسل الفاتورة", 20_000) && s.engine.sendCalls() === 2);
  await page.locator(".bubble.send-pending").waitFor({ state: "detached", timeout: 10_000 }).catch(() => {});
  check("…and the unknown bubble is gone", await page.locator(".bubble.send-pending").count() === 0);

  console.log("── the resume-guard approval (critical) in its own conversation only");
  const tidOf = async (title) => (await (await ctx.request.get(`${s.web}/api/basht/threads?tab=active`)).json()).threads.find((t) => t.title === title)?.tid;
  const reports = await tidOf("تقارير الأسبوع");
  s.engine.state.approvals.push({ id: "plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5f6", kind: "plugin", summary: "تشغيل مستأنف بعد إعادة التشغيل", title: "تشغيل مستأنف بعد إعادة التشغيل",
    session: "app", isApp: true, createdAt: Date.now(), expiresAt: Date.now() + 30 * 60_000, decisions: ["allow-once", "deny"], thread: reports, severity: "critical", toolName: "daftra-mcp__execute_tools" });
  const card = page.locator(".approval-card.critical");
  await card.waitFor({ timeout: 30_000 }).catch(() => {});
  check("resume guard: a critical card «تشغيل مستأنف بعد إعادة التشغيل» with the §12 text", (await card.count()) === 1 && (await card.innerText()).includes("النتيجة السابقة غير معروفة؛ تحقق من الحالة في دفترة قبل الموافقة"));
  await card.scrollIntoViewIfNeeded().catch(() => {});
  await shot(page, "07-resume-guard-card");
  await openList(page);
  await rowOf(page, "المحادثة الأساسية").locator(".thread-open").click();
  await waitText(header(page), "المحادثة الأساسية");
  await tick(1500);
  check("…and NOT in another conversation", await page.locator(".approval-card").count() === 0);
  s.engine.state.approvals = [];

  console.log("── «باشت يرد الآن في …» (a run in another conversation)");
  await openList(page);
  await rowOf(page, "تقارير الأسبوع").locator(".thread-open").click();
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("مهمة طويلة #slow");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  await page.locator(".bubble.assistant.streaming").waitFor();
  await openList(page);
  await rowOf(page, "المحادثة الأساسية").locator(".thread-open").click();
  await waitText(header(page), "المحادثة الأساسية");
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("سؤال سريع");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  check("busy elsewhere: «باشت يرد الآن في «تقارير الأسبوع»» with «فتحها»", await waitText(page.locator(".thread-busy"), "باشت يرد الآن في «تقارير الأسبوع»") && await page.locator(".thread-busy").getByRole("button", { name: "فتحها" }).count() === 1);
  check("…the draft stays (nothing was sent)", (await page.getByRole("textbox", { name: "اكتب رسالة" }).inputValue()) === "سؤال سريع");
  await shot(page, "08-busy-elsewhere");
  await tick(6500);

  console.log("── the auto-archived banner (the engine archived it after 30 days idle)");
  const old = await c.post("threads", { title: "محادثة قديمة" });
  s.engine.thread(old.thread.tid).archived = true; s.engine.thread(old.thread.tid).started = true;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await openList(page);
  await rowOf(page, "محادثة قديمة").waitFor();
  check("the list says «مؤرشفة تلقائيًا»", await waitText(rowOf(page, "محادثة قديمة"), "مؤرشفة تلقائيًا"));
  await rowOf(page, "محادثة قديمة").locator(".thread-open").click();
  const banner = page.locator(".thread-banner");
  await banner.waitFor();
  check("banner: «أُرشفت هذه المحادثة تلقائيًا بعد فترة دون نشاط.» with «استعادة»", (await banner.innerText()).includes("أُرشفت هذه المحادثة تلقائيًا بعد فترة دون نشاط.") && await banner.getByRole("button", { name: "استعادة" }).count() === 1);
  await page.getByRole("textbox", { name: "اكتب رسالة" }).fill("هل ما زلت هنا؟");
  await page.getByRole("button", { name: "إرسال", exact: true }).click();
  check("sending waits until it is restored (nothing reaches the engine)", !s.engine.state.calls.some((x) => x.path === `/threads/${old.thread.tid}/send`));
  await shot(page, "09-auto-archived-banner");
  await banner.getByRole("button", { name: "استعادة" }).click();
  await banner.waitFor({ state: "detached", timeout: 10_000 }).catch(() => {});
  check("restore: the banner goes and the engine was asked to restore", await page.locator(".thread-banner").count() === 0 && s.engine.state.calls.some((x) => x.path === `/threads/${old.thread.tid}/restore`));

  console.log("── ?c=<tid> (a push link): a deleted conversation says so");
  const gone = await c.post("threads", { title: "ستُحذف" });
  await c.post(`threads/${gone.thread.tid}`, { hidden: true, version: gone.thread.version });
  await page.goto(`${s.web}/chat?c=${gone.thread.tid}`);
  check("?c= of a deleted conversation: «حُذفت هذه المحادثة…» and the current conversation stays", await waitText(page.locator(".composer"), "حُذفت هذه المحادثة. يمكنك استعادتها من «المحذوفة مؤخرًا».")
    && !(await header(page).innerText()).includes("ستُحذف"));
  await page.goto(`${s.web}/chat?c=${old.thread.tid}`);
  check("?c= of a visible conversation opens it", await waitText(header(page), "محادثة قديمة"));

  if (axeFile) {
    await openList(page);
    await tick(800); // the sheet's opening animation (opacity) must be over before contrast is measured
    await page.addScriptTag({ path: axeFile }).catch(() => {});
    const scan = (sel) => page.evaluate(async (q) => (await window.axe.run(document.querySelector(q), { runOnly: ["wcag2a", "wcag2aa"] })).violations
      .filter((v) => v.impact === "serious" || v.impact === "critical").map((v) => ({ id: v.id, impact: v.impact, n: v.nodes.length, html: v.nodes.slice(0, 2).map((x) => x.html.slice(0, 120)) })), sel);
    const bad = await scan("dialog[open] .thread-list");
    check("axe (WCAG 2 A/AA): no serious or critical violation in the conversation list (B4)", bad.length === 0, JSON.stringify(bad));
    // the rest of the sheet is the pre-B4 screen (read-only sessions, the local archive): reported, not part of this step
    const rest = (await scan("dialog[open]")).filter((v) => !bad.some((b) => b.id === v.id));
    if (rest.length) console.log("INFO  axe, pre-existing outside the B4 list:", JSON.stringify(rest));
    const dirs = await page.evaluate(() => getComputedStyle(document.querySelector("dialog[open] .thread-list")).direction);
    check("RTL: the list lays out right-to-left", dirs === "rtl");
    await shot(page, "10-list-final");
  } else check("axe-core found in node_modules", false);
  await closeList(page);
  await ctx.close();
} catch (e) {
  check("no exception", false, e?.stack ?? String(e));
  if (dbg) { await dbg.screenshot({ path: join(SHOTS, "zz-failure.png") }).catch(() => {}); console.log((await dbg.locator(".composer").innerText().catch(() => "")).slice(0, 600)); }
  console.log(JSON.stringify(s.engine.state.calls.slice(-12)));
  console.log(JSON.stringify(s.logs(), null, 1).slice(0, 6000));
} finally {
  await s.stop();
}

// ── flag off (API without BASHT_THREADS, same engine): the legacy chat screen, exactly as before ──
const off = await startThreadsStack({ dsn, apiThreads: false });
try {
  const ctx = await browser.newContext(iphone);
  await ctx.request.post(`${off.web}/api/auth/login/code`, { headers: { origin: off.web, "sec-fetch-site": "same-origin" }, data: { code: off.ownerCode, remember: true } });
  const page = await ctx.newPage();
  await page.goto(`${off.web}/chat`);
  await page.locator(".chat-head .who-name", { hasText: "باشت" }).waitFor({ timeout: 20_000 });
  await tick(2500); // the engine status has been read by now
  await page.getByRole("button", { name: "المحادثات والأرشيف" }).click();
  await page.locator("dialog[open]").waitFor();
  check("flag off: the legacy list («باشت · المحادثة الرئيسية» and the legacy «محادثة جديدة»), no conversation list", await page.locator("dialog[open] .thread-list").count() === 0
    && (await page.locator("dialog[open]").innerText()).includes("المحادثة الرئيسية") && await page.locator("dialog[open]").getByRole("button", { name: "محادثة جديدة" }).count() === 1);
  await page.screenshot({ path: join(SHOTS, "00-flag-off-legacy-list.png") });
  check("flag off: the app never called a thread route", !off.engine.state.calls.some((x) => x.path.startsWith("/threads")));
  await ctx.close();
} catch (e) { check("flag off: no exception", false, e?.stack ?? String(e)); }
finally { await browser.close(); await off.stop(); }
console.log(`\n${passes} passed, ${fails} failed · screenshots: ${SHOTS}`);
if (fails) { console.log("THREADS UI E2E FAILED"); process.exit(1); }
console.log("THREADS UI E2E PASSED");
