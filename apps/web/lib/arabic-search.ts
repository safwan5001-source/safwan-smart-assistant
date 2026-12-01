/**
 * B6-3: highlighting a search hit on the CLIENT, with the same Arabic normalisation the API applies to the query
 * (services/api: alef variants أ إ آ → ا, alef maqsura ى → ي, tashkeel and tatweel removed, runs of white space → one space), plus
 * ta marbuta ة → ه and Arabic-Indic digits → ASCII (the app's own `normalizeAr` folds those two as well). Being a SUPERSET of the
 * API's folding is deliberate: the server found the row, so a highlight that is a little more tolerant than the server's rule
 * still marks where it matched, while a stricter one could miss it.
 *
 * Pure functions, no DOM: the screen renders the returned ranges with React elements (never raw HTML).
 *
 * The API also widens a query with the Arabic prefixes «ال / و / وال / ب / بال / ل / لل» (dropped, up to four forms), so the
 * highlight tries the same prefix-stripped forms of each term (a stem of at least 3 letters).
 */

const TASHKEEL = /[ً-ٰٟۖ-ۭـ]/; // harakat, dagger alef, Quranic marks, tatweel
const INVISIBLE = /[​-‏‪-‮⁦-⁩﻿]/; // zero-width and bidi controls (never part of a match)
const WS = /\s/;

/** One code point folded to its search form ("" = dropped). */
function foldChar(ch: string): string {
  if (TASHKEEL.test(ch) || INVISIBLE.test(ch)) return "";
  const c = ch.normalize("NFKC");
  // NFKC may drop a mark too (e.g. a presentation form): fold the result again, character by character
  let out = "";
  for (const x of c) {
    if (TASHKEEL.test(x) || INVISIBLE.test(x)) continue;
    if (x === "أ" || x === "إ" || x === "آ" || x === "ٱ") out += "ا";
    else if (x === "ى") out += "ي";
    else if (x === "ة") out += "ه";
    else if (x >= "٠" && x <= "٩") out += String(x.charCodeAt(0) - 0x0660);
    else if (x >= "۰" && x <= "۹") out += String(x.charCodeAt(0) - 0x06f0);
    else out += x.toLowerCase();
  }
  return out;
}

/** The folded text and, for every folded UTF-16 unit, the index in the ORIGINAL text of the code point it came from. */
export function foldWithMap(text: string): { folded: string; map: number[] } {
  let folded = "";
  const map: number[] = [];
  let pendingSpace = -1; // a run of white space collapses into one space (mapped to the run's first character)
  let i = 0;
  for (const ch of text) {
    const at = i;
    i += ch.length;
    if (WS.test(ch)) { if (pendingSpace < 0) pendingSpace = at; continue; }
    const f = foldChar(ch);
    if (!f) continue;
    if (pendingSpace >= 0) { if (folded) { folded += " "; map.push(pendingSpace); } pendingSpace = -1; }
    for (let k = 0; k < f.length; k++) { folded += f[k]; map.push(at); }
  }
  return { folded, map };
}

/** The search form of a string (what the API compares). */
export const foldArabic = (text: string): string => foldWithMap(text).folded;

const PREFIXES = ["وال", "بال", "لل", "ال", "و", "ب", "ل"] as const;
const MIN_STEM = 3;
const MAX_TERMS = 8;

/** The forms of one folded term the highlight looks for: the term itself, then its prefix-stripped stems. */
export function termForms(term: string): string[] {
  const out = [term];
  for (const p of PREFIXES) {
    if (term.startsWith(p) && term.length - p.length >= MIN_STEM) {
      const stem = term.slice(p.length);
      if (!out.includes(stem)) out.push(stem);
    }
  }
  return out;
}

/** The distinct search terms of a query (folded, split on white space), at most 8. */
export function queryTerms(query: string): string[] {
  const seen = new Set<string>();
  for (const t of foldArabic(query).split(" ")) if (t) seen.add(t);
  return [...seen].slice(0, MAX_TERMS);
}

export type Range = { start: number; end: number };

/**
 * The ranges of `text` (original UTF-16 offsets, end exclusive) that match the query, merged and sorted. Diacritics inside a match
 * belong to it (the range covers them). At most `limit` ranges (a long snippet cannot flood the screen).
 */
export function highlightRanges(text: string, query: string, limit = 24): Range[] {
  const terms = queryTerms(query);
  if (!terms.length || !text) return [];
  const { folded, map } = foldWithMap(text);
  if (!folded) return [];
  const found: Range[] = [];
  for (const term of terms) {
    for (const form of termForms(term)) {
      let from = 0;
      for (;;) {
        const at = folded.indexOf(form, from);
        if (at < 0) break;
        const start = map[at];
        const last = at + form.length - 1;
        // the original end: just after the last folded unit's source code point, covering its trailing diacritics
        let end = lastEnd(text, map[last]);
        while (end < text.length && (TASHKEEL.test(text[end]) || INVISIBLE.test(text[end]))) end++;
        found.push({ start, end });
        from = at + Math.max(form.length, 1);
      }
    }
  }
  if (!found.length) return [];
  found.sort((a, b) => a.start - b.start || b.end - a.end);
  const merged: Range[] = [];
  for (const r of found) {
    const prev = merged[merged.length - 1];
    if (prev && r.start <= prev.end) prev.end = Math.max(prev.end, r.end);
    else merged.push({ ...r });
  }
  return merged.slice(0, limit);
}
/** The index just after the code point that starts at `i`. */
function lastEnd(text: string, i: number): number {
  const cp = text.codePointAt(i);
  return i + (cp !== undefined && cp > 0xffff ? 2 : 1);
}

export type Piece = { text: string; match: boolean };
/** `text` cut into alternating plain / matched pieces (the screen renders the matched ones as <mark>). */
export function highlightPieces(text: string, query: string): Piece[] {
  const ranges = highlightRanges(text, query);
  if (!ranges.length) return [{ text, match: false }];
  const out: Piece[] = [];
  let at = 0;
  for (const r of ranges) {
    if (r.start > at) out.push({ text: text.slice(at, r.start), match: false });
    out.push({ text: text.slice(r.start, r.end), match: true });
    at = r.end;
  }
  if (at < text.length) out.push({ text: text.slice(at), match: false });
  return out;
}
