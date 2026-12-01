/**
 * B6-3: the pure parts of the global search screen — its chips, the date presets, the Arabic wording of counts and times, where a hit
 * opens, and which of the owner's readable conversations is the «الرئيسية» / WhatsApp one. No DOM, no network: tested on its own.
 */
import type { BashtSession } from "./basht-client";
import type { GlobalHit, SearchSource } from "./basht-threads";

export const MIN_QUERY = 2;
export const DEBOUNCE_MS = 400;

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
  idle: "اكتب كلمة أو كلمتين للبحث في كل محادثاتك.",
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

const rtf = (() => { try { return new Intl.RelativeTimeFormat("ar-SA-u-nu-latn", { numeric: "auto" }); } catch { return null; } })();
/** «الآن» · «قبل 5 دقائق» · «قبل ساعتين» · «أمس» · «قبل 3 أيام»; older than a week: the date (the caller formats it). */
export function relativeTime(at: number, now: number): string | null {
  if (!rtf || !Number.isFinite(at) || at <= 0) return null;
  const s = Math.round((now - at) / 1000);
  if (s < 0) return rtf.format(0, "second"); // a clock a little ahead: «الآن»
  if (s < 45) return rtf.format(0, "second");
  if (s < 3600) return rtf.format(-Math.max(1, Math.round(s / 60)), "minute");
  if (s < 86_400) return rtf.format(-Math.round(s / 3600), "hour");
  const d = Math.round(s / 86_400);
  return d <= 7 ? rtf.format(-d, "day") : null;
}

/** Where a hit opens. An app hit → its conversation at that message; the others → the read-only viewer (`r` = which one). */
export function hitHref(h: GlobalHit): string {
  const m = `m=${encodeURIComponent(h.messageId)}`;
  return h.source === "app" && h.tid ? `/chat?c=${h.tid}&${m}` : `/chat?r=${h.source === "main" ? "main" : "whatsapp_owner"}&${m}`;
}
export const READONLY_SOURCES = ["main", "whatsapp_owner"] as const;
export type ReadonlySource = (typeof READONLY_SOURCES)[number];
export const isReadonlySource = (v: unknown): v is ReadonlySource => v === "main" || v === "whatsapp_owner";

export const MAIN_SESSION_KEY = "agent:main:main";
/**
 * The engine key of the read-only conversation a hit lives in, from the owner's own readable list (GET /sessions): never made up here,
 * never typed by the browser. «الرئيسية» = the main session; WhatsApp = the owner's DIRECT chat — a group key never qualifies. Null when
 * the list does not hold it (the viewer then says so; nothing is opened).
 */
export function pickSourceKey(sessions: BashtSession[], source: ReadonlySource): string | null {
  if (source === "main") return sessions.some((s) => s.key === MAIN_SESSION_KEY) ? MAIN_SESSION_KEY : null;
  const wa = sessions.filter((s) => /whatsapp/i.test(s.channel) && !s.writable && !/group|@g\.us/i.test(s.key)).sort((a, b) => b.updated_at - a.updated_at);
  return wa[0]?.key ?? null;
}
