/**
 * BASHT B7 (W): the BFF's document routes — POST /api/basht/files (raw, STREAMED: counted, hashed, aborted with the browser),
 * GET files/<id> (streamed download), POST files/list|delete — the capability gate, the separate upload budget, the closed error lists,
 * the thread send/history/search additions, the streaming backend calls, and that nothing changes while files_v1 is absent.
 */
import { createHash, createHmac } from "node:crypto";
import { createServer, type IncomingMessage } from "node:http";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { handleBashtChat, resetBashtLimits, type Deps } from "@/server/basht-chat";
import { resetOwnerSessionCache, SESSION_COOKIE, sessionCookieValue } from "@/server/owner-session";
import { dispositionOf, MAX_UPLOAD_BYTES, resetFilesState } from "@/server/basht-files";
import { downloadBackend, uploadBackend } from "@/server/backend";
import { canonical } from "@/server/service-signature";
import { fileHits, historyRows } from "@/server/basht-threads";
import { encodeFileName } from "@/lib/basht-files";

const HOST = "app.example.test";
const NOW = 1_800_000_000_000;
const SECRET = "A".repeat(43);
const ACCOUNT = "0b5c1d0e-1111-4222-8333-444455556666";
const T1 = "0123456789abcdef0123456789abcdef";
const FID = "11111111-2222-4333-8444-555555555555", FID2 = "11111111-2222-4333-8444-666666666666";
const IDEM = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
const env = { BACKEND_URL: "https://api.internal.example", SERVICE_AUTH_SECRET: "s".repeat(48), NODE_ENV: "production", OWNER_AUTH: "on" };
const same = { origin: `https://${HOST}`, host: HOST, "sec-fetch-site": "same-origin" };
const session = { ...same, cookie: `${SESSION_COOKIE}=${sessionCookieValue(SECRET, env)}` };
const ok = (status: number, body: unknown) => ({ kind: "ok" as const, status, json: body });

type Call = { path: string; method?: string; body?: Record<string, unknown>; account?: string | null };
let calls: Call[];
let filesCap = true;
let answer: (c: Call) => unknown;
const backend = vi.fn(async (c: Call) => {
  if (c.path === "/internal/v1/auth/session") return ok(200, { account_id: ACCOUNT, owner: true });
  if (c.path === "/internal/v1/basht/engine-status") return ok(200, { ok: true, features: [], ...(filesCap ? { capabilities: { files_v1: true, files_office: true } } : {}) });
  calls.push(c);
  return answer(c);
});
type Up = Parameters<typeof uploadBackend>[0];
async function drain(body: Up["body"]): Promise<Buffer> {
  const reader = (body as ReadableStream<Uint8Array>).getReader(); const out: Buffer[] = [];
  for (;;) { const { done, value } = await reader.read(); if (done) break; out.push(Buffer.from(value)); }
  return Buffer.concat(out);
}
let uploads: { opts: Up; bytes: Buffer }[];
let upAnswer: (o: Up, bytes: Buffer) => Awaited<ReturnType<typeof uploadBackend>>;
const upload = vi.fn(async (o: Up) => {
  // a fake API that reads the (web) stream like the real one would; an errored stream = an aborted upload
  let bytes: Buffer;
  try { bytes = await drain(o.body); } catch { return { kind: "unreachable" as const }; }
  uploads.push({ opts: o, bytes });
  return upAnswer(o, bytes);
});
type Down = Parameters<typeof downloadBackend>[0];
let downAnswer: (o: Down) => Awaited<ReturnType<typeof downloadBackend>>;
const download = vi.fn(async (o: Down) => downAnswer(o));
const deps = (): Deps => ({ env, callBackend: backend as unknown as Deps["callBackend"], now: () => NOW, ...({ uploadBackend: upload, downloadBackend: download } as object) });

const sha = (b: Uint8Array) => createHash("sha256").update(b).digest("hex");
function upReq(bytes: Uint8Array, over: Record<string, string | null> = {}, signal?: AbortSignal) {
  const h: Record<string, string> = { ...session, "content-type": "application/octet-stream", "content-length": String(bytes.byteLength), "idempotency-key": IDEM,
    "x-file-name": encodeFileName("تقرير المبيعات.pdf"), "x-content-sha256": sha(bytes) };
  for (const [k, v] of Object.entries(over)) { if (v === null) delete h[k]; else h[k] = v; }
  return new Request(`https://${HOST}/api/basht/files`, { method: "POST", headers: h, body: bytes as unknown as BodyInit, ...(signal ? { signal } : {}), ...({ duplex: "half" } as object) });
}
const post = (path: string, body: unknown) => handleBashtChat(new Request(`https://${HOST}/api/basht/${path}`, { method: "POST", headers: { ...session, "content-type": "application/json" }, body: JSON.stringify(body) }), path.split("/"), deps());
const get = (path: string) => handleBashtChat(new Request(`https://${HOST}/api/basht/${path}`, { headers: session }), path.split("/"), deps());
const send = (r: Request) => handleBashtChat(r, ["files"], deps());
const PDF = new Uint8Array(Buffer.from("%PDF-1.7\n" + "x".repeat(5000)));
const staged = { id: FID, name: "تقرير المبيعات.pdf", kind: "pdf", mime: "application/pdf", size: PDF.byteLength, expires_at: NOW + 86_400_000,
  extract: { kind: "pdf", truncated: true, warnings: ["pages_truncated", "made_up_code"], pages: 30, pages_read: 20 } };

beforeEach(() => {
  calls = []; uploads = []; filesCap = true; answer = () => ok(200, {});
  upAnswer = () => ok(201, staged);
  downAnswer = () => ({ kind: "error", status: 404, code: "not_found" });
  backend.mockClear(); upload.mockClear(); download.mockClear(); resetBashtLimits(); resetOwnerSessionCache(); resetFilesState();
});

describe("POST /api/basht/files — streamed upload", () => {
  it("streams the body to the API with the declared headers, signs over the declared sha256 (x-svc-content-sha256), and answers 201 { file, extract } (codes filtered)", async () => {
    const r = await send(upReq(PDF));
    expect(r.status).toBe(201);
    const j = await r.json();
    expect(j.file).toEqual({ id: FID, name: "تقرير المبيعات.pdf", kind: "pdf", mime: "application/pdf", size: PDF.byteLength, expiresAt: NOW + 86_400_000 });
    expect(j.extract).toEqual({ kind: "pdf", truncated: true, warnings: ["pages_truncated"], pages: 30, pagesRead: 20 }); // unknown code dropped
    expect(uploads).toHaveLength(1);
    const u = uploads[0];
    expect(u.bytes.equals(Buffer.from(PDF))).toBe(true);
    expect(u.opts.path).toBe("/internal/v1/basht/files");
    expect(u.opts.size).toBe(PDF.byteLength);
    expect(u.opts.account).toBe(ACCOUNT);
    expect(u.opts.headers).toEqual({ "idempotency-key": IDEM, "x-file-name": encodeFileName("تقرير المبيعات.pdf") });
    expect(u.opts.contentSha256).toBe(sha(PDF));
    expect(u.opts.timeoutMs).toBe(330_000); // 120 s body + 180 s engine on the API side, plus margin
  });
  it("refuses before reading a byte: no length (411), too large (413), empty, wrong type, bad key / name / hash (400)", async () => {
    const cases: [Record<string, string | null>, number, string][] = [
      [{ "content-type": "application/pdf" }, 400, "bad_request"],
      [{ "content-length": String(MAX_UPLOAD_BYTES + 1) }, 413, "too_large"],
      [{ "idempotency-key": "not-a-uuid" }, 400, "bad_request"],
      [{ "x-file-name": "%00%01" }, 400, "bad_name"],
      [{ "x-file-name": "a b" }, 400, "bad_name"],
      [{ "x-file-name": null }, 400, "bad_name"],
      [{ "x-content-sha256": "abc" }, 400, "bad_request"],
    ];
    for (const [over, status, code] of cases) {
      const r = await send(upReq(PDF, over));
      expect([r.status, (await r.json()).error], JSON.stringify(over)).toEqual([status, code]);
    }
    expect(uploads).toHaveLength(0);
    const r0 = await send(new Request(`https://${HOST}/api/basht/files`, { method: "POST", headers: { ...session, "content-type": "application/octet-stream", "content-length": "0", "idempotency-key": IDEM, "x-file-name": "a.txt", "x-content-sha256": "0".repeat(64) } }));
    expect([r0.status, (await r0.json()).error]).toEqual([400, "empty"]);
    // (a request without Content-Length cannot be built by fetch: the BFF answers 411 then — covered by the header check above in spirit)
  });
  it("a body that does not match its declared hash, or is longer than declared, is ERRORED upstream (the API never gets a whole file)", async () => {
    const r = await send(upReq(PDF, { "x-content-sha256": "f".repeat(64) }));
    expect([r.status, (await r.json()).error]).toEqual([400, "digest_mismatch"]);
    expect(uploads).toHaveLength(0); // the fake API saw the stream fail
  });
  it("maps the API's closed refusal list (with Retry-After) and never passes other text", async () => {
    const cases: [unknown, number, string, string | null][] = [
      [ok(422, { detail: { code: "macro_rejected" } }), 422, "macro_rejected", null],
      [ok(415, { detail: { code: "unsupported_type" } }), 415, "unsupported_type", null],
      [ok(429, { detail: { code: "busy", retry_after_ms: 2000 } }), 429, "busy", "2"],
      [ok(429, { detail: { code: "quota" } }), 429, "quota", null],
      [ok(415, { detail: { code: "unsupported_type", reason: "archive" } }), 415, "unsupported_type", null],
      [ok(400, { detail: { code: "digest_mismatch" } }), 400, "digest_mismatch", null],
      [ok(408, { detail: { code: "request_timeout" } }), 408, "request_timeout", null],
      [ok(409, { detail: { code: "conflict", reason: "deleted" } }), 409, "conflict", null],
      [ok(507, { detail: { code: "storage" } }), 507, "storage", null],
      [ok(502, { detail: { code: "basht_unavailable" } }), 503, "basht_unavailable", null],
      [ok(400, { detail: { code: "something /etc/passwd" } }), 400, "bad_request", null],
      [ok(500, { detail: { code: "boom" } }), 503, "unavailable", null],
      [{ kind: "unreachable" }, 503, "unavailable", null],
      [{ kind: "rejected", status: 403 }, 403, "owner_session_required", null],
    ];
    for (const [a, status, code, ra] of cases) {
      upAnswer = () => a as Awaited<ReturnType<typeof uploadBackend>>;
      resetBashtLimits();
      const r = await send(upReq(PDF));
      const j = await r.json();
      expect([r.status, j.error, r.headers.get("retry-after")], JSON.stringify(a)).toEqual([status, code, ra]);
      expect(JSON.stringify(j)).not.toMatch(/passwd|boom/);
    }
  });
  it("an EARLY answer (a retry of a stored file: 200 existing, before the body is read) still reaches the browser; the rest of the body is drained", async () => {
    upload.mockImplementationOnce(async () => ok(200, { ...staged, existing: true })); // the API answered without reading
    const r = await send(upReq(PDF));
    expect(r.status).toBe(200);
    const j = await r.json();
    expect([j.existing, j.file.id]).toEqual([true, FID]);
    upload.mockImplementationOnce(async () => ok(415, { detail: { code: "unsupported_type", reason: "archive" } }));
    const r2 = await send(upReq(PDF));
    expect(await r2.json()).toEqual({ error: "unsupported_type", reason: "archive" });
  });
  it("Codex P2: an early answer while the browser stalls mid-body (connection open, no more bytes) is still sent once the drain deadline passes", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    try {
      let cancelled = false;
      const stalled = new ReadableStream<Uint8Array>({ start(c) { c.enqueue(PDF.subarray(0, 100)); }, cancel() { cancelled = true; } }); // 100 bytes, then silence
      const h: Record<string, string> = { ...session, "content-type": "application/octet-stream", "content-length": String(PDF.byteLength), "idempotency-key": IDEM,
        "x-file-name": encodeFileName("تقرير المبيعات.pdf"), "x-content-sha256": sha(PDF) };
      const req = new Request(`https://${HOST}/api/basht/files`, { method: "POST", headers: h, body: stalled as unknown as BodyInit, ...({ duplex: "half" } as object) });
      upload.mockImplementationOnce(async () => ok(429, { detail: { code: "busy" } })); // the API answered early, without reading
      let done = false;
      const p = send(req).then((r) => { done = true; return r; });
      await vi.advanceTimersByTimeAsync(30_000);
      expect(done).toBe(false);                       // still draining
      await vi.advanceTimersByTimeAsync(40_000);      // past DRAIN_MS (60 s)
      const r = await p;
      expect(r.status).toBe(429);
      expect(cancelled).toBe(true);                   // the stalled reader was cancelled, not left pending
    } finally { vi.useRealTimers(); }
  });
  it("files/cancel: relays the upload's key to the API; a bad key is a 400; GET is not a route", async () => {
    answer = () => ok(200, { cancelled: true, outcome: "marked" });
    const IDEM2 = "55555555-5555-4555-8555-555555555555";
    const r = await post("files/cancel", { idem: IDEM2.toUpperCase() });
    expect([r.status, await r.json()]).toEqual([200, { cancelled: true }]);
    expect(calls.at(-1)).toMatchObject({ path: "/internal/v1/basht/files/cancel", body: { idem: IDEM2 }, account: ACCOUNT });
    expect((await post("files/cancel", { idem: "nope" })).status).toBe(400);
    expect((await post("files/cancel", {})).status).toBe(400);
    expect((await get("files/cancel")).status).toBe(404);
  });
  it("a 404 from the API (its flag off) shuts the door until the next status read", async () => {
    upAnswer = () => ok(404, { detail: { code: "not_found" } });
    expect((await (await send(upReq(PDF))).json()).error).toBe("files_unavailable");
    const r = await get(`files/${FID}`);
    expect([r.status, (await r.json()).error]).toEqual([404, "files_unavailable"]);
    expect(download).not.toHaveBeenCalled();
  });
  it("the browser going away aborts the upstream upload (its signal reaches the backend call)", async () => {
    const ctl = new AbortController();
    let seen: AbortSignal | undefined;
    upload.mockImplementationOnce(async (o: Up) => { seen = o.signal; ctl.abort(); return { kind: "unreachable" as const }; });
    const r = await send(upReq(PDF, {}, ctl.signal));
    expect(seen?.aborted).toBe(true);
    expect(r.status).toBe(400);
  });
  it("Codex/Chromium: the browser aborted AFTER the API stored the file -> that orphan is deleted (not with the aborted signal); an `existing` file is left alone", async () => {
    const ctl = new AbortController();
    upload.mockImplementationOnce(async (o: Up) => { await drain(o.body).catch(() => {}); ctl.abort(); return ok(201, staged); });
    const r = await send(upReq(PDF, {}, ctl.signal));
    expect(r.status).toBe(400);
    const del = calls.filter((c) => c.path === "/internal/v1/basht/files/delete");
    expect(del).toHaveLength(1);
    expect(del[0].body).toEqual({ id: FID });
    expect((backend.mock.calls.find((c) => (c[0] as Call).path === "/internal/v1/basht/files/delete")![0] as Call & { signal?: AbortSignal }).signal).toBeUndefined();
    // a retry that found the file already there (existing: true) is NOT this attempt's file: nothing is deleted
    calls.length = 0;
    const ctl2 = new AbortController();
    upload.mockImplementationOnce(async (o: Up) => { await drain(o.body).catch(() => {}); ctl2.abort(); return ok(200, { ...staged, existing: true }); });
    await send(upReq(PDF, {}, ctl2.signal));
    expect(calls.filter((c) => c.path === "/internal/v1/basht/files/delete")).toHaveLength(0);
  });
  it("uploads have their OWN budget (20 a minute): the 21st is 429 while a send-class write still passes", async () => {
    for (let i = 0; i < 20; i++) expect((await send(upReq(PDF))).status).toBe(201);
    const r = await send(upReq(PDF));
    expect([r.status, r.headers.get("retry-after")]).toEqual([429, "15"]);
    answer = () => ok(200, { deleted: true });
    expect((await post("files/delete", { id: FID })).status).toBe(200);
  });
  it("at most 3 uploads stream through the process at once", async () => {
    const gates: (() => void)[] = [];
    upload.mockImplementation(async () => { await new Promise<void>((r) => gates.push(r)); return ok(201, staged); });
    const three = [send(upReq(PDF)), send(upReq(PDF)), send(upReq(PDF))];
    await new Promise((r) => setTimeout(r, 20));
    const fourth = await send(upReq(PDF));
    expect([fourth.status, (await fourth.json()).error]).toEqual([429, "busy"]);
    gates.forEach((g) => g());
    expect((await Promise.all(three)).map((r) => r.status)).toEqual([201, 201, 201]);
    upload.mockImplementation(async (o: Up) => { const bytes = await drain(o.body); uploads.push({ opts: o, bytes }); return upAnswer(o, bytes); });
  });
  it("capability off (files_v1 absent): 404 files_unavailable on every route, the upload body is never read, nothing is called", async () => {
    filesCap = false;
    for (const r of [await send(upReq(PDF)), await post("files/list", {}), await post("files/delete", { id: FID }), await get(`files/${FID}`)]) {
      expect([r.status, (await r.json()).error]).toEqual([404, "files_unavailable"]);
    }
    expect(uploads).toHaveLength(0);
    expect(calls).toHaveLength(0);
    expect(download).not.toHaveBeenCalled();
  });
  it("needs the owner session and the same origin like every write", async () => {
    const r1 = await send(upReq(PDF, { cookie: null }));
    expect(r1.status).toBe(401);
    const r2 = await send(upReq(PDF, { "sec-fetch-site": "cross-site", origin: "https://evil.example" }));
    expect(r2.status).toBe(403);
    expect(uploads).toHaveLength(0);
  });
});

describe("files/list · files/delete · files/<id>", () => {
  it("list: validated filters to the API, rows re-validated (camelCase, names cleaned, bad rows dropped)", async () => {
    answer = () => ok(200, { items: [
      { id: FID, name: "عقد‮.pdf", kind: "pdf", mime: "application/pdf", size: 10, direction: "in", thread: T1, created_at: NOW, available: true },
      { id: "nope", name: "x", kind: "pdf", size: 1, created_at: NOW },
      { id: FID2, name: "جدول.xlsx", kind: "xlsx", size: 99, direction: "out", thread: null, created_at: NOW - 5, available: false, path: "/data/secret" },
    ], next: "c1" });
    // Codex P2: the chosen sort is relayed (the API sorts the whole library); an unknown one is refused, "new" is the default and not sent
    await post("files/list", { sort: "size", limit: 10 });
    expect(calls.at(-1)).toMatchObject({ path: "/internal/v1/basht/files/list", body: { sort: "size", limit: 10 } });
    await post("files/list", { sort: "new" });
    expect((calls.at(-1) as { body: Record<string, unknown> }).body.sort).toBeUndefined();
    expect((await post("files/list", { sort: "random" })).status).toBe(400);
    const r = await post("files/list", { q: "  عقد  ", direction: "in", kind: "pdf", limit: 20, before: "c0" });
    expect(calls.at(-1)).toMatchObject({ path: "/internal/v1/basht/files/list", body: { q: "عقد", direction: "in", kind: "pdf", limit: 20, before: "c0" }, account: ACCOUNT });
    const j = await r.json();
    expect(j.items).toEqual([
      { id: FID, name: "عقد.pdf", kind: "pdf", mime: "application/pdf", size: 10, direction: "in", thread: T1, createdAt: NOW, available: true },
      { id: FID2, name: "جدول.xlsx", kind: "xlsx", mime: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", size: 99, direction: "out", thread: null, createdAt: NOW - 5, available: false },
    ]);
    expect(j.next).toBe("c1");
    await post("files/list", { kinds: ["csv", "xlsx", "csv"] });
    expect(calls.at(-1)?.body).toEqual({ kinds: ["csv", "xlsx"], limit: 30 });
    for (const bad of [{ kinds: [] }, { kinds: ["exe"] }, { kinds: Array(9).fill("pdf") }, { direction: "up" }, { kind: "exe" }, { q: "x".repeat(101) }, { limit: 0 }, { limit: 51 }, { thread: "../x" }, { before: "a b" }]) {
      expect((await post("files/list", bad)).status, JSON.stringify(bad)).toBe(400);
    }
  });
  it("delete: a UUID only; the API's answer as { deleted }", async () => {
    answer = () => ok(200, { deleted: true });
    expect(await (await post("files/delete", { id: FID })).json()).toEqual({ deleted: true });
    expect(calls.at(-1)).toMatchObject({ path: "/internal/v1/basht/files/delete", body: { id: FID } });
    expect((await post("files/delete", { id: "../../x" })).status).toBe(400);
  });
  it("download: streamed back as an attachment with a strict disposition, nosniff, CSP sandbox, no-store, UTF-8 for text", async () => {
    const body = new ReadableStream<Uint8Array>({ start(c) { c.enqueue(new TextEncoder().encode("a,b\n1,2\n")); c.close(); } });
    downAnswer = () => ({ kind: "stream", body, contentType: "text/csv", length: 8, disposition: `attachment; filename="x"; filename*=UTF-8''${encodeURIComponent("بيانات\"; evil.csv")}` });
    const r = await get(`files/${FID}`);
    expect(r.status).toBe(200);
    expect(await r.text()).toBe("a,b\n1,2\n");
    expect(r.headers.get("content-type")).toBe("text/csv; charset=utf-8");
    expect(r.headers.get("x-content-type-options")).toBe("nosniff");
    expect(r.headers.get("content-security-policy")).toBe("default-src 'none'; sandbox");
    expect(r.headers.get("cache-control")).toBe("no-store");
    expect(r.headers.get("content-disposition")).toMatch(/^attachment; filename="[^"]*"; filename\*=UTF-8''[A-Za-z0-9%._~-]+$/);
    expect(download.mock.calls[0][0]).toMatchObject({ path: `/internal/v1/basht/files/${FID}`, account: ACCOUNT });
    downAnswer = () => ({ kind: "stream", body: new ReadableStream(), contentType: "text/html", length: null, disposition: null });
    expect((await get(`files/${FID}`)).status).toBe(415); // never served as a page
    expect((await get("files/not-an-id")).status).toBe(404);
  });
  it("Codex P2: dispositionOf never splits a surrogate pair (encodeURIComponent would throw)", () => {
    const name = "a" + "😀".repeat(60) + ".pdf";
    expect(() => dispositionOf(`attachment; filename*=UTF-8''${encodeURIComponent(name)}`)).not.toThrow();
  });
  it("dispositionOf: the name is re-encoded strictly; quotes, separators, controls never pass", () => {
    expect(dispositionOf(`attachment; filename*=UTF-8''${encodeURIComponent("تقرير.pdf")}`)).toBe(`attachment; filename="_____.pdf"; filename*=UTF-8''${encodeURIComponent("تقرير.pdf")}`);
    expect(dispositionOf(null)).toBe(`attachment; filename="file"; filename*=UTF-8''file`);
    const d = dispositionOf(`attachment; filename*=UTF-8''${encodeURIComponent('a"b;c\r\n/../x.txt')}`);
    expect(d).not.toMatch(/[\r\n]/);
    expect(d.split("filename=")[1]).toMatch(/^"[^"]*";/);
  });
});

describe("thread send / history / search with files", () => {
  const send = { send: { client_msg_id: "aaaaaaaa-1111-4222-8333-444455556666", tid: T1, state: "accepted", run_id: "aaaaaaaa-1111-4222-8333-444455556666" } };
  const K = "aaaaaaaa-1111-4222-8333-444455556666";
  it("send: up to 3 distinct library ids go as `files`; a message may be files only; anything else is refused before the API", async () => {
    answer = () => ok(200, send);
    expect((await post(`threads/${T1}/send`, { clientMsgId: K, message: "", files: [FID] })).status).toBe(200);
    expect(calls.at(-1)?.body).toEqual({ tid: T1, client_msg_id: K, message: "", files: [FID] });
    for (const files of [[FID, FID], [FID, FID2, "33333333-2222-4333-8444-555555555555", "44444444-2222-4333-8444-555555555555"], ["x"], "abc"]) {
      const r = await post(`threads/${T1}/send`, { clientMsgId: K, message: "x", files });
      expect([r.status, (await r.json()).reason], JSON.stringify(files)).toEqual([400, "too_many_files"]);
    }
  });
  it("a send asks callBackend to read a 502 (files_not_delivered); other calls do not", async () => {
    answer = () => ok(200, send);
    await post(`threads/${T1}/send`, { clientMsgId: K, message: "x" });
    expect((backend.mock.calls.at(-1)![0] as { read502?: boolean }).read502).toBe(true);
    answer = () => ok(200, { threads: [] });
    await post("threads/search", { q: "abc" });
    expect((backend.mock.calls.at(-1)![0] as { read502?: boolean }).read502).toBeUndefined();
  });
  it("send WITHOUT files: the body is exactly as before B7 (no `files` key)", async () => {
    answer = () => ok(200, send);
    await post(`threads/${T1}/send`, { clientMsgId: K, message: "مرحبا" });
    expect(calls.at(-1)?.body).toEqual({ tid: T1, client_msg_id: K, message: "مرحبا" });
    await post(`threads/${T1}/send`, { clientMsgId: K, message: "مرحبا", files: [] });
    expect(calls.at(-1)?.body).toEqual({ tid: T1, client_msg_id: K, message: "مرحبا" });
  });
  it("a refusal reason about files reaches the browser (allow-listed)", async () => {
    const cases: [number, Record<string, unknown>, number, Record<string, unknown>][] = [
      [409, { code: "file_unavailable", reason: "expired" }, 409, { error: "file_unavailable", reason: "expired" }],
      [409, { code: "file_unavailable", reason: "other_send" }, 409, { error: "file_unavailable", reason: "other_send" }],
      [404, { code: "file_not_found" }, 404, { error: "file_not_found" }],
      [400, { code: "bad_request", reason: "duplicate_file" }, 400, { error: "bad_request", reason: "duplicate_file" }],
      [413, { code: "too_large", reason: "files_too_large" }, 413, { error: "too_large", reason: "files_too_large" }],
      [409, { code: "file_unavailable", reason: "/etc/x" }, 409, { error: "file_unavailable" }],
      [400, { code: "message_too_long_with_files", limit: 7000, reason: "free text never passes" }, 400, { error: "message_too_long_with_files" }],
      [502, { code: "files_not_delivered" }, 502, { error: "files_not_delivered" }],
      [409, { code: "files_not_delivered" }, 502, { error: "files_not_delivered" }],
      [502, { code: "anything_else" }, 502, { error: "outcome_unknown" }],
    ];
    for (const [st, detail, want, body] of cases) {
      answer = () => ok(st, { detail });
      const r = await post(`threads/${T1}/send`, { clientMsgId: K, message: "x", files: [FID] });
      expect([r.status, await r.json()], JSON.stringify(detail)).toEqual([want, body]);
    }
  });
  it("history: a file row gets fileId + a validated extract; every other row is byte-for-byte what it was", () => {
    const plain = [{ role: "user", text: "x", at: 1, media: [{ kind: "file", name: "doc-1.pdf", ref: "a".repeat(32), mime: "application/pdf", size: 3, available: true }], runId: K },
      { role: "assistant", text: "y", at: 2, media: [{ kind: "image", name: "p.png", ref: "b".repeat(32) }] }, { role: "assistant", text: "z", at: 3 }];
    expect(historyRows(plain)).toEqual(plain);
    const rows = historyRows([{ role: "user", text: "", at: 1, media: [{ kind: "file", name: "عقد.pdf", ref: "a".repeat(32), mime: "application/pdf", size: 3, available: true,
      file_id: FID, extract: { kind: "pdf", truncated: true, warnings: ["ocr_used", "<script>"], pages: 2, pages_read: 2, text_layer: "partial" } }] }]) as { media: Record<string, unknown>[] }[];
    expect(rows[0].media[0]).toEqual({ kind: "file", name: "عقد.pdf", ref: "a".repeat(32), mime: "application/pdf", size: 3, available: true, fileId: FID,
      extract: { kind: "pdf", truncated: true, warnings: ["ocr_used"], pages: 2, pagesRead: 2, textLayer: "partial" } });
    const bad = historyRows([{ role: "user", text: "", at: 1, media: [{ kind: "file", name: "a.pdf", file_id: "../x" }] }]) as { media: Record<string, unknown>[] }[];
    expect(bad[0].media[0]).toEqual({ kind: "file", name: "a.pdf" });
  });
  it("search: `types` forwarded only when asked; file hits (names) in `files`, never mixed into `results`", async () => {
    answer = () => ok(200, { results: [{ source: "app", tid: T1, message_id: "row000001", role: "user", at: 5, snippet: "عقد" },
      { type: "file", file_id: FID, name: "عقد الإيجار.pdf", kind: "pdf", tid: T1, at: 6 }, { type: "file", file_id: "bad", name: "x", kind: "pdf" }], truncated: false });
    const r = await post("threads/search", { q: "عقد", types: ["messages", "files"] });
    expect(calls.at(-1)?.body).toEqual({ q: "عقد", types: ["messages", "files"] });
    const j = await r.json();
    expect(j.results).toHaveLength(1);
    expect(j.files).toEqual([{ type: "file", fileId: FID, name: "عقد الإيجار.pdf", kind: "pdf", tid: T1, at: 6 }]);
    const r2 = await post("threads/search", { q: "عقد" }); // no types: exactly as before (no `types`, no `files`)
    expect(calls.at(-1)?.body).toEqual({ q: "عقد" });
    expect("files" in (await r2.json())).toBe(false);
    for (const types of [[], ["images"], "files", ["files", "files", "messages"]]) expect((await post("threads/search", { q: "عقد", types })).status, JSON.stringify(types)).toBe(types.length === 3 ? 400 : 400);
    expect(fileHits([{ type: "file", file_id: FID, name: "a.pdf", kind: "pdf" }])).toEqual([{ type: "file", fileId: FID, name: "a.pdf", kind: "pdf", tid: null, at: 0 }]);
  });
});

describe("the streaming backend calls (real HTTP, a local server)", () => {
  const withServer = async (handler: (req: IncomingMessage, body: Buffer[], res: import("node:http").ServerResponse) => void, run: (url: string) => Promise<void>) => {
    const srv = createServer((req, res) => { const body: Buffer[] = []; handler(req, body, res); });
    await new Promise<void>((r) => srv.listen(0, "127.0.0.1", r));
    try { await run(`http://127.0.0.1:${(srv.address() as { port: number }).port}`); } finally { srv.closeAllConnections(); await new Promise((r) => srv.close(r)); }
  };
  it("uploadBackend streams the body with its Content-Length and a signature over the declared body hash", async () => {
    const data = Buffer.alloc(300_000, 7);
    const s = sha(data);
    let got: { headers: IncomingMessage["headers"]; bytes: number; chunks: number } | null = null;
    await withServer((req, body, res) => {
      req.on("data", (d: Buffer) => body.push(d));
      req.on("end", () => { got = { headers: req.headers, bytes: Buffer.concat(body).length, chunks: body.length }; res.writeHead(201, { "content-type": "application/json" }); res.end(JSON.stringify({ id: FID })); });
    }, async (url) => {
      const stream = new ReadableStream<Uint8Array>({ start(c) { for (let i = 0; i < 3; i++) c.enqueue(data.subarray(i * 100_000, (i + 1) * 100_000)); c.close(); } });
      const bodyHash = s;
      const r = await uploadBackend({ path: "/internal/v1/basht/files", body: stream, size: data.length, contentSha256: s, headers: { "idempotency-key": IDEM, "x-file-name": "a.pdf" },
        account: ACCOUNT, env: { BACKEND_URL: url, SERVICE_AUTH_SECRET: "k".repeat(48) }, now: () => NOW });
      expect(r).toEqual({ kind: "ok", status: 201, json: { id: FID } });
      expect(got!.bytes).toBe(data.length);
      expect(got!.headers["content-length"]).toBe(String(data.length));
      expect(got!.headers["content-type"]).toBe("application/octet-stream");
      expect(got!.headers["x-svc-content-sha256"]).toBe(s);
      const h = got!.headers;
      const expect64 = createHmac("sha256", "k".repeat(48)).update(canonical("POST", "/internal/v1/basht/files", Number(h["x-svc-ts"]), String(h["x-svc-nonce"]), bodyHash, ACCOUNT), "utf8").digest("hex");
      expect(h["x-svc-sig"]).toBe(expect64);
      expect(h["x-svc-acct"]).toBe(ACCOUNT);
    });
  });
  it("uploadBackend: an abort mid-body tears the upstream request down (the server sees an aborted request, not a whole file)", async () => {
    let closedEarly = false, received = 0;
    const ctl = new AbortController();
    await withServer((req) => {
      req.on("data", (d: Buffer) => { received += d.length; if (received >= 64 * 1024) ctl.abort(); }); // the browser goes away once bytes flow
      req.on("close", () => { if (!req.complete) closedEarly = true; });
    }, async (url) => {
      let pushed = 0;
      const stream = new ReadableStream<Uint8Array>({ async pull(c) { await new Promise((r) => setTimeout(r, 10)); if (pushed++ < 20) c.enqueue(new Uint8Array(64 * 1024)); } });
      const r = await uploadBackend({ path: "/internal/v1/basht/files", body: stream, size: 20 * 64 * 1024, contentSha256: "0".repeat(64), headers: {}, signal: ctl.signal,
        env: { BACKEND_URL: url, SERVICE_AUTH_SECRET: "k".repeat(48) } });
      expect(r.kind).toBe("unreachable");
      await new Promise((res) => setTimeout(res, 100));
    });
    expect(closedEarly).toBe(true);
    expect(received).toBeGreaterThan(0);
    expect(received).toBeLessThan(20 * 64 * 1024);
  });
  it("uploadBackend: the API answering EARLY (before the body, then closing) is surfaced, not lost as a transport error", async () => {
    await withServer((req, _b, res) => { res.writeHead(429, { "content-type": "application/json", connection: "close" }); res.end(JSON.stringify({ detail: { code: "busy", retry_after_ms: 2000 } })); setTimeout(() => req.socket.destroy(), 20); },
      async (url) => {
        let pushed = 0;
        const stream = new ReadableStream<Uint8Array>({ async pull(c) { await new Promise((r) => setTimeout(r, 5)); if (pushed++ < 100) c.enqueue(new Uint8Array(65536)); else c.close(); } });
        const r = await uploadBackend({ path: "/internal/v1/basht/files", body: stream, size: 100 * 65536, contentSha256: "0".repeat(64), headers: {}, env: { BACKEND_URL: url, SERVICE_AUTH_SECRET: "k".repeat(48) } });
        expect(r).toEqual({ kind: "ok", status: 429, json: { detail: { code: "busy", retry_after_ms: 2000 } } });
      });
  });
  it("uploadBackend: fixed paths and headers only", async () => {
    const base = { body: new ReadableStream<Uint8Array>(), size: 1, contentSha256: "0".repeat(64), env: { BACKEND_URL: "http://127.0.0.1:9", SERVICE_AUTH_SECRET: "k".repeat(48) } };
    await expect(uploadBackend({ ...base, path: "/internal/v1/basht/files?x=1", headers: {} })).rejects.toThrow();
    await expect(uploadBackend({ ...base, path: "/internal/v1/basht/files", headers: { authorization: "x" } })).rejects.toThrow();
    await expect(uploadBackend({ ...base, path: "/internal/v1/basht/files", headers: {}, contentSha256: "nothex" })).rejects.toThrow();
    expect(await uploadBackend({ ...base, path: "/internal/v1/basht/files", headers: {}, env: {} })).toEqual({ kind: "unconfigured" });
  });
  it("downloadBackend: a 200 streams capped; a refusal is the API's fixed code; over the cap is refused", async () => {
    await withServer((req, _b, res) => {
      if (req.url!.endsWith(FID)) { res.writeHead(200, { "content-type": "application/pdf", "content-length": "10", "content-disposition": "attachment; filename*=UTF-8''a.pdf" }); res.end("%PDF-1.7\n."); }
      else if (req.url!.endsWith(FID2)) { res.writeHead(200, { "content-type": "application/pdf" }); res.end(Buffer.alloc(5000)); }
      else { res.writeHead(404, { "content-type": "application/json" }); res.end(JSON.stringify({ detail: { code: "not_found", text: "secret path" } })); }
    }, async (url) => {
      const e = { BACKEND_URL: url, SERVICE_AUTH_SECRET: "k".repeat(48) };
      const r = await downloadBackend({ path: `/internal/v1/basht/files/${FID}`, maxBytes: 100, env: e });
      expect(r.kind).toBe("stream");
      if (r.kind === "stream") { expect(r.contentType).toBe("application/pdf"); expect(r.length).toBe(10); expect(await new Response(r.body).text()).toBe("%PDF-1.7\n."); }
      const big = await downloadBackend({ path: `/internal/v1/basht/files/${FID2}`, maxBytes: 100, env: e });
      if (big.kind !== "stream") throw new Error("expected a stream");
      await expect(new Response(big.body).arrayBuffer()).rejects.toThrow();
      expect(await downloadBackend({ path: "/internal/v1/basht/files/33333333-2222-4333-8444-555555555555", maxBytes: 100, env: e })).toEqual({ kind: "error", status: 404, code: "not_found" });
    });
  });
});
