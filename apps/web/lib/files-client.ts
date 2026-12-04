/** B7: the files library through the BFF (POST bodies: a search text never travels in a URL). Answers re-validated (lib/basht-files). */
import { parseLibraryPage, type Direction, type FileKind, type LibraryFile, type UploadQuota } from "./basht-files";

export class FilesError extends Error {
  constructor(public code: string, public status: number) { super(code); }
}
async function post<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  let res: Response;
  try { res = await fetch(`/api/basht/files/${path}`, { method: "POST", credentials: "same-origin", cache: "no-store", headers: { "content-type": "application/json" }, body: JSON.stringify(body), signal }); }
  catch (e) { if ((e as { name?: string }).name === "AbortError") throw e; throw new FilesError("network", 0); }
  let j: unknown = null;
  try { j = await res.json(); } catch { /* not JSON */ }
  if (!res.ok) throw new FilesError(typeof (j as { error?: unknown })?.error === "string" ? (j as { error: string }).error : "unavailable", res.status);
  return j as T;
}
export type ListQuery = { q?: string; direction?: Direction; kind?: FileKind; kinds?: FileKind[]; before?: string | null; limit?: number; sort?: "new" | "old" | "name" | "size" };
export async function listLibrary(query: ListQuery, signal?: AbortSignal): Promise<{ items: LibraryFile[]; next: string | null; quota?: UploadQuota }> {
  const body = { limit: query.limit ?? 30, ...(query.q ? { q: query.q } : {}), ...(query.direction ? { direction: query.direction } : {}), ...(query.kind ? { kind: query.kind } : {}), ...(query.kinds?.length ? { kinds: query.kinds } : {}),
    ...(query.sort && query.sort !== "new" ? { sort: query.sort } : {}), ...(query.before ? { before: query.before } : {}) };
  return parseLibraryPage(await post("list", body, signal));
}
export const deleteLibraryFile = async (id: string): Promise<void> => { await post("delete", { id }); };
