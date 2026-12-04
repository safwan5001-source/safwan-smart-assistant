# BASHT batch 7: the API for documents and the file library, and migration 0009

Status: development only. Nothing here has been applied to production: no Railway change, no production database write, no
configuration change. **Merging, applying 0009 and turning `BASHT_FILES` on need the owner's own approval.**
Contract: `scratchpad/b7/CONTRACT.md` §3 (+ §0, §1, §5, §6 where they touch the API). Deviations and additions, with their reasons:
[`docs/B7-API-CONTRACT-CHANGES.md`](B7-API-CONTRACT-CHANGES.md). Engine side: ENG-1 (`POST/GET/DELETE /app/v1/files`, `files` on
`POST /app/v1/threads/:tid/send`, features `files.v1`, `files.office.v1`, `files.ocr.v1`).

Code: `services/api/app/basht_files.py` (new: upload, list, download, delete, name search, history names, send helpers),
`app/basht_threads.py` (`files` on send/resend, `types` on search, names in history), `app/service_auth.py`
(`require_service_call_stream`), `app/basht_signing.py` (a declared body hash for the one streamed engine call), `app/basht_chat.py`
(capabilities, `files` limits, the legacy path's refusal), `app/basht_media.py` (the same refusal), `app/main.py` (router, body caps),
`app/config.py` (`BASHT_FILES`), `app/db/smoke.py`, `migrations/0009_basht_files.sql`, `docs/MIGRATIONS.md`.

## 1. Flag and capabilities

| Env on `safwan-api` | Default | Effect |
|---|---|---|
| `BASHT_FILES` | off (anything but exactly `on`) | Needs `BASHT_THREADS=on` too. Enables the `/files` routes, `files` on thread sends, `types: ["files"]` in search and original names in history. |

`GET /internal/v1/basht/engine-status`, **only while `BASHT_FILES` (and `BASHT_THREADS`) is on**, adds to `capabilities`:
`files_v1` (the flag AND the engine advertises `files.v1`), `files_office` (`files_v1` AND `files.office.v1`), `files_ocr`
(`files_v1` AND `files.ocr.v1`), passes those three engine features on in `features`, and adds a top-level
`files: {max_files, max_file_bytes, max_total_bytes, daily_bytes, kinds}` while `files_v1` is true (the stricter of the API's limits
and the engine's `attachments.files`; office kinds only with `files_office`), plus, passed through from the engine's `/status`
`files` block when it reports them, `usage: {count, bytes}` (the library's size, for the app's usage meter) and `stagedCount`
(each omitted when absent or malformed). With the flag off none of these keys exist (absent = false) and the view is byte-for-byte the
B6 one. Extract warning codes that pass through (closed list, CONTRACT §2.3 + review): `text_truncated`, `pages_truncated`,
`rows_truncated`, `sheets_truncated`, `scanned_unreadable`, `scanned_images_only`, `ocr_used`, `not_utf8_text`, `formulas_uncached`,
`hidden_content`, `external_links_ignored`, `dde_neutralised`, **`transcoded`** (non-UTF-8 text such as Windows-1256 or UTF-16 Arabic
CSV converted to UTF-8 for the model; the original is kept). `extract.sendBytes` (the engine's `file.sendBytes`: the bytes the file puts into the chat.send frame, for every kind) is kept too.

## 2. Routes (internal, signed, with an acting account; owner only, like every thread route)

Every route below answers **404 `not_found` right after the signature check while the feature is off, before any header or body is
validated** (unsigned: 401 like every `/internal` route). Another account's file, or one that does not exist, is 404 (RLS).

### `POST /internal/v1/basht/files` — upload (raw body, streamed)

Request: the file's bytes as the body. Headers:

| Header | Rule |
|---|---|
| `Content-Length` | required (no chunked body: 411 `length_required`; both: 400 `ambiguous_length`), 1..15,000,000 (0: 400 `empty`; more: 413 `too_large` / `file_too_large`) |
| `x-svc-content-sha256` | **required, signed**: lowercase hex sha256 of the exact body (§3) |
| `Idempotency-Key` | required, a lowercase UUID; stable across retries of ONE file, new for another file (400 `bad_request` / `bad_idempotency_key`) |
| `X-File-Name` | required, percent-encoded UTF-8, printable ASCII on the wire, ≤ 3072 characters; cleaned (below); 400 `bad_request` / `bad_name` |
| `Content-Type` | `application/octet-stream` (not interpreted) |

Answer `201`: `{id, name, kind, mime, size, direction:"in", state:"staged", thread:null, createdAt, expiresAt, available:true, extract}`.
A retry with the same key and the same bytes: `200` with the same row and `existing: true`, **without reading the body or calling the
engine**; the same key with other bytes: 409 `conflict`; the key of a file the owner deleted: 409 `conflict` / `deleted`.
`id` is the API's (a lowercase UUID = uuid5(account, key)), never the engine's. `extract` is the engine's Extract (CONTRACT §2.3) in its
closed shape: unknown keys and codes are dropped, text never passes, and a `truncated: true` without any `*_truncated` warning gets
`text_truncated` (never a silent cut).

Order of checks: signature (with the declared hash, nonce claimed) → flag → length/key/name headers → the engine advertises `files.v1`
(else 404 `files_unavailable`; status unreadable: 503 `basht_unavailable`) → this key's row (a retry) → the day's quota (429 `quota`)
→ 30 uploads/min/process (429 `rate_limited`) → a free upload slot (429 `busy`, `retry_after_ms: 2000`) → the body.
While the body streams: the first ≤ 4 KiB are checked **before anything is forwarded** (415 `unsupported_type` with `reason`):
`%PDF-` = pdf; `PK\x03\x04` only when the name ends `.docx/.xlsx/.pptx` (else `archive`); the OLE header only for `.xls` (else
`legacy_office`); PNG/JPEG/GIF/WebP = `image` (photos keep their own path); text that starts like HTML/SVG/XML = `markup`; text named
`.pdf` or as an Office file = `mismatch`. A file **named as text** (txt/md/csv/json…) may be UTF-8, UTF-16 with a BOM, or 8-bit text
without NUL bytes (e.g. Windows-1256): the engine transcodes it to UTF-8 (`transcoded`) or refuses it. Anything else must be UTF-8
without NUL bytes, else `binary`. The engine decides
the exact kind from the whole body. Then count + hash; a body longer or shorter than `Content-Length`: 400 `length_mismatch`; a body
whose hash is not the signed one: 400 `digest_mismatch`; a client that goes away: 400 `incomplete`; past 120 s: 408 `request_timeout`.
In each of these the engine never receives the body whole and no row is written.

Engine refusals (closed list, CONTRACT §2.2) map to: `unsupported_type` 415, `empty` 400, `too_large` 413, `macro_rejected` /
`encrypted` / `corrupt` / `unsafe` 422, `busy` / `quota` / `rate_limited` 429 (+ `retry_after_ms` from the engine's `retryAfterMs`, or
`retryAfter` in seconds), `storage` 507, `engine_unavailable` 503; an engine 404 = 404 `files_unavailable` (and its cached status is
dropped); the engine's other definite refusals are never a retryable 502: `conflict` / `idem_reused` = 409 `conflict` (reason
`idem_reused` for the latter), `digest_mismatch` / `incomplete` = 400 `bad_request` with that reason, `length_required` = 411; anything
else or no answer = 502 `basht_unavailable`. A 201 that does not describe exactly these bytes (id not 32 hex, kind
or mime off the closed list, size or sha256 different) is refused (502) and that engine file is deleted. If the row cannot be written
after the engine accepted, the engine file is deleted too (503 `unavailable`). Two concurrent uploads with the same key: the loser's
own engine file (when the engine gave it another id) is deleted at once, and it answers the winner's row (200 `existing`).

Name cleaning (`clean_name`): strict percent-decoding (invalid UTF-8 refused), NFC, the basename only (`/` and `\` split), control /
format / bidi-override characters and default-ignorables removed (tashkeel kept), `<>:"|?*` → `_`, whitespace collapsed, leading and
trailing spaces and dots trimmed; nothing visible left = refused; more than 255 bytes = the stem is shortened, the extension kept.
**The name is stored in `basht_files.name` and nowhere else**: never sent to the engine, logged or audited.

### `POST /internal/v1/basht/threads/send` and `/threads/sends/resend` with `files`

Body: as in B4, plus `files: [id, …]` (≤ 3, API ids, in the order attached = positions n 1..3). A message may be files alone (empty
text). With files the text is capped at **7,000** UTF-16 characters (the engine appends a note about the files, ≤ 900 characters;
~1,000 are reserved). Before anything is reserved the engine's `/status` is read **fresh** (never the 30 s cache): no `files.v1` =
400 `files_unavailable`. Refusals, all **before anything is reserved** (no `basht_sends` row, no engine call):

| Status | `detail` | When |
|---|---|---|
| 400 | `bad_request` / `files_unavailable` | `files` given while `BASHT_FILES` is off or the engine lacks `files.v1` (never dropped silently) |
| 400 | `bad_request` / `too_many_files`, `duplicate_file`, `bad_file_id` | more than 3, the same id twice, not a lowercase UUID |
| 404 | `file_not_found` | not this account's (RLS) or no such file |
| 409 | `file_unavailable` / `deleted`, `failed`, `sent`, `expired`, `other_send` | deleted, failed, already sent with another message, staged past `expires_at`; on a same-id resend: not this send's own file any more |
| 400 | `message_too_long_with_files` (`limit: 7000`, `reason` in words) | text over 7,000 characters with files |
| 413 | `too_large` / `files_too_large` | what goes into the frame is over 18,874,368 bytes: each file by its `sendBytes` (native files by what is sent — their size, or their UTF-8 copy when transcoded; Office files and OCR-read PDFs by their DERIVED text), plus the message's photos (decoded). `sendBytes` is the engine's `file.sendBytes` from the upload answer, kept with the row in `extract.sendBytes` (not re-read at send time); only when an older engine omits it: native files by their size, derived ones by the engine's derived-text cap (184,096 bytes) |
| 409 | `thread_archived` | as for any send |

In the reservation transaction (under the account's send lock, RLS) the files are locked, checked and bound: `state = sent`,
`thread_id`, `client_msg_id`, `n`. The engine gets `files: [<engine ids in order>]` (never a name, never our id). The answer adds
`send.files: [{id, n, name, kind, size}]`. The body hash of a send now includes the file ids **only when there are files** (a send
without files hashes exactly as in B4, so stored rows keep matching). A DEFINITE refusal of the send (nothing reached the gateway)
puts its files back to `staged` (sendable again; the binding stays as a record); the owner's resend of it (a successor, new id) binds them
to the successor. An `unknown` send keeps its files `sent` (they may have been delivered); its same-id resend passes the same files.
**The 202 must echo the files**: `files: [{id: <engine id>, n}]` exactly as sent, in order. Absent or different = the engine did not
take them (an engine whose files are off): the files are staged again (sendable, never marked delivered) and the answer is
**502 `files_not_delivered`** with `send` (the message itself was accepted: its run is real and stays followable).
The legacy path (`POST /internal/v1/basht/send`, `/send-media`) **refuses any body that names `files`**: 400 `files_not_supported`.

### `POST /internal/v1/basht/threads/history`

With the flag on, every OWNER row whose run (= its client_msg_id) carried files gets, for each `doc-<n>.<ext>` file of its `media`,
`name` = the original name, `file_id`, `extract` and (deleted) `available: false`, from `basht_files` by `(client_msg_id, n)`: one
query per page, RLS-scoped. BASHT's own rows are never renamed. A database failure leaves the engine names (history never fails for
it). Flag off: nothing is read; rows are exactly the B6 ones.

### `POST /internal/v1/basht/threads/search` with `types`

`types?: ("messages" | "files")[]` (1–2 items). Absent: exactly the B6 request and answer. Present: `"messages"` is that search with each
row marked `type: "message"`; `"files"` adds `{type: "file", file_id, name, kind, tid, at}` rows (after the messages, up to `limit`)
matching the **name**: the query and its Arabic variants (`app/arabic_query.py`), folded like the names (tashkeel and tatweel out, every
alef form → ا, ى → ي, lowercase), as an escaped `ILIKE` in SQL. **Database only: no engine call at all**, so it works whatever the
engine supports (or when it is down). `tid` is the owned visible conversation the file was sent in, else null. `from_ms`/`to_ms` filter
on the file's creation. `"files"` while the flag is off contributes nothing. Deleted files are never found.

### `POST /internal/v1/basht/files/list`

`{direction?: "in"|"out", kind?: <closed kind>, kinds?: [<closed kind>, …] (1..8; with `kind`, both apply), q?: ≤200, thread?: tid, before?: cursor, limit?: 1..50 (30)}` →
`{items: [{id, name, kind, mime, size, direction, thread, createdAt, available, state, extract}], next, quota?}`. Newest first, keyset
cursor, deleted files never listed, `q` = the name search above, `thread` must be one of the owner's own (else 404). `available`:
`sent`, or `staged` before `expires_at`. The first page also carries `quota: {used_bytes, daily_bytes}` (rolling 24 h). Database
only (works while the engine is down or lacks `files.v1`).

### `GET /internal/v1/basht/files/{id}`

The original bytes, **streamed** from the engine (64 KiB at a time; never buffered whole; at most `size` bytes are passed), with
`Content-Type` from the database (`; charset=utf-8` for txt/md/csv/json), `Content-Length` = the stored size (an engine length that differs:
502), `Content-Disposition: attachment; filename="<ASCII fallback>"; filename*=UTF-8''<RFC 5987>` built from the **database** name
(plus the kind's extension when the name's own does not match it: a text file named `x.exe` is offered as `x.exe.txt`),
`X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`, `Cache-Control: no-store`. Deleted, or
gone on the engine: 404 `gone`. No name is sent to the engine.

### `POST /internal/v1/basht/files/delete`

`{id}` → `{id, deleted: true, engine_deleted}`. The row becomes `deleted` (+ `deleted_at`) **first** (it is never listed, searched, sent
or downloaded again; history shows it unavailable), then the engine's `DELETE /files/:id` (idempotent). Repeating the call retries the
engine delete only. `engine_deleted: false` = the bytes may still be on the engine (see §6, verify-files).

## 3. The streamed signature (BFF → API) and the engine hop (API → engine)

**BFF → API.** The same HMAC as every `/internal/v1` call (`safwan-svc-v1`: method, path+query, ts, nonce, body hash, account), except
that the body hash is **declared** in the signed header `x-svc-content-sha256` instead of computed from a buffered body
(`service_auth.require_service_call_stream`). The nonce is claimed before one byte of the body is read, so replay protection is
unchanged (the same signed headers twice = 401). The route counts and hashes the body as it streams and **holds back its last chunk**
from the engine until both the count (= `Content-Length`) and the hash (= the signed one) match. A body that differs from what was
signed therefore never reaches the engine whole: the engine sees a short body and discards it (and, when it checks
`X-Basht-Content-SHA256` itself, refuses it anyway). Unchanged properties: authenticity, freshness (±60 s, checked at claim time),
single use, binding of method/target/account/body. **The BFF must know the body's sha256 before it sends** (§7, for WEB).
While the flag is off the route uses the plain check (body read and hashed, ≤ 1 MiB) and answers 404.

**API → engine.** `POST /app/v1/files?idem=<our file id>[&ext=<pdf|txt|md|markdown|csv|json|docx|xlsx|pptx|xls|text|log>]`, body =
the bytes, `Content-Type: application/octet-stream`, `Content-Length`, Bearer token, and (when `BASHT_BRIDGE_SIGNING_SECRET` is set)
the `basht-bridge-v1` signature whose `X-Basht-Content-SHA256` is the declared hash (`basht_signing.engine_request(content_sha256=…)`).
The engine must hash while it writes `.part` and commit only when the hash and length match.

**Body caps** (`BodyLimitMiddleware`, before anything runs): `/internal/v1/basht/files` exactly = 15,000,000 + 64 KiB while the feature is
on, 1 MiB while off; `/internal/v1/basht/files/…` (list, delete, download) = 1 MiB.

## 4. Threads, memory and deadlines (measured)

Design: the upload route is `async`. The request body is read on the event loop and handed to **one dedicated thread per upload**
(`basht-file-upload`, not the anyio request pool of 40) through an `asyncio.Queue` of 4 chunks (backpressure without blocking the loop
and without a pool thread); that thread runs the single streamed `urllib` POST to the engine. At most **2 uploads per process**
(`UPLOAD_SLOTS`; a third is refused at once, 429 `busy`); a slot belongs to the engine thread from the moment it starts and is given back
when that thread really ends (a bound on threads, not on requests). Deadlines: 120 s for the body (`UPLOAD_DEADLINE`), 175 s per socket
operation and **180 s** for the engine's answer once the body is complete (engine worst case: 15 s waiting for its extractor slot +
130 s extractor + precheck). **The BFF's deadline for this route is 330 s (120 s body + 180 s engine answer = 300 s on the API, plus margin; the browser XHR 360 s).** The engine thread waits for each chunk on ONE pending
queue get that is never cancelled while it waits (review: cancelling a get that had just completed at the poll timeout dropped a chunk);
it checks the abort flag every 0.25 s, so a slow or vanished client releases the engine thread and its slot within a poll, never after a
socket timeout. The database steps
(idempotency, quota, the insert) are short `run_in_threadpool` calls. Memory per upload: ≤ 4 queued chunks + the held-back one + ≤ 4 KiB
for the first-bytes check (each chunk is what the server delivered, about 64 KiB).

Measured (`tests/test_basht_files_bench.py`, opt-in `BASHT_FILES_BENCH=1`; real uvicorn on loopback, real PostgreSQL 16, a fake engine
reading at ~6 MB/s; two 15,000,000-byte uploads sent at ~2.5 MB/s each while 16 clients loop on `/files/list`, a sync route that takes a
pool thread and a PostgreSQL connection per call):

| | without uploads | during 2 uploads |
|---|---|---|
| `/files/list` latency p50 / p95 / max (ms) | 137.7 / 183.2 / 222.9 (n=470) | 124.9 / 163.5 / 203.8 (n=517) |
| request-pool tokens borrowed (max / mean, limit 40) | — | 16 / 9.4 (= the 16 list clients; the uploads hold none) |
| third upload refused (429 `busy`), ms from first byte | — | 14.3, 15.8, 11.4 |
| process RSS (MB) | 116.4 | max 127.8 (+11 MB for 2 × 15 MB in flight) |
| upload duration | — | 6.05 s each, both 201; no upload thread left afterwards |

`tests/test_basht_files_stream.py` also samples the pool on every chunk of a 3 MiB upload: 0 tokens borrowed while it streams.
What this does not show: production network speed, Railway CPU, and the engine's own memory (ENG-1/L6).

## 5. Migration 0009 (`migrations/0009_basht_files.sql`)

Additive only: one table `basht_files(id uuid pk, account_id, engine_id text, thread_id, client_msg_id, n smallint, direction, name,
kind, mime, size bigint, sha256 text, state, extract jsonb, created_at, expires_at, deleted_at)`, with:
- composite keys `(account_id, thread_id)` → `basht_threads (account_id, id)` and `(account_id, client_msg_id)` → `basht_sends
  (account_id, client_msg_id)` (NO ACTION: a row cannot point at another account's conversation or send even though FK checks bypass
  RLS; an account delete cascades through all three in one statement), `account_id` → `accounts` ON DELETE CASCADE;
- unique `(account_id, engine_id)`, partial unique `(account_id, client_msg_id, n)` (one file per position of a send), indexes
  `(account_id, created_at DESC, id DESC)` and `(account_id, thread_id)`;
- checks: engine id 32 hex, name 1..255 bytes without controls or `/` `\`, kind/mime shapes, size 0..1 GiB, sha256 64 hex, direction
  `in|out`, state `staged|sent|failed|deleted`, `extract` an object ≤ 8 KiB, `deleted_at` exactly on `deleted`, a position exactly with
  a send and a send only with a thread, `sent` always bound;
- a transition trigger for every role: staged → sent | deleted | failed; sent → staged (definite refusal) | deleted | failed;
  failed → deleted; deleted is final (its `deleted_at`, `extract`, `expires_at` frozen); a binding changes only with a move to `sent`;
- RLS `ENABLE` + `FORCE`, policy `account_id = app_account_id()`, `GRANT SELECT, INSERT` and column `UPDATE (state, thread_id,
  client_msg_id, n, extract, deleted_at, expires_at)` to `safwan_app` (no DELETE; name, sizes and hashes are immutable for the runtime);
- `SET LOCAL lock_timeout = '5s'`, idempotent, and a final check of shape, constraints, indexes and forced RLS that refuses a
  same-named table of another shape. Locks: a brief `SHARE ROW EXCLUSIVE` on `accounts`, `basht_threads`, `basht_sends` (blocks their
  writes for milliseconds, never reads; a busy table makes it fail fast). No backfill. `app/db/smoke.py` knows the table.

Apply it like 0007/0008 (`docs/BASHT-B4-2-API.md` §5): snapshot first; expect `applied: 0009` and `SMOKE PASSED`. **Apply 0009 before
turning `BASHT_FILES` on.** Deploy order: engine (ENG-1/ENG-2) first, then the API, then the web; the flag last.

## 6. Rollback and operations

**Rollback: `BASHT_FILES` off** (or `BASHT_THREADS` off). Then every `/files` route is 404 before validation, `files` on a send is
400 `files_unavailable` (never dropped), `types: ["files"]` contributes nothing, history shows the engine's `doc-<n>.<ext>` names,
the `files_*` capabilities and the `files` limits disappear, the body cap of the upload path is 1 MiB again, and **the API performs zero
reads and zero writes of `basht_files`** (every path is gated by `settings.files_on` before any query; tests:
`test_with_the_flag_off_every_route_is_404_before_any_validation` runs with a database URL that fails if used). The table stays and is
harmless. No down-migration (additive).

**Backup consistency.** The bytes live on the engine (`<stateDir>/app-files/<id>.<ext>` + `<id>.json` with its sha256, in the engine's
backups); `basht_files` holds, per `engine_id`, the size and sha256 the engine reported for exactly the bytes the API streamed (the API
refuses a 201 whose hash differs). A restore of either side alone can leave: rows whose engine file is gone (download 404 `gone`,
history `available: false` once deleted), or engine files with no row (an upload whose row write failed after the engine accepted: the
API deletes it at once, best effort). The read-only check (ENG-3 `verify-files`, CONTRACT §5) compares the engine's index with
`SELECT engine_id, size, sha256, state FROM basht_files WHERE state <> 'deleted'` (owner role, all accounts) and reports differences
without repairing. Take the database snapshot and the engine volume backup close together; record both times.

**Logs and audits.** Audits: `basht.file.upload` (status, kind, bytes, ms, warnings count), `basht.file.list` (count),
`basht.file.download` (status, kind, bytes), `basht.file.delete` (status, kind, previous state, engine result), `basht.file.search`
(results), and the B4 `basht.thread.send` gains `files` (a count). Never a name, file id, engine id, tid, client_msg_id or content. Log
lines carry exception types only (`test_planted_markers_never_reach_logs_or_audits` plants name/content/title/text/tid/id markers).
Note: the download path carries the (opaque, random) file id in its URL, so it appears in an access log like any path.

**Limits that are per process.** 2 concurrent uploads and 30 uploads/min are per API process; the daily quota (200,000,000 bytes, rolling
24 h, every upload counted, deleted ones too) is per account in the database; two concurrent uploads can overshoot it by at most one
file (15 MB).

## 7. Tests

`tests/test_basht_files.py` (routes end to end, refusals, names, quota, busy, engine mapping, sends/resends with files, history,
search, list, download, delete, capabilities, flag-off matrix, log/audit markers, the streamed signature), `tests/test_basht_files_stream.py`
(multi-chunk ASGI: hold-back, length, disconnect, deadline, first bytes in tiny pieces, no pool thread), `tests/test_basht_files_db.py`
(0009: RLS as the runtime role, grants, immutable columns, composite keys, checks, state machine for every role, cascade, smoke matrix,
idempotent twice and by hand, upgrade from 0008 with data and its locks, fail-fast lock_timeout, wrong shape / tampered table refused),
`tests/test_basht_files_bench.py` (opt-in measurement), `tests/test_basht_files_pipe.py` (the hand-over under randomized gaps around a
2 ms poll; fails on the pre-review code), the `review*`/`mutation*` tests of `test_basht_files.py` (each checked to fail with its fix removed), plus updates to `test_internal_auth_boundary.py` (the four routes and the streamed
guard) and the migration-number assertions of the 0007/0008 tests. CI runs them with the rest on PostgreSQL 16 and 18.
