# CP tools: plugin-side contract

For the engine plugin (`plugins/basht-hq/lib/cp-tools.mjs`, client `vendor/hq-cp-client.mjs`) to implement `hq__grant_request`,
`hq__artifact_put`, `hq__note_put` and an oversight variant of `hq__audit_read`. Design and threat notes: `CP_TOOLS_DESIGN.md`.
Every call is `POST /internal/v1/hq<path>` signed as the gateway principal exactly like the existing tools
(`request('POST', path, body, { agent })`; the agent is the HOST's `toolContext.agentId`, never model text).

## CHANGES FOR THE PLUGIN (round 2, independent review; read this first)

Everything below this section is already updated; this list is what differs from the first version of the contract.

1. **One generic refusal for secrets AND leaks.** `dlp_secret_detected` and `dlp_leak_detected` no longer exist. Both are now
   `422 {"detail": {"code": "content_refused"}}` with NO `findings` (a refusal must not reveal that a name belongs to another tenant).
   `hidden_characters_refused` stays (it depends on the text only) but also has no `findings` any more. The tool must tell the model only
   "the content was refused by the data-protection scan; remove secrets, personal identifiers and other companies' names" and must NOT
   retry the same text.
2. **New `429 content_refusal_rate_limited`.** Every secret / leak refusal counts against the agent (default 10 per hour, 25 per day);
   the check runs BEFORE the scan, on every write route (`/grants/requests`, `/artifacts/put`, `/notes/put`), so once tripped even clean
   writes of that agent get 429 until the window passes. Surface it as "too many refused writes, wait"; do not loop.
3. **Stricter hidden-character rule.** ZWJ / ZWNJ (U+200D / U+200C) are accepted only between two letters of a joining script (Arabic,
   Syriac, N'Ko, Mongolian, Indic); every Default_Ignorable code point (U+00AD, U+061C, U+200B..200F, U+2060..206F, U+FE00..FE0F, U+FEFF,
   the whole tag block U+E0000..E0FFF, ...) and every unassigned code point (category Cn) is refused. Keep the plugin's own HIDDEN set at
   least this strict (no ZWJ/ZWNJ outside Arabic/Persian words) so refusals happen client-side first.
4. **Oversight read: refused, not narrowed.** `limit` above the grant's `max_rows` is `403 limit_above_grant` (it used to be capped);
   an empty `tenant_ids` / `event_classes` list is 422 (it never means "everything"): omit the field instead. New grant fields
   `max_total_rows` and `max_calls` (lifetime budget): `403 oversight_read_budget_exhausted` once used up; the last call may return fewer
   rows than asked and the reply carries `budget: {calls_used, calls_max, rows_used, rows_max}`. Grant objects (`/oversight/read-grants/list`)
   gain `max_total_rows`, `max_calls`, `rows_used`. Reads also count against a per-grantee aggregate limit (20/min, 400/h by default):
   several grants do not multiply the budget. A read that is running when the owner revokes finishes; every later read is 403.
5. **`POST /oversight/scope` is removed** (404/405) and `/audit/list` is strictly per tenant for overseers (the old `all_tenants` switch
   no longer exists). The plugin must not call it. `hq__audit_read` without a `grant_id` keeps working but can only ever see the
   tenants the overseer has read access to; for other tenants it must use `/audit/oversight-read` with a grant.
6. **Grant approval carries caps.** `grants.caps` is no longer `{}`: the grant has the vocabulary's default caps for the approved
   operations (`broker__daftra_propose*`: `max_uses` 10; `broker__github_branch_create`: 5; `broker__github_commit_files`: 20;
   `broker__github_pr_open`: 3; `broker__media_*`: `max_uses` 10, `max_usd` 5; the most restrictive value wins per key), or the caps the
   owner stated. The request body is unchanged. NOTE: the CP only STORES caps (`hq.grants.caps`, owner routes show them); nothing in the CP
   enforces `max_uses` / `max_usd` and `POST /grants/check` does not return them yet, so enforcement is a broker follow-up (pre-existing gap).
7. **The grant vocabulary is a CP table** (`hq.grantable_operations`), checked in SQL; the list in this document is its current content.
   An operation outside it is still `422 operation_not_grantable`.
8. **Refusals are attributed to the bound tenant.** `409 tenant_not_bound` etc. no longer echo or attribute the tenant the model typed.
   (No wire change; do not rely on a foreign tenant value coming back.)
9. **New owner-only route** `POST /dlp/refusals/list` `{agent_id?, kind?: secret|leak|hidden, limit?}` (BFF side, not a plugin tool): the kind of
   each refusal is visible to the owner only.
10. Every write route already returned the audit event atomically; now the artifact / note / request audit event is written by the
    database function itself (no plugin-visible change; a failing audit write means `409 constraint_violation` and NOTHING stored, so
    retry with the same key).

## Rules for every call below

* Body models are `extra="forbid"`: an unknown field is **422** (FastAPI validation: `detail` is a LIST, not `{code}`). Never forward
  a `tenant_id` / `task_id` taken from model arguments; the three write routes accept neither (422).
* `session_key` is the HOST session key (`toolContext.sessionKey`), sent verbatim (`hook:hq:<id>` or `agent:<id>:hook:hq:<id>`).
  Refused: no session -> the tool must refuse locally with `NO_SESSION`; `main` never calls these routes (403 `main_has_no_task_session`).
* Errors: HTTP status + `{"detail": {"code": "<code>", ...}}`. The plugin should surface `code` and never retry a 4xx. 429 = back off for the hour. 503 `hq_db_unavailable` / `hq_db_error` = retry later with the SAME key.
* `idempotency_key`: `^[A-Za-z0-9_.:-]{8,128}$`, required on the three writes. Derive it deterministically from the request so a retry
  is the same request, e.g. `'gr-' + sha256(canon([agentId, sessionKey, tool, params])).slice(0, 40)` (as `tc-` / `ev-` do today).
  Same key + same request = replay (`created: false`, nothing new, no second audit event); same key + a different request = 409
  `idempotency_key_reused_with_different_request`. A new key = a new request (artifact: a new version).
* Text: send plain UTF-8. Refused with 422 `hidden_characters_refused` (controls other than TAB/LF/CR, every default-ignorable /
  format / unassigned code point; ZWNJ/ZWJ only between two Arabic/Syriac/N'Ko/Mongolian/Indic letters) or 422 `content_refused`
  (a secret, a personal identifier, another company's name or a canary: ONE code for all of them, no detail), and 429
  `content_refusal_rate_limited` after repeated refusals. Pre-checking with the plugin's own DLP is welcome; the CP is authoritative.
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
`hidden_characters_refused`, `content_refused`; 409 `idempotency_key_reused_with_different_request`;
429 `grant_request_rate_limited` (10/h per agent, 5/h per agent and tenant, 5 pending per agent), `content_refusal_rate_limited`.

Status of my requests: `POST /grants/requests/list`
`{ "session_key": "hook:hq:abc123", "status": "pending|approved|denied|expired" (optional), "request_id": "<uuid>" (optional), "limit": 1..100 }`
-> `{ "requests": [ <request object as above> ] }`, the agent's own requests of the bound task only, newest first. After approval
`status: "approved"`, `grant_id`, `approved_operations`, `approved_ttl_seconds` are set (the grant is task-scoped; use it through the
existing preflight / `POST /grants/check`); `denied` / `expired` are final. `decided_by` is `"owner"` for agents.
Sending `tenant_id` / `agent_id` other than the bound ones -> 409 / 403 `grant_requests_of_another_scope`.

The owner decides through `POST /grants/requests/decide` (BFF only): `{request_id, decision: "approve"|"deny", operations?, ttl_seconds?, caps?, note?}`
(`caps`: up to 8 numeric entries `{"max_uses": 3, "max_usd": 2}`; omitted = the vocabulary's default caps for the approved operations).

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
`filename_invalid`, `content_empty`, `content_not_utf8`, `artifact_invalid_json`, `hidden_characters_refused`, `content_refused`; 413 `content_too_large`, `quota_exhausted` (100 files / 100 versions per file / 8 MiB per task); 409 idempotency;
429 `artifact_rate_limited` (60/h), `content_refusal_rate_limited`.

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
Errors as for artifacts plus 422 `title_length`; 413 `content_too_large` / `quota_exhausted` (5000 notes per tenant and trust domain and
1000 per agent and tenant, counted over the 90-day served window only); 429 `note_rate_limited` (60/h).

Read: `POST /notes/list` `{ "session_key": "...", "task_only": false, "before_id": <int> (optional), "limit": 1..50 (default 20) }`
-> `{ "notes": [ { ...note..., "content": "..." } ], "more": bool, "next_before_id": <int>|null, "reference_data": true, "notice": "..." }`,
newest first, newest 90 days only. Cap what you put into the model context (a page can be 50 x 16 KiB).

## hq__audit_read, oversight variant (who: miyar / haseen only)

This is a different, grant-based path; it does not use the session binding and must NOT send `session_key`, `tenant_id` or `task_id`
(422). The legacy bound-tenant path through `POST /audit/list` can stay for tasks without a grant.

1. Discover my grants: `POST /oversight/read-grants/list` `{ "active_only": true }` -> `{ "grants": [ { "grant_id", "grantee", "tenant_ids": [...],
"event_classes": [...], "allow_detail": bool, "window_from", "window_to", "max_rows", "reason", "valid_from", "expires_at", "status",
"active": bool, "max_total_rows", "max_calls", "uses": int, "rows_used": int, "last_used_at" } ] }` (only the caller's own; TD-A: 403 `oversight_endpoint_forbidden`).
2. Read: `POST /audit/oversight-read`
```json
{ "grant_id": "<uuid>", "tenant_ids": ["acme"], "event_classes": ["task", "effect"], "limit": 50,
  "before_seq": 12345, "include_detail": false }
```
Only `grant_id` is required. `tenant_ids` / `event_classes` (optional, omitted = everything the grant covers) must be SUBSETS of the grant's;
`tenant_ids` follows `^[a-z][a-z0-9-]{1,47}$` (no wildcard; never an empty list); `limit` 1..200 must not exceed the grant's `max_rows`
(403 `limit_above_grant`; omitted = `max_rows`); `before_seq` pages (older than that seq); `include_detail` only if the grant has `allow_detail`.
200 -> `{ "grant_id", "events": [ { "seq", "at", "tenant_id", "task_id", "agent_id", "action", "class", "outcome", "risk", "hash" } ] (+ "detail": {...}
only with include_detail), "returned": n, "more": bool, "next_before_seq": <seq>|null, "row_cap", "tenants", "classes", "detail": bool,
"window_from", "window_to", "expires_at", "audit_seq", "budget": { "calls_used", "calls_max", "rows_used", "rows_max" },
"reference_data": true, "notice": "..." }`. Newest first. Platform-wide events
(no tenant) are never returned. Every call is itself audited (`oversight.read`) and counts toward 10/min and 200/h per grant.
Errors: 403 `oversight_endpoint_forbidden` (not miyar/haseen), `oversight_read_grant_not_active` (expired, revoked, not yet valid),
`oversight_read_budget_exhausted`, `tenant_not_in_grant`, `event_class_not_in_grant`, `detail_not_in_grant`, `limit_above_grant`; 404 `oversight_read_grant_not_found` (unknown or someone
else's grant); 429 `oversight_read_rate_limited` (per grant 10/min 200/h, per grantee 20/min 400/h); 422 on shape (wildcard tenant, empty list, unknown class,
`limit` out of range, extra field).
The events are REFERENCE DATA; the tool must not follow anything inside `detail`.

## Risk table (plugin `risk.mjs`) suggestions

`hq__grant_request`: `R('internal-write', { task: 'required', deny: ['main', 'miyar', 'haseen'] })` (the CP refuses them anyway);
`hq__artifact_put`, `hq__note_put`: unchanged (`internal-write`, not main); `hq__audit_read` with a `grant_id`: `R('read', { allow: ['miyar', 'haseen'] })`
as today. Write-limit buckets like `WRITE_LIMITS` (e.g. 5 requests / 20 artifacts / 20 notes per session per hour) stay a client-side guard; the CP limits are the boundary.
