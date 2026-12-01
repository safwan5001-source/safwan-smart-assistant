# B7 — web package (W): contract clarifications and deviations

Everything here is additive and behind `capabilities.files_v1` (the API's `/engine-status`): without it the app is the pre-B7 app — the
«+» sheet, `/files`, a message's media and the global search render exactly as before (pinned in `apps/web/tests/b7-ui.test.ts` against
copies of the pre-B7 components in `apps/web/tests/fixtures/pre-b7/`, and in `e2e/chat-ui/b7-flag-off.spec.mjs` on the real API with
`BASHT_FILES` off). Aligned with the API package as built (`docs/BASHT-B7-API.md`, `docs/B7-API-CONTRACT-CHANGES.md` of branch
`b7-api`), which overrides CONTRACT v1 where they differ. The B7 e2e specs run on that **real** API (no test double between the BFF and
the API) with `B7_API_DIR=<a checkout carrying it>` until the merge; afterwards this repository's API is used by itself.

## Wire, as the web implements it

1. **Upload, browser → BFF.** `POST /api/basht/files`, raw body, `Content-Type: application/octet-stream`, `Content-Length` (1..15,000,000),
   `Idempotency-Key` (a lowercase UUID, ONE per file, kept across retries and «أكمل الرفع»; a new one only when a staged copy became
   unusable and the file is uploaded again), `X-File-Name` (percent-encoded UTF-8, the stem shortened to ≤ 255 bytes with the extension
   kept), and `X-Content-SHA256`: the file's sha256, computed in the browser with WebCrypto (`crypto.subtle.digest`, async; the chip says
   «يجهّز…»; without WebCrypto the chip says so in Arabic and nothing is sent).
2. **Upload, BFF → API.** The body is streamed (never buffered whole), counted and hashed on the way; the browser's hash goes to the API as
   the SIGNED `x-svc-content-sha256` (the canonical string's body hash = that value: `service-signature.ts` `bodyHash`). A body longer or
   shorter than declared, or with another hash, is ERRORED upstream before its end (the API never gets it whole; the browser gets
   `length_mismatch` / `digest_mismatch`). Deadline 280 s (API: 120 s body + 140 s engine); XHR timeout 300 s. The API may answer EARLY
   (a retry `200 existing`, a refusal, `429 busy`) and close: `uploadBackend` surfaces that answer, and the BFF drains (reads and drops,
   ≤ 60 s) the rest of the browser's body before answering, so the phone receives it cleanly. The browser's abort tears the upstream
   request down mid-body.
3. **Answers to the browser.** `201` / `200 + existing` `{ file: {id, name, kind, mime, size, expiresAt}, extract }`; refusals
   `{ error, reason?, retryAfter? (seconds, from retry_after_ms) }` with `Retry-After`. Codes: `length_required` 411, `too_large` 413,
   `unsupported_type` 415 (+ `reason` image|archive|markup|binary|legacy_office|mismatch), `empty` / `bad_name` / `bad_request` /
   `digest_mismatch` / `length_mismatch` / `ambiguous_length` / `incomplete` 400, `request_timeout` 408, `conflict` 409 (+ `deleted`),
   `macro_rejected` / `encrypted` / `corrupt` / `unsafe` 422, `busy` / `quota` / `rate_limited` 429, `storage` 507,
   `engine_unavailable` / `basht_unavailable` 503, `files_unavailable` 404. Each has its own Arabic sentence (`lib/basht-files.ts`
   `uploadErrorText`); `busy`, timeouts, cut uploads and mismatches offer «إعادة المحاولة» with the same key.
4. **BFF limits.** Own budget: 20 uploads/min per owner (sends keep their 30/min); at most 3 uploads streaming through one BFF process
   (the 4th: `429 busy`). Every document route is 404 `files_unavailable` unless the API's status says `files_v1` (read at most every
   30 s; an API 404 on a files route shuts the door until the next read) — an upload never starts streaming into a shut door.
5. **Download.** `GET /api/basht/files/<id>` streams the API's bytes (≤ 20 MiB), re-emits a strict `Content-Disposition` (from the API's
   `filename*`), `nosniff`, `CSP: default-src 'none'; sandbox`, `no-store`, `charset=utf-8` for text; `/api/basht/files/:id` is also on
   next.config's media-CSP list. `404 gone` / `not_found` → 404.
6. **Library.** `POST /api/basht/files/list {direction?, kind?, q?, thread?, before?, limit≤50}` → `{items, next, quota?: {usedBytes,
   dailyBytes}}`; `POST /api/basht/files/delete {id}` → `{deleted, engineDeleted?}`.
7. **Send.** `files: [id]` (≤ 3, distinct UUIDs, attach order) on thread send/resend; a message may be documents only. Refusals passed
   on: `file_not_found` 404, `file_unavailable` 409 (+ deleted|sent|expired|failed|other_send), `bad_request` (+ too_many_files |
   duplicate_file | bad_file_id | files_unavailable), `too_large` (+ files_too_large). A refusal that makes a staged id unusable
   (not found / deleted / sent / expired / failed / other_send) uploads that file again from the phone (a new key) and says so.
8. **History / search / capabilities.** Media items of kind `file` with `file_id` / `extract` become `fileId` / a validated `extract`
   (every other row untouched). Search: `types` forwarded only when the browser sends it («رسائل» sends none: the B6 request exactly);
   file hits returned separately as `files: [{type, fileId, name, kind, tid, at}]`. Capabilities: `files_v1`, `files_office`,
   `files_ocr`; limits from the API's top-level `files: {max_files, max_file_bytes, max_total_bytes}` (or the engine's
   `attachments.files`).

## Deviations / decisions (W)

9. **Uploads happen when picked, not when sent**, so the extractor's warnings are on the chip BEFORE the send (CONTRACT §6); the send
   waits for uploads in flight («انتظر اكتمال رفع الملفات») and refuses with a clear line while one failed / is paused.
10. **One upload at a time per conversation** (sequential queue): simpler progress, gentler on a phone's link, and the API allows 2
    per process anyway.
11. **Cancel after the last byte left the phone** does not abort (the server could not tell and would keep it): the chip disappears at
    once, the answer is awaited and that staged copy is deleted (`files/delete`). Removing a ready chip deletes its staged copy too.
12. **Background / offline.** Going offline pauses the upload under way (aborted gently); a connection cut while the page was hidden
    reads as a pause. Both show «أكمل الرفع» (never restarted by itself); a visible upload with no progress for 45 s is paused too.
13. **Office without `files_office`**: Word/Excel/PowerPoint picked for BASHT are kept on the device (the existing «ملفاتي» path) and the
    line says «محلي فقط الآن».
14. **Independent conversations only** (coordinator decision): «إلى باشت», its picker and drag and drop exist only in an independent
    conversation with `files_v1` — never in the legacy conversation (not even in threads mode), never with the capability off.
15. **Global search «ملفات»** opens `/files?tab=basht` with the name handed over in memory + this tab's sessionStorage (read once,
    removed): never in a URL.
16. **The usage meter** shows the library's size from the status (`files.usage {count, bytes}`, passed on by the API with files_v1)
    against the 2 GB soft limit (warn 70%, danger 85%); without it, the API's rolling 24 h upload quota (`quota` of the first list page).
17. **Nothing of B7 is stored on the device**: no IndexedDB, no cache; the `basht-attachments-v1` prefix is never used; sign-out stops and
    forgets the upload queues.

## Fix round (coordinator decisions, the API's latest changes)

18. **Retry of a failed turn with documents** sends the TEXT only (never the `sent` ids: they reached the conversation with the original
    message); the retry bar says «المستندات باقية في سياق المحادثة من رسالتك الأصلية؛ تُعاد كتابتك وحدها.». A failed turn of documents
    only offers no retry.
19. **Staged files** (uploaded, never sent) are in the library, labelled «لم تُرسل بعد · تُحذف تلقائيًا <time>» (`expiresAt`, else 24 h
    after upload) with «احذفه الآن».
20. **`kinds`** (≤ 8) on `files/list` for «نصوص» (txt, md, json) and «جداول» (csv, xlsx, xls); the page still filters the loaded rows.
21. **Extract `transcoded`**: a neutral note «حُوّل ترميز الملف إلى UTF-8.» (the chip still reads «جاهز للإرسال»).
22. **7,000 characters with documents**: a counter near the cap and a refusal on the device; the API's 400 `message_too_long_with_files`
    is passed on and is a definite refusal (the draft stays).
23. **`files_not_delivered`** (502, or 409): the BFF's send call reads a 502 body for this one code (`callBackend` `read502`, sends only);
    the browser treats it as definite for the documents: «لم تصل المرفقات، أعد المحاولة», the draft and the chips stay (the API stages
    the ids again; the next send carries them). Note: the TEXT of that turn did reach the engine (its run is real), so a resend repeats it.
24. **Definite engine refusals on upload** (409 `conflict` / `idem_reused`, 400 `bad_request` + `digest_mismatch` | `incomplete`,
    411 `length_required`) have their own Arabic text and are never offered as «إعادة المحاولة» (the owner removes and picks the file again).

## Open questions

- (from 23) `files_not_delivered` after the engine accepted the turn: resending repeats the owner's text in the conversation. If that is
  not wanted, the API could offer a «files only» follow-up, or the web could resend the documents alone with a short fixed text.

- **Names in the access log.** The download URL carries the file id (random, opaque), as the API doc notes.
