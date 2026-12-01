// Gregorian calendar + Latin digits: matches invoices/accounting records (ar-SA defaults to Hijri).
const LOCALE = "ar-SA-u-ca-gregory-nu-latn";

export const formatToday = (d: Date) => d.toLocaleDateString(LOCALE, { weekday: "long", day: "numeric", month: "long" });
export const formatDay = (isoDate: string) => {
  const d = new Date(isoDate + "T00:00:00");
  return Number.isNaN(d.getTime()) ? isoDate : d.toLocaleDateString(LOCALE, { day: "numeric", month: "short" });
};
/**
 * A message's time («28 نوفمبر، 09:01 ص»). Perf (B5): `toLocaleString` builds a new Intl formatter on EVERY call — measured at ~2 ms each
 * on a ×4-throttled phone, 100 ms to open a 50-message conversation. One formatter, created once, gives the identical string
 * (the spec defines toLocaleString as `new Intl.DateTimeFormat(locale, options).format(date)`); the time zone is the device's,
 * read when the formatter is made (a change of zone applies on the next page load).
 */
const TIME_OPTS: Intl.DateTimeFormatOptions = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };
let timeFmt: Intl.DateTimeFormat | null = null;
export const formatTime = (ts: number) => (timeFmt ??= new Intl.DateTimeFormat(LOCALE, TIME_OPTS)).format(new Date(ts));
export const formatSize = (n: number) => (n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);

export const localDateKey = (d = new Date()) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

export type DueState = "overdue" | "today" | "upcoming" | "none";
export function dueState(due: string | undefined, today = localDateKey()): DueState {
  if (!due) return "none";
  return due < today ? "overdue" : due === today ? "today" : "upcoming";
}
