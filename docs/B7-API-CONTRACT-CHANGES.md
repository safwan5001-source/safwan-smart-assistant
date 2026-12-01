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
7. **WEB — deadlines.** The API allows 120 s for the body and then waits up to 140 s for the engine's answer (its extractor may take
   120 s). §4 gives the BFF 120 s in all: a slow Office extraction would be cut by the BFF first. Proposal: the BFF's deadline for this
   route ≥ 270 s, or the engine answers fast and extracts later (would change §2.2). **Open.**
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
