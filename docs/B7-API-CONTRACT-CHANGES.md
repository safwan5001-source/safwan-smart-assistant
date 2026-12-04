# B7 API package: deviations from and additions to `scratchpad/b7/CONTRACT.md` (v1)

Each item: what the contract says, what was built, why, and who must match it. Nothing here is imposed on another package silently: the
items marked **WEB** or **ENG-1** need that package's agreement (or a v2 of the contract).

## A. Needs agreement from other packages

1. **WEB — the body hash is declared up front (§3 "توقيع على ترويسات + sha256 للجسم بالبث").** Built: the BFF signs the usual canonical
   string with the body hash taken from a new signed header `x-svc-content-sha256` (lowercase hex sha256 of the exact body), and the API
   verifies the streamed body against it, holding the last chunk back from the engine until it matches. Why: it keeps the existing
   wire format and test vectors of `safwan-svc-v1` unchanged (only the source of the hash moves), keeps every HMAC property (the body is
   still bound), and lets the engine hop be signed the same way (below); a trailer scheme would need trailer support in Node `fetch`,
   uvicorn and the engine, none of which have it. **Consequence for WEB:** the BFF must know the sha256 before it starts sending; it
   cannot compute it without buffering, so the browser computes it (`crypto.subtle.digest("SHA-256", await file.arrayBuffer())`, async,
   off the main thread in WebKit; 15 MB is fine on an iPhone) and sends it with the upload (e.g. `X-Content-SHA256`); the BFF checks its
   shape, passes it on and signs it. A browser that sends a wrong hash gets 400 `digest_mismatch` and nothing is stored.
2. **ENG-1 — the engine hop.** `POST /app/v1/files?idem=<API file id, a lowercase UUID>[&ext=<hint>]`, streamed body,
   `Content-Length`, and `X-Basht-Content-SHA256` = the declared hash (signed, `basht-bridge-v1`, when signing is configured). The engine
   must (a) hash while writing `.part` and commit only on an exact length + hash match, (b) discard a short body (the API drops the
   connection mid-body when the request is not what was signed, timed out or was abandoned), (c) answer 201 with `file.size` and
   `file.sha256` of what it stored (the API refuses any other 201 and deletes that id). Same `idem` + same bytes = same `id`.
3. **ENG-1 — `ext` hint (addition).** `&ext=` is the extension of the owner's original name, only from the closed list `pdf txt text log
   md markdown csv json docx xlsx pptx xls`, never the name. Why: text kinds (txt/md/csv/json) cannot be told apart from bytes alone;
   the engine may ignore it and must still decide from the bytes.
4. **ENG-1 — `retryAfter`.** The API reads `retryAfterMs` (milliseconds) or, failing that, `retryAfter` as **seconds** (HTTP convention),
   and answers `retry_after_ms`. Please use `retryAfterMs` to remove the ambiguity.
5. **ENG-1 — download without `?name=`.** §2.2 has the API pass the name in `GET /files/:id?name=`; built: the API never sends the name to
   the engine (it would reach the engine's access logs, against §0) and writes `Content-Disposition` itself from the database. The
   engine's own `Content-Disposition` is ignored. The API needs from the engine only the bytes, status 200 and a `Content-Length` equal
   to the stored size.
6. **ENG-1 — `files` on resend.** A same-id resend of an `unknown` send (`POST /threads/:tid/sends/:k/resend`) carries the same `files`
   (engine ids) as the original; a successor (new id after a definite refusal) carries them on `POST /threads/:tid/send`. A definite
   refusal must leave the engine's files sendable again (the API stages them again).
7. **WEB — deadlines (settled after review).** The API allows 120 s for the body, then waits up to 180 s for the engine's answer
   (15 s extractor slot + 130 s extractor + precheck). **The BFF's deadline for the upload route is 330 s (browser XHR 360 s).**
8. **WEB — early answers.** The API may answer an upload before reading its body (an idempotent retry 200, 4xx refusals, 429 busy) and
   then the server closes the connection. The BFF's streamed `callBackend` must read the answer even when its own body upload is cut.

## B. Shapes as built (additions; nothing in the contract removed)

9. File ids are the API's lowercase UUIDs (like `client_msg_id`), derived from the Idempotency-Key: `uuid5(ns, "<account>:<key>")`.
   `Idempotency-Key` is **required** (a lowercase UUID). No idempotency column is needed.
10. Upload answer: the contract's `{id, name, kind, mime, size, extract, expiresAt}` plus `direction, state, thread, createdAt, available`;
    `201` when created, `200` + `existing: true` for a retry (same key and bytes); same key, other bytes: 409 `conflict`.
11. List items add `state` and `extract`; the first page adds `quota: {used_bytes, daily_bytes}`.
12. Download: `404 gone` for a deleted file or one the engine no longer has (vs `not_found` for an unknown/other account's id). A name
    whose extension does not match the stored kind gets the kind's extension appended on download.
13. Delete answers `{id, deleted: true, engine_deleted}`; the row is marked first, then the engine is asked (§6 of the API doc).
14. Search: with `types` present every row carries `type` (`"message"` rows keep all B6 fields); without `types` the answer is the B6 one
    exactly. A file row: `{type:"file", file_id, name, kind, tid, at}`.
15. Capabilities: `files_v1`, `files_office`, `files_ocr` exist in `capabilities` **only while `BASHT_FILES` is on** (absent = false), so
    the B6 view is unchanged with the flag off; the limits are a top-level `files` object of `/engine-status`
    (`max_files, max_file_bytes, max_total_bytes, daily_bytes, kinds`), present only while `files_v1` is true.
16. Send refusals with files: the closed list in `docs/BASHT-B7-API.md` §2 (400 `files_unavailable` / `too_many_files` /
    `duplicate_file` / `bad_file_id`, 404 `file_not_found`, 409 `file_unavailable` with reason, 413 `files_too_large`). The send answer
    adds `send.files: [{id, n, name, kind, size}]`.
17. Names: longer than 255 bytes are **shortened** (extension kept), not refused; the header may carry up to 1024 bytes (3072 encoded
    characters). Reserved characters `<>:"|?*` become `_`.
18. Quota: rolling 24 h per account (not calendar day), every upload counted including deleted ones; 429 `quota` with `limit`.
19. Migration 0009 additions beyond §3: the composite key `(account_id, client_msg_id)` → `basht_sends`, the partial unique
    `(account_id, client_msg_id, n)`, the state-transition trigger and the column checks (see the API doc §5). The index on
    `(account_id, created_at DESC)` also carries `id DESC` (keyset paging).
20. State `failed` is never set by the B7 API (reserved for ENG-3 / verify-files); `out` rows are not written yet ([L7]).
21. The legacy path refuses any body that names `files` (400 `files_not_supported`), not only a non-empty list.
22. `extract`: a `truncated: true` without any `*_truncated` warning gets `text_truncated` added (§0 "no silent truncation").

## C. After the independent review of 7c63aef

23. **ENG-1 — the send echo is required.** A 202 for a send with files must carry `files: [{id, n, name?}]` exactly as the request's
    engine ids in order; otherwise the API stages the files again and answers 502 `files_not_delivered` (with the accepted `send`).
    The capability is read fresh (no cache) before every send that carries files.
24. **WEB — text cap with files.** With files the message text is at most 7,000 characters: 400 `message_too_long_with_files`
    (`limit: 7000`). Without files the limit stays 8,000.
25. **ENG-1 — `sendBytes` (question).** The frame budget (18,874,368 bytes, photos included) counts a derived file by the size of the text
    the engine will send. The API reads it from `file.sendBytes` (preferred) or `extract.sendBytes` of the upload answer; until the engine
    reports it, Office files and OCR-read PDFs count as `min(size, 184,096)` (the engine's derived-text cap, lab L10). Please confirm the
    field name.
26. **ENG-1 — definite upload refusals.** `conflict`, `idem_reused` (409), `digest_mismatch`, `incomplete` (400), `length_required` (411)
    are mapped to 409 `conflict` / 400 `bad_request`+reason / 411 `length_required`; never 502.
27. Extract warning `transcoded` passes through (and is documented with the capabilities).
28. `POST /files/list` accepts `kinds: [...]` (1..8 of the closed list) besides `kind`.
29. `/engine-status` `files` passes the engine's `/status` `files.usage = {count, bytes}` and `files.stagedCount` (or
    `files.usage.stagedCount`) through, only while `files_v1`; absent or malformed = omitted.
30. **Settled with ENG-1:** the engine returns `file.sendBytes` for every kind (upload 201, idempotent repeat, `GET /files/:id/meta`). The
    API uses it for every file whenever present (stored in `extract.sendBytes` at upload, not re-read at send time); the size / derived-cap
    fallback is only for an engine that omits it. Same rule and wording as the engine's `docs/BASHT_FILES.md` "Message total".
31. First-bytes check aligned with the engine's transcoding: a file named as text may be UTF-16 (BOM) or 8-bit non-UTF-8 text without NUL
    (Windows-1256); only files not named as text must be UTF-8.
