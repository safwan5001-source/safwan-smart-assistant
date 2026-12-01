// P2-B5-5 the model chip and sheet in WebKit, per conversation, with the engine's (fake, contract-shaped) catalog: changing A never
// changes B or B's request; the fallback reads as a warning on the chip; the sheet is axe-clean in both themes.
import { test, expect, axe, openChat, historyRows, tick } from "./fixtures.mjs";

test("A's model change is A's only: the chip, the engine request, B untouched", async ({ owner, page }) => {
  const A = await owner.api.thread("محادثة أ", historyRows(2));
  const B = await owner.api.thread("محادثة ب", historyRows(2));
  await openChat(page, owner.web, A);
  const chip = page.locator(".model-chip");
  // the engine's default for this conversation, from its catalog: the chip SHOWS the family and version with the level (m-4: a
  // narrow chip never cuts the level), and its accessible name says the catalog's full name
  const shows = async (short, full) => {
    await expect(chip.locator(".model-chip-name")).toHaveText(short);
    await expect(chip).toHaveAttribute("aria-label", new RegExp(`^النموذج لهذه المحادثة: ${full.replace(".", "\\.")} · `));
  };
  await shows("Opus 4.5", "Claude Opus 4.5");
  await chip.click();
  const sheet = page.locator("dialog[open].bottom-dialog");
  await expect(sheet).toContainText("لهذه المحادثة فقط");
  await expect(sheet.getByRole("radiogroup")).toBeVisible();
  await expect(sheet).toContainText("GPT-5"); // listed, unavailable with the engine's reason
  await expect(sheet).toContainText("غير متاح: تجاوز حدّ الاستخدام");
  for (const scheme of ["light", "dark"]) { await page.emulateMedia({ colorScheme: scheme }); expect(await axe(page)).toEqual([]); }
  await page.emulateMedia({ colorScheme: "light" });
  const before = owner.engine.state.calls.length;
  await sheet.getByRole("radio", { name: /Claude Sonnet 4\.5/ }).click();
  await expect(sheet.getByRole("radio", { name: /Claude Sonnet 4\.5/ })).toHaveAttribute("aria-checked", "true", { timeout: 10_000 });
  const posts = owner.engine.state.calls.slice(before).filter((c) => c.method === "POST" && /\/model$/.test(c.path)).map((c) => c.path);
  expect(posts).toEqual([`/threads/${A}/model`]);
  await sheet.getByRole("button", { name: "إغلاق" }).click();
  await shows("Sonnet 4.5", "Claude Sonnet 4.5");
  await expect(chip).toHaveAttribute("data-tone", "accent");
  await openChat(page, owner.web, B);
  await shows("Opus 4.5", "Claude Opus 4.5");
  await expect(chip).toHaveAttribute("data-tone", "neutral");
});

test("the last reply ran on another model: the chip warns, and the reply keeps its «↪ نموذج احتياطي» line", async ({ owner, page }) => {
  const at = Date.UTC(2026, 10, 28, 9, 0);
  const A = await owner.api.thread("احتياطي", [
    { role: "user", text: "سؤال", at },
    { role: "assistant", text: "إجابة من نموذج آخر", at: at + 1000, provider: "google", model: "gemini-2.5-pro", fallback: { from: "anthropic/claude-opus-4-5", to: "google/gemini-2.5-pro", reason: "rate_limit" } },
  ]);
  await openChat(page, owner.web, A);
  const chip = page.locator(".model-chip");
  await expect(chip).toHaveAttribute("data-tone", "warn");
  await expect(chip).toContainText("↪ Gemini 2.5 Pro");
  expect(await chip.getAttribute("aria-label")).toContain("نُفّذ آخر رد بنموذج احتياطي");
  await expect(page.locator(".model-fallback")).toContainText("نموذج احتياطي");
  await tick(100);
});
