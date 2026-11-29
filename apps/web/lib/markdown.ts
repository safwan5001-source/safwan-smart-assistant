/**
 * Safety rules for rendering BASHT's Markdown replies (features/chat/message-body.tsx). Pure helpers, no DOM.
 *
 * - Links: only http(s), mailto and tel. Anything else (javascript:, data:, vbscript:, file:, protocol-relative //host, …) is
 *   not a link at all; its text is still shown.
 * - Images never load from another origin: only a path the app itself serves ("/brand/x.png") is shown as an image; a remote
 *   image becomes a plain link the owner can choose to open.
 */
const LINK_PROTOCOLS = new Set(["http:", "https:", "mailto:", "tel:"]);

/** Strips the characters browsers ignore inside a URL scheme (controls, whitespace), so "java\tscript:" cannot hide. */
const squash = (url: string) => url.replace(/[\u0000-\u0020\u007f-\u009f\u200b-\u200f\u2028\u2029\ufeff]/g, "");

/** The URL if it may be a link target, else null. */
export function safeHref(url: string | null | undefined): string | null {
  if (typeof url !== "string") return null;
  const u = url.trim();
  if (!u || u.length > 2048) return null;
  const m = /^([a-z][a-z0-9+.-]*):/i.exec(squash(u));
  if (!m) return null; // relative / protocol-relative / bare text: not a link in a chat reply
  if (!LINK_PROTOCOLS.has(m[1].toLowerCase() + ":")) return null;
  if (/^https?:$/i.test(m[1] + ":")) {
    try { if (!new URL(squash(u)).hostname) return null; } catch { return null; }
  }
  return u;
}

/** True only for a same-origin path the app serves: "/x/y.png" (not "//host", not "/\\host", no scheme). */
export function isAppPath(url: string | null | undefined): url is string {
  if (typeof url !== "string") return false;
  const u = url.trim();
  return /^\/(?![/\\])/.test(u) && !/[\\\u0000-\u001f]/.test(u) && u.length <= 2048;
}

/** react-markdown's urlTransform: keep a URL only where it can be used safely; everything else becomes "". */
export function markdownUrl(url: string, key: string): string {
  if (key === "src") return isAppPath(url) || safeHref(url)?.match(/^https?:/i) ? url.trim() : "";
  return safeHref(url) ?? "";
}

/** "language-ts" → "ts" (a short, plain label; anything odd is dropped). */
export function codeLanguage(className: unknown): string {
  const m = /(?:^|\s)language-([\w#+.-]{1,24})(?:\s|$)/.exec(typeof className === "string" ? className : "");
  return m ? m[1].toLowerCase() : "";
}


/**
 * True when Markdown would change nothing in this text but its paragraphs: no inline syntax (`*_~[]<>|#\` or an entity), no line
 * that could start a list, rule, heading underline or indented code, and no bare URL / e-mail (GFM links those). Such a reply skips
 * the parser — most short replies — which measurably cuts the cost of opening a conversation on a phone. Errs towards "not plain".
 */
export function isPlainText(text: string): boolean {
  return !/[\\`*_~[\]<>|#&]/.test(text) && !/^[ \t]*([-+=]|\d{1,9}[.)])/m.test(text) && !/^( {4}|\t)/m.test(text) && !/https?:\/\/|www\.|@/i.test(text);
}

/**
 * The direction of a block from its first strong letter (Arabic/Hebrew → rtl, Latin/Greek/Cyrillic → ltr), or undefined to inherit.
 * For containers (list items, quotes, tables): the browser's dir="auto" skips children that carry their own dir, so a container
 * whose text sits in dir="auto" paragraphs would wrongly fall back to LTR.
 */
export function textDirection(text: string): "rtl" | "ltr" | undefined {
  const m = /[֐-ࣿיִ-﷿ﹰ-ﻼ]|[A-Za-zÀ-ʯͰ-ϿЀ-ӿ]/.exec(text);
  return !m ? undefined : /[֐-ࣿיִ-﷿ﹰ-ﻼ]/.test(m[0]) ? "rtl" : "ltr";
}

// ── B5 (P2-B5-7) tables ──────────────────────────────────────────────────────────────────────────────────────────────────────────
/**
 * A number as a person writes it in a table cell: Western or Arabic-Indic digits, separators (, . ٫ ٬), a sign, parentheses (an
 * accounting negative), a percent sign, and a currency before or after (SAR, ر.س, $, €, £, ﷼, USD/EUR, د.إ). Nothing else: a
 * cell with words is not a number. Digits are never converted between the two scripts.
 */
const NUM_CELL = /^(?:(?:SAR|USD|EUR|AED|ر\.س|د\.إ|[$€£﷼])\s?)?[+\-−−]?\(?[+\-−]?[0-9٠-٩]+(?:[,.٫٬][0-9٠-٩]+)*\)?\s?(?:%|٪)?(?:\s?(?:SAR|USD|EUR|AED|ر\.س|د\.إ|[$€£﷼]))?$/;
export const isNumericCell = (text: string): boolean => NUM_CELL.test(text.trim().replace(/[‎‏؜]/g, ""));
/** Share of non-empty cells that must be numbers for a column to read as numeric. */
export const NUMERIC_SHARE = 0.8;
/** For each column: true when at least 80% of its non-empty BODY cells are numbers (the header row is not counted). */
export function numericColumns(body: string[][]): boolean[] {
  const cols = Math.max(0, ...body.map((r) => r.length));
  return Array.from({ length: cols }, (_, c) => {
    const cells = body.map((r) => (r[c] ?? "").trim()).filter(Boolean);
    return cells.length > 0 && cells.filter(isNumericCell).length / cells.length >= NUMERIC_SHARE;
  });
}
/**
 * A table as tab-separated text (pastes into Sheets / Excel as cells): tabs and line breaks inside a cell become spaces. A cell that
 * a spreadsheet would run as a formula (= + - @, or a tab / carriage return in front) gets a leading «'» — unless it is a number
 * («-12.5%» stays a number) (review M-2: a reply's table must never become a formula on paste).
 */
// zero-width and joiners (200B–200F), bidi embeddings/overrides (202A–202E) and isolates (2066–2069), word joiner and invisible
// operators (2060–2064), the Arabic letter mark (061C), the soft hyphen (00AD), the Mongolian vowel separator (180E), the BOM (FEFF)
const LEADING_INVISIBLE = /^[\s\u00AD\u180E\u200B-\u200F\u202A-\u202E\u2060-\u2064\u2066-\u2069\u061C\uFEFF]+/;
export function tableToTsv(rows: string[][]): string {
  const safe = (raw: string) => {
    const c = raw.replace(/[\t\r\n]+/g, " ").trim();
    // Codex P2: judge the cell AS EXPORTED (a "\n=1+1" or "&nbsp;=1+1" cell is "=1+1" once normalised), and look past any
    // leading invisible formatting characters (zero-width, bidi marks, BOM) a spreadsheet would not count as text
    const lead = c.replace(LEADING_INVISIBLE, "");
    return /^[=+\-@]/.test(lead) && !isNumericCell(lead) ? "'" + c : c;
  };
  return rows.map((r) => r.map(safe).join("\t")).join("\n");
}

type HNode = { type: string; tagName?: string; value?: string; properties?: Record<string, unknown>; children?: HNode[] };
const textOfNode = (n: HNode): string => (n.type === "text" ? n.value ?? "" : (n.children ?? []).map(textOfNode).join(""));
const childEls = (n: HNode, tags: string[]) => (n.children ?? []).filter((c) => c.type === "element" && tags.includes(c.tagName ?? ""));
/** The rows of a table node (header row first), each a list of cell texts. */
export function tableRows(table: HNode): { head: string[][]; body: string[][] } {
  const sect = (tag: string) => childEls(table, [tag]).flatMap((s) => childEls(s, ["tr"])).map((tr) => childEls(tr, ["th", "td"]).map(textOfNode));
  return { head: sect("thead"), body: sect("tbody") };
}
/**
 * A tiny rehype step (no dependency): numeric columns get `class="num"` and `dir="ltr"` on their cells (aligned on the units,
 * tabular digits, never reversed), the first column gets `class="first"` (sticky at the start side). Pure tree edit.
 */
export function rehypeTableColumns() {
  return (tree: HNode) => {
    const walk = (n: HNode) => {
      if (n.type === "element" && n.tagName === "table") {
        const num = numericColumns(tableRows(n).body);
        for (const s of childEls(n, ["thead", "tbody"])) for (const tr of childEls(s, ["tr"])) childEls(tr, ["th", "td"]).forEach((cell, i) => {
          const cls = [...(Array.isArray(cell.properties?.className) ? (cell.properties!.className as string[]) : []), ...(i === 0 ? ["first"] : []), ...(num[i] ? ["num"] : [])];
          cell.properties = { ...(cell.properties ?? {}), ...(cls.length ? { className: cls } : {}), ...(num[i] ? { dir: "ltr" } : {}) };
        });
      }
      for (const c of n.children ?? []) walk(c);
    };
    walk(tree);
  };
}
