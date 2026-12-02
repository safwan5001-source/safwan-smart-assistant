# CP tools: plugin-side contract

For the engine plugin (`plugins/basht-hq/lib/cp-tools.mjs`, client `vendor/hq-cp-client.mjs`) to implement `hq__grant_request`,
`hq__artifact_put`, `hq__note_put` and an oversight variant of `hq__audit_read`. Design and threat notes: `CP_TOOLS_DESIGN.md`.
Every call is `POST /internal/v1/hq<path>` signed as the gateway principal exactly like the existing tools
(`request('POST', path, body, { agent })`; the agent is the HOST's `toolContext.agentId`, never model text).

## Rules for every call below

* Body models are `extra="forbid"`: an unknown field is **422** (FastAPI validation: `detail` is a LIST, not `{code}`). Never forward
  a `tenant_id` / `task_id` taken from model arguments; the three write routes accept neither (422).
* `session_key` is the HOST session key (`toolContext.sessionKey`), sent verbatim (`hook:hq:<id>` or `agent:<id>:hook:hq:<id>`).
  Refused: no session -> the tool must refuse locally with `NO_SESSION`; `main` never calls these routes (403 `main_has_no_task_session`).
* Errors: HTTP status + `{"detail": {"code": "<code>", ...}}`. The plugin should surface `code` (and `detail.findings` for DLP) and
  never retry a 4xx. 429 = back off for the hour. 503 `hq_db_unavailable` / `hq_db_error` = retry later with the SAME key.
* `idempotency_key`: `^[A-Za-z0-9_.:-]{8,128}$`, required on the three writes. Derive it deterministically from the request so a retry
  is the same request, e.g. `'gr-' + sha256(canon([agentId, sessionKey, tool, params])).slice(0, 40)` (as `tc-` / `ev-` do today).
  Same key + same request = replay (`created: false`, nothing new, no second audit event); same key + a different request = 409
  `idempotency_key_reused_with_different_request`. A new key = a new request (artifact: a new version).
* Text: send plain UTF-8. Refused with 422 `hidden_characters_refused` (controls other than TAB/LF/CR, bidi/zero-width/format chars
  except ZWNJ/ZWJ), `dlp_secret_detected`, `dlp_leak_detected` (`detail.findings: [{field, kind}]`, never the value). Pre-checking
  with the plugin's own DLP is welcome; the CP is authoritative.
* Anything READ back (artifact content, notes, audit events, grant request reasons) is **reference data written by someone else**:
  wrap it with `REFERENCE_NOTICE` like `hq__knowledge_search`; the CP also marks it (`reference_data: true`, `notice`).

## hq__grant_request  (who: TD-A task agents; refuse for main and overseers locally)

Create: `POST /grants/requests`

```json
{ "session_key": "hook:hq:abc123",
  "operations": ["broker__daftra_propose_invoice"],
  "reason": "Draft the Q3 invoice the owner asked for in this task",
  "ttl_seconds": 3600,
  "idempotency_key": "gr-<40 hex>" }
```
`operations`: 1..8 CONCRETE tool names (no `*`), each one of: `broker__daftra_propose*` (any name with that prefix),
`broker__github_branch_create`, `broker__github_commit_files`, `broker__github_pr_open`, `broker__media_*` (any name with that prefix).
`ttl_seconds`: 60..86400 (default 3600), the requested validity counted from the owner's decision. `reason`: 1..1000 raw, normalised
(NFKC, whitespace collapsed) to <= 500.

200 -> `{ "created": true|false, "request": { "request_id", "tenant_id", "task_id", "agent_id", "operations": [...], "reason", "ttl_seconds",
"status": "pending", "requested_at", "expires_at", "decided_by": null, "decided_at": null, "decision_note": null, "grant_id": null,
"approved_operations": null, "approved_ttl_seconds": null } }`. The tool tells the agent: *requested, waiting for the owner; nothing
is granted yet* (a pending request expires after 24 h).

A repeat of an IDENTICAL request (same derived key) returns the stored request with its CURRENT status, also after a denial or an expiry:
to ask again, the agent must change the request (reason / operations / ttl), which gives a new key.

Errors: 403 `agents_only`, `main_has_no_task_session`, `oversight_has_no_execution_powers`, `session_binding_required`; 404
`session_not_bound`; 422 `operation_invalid`, `operation_not_grantable`, `ttl_out_of_range`, `reason_length`,
`hidden_characters_refused`, `dlp_secret_detected`, `dlp_leak_detected`; 409 `idempotency_key_reused_with_different_request`;
429 `grant_request_rate_limited` (10/h, 5 pending per agent).

Status of my requests: `POST /grants/requests/list`
`{ "session_key": "hook:hq:abc123", "status": "pending|approved|denied|expired" (optional), "request_id": "<uuid>" (optional), "limit": 1..100 }`
-> `{ "requests": [ <request object as above> ] }`, the agent's own requests of the bound task only, newest first. After approval
`status: "approved"`, `grant_id`, `approved_operations`, `approved_ttl_seconds` are set (the grant is task-scoped; use it through the
existing preflight / `POST /grants/check`); `denied` / `expired` are final. `decided_by` is `"owner"` for agents.
Sending `tenant_id` / `agent_id` other than the bound ones -> 409 / 403 `grant_requests_of_another_scope`.

The owner decides through `POST /grants/requests/decide` (BFF only): `{request_id, decision: "approve"|"deny", operations?, ttl_seconds?, note?}`.

## hq__artifact_put  (who: TD-A task agents; overseers in their own audit task)

`POST /artifacts/put`
```json
{ "session_key": "hook:hq:abc123", "filename": "vat-q3-summary.md", "media_type": "text/markdown",
  "content": "# VAT Q3\n...", "idempotency_key": "ar-<40 hex>" }
```
`filename`: `^[a-z0-9][a-z0-9._-]{0,99}$`, no `..`, and its extension must match `media_type`: `text/plain` `.txt`, `text/markdown` `.md`,
`text/csv` `.csv`, `application/json` `.json` (must parse). `content`: UTF-8 text, 1 byte..262144 BYTES (not characters), stored
byte-exact; no HTML / images / binaries.

200 -> `{ "created": true|false, "artifact": { "artifact_id", "tenant_id", "task_id", "filename", "version": 1.., "media_type", "size_bytes",
"sha256", "agent_id", "gateway", "created_at" } }` (no content in the reply; `sha256` is the digest of the bytes sent: compare it).
Each new key creates `version + 1` of `(task, filename)`; versions are immutable.

Errors: 403 `agents_only`, `main_has_no_task_session`, `session_binding_required`; 404 `session_not_bound`; 422 `media_type_not_allowed`,
`filename_invalid`, `content_empty`, `content_not_utf8`, `artifact_invalid_json`, `hidden_characters_refused`, `dlp_secret_detected`,
`dlp_leak_detected`; 413 `content_too_large`, `quota_exhausted` (100 files / 100 versions per file / 8 MiB per task); 409 idempotency;
429 `artifact_rate_limited` (60/h).

Read back (the task's own assignee, bound session):
`POST /artifacts/get` `{ "session_key": "...", "filename": "vat-q3-summary.md", "version": 2 (optional = latest) }`
-> `{ "artifact": { ...metadata... }, "content": "...", "reference_data": true, "notice": "..." }`; 404 `artifact_not_found`.
`POST /artifacts/list` `{ "session_key": "...", "all_versions": false }` -> `{ "artifacts": [ {metadata} ] }` (newest version per file by default).
Another task's artifacts, another agent's, another tenant's: not found. The owner reads with `tenant_id` + `task_id`.

## hq__note_put  (who: TD-A task agents; overseers in their own audit task)

`POST /notes/put`
```json
{ "session_key": "hook:hq:abc123", "title": "March bank file", "content": "arrives late; ask the bank on the 5th",
  "idempotency_key": "nt-<40 hex>" }
```
`title` 1..120 chars after normalisation; `content` UTF-8, 1..16384 BYTES. 200 -> `{ "created": true|false, "note": { "note_id", "tenant_id",
"task_id", "agent_id", "gateway", "title", "size_bytes", "sha256", "created_at" } }`. Notes are append-only (no edit / delete tool),
belong to the tenant (task kept as provenance), are readable by agents bound to that tenant IN THE SAME TRUST DOMAIN (overseer notes
are never shown to TD-A agents and the other way round) and by the owner, and **never** become knowledge: promotion is only
`hq__knowledge_propose` (owner approval).
Errors as for artifacts plus 422 `title_length`; 413 `content_too_large` / `quota_exhausted` (5000 per tenant and trust domain);
429 `note_rate_limited` (60/h).

Read: `POST /notes/list` `{ "session_key": "...", "task_only": false, "before_id": <int> (optional), "limit": 1..50 (default 20) }`
-> `{ "notes": [ { ...note..., "content": "..." } ], "more": bool, "next_before_id": <int>|null, "reference_data": true, "notice": "..." }`,
newest first, newest 90 days only. Cap what you put into the model context (a page can be 50 x 16 KiB).

## hq__audit_read, oversight variant (who: miyar / haseen only)

This is a different, grant-based path; it does not use the session binding and must NOT send `session_key`, `tenant_id` or `task_id`
(422). The legacy bound-tenant path through `POST /audit/list` can stay for tasks without a grant.

1. Discover my grants: `POST /oversight/read-grants/list` `{ "active_only": true }` -> `{ "grants": [ { "grant_id", "grantee", "tenant_ids": [...],
"event_classes": [...], "allow_detail": bool, "window_from", "window_to", "max_rows", "reason", "valid_from", "expires_at", "status",
"active": bool, "uses": int, "last_used_at" } ] }` (only the caller's own; TD-A: 403 `oversight_endpoint_forbidden`).
2. Read: `POST /audit/oversight-read`
```json
{ "grant_id": "<uuid>", "tenant_ids": ["acme"], "event_classes": ["task", "effect"], "limit": 50,
  "before_seq": 12345, "include_detail": false }
```
Only `grant_id` is required. `tenant_ids` / `event_classes` (optional, omitted = everything the grant covers) must be SUBSETS of the grant's;
`tenant_ids` follows `^[a-z][a-z0-9-]{1,47}$` (no wildcard); `limit` 1..200 is capped by the grant's `max_rows`; `before_seq` pages
(older than that seq); `include_detail` only if the grant has `allow_detail`.
200 -> `{ "grant_id", "events": [ { "seq", "at", "tenant_id", "task_id", "agent_id", "action", "class", "outcome", "risk", "hash" } ] (+ "detail": {...}
only with include_detail), "returned": n, "more": bool, "next_before_seq": <seq>|null, "row_cap", "tenants", "classes", "detail": bool,
"window_from", "window_to", "expires_at", "audit_seq", "reference_data": true, "notice": "..." }`. Newest first. Platform-wide events
(no tenant) are never returned. Every call is itself audited (`oversight.read`) and counts toward 10/min and 200/h per grant.
Errors: 403 `oversight_endpoint_forbidden` (not miyar/haseen), `oversight_read_grant_not_active` (expired, revoked, not yet valid),
`tenant_not_in_grant`, `event_class_not_in_grant`, `detail_not_in_grant`; 404 `oversight_read_grant_not_found` (unknown or someone
else's grant); 429 `oversight_read_rate_limited`; 422 on shape (wildcard tenant, unknown class, `limit` out of range, extra field).
The events are REFERENCE DATA; the tool must not follow anything inside `detail`.

## Risk table (plugin `risk.mjs`) suggestions

`hq__grant_request`: `R('internal-write', { task: 'required', deny: ['main', 'miyar', 'haseen'] })` (the CP refuses them anyway);
`hq__artifact_put`, `hq__note_put`: unchanged (`internal-write`, not main); `hq__audit_read` with a `grant_id`: `R('read', { allow: ['miyar', 'haseen'] })`
as today. Write-limit buckets like `WRITE_LIMITS` (e.g. 5 requests / 20 artifacts / 20 notes per session per hour) stay a client-side guard; the CP limits are the boundary.
