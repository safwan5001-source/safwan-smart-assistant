import { describe, expect, it } from "vitest";
import {
  createStreamChunker, cutAt, FIRST_CHUNK_MAX, LATER_CHUNK_MAX, MAX_SPEAK_CHARS, SECOND_CHUNK_MAX, SECOND_MIN_EMIT, SOFT_FIRST_AT, splitForLatency, splitForSpeech,
} from "@/lib/speech-stream";

const words = (n: number, w = "كلمة") => Array.from({ length: n }, () => w).join(" ");
/** a sentence of about `len` characters ending with a full stop */
const sentence = (len: number, w = "كلمة") => { let s = ""; while (s.length + w.length + 1 < len) s += (s ? " " : "") + w; return s + "."; };

describe("splitForLatency: the first chunk is short, the text is the same", () => {
  it("one short first sentence, then grouped sentences", () => {
    const text = "تمام، فهمت طلبك. " + sentence(80) + " " + sentence(90) + " " + sentence(100);
    const c = splitForLatency(text);
    expect(c[0].length).toBeLessThanOrEqual(FIRST_CHUNK_MAX);
    expect(c[0]).toContain("تمام");
    expect(c.join(" ").replace(/\s+/g, " ")).toBe(text.replace(/\s+/g, " ")); // nothing lost, order kept
    expect(c.slice(1).every((x) => x.length <= LATER_CHUNK_MAX)).toBe(true);
  });

  it("a short first sentence is merged with the next one (not a 5-character clip)", () => {
    const c = splitForLatency("نعم. " + sentence(60) + " " + sentence(60));
    expect(c[0].length).toBeGreaterThanOrEqual(40);
    expect(c[0].startsWith("نعم.")).toBe(true);
  });

  it("a very long first sentence is cut at a clause, then a word — never mid-word, never above the first limit", () => {
    const long = `${words(10)}، ${words(10)}، ${words(10)}، ${words(12)}، ${words(20)}.`;
    const c = splitForLatency(long);
    expect(c[0].length).toBeLessThanOrEqual(FIRST_CHUNK_MAX);
    expect(c[0]).toMatch(/[،]$/); // cut on the clause
    expect(c.join(" ")).toBe(long);
    const noClause = splitForLatency(words(60) + ".");
    expect(noClause[0].length).toBeLessThanOrEqual(FIRST_CHUNK_MAX);
    expect(noClause[0].endsWith("كلمة")).toBe(true); // a whole word
  });

  it("the second chunk is capped lower than the later ones; every chunk stays under the 1500-character engine limit", () => {
    const text = Array.from({ length: 40 }, (_, i) => sentence(90 + (i % 5) * 10)).join(" ");
    const c = splitForLatency(text);
    expect(c[1].length).toBeLessThanOrEqual(SECOND_CHUNK_MAX);
    expect(c.every((x) => x.length <= LATER_CHUNK_MAX && x.length <= MAX_SPEAK_CHARS)).toBe(true);
    const huge = splitForLatency("ك".repeat(4000)); // one unbroken token: still bounded
    expect(huge.every((x) => x.length <= MAX_SPEAK_CHARS)).toBe(true);
    expect(huge.join("").length).toBe(4000);
  });

  it("later chunks are longer (fewer /speak requests): first ≤ 120, second ≤ 400, then up to the 1500 hard cap", () => {
    expect(SECOND_CHUNK_MAX).toBe(400);
    expect(LATER_CHUNK_MAX).toBe(MAX_SPEAK_CHARS);
    const text = Array.from({ length: 40 }, () => sentence(95)).join(" "); // ≈ 3900 characters
    const c = splitForLatency(text);
    expect(c[0].length).toBeLessThanOrEqual(FIRST_CHUNK_MAX);
    expect(c[1].length).toBeGreaterThan(260); // the old second-chunk cap
    expect(c[1].length).toBeLessThanOrEqual(SECOND_CHUNK_MAX);
    expect(c[2].length).toBeGreaterThan(600); // the old later cap
    expect(c.every((x) => x.length <= MAX_SPEAK_CHARS)).toBe(true);
    expect(c.length).toBeLessThanOrEqual(6); // was 9+ with the old caps
    expect(c.join(" ")).toBe(text);
  });

  it("a reply of unpunctuated lines (a bullet list) is split at the line breaks, not left to wait for a clause", () => {
    const lines = ["الشحنة الأولى وصلت إلى جدة", "الشحنة الثانية في الطريق إلى الرياض", "الشحنة الثالثة تنتظر التحميل في المستودع"];
    const c = splitForLatency(lines.join("\n"));
    expect(c[0].length).toBeLessThanOrEqual(FIRST_CHUNK_MAX);
    expect(c[0]).toContain(lines[0]);
    expect(c.join(" ")).toBe(lines.join(" "));
    // numbers are never split: a decimal point or a thousands separator is not a boundary
    const n = splitForLatency("السعر 12.5 ريال للتر و1,243 ريالًا للبرميل\nوالمجموع 3.14 مليون");
    expect(n.join(" ")).toBe("السعر 12.5 ريال للتر و1,243 ريالًا للبرميل والمجموع 3.14 مليون");
    expect(n.some((x) => /\d$/.test(x.split(" ")[0]) && /^[.,]/.test(x))).toBe(false);
  });

  it("empty text → nothing; the classic splitter is untouched (≤ 1500 per chunk, one chunk for a short reply)", () => {
    expect(splitForLatency("  \n ")).toEqual([]);
    expect(splitForSpeech("مرحبا. كيف حالك؟")).toEqual(["مرحبا. كيف حالك؟"]);
  });

  it("cutAt reports a hard cut only when it had no clause or word to cut at", () => {
    expect(cutAt("ككككككككككككككك", 8, 2).hard).toBe(true);
    expect(cutAt("كلمة كلمة كلمة كلمة", 12, 2)).toMatchObject({ hard: false, head: "كلمة كلمة", tail: "كلمة كلمة" });
  });
});

describe("stream chunker: speaks a sentence only once it is confirmed", () => {
  const A = "أهلًا، فهمت أنك تريد معرفة وضع الشحنة المتجهة إلى جدة.";
  const B = "الشاحنة غادرت المستودع صباح اليوم وتتوقع الوصول مساءً بإذن الله.";
  const C = "سأخبرك فور وصولها.";

  it("nothing is handed out for a sentence still being written; the first one goes out when the next one starts", () => {
    const k = createStreamChunker();
    expect(k.feed("أهلًا")).toEqual([]);
    expect(k.feed(A)).toEqual([]); // the full stop is the end of the text so far: not confirmed
    const out = k.feed(A + " الشاحنة");
    expect(out).toEqual([A]); // confirmed by the whitespace + the next word
    expect(k.count()).toBe(1);
  });

  it("cumulative feeds hand out each chunk once, in order; finish flushes the rest", () => {
    const k = createStreamChunker();
    const got: string[] = [];
    got.push(...k.feed(A + " " + B.slice(0, 20)));
    got.push(...k.feed(A + " " + B + " " + C.slice(0, 5)));
    const fin = k.finish(A + " " + B + " " + C);
    got.push(...fin.chunks);
    expect(fin.diverged).toBe(false);
    expect(got.join(" ")).toBe(`${A} ${B} ${C}`);
    expect(got[0]).toBe(A);
  });

  it("unpunctuated lines: the first chunk goes out as soon as two lines are confirmed — it does not wait for 150 characters", () => {
    const k = createStreamChunker();
    const l1 = "- الشحنة الأولى وصلت إلى جدة صباح اليوم", l2 = "- الشحنة الثانية في الطريق إلى الرياض", l3 = "- الشحنة الثالثة تنتظر";
    expect(k.feed(l1)).toEqual([]); // one unfinished line: nothing yet
    expect(k.feed(l1 + "\n" + l2.slice(0, 8))).toEqual([]); // (the line after the break is not confirmed, and the first alone is below the minimum)
    const out = k.feed(l1 + "\n" + l2 + "\n" + l3.slice(0, 6));
    expect(out).toHaveLength(1);
    expect(out[0]).toBe("الشحنة الأولى وصلت إلى جدة صباح اليوم الشحنة الثانية في الطريق إلى الرياض");
    expect(out[0].length).toBeLessThanOrEqual(FIRST_CHUNK_MAX);
    const fin = k.finish(l1 + "\n" + l2 + "\n" + l3 + "\n- والرابعة غدًا");
    expect(fin.diverged).toBe(false);
    expect([out[0], ...fin.chunks].join(" ")).toBe("الشحنة الأولى وصلت إلى جدة صباح اليوم الشحنة الثانية في الطريق إلى الرياض الشحنة الثالثة تنتظر والرابعة غدًا");
  });

  it("while streaming, the second and later groups wait for a worthwhile size (fewer, longer chunks); the final text flushes the rest", () => {
    const k = createStreamChunker();
    const first = sentence(70), s2 = sentence(50), s3 = sentence(50), s4 = sentence(60);
    expect(k.feed(first + " " + s2.slice(0, 5))).toEqual([first]);
    // 50 + 50 characters is below the second chunk's minimum: held, not requested one sentence at a time
    expect(SECOND_MIN_EMIT).toBeGreaterThan(110);
    expect(k.feed(first + " " + s2 + " " + s3 + " " + s4.slice(0, 5))).toEqual([]);
    const fin = k.finish(first + " " + s2 + " " + s3 + " " + s4);
    expect(fin.chunks).toEqual([[s2, s3, s4].join(" ")]);
  });

  it("a first sentence that keeps going is cut at a clause so the voice can start", () => {
    const k = createStreamChunker();
    const run = `${words(8)}، ${words(9)}، ${words(10)}، ${words(10)}`; // no full stop yet, > SOFT_FIRST_AT
    expect(run.length).toBeGreaterThanOrEqual(SOFT_FIRST_AT);
    const out = k.feed(run);
    expect(out).toHaveLength(1);
    expect(out[0].length).toBeLessThanOrEqual(FIRST_CHUNK_MAX);
    expect(out[0]).toMatch(/،$/);
    const fin = k.finish(run + " " + words(3) + ".");
    expect(fin.diverged).toBe(false);
    expect([out[0], ...fin.chunks].join(" ")).toBe(run + " " + words(3) + ".");
  });

  it("markdown, links and MEDIA markers are cleaned before anything is spoken", () => {
    const k = createStreamChunker();
    const raw = "**تم** حفظ الملف في [المكتبة](https://x.test/a).\nMEDIA: /tmp/out/chart.png\nراجع `/home/user/report.pdf` الآن.";
    const fin = k.finish(raw);
    expect(fin.chunks.join(" ")).toBe("تم حفظ الملف في المكتبة. راجع الآن.");
    expect(fin.chunks.join(" ")).not.toMatch(/MEDIA|https|\/tmp|\*/);
  });

  it("a partial marker or an open code fence at the end is never spoken", () => {
    const k = createStreamChunker();
    expect(k.feed("تم الحفظ بنجاح. MED")).toEqual([]); // "MED" is a marker still arriving; the sentence has nothing after it yet
    expect(k.feed(A + "\n```js\nconst secret = 1;")).toEqual([]); // the code block is dropped; nothing speakable follows the sentence yet
    expect(k.feed(A + "\n```js\nconst secret = 1;\n```\nانتهى")).toEqual([A]);
    const fin = k.finish(A + "\n```js\nconst secret = 1;\n```\nانتهى الأمر.");
    expect(fin.chunks.join(" ")).toBe("انتهى الأمر.");
  });

  it("a list marker split from its text is not spoken as a number", () => {
    const k = createStreamChunker();
    expect(k.feed("هذه الخطوات:\n1.")).toEqual([]);
    const fin = k.finish("هذه الخطوات:\n1. افتح الإعدادات.\n2. اضغط حفظ.");
    expect(fin.chunks.join(" ").replace(/\s+/g, " ")).toBe("هذه الخطوات: افتح الإعدادات. اضغط حفظ.");
  });

  it("divergence: a final text that no longer starts with what was handed out is reported, nothing more is handed out", () => {
    const k = createStreamChunker();
    expect(k.feed(A + " " + B.slice(0, 10))).toEqual([A]);
    const fin = k.finish("نص مختلف تمامًا بعد إعادة الصياغة. " + B);
    expect(fin).toEqual({ chunks: [], diverged: true });
    expect(k.diverged()).toBe(true);
    expect(k.feed(A + " " + B + " " + C + " x")).toEqual([]);
  });

  it("a partial that shrinks or reflows after the confirmed part (a markdown tail) does not break the prefix", () => {
    const k = createStreamChunker();
    expect(k.feed(A + " **الشاحنة")).toEqual([A]);
    expect(k.feed(A + " **الشاحنة** غادرت")).toEqual([]); // (the tail is held; no chunk repeated)
    const fin = k.finish(A + " **الشاحنة** غادرت المستودع.");
    expect(fin.diverged).toBe(false);
    expect(fin.chunks).toEqual(["الشاحنة غادرت المستودع."]);
  });

  it("every chunk, whatever the reply, stays within the hard limit and the pieces rebuild the speakable text", () => {
    const k = createStreamChunker();
    const text = Array.from({ length: 30 }, (_, i) => sentence(100 + (i % 7) * 20)).join(" ");
    const got: string[] = [];
    for (let n = 0; n <= text.length; n += 37) got.push(...k.feed(text.slice(0, n)));
    const fin = k.finish(text);
    got.push(...fin.chunks);
    expect(fin.diverged).toBe(false);
    expect(got.every((c) => c.length <= LATER_CHUNK_MAX && c.length <= MAX_SPEAK_CHARS)).toBe(true);
    expect(got[0].length).toBeLessThanOrEqual(FIRST_CHUNK_MAX);
    expect(got.join(" ")).toBe(text);
  });
});
