/**
 * B7: reads the files capability (`files_v1`, `files_office`) and the library usage for screens outside the conversation (/files, the
 * search dialog) WITHOUT putting the engine-status store or its parser in their first-load bundle: imported on demand, and only when the
 * caller knows BASHT chat is configured. Calls `onChange` now and whenever the shared store learns a new value (throttled to 30 s, shared).
 */
import type { FilesUsage, FileLimitsWire } from "./engine-status";

export type FilesCap = { on: boolean; office: boolean; usage: FilesUsage | null; limits: FileLimitsWire | null };
export const FILES_OFF: FilesCap = { on: false, office: false, usage: null, limits: null };

export function watchFilesCap(onChange: (c: FilesCap) => void): () => void {
  let dead = false, unsub = () => {};
  void Promise.all([import("./engine-status-store"), import("./engine-status")]).then(async ([{ engineStatusStore: store }, { b7Caps }]) => {
    if (dead) return;
    const push = () => {
      if (dead) return;
      const s = store.get().status, c = b7Caps(s);
      onChange({ on: c.filesV1, office: c.filesOffice, usage: s?.filesUsage ?? null, limits: s?.fileLimits ?? null });
    };
    unsub = store.subscribe(push);
    push();
    await store.refresh();
    push();
  });
  return () => { dead = true; unsub(); };
}

/** The search dialog → /files «مع باشت» hand-off of a name to look for: in memory (never in a URL, which would reach access logs). */
let pending: string | null = null;
export const handOffFilesQuery = (q: string) => { pending = q.slice(0, 100); };
export const takeFilesQuery = (): string | null => { const q = pending; pending = null; return q; };
