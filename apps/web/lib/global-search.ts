/**
 * B6-3: the pure parts of the global search screen — its chips, the date presets, the Arabic wording of counts and times, where a hit
 * opens, and which of the owner's readable conversations is the «الرئيسية» / WhatsApp one. No DOM, no network: tested on its own.
 */
import type { SearchSource } from "./basht-threads";

/** Search budget: the API may make up to 4 engine calls per search (the engine allows 120 a minute for it), so a search starts only from
 *  3 letters, after a pause in typing, and a chip tap waits for its own (shorter) pause, so several taps in a row are ONE request. */
export const MIN_QUERY = 3;
export const DEBOUNCE_MS = 400;
export const CHIP_DEBOUNCE_MS = 300;
/** After a 429 the search is tried ONCE more by itself, after the server's Retry-After (seconds), at most this long. */
export const RETRY_CAP_MS = 60_000, RETRY_DEFAULT_MS = 15_000;
export const retryDelayMs = (retryAfterS: number | null | undefined): number =>
  Math.min(RETRY_CAP_MS, retryAfterS && retryAfterS > 0 ? Math.round(retryAfterS * 1000) : RETRY_DEFAULT_MS);

export type SourceChip = "all" | SearchSource;
export const SOURCE_CHIPS: { id: SourceChip; label: string }[] = [
  { id: "all", label: "الكل" }, { id: "app", label: "محادثات التطبيق" }, { id: "main", label: "الرئيسية" }, { id: "whatsapp_owner", label: "واتساب" },
];
/** The badge on a result. */
export const SOURCE_LABEL: Record<SearchSource, string> = { app: "محادثات التطبيق", main: "الرئيسية", whatsapp_owner: "واتساب" };
/** «الكل» asks for nothing special: the API's default (all three sources). */
export const sourcesOf = (chip: SourceChip): SearchSource[] | undefined => (chip === "all" ? undefined : [chip]);

export type DateChip = "today" | "7d" | "30d" | "all";
export const DATE_CHIPS: { id: DateChip; label: string }[] = [
  { id: "today", label: "اليوم" }, { id: "7d", label: "7 أيام" }, { id: "30d", label: "30 يومًا" }, { id: "all", label: "الكل" },
];
const DAY = 86_400_000;
/** The lower bound (ms) of a date chip: «اليوم» = since this day's local midnight; «الكل» = none. */
export function fromMsOf(chip: DateChip, now: number): number | undefined {
  if (chip === "all") return undefined;
  if (chip === "7d") return now - 7 * DAY;
  if (chip === "30d") return now - 30 * DAY;
  const d = new Date(now); d.setHours(0, 0, 0, 0);
  return d.getTime();
}

/** «نتيجة واحدة» / «نتيجتان» / «3 نتائج» / «12 نتيجة» (Arabic number agreement); `more` adds that the list is cut. */
export function resultCountText(n: number, more = false): string {
  const base = n === 1 ? "نتيجة واحدة" : n === 2 ? "نتيجتان" : n >= 3 && n <= 10 ? `${n} نتائج` : `${n} نتيجة`;
  return more ? `${base} (مقتطعة)` : base;
}

export const SEARCH_TEXT = {
  idle: "اكتب 3 أحرف على الأقل للبحث في كل محادثاتك.",
  limited: "تمهّل قليلًا ثم أعد البحث", limitedRetrying: "سنعيد البحث تلقائيًا بعد قليل.",
  searching: "يبحث…",
  empty: "لا نتائج مطابقة.",
  emptyHint: "جرّب كلمة أخرى، أو وسّع المصدر أو المدة.",
  indexing: "جاري الفهرسة",
  indexingHint: "تُفهرس المحادثات الآن؛ قد تظهر نتائج أكثر بعد قليل.",
  truncated: "النتائج مقتطعة",
  truncatedHint: "ضيّق البحث بكلمة أدق أو بمصدر أو مدة لترى الباقي.",
  error: "تعذّر البحث الآن.",
  retry: "أعد المحاولة",
  scope: "يبحث في محادثات التطبيق، والمحادثة الرئيسية، وواتساب الخاص بك — على الخادم.",
  you: "أنت", basht: "باشت",
  input: "ابحث في المحادثات", sources: "مصدر البحث", dates: "مدة البحث", results: "نتائج البحث",
} as const;

/** Built on first use, not at import (the shell must not pay for it): one formatter for the page. */
let rtf: Intl.RelativeTimeFormat | null | undefined;
const formatter = () => (rtf === undefined ? (rtf = (() => { try { return new Intl.RelativeTimeFormat("ar-SA-u-nu-latn", { numeric: "auto" }); } catch { return null; } })()) : rtf);
/** «الآن» · «قبل 5 دقائق» · «قبل ساعتين» · «أمس» · «قبل 3 أيام»; older than a week: the date (the caller formats it). */
export function relativeTime(at: number, now: number): string | null {
  const rtf = formatter();
  if (!rtf || !Number.isFinite(at) || at <= 0) return null;
  const s = Math.round((now - at) / 1000);
  if (s < 0) return rtf.format(0, "second"); // a clock a little ahead: «الآن»
  if (s < 45) return rtf.format(0, "second");
  if (s < 3600) return rtf.format(-Math.max(1, Math.round(s / 60)), "minute");
  if (s < 86_400) return rtf.format(-Math.round(s / 3600), "hour");
  const d = Math.round(s / 86_400);
  return d <= 7 ? rtf.format(-d, "day") : null;
}

/** B7 (files_v1): what to search — everything, messages only, or files only (files by NAME). */
export type TypeChip = "all" | "messages" | "files";
export const TYPE_CHIPS: { id: TypeChip; label: string }[] = [{ id: "all", label: "الكل" }, { id: "messages", label: "رسائل" }, { id: "files", label: "ملفات" }];
/** `types` for the API: «رسائل» asks nothing special (exactly the search before B7); «الكل» both; «ملفات» files only. */
export const typesOf = (chip: TypeChip): ("messages" | "files")[] | undefined => (chip === "messages" ? undefined : chip === "files" ? ["files"] : ["messages", "files"]);
export const FILES_TEXT = { types: "نوع النتائج", files: "ملفات", openFile: "فتح في ملفاتي · مع باشت" } as const;
