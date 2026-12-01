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
import { fileBodyHash } from "./service-signature";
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
export const UPLOAD_TIMEOUT_MS = 120_000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const SHA = /^[0-9a-f]{64}$/;
const TID = /^(?:legacy|[0-9a-f]{32})$/;

const HEADERS = { "Cache-Control": "no-store", "Content-Type": "application/json; charset=utf-8", "X-Content-Type-Options": "nosniff" } as const;
const json = (body: unknown, status = 200, extra: Record<string, string> = {}) => new Response(JSON.stringify(body), { status, headers: { ...HEADERS, ...extra } });
const err = (code: string, status: number, extra: Record<string, unknown> = {}, headers: Record<string, string> = {}) => json({ error: code, ...extra }, status, headers);
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});

/** The status each upload refusal of the closed list (CONTRACT §2.2) reaches the browser with. */
export const UPLOAD_STATUS: Record<string, number> = {
  unsupported_type: 415, empty: 400, too_large: 413, macro_rejected: 422, encrypted: 422, corrupt: 422, unsafe: 422, busy: 503, quota: 429,
  storage: 503, rate_limited: 429, engine_unavailable: 503, files_unavailable: 404, bad_request: 400, hash_mismatch: 400,
};
/** List/delete/download refusals the browser may see as they are. */
const OTHER_CODES: Record<string, number> = { not_found: 404, gone: 410, bad_request: 400, rate_limited: 429, owner_session_required: 403, files_unavailable: 404 };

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
const retryAfterOf = (d: Record<string, unknown>): number | null => {
  const v = d.retry_after ?? d.retryAfter;
  return typeof v === "number" && Number.isFinite(v) && v > 0 ? Math.min(3600, Math.ceil(v)) : null;
};

async function upload(req: Request, ctx: FilesCtx): Promise<Response> {
  const type = (req.headers.get("content-type") ?? "").split(";")[0].trim().toLowerCase();
  if (type !== "application/octet-stream") return err("bad_request", 400);
  const lenRaw = req.headers.get("content-length");
  if (lenRaw === null || !/^\d{1,10}$/.test(lenRaw)) return err("bad_request", 411);
  const size = Number(lenRaw);
  if (size === 0) return err("empty", 400);
  if (size > MAX_UPLOAD_BYTES) return err("too_large", 413);
  const idem = (req.headers.get("idempotency-key") ?? "").toLowerCase();
  const nameHeader = req.headers.get("x-file-name") ?? "";
  const sha = (req.headers.get("x-content-sha256") ?? "").toLowerCase();
  if (!UUID.test(idem) || !SHA.test(sha) || decodeFileName(nameHeader) === null) return err("bad_request", 400);
  if (!req.body) return err("empty", 400);
  if (uploading >= MAX_CONCURRENT_UPLOADS) return err("rate_limited", 429, { retryAfter: 5 }, { "Retry-After": "5" });

  uploading++;
  // the bytes pass through as they arrive: counted and hashed on the way. Too many bytes, too few, or another hash than the one the
  // browser declared (and the signature binds) and the upstream body is ERRORED before it ends: the API never sees a complete file.
  let total = 0;
  let broken: "too_large" | "hash_mismatch" | null = null;
  const hash = createHash("sha256");
  const meter = new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      total += chunk.byteLength;
      if (total > size) { broken = "too_large"; controller.error(new Error("body longer than declared")); return; }
      hash.update(chunk);
      controller.enqueue(chunk);
    },
    flush(controller) {
      if (total !== size || hash.digest("hex") !== sha) { broken = "hash_mismatch"; controller.error(new Error("body does not match its declaration")); }
    },
  });
  try {
    const r = await (ctx.deps.uploadBackend ?? realUpload)({
      path: API, body: req.body.pipeThrough(meter), size, bodyHash: fileBodyHash({ sha256: sha, size, idem, name: nameHeader }),
      headers: { "idempotency-key": idem, "x-file-name": nameHeader, "x-content-sha256": sha },
      account: ctx.account, timeoutMs: UPLOAD_TIMEOUT_MS, maxBytes: 16 * 1024, signal: ctx.signal, env: ctx.deps.env, fetchImpl: ctx.deps.fetchImpl, now: ctx.deps.now,
    });
    if (broken) return err(broken, broken === "too_large" ? 413 : 400);
    if (ctx.signal?.aborted) return err("bad_request", 400); // the browser went away: nobody reads this answer
    if (r.kind === "ok" && (r.status === 200 || r.status === 201)) {
      const j = obj(r.json);
      const file = parseServerFile(j.file ?? j);
      if (!file) return err("unavailable", 502);
      return json({ file, extract: parseExtractWire(j.extract ?? obj(j.file).extract) }, 201);
    }
    if (r.kind === "ok") {
      const j = obj(r.json), d = obj(j.detail);
      const code = typeof d.code === "string" ? d.code : typeof j.error === "string" ? j.error : "";
      if (r.status === 404 && (!code || code === "not_found" || code === "files_unavailable")) { shut(ctx); return err("files_unavailable", 404); }
      if (isUploadCode(code) && UPLOAD_STATUS[code]) {
        const ra = retryAfterOf(d);
        return err(code, UPLOAD_STATUS[code], ra ? { retryAfter: ra } : {}, ra ? { "Retry-After": String(ra) } : {});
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
  name = name.replace(/[\p{Cc}\p{Cf}/\\]/gu, "").trim().slice(0, 120) || "file";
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
    if (r.status === 410) return err("gone", 410);
    if (r.status === 413) return err("too_large", 413);
    if (r.status === 429) return err("rate_limited", 429);
  }
  return err("unavailable", 503);
}

// ── list / delete ────────────────────────────────────────────────────────────────────────────────────────────────────────────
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
  const known = (rest === "" && req.method === "POST") || ((rest === "list" || rest === "delete") && req.method === "POST") || (UUID.test(rest) && req.method === "GET");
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
    if (d.q !== undefined) { const q = typeof d.q === "string" ? d.q.trim() : ""; if (q.length > 100) return err("bad_request", 400); if (q) body.q = q; }
    if (d.thread !== undefined) { if (typeof d.thread !== "string" || !TID.test(d.thread)) return err("bad_request", 400); body.thread = d.thread; }
    if (d.before !== undefined) { if (typeof d.before !== "string" || !LIST_CURSOR.test(d.before)) return err("bad_request", 400); body.before = d.before; }
    const limit = d.limit === undefined ? 30 : d.limit;
    if (typeof limit !== "number" || !Number.isSafeInteger(limit) || limit < 1 || limit > 50) return err("bad_request", 400);
    body.limit = limit;
    return relay(ctx, "list", body, (j) => parseLibraryPage(j));
  }
  if (rest === "delete") {
    const d = await ctx.readJsonCapped(req, 1024);
    if (!d || !isFileId(d.id)) return err("bad_request", 400);
    return relay(ctx, "delete", { id: d.id }, (j) => ({ deleted: j.deleted !== false }));
  }
  return download(rest, ctx);
}
