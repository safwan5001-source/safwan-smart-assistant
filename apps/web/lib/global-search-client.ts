/**
 * B6-3: the client side of the global search, kept out of the chat bundle: loaded (dynamic import) on the first search only.
 * `call` / `post` are the threads client's own request helpers (same error mapping, same cookies).
 */
import { parseFileHit, type FileHit } from "./basht-files";
import { isTid, type GlobalHit, type GlobalSearchBody, type GlobalSearchResult, type SearchSource } from "./basht-threads";

export const SEARCH_SOURCES = ["app", "main", "whatsapp_owner"] as const;
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});
const num = (v: unknown): number | null => (typeof v === "number" && Number.isSafeInteger(v) && v >= 0 ? v : null);
const str = (v: unknown, max = 200): string | null => (typeof v === "string" && v ? v.slice(0, max) : null);

/** One global-search hit as the BFF sends it; anything that does not fit the contract is dropped (never repaired). */
export function parseGlobalHit(v: unknown): GlobalHit | null {
  const o = obj(v);
  const source = (SEARCH_SOURCES as readonly unknown[]).includes(o.source) ? (o.source as SearchSource) : null;
  if (!source || typeof o.messageId !== "string" || !/^[A-Za-z0-9_-]{6,100}$/.test(o.messageId)) return null;
  if (source === "app" ? !isTid(o.tid) : o.tid !== null && o.tid !== undefined) return null; // only an app hit has a conversation id
  return { source, tid: source === "app" ? (o.tid as string) : null, messageId: o.messageId, role: o.role === "assistant" ? "assistant" : "user", at: num(o.at) ?? 0, snippet: str(o.snippet, 400) ?? "" };
}

export async function searchAll(call: <T>(path: string, init?: RequestInit) => Promise<T>, post: (body: unknown) => RequestInit, b: GlobalSearchBody, signal?: AbortSignal): Promise<GlobalSearchResult> {
  const body = { q: b.q, ...(b.sources ? { sources: b.sources } : {}), ...(b.fromMs !== undefined ? { from_ms: b.fromMs } : {}), ...(b.toMs !== undefined ? { to_ms: b.toMs } : {}),
    ...(b.types ? { types: b.types } : {}) };
  const j = obj(await call("/search", { ...post(body), ...(signal ? { signal } : {}) }));
  return { results: (Array.isArray(j.results) ? j.results : []).map(parseGlobalHit).filter((h): h is GlobalHit => !!h), truncated: j.truncated === true, indexing: j.indexing === true,
    // B7: file hits (by name) only when files were asked for
    ...(b.types?.includes("files") ? { files: (Array.isArray(j.files) ? j.files : []).map(parseFileHit).filter((h): h is FileHit => !!h).slice(0, 25) } : {}) };
}
