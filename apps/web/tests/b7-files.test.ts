/**
 * BASHT B7 (W): the pure logic of documents to BASHT — the device pre-check (kinds by name and bytes, sizes, counts, the 18 MiB total),
 * Extract and its Arabic warnings, the wire parsers, the XHR upload queue (progress, cancel, retry with the SAME key, pause on
 * background/offline, «أكمل الرفع», stall, hand-off, re-stage), the library's view rules, the text preview, the capability parsing,
 * and the composer's main button — with every "absent = as before" case pinned.
 */
import { describe, expect, it } from "vitest";
import {
  coverageText, decodeFileName, encodeFileName, extractNotes, FILE_DEFAULTS, kindByName, parseExtract, parseExtractWire, parseFileHit, parseLibraryPage,
  parseUploadAnswer, precheckText, SEND_FILE_REASONS, sendFileRefusal, RETRYABLE, sniff, UPLOAD_CODES, uploadErrorText, warningText, EXTRACT_CODES, previewOf, cleanName,
} from "@/lib/basht-files";
import { createUploadQueue, PROGRESS_MS, STALL_MS, type UploadDeps, type XhrLike } from "@/lib/file-upload";
import { kindParam, kindsParam, nameMatches, usageLevel, viewLibrary } from "@/lib/files-library";
import { decodeTextBytes, parseCsv, readCapped } from "@/lib/text-preview";
import { b7Caps, engineStatusWire, parseEngineStatus } from "@/lib/engine-status";
import { composerPrimary, PRIMARY_LABEL, UPLOADING_LABEL } from "@/lib/composer-state";
import { typesOf } from "@/lib/global-search";
import { searchAll } from "@/lib/global-search-client";

const enc = (s: string) => new TextEncoder().encode(s);
const FID = "11111111-2222-4333-8444-555555555555";

describe("device pre-check", () => {
  it("kind by name: the closed list; macro / legacy Office / html / svg / archives refused with their own reason; images handed to the photo path", () => {
    expect(kindByName("تقرير.PDF")).toEqual({ kind: "pdf" });
    expect(kindByName("notes.markdown")).toEqual({ kind: "md" });
    expect(kindByName("جدول.xlsx")).toEqual({ kind: "xlsx" });
    expect(kindByName("old.xls")).toEqual({ kind: "xls" });
    expect(kindByName("m.xlsm")).toEqual({ refuse: "macro_rejected" });
    expect(kindByName("m.docm")).toEqual({ refuse: "macro_rejected" });
    expect(kindByName("legacy.doc")).toEqual({ refuse: "legacy_office" });
    expect(kindByName("deck.ppt")).toEqual({ refuse: "legacy_office" });
    for (const n of ["page.html", "a.zip", "run.exe", "x.svg", "y.7z", "noext"]) expect(kindByName(n), n).toEqual({ refuse: "unsupported_type" });
    expect(kindByName("x.svg", "image/svg+xml")).toEqual({ refuse: "unsupported_type" });
    expect(kindByName("IMG_1.HEIC")).toEqual({ image: true });
    expect(kindByName("photo", "image/jpeg")).toEqual({ image: true });
    expect(kindByName("shared", "text/plain")).toEqual({ kind: "txt" }); // iOS shares some text without an extension
  });
  it("sniff: the first bytes must agree with the kind; text is UTF-8 without NUL (a character cut at the edge is fine)", () => {
    expect(sniff("pdf", enc("%PDF-1.7 ..."), false)).toBeNull();
    expect(sniff("pdf", enc("\n\n  %PDF-1.4"), true)).toBeNull();
    expect(sniff("pdf", enc("hello"), true)).toBe("corrupt");
    expect(sniff("docx", new Uint8Array([0x50, 0x4b, 3, 4, 0]), false)).toBeNull();
    expect(sniff("docx", new Uint8Array([0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1]), false)).toBe("encrypted");
    expect(sniff("xls", new Uint8Array([0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1]), false)).toBeNull();
    expect(sniff("xls", new Uint8Array([0x50, 0x4b, 3, 4]), false)).toBe("unsupported_type");
    expect(sniff("txt", enc("مرحبا بالعالم"), true)).toBeNull();
    expect(sniff("csv", new Uint8Array([0x61, 0, 0x62]), true)).toBe("not_utf8_text");
    // Codex P2: a text file NAMED as text may be UTF-16 (BOM) or Windows-1256: it goes on, the engine transcodes it (as the API's sniff does)
    expect(sniff("json", new Uint8Array([0xff, 0xfe, 0x41, 0x00]), true)).toBeNull();
    expect(sniff("txt", new Uint8Array([0xfe, 0xff, 0x00, 0x41]), true)).toBeNull();
    expect(sniff("csv", new Uint8Array([0xc7, 0xe1, 0xc7, 0xdf, 0x2c, 0x31]), true)).toBeNull(); // Windows-1256 «الا»
    expect(sniff("md", enc("نص").slice(0, 3), true)).toBeNull();
    expect(sniff("txt", new Uint8Array(), true)).toBe("empty");
  });
  it("every refusal says why in Arabic, with the limits in figures", () => {
    expect(precheckText("too_large")).toContain("15");
    expect(precheckText("too_many")).toContain("3");
    expect(precheckText("total_too_large")).toContain("18");
    for (const c of ["unsupported_type", "macro_rejected", "legacy_office", "encrypted", "corrupt", "empty", "not_utf8_text"] as const) expect(precheckText(c)).toMatch(/[؀-ۿ]/);
  });
});

describe("Extract and its warnings (CONTRACT §2.3, §6)", () => {
  it("parses bounded fields, drops unknown codes, accepts snake_case from the API", () => {
    expect(parseExtract(null)).toBeNull();
    expect(parseExtract({ kind: "pdf", truncated: true, warnings: ["text_truncated", "rm -rf", "text_truncated"], chars: 120000, charsRead: 60000, pages: -1 }))
      .toEqual({ kind: "pdf", truncated: true, warnings: ["text_truncated"], chars: 120000, charsRead: 60000 });
    expect(parseExtractWire({ kind: "pdf", truncated: false, warnings: [], pages_read: 3, text_layer: "none" })).toEqual({ kind: "pdf", truncated: false, warnings: [], pagesRead: 3, textLayer: "none" });
    expect(parseExtractWire(undefined)).toBeNull();
  });
  it("warnings in Arabic with figures; cuts and scans first, safety notes after; a cut with no code still says so", () => {
    expect(warningText("text_truncated", { charsRead: 60000, chars: 150128 })).toBe("قُصَّ النص عند 60,000 حرف من 150,128: لن يقرأ باشت ما بعده.");
    expect(warningText("pages_truncated", { pages: 30, pagesRead: 20 })).toBe("قرأ باشت 20 من 30 صفحة فقط.");
    expect(warningText("ocr_used")).toBe("ممسوح ضوئيًا: قراءة جزئية بـOCR، تحقق من المبالغ.");
    for (const c of EXTRACT_CODES) expect(warningText(c)).toMatch(/[؀-ۿ]/);
    const notes = extractNotes({ kind: "xlsx", truncated: true, warnings: ["external_links_ignored", "rows_truncated"], rows: 5000 });
    expect(notes.map((n) => n.code)).toEqual(["rows_truncated", "external_links_ignored"]);
    expect(notes[0].tone).toBe("warn");
    expect(extractNotes({ kind: "txt", truncated: true, warnings: [] }).map((n) => n.code)).toEqual(["text_truncated"]);
    expect(extractNotes(null)).toEqual([]);
    expect(coverageText({ kind: "pdf", truncated: true, warnings: [], pages: 30, pagesRead: 20 })).toBe("20/30 صفحة");
    expect(coverageText({ kind: "xlsx", truncated: false, warnings: [], sheets: 2, rows: 1200 })).toBe("2 ورقة · 1,200 صف");
  });
  it("server error codes: each has its own Arabic text; send refusals about files say what to do", () => {
    for (const c of UPLOAD_CODES) expect(uploadErrorText(c)).toMatch(/[؀-ۿ]/);
    expect(uploadErrorText("busy", 12)).toContain("12");
    expect(SEND_FILE_REASONS.expired.restage).toBe(true);
    expect(SEND_FILE_REASONS.too_many_files.restage).toBe(false);
    expect(sendFileRefusal("file_unavailable", "deleted")?.text).toContain("حُذف");
    expect(sendFileRefusal("file_unavailable", "weird")?.restage).toBe(true);
    expect(sendFileRefusal("file_not_found")?.restage).toBe(true);
    expect(sendFileRefusal("bad_request", "duplicate_file")?.restage).toBe(false);
    expect(sendFileRefusal("busy")).toBeUndefined();
    expect(uploadErrorText("unsupported_type", null, "archive")).toContain("مضغوط");
    expect(uploadErrorText("unsupported_type", null, "image")).toContain("الصور");
    expect(uploadErrorText("conflict", null, "deleted")).toContain("حذفت");
  });
});

describe("B7 fix round: transcoded, definite refusals, kinds groups, staged rows", () => {
  it("transcoded is a neutral note; definite upload refusals are never offered as a retry", () => {
    expect(warningText("transcoded")).toBe("حُوّل ترميز الملف إلى UTF-8.");
    expect(extractNotes({ kind: "txt", truncated: false, warnings: ["transcoded"] })[0].tone).toBe("info");
    for (const c of ["length_required", "conflict", "digest_mismatch", "length_mismatch", "incomplete"] as const) expect(RETRYABLE.has(c), c).toBe(false);
    expect(uploadErrorText("bad_request", null, "digest_mismatch")).toContain("أزله واختره من جديد");
    expect(uploadErrorText("conflict", null, "idem_reused")).toContain("أزله واختره من جديد");
    expect(sendFileRefusal("files_not_delivered")).toEqual({ text: "لم تصل المرفقات، أعد المحاولة.", restage: false });
    expect(sendFileRefusal("message_too_long_with_files")?.text).toContain("7,000");
  });
  it("«نصوص» / «جداول» ask the API for `kinds`; single-kind groups for `kind`", () => {
    expect([kindsParam("text"), kindsParam("sheet"), kindsParam("pdf"), kindsParam("all")]).toEqual([["txt", "md", "json"], ["csv", "xlsx", "xls"], undefined, undefined]);
  });
  it("a staged row (uploaded, never sent) carries its expiry (24 h after upload unless the API says)", () => {
    const p = parseLibraryPage({ items: [{ id: FID, name: "a.pdf", kind: "pdf", size: 1, createdAt: 1000, state: "staged" }, { id: FID.replace(/5$/, "6"), name: "b.pdf", kind: "pdf", size: 1, createdAt: 1000, state: "sent" }] });
    expect(p.items[0]).toMatchObject({ staged: true, expiresAt: 1000 + 24 * 3600 * 1000 });
    expect("staged" in p.items[1]).toBe(false);
    expect(parseLibraryPage(JSON.parse(JSON.stringify(p))).items[0]).toMatchObject({ staged: true, expiresAt: 1000 + 24 * 3600 * 1000 }); // through the BFF
  });
});

describe("wire parsers and names", () => {
  it("upload answer, library page, file hit: only contract fields; bad rows dropped", () => {
    expect(parseUploadAnswer({ file: { id: FID, name: "a.pdf", kind: "pdf", mime: "application/pdf", size: 5, expiresAt: 9 }, extract: null }))
      .toEqual({ file: { id: FID, name: "a.pdf", kind: "pdf", mime: "application/pdf", size: 5, expiresAt: 9 }, extract: null });
    expect(parseUploadAnswer({ file: { id: "x", name: "a", kind: "pdf", size: 1 } })).toBeNull();
    expect(parseUploadAnswer({ file: { id: FID, name: "a", kind: "exe", size: 1 } })).toBeNull();
    const p = parseLibraryPage({ items: [{ id: FID, name: "a", kind: "csv", size: 1, createdAt: 5, direction: "out", thread: "legacy" }, { id: FID }], next: "bad cursor!" });
    expect(p).toEqual({ items: [{ id: FID, name: "a", kind: "csv", mime: "text/csv", size: 1, direction: "out", thread: "legacy", createdAt: 5, available: true }], next: null });
    expect(parseLibraryPage({ items: [], next: null, quota: { used_bytes: 5, daily_bytes: 200 } }).quota).toEqual({ usedBytes: 5, dailyBytes: 200 });
    expect(parseFileHit({ fileId: FID, name: "x.pdf", kind: "pdf", tid: "nope", at: 3 })).toEqual({ type: "file", fileId: FID, name: "x.pdf", kind: "pdf", tid: null, at: 3 });
    expect(parseFileHit({ type: "message", file_id: FID, name: "x", kind: "pdf" })).toBeNull();
  });
  it("X-File-Name: percent-encoded UTF-8, ≤ 255 bytes cut on a character, controls and paths out, round-trips Arabic", () => {
    const name = "تقرير المبيعات — الربع الأول ٢٠٢٦.pdf";
    expect(decodeFileName(encodeFileName(name))).toBe(name);
    const long = "ع".repeat(300) + ".pdf";
    const e = encodeFileName(long);
    expect(new TextEncoder().encode(decodeURIComponent(e)).length).toBeLessThanOrEqual(255);
    expect(decodeURIComponent(e).endsWith(".pdf")).toBe(true); // shortened, the extension kept (as the API does)
    expect(decodeFileName(e)).not.toBeNull();
    expect(decodeFileName("a".repeat(3073))).toBeNull();
    expect(decodeFileName(encodeFileName("a‮b\u0000.txt"))).toBe("ab.txt");
    expect(decodeFileName("..%2F..%2Fetc%2Fpasswd")).toBe("passwd");
    expect(decodeFileName("%E0%A4%A")).toBeNull();
    expect(decodeFileName("a b")).toBeNull();
    expect(decodeFileName(null)).toBeNull();
    expect(cleanName("‏‎ ")).toBeNull();
    expect(previewOf("csv")).toBe("text"); expect(previewOf("pdf")).toBe("pdf"); expect(previewOf("docx")).toBeNull();
  });
});

// ── the upload queue, with a fake XMLHttpRequest ─────────────────────────────────────────────────────────────────────────────
class FakeXhr implements XhrLike {
  static all: FakeXhr[] = [];
  status = 0; responseText = ""; timeout = 0; headers: Record<string, string> = {}; sent: Blob | null = null; aborted = false; url = "";
  upload = { onprogress: null as XhrLike["upload"]["onprogress"], onload: null as (() => void) | null };
  onload: (() => void) | null = null; onerror: (() => void) | null = null; ontimeout: (() => void) | null = null; onabort: (() => void) | null = null;
  private rh: Record<string, string> = {};
  constructor() { FakeXhr.all.push(this); }
  open(_m: string, url: string) { this.url = url; }
  setRequestHeader(k: string, v: string) { this.headers[k] = v; }
  send(b: Blob) { this.sent = b; }
  abort() { this.aborted = true; this.onabort?.(); }
  getResponseHeader(n: string) { return this.rh[n.toLowerCase()] ?? null; }
  progress(loaded: number, total: number) { this.upload.onprogress?.({ loaded, total }); }
  answer(status: number, body: unknown, headers: Record<string, string> = {}) { this.status = status; this.responseText = JSON.stringify(body); this.rh = headers; this.onload?.(); }
}
function harness(over: Partial<UploadDeps> = {}) {
  FakeXhr.all = [];
  let n = 0, hidden = false, online = true, t = 1000;
  const timers: { f: () => void; at: number; id: number }[] = [];
  const discarded: string[] = [];
  const cancelled: string[] = [];
  const deps: UploadDeps = {
    xhr: () => new FakeXhr(), digest: async () => "a".repeat(64), head: async (b, k) => new Uint8Array(await b.slice(0, k).arrayBuffer()),
    online: () => online, hidden: () => hidden, uuid: () => `00000000-0000-4000-8000-${String(++n).padStart(12, "0")}`,
    discard: (id) => discarded.push(id), cancel: (k) => cancelled.push(k), now: () => t,
    setTimer: (f, ms) => { const id = timers.length + 1; timers.push({ f, at: t + ms, id }); return id; },
    clearTimer: (id) => { const i = timers.findIndex((x) => x.id === id); if (i >= 0) timers.splice(i, 1); }, ...over,
  };
  const q = createUploadQueue(deps);
  const flush = () => new Promise((r) => setTimeout(r, 0));
  const advance = (ms: number) => { t += ms; for (const x of [...timers].sort((a, b) => a.at - b.at)) if (x.at <= t) { timers.splice(timers.indexOf(x), 1); x.f(); } };
  return { q, deps, flush, advance, discarded, cancelled, setHidden: (v: boolean) => { hidden = v; }, setOnline: (v: boolean) => { online = v; } };
}
const pdf = (name = "عقد.pdf", size = 5000) => new File([enc("%PDF-1.7\n"), new Uint8Array(size - 9)], name, { type: "application/pdf" });
const staged = (id = FID, over: Record<string, unknown> = {}) => ({ file: { id, name: "عقد.pdf", kind: "pdf", mime: "application/pdf", size: 5000, expiresAt: 1 }, extract: { kind: "pdf", truncated: true, warnings: ["pages_truncated"], pages: 30, pagesRead: 20 }, ...over });

describe("the upload queue (XMLHttpRequest, one at a time, stable Idempotency-Key)", () => {
  it("happy path: headers, real progress (coalesced), processing after the last byte, ready with the extract; summary moves on phases only", async () => {
    const h = harness();
    const r = await h.q.add([pdf()], { office: true });
    expect(r).toEqual({ accepted: 1, refused: [], images: [] });
    await h.flush();
    const x = FakeXhr.all[0];
    expect(x.url).toBe("/api/basht/files");
    expect(x.headers).toEqual({ "Content-Type": "application/octet-stream", "Idempotency-Key": expect.stringMatching(/^0{8}-/), "X-File-Name": encodeFileName("عقد.pdf"), "X-Content-Sha256": "a".repeat(64) });
    expect(h.q.getSnapshot()[0].phase).toBe("uploading");
    const v0 = h.q.summary().version;
    x.progress(1000, 5000); x.progress(2500, 5000);
    expect(h.q.summary().version).toBe(v0); // progress never re-renders the screen
    h.advance(PROGRESS_MS);
    expect(h.q.getSnapshot()[0].loaded).toBe(2500);
    expect(h.q.summary()).toMatchObject({ count: 1, busy: true, blocked: false, ready: 0 });
    x.progress(5000, 5000);
    expect(h.q.getSnapshot()[0].phase).toBe("extracting");
    x.answer(201, staged());
    const it0 = h.q.getSnapshot()[0];
    expect(it0.phase).toBe("ready");
    expect(it0.extract?.warnings).toEqual(["pages_truncated"]);
    expect(h.q.summary()).toMatchObject({ busy: false, ready: 1 });
    expect(h.q.ready()).toEqual([{ id: FID, name: "عقد.pdf", kind: "pdf", size: 5000, extract: it0.extract }]);
    h.q.handOff([FID]);
    expect(h.q.getSnapshot()).toEqual([]);
    expect(h.discarded).toEqual([]); // handed to a message: nothing deleted
  });
  it("one at a time: the second waits until the first is answered", async () => {
    const h = harness();
    await h.q.add([pdf("a.pdf"), pdf("b.pdf")], { office: true });
    await h.flush();
    expect(FakeXhr.all).toHaveLength(1);
    expect(h.q.getSnapshot().map((i) => i.phase)).toEqual(["uploading", "queued"]);
    FakeXhr.all[0].answer(201, staged());
    await h.flush(); await h.flush();
    expect(FakeXhr.all).toHaveLength(2);
  });
  it("cancel aborts the request and removes the chip; removing a ready one discards its staged copy", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    const key = h.q.getSnapshot()[0].key;
    h.q.remove(key);
    expect(FakeXhr.all[0].aborted).toBe(true);
    expect(h.q.getSnapshot()).toEqual([]);
    await h.q.add([pdf()], { office: true }); await h.flush();
    FakeXhr.all[1].answer(201, staged());
    h.q.remove(h.q.getSnapshot()[0].key);
    expect(h.discarded).toEqual([FID]);
  });
  it("Codex P2: a document of a send in flight is locked: remove() does nothing (no server delete); unlock (send refused) allows it again; handOff drops it without deleting", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    FakeXhr.all[0].answer(201, staged());
    const key = h.q.getSnapshot()[0].key;
    h.q.lock([FID]);
    expect(h.q.getSnapshot()[0].locked).toBe(true);
    h.q.remove(key);
    expect(h.q.getSnapshot()).toHaveLength(1); expect(h.discarded).toEqual([]);
    h.q.unlock([FID]);
    expect(h.q.getSnapshot()[0].locked).toBeFalsy();
    h.q.lock([FID]); h.q.handOff([FID]);
    expect(h.q.getSnapshot()).toEqual([]); expect(h.discarded).toEqual([]);
  });
  it("Codex P2: the name filter also matches the stem the API expands to (الفاتورة -> فاتورة.pdf)", () => {
    expect(nameMatches("فاتورة.pdf", "الفاتورة")).toBe(true);
    expect(nameMatches("فاتورة.pdf", "بالفاتورة")).toBe(true);
    expect(nameMatches("عقد.pdf", "الفاتورة")).toBe(false);
  });
  it("Codex P2: two overlapping additions are serialized — together they cannot pass the 3-file limit", async () => {
    let release!: () => void; const gate = new Promise<void>((r) => { release = r; });
    let first = true;
    const h = harness({ head: async (b, k) => { if (first) { first = false; await gate; } return new Uint8Array(await b.slice(0, k).arrayBuffer()); } });
    const a = h.q.add([pdf("1.pdf"), pdf("2.pdf"), pdf("3.pdf")], { office: true });   // stuck reading the first header
    const b = h.q.add([pdf("4.pdf"), pdf("5.pdf")], { office: true });                  // dropped meanwhile
    await h.flush(); release();
    const [ra, rb] = await Promise.all([a, b]);
    expect(ra.accepted).toBe(3);
    expect(rb.accepted).toBe(0);
    expect(rb.refused).toHaveLength(2);
    expect(h.q.getSnapshot()).toHaveLength(3);
  });
  it("Chromium cancel: the server is told BY KEY (the abort may never reach it) in every phase that left the device; a queued chip sends nothing", async () => {
    const h = harness();
    await h.q.add([pdf("a.pdf"), pdf("b.pdf")], { office: true }); await h.flush();
    const [first, second] = h.q.getSnapshot();
    expect(first.phase).toBe("uploading"); expect(second.phase).toBe("queued");
    h.q.remove(second.key);                                   // never sent: nothing to tell the server
    expect(h.cancelled).toEqual([]);
    h.q.remove(first.key);                                    // uploading: aborted AND named
    expect(FakeXhr.all[0].aborted).toBe(true);
    expect(h.cancelled).toEqual([first.idem]);
    // after the last byte (extracting): the answer is still awaited and discarded by id, and the key is named too
    await h.q.add([pdf("c.pdf")], { office: true }); await h.flush();
    FakeXhr.all[1].progress(5000, 5000);
    const c = h.q.getSnapshot()[0];
    expect(c.phase).toBe("extracting");
    h.q.remove(c.key);
    expect(h.cancelled).toEqual([first.idem, c.idem]);
    expect(FakeXhr.all[1].aborted).toBe(false);
  });
  it("independent review: an entry whose request already left, failed and was RETRIED (waiting in the queue again) still cancels by key when removed", async () => {
    const h = harness();
    await h.q.add([pdf("a.pdf"), pdf("b.pdf")], { office: true }); await h.flush();
    const [first, second] = h.q.getSnapshot();
    FakeXhr.all[0].onerror?.();                              // a's request left, then the network failed (the server may have stored it)
    await h.flush();
    expect(h.q.getSnapshot().find((i) => i.key === first.key)!.phase).toBe("failed");
    expect(FakeXhr.all.length).toBeGreaterThanOrEqual(2);     // b is now the one on the wire
    h.q.retry(first.key);                                     // retried: back to «queued», same key, waiting behind b
    const again = h.q.getSnapshot().find((i) => i.key === first.key)!;
    expect(again.phase).toBe("queued"); expect(again.idem).toBe(first.idem);
    h.q.remove(first.key);
    expect(h.cancelled).toContain(first.idem);                // told by key although it is only «queued» now
    void second;
  });
  it("cancel after the last byte left (extracting): the request is NOT aborted; the server's copy is discarded once it answers", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    FakeXhr.all[0].progress(5000, 5000);
    expect(h.q.getSnapshot()[0].phase).toBe("extracting");
    h.q.remove(h.q.getSnapshot()[0].key);
    expect(FakeXhr.all[0].aborted).toBe(false);
    expect(h.q.getSnapshot()).toEqual([]);
    FakeXhr.all[0].answer(201, staged());
    expect(h.discarded).toEqual([FID]);
    expect(h.q.getSnapshot()).toEqual([]);
  });
  it("a retryable refusal (busy + Retry-After) offers «إعادة المحاولة» with the SAME key; a final one does not", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    const idem = FakeXhr.all[0].headers["Idempotency-Key"];
    FakeXhr.all[0].answer(503, { error: "busy", retryAfter: 9 });
    let it0 = h.q.getSnapshot()[0];
    expect(it0.phase).toBe("failed");
    expect(it0.error).toMatchObject({ code: "busy", retryable: true });
    expect(it0.error?.text).toContain("9");
    expect(h.q.summary().blocked).toBe(true);
    h.q.retry(it0.key); await h.flush();
    expect(FakeXhr.all[1].headers["Idempotency-Key"]).toBe(idem);
    FakeXhr.all[1].answer(422, { error: "macro_rejected" });
    it0 = h.q.getSnapshot()[0];
    expect(it0.error).toMatchObject({ code: "macro_rejected", retryable: false });
  });
  it("the connection drops while the page is hidden / offline → «أكمل الرفع» (paused), and resuming sends the same key", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    const idem = FakeXhr.all[0].headers["Idempotency-Key"];
    h.q.noteHidden(); // the phone went to the background
    FakeXhr.all[0].onerror?.();
    expect(h.q.getSnapshot()[0].phase).toBe("paused");
    h.q.resumeAll(); await h.flush();
    expect(FakeXhr.all[1].headers["Idempotency-Key"]).toBe(idem);
    h.setOnline(false);
    FakeXhr.all[1].onerror?.();
    expect(h.q.getSnapshot()[0].phase).toBe("paused");
    // offline at the start: paused at once, nothing sent
    const g = harness(); g.setOnline(false);
    await g.q.add([pdf()], { office: true }); await g.flush();
    expect(FakeXhr.all).toHaveLength(0);
    expect(g.q.getSnapshot()[0].phase).toBe("paused");
  });
  it("a visible upload with no progress for STALL_MS is given up as paused (a dead connection), never hangs forever", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    for (let i = 0; i < STALL_MS / 5000 + 1; i++) h.advance(5000);
    expect(FakeXhr.all[0].aborted).toBe(true);
    expect(h.q.getSnapshot()[0].phase).toBe("paused");
  });
  it("network failure while visible and online is a plain failure with retry; a timeout too", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    FakeXhr.all[0].onerror?.();
    expect(h.q.getSnapshot()[0].error).toMatchObject({ code: "network", retryable: true });
    h.q.retry(h.q.getSnapshot()[0].key); await h.flush();
    FakeXhr.all[1].ontimeout?.();
    expect(h.q.getSnapshot()[0].error).toMatchObject({ code: "timeout" });
  });
  it("pre-checks on the device: count 3, 15 MB each, 18 MiB together, kinds, Office without the extractor; images handed back", async () => {
    const h = harness();
    const big = new File([new Uint8Array(FILE_DEFAULTS.maxFileBytes + 1)], "big.pdf");
    const r1 = await h.q.add([big, new File(["x"], "m.xlsm"), new File(["PK\u0003\u0004"], "t.docx"), new File(["a"], "p.png", { type: "image/png" }), new File([""], "e.txt")], { office: false });
    expect(r1.accepted).toBe(0);
    expect(r1.images.map((f) => f.name)).toEqual(["p.png"]);
    expect(r1.refused.map((x) => x.name)).toEqual(["big.pdf", "m.xlsm", "t.docx", "e.txt"]);
    expect(r1.refused[2].text).toContain("Office");
    const six = new Uint8Array(6_500_000); six.set(enc("%PDF-1.7"));
    const r2 = await h.q.add([new File([six], "1.pdf"), new File([six], "2.pdf"), new File([six], "3.pdf")], { office: true });
    expect(r2.accepted).toBe(2); // 3 × 6.5 MB = 19.5 MB > 18 MiB
    expect(r2.refused[0].text).toContain("18");
    const r3 = await h.q.add([pdf("4.pdf"), pdf("5.pdf")], { office: true });
    expect(r3.accepted).toBe(1);
    expect(r3.refused[0].text).toContain("3 ملفات");
    const r4 = await h.q.add([new File(["not a pdf"], "fake.pdf")], { office: true, limits: { maxFiles: 9, maxFileBytes: 1e9, maxTotalBytes: 1e9 } });
    expect(r4.refused[0].text).toContain("تالف");
  });
  it("re-stage after a send refusal (expired / already sent): a NEW key, uploaded again", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    const first = FakeXhr.all[0].headers["Idempotency-Key"];
    FakeXhr.all[0].answer(201, staged());
    h.q.restage([FID]); await h.flush();
    expect(FakeXhr.all[1].headers["Idempotency-Key"]).not.toBe(first);
    expect(h.q.ready()).toEqual([]);
  });
  it("no WebCrypto: a clear error, nothing sent", async () => {
    const { CryptoUnavailable } = await import("@/lib/file-upload");
    const h = harness({ digest: async () => { throw new CryptoUnavailable(); } });
    await h.q.add([pdf()], { office: true }); await h.flush(); await h.flush();
    expect(FakeXhr.all).toHaveLength(0);
    expect(h.q.getSnapshot()[0].error).toMatchObject({ code: "crypto_unavailable", retryable: false });
  });
  it("going offline pauses the upload under way («أكمل الرفع»)", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    h.q.pauseAll();
    expect(FakeXhr.all[0].aborted).toBe(true);
    expect(h.q.getSnapshot()[0].phase).toBe("paused");
  });
  it("dispose stops everything (sign-out)", async () => {
    const h = harness();
    await h.q.add([pdf()], { office: true }); await h.flush();
    h.q.dispose();
    expect(FakeXhr.all[0].aborted).toBe(true);
    expect(h.q.getSnapshot()).toEqual([]);
  });
});

describe("the «مع باشت» library view, the text preview", () => {
  const f = (name: string, kind: "pdf" | "csv" | "txt" | "xlsx", at: number, size = 1) => ({ id: FID.slice(0, -1) + at, name, kind, mime: "x/y", size, direction: "in" as const, thread: null, createdAt: at, available: true });
  it("name matching folds Arabic like the API (alef forms, ta marbuta, tashkeel, Arabic-Indic digits)", () => {
    expect(nameMatches("أحمد — فاتورة ٢٠٢٦.pdf", "احمد فاتوره 2026")).toBe(true);
    expect(nameMatches("إقرار ضريبي.pdf", "اقرار")).toBe(true);
    expect(nameMatches("عَقْد.pdf", "عقد")).toBe(true);
    expect(nameMatches("عقد.pdf", "فاتورة")).toBe(false);
    expect(nameMatches("x", "  ")).toBe(true);
  });
  it("groups filter the rows and keep the SERVER's order (the whole library is sorted by the API); and which groups are asked of the server", () => {
    const items = [f("ب.csv", "csv", 3, 10), f("أ.pdf", "pdf", 1, 30), f("ج.txt", "txt", 2, 20), f("د.xlsx", "xlsx", 4, 5)];
    expect(viewLibrary(items, { group: "sheet", q: "" }).map((x) => x.name)).toEqual(["ب.csv", "د.xlsx"]);
    expect(viewLibrary(items, { group: "all", q: "" }).map((x) => x.name)).toEqual(["ب.csv", "أ.pdf", "ج.txt", "د.xlsx"]);
    expect([kindParam("pdf"), kindParam("text"), kindParam("sheet"), kindParam("doc"), kindParam("slides"), kindParam("all")]).toEqual(["pdf", undefined, undefined, "docx", "pptx", undefined]);
  });
  it("usage meter: warn from 70%, danger from 85% of the 2 GB soft limit", () => {
    expect(usageLevel(0)).toEqual({ pct: 0, tone: "ok" });
    expect(usageLevel(1)).toEqual({ pct: 1, tone: "ok" });
    expect(usageLevel(1_400_000_000).tone).toBe("warn");
    expect(usageLevel(1_700_000_000).tone).toBe("danger");
    expect(usageLevel(9e9).pct).toBe(100);
  });
  it("CSV: quotes, escaped quotes, line breaks in quotes, semicolons, a row cap", () => {
    expect(parseCsv('a,b\n"x, y","say ""hi"""\n"multi\nline",2\r\n', 10).rows).toEqual([["a", "b"], ["x, y", 'say "hi"'], ["multi\nline", "2"]]);
    expect(parseCsv("a;b;c\n1;2;3", 10).rows).toEqual([["a", "b", "c"], ["1", "2", "3"]]);
    const many = Array.from({ length: 50 }, (_, i) => `r${i},x`).join("\n");
    expect(parseCsv(many, 10)).toMatchObject({ more: true });
    expect(parseCsv(many, 10).rows).toHaveLength(10);
  });
  it("Codex P2: previews decode UTF-16 (BOM) and Windows-1256 text correctly, never as garbage", () => {
    const u16 = (str: string) => { const b = new Uint8Array(2 + str.length * 2); b[0] = 0xff; b[1] = 0xfe; for (let i = 0; i < str.length; i++) { b[2 + i * 2] = str.charCodeAt(i) & 255; b[3 + i * 2] = str.charCodeAt(i) >> 8; } return b; };
    expect(decodeTextBytes(u16("اسم,مبلغ\n1,2"), false)).toBe("اسم,مبلغ\n1,2");
    expect(decodeTextBytes(new Uint8Array([0xc7, 0xdf, 0xe1, 0xe3, 0x2c, 0x31]), false)).toBe("اكلم,1"); // Windows-1256
    expect(decodeTextBytes(enc("مرحبا"), false)).toBe("مرحبا");                                           // UTF-8 stays UTF-8
  });
  it("Codex P2: dispose() while an addition waits for the file header: nothing is appended or uploaded afterwards", async () => {
    let release!: () => void; const gate = new Promise<void>((r) => { release = r; });
    const h = harness({ head: async (b, k) => { await gate; return new Uint8Array(await b.slice(0, k).arrayBuffer()); } });
    const added = h.q.add([pdf("1.pdf")], { office: true });
    await h.flush();
    h.q.dispose();
    release();
    const r = await added;
    await h.flush();
    expect(r.accepted).toBe(0);
    expect(h.q.getSnapshot()).toEqual([]);
    expect(FakeXhr.all).toHaveLength(0);
  });
  it("readCapped: stops at the cap (cancels the rest), decodes UTF-8, drops a BOM", async () => {
    const s = new ReadableStream<Uint8Array>({ start(c) { c.enqueue(enc("﻿مرحبا ")); c.enqueue(enc("x".repeat(100))); c.close(); } });
    const r = await readCapped(s, 20);
    expect(r.cut).toBe(true);
    expect(r.text.startsWith("مرحبا ")).toBe(true);
    expect(await readCapped(new ReadableStream({ start(c) { c.enqueue(enc("abc")); c.close(); } }), 20)).toEqual({ text: "abc", cut: false });
  });
});

describe("capabilities, the composer, the search body — absent = as before", () => {
  it("files_v1 / files_office / limits / usage are read only when the API says so, and survive the BFF's wire", () => {
    const off = parseEngineStatus({ ok: true, features: [], attachments: { maxImages: 8 } });
    expect(b7Caps(off)).toEqual({ filesV1: false, filesOffice: false, filesOcr: false });
    expect(off.fileLimits).toBeUndefined();
    expect(off.filesUsage).toBeUndefined();
    expect(engineStatusWire(off)).toEqual({ ok: true, wrapper: { commit: null }, features: [], attachments: { maxImages: 8 } }); // exactly the pre-B7 wire
    const on = parseEngineStatus({ ok: true, capabilities: { files_v1: true, files_office: true, files_ocr: "yes" }, attachments: { files: { maxFiles: 3, maxFileBytes: 15000000, maxTotalBytes: 18874368, kinds: ["pdf"] } },
      files: { usage: { count: 4, bytes: 1234 } } });
    expect(b7Caps(on)).toEqual({ filesV1: true, filesOffice: true, filesOcr: false });
    expect(on.fileLimits).toEqual({ maxFiles: 3, maxFileBytes: 15000000, maxTotalBytes: 18874368 });
    expect(on.filesUsage).toEqual({ count: 4, bytes: 1234 });
    const back = parseEngineStatus(engineStatusWire(on));
    expect([back.fileLimits, back.filesUsage, b7Caps(back)]).toEqual([on.fileLimits, on.filesUsage, b7Caps(on)]);
    expect(parseEngineStatus({ ok: true, attachments: { files: { maxFiles: 99 } } }).fileLimits).toBeUndefined(); // out of range: dropped
    // the API's shape: a top-level `files` in snake_case (only with files_v1)
    const api = parseEngineStatus({ ok: true, capabilities: { files_v1: true }, files: { max_files: 3, max_file_bytes: 15000000, max_total_bytes: 18874368, daily_bytes: 200000000, kinds: ["pdf"] } });
    expect(api.fileLimits).toEqual({ maxFiles: 3, maxFileBytes: 15000000, maxTotalBytes: 18874368 });
    expect(parseEngineStatus(engineStatusWire(api)).fileLimits).toEqual(api.fileLimits);
  });
  it("the main button: «انتظر اكتمال رفع الملفات» while documents travel; without `uploading` exactly as before", () => {
    expect(composerPrimary({ running: false, hasContent: true, uploading: true })).toEqual({ kind: "preparing", label: UPLOADING_LABEL, disabled: true });
    expect(composerPrimary({ running: false, hasContent: true, preparing: true, uploading: true }).label).toBe(PRIMARY_LABEL.preparing);
    expect(composerPrimary({ running: false, hasContent: true })).toEqual({ kind: "send", label: "إرسال", disabled: false });
    expect(PRIMARY_LABEL.preparing).toBe("انتظر تجهيز الصور");
  });
  it("search `types`: «رسائل» asks nothing new; «الكل» both; «ملفات» files; the client sends/parses files only when asked", async () => {
    expect([typesOf("messages"), typesOf("all"), typesOf("files")]).toEqual([undefined, ["messages", "files"], ["files"]]);
    const bodies: unknown[] = [];
    const call = async <T,>(_p: string, init?: RequestInit) => { bodies.push(JSON.parse(String(init?.body))); return { results: [], files: [{ file_id: FID, name: "a.pdf", kind: "pdf", at: 1 }] } as T; };
    const post = (b: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(b) });
    const plain = await searchAll(call, post, { q: "عقد" });
    expect(bodies[0]).toEqual({ q: "عقد" });
    expect("files" in plain).toBe(false);
    const withFiles = await searchAll(call, post, { q: "عقد", types: ["files"] });
    expect(bodies[1]).toEqual({ q: "عقد", types: ["files"] });
    expect(withFiles.files).toEqual([{ type: "file", fileId: FID, name: "a.pdf", kind: "pdf", tid: null, at: 1 }]);
  });
});
