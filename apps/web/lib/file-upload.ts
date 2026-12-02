/**
 * B7: the composer's documents on their way to BASHT — one queue per conversation, framework-free (tested with a fake XHR).
 *
 * Each picked document is checked on the device (kind by name, then the first bytes; size, count, the 18 MiB total), hashed (sha256,
 * async: never a long task), and uploaded with XMLHttpRequest — the only browser API with real UPLOAD progress — one at a time, with a
 * stable Idempotency-Key per file: a retry, or «أكمل الرفع» after the phone slept, sends the same key, and the server answers the same
 * file (CONTRACT §2.2). The answer carries what the extractor read (`extract`), so the warnings are on the chip BEFORE the send.
 *
 * States: hashing → queued → uploading (progress) → extracting (bytes sent; the server checks / the extractor reads) → ready | failed | paused.
 * `paused`: the connection dropped while the page was hidden or offline (iOS suspends a backgrounded page): the chip offers «أكمل الرفع».
 * Progress is coalesced (one emit per PROGRESS_MS); `summary()` changes only when a phase or the set of files changes, so the screen that
 * holds the composer is not re-rendered by progress (only the chips are).
 */
import { encodeFileName, FILE_DEFAULTS, isUploadCode, kindByName, parseUploadAnswer, precheckText, RETRYABLE, sniff, uploadErrorText,
  type Extract, type FileKind, type FileLimits, type PrecheckCode, type ServerFile, type UploadCode } from "./basht-files";

export type UploadPhase = "hashing" | "queued" | "uploading" | "extracting" | "ready" | "failed" | "paused";
export type UploadItem = {
  key: string; name: string; size: number; kind: FileKind; idem: string; phase: UploadPhase; loaded: number;
  error: { code: UploadCode | PrecheckCode; text: string; retryable: boolean } | null;
  file: ServerFile | null; extract: Extract | null;
  /** the document is in a send that BASHT has not answered yet: it can be neither removed nor deleted on the server (Codex P2) */
  locked?: boolean;
};
export type SentFile = { id: string; name: string; kind: FileKind; size: number; extract: Extract | null };
export type QueueSummary = { count: number; bytes: number; busy: boolean; blocked: boolean; ready: number; version: number };

/** The parts of XMLHttpRequest the queue uses (a fake in the tests). */
export type XhrLike = {
  open(method: string, url: string): void; setRequestHeader(k: string, v: string): void; send(body: Blob): void; abort(): void;
  status: number; responseText: string; timeout: number;
  getResponseHeader(name: string): string | null;
  upload: { onprogress: ((e: { loaded: number; total: number }) => void) | null; onload: (() => void) | null };
  onload: (() => void) | null; onerror: (() => void) | null; ontimeout: (() => void) | null; onabort: (() => void) | null;
};
export type UploadDeps = {
  xhr: () => XhrLike;
  digest: (b: Blob) => Promise<string>;
  head: (b: Blob, n: number) => Promise<Uint8Array>;
  online: () => boolean;
  hidden: () => boolean;
  uuid: () => string;
  /** A document the owner removed after it was staged: best-effort delete on the server (it would expire in 24 h anyway). */
  discard?: (id: string) => void;
  /** Cancel an upload BY ITS KEY: the server deletes what it stored for it, or discards the upload that is still on its way (an abort alone may never reach it). */
  cancel?: (idem: string) => void;
  endpoint?: string;
  setTimer?: (f: () => void, ms: number) => unknown; clearTimer?: (t: unknown) => void; now?: () => number;
};
export const PROGRESS_MS = 120;
/** No progress at all for this long while the page is visible: the upload is stuck (a dead connection) and is given up as `paused`. */
export const STALL_MS = 45_000;
/** The BFF allows 330 s (the API: 120 s for the body + 180 s for the engine's extraction); the browser a little more. */
export const XHR_TIMEOUT_MS = 360_000;

export const browserUploadDeps = (): UploadDeps => ({
  xhr: () => new XMLHttpRequest() as unknown as XhrLike,
  digest: async (b) => {
    // WebCrypto (async: off the main thread in WebKit). Missing outside a secure context or in a very old browser: a clear error, never a guess
    if (typeof crypto === "undefined" || !crypto.subtle) throw new CryptoUnavailable();
    return Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", await b.arrayBuffer())), (x) => x.toString(16).padStart(2, "0")).join("");
  },
  head: async (b, n) => new Uint8Array(await b.slice(0, n).arrayBuffer()),
  online: () => typeof navigator === "undefined" || navigator.onLine !== false,
  hidden: () => typeof document !== "undefined" && document.visibilityState === "hidden",
  uuid: () => crypto.randomUUID().toLowerCase(),
  cancel: (idem) => { void fetch("/api/basht/files/cancel", { method: "POST", credentials: "same-origin", keepalive: true, headers: { "content-type": "application/json" }, body: JSON.stringify({ idem }) }).catch(() => {}); },
  discard: (id) => { void fetch("/api/basht/files/delete", { method: "POST", credentials: "same-origin", headers: { "content-type": "application/json" }, body: JSON.stringify({ id }) }).catch(() => {}); },
});

export class CryptoUnavailable extends Error {}
type Entry = UploadItem & { blob: Blob; sha?: string; xhr?: XhrLike; cancelled?: boolean; sawHidden?: boolean; lastProgressAt?: number;
  /** cancelled after its last byte left: the server may well store it — the answer is awaited and that copy discarded */
  discardOnAnswer?: boolean;
  /** a request with this entry's Idempotency-Key has LEFT the device at least once (even if it later failed and the entry waits in the queue again) */
  started?: boolean };
export type AddResult = { accepted: number; refused: { name: string; text: string }[]; images: File[] };

export function createUploadQueue(deps: UploadDeps) {
  const set = deps.setTimer ?? ((f: () => void, ms: number) => setTimeout(f, ms));
  const clear = deps.clearTimer ?? ((t: unknown) => clearTimeout(t as ReturnType<typeof setTimeout>));
  const now = deps.now ?? Date.now;
  let entries: Entry[] = [];
  let items: UploadItem[] = [];
  let summary: QueueSummary = { count: 0, bytes: 0, busy: false, blocked: false, ready: 0, version: 0 };
  let running: Entry | null = null;
  let progressTimer: unknown = null;
  let stallTimer: unknown = null;
  const subs = new Set<() => void>();

  const view = (e: Entry): UploadItem => ({ key: e.key, name: e.name, size: e.size, kind: e.kind, idem: e.idem, phase: e.phase, loaded: e.loaded, error: e.error, file: e.file, extract: e.extract, ...(e.locked ? { locked: true } : {}) });
  const emit = (coarse = true) => {
    items = entries.map(view);
    if (coarse) {
      const busy = entries.some((e) => e.phase === "hashing" || e.phase === "queued" || e.phase === "uploading" || e.phase === "extracting");
      const blocked = entries.some((e) => e.phase === "failed" || e.phase === "paused");
      summary = { count: entries.length, bytes: entries.reduce((n, e) => n + e.size, 0), busy, blocked, ready: entries.filter((e) => e.phase === "ready").length, version: summary.version + 1 };
    }
    subs.forEach((f) => f());
  };
  const progressSoon = () => { if (progressTimer === null) progressTimer = set(() => { progressTimer = null; emit(false); }, PROGRESS_MS); };
  const fail = (e: Entry, code: UploadCode | PrecheckCode, retryAfter?: number | null, reason?: string | null) => {
    e.phase = "failed";
    e.error = { code, text: isUploadCode(code) ? uploadErrorText(code, retryAfter, reason) : precheckText(code as PrecheckCode), retryable: isUploadCode(code) && RETRYABLE.has(code) };
  };
  const pause = (e: Entry) => { e.phase = "paused"; e.error = { code: "network", text: "توقّف الرفع (انقطع الاتصال أو أُغلق التطبيق).", retryable: true }; };

  const watchStall = () => {
    clear(stallTimer);
    stallTimer = set(() => {
      const e = running;
      if (!e || e.phase !== "uploading") return;
      if (!deps.hidden() && now() - (e.lastProgressAt ?? now()) >= STALL_MS) { e.sawHidden = true; e.xhr?.abort(); return; }
      watchStall();
    }, 5_000);
  };

  const pump = () => {
    if (running) return;
    const next = entries.find((e) => e.phase === "queued");
    if (!next) return;
    running = next;
    void start(next).finally(() => { running = null; clear(stallTimer); pump(); });
  };

  async function start(e: Entry): Promise<void> {
    if (!e.sha) {
      e.phase = "hashing"; emit(); // «يجهّز…»: the sha256 the server checks the bytes against
      try { e.sha = await deps.digest(e.blob); }
      catch (x) { fail(e, x instanceof CryptoUnavailable ? "crypto_unavailable" : "corrupt"); emit(); return; }
      if (e.cancelled) return;
    }
    if (!deps.online()) { pause(e); emit(); return; }
    await new Promise<void>((resolve) => {
      const x = deps.xhr();
      e.xhr = x; e.started = true; e.phase = "uploading"; e.loaded = 0; e.error = null; e.sawHidden = deps.hidden(); e.lastProgressAt = now();
      emit();
      x.open("POST", deps.endpoint ?? "/api/basht/files");
      x.setRequestHeader("Content-Type", "application/octet-stream");
      x.setRequestHeader("Idempotency-Key", e.idem);
      x.setRequestHeader("X-File-Name", encodeFileName(e.name));
      x.setRequestHeader("X-Content-Sha256", e.sha!);
      x.timeout = XHR_TIMEOUT_MS;
      x.upload.onprogress = (p) => {
        e.loaded = Math.min(p.loaded, e.size); e.lastProgressAt = now();
        if (deps.hidden()) e.sawHidden = true;
        if (e.loaded >= e.size && e.phase === "uploading") { e.phase = "extracting"; emit(); } else progressSoon();
      };
      x.upload.onload = () => { if (e.phase === "uploading") { e.loaded = e.size; e.phase = "extracting"; emit(); } };
      const done = () => { e.xhr = undefined; resolve(); };
      x.onload = () => {
        if (e.discardOnAnswer) { // «إلغاء» after the last byte: the server's copy (if it kept one) is deleted, nothing is shown
          try { const a = parseUploadAnswer(JSON.parse(x.responseText)); if ((x.status === 201 || x.status === 200) && a && deps.discard) deps.discard(a.file.id); } catch { /* nothing kept */ }
          done(); return;
        }
        let body: unknown = null;
        try { body = x.responseText ? JSON.parse(x.responseText) : null; } catch { /* not JSON */ }
        if (x.status === 201 || x.status === 200) {
          const a = parseUploadAnswer(body);
          if (a) { e.phase = "ready"; e.file = a.file; e.extract = a.extract; e.loaded = e.size; e.error = null; }
          else fail(e, "unavailable");
        } else {
          const b = (body && typeof body === "object" ? body : {}) as { error?: unknown; retryAfter?: unknown; reason?: unknown };
          const code = isUploadCode(b.error) ? b.error : x.status === 401 ? "unauthorized" : x.status === 413 ? "too_large" : x.status === 429 ? "rate_limited" : "unavailable";
          const ra = typeof b.retryAfter === "number" ? b.retryAfter : Number(x.getResponseHeader("retry-after")) || null;
          fail(e, code, ra, typeof b.reason === "string" ? b.reason : null);
        }
        emit(); done();
      };
      x.onerror = () => { if (e.discardOnAnswer) { done(); return; } if (!deps.online() || deps.hidden() || e.sawHidden) pause(e); else fail(e, "network"); emit(); done(); };
      x.ontimeout = () => { if (!e.discardOnAnswer) { fail(e, "timeout"); emit(); } done(); };
      x.onabort = () => { if (!e.cancelled) { pause(e); emit(); } done(); };
      watchStall();
      x.send(e.blob);
    });
  }

  /** The checks and the queueing of one addition (run one at a time: see `add`). */
  async function addNow(files: File[], opts: { limits?: FileLimits; office: boolean }, ep: number): Promise<AddResult> {
    const limits = opts.limits ?? FILE_DEFAULTS;
    const out: AddResult = { accepted: 0, refused: [], images: [] };
    let count = entries.length, bytes = entries.reduce((n, e) => n + e.size, 0);
    for (const f of files) {
      if (ep !== epoch) break;                                  // disposed while waiting: nothing more is added
      const v = kindByName(f.name, f.type);
      if ("image" in v) { out.images.push(f); continue; }
      const refuse = (code: PrecheckCode | UploadCode) => out.refused.push({ name: f.name, text: isUploadCode(code) ? uploadErrorText(code) : precheckText(code as PrecheckCode, limits) });
      if ("refuse" in v) { refuse(v.refuse); continue; }
      if (!opts.office && (v.kind === "docx" || v.kind === "xlsx" || v.kind === "pptx" || v.kind === "xls")) { refuse("office_unavailable"); continue; }
      if (f.size <= 0) { refuse("empty"); continue; }
      if (f.size > limits.maxFileBytes) { refuse("too_large"); continue; }
      if (count + 1 > limits.maxFiles) { refuse("too_many"); continue; }
      if (bytes + f.size > limits.maxTotalBytes) { refuse("total_too_large"); continue; }
      let head: Uint8Array;
      try { head = await deps.head(f, 65536); } catch { refuse("corrupt"); continue; }
      if (ep !== epoch) break;                                  // disposed during the read of the header
      const bad = sniff(v.kind, head, f.size <= 65536);
      if (bad) { refuse(bad); continue; }
      count++; bytes += f.size;
      entries = [...entries, { key: deps.uuid(), name: f.name, size: f.size, kind: v.kind, idem: deps.uuid(), phase: "queued", loaded: 0, error: null, file: null, extract: null, blob: f }];
      out.accepted++;
    }
    if (out.accepted) { emit(); pump(); }
    return out;
  }
  let addChain: Promise<unknown> = Promise.resolve();
  /** Bumped by dispose(): an addition that was started before it never appends or uploads anything afterwards (Codex P2). */
  let epoch = 0;

  return {
    getSnapshot: () => items,
    summary: () => summary,
    subscribe(f: () => void) { subs.add(f); return () => { subs.delete(f); }; },
    /**
     * Takes picked files: documents are checked and queued; images are handed back (the photo path prepares them); refusals come back
     * with their Arabic reason (nothing is queued for them). `office: false` = the extractor is not available: Office files are refused
     * here with `office_unavailable` (the caller keeps them on the device instead).
     */
    /** Two additions that overlap (a second drop while the first one's headers are being read) would both count from the same snapshot and
     *  together pass the limits: they are SERIALIZED — each starts after the previous one has appended its entries (Codex P2). */
    add(files: File[], opts: { limits?: FileLimits; office: boolean }): Promise<AddResult> {
      const ep = epoch;
      const run = addChain.then(() => addNow(files, opts, ep));
      addChain = run.then(() => undefined, () => undefined);
      return run;
    },
    /** «إلغاء» (during the upload) / «إزالة» (any time): the request is aborted; a staged copy on the server is discarded (best effort). */
    remove(key: string) {
      const e = entries.find((x) => x.key === key);
      if (!e || e.locked) return; // a document of a send in flight stays until the send's outcome is known
      e.cancelled = true;
      // every byte already left: aborting would not stop the server from keeping it (it cannot tell) — wait for its answer and discard
      if (e.phase === "extracting" && e.xhr) e.discardOnAnswer = true;
      else e.xhr?.abort();
      if (e.file && deps.discard) deps.discard(e.file.id);
      // a request that left (or may have left) the device: the server is told by KEY, whatever the abort did on the way
      if (deps.cancel && (e.started || e.phase === "uploading" || e.phase === "extracting" || e.phase === "paused" || e.phase === "failed")) deps.cancel(e.idem);
      entries = entries.filter((x) => x !== e);
      emit(); pump();
    },
    /** «إعادة المحاولة» / «أكمل الرفع»: the same file again with the SAME idempotency key. */
    retry(key: string) {
      const e = entries.find((x) => x.key === key);
      if (!e || (e.phase !== "failed" && e.phase !== "paused")) return;
      e.phase = "queued"; e.error = null; e.loaded = 0;
      emit(); pump();
    },
    /** Every paused upload again (coming back online / to the page with «أكمل الرفع»). */
    resumeAll() { let any = false; for (const e of entries) if (e.phase === "paused") { e.phase = "queued"; e.error = null; e.loaded = 0; any = true; } if (any) { emit(); pump(); } },
    /** The device went offline: the upload under way is stopped gently and waits for «أكمل الرفع» (iOS would cut it anyway). */
    pauseAll() { const e = running; if (e && (e.phase === "uploading" || e.phase === "extracting")) { e.sawHidden = true; e.xhr?.abort(); } },
    /** The page went to the background: an upload under way may be cut by the system; remember it (its error then reads as a pause). */
    noteHidden() { if (running) running.sawHidden = true; },
    /** The documents ready to go with the next message. */
    ready(): SentFile[] { return entries.filter((e) => e.phase === "ready" && e.file).map((e) => ({ id: e.file!.id, name: e.file!.name || e.name, kind: e.file!.kind, size: e.file!.size, extract: e.extract })); },
    /** The documents of a send under way: they cannot be removed (and so never deleted on the server) until `unlock` (refused) or `handOff` (accepted). */
    lock(ids: string[]) { const s = new Set(ids); for (const e of entries) if (e.file && s.has(e.file.id)) e.locked = true; emit(); },
    unlock(ids: string[]) { const s = new Set(ids); for (const e of entries) if (e.file && s.has(e.file.id)) e.locked = false; emit(); },
    /** After BASHT accepted the message: those documents now belong to it (they leave the composer, nothing is deleted). */
    handOff(ids: string[]) { const gone = new Set(ids); entries = entries.filter((e) => !(e.file && gone.has(e.file.id))); emit(); },
    /** A send refused because a staged id is no longer usable (expired / not found): upload those again (a new key: a new staged copy). */
    restage(ids: string[]) {
      const again = new Set(ids);
      for (const e of entries) if (e.file && again.has(e.file.id)) { e.file = null; e.extract = null; e.phase = "queued"; e.idem = deps.uuid(); e.loaded = 0; e.error = null; }
      emit(); pump();
    },
    dispose() { epoch++; for (const e of entries) { e.cancelled = true; e.xhr?.abort(); } entries = []; clear(progressTimer); clear(stallTimer); progressTimer = null; emit(); },
  };
}
export type UploadQueue = ReturnType<typeof createUploadQueue>;

/** One queue per conversation (a document picked in one conversation never follows the owner into another). Module scope: an upload
 *  keeps going while the owner switches conversations or screens. */
const queues = new Map<string, UploadQueue>();
let depsFactory: () => UploadDeps = browserUploadDeps;
export const uploadQueueFor = (conv: string): UploadQueue => {
  let q = queues.get(conv);
  if (!q) { q = createUploadQueue(depsFactory()); queues.set(conv, q); }
  return q;
};
/** Sign-out / tests: every queue is stopped and forgotten. */
export function resetUploadQueues(make?: () => UploadDeps) { for (const q of queues.values()) q.dispose(); queues.clear(); if (make) depsFactory = make; }
