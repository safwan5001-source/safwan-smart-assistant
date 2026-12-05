/**
 * Chunking of BASHT's reply for speech — pure functions, no browser, no network (B8-2).
 *
 *  - `splitForSpeech` (unchanged behaviour): sentence-aligned chunks of ≤ MAX_SPEAK_CHARS, for the classic path.
 *  - `splitForLatency`: the same text, but the FIRST chunk is short (≈ one sentence, ≤ 120 chars) so the first sound arrives after a
 *    short TTS call instead of a long one; later chunks are sentence-grouped (second ≤ 400, then up to MAX_SPEAK_CHARS) so a live
 *    reply costs few /speak requests (engine limit 30/min, BFF 60/min). Hard cap stays MAX_SPEAK_CHARS.
 *  - `createStreamChunker`: the same policy over a reply that is still being written. It is fed the CUMULATIVE partial text, hands out
 *    a chunk only once its sentence is confirmed (something follows it), and at the end reports whether the final text still extends
 *    what was already handed out ("diverged" otherwise — the caller then falls back to speaking the final text from the start).
 */
import { speakableText } from "./speakable";

/** The engine's per-request limit for one /speak call (unchanged). */
export const MAX_SPEAK_CHARS = 1500;
/** First chunk: ≈ one short sentence. Smaller than this is merged with the next sentence when it is already there. */
export const FIRST_CHUNK_MAX = 120;
export const FIRST_CHUNK_MIN = 40;
export const SECOND_CHUNK_MAX = 400;
export const LATER_CHUNK_MAX = MAX_SPEAK_CHARS;
/**
 * While a reply streams, a later group waits until it holds at least this much (or the reply is final): the second chunk
 * `SECOND_MIN_EMIT`, the others `MIN_EMIT`. Fewer, longer chunks = fewer /speak requests per reply; the player simply waits
 * («يجهّز الصوت») if the audio runs out before the next chunk is written.
 */
export const SECOND_MIN_EMIT = 120;
export const MIN_EMIT = 200;
/** A first sentence still unfinished after this many characters is cut at its last clause/word so the voice can start. */
export const SOFT_FIRST_AT = 150;

const SENTENCE_END = /(?<=[.!?؟…。\n])\s+/u;
/**
 * Boundaries for the latency-first grouping: the same, plus a single line break (speakableText already dropped list markers and empty
 * lines, so a bullet list without punctuation is one item per line instead of one 150-character run). Never splits inside a number:
 * a break needs a newline or whitespace AFTER sentence punctuation, so "12.5" and "1,243" are untouched.
 */
const BOUNDARY = /(?<=[.!?؟…。])\s+|\n\s*/u;
const CLAUSE_END = /(?<=[،؛,;:])\s+/u;

/** Pieces of `s` no longer than `max`: by clause, then by word, then (a single overlong word) by length. */
function pieces(s: string, max: number): string[] {
  if (s.length <= max) return [s];
  const out: string[] = [];
  for (const level of [CLAUSE_END, /\s+/u]) {
    const parts = s.split(level).filter(Boolean);
    if (parts.length > 1) { for (const p of pack(parts, max, " ")) out.push(...pieces(p, max)); return out; }
  }
  for (let i = 0; i < s.length; i += max) out.push(s.slice(i, i + max));
  return out;
}
function pack(parts: string[], max: number, sep: string): string[] {
  const out: string[] = [];
  let cur = "";
  for (const p of parts) {
    if (!cur) cur = p;
    else if (cur.length + sep.length + p.length <= max) cur += sep + p;
    else { out.push(cur); cur = p; }
  }
  if (cur) out.push(cur);
  return out;
}

/** A reply as speakable chunks of ≤ `max` characters, cut on sentence boundaries (then clauses, then words). Order preserved. */
export function splitForSpeech(text: string, max = MAX_SPEAK_CHARS): string[] {
  const clean = text.replace(/\r\n?/g, "\n").trim();
  if (!clean) return [];
  const sentences = clean.split(SENTENCE_END).map((s) => s.trim()).filter(Boolean).flatMap((s) => pieces(s, max));
  return pack(sentences, max, " ").map((c) => c.trim()).filter(Boolean);
}

// ── latency-first grouping ─────────────────────────────────────────────────────────────────────────────────────────────
type Item = { t: string; s: number };

/** Cuts `t` at its last clause end (then last word end) within `cap` and at least `minPos` in; `hard` when it had to cut mid-word. */
export function cutAt(t: string, cap: number, minPos: number): { head: string; tail: string; hard: boolean } {
  let at = -1;
  for (const m of t.slice(0, cap + 1).matchAll(/[،؛,;:](?=\s)/gu)) { const k = (m.index ?? 0) + 1; if (k >= minPos && k <= cap) at = k; }
  if (at < 0) for (let k = Math.min(cap, t.length - 1); k >= minPos; k--) if (/\s/u.test(t[k])) { at = k; break; }
  const hard = at < 0;
  if (hard) at = cap;
  return { head: t.slice(0, at).trim(), tail: t.slice(at).trim(), hard };
}

/**
 * Groups confirmed sentences into chunks, first chunk short. `emitted` = chunks already handed out (it decides the size limit).
 * `end` = offset right after the last text consumed (the leftover stays with the caller). Not final: a group still below its
 * minimum with nothing after it is held back — more text is expected.
 */
function plan(items: Item[], emitted: number, final: boolean): { chunks: string[]; end: number } {
  const out: string[] = [];
  const q = items.slice();
  let end = 0, n = emitted, i = 0;
  while (i < q.length) {
    const first = n === 0;
    const cap = Math.min(MAX_SPEAK_CHARS, first ? FIRST_CHUNK_MAX : n === 1 ? SECOND_CHUNK_MAX : LATER_CHUNK_MAX);
    const min = first ? FIRST_CHUNK_MIN : n === 1 ? SECOND_MIN_EMIT : MIN_EMIT;
    const it = q[i];
    if (it.t.length > cap) {
      const cut = cutAt(it.t, cap, Math.min(min, cap));
      out.push(cut.head); n++;
      end = it.s + cut.head.length;
      q[i] = { t: cut.tail, s: it.s + it.t.length - cut.tail.length };
      continue;
    }
    let cur = it.t, j = i + 1;
    while (j < q.length && cur.length + 1 + q[j].t.length <= cap) { cur += " " + q[j].t; j++; }
    const complete = j < q.length; // the next sentence does not fit: this group is full
    if (!complete && !final && cur.length < min) break;
    out.push(cur); n++;
    end = q[j - 1].s + q[j - 1].t.length;
    i = j;
  }
  return { chunks: out, end };
}

/** Sentences of `rest` with their offsets; the unfinished tail (no whitespace after its end yet) is returned apart unless `final`. */
function itemsOf(rest: string, final: boolean): { items: Item[]; tail: Item | null } {
  const items: Item[] = [];
  const add = (raw: string, at: number) => {
    const t = raw.trim();
    if (t) items.push({ t, s: at + (raw.length - raw.trimStart().length) });
  };
  const re = new RegExp(BOUNDARY.source, "gu");
  let start = 0, m: RegExpExecArray | null;
  while ((m = re.exec(rest))) { add(rest.slice(start, m.index), start); start = m.index + m[0].length; }
  const raw = rest.slice(start), t = raw.trim();
  if (final) { add(raw, start); return { items, tail: null }; }
  return { items, tail: t ? { t, s: start + (raw.length - raw.trimStart().length) } : null };
}

/** `text` (already speakable) as chunks, the first one short. Same text and order as splitForSpeech; only the cut points differ. */
export function splitForLatency(text: string): string[] {
  const clean = text.replace(/\r\n?/g, "\n").trim();
  if (!clean) return [];
  return plan(itemsOf(clean, true).items, 0, true).chunks;
}

/**
 * Chunks a reply while it is still being written. Feed it the cumulative raw text (`feed`) and, once the reply is final, the final
 * text (`finish`). The text is made speakable HERE (markdown, links, MEDIA markers) so the caller never cleans twice.
 */
export function createStreamChunker() {
  let prefix = "", emitted = 0, diverged = false;
  const step = (cleaned: string, final: boolean): string[] => {
    if (diverged) return [];
    if (!cleaned.startsWith(prefix)) { diverged = true; return []; } // what was confirmed earlier is no longer what the text says
    const rest = cleaned.slice(prefix.length);
    const { items, tail } = itemsOf(rest, final);
    const p = plan(items, emitted, final);
    const out = p.chunks;
    let end = out.length ? p.end : 0;
    // a first sentence that keeps going: speak up to its last clause/word so the voice starts without waiting for its full stop
    if (!out.length && emitted === 0 && !final && !items.length && tail && tail.t.length >= SOFT_FIRST_AT) {
      const cut = cutAt(tail.t, FIRST_CHUNK_MAX, FIRST_CHUNK_MIN);
      if (!cut.hard && cut.head) { out.push(cut.head); end = tail.s + cut.head.length; }
    }
    if (out.length) { emitted += out.length; prefix = cleaned.slice(0, prefix.length + end); }
    return out;
  };
  return {
    /** New chunks that became speakable from this cumulative partial text (possibly none). */
    feed(partial: string): string[] { return step(speakableText(partial, { streaming: true }), false); },
    /** The rest of the final text. `diverged`: the final text does not extend what was already handed out. */
    finish(final: string): { chunks: string[]; diverged: boolean } {
      const chunks = step(speakableText(final), true);
      return { chunks: diverged ? [] : chunks, diverged };
    },
    /** how many chunks were handed out so far */
    count: () => emitted,
    diverged: () => diverged,
  };
}
export type StreamChunker = ReturnType<typeof createStreamChunker>;
