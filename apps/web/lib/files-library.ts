/** B7: the «مع باشت» library's pure view rules — kind groups, the name filter (the API's Arabic folding), the sort, the usage meter. */
import { foldArabic, termForms } from "./arabic-search";
import { GROUP_KINDS, KIND_GROUP, LIBRARY_SOFT_BYTES, type FileKind, type KindGroup, type LibraryFile } from "./basht-files";

export type GroupChip = "all" | KindGroup;
export type SortKey = "new" | "old" | "name" | "size";
export const SORT_LABEL: Record<SortKey, string> = { new: "الأحدث", old: "الأقدم", name: "الاسم", size: "الحجم" };
/** A group that is ONE kind is asked from the server (`kind`); a group of several (text, sheets) is filtered here. */
export const kindParam = (g: GroupChip): FileKind | undefined => (g === "pdf" ? "pdf" : g === "doc" ? "docx" : g === "slides" ? "pptx" : undefined);
/** The API's `kinds` for a group of several kinds («نصوص», «جداول»); the page also filters the loaded rows (a fallback for an API
 *  that would ignore the field). */
export const kindsParam = (g: GroupChip): FileKind[] | undefined => (g === "text" || g === "sheet" ? GROUP_KINDS[g] : undefined);
/** Does `name` match `q` under the same folding as the API (alef/ya/ta marbuta/tashkeel/tatweel, Arabic-Indic digits, case)? */
export const nameMatches = (name: string, q: string): boolean => {
  const t = foldArabic(q).trim();
  if (!t) return true;
  const n = foldArabic(name);
  // each word also by its stems (الفاتورة -> فاتورة): the server expands the query the same way (Codex P2)
  return t.split(/\s+/).every((w) => termForms(w).some((f) => n.includes(f)));
};
export function viewLibrary(items: LibraryFile[], o: { group: GroupChip; q: string; sort: SortKey }): LibraryFile[] {
  const out = items.filter((f) => (o.group === "all" || KIND_GROUP[f.kind] === o.group) && nameMatches(f.name, o.q));
  const by: Record<SortKey, (a: LibraryFile, b: LibraryFile) => number> = {
    new: (a, b) => b.createdAt - a.createdAt, old: (a, b) => a.createdAt - b.createdAt,
    name: (a, b) => a.name.localeCompare(b.name, "ar"), size: (a, b) => b.size - a.size,
  };
  return [...out].sort(by[o.sort]);
}
/** The meter against the library's soft limit: `warn` from 70%, `danger` from 85% (CONTRACT §5). */
export function usageLevel(bytes: number, soft = LIBRARY_SOFT_BYTES): { pct: number; tone: "ok" | "warn" | "danger" } {
  const pct = Math.min(100, Math.max(bytes > 0 ? 1 : 0, Math.round((bytes / soft) * 100)));
  return { pct, tone: pct >= 85 ? "danger" : pct >= 70 ? "warn" : "ok" };
}
