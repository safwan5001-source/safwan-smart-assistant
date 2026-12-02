import "server-only";
/**
 * /api/basht/files* — B7 documents to BASHT and the owner's files library, behind the SAME owner door as the rest of /api/basht
 * (handleBashtChat: owner session, same-origin writes; uploads have their OWN rate limit, lists/downloads the read budget).
 *
 *   POST files          raw body (application/octet-stream), headers Content-Length · Idempotency-Key · X-File-Name · X-Content-Sha256
 *                       → streamed to the API (never buffered whole), byte-counted and hashed on the way; 201 { file, extract }
 *   GET  files/<id>     the stored document, streamed back as an attachment (no-store, nosniff, CSP sandbox)
 *   POST files/list     { direction?, kind?, q?, thread?, before?, limit? } → { items, next }   (names only, never content)
 *   POST files/delete   { id } → { deleted }
 *
 * Gated: every route answers 404 `files_unavailable` unless the API's status says `files_v1` (BASHT_FILES on AND the engine offers it;
 * read here at most every 30 s) — so an upload never starts streaming into a door that is shut. Nothing here logs: no name, no size, no
 * content, no id. The browser never names a path: ids are UUIDs, everything upstream is a fixed /internal/v1 route.
 */
import { createHash } from "node:crypto";
import { downloadBackend as realDownload, uploadBackend as realUpload } from "./backend";
import type { Deps } from "./basht-chat";
import { b7Caps, parseEngineStatus } from "@/lib/engine-status";
import { decodeFileName, FILE_DEFAULTS, isFileId, isFileKind, isUploadCode, KIND_MIME, LIST_CURSOR, parseExtractWire, parseLibraryPage, parseServerFile } from "@/lib/basht-files";

const API = "/internal/v1/basht/files";
/** The raw ceiling of one document (CONTRACT §1); the BFF refuses anything declared larger before reading a byte. */
export const MAX_UPLOAD_BYTES = FILE_DEFAULTS.maxFileBytes;
/** A document BASHT made (direction out) may be a little larger than an upload; downloads are capped here. */
export const MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024;
/** Uploads streaming through THIS process at once (memory/sockets bound, independent of the per-owner rate limit). */
export const MAX_CONCURRENT_UPLOADS = 3;
/** The API waits up to 120 s for the body and then up to 180 s for the engine (slot wait 15 s + extraction/OCR 130 s + PDF pre-check 20 s): 300 s in
 *  all, so the BFF must allow MORE (330 s): a deadline below the API's own would cut an upload the engine is still committing. */
export const UPLOAD_TIMEOUT_MS = 330_000;
/** How long an unwanted rest of a body is drained (read and dropped) before the early answer goes back. */
const DRAIN_MS = 60_000;
/** The header the BROWSER declares the file's sha256 in (WebCrypto); the BFF passes it to the API as the signed x-svc-content-sha256. */
export const BROWSER_SHA_HEADER = "x-content-sha256";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const SHA = /^[0-9a-f]{64}$/;
const TID = /^(?:legacy|[0-9a-f]{32})$/;

const HEADERS = { "Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8", "X-Content-Type-Options": "nosniff" } as const;
const json = (body: unknown, status = 200, extra: Record<string, string> = {}) => new Response(JSON.stringify(body), { status, headers: { ...HEADERS, ...extra } });
const err = (code: string, status: number, extra: Record<string, unknown> = {}, headers: Record<string, string> = {}) => json({ error: code, ...extra }, status, headers);
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});

/** The status each upload refusal of the closed list (CONTRACT §2.2) reaches the browser with. */
export const UPLOAD_STATUS: Record<string, number> = {
  unsupported_type: 415, empty: 400, too_large: 413, macro_rejected: 422, encrypted: 422, corrupt: 422, unsafe: 422, busy: 429, quota: 429,
  storage: 507, rate_limited: 429, engine_unavailable: 503, files_unavailable: 404, bad_request: 400, length_required: 411, digest_mismatch: 400,
  length_mismatch: 400, bad_name: 400, ambiguous_length: 400, incomplete: 400, request_timeout: 408, conflict: 409, basht_unavailable: 503,
};
/** `reason`s of an upload refusal the browser may see (the API's closed list: unsupported_type's kind of content, conflict's deleted…). */
const UPLOAD_REASONS = new Set(["image", "archive", "markup", "binary", "legacy_office", "mismatch", "deleted", "file_too_large", "bad_idempotency_key", "bad_name",
  // the engine's definite refusals, passed on by the API as such (never retried as they are)
  "digest_mismatch", "incomplete", "idem_reused"]);
/** List/delete/download refusals the browser may see as they are. */
const OTHER_CODES: Record<string, number> = { not_found: 404, gone: 404, bad_request: 400, rate_limited: 429, owner_session_required: 403, files_unavailable: 404 };

export type FilesDeps = Deps & { fetchImpl?: typeof fetch; uploadBackend?: typeof realUpload; downloadBackend?: typeof realDownload };
export type FilesCtx = { deps: FilesDeps; account: string | null; readJsonCapped: (req: Request, max: number) => Promise<Record<string, unknown> | undefined>; signal?: AbortSignal };

// ── capability gate ──────────────────────────────────────────────────────────────────────────────────────────────────────────
let cap: { on: boolean; at: number } | null = null;
let inflight: Promise<boolean> | null = null;
export const resetFilesState = () => { cap = null; inflight = null; uploading = 0; };
const CAP_ON_MS = 30_000, CAP_OFF_MS = 10_000;
async function filesOn(ctx: FilesCtx): Promise<boolean> {
  const now = ctx.deps.now();
  if (cap && now - cap.at < (cap.on ? CAP_ON_MS : CAP_OFF_MS)) return cap.on;
  inflight ??= (async () => {
    try {
      const r = await ctx.deps.callBackend({ path: "/internal/v1/basht/engine-status", method: "GET", env: ctx.deps.env, timeoutMs: 8_000, ...(ctx.account ? { account: ctx.account } : {}) });
      const on = r.kind === "ok" && r.status === 200 && b7Caps(parseEngineStatus(r.json)).filesV1;
      cap = { on, at: ctx.deps.now() };
      return on;
    } finally { inflight = null; }
  })();
  return inflight;
}
/** The API itself said the door is shut (404 on a files route): believe it until the next status read. */
const shut = (ctx: FilesCtx) => { cap = { on: false, at: ctx.deps.now() }; };

// ── upload ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
let uploading = 0;
/** Seconds to wait: the API's `retry_after_ms` (milliseconds), else `retry_after` / `retryAfter` (seconds). */
const retryAfterOf = (d: Record<string, unknown>): number | null => {
  const ms = d.retry_after_ms;
  const v = typeof ms === "number" ? ms / 1000 : d.retry_after ?? d.retryAfter;
  return typeof v === "number" && Number.isFinite(v) && v > 0 ? Math.min(3600, Math.ceil(v)) : null;
};

async function upload(req: Request, ctx: FilesCtx): Promise<Response> {
  const type = (req.headers.get("content-type") ?? "").split(";")[0].trim().toLowerCase();
  if (type !== "application/octet-stream") return err("bad_request", 400);
  const lenRaw = req.headers.get("content-length");
  if (lenRaw === null || !/^\d{1,10}$/.test(lenRaw)) return err("length_required", 411);
  const size = Number(lenRaw);
  if (size === 0) return err("empty", 400);
  if (size > MAX_UPLOAD_BYTES) return err("too_large", 413);
  const idem = (req.headers.get("idempotency-key") ?? "").toLowerCase();
  const nameHeader = req.headers.get("x-file-name") ?? "";
  const sha = (req.headers.get(BROWSER_SHA_HEADER) ?? "").toLowerCase();
  if (!UUID.test(idem) || !SHA.test(sha)) return err("bad_request", 400);
  if (decodeFileName(nameHeader) === null) return err("bad_name", 400);
  if (!req.body) return err("empty", 400);
  if (uploading >= MAX_CONCURRENT_UPLOADS) return err("busy", 429, { retryAfter: 5 }, { "Retry-After": "5" });

  uploading++;
  // The bytes pass through as they arrive, counted and hashed on the way (the API checks them against the signed sha256 again and holds
  // its last chunk back from the engine). Too many bytes, too few, or another hash than the declared one and the upstream body is ERRORED
  // before it ends: the API never sees a complete file. Our own reader is kept, so a body the API did not want (it may answer EARLY: a
  // retry, a refusal, busy) is drained here — read and dropped, never kept — and the browser then gets that answer cleanly.
  const reader = req.body.getReader();
  let total = 0;
  let broken: "length_mismatch" | "digest_mismatch" | null = null;
  const hash = createHash("sha256");
  const body = new ReadableStream<Uint8Array>({
    async pull(controller) {
      try {
        const { done, value } = await reader.read();
        if (done) {
          if (total !== size) { broken = "length_mismatch"; controller.error(new Error("body shorter than declared")); return; }
          if (hash.digest("hex") !== sha) { broken = "digest_mismatch"; controller.error(new Error("body does not match its declared hash")); return; }
          controller.close(); return;
        }
        total += value.byteLength;
        if (total > size) { broken = "length_mismatch"; controller.error(new Error("body longer than declared")); return; }
        hash.update(value);
        controller.enqueue(value);
      } catch (e) { controller.error(e); }
    },
    cancel() { /* the upstream call stopped reading (an early answer): the rest is drained below */ },
  });
  const drain = async () => {
    const until = Date.now() + DRAIN_MS;
    // every read is raced against the time that is left: a browser that stalls without closing must not hold the answer (and the upload slot)
    // past DRAIN_MS (Codex P2); on expiry the reader is cancelled below, which ends the pending read
    const timedOut = Symbol("drain-deadline");
    try {
      for (let seen = total; seen <= size;) {
        const left = until - Date.now();
        if (left <= 0) break;
        let timer: ReturnType<typeof setTimeout> | undefined;
        const r = await Promise.race([reader.read(), new Promise<typeof timedOut>((res) => { timer = setTimeout(() => res(timedOut), left); })]).finally(() => clearTimeout(timer));
        if (r === timedOut || r.done) break;
        seen += r.value.byteLength;
      }
    }
    catch { /* the browser went away */ }
    finally { await reader.cancel().catch(() => {}); }
  };
  try {
    const r = await (ctx.deps.uploadBackend ?? realUpload)({
      path: API, body, size, contentSha256: sha, headers: { "idempotency-key": idem, "x-file-name": nameHeader },
      account: ctx.account, timeoutMs: UPLOAD_TIMEOUT_MS, maxBytes: 16 * 1024, signal: ctx.signal, env: ctx.deps.env, fetchImpl: ctx.deps.fetchImpl, now: ctx.deps.now,
    });
    if (ctx.signal?.aborted) {
      // The browser went away (a cancel, a lost connection) — but when every byte had already reached the API, the file IS stored and nobody will ever read
      // this answer: it would sit in the library until it expires. A cancelled upload keeps nothing, so it is deleted here (best effort; never a retry of a
      // file that already existed: that one belongs to an earlier answer).
      if (r.kind === "ok" && (r.status === 200 || r.status === 201)) {
        const j = obj(r.json), file = parseServerFile(j.file ?? j);
        if (file && j.existing !== true) await discardOrphan(ctx, file.id);
      }
      return err("incomplete", 400);
    }
    if (broken) { await drain(); return err(broken, broken === "length_mismatch" && total > size ? 413 : 400); }
    if (r.kind === "ok" && (r.status === 200 || r.status === 201)) {
      await drain(); // (a retry of a stored file is answered before its body is read)
      const j = obj(r.json);
      const file = parseServerFile(j.file ?? j);
      if (!file) return err("unavailable", 502);
      return json({ file, extract: parseExtractWire(j.extract ?? obj(j.file).extract), ...(j.existing === true ? { existing: true } : {}) }, r.status === 200 ? 200 : 201);
    }
    await drain();
    if (r.kind === "ok") {
      const j = obj(r.json), d = obj(j.detail);
      const code = typeof d.code === "string" ? d.code : typeof j.error === "string" ? j.error : "";
      if (r.status === 404 && (!code || code === "not_found" || code === "files_unavailable")) { shut(ctx); return err("files_unavailable", 404); }
      const reason = typeof d.reason === "string" && UPLOAD_REASONS.has(d.reason) ? d.reason : null;
      if (isUploadCode(code) && UPLOAD_STATUS[code]) {
        const ra = retryAfterOf(d);
        return err(code, UPLOAD_STATUS[code], { ...(ra ? { retryAfter: ra } : {}), ...(reason ? { reason } : {}) }, ra ? { "Retry-After": String(ra) } : {});
      }
      if (r.status === 413) return err("too_large", 413);
      if (r.status === 429) return err("rate_limited", 429);
      if (r.status === 400 || r.status === 422) return err("bad_request", 400);
      return err("unavailable", 503);
    }
    if (r.kind === "rejected" && r.status === 403) return err("owner_session_required", 403);
    if (r.kind === "unavailable" && r.status === 429) return err("rate_limited", 429);
    return err("unavailable", 503);
  } finally { uploading--; }
}

// ── download ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
const SERVE_TYPES = new Set([...Object.values(KIND_MIME), "text/plain", "application/octet-stream"]);
const TEXT_TYPES = new Set(["text/plain", "text/markdown", "text/csv", "application/json"]);
/** `attachment; filename="<ascii>"; filename*=UTF-8''<pct>` from an upstream disposition (its UTF-8 name only, re-encoded strictly). */
export function dispositionOf(upstream: string | null): string {
  let name = "file";
  const star = /filename\*=UTF-8''([^;\s]+)/i.exec(upstream ?? "")?.[1];
  if (star) { try { name = decodeURIComponent(star); } catch { /* keep "file" */ } }
  name = name.replace(/[\p{Cc}\p{Cf}/\\]/gu, "").trim(); name = Array.from(name).slice(0, 120).join("") || "file"; // by code points: a surrogate pair is never split (encodeURIComponent would throw)
  const ascii = name.normalize("NFKD").replace(/[^\x20-\x7e]/g, "_").replace(/["\\%;]/g, "_") || "file";
  return `attachment; filename="${ascii}"; filename*=UTF-8''${encodeURIComponent(name).replace(/['()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase())}`;
}
async function download(id: string, ctx: FilesCtx): Promise<Response> {
  const r = await (ctx.deps.downloadBackend ?? realDownload)({ path: `${API}/${id}`, account: ctx.account, signal: ctx.signal, maxBytes: MAX_DOWNLOAD_BYTES,
    env: ctx.deps.env, fetchImpl: ctx.deps.fetchImpl, now: ctx.deps.now });
  if (r.kind === "stream") {
    if (!SERVE_TYPES.has(r.contentType)) { await r.body.cancel().catch(() => {}); return err("unsupported", 415); }
    return new Response(r.body, { status: 200, headers: {
      "Content-Type": TEXT_TYPES.has(r.contentType) ? `${r.contentType}; charset=utf-8` : r.contentType,
      ...(r.length !== null ? { "Content-Length": String(r.length) } : {}),
      "Content-Disposition": dispositionOf(r.disposition),
      "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "no-store",
      "Cross-Origin-Resource-Policy": "same-origin",
    } });
  }
  if (r.kind === "error") {
    if (r.status === 404 && r.code === "files_unavailable") { shut(ctx); return err("files_unavailable", 404); }
    const s = OTHER_CODES[r.code];
    if (s) return err(r.code, s);
    if (r.status === 404) return err("not_found", 404);
    if (r.status === 413) return err("too_large", 413);
    if (r.status === 429) return err("rate_limited", 429);
  }
  return err("unavailable", 503);
}

// ── list / delete ────────────────────────────────────────────────────────────────────────────────────────────────────────────
/** Delete a file the API stored for an upload whose browser is gone. NOT the browser's (aborted) signal: that would cancel this very call. */
async function discardOrphan(ctx: FilesCtx, id: string): Promise<void> {
  try {
    await ctx.deps.callBackend({ path: `${API}/delete`, method: "POST", body: { id }, account: ctx.account, env: ctx.deps.env, timeoutMs: 20_000, maxBytes: 16 * 1024 });
  } catch { /* the file then expires on its own (24 h) */ }
}
async function relay(ctx: FilesCtx, p: string, body: unknown, pick: (j: Record<string, unknown>) => unknown, timeoutMs = 20_000): Promise<Response> {
  const r = await ctx.deps.callBackend({ path: `${API}/${p}`, method: "POST", body, account: ctx.account, env: ctx.deps.env, timeoutMs, maxBytes: 256 * 1024, ...(ctx.signal ? { signal: ctx.signal } : {}) });
  if (r.kind === "ok" && r.status === 200) return json(pick(obj(r.json)));
  if (r.kind === "ok") {
    const code = String(obj(obj(r.json).detail).code ?? "");
    if (r.status === 404 && (!code || code === "files_unavailable")) { shut(ctx); return err("files_unavailable", 404); }
    if (OTHER_CODES[code]) return err(code, OTHER_CODES[code]);
    if (r.status === 404) return err("not_found", 404);
    if (r.status === 400 || r.status === 422) return err("bad_request", 400);
  }
  if (r.kind === "rejected" && r.status === 403) return err("owner_session_required", 403);
  if (r.kind === "unavailable" && r.status === 429) return err("rate_limited", 429);
  return err("unavailable", 503);
}

/** Returns a Response for a `files` route, or null when `route` is not one. */
export async function handleBashtFiles(req: Request, route: string, ctx: FilesCtx): Promise<Response | null> {
  if (route !== "files" && !route.startsWith("files/")) return null;
  const rest = route === "files" ? "" : route.slice("files/".length);
  const known = (rest === "" && req.method === "POST") || ((rest === "list" || rest === "delete" || rest === "cancel") && req.method === "POST") || (UUID.test(rest) && req.method === "GET");
  if (!known) return err("not_found", 404);
  if (!(await filesOn(ctx))) {
    if (rest === "" && req.body) await req.body.cancel().catch(() => {}); // a shut door never reads the upload
    return err("files_unavailable", 404);
  }
  if (rest === "") return upload(req, ctx);
  if (rest === "list") {
    const d = await ctx.readJsonCapped(req, 4096);
    if (!d) return err("bad_request", 400);
    const body: Record<string, unknown> = {};
    if (d.direction !== undefined) { if (d.direction !== "in" && d.direction !== "out") return err("bad_request", 400); body.direction = d.direction; }
    if (d.kind !== undefined) { if (!isFileKind(d.kind)) return err("bad_request", 400); body.kind = d.kind; }
    if (d.kinds !== undefined) {
      if (!Array.isArray(d.kinds) || d.kinds.length < 1 || d.kinds.length > 8 || !d.kinds.every(isFileKind)) return err("bad_request", 400);
      body.kinds = [...new Set(d.kinds as string[])];
    }
    if (d.q !== undefined) { const q = typeof d.q === "string" ? d.q.trim() : ""; if (q.length > 100) return err("bad_request", 400); if (q) body.q = q; }
    if (d.thread !== undefined) { if (typeof d.thread !== "string" || !TID.test(d.thread)) return err("bad_request", 400); body.thread = d.thread; }
    if (d.before !== undefined) { if (typeof d.before !== "string" || !LIST_CURSOR.test(d.before)) return err("bad_request", 400); body.before = d.before; }
    if (d.sort !== undefined) { if (d.sort !== "new" && d.sort !== "old" && d.sort !== "name" && d.sort !== "size") return err("bad_request", 400); if (d.sort !== "new") body.sort = d.sort; }
    const limit = d.limit === undefined ? 30 : d.limit;
    if (typeof limit !== "number" || !Number.isSafeInteger(limit) || limit < 1 || limit > 50) return err("bad_request", 400);
    body.limit = limit;
    return relay(ctx, "list", body, (j) => parseLibraryPage(j)); // (+ the API's quota on the first page, as usedBytes / dailyBytes)
  }
  if (rest === "cancel") {
    // «إلغاء» / «إزالة» of an upload: the API deletes what that Idempotency-Key stored, or marks it so that an upload still on its way is discarded
    const d = await ctx.readJsonCapped(req, 1024);
    const idem = typeof d?.idem === "string" ? d.idem.toLowerCase() : "";
    if (!d || !UUID.test(idem)) return err("bad_request", 400);
    return relay(ctx, "cancel", { idem }, (j) => ({ cancelled: j.cancelled === true }));
  }
  if (rest === "delete") {
    const d = await ctx.readJsonCapped(req, 1024);
    if (!d || !isFileId(d.id)) return err("bad_request", 400);
    return relay(ctx, "delete", { id: d.id }, (j) => ({ deleted: j.deleted !== false, ...(j.engine_deleted === false ? { engineDeleted: false } : {}) }));
  }
  return download(rest, ctx);
}
