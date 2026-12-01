/**
 * B5 (P2-B5-7) tables, code and the conversation's first screen. Mutants killed here (plan §8): a zero threshold for numeric
 * columns; numeric cells without dir="ltr"; max-block-size back on the table (a vertical scroll inside the log); a suggestion that sends.
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
import { isNumericCell, NUMERIC_SHARE, numericColumns, rehypeTableColumns, tableToTsv } from "@/lib/markdown";
import MessageBody, { CODE_FOLD, TABLE_FOLD } from "@/features/chat/message-body";

const src = (p: string) => readFileSync(new URL("../" + p, import.meta.url), "utf8");

describe("numericColumns: a column is numeric when ≥ 80% of its cells are numbers", () => {
  it.each([
    "1,240", "1240", "-12.5%", "+2.5%", "98%", "(1,240)", "SAR 86,400", "86,400 SAR", "ر.س 1,200", "1,200 ر.س", "$12.50", "€ 9", "١٢٣", "١٬٢٤٠", "٣٫٥", "٩٨٪", "−4",
  ])("«%s» is a number", (c) => expect(isNumericCell(c)).toBe(true));
  it.each(["1,240 طلب", "الأحد", "v2.1", "12 - 14", "", "N/A", "abc 12"])("«%s» is not", (c) => expect(isNumericCell(c)).toBe(false));
  it("the 80% rule over non-empty body cells; mixed and mostly-text columns are not numeric", () => {
    expect(NUMERIC_SHARE).toBe(0.8);
    const body = [["الأحد", "1,240", "98%", "عادي", "12"], ["الاثنين", "1,310", "99%", "ذروة", "نعم"], ["الثلاثاء", "", "97%", "عادي", "14"], ["الأربعاء", "1,450", "96%", "ذروة", "15"], ["الخميس", "1,520", "95%", "عادي", "16"]];
    expect(numericColumns(body)).toEqual([false, true, true, false, true]); // 4/5 = 80% is numeric
    expect(numericColumns([["1"], ["a"], ["b"]])).toEqual([false]); // 1/3
    expect(numericColumns([[""], [""]])).toEqual([false]); // nothing to judge
  });
  it("tab-separated copy: tabs and line breaks inside a cell become spaces", () => {
    expect(tableToTsv([["اليوم", "الملاحظة"], ["الأحد", "سطر\nثانٍ\tو"]])).toBe("اليوم\tالملاحظة\nالأحد\tسطر ثانٍ و");
  });
  it("review M-2: a cell a spreadsheet would run as a formula gets a leading «'»; numbers stay numbers", () => {
    expect(tableToTsv([["=HYPERLINK(\"http://x\")", "+1+1", "-cmd", "@SUM(A1)", "\t=1", "\r=2"]])).toBe("'=HYPERLINK(\"http://x\")\t'+1+1\t'-cmd\t'@SUM(A1)\t'=1\t'=2");
    expect(tableToTsv([["-12.5%", "+4.0%", "-1,240", "عادي"]])).toBe("-12.5%\t+4.0%\t-1,240\tعادي");
    // Codex P2: whitespace or invisible characters in front of the marker are normalised away, so the check runs on the exported cell
    expect(tableToTsv([["\n=1+1", "\u00A0=1+1", " \r\n+SUM(A1)", "\u200B=1", "\u200F@x", "\uFEFF-cmd"]])).toBe(
      "'=1+1\t'=1+1\t'+SUM(A1)\t'\u200B=1\t'\u200F@x\t'-cmd"); // trim() already drops a BOM
    expect(tableToTsv([["\n-5", "\u00A0+3.2", "\u200E-1,240"]])).toBe("-5\t+3.2\t\u200E-1,240");
    // verifier m-5: the bidi isolates (U+2066–2069), the soft hyphen (U+00AD) and the Mongolian vowel separator (U+180E) too
    for (const inv of ["\u2066", "\u2067", "\u2068", "\u2069", "\u00AD", "\u180E", "\u2066\u00AD\u2069"]) {
      expect(tableToTsv([[inv + "=1+1"]])).toBe("'" + inv + "=1+1");
      expect(tableToTsv([[inv + "-12"]])).toBe(inv + "-12"); // still a number
    }
  });
  it("the rehype step marks numeric cells (dir=ltr) and the first column, header included", () => {
    const cell = (tag: string, t: string) => ({ type: "element", tagName: tag, properties: {}, children: [{ type: "text", value: t }] });
    const tr = (tag: string, cells: string[]) => ({ type: "element", tagName: "tr", children: cells.map((c) => cell(tag, c)) });
    const table = { type: "element", tagName: "table", children: [
      { type: "element", tagName: "thead", children: [tr("th", ["اليوم", "الطلبات"])] },
      { type: "element", tagName: "tbody", children: [tr("td", ["الأحد", "1,240"]), tr("td", ["الاثنين", "1,310"])] }] };
    const tree = { type: "root", children: [table] };
    rehypeTableColumns()(tree);
    const th = table.children[0].children![0].children![1] as { properties: Record<string, unknown> };
    const td0 = table.children[1].children![0].children![0] as { properties: Record<string, unknown> };
    const td1 = table.children[1].children![0].children![1] as { properties: Record<string, unknown> };
    expect(th.properties).toMatchObject({ className: ["num"], dir: "ltr" });
    expect(td0.properties).toMatchObject({ className: ["first"] });
    expect(td0.properties.dir).toBeUndefined();
    expect(td1.properties).toMatchObject({ className: ["num"], dir: "ltr" });
  });
});

const md = (t: string) => renderToStaticMarkup(createElement(MessageBody, { text: t }));
const table = (rows: number, cols = 3) => [`| ${Array.from({ length: cols }, (_, i) => (i ? `ع${i}` : "اليوم")).join(" | ")} |`, `|${"---|".repeat(cols)}`,
  ...Array.from({ length: rows }, (_, r) => `| يوم ${r + 1} | ${Array.from({ length: cols - 1 }, (_, i) => `${(r + 1) * 10 + i},000`).join(" | ")} |`)].join("\n");

describe("a table in a reply", () => {
  it("its own region named by its first header, a bar with the row count and «نسخ»; numbers LTR", () => {
    const h = md(table(3));
    expect(h).toContain('role="region" aria-label="جدول: اليوم" tabindex="0"');
    expect(h).toContain("جدول · <bdi class=\"num\">3</bdi> صفوف");
    expect(h).toContain('aria-label="نسخ الجدول"');
    expect(h).toMatch(/<td class="num" dir="ltr">10,000<\/td>/);
    expect(h).toMatch(/<td class="first">يوم 1<\/td>/);
    expect(h).not.toContain("توسيع الجدول"); // 3 columns, 3 rows: nothing to expand
  });
  it("wide (> 4 columns) or long (> 8 rows): «توسيع»; past 25 rows the rest folds with «عرض كل الصفوف (N)»", () => {
    expect(md(table(3, 6))).toContain('aria-label="توسيع الجدول"');
    expect(md(table(9))).toContain('aria-label="توسيع الجدول"');
    expect(TABLE_FOLD).toBe(25);
    const long = md(table(30));
    expect(long).toContain('data-folded="true"');
    expect(long).toContain("عرض كل الصفوف (30)");
  });
  it("the table scrolls sideways only: no max-block-size (no vertical scroll inside the log)", () => {
    const css = src("features/chat/chat.css");
    const rule = /\.md-body \.md-table \{([^}]*)\}/.exec(css)?.[1] ?? "";
    expect(rule).toMatch(/overflow-x: auto/);
    expect(rule).toMatch(/overflow-y: hidden/);
    expect(rule).not.toMatch(/max-block-size/);
    expect(css).toMatch(/\.md-body :is\(td, th\)\.num \{ direction: ltr; text-align: end; font-variant-numeric: tabular-nums;/);
    expect(css).toMatch(/\.md-body :is\(td, th\)\.first \{ position: sticky; inset-inline-start: 0;/);
  });
});

describe("code in a reply", () => {
  it("more than 30 lines fold, with «عرض الكل (N سطرًا)»; LTR and copy as before", () => {
    expect(CODE_FOLD).toBe(30);
    const long = md("```ts\n" + Array.from({ length: 36 }, (_, i) => `line${i}`).join("\n") + "\n```");
    expect(long).toContain('<pre dir="ltr" tabindex="0" data-folded="true">');
    expect(long).toContain("عرض الكل (36 سطرًا)");
    const short = md("```ts\nconst a = 1;\n```");
    expect(short).not.toContain("data-folded");
    expect(short).toContain('aria-label="نسخ الكود"');
  });
});

describe("messages and the first screen", () => {
  const chat = src("features/chat/chat-screen.tsx");
  it("each message has a hidden heading (VoiceOver's headings rotor walks the messages)", () => {
    expect(chat).toMatch(/function MsgHeading\(\{ who, at \}: \{ who: string; at: number \}\) \{\s*return <h2 className="sr-only">/);
    expect(chat.match(/<MsgHeading /g)!.length).toBeGreaterThanOrEqual(5);
    expect(src("features/chat/thread-list.tsx")).toContain('<h2 className="sr-only">أنت، {formatTime(p.createdAt)}</h2>');
  });
  it("the owner's bubble stays on the start side (right in RTL); BASHT's reply is full width", () => {
    const css = src("features/chat/chat.css");
    expect(css).toMatch(/\.bubble \{[^}]*align-self: flex-start;/);
    expect(css).toMatch(/\.bubble\.assistant \{ align-self: stretch; max-width: var\(--measure\);/);
  });
  it("suggestions fill the composer only — they never send", () => {
    expect(chat).toMatch(/className="suggest-card" onClick=\{\(\) => \{ fillDraft\(s\.text\); input\.current\?\.focus\(\); \}\}/);
    expect(chat).toContain("محادثة جديدة بسياقها الخاص. شخصية باشت وذاكرته المعتمدة مشتركة.");
  });
});
