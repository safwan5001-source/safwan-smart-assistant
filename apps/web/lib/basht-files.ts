/**
 * B7 — documents to BASHT and the files library: the pure, shared part (browser AND the BFF import it; no DOM, no network).
 *
 * - The closed list of kinds BASHT reads (CONTRACT §1): native (pdf, txt, md, csv, json) and through the safe extractor (docx, xlsx,
 *   pptx, xls). Everything else is refused ON THE DEVICE first, with a clear Arabic reason; the server checks the bytes again and is the
 *   authority (a device check is a courtesy, never a guarantee).
 * - The limits (3 files, 15,000,000 bytes each, 18 MiB together) — the engine/API may announce their own; the defaults are the contract's.
 * - `Extract` (what the extractor read and what it had to cut: CONTRACT §2.3) and its warnings in Arabic: shown on the chip BEFORE the
 *   send and on the message after it (§6: never a silent cut).
 * - The wire shapes of the BFF answers (upload, list, file rows), each re-validated here: anything outside the contract is dropped.
 * Original file names live in the app's database only; nothing here logs or sends one anywhere but the upload request itself.
 */

import { FILE_DEFAULTS } from "./files-lite";
export { FILE_DEFAULTS, PICKER_ACCEPT } from "./files-lite";
export type FileLimits = { maxFiles: number; maxFileBytes: number; maxTotalBytes: number };
/** The library's soft warning (CONTRACT §1): 2 GB on the server; the meter warns at 70% and 85% (§5). */
export const LIBRARY_SOFT_BYTES = 2_000_000_000;

export const NATIVE_KINDS = ["pdf", "txt", "md", "csv", "json"] as const;
export const OFFICE_KINDS = ["docx", "xlsx", "pptx", "xls"] as const;
export type NativeKind = (typeof NATIVE_KINDS)[number];
export type OfficeKind = (typeof OFFICE_KINDS)[number];
export type FileKind = NativeKind | OfficeKind;
export const FILE_KINDS: readonly FileKind[] = [...NATIVE_KINDS, ...OFFICE_KINDS];
export const isFileKind = (v: unknown): v is FileKind => (FILE_KINDS as readonly unknown[]).includes(v);
export const isOfficeKind = (k: FileKind): k is OfficeKind => (OFFICE_KINDS as readonly string[]).includes(k);

export const KIND_MIME: Record<FileKind, string> = {
  pdf: "application/pdf", txt: "text/plain", md: "text/markdown", csv: "text/csv", json: "application/json",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  xls: "application/vnd.ms-excel",
};
export const KIND_LABEL: Record<FileKind, string> = {
  pdf: "PDF", txt: "نص", md: "Markdown", csv: "CSV", json: "JSON", docx: "Word", xlsx: "Excel", pptx: "PowerPoint", xls: "Excel 97",
};
/** The library's kind filter groups. */
export type KindGroup = "pdf" | "text" | "sheet" | "doc" | "slides";
export const KIND_GROUP: Record<FileKind, KindGroup> = { pdf: "pdf", txt: "text", md: "text", json: "text", csv: "sheet", xlsx: "sheet", xls: "sheet", docx: "doc", pptx: "slides" };
export const GROUP_LABEL: Record<KindGroup, string> = { pdf: "PDF", text: "نصوص", sheet: "جداول", doc: "مستندات", slides: "عروض" };
/** The app's existing icon names per kind (components/icon). */
export const KIND_ICON: Record<FileKind, "pdf" | "sheet" | "doc" | "file"> = { pdf: "pdf", txt: "doc", md: "doc", json: "file", csv: "sheet", xlsx: "sheet", xls: "sheet", docx: "doc", pptx: "file" };
/** Kinds a preview can show safely in the page: PDF (sandboxed frame), text (React text, never HTML). */
export const previewOf = (k: FileKind | null | undefined): "pdf" | "text" | null => (k === "pdf" ? "pdf" : k === "txt" || k === "md" || k === "csv" || k === "json" ? "text" : null);

// ── device pre-check ────────────────────────────────────────────────────────────────────────────────────────────────────────
/** Refusals decided on the device, before a byte is sent. */
export type PrecheckCode = "unsupported_type" | "macro_rejected" | "legacy_office" | "encrypted" | "corrupt" | "too_large" | "empty"
  | "too_many" | "total_too_large" | "not_utf8_text";

const EXT = /\.([A-Za-z0-9]{1,10})$/;
export const extOf = (name: string): string => (EXT.exec(name.trim())?.[1] ?? "").toLowerCase();
const MACRO_EXTS = new Set(["xlsm", "xltm", "xlam", "docm", "dotm", "pptm", "potm", "ppsm", "ppam", "sldm"]);
const LEGACY_EXTS = new Set(["doc", "dot", "ppt", "pps", "pot", "rtf"]);
const BY_EXT: Record<string, FileKind> = { pdf: "pdf", txt: "txt", text: "txt", md: "md", markdown: "md", csv: "csv", json: "json", docx: "docx", xlsx: "xlsx", pptx: "pptx", xls: "xls" };
export const IMAGE_EXTS = new Set(["jpg", "jpeg", "png", "gif", "webp", "heic", "heif"]);

/** By the name only (the first, cheap step): the kind, or why it is refused. Images are the photo path's business (`image`). */
export function kindByName(name: string, type = ""): { kind: FileKind } | { image: true } | { refuse: PrecheckCode } {
  const ext = extOf(name);
  if ((type.startsWith("image/") && type !== "image/svg+xml") || IMAGE_EXTS.has(ext)) return { image: true };
  if (MACRO_EXTS.has(ext)) return { refuse: "macro_rejected" };
  if (LEGACY_EXTS.has(ext)) return { refuse: "legacy_office" };
  const k = BY_EXT[ext];
  if (k) return { kind: k };
  // a file with no extension that says it is plain text / JSON / CSV / markdown / PDF (iOS shares some that way)
  const byType = Object.entries(KIND_MIME).find(([, m]) => m === type.split(";")[0].trim().toLowerCase());
  if (!ext && byType) return { kind: byType[0] as FileKind };
  return { refuse: "unsupported_type" };
}

const startsWith = (b: Uint8Array, sig: number[], at = 0) => b.length >= at + sig.length && sig.every((x, i) => b[at + i] === x);
const ZIP = [0x50, 0x4b, 0x03, 0x04], ZIP_EMPTY = [0x50, 0x4b, 0x05, 0x06];
const OLE = [0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1];
const PDF = [0x25, 0x50, 0x44, 0x46, 0x2d]; // %PDF-
/** The first bytes agree with the kind? (`head`: up to 64 KiB of the start of the file). Text must be UTF-8 with no NUL. */
export function sniff(kind: FileKind, head: Uint8Array, fullyRead: boolean): PrecheckCode | null {
  if (!head.length) return "empty";
  if (kind === "pdf") { for (let i = 0; i <= Math.min(head.length - PDF.length, 1024); i++) if (startsWith(head, PDF, i)) return null; return "corrupt"; }
  if (kind === "docx" || kind === "xlsx" || kind === "pptx") {
    if (startsWith(head, ZIP)) return null;
    if (startsWith(head, OLE)) return "encrypted"; // an OOXML file protected by a password is an OLE container
    return startsWith(head, ZIP_EMPTY) ? "empty" : "corrupt";
  }
  if (kind === "xls") return startsWith(head, OLE) ? null : startsWith(head, ZIP) ? "unsupported_type" : "corrupt";
  // txt / md / csv / json are always NAMED as text here, like the API's `sniff`: UTF-16 with a BOM, or 8-bit text (Windows-1256 …) without NUL bytes,
  // goes on — the engine transcodes it to UTF-8 (warning `transcoded`) or refuses it. Only a NUL byte (binary) is refused on the device.
  if ((head[0] === 0xff && head[1] === 0xfe) || (head[0] === 0xfe && head[1] === 0xff)) return null;
  if (head.includes(0)) return "not_utf8_text";
  void fullyRead;
  return null;
}

const mb = (n: number) => (n / 1_000_000).toLocaleString("en-US", { maximumFractionDigits: 1 });
const mib = (n: number) => (n / 1_048_576).toLocaleString("en-US", { maximumFractionDigits: 0 });
/** The device's refusals, in Arabic (with the limits in figures). */
export function precheckText(code: PrecheckCode, limits: FileLimits = FILE_DEFAULTS): string {
  switch (code) {
    case "unsupported_type": return "نوع غير مدعوم. يقرأ باشت PDF والنصوص (txt وmd وcsv وjson) وWord وExcel وPowerPoint.";
    case "macro_rejected": return "ملف بوحدات ماكرو (xlsm أو docm أو pptm): لا يُرسل لسلامتك. احفظه بصيغة عادية ثم أعد المحاولة.";
    case "legacy_office": return "صيغة Office قديمة (doc أو ppt): احفظه بصيغة docx أو pptx أو PDF ثم أعد المحاولة.";
    case "encrypted": return "الملف محمي بكلمة سر: أزل الحماية ثم أعد المحاولة.";
    case "corrupt": return "تعذّرت قراءة الملف: يبدو تالفًا أو امتداده لا يطابق محتواه.";
    case "too_large": return `أكبر من الحد (${mb(limits.maxFileBytes)} ميجابايت للملف).`;
    case "empty": return "الملف فارغ.";
    case "too_many": return `حتى ${limits.maxFiles} ملفات في الرسالة الواحدة.`;
    case "total_too_large": return `مجموع الملفات أكبر من ${mib(limits.maxTotalBytes)} ميجابايت للرسالة الواحدة.`;
    case "not_utf8_text": return "ليس نصًا بترميز UTF-8: احفظه بترميز UTF-8 أو بصيغة PDF.";
  }
}

// ── Extract (CONTRACT §2.3) ────────────────────────────────────────────────────────────────────────────────────────────────
export const EXTRACT_CODES = ["text_truncated", "pages_truncated", "rows_truncated", "sheets_truncated", "scanned_unreadable", "scanned_images_only",
  "ocr_used", "not_utf8_text", "formulas_uncached", "hidden_content", "external_links_ignored", "dde_neutralised", "transcoded"] as const;
export type ExtractCode = (typeof EXTRACT_CODES)[number];
export type Extract = { kind: string | null; truncated: boolean; warnings: ExtractCode[]; pages?: number; pagesRead?: number; chars?: number; charsRead?: number;
  textLayer?: "full" | "partial" | "none"; sheets?: number; rows?: number; slides?: number };
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});
const count = (v: unknown): number | undefined => (typeof v === "number" && Number.isSafeInteger(v) && v >= 0 && v <= 1e9 ? v : undefined);
const nonNeg = (v: unknown): number | null => (typeof v === "number" && Number.isSafeInteger(v) && v >= 0 ? v : null);

/** Anything → an Extract, or null (no extract). Unknown warning codes are dropped (never shown as text); counts are bounded integers. */
export function parseExtract(v: unknown): Extract | null {
  const o = obj(v);
  if (!Object.keys(o).length) return null;
  const warnings = (Array.isArray(o.warnings) ? o.warnings : []).filter((w): w is ExtractCode => (EXTRACT_CODES as readonly unknown[]).includes(w));
  const e: Extract = { kind: typeof o.kind === "string" && /^[a-z0-9]{1,10}$/.test(o.kind) ? o.kind : null, truncated: o.truncated === true, warnings: [...new Set(warnings)].slice(0, 12) };
  for (const k of ["pages", "pagesRead", "chars", "charsRead", "sheets", "rows", "slides"] as const) { const n = count(o[k]); if (n !== undefined) e[k] = n; }
  if (o.textLayer === "full" || o.textLayer === "partial" || o.textLayer === "none") e.textLayer = o.textLayer;
  return e;
}
/** The same object in the API's snake_case or the browser's camelCase (the BFF passes whichever it got): one reader. */
export function parseExtractWire(v: unknown): Extract | null {
  const o = obj(v);
  if (!Object.keys(o).length) return null;
  return parseExtract({ ...o, pagesRead: o.pagesRead ?? o.pages_read, charsRead: o.charsRead ?? o.chars_read, textLayer: o.textLayer ?? o.text_layer });
}

const n = (x: number | undefined) => (x === undefined ? "" : x.toLocaleString("en-US"));
/** «warn»: the owner must know BASHT did not read everything (or read it unreliably); «info»: a safety step that changes nothing he asked. */
export const WARNING_TONE: Record<ExtractCode, "warn" | "info"> = {
  text_truncated: "warn", pages_truncated: "warn", rows_truncated: "warn", sheets_truncated: "warn", scanned_unreadable: "warn", scanned_images_only: "warn",
  ocr_used: "warn", not_utf8_text: "warn", formulas_uncached: "warn", hidden_content: "info", external_links_ignored: "info", dde_neutralised: "info",
  transcoded: "info",
};
/** One warning in Arabic, with the figures the extractor gave (or a general sentence when it gave none). */
export function warningText(code: ExtractCode, e: Partial<Extract> = {}): string {
  switch (code) {
    case "text_truncated": return e.charsRead ? `قُصَّ النص عند ${n(e.charsRead)} حرف${e.chars ? ` من ${n(e.chars)}` : ""}: لن يقرأ باشت ما بعده.` : "قُصَّ النص: لن يقرأ باشت الملف كاملًا.";
    case "pages_truncated": return e.pagesRead && e.pages ? `قرأ باشت ${n(e.pagesRead)} من ${n(e.pages)} صفحة فقط.` : "لم تُقرأ كل الصفحات.";
    case "rows_truncated": return e.rows ? `قُصّت الصفوف: قُرئ ${n(e.rows)} صفًا فقط.` : "قُصّت الصفوف: لم تُقرأ كل البيانات.";
    case "sheets_truncated": return e.sheets ? `قُرئت ${n(e.sheets)} أوراق فقط من المصنف.` : "لم تُقرأ كل أوراق المصنف.";
    case "scanned_unreadable": return "ممسوح ضوئيًا بلا طبقة نص: لن يقرأ باشت محتواه.";
    case "scanned_images_only": return "ممسوح ضوئيًا: يُقرأ كصور فقط، فتحقق من الأرقام والمبالغ.";
    case "ocr_used": return "ممسوح ضوئيًا: قراءة جزئية بـOCR، تحقق من المبالغ.";
    case "not_utf8_text": return "ليس نصًا بترميز UTF-8: قد تظهر بعض الحروف خطأ.";
    case "formulas_uncached": return "بعض الصيغ بلا قيم محفوظة: قد تُقرأ خلاياها فارغة.";
    case "hidden_content": return "فيه محتوى مخفي (أوراق أو صفوف أو تعليقات) قرأه باشت أيضًا.";
    case "external_links_ignored": return "تجاهل باشت الروابط الخارجية في الملف.";
    case "dde_neutralised": return "عُطّلت صيغ DDE الخطرة في الملف.";
    case "transcoded": return "حُوّل ترميز الملف إلى UTF-8.";
  }
}
/** The warnings of an extract, most important first (cuts before safety notes). */
export function extractNotes(e: Extract | null | undefined): { code: ExtractCode; text: string; tone: "warn" | "info" }[] {
  if (!e) return [];
  const list = e.warnings.length ? e.warnings : e.truncated ? (["text_truncated"] as ExtractCode[]) : [];
  return list.map((code) => ({ code, text: warningText(code, e), tone: WARNING_TONE[code] })).sort((a, b) => (a.tone === b.tone ? 0 : a.tone === "warn" ? -1 : 1));
}
/** «قرأ باشت 20 من 30 صفحة» — what was read, when the extract says (a coverage line under the chip). */
export function coverageText(e: Extract | null | undefined): string | null {
  if (!e) return null;
  if (e.pages !== undefined) return `${n(e.pagesRead ?? e.pages)}/${n(e.pages)} صفحة`;
  if (e.slides !== undefined) return `${n(e.slides)} شريحة`;
  if (e.sheets !== undefined) return `${n(e.sheets)} ورقة${e.rows !== undefined ? ` · ${n(e.rows)} صف` : ""}`;
  return null;
}

// ── server errors (closed lists: CONTRACT §2.2 + the BFF's own) ─────────────────────────────────────────────────────────────────
export const UPLOAD_CODES = ["unsupported_type", "empty", "too_large", "macro_rejected", "encrypted", "corrupt", "unsafe", "busy", "quota", "storage",
  "rate_limited", "engine_unavailable", "files_unavailable", "bad_request", "unauthorized", "unavailable", "network", "timeout", "office_unavailable",
  // the API's own (docs/BASHT-B7-API.md §2)
  "length_required", "digest_mismatch", "length_mismatch", "bad_name", "ambiguous_length", "incomplete", "request_timeout", "conflict", "basht_unavailable",
  "crypto_unavailable", "files_not_delivered"] as const;
export type UploadCode = (typeof UPLOAD_CODES)[number];
export const isUploadCode = (v: unknown): v is UploadCode => (UPLOAD_CODES as readonly unknown[]).includes(v);
/** Codes worth another try as they are (the same file, the same key): the others need the owner to change something. */
/** (A definite refusal — length_required, conflict, a digest / length mismatch, an incomplete body — is never offered as «إعادة المحاولة»:
 *  the owner removes the file and picks it again.) */
export const RETRYABLE = new Set<UploadCode>(["busy", "rate_limited", "engine_unavailable", "storage", "unavailable", "network", "timeout",
  "request_timeout", "basht_unavailable"]);
/** What kind of content an `unsupported_type` was (the API's `reason`). */
const UNSUPPORTED_REASON: Record<string, string> = {
  image: "هذه صورة: أرسلها من «الصور» في «+».",
  archive: "ملف مضغوط (zip أو ما يشبهه): لا يُرسل. أرسل الملفات التي داخله.",
  markup: "صفحة HTML أو SVG أو XML: لا تُرسل لسلامتك. احفظها PDF أو نصًا.",
  binary: "ليس نصًا قابلًا للقراءة (ملف ثنائي أو ترميز غير UTF-8).",
  legacy_office: precheckText("legacy_office"),
  mismatch: "امتداد الملف لا يطابق محتواه.",
};
export function uploadErrorText(code: UploadCode, retryAfterS?: number | null, reason?: string | null): string {
  const later = retryAfterS && retryAfterS > 0 ? ` بعد ${Math.ceil(retryAfterS)} ثانية` : " بعد قليل";
  switch (code) {
    case "unsupported_type": return (reason && UNSUPPORTED_REASON[reason]) || precheckText("unsupported_type");
    case "macro_rejected": return precheckText("macro_rejected");
    case "encrypted": return precheckText("encrypted");
    case "corrupt": return precheckText("corrupt");
    case "empty": return precheckText("empty");
    case "too_large": return precheckText("too_large");
    case "unsafe": return "رُفض الملف لسلامتك (محتوى غير آمن داخله).";
    case "busy": return `باشت يقرأ ملفًا آخر الآن: أعد المحاولة${later}.`;
    case "rate_limited": return `رفعات كثيرة متتالية: أعد المحاولة${later}.`;
    case "quota": return "بلغت حد الرفع اليومي (200 ميجابايت). حاول غدًا أو احذف ملفات.";
    case "storage": return "مساحة التخزين على الخادم لا تكفي الآن. أعد المحاولة لاحقًا.";
    case "engine_unavailable": return "محرك باشت غير متاح الآن. أعد المحاولة بعد قليل.";
    case "files_unavailable": return "إرسال الملفات إلى باشت غير متاح الآن.";
    case "office_unavailable": return "قراءة ملفات Office غير متاحة الآن: حُفظ على جهازك فقط.";
    case "digest_mismatch": case "length_mismatch": return "وصل الملف ناقصًا أو تغيّر أثناء الرفع: أزله واختره من جديد.";
    case "length_required": case "ambiguous_length": return "تعذّر رفع الملف (طول غير معروف). أعد المحاولة.";
    case "bad_name": return "اسم الملف غير صالح: أعد تسميته ثم أعد المحاولة.";
    case "incomplete": return "انقطع الرفع قبل اكتماله: أزله واختره من جديد.";
    case "request_timeout": return "استغرق الرفع وقتًا طويلًا (الاتصال بطيء). أعد المحاولة.";
    case "conflict": return reason === "deleted" ? "حذفتَ هذا الملف من «مع باشت»: اختره من جديد." : "تعارض مع رفع سابق لهذا الملف: أزله واختره من جديد.";
    case "files_not_delivered": return "لم تصل المرفقات، أعد المحاولة.";
    case "basht_unavailable": return "باشت غير متاح الآن. أعد المحاولة بعد قليل.";
    case "crypto_unavailable": return "هذا المتصفح لا يستطيع تجهيز الملف للرفع الآمن. حدّث المتصفح أو استخدم Safari.";
    case "unauthorized": return "انتهت جلستك. سجّل الدخول ثم أعد المحاولة.";
    case "network": return "انقطع الاتصال أثناء الرفع.";
    case "timeout": return "استغرق الرفع وقتًا طويلًا. أعد المحاولة.";
    case "bad_request": return reason === "digest_mismatch" || reason === "incomplete" ? "وصل الملف ناقصًا أو تغيّر أثناء الرفع: أزله واختره من جديد." : "تعذّر رفع الملف (طلب غير صالح).";
    default: return "تعذّر رفع الملف الآن. أعد المحاولة.";
  }
}

// ── wire shapes ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
export const FILE_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
export const isFileId = (v: unknown): v is string => typeof v === "string" && FILE_ID.test(v);
/** A display name: control/format characters out, at most 255 characters (it is shown as text, never as HTML). */
export const cleanName = (v: unknown): string | null => {
  if (typeof v !== "string") return null;
  const s = v.replace(/[\p{Cc}\p{Cf}]/gu, "").trim().slice(0, 255);
  return s || null;
};
export type ServerFile = { id: string; name: string; kind: FileKind; mime: string; size: number; expiresAt: number | null };
export type UploadAnswer = { file: ServerFile; extract: Extract | null };
export function parseServerFile(v: unknown): ServerFile | null {
  const o = obj(v);
  const id = isFileId(o.id) ? o.id : null, name = cleanName(o.name), kind = isFileKind(o.kind) ? o.kind : null, size = nonNeg(o.size);
  if (!id || !name || !kind || size === null) return null;
  const mime = typeof o.mime === "string" && /^[a-z]+\/[a-z0-9.+-]{1,100}$/.test(o.mime) ? o.mime : KIND_MIME[kind];
  return { id, name, kind, mime, size, expiresAt: nonNeg(o.expiresAt ?? o.expires_at) };
}
export function parseUploadAnswer(v: unknown): UploadAnswer | null {
  const o = obj(v);
  const file = parseServerFile(o.file);
  return file ? { file, extract: parseExtractWire(o.extract) } : null;
}
export type Direction = "in" | "out";
export type LibraryFile = { id: string; name: string; kind: FileKind; mime: string; size: number; direction: Direction; thread: string | null; createdAt: number; available: boolean;
  /** `staged`: uploaded, never sent (expires 24 h after `createdAt` unless the API says `expiresAt`). */
  staged?: boolean; expiresAt?: number | null };
const TID = /^(?:legacy|[0-9a-f]{32})$/;
export function parseLibraryFile(v: unknown): LibraryFile | null {
  const o = obj(v);
  const id = isFileId(o.id) ? o.id : null, name = cleanName(o.name), kind = isFileKind(o.kind) ? o.kind : null, size = nonNeg(o.size), at = nonNeg(o.createdAt ?? o.created_at);
  if (!id || !name || !kind || size === null || at === null) return null;
  const mime = typeof o.mime === "string" && /^[a-z]+\/[a-z0-9.+-]{1,100}$/.test(o.mime) ? o.mime : KIND_MIME[kind];
  const staged = o.state === "staged" || o.staged === true; // (the API says `state`; the BFF passes it on as `staged`)
  const exp = nonNeg(o.expiresAt ?? o.expires_at);
  return { id, name, kind, mime, size, direction: o.direction === "out" ? "out" : "in", thread: typeof o.thread === "string" && TID.test(o.thread) ? o.thread : null, createdAt: at, available: o.available !== false,
    ...(staged ? { staged: true, expiresAt: exp ?? at + STAGED_TTL_MS } : {}) };
}
/** The library's kind groups as the API's `kinds` list (≤ 8 of the closed list). */
export const GROUP_KINDS: Record<KindGroup, FileKind[]> = { pdf: ["pdf"], text: ["txt", "md", "json"], sheet: ["csv", "xlsx", "xls"], doc: ["docx"], slides: ["pptx"] };
/** A staged file (uploaded, not sent yet) lives 24 h on the server. */
export const STAGED_TTL_MS = 24 * 3600 * 1000;
export const LIST_CURSOR = /^[A-Za-z0-9_.:-]{1,200}$/;
/** The rolling 24 h upload quota (the API's first list page). */
export type UploadQuota = { usedBytes: number; dailyBytes: number };
export function parseLibraryPage(v: unknown): { items: LibraryFile[]; next: string | null; quota?: UploadQuota } {
  const o = obj(v), q = obj(o.quota);
  const used = nonNeg(q.usedBytes ?? q.used_bytes), daily = nonNeg(q.dailyBytes ?? q.daily_bytes);
  return { items: (Array.isArray(o.items) ? o.items : []).map(parseLibraryFile).filter((x): x is LibraryFile => !!x).slice(0, 50),
    next: typeof o.next === "string" && LIST_CURSOR.test(o.next) ? o.next : null, ...(used !== null && daily ? { quota: { usedBytes: used, dailyBytes: daily } } : {}) };
}
/** A file hit of the global search (`types` includes "files"): the name only, never the content. */
export type FileHit = { type: "file"; fileId: string; name: string; kind: FileKind; tid: string | null; at: number };
export function parseFileHit(v: unknown): FileHit | null {
  const o = obj(v);
  const fileId = o.fileId ?? o.file_id, name = cleanName(o.name), kind = isFileKind(o.kind) ? o.kind : null;
  if ((o.type ?? "file") !== "file" || !isFileId(fileId) || !name || !kind) return null;
  return { type: "file", fileId, name, kind, tid: typeof o.tid === "string" && TID.test(o.tid) ? o.tid : null, at: nonNeg(o.at) ?? 0 };
}

/** The BFF's addresses (the browser never names anything else). */
export const fileHref = (id: string) => `/api/basht/files/${id}`;

/** Bytes for people: «820 ك.ب» / «4.2 م.ب» (Latin digits, as the rest of the app). */
export const formatBytesAr = (b: number | null | undefined) =>
  typeof b !== "number" ? "" : b < 1024 ? `${b} بايت` : b < 1024 * 1024 ? `${Math.round(b / 1024)} ك.ب` : `${(b / 1024 / 1024).toFixed(1)} م.ب`;

/** A header-safe file name for X-File-Name: percent-encoded UTF-8, at most 255 BYTES of the name (cut on a character boundary). */
export function encodeFileName(name: string): string {
  let s = name.replace(/[\p{Cc}\p{Cf}]/gu, "").trim() || "file";
  const ext = /(\.[A-Za-z0-9]{1,10})$/.exec(s)?.[1] ?? "";
  let stem = ext ? s.slice(0, -ext.length) : s;
  const bytes = (x: string) => new TextEncoder().encode(x).length;
  while (stem && bytes(stem + ext) > 255) stem = Array.from(stem).slice(0, -1).join(""); // the extension is kept (the API does the same)
  s = (stem + ext) || "file";
  return encodeURIComponent(s);
}
/** The BFF's check of X-File-Name (the API cleans it again and shortens a long one, extension kept): ≤ 3072 encoded characters. */
export function decodeFileName(header: string | null): string | null {
  if (!header || header.length > 3072 || !/^[A-Za-z0-9%._~!*'()-]+$/.test(header)) return null;
  let s: string;
  try { s = decodeURIComponent(header); } catch { return null; }
  return cleanName(s.split(/[\\/]/).pop() ?? ""); // a display name: never a path (the API takes the basename again)
}

/** B7: why a send with documents was refused (the API's reasons); `restage`: the ids are no longer usable, upload them again. */
export const SEND_FILE_REASONS: Record<string, { text: string; restage: boolean }> = {
  too_many_files: { text: "حتى 3 ملفات في الرسالة الواحدة.", restage: false },
  duplicate_file: { text: "الملف نفسه مرفق مرتين: أزل أحدهما.", restage: false },
  bad_file_id: { text: "تعذّر إرسال أحد الملفات: أزله واختره من جديد.", restage: false },
  files_too_large: { text: "مجموع الملفات أكبر من 18 ميجابايت للرسالة الواحدة.", restage: false },
  files_unavailable: { text: "إرسال الملفات إلى باشت غير متاح الآن؛ لم تُرسل رسالتك.", restage: false },
  file_not_found: { text: "لم يعد أحد الملفات موجودًا على الخادم؛ يُرفع من جديد، ثم أرسل.", restage: true },
  deleted: { text: "حُذف أحد الملفات من «مع باشت»؛ يُرفع من جديد، ثم أرسل.", restage: true },
  expired: { text: "انتهت صلاحية أحد الملفات المرفوعة (24 ساعة)؛ يُرفع من جديد، ثم أرسل.", restage: true },
  sent: { text: "أُرسل أحد الملفات مع رسالة أخرى؛ يُرفع من جديد، ثم أرسل.", restage: true },
  other_send: { text: "أُرسل أحد الملفات مع رسالة أخرى؛ يُرفع من جديد، ثم أرسل.", restage: true },
  failed: { text: "تعذّر تجهيز أحد الملفات؛ يُرفع من جديد، ثم أرسل.", restage: true },
  file_unavailable: { text: "أحد الملفات لم يعد متاحًا؛ يُرفع من جديد، ثم أرسل.", restage: true },
  // the engine took the turn but not its documents: they are staged again on the server (the same ids go again); the composer keeps all
  files_not_delivered: { text: "لم تصل المرفقات، أعد المحاولة.", restage: false },
  message_too_long_with_files: { text: "مع الملفات يمكن أن تكون رسالتك 7,000 حرف على الأكثر.", restage: false },
};
export { MAX_MESSAGE_WITH_FILES } from "./files-lite";
/** The send refusal about documents: by its reason first (file_unavailable's deleted / sent / expired …), else by its code. */
export const sendFileRefusal = (code: string, reason?: string | null) => (reason && SEND_FILE_REASONS[reason]) || SEND_FILE_REASONS[code];
/** Which way a file went, for people. */
export const DIRECTION_LABEL: Record<Direction, string> = { in: "أرسلتَه إلى باشت", out: "من باشت" };
