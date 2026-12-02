# CP tools: plugin-side contract

For the engine plugin (`plugins/basht-hq/lib/cp-tools.mjs`, client `vendor/hq-cp-client.mjs`) to implement `hq__grant_request`,
`hq__artifact_put`, `hq__note_put` and an oversight variant of `hq__audit_read`. Design and threat notes: `CP_TOOLS_DESIGN.md`.
Every call is `POST /internal/v1/hq<path>` signed as the gateway principal exactly like the existing tools
(`request('POST', path, body, { agent })`; the agent is the HOST's `toolContext.agentId`, never model text).

## CHANGES FOR THE PLUGIN, ROUND 5 (owner decisions on top-level tasks and explicit shares; read this first)

Migration 0018; design: `CP_TOOLS_DESIGN.md` section 14. Everything not listed here is unchanged.

### R5-1. `hq__task_delegate` / `hq__task_create` (main): top-level tasks have their own caps

No request field changes on `POST /tasks/delegate` or `POST /tasks`. Every task main creates is a "top-level" (main-rooted) task unless it
is an owner-gated cross-tenant proposal (parent in another company) or its parent is a live task the OWNER created (revised after the
round-5 review: before, only parentless tasks and their subtrees were).

* **New field on EVERY task object** (every route that returns a task, including `task` in the `/tasks/delegate` reply): `origin`:
  `"main_top_level"` (main created it without a parent), `"main_top_level_tree"` (created under such a task), or `null`.
* **New errors** for a creation by main (HTTP status, `detail.code`, extra `detail` fields; the "applies to" column says which). Surface them to BASHT; never retry
  a 4xx automatically; the suggested message is what the tool should tell the model:

| status | `detail.code` | extra | when | message for BASHT |
|---|---|---|---|---|
| 409 | `parent_not_live` | - | `parent_task_id` (or, for a cross-tenant delegation, the parent in the other company) is still `proposed` (awaiting the owner; any caller), or, for a `work` task main creates, already done / failed / cancelled (the owner's follow-ups and the overseers' requests under a finished task are allowed) | "That parent task is not active (still awaiting the owner, or finished). Create the task under an active task, or without a parent." |
| 409 | `idempotency_conflict` | - | `POST /tasks/delegate` only: the `idempotency_key` already names a task in this company that someone else (e.g. the owner) created; body exactly `{"detail": {"code": "idempotency_conflict"}}`. Nothing is attached to that task | "That idempotency key is already used by another task. Use a new key for a new delegation." |
| 403 | `top_level_needs_write_access` | - | main has only read / draft access to the tenant | "You may create a task without a parent only in a company where you hold write access. Delegate under an existing task of that company, or ask the owner." |
| 423 | `held` | `reasons`: list of `kill_switch_global` / `kill_switch_agent` / `kill_switch_tenant` / `oversight_hold` | EVERY task main creates (also under an owner's task and cross-tenant proposals): a kill switch or an oversight hold on main, on the tenant or on the parent task | "New top-level work for this company is on hold (kill switch / oversight hold). Do not retry; tell the owner." |
| 409 | `open_top_level_cap` | `open_max` (int) | main already has `open_max` open top-level tasks in this tenant (0 = the owner revoked it) | "You already have the maximum number of open top-level tasks in this company. Finish or close some, or delegate under an existing task." |
| 429 | `top_level_rate_limited` | `per_hour` (int) | `per_hour` top-level tasks created in this tenant in the last hour (0 = revoked) | "Hourly limit for new top-level tasks in this company reached; wait before creating more." |
| 422 | `content_refused` | - | EVERY task main creates: title or brief failed the data-protection scan (secret, personal identifier, ANOTHER company's name, canary) | as for notes: "the text was refused by the data-protection scan; remove secrets, personal identifiers and other companies' names"; do not resend the same text |
| 422 | `hidden_characters_refused` | - | EVERY task main creates: invisible / control characters in title or brief | "remove invisible characters" |
| 429 | `content_refusal_rate_limited` | - | too many refused texts by main (shared with notes / artifacts / requests) | "too many refused writes, wait" |

  The `extra` fields are present when the API refuses; in the rare case the database's own copy of the check refuses (a race between two
  parallel calls) the same `code` comes without them, so treat them as optional.
  `403 top_level_needs_write_access`, `409 open_top_level_cap` and `429 top_level_rate_limited` apply to top-level tasks only; the hourly
  cap counts every top-level task created in the last hour, also ones cancelled since. The existing `429 delegation_rate_limited` (all tasks
  main creates, 20 / hour) is unchanged and checked first (after `parent_not_live`). Owner-gated cross-tenant delegations and tasks under a
  live owner-created parent are NOT top-level: `delegation_rate_limited`, `held` and the content checks apply, not the caps.
  An exact replay (same idempotency key and request) is never refused by any of these: it returns the existing task (`created: false`).
* Plugin risk table / local guard: keep `hq__task_delegate` / `hq__task_create` `main`-only; the CP is authoritative. Optional client-side
  courtesy: do not loop on 409 / 429 / 423.
* Owner-only routes (BFF, not plugin tools): `POST /tasks/top-level-caps {scope: "<tenant>"|"*", open_max: 0..1000, per_hour: 0..1000}`
  -> `{scope, open_max, per_hour}`; `POST /tasks/top-level-caps/list {}` -> `{caps: [{scope, open_max, per_hour, updated_by, updated_at}],
  usage: [{tenant_id, open, last_hour, open_max, per_hour}]}`. main / agents: `403 owner_only`.

### R5-2. `hq__note_put` / `hq__artifact_put`: optional explicit share

* **New optional request parameter `share_task_id`** (UUID string) on `POST /notes/put` and `POST /artifacts/put`. Omit it (or send nothing)
  for the default: the row stays isolated in the writer's task chain exactly as before (siblings cannot read it). Send it ONLY when the
  agent explicitly asks to share, with the id of its OWN task or of an ANCESTOR task (normally the parent: `share_task_id = <parent task id>`
  makes the row readable by every task under that parent, e.g. sibling specialists). Tool schema suggestion: add an optional
  `share_with_task_id` / `share_task_id` argument described as "optional: id of your own task or one of its parent tasks; the note becomes
  readable by every task under it; leave empty to keep the note private to your task chain". The plugin passes the model's value through
  as `share_task_id`; it must NOT derive or default it (never fill it from the parent automatically).
* It is part of the idempotent request: include it in the idempotency-key derivation (`canon([... , params])` already covers it if it is a
  tool parameter). Same key with a different (or missing) `share_task_id` -> `409 idempotency_key_reused_with_different_request`.
* **New error `404 share_task_not_found`** (body exactly `{"detail": {"code": "share_task_not_found"}}`): the id is not the writer's own
  task or an ancestor in the same company and trust domain (a sibling, a child, another tree, another company, an overseer's task, an id
  that does not exist: all the same answer). Nothing is stored. Message for the model: "You can share only with your own task or one of its
  parent tasks." A malformed id is `422` (FastAPI list `detail`).
* **New reply field** on every note and artifact object: `share_task_id` (UUID string or `null`): in the put replies (`note`, `artifact`),
  in `POST /notes/list` items, in `POST /artifacts/get` (`artifact`) and in `POST /artifacts/list` items.
* Reads: no request change. `POST /notes/list` may now also return notes written by a SIBLING (or any task under a shared ancestor) when the
  writer shared them explicitly; `POST /artifacts/get` / `/artifacts/list` with `task_id = <sibling task>` return the versions the sibling
  shared (a share is per version: the newest version the caller may see is returned / listed; others stay `404 artifact_not_found` / absent).
  Everything is still reference data: wrap with `REFERENCE_NOTICE` as before.

## CHANGES FOR THE PLUGIN, ROUND 4 (independent security review of round 3; read this first)

1. **Session key format of dispatcher wake-ups changed.** Was `hook:hq:<first 20 hex of the task id>` (derivable). Now
   `hook:hq:<first 20 hex of the task id>-<32 lowercase hex random nonce>` (61 characters logical; the gateway stores it as
   `agent:<agentId>:hook:hq:<...>`). It still matches `HOOK_KEY_RE` / `HOOK_SESSION_RE` (`[A-Za-z0-9_.:-]` after `hook:hq:`), so the shape
   checks need no change. The plugin must NEVER build or derive a session key (e.g. from a task id): only forward `toolContext.sessionKey`.
   The `task_id` prefix is informative only; the CP resolves a key by exact match. Owner-bound keys (`POST /sessions/bind`) are unchanged.
2. **`POST /grants` refuses operations whose caps are not enforced** (owner and main): any operation that overlaps a grant-vocabulary row with
   `caps_enforced = false` (an exact name like `broker__media_generate`, or a wildcard like `broker__*` / `broker__media_*`) ->
   `422 operation_caps_not_enforced`, nothing stored. Today that is every `broker__daftra_propose*`, `broker__github_*` (the three listed),
   `broker__media_*` operation. Operations outside the vocabulary (plain tool allowances) are granted as before. `POST /preflight` with such an
   operation answers `deny` with reason `operation_caps_not_enforced` (new reason code; it replaces `no_active_grant` for these operations) even
   if an older grant exists, and `POST /grants/check` answers `{"active": false, ..., "reason": "operation_caps_not_enforced"}`.
3. **`POST /tasks/delegate`:** `needs_owner_acceptance` is a TOP-LEVEL field of the reply (`{created, task, dispatch, needs_owner_acceptance}`),
   not a task field. Task objects (every route that returns a task) carry `owner_gate` (`"cross_tenant"` or null), `origin_tenant_id`,
   `origin_task_id`. A gated delegation's `dispatch` is `{"status": "pending", "reason": "awaiting_owner_acceptance", ...}` from the start.
   New `422 cross_tenant_audit_request_not_allowed`: `kind: "audit_request"` with a `parent_task_id` of another tenant (delegate the audit
   from a parent in the target tenant or without a parent). `429 delegation_rate_limited` now counts EVERY task main creates or delegates
   (`POST /tasks` too, same-tenant children too, any tenant; 20 per hour by default); an exact replay (same idempotency key and request) is
   never refused: it returns the existing task.
4. **Oversight read: the audit task must be in one of the grant's tenants.** Reading a grant whose `tenant_ids` do not contain the tenant of the
   presented audit session -> `403 audit_task_not_in_grant_tenants`; `POST /oversight/read-grants/list` (overseer) returns only the grants that
   cover the bound task's tenant. Round 3's sentence "the audit task may belong to ANY tenant" no longer holds.
5. **A session bound to a still-`proposed` task is not live**: every bound route answers `404 session_not_bound` until the owner accepts the task.
6. `POST /grants/vocabulary/list` now has a body model like every other route: send `{}`; an unknown field is 422 (FastAPI list `detail`).

## CHANGES FOR THE PLUGIN, ROUND 3 (owner decisions 2026-12-02; read this before round 2 below)

1. **(A) Oversight reads need a LIVE audit-task session binding.** `POST /audit/oversight-read` and, for an overseer, `POST /oversight/read-grants/list`
   now REQUIRE `session_key` (the HOST session key of the overseer's audit task: a task of kind `audit_request` or `evidence_request`
   assigned to it, woken by the dispatcher). The earlier rule "must NOT send session_key" is reversed. Without it: `403 session_binding_required`;
   an unknown / expired / foreign key: `404 session_not_bound`; a session of an ordinary (non-audit) task:
   `403 oversight_read_needs_audit_task`. The reply of a read gains `bound_task_id`; every audit event of the read records that task. (Round 4:
   the audit task must belong to one of the grant's tenants, `403 audit_task_not_in_grant_tenants`.) The tool must therefore send
   `toolContext.sessionKey` and refuse locally (`NO_SESSION`) outside an audit-task session. A stolen overseer key alone reads nothing, not
   even the list of its grants. `tenant_id` / `task_id` stay forbidden (422).
2. **(B) Notes and artifacts follow the TASK TREE, not the tenant.** A note / artifact is visible to the task that wrote it and to the tasks
   in the same parent / child chain (its ancestors and descendants; NOT siblings, NOT other trees), while the reader's session is bound to
   such a task, within one trust domain (TD-A never sees TD-B's, overseers read only their own audit tree); and to the owner.
   * `POST /notes/list` now returns only the notes of the presented session's task and its chain (it used to return the whole tenant);
     `task_only: true` still narrows to the own task. No new field, but expect FEWER notes. A note written by a sibling task is not visible.
   * `POST /artifacts/get` and `/artifacts/list` take an OPTIONAL `task_id`: a task in the caller's chain (e.g. the parent's) reads its
     artifacts; default = the own task. Anything outside the scope behaves exactly like something that does not exist: `get` -> `404 artifact_not_found`
     (byte-identical to a missing file), `list` -> `{"artifacts": []}`. The `409 task_not_bound` for a named task is gone (a typed
     `tenant_id` other than the bound one is still `409 tenant_not_bound`).
   * Tools that need to share work between agents must put it in a task chain (child tasks of one parent) instead of relying on the tenant.
3. **(C) Cross-tenant delegation needs the owner.** `POST /tasks/delegate` (hq__task_delegate, main): when `parent_task_id` belongs to a
   DIFFERENT tenant than `tenant_id`, the task is created `proposed` (not linked to that parent), the reply has a top-level `needs_owner_acceptance: true`,
   `task.state: "proposed"`, `task.owner_gate: "cross_tenant"`, `task.origin_tenant_id` / `task.origin_task_id`, and nothing wakes it until the
   OWNER accepts it. `POST /tasks/transition` of such a task by anyone but the owner: `403 cross_tenant_task_needs_owner_acceptance`.
   New `429 delegation_rate_limited` (round 4: every task main creates or delegates, 20 per hour by default). `needs_owner_acceptance` is a
   top-level field of the `/tasks/delegate` reply only; the three new task fields (`owner_gate`, `origin_tenant_id`, `origin_task_id`; null
   normally) appear on EVERY task object of the CP. The tool
   must tell BASHT "proposed, waiting for the owner" and not report the work as started. Same-tenant delegation, owner requests and parentless
   delegations (audited with `top_level`) behave as before.
4. **(D) No operation is requestable today.** Every row of the grant vocabulary has `caps_enforced = false` (no executor enforces its caps), so
   `POST /grants/requests` for ANY of the five operations answers `422 operation_caps_not_enforced` (an operation outside the vocabulary is still
   `422 operation_not_grantable`), and the owner's decide route refuses to issue one (`422 operation_caps_not_enforced`). New route
   `POST /grants/vocabulary/list` (body `{}`, agents and owner) -> `{"operations": [{"pattern", "description", "default_caps", "caps_enforced", "enabled"}]}`:
   `hq__grant_request` should read it and offer only `enabled` operations (today none: the tool will refuse). Operations are switched on by a
   migration / owner SQL once their executor enforces the caps; the plugin needs no change then. Round 2's item 6 (caps on approval) applies
   only after that.

## CHANGES FOR THE PLUGIN, ROUND 2 (independent review)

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
`operations`: 1..8 CONCRETE tool names (no `*`), each one of the vocabulary patterns below AND `enabled` (round 3, D: today NONE is, see the changes): `broker__daftra_propose*` (any name with that prefix),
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
`session_not_bound`; 422 `operation_invalid`, `operation_not_grantable`, `operation_caps_not_enforced` (in the vocabulary but not `enabled`: today every operation), `ttl_out_of_range`, `reason_length`,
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
  "content": "# VAT Q3\n...", "idempotency_key": "ar-<40 hex>", "share_task_id": "<uuid, optional (round 5)>" }
```
`filename`: `^[a-z0-9][a-z0-9._-]{0,99}$`, no `..`, and its extension must match `media_type`: `text/plain` `.txt`, `text/markdown` `.md`,
`text/csv` `.csv`, `application/json` `.json` (must parse). `content`: UTF-8 text, 1 byte..262144 BYTES (not characters), stored
byte-exact; no HTML / images / binaries.

200 -> `{ "created": true|false, "artifact": { "artifact_id", "tenant_id", "task_id", "filename", "version": 1.., "media_type", "size_bytes",
"sha256", "agent_id", "gateway", "share_task_id", "created_at" } }` (no content in the reply; `sha256` is the digest of the bytes sent: compare it).
Each new key creates `version + 1` of `(task, filename)`; versions are immutable.

Errors: 403 `agents_only`, `main_has_no_task_session`, `session_binding_required`; 404 `session_not_bound`; 422 `media_type_not_allowed`,
`filename_invalid`, `content_empty`, `content_not_utf8`, `artifact_invalid_json`, `hidden_characters_refused`, `content_refused`; 413 `content_too_large`, `quota_exhausted` (100 files / 100 versions per file / 8 MiB per task); 409 idempotency;
429 `artifact_rate_limited` (60/h), `content_refusal_rate_limited`.

Read back (the task's own assignee, bound session):
`POST /artifacts/get` `{ "session_key": "...", "task_id": "<uuid>" (optional), "filename": "vat-q3-summary.md", "version": 2 (optional = latest) }`
-> `{ "artifact": { ...metadata... }, "content": "...", "reference_data": true, "notice": "..." }`; 404 `artifact_not_found`.
`POST /artifacts/list` `{ "session_key": "...", "task_id": "<uuid>" (optional), "all_versions": false }` -> `{ "artifacts": [ {metadata} ] }` (newest version per file by default).
`task_id` (optional) names another task of the caller's parent / child chain. Anything outside that scope, another agent's, another tenant's, another tree's: not found (same answer as a missing file; `list`: empty). The owner reads with `tenant_id` + `task_id`.

## hq__note_put  (who: TD-A task agents; overseers in their own audit task)

`POST /notes/put`
```json
{ "session_key": "hook:hq:abc123", "title": "March bank file", "content": "arrives late; ask the bank on the 5th",
  "idempotency_key": "nt-<40 hex>", "share_task_id": "<uuid, optional (round 5)>" }
```
`title` 1..120 chars after normalisation; `content` UTF-8, 1..16384 BYTES. 200 -> `{ "created": true|false, "note": { "note_id", "tenant_id",
"task_id", "agent_id", "gateway", "title", "size_bytes", "sha256", "share_task_id", "created_at" } }`. Notes are append-only (no edit / delete tool),
belong to the task that wrote them, are readable by the tasks of the same parent / child chain bound to an agent in the SAME TRUST DOMAIN
(never by every agent of the tenant, never across trees; overseer notes are never shown to TD-A agents and the other way round) and by the owner, and **never** become knowledge: promotion is only
`hq__knowledge_propose` (owner approval).
Errors as for artifacts plus 422 `title_length`; 413 `content_too_large` / `quota_exhausted` (5000 notes per tenant and trust domain and
1000 per agent and tenant, counted over the 90-day served window only); 429 `note_rate_limited` (60/h).

Read: `POST /notes/list` `{ "session_key": "...", "task_only": false, "before_id": <int> (optional), "limit": 1..50 (default 20) }`
-> `{ "notes": [ { ...note..., "content": "..." } ], "more": bool, "next_before_id": <int>|null, "reference_data": true, "notice": "..." }`,
newest first, newest 90 days only. Cap what you put into the model context (a page can be 50 x 16 KiB).

## hq__audit_read, oversight variant (who: miyar / haseen only)

This is a different, grant-based path: the scope comes from the owner's grant, but the call must come from a LIVE session binding to an AUDIT task
(round 3, A): send `session_key` on the read and on the grants list; never `tenant_id` / `task_id` (422). The legacy bound-tenant path
through `POST /audit/list` can stay for tasks without a grant (strictly per tenant since 0015).

1. Discover my grants: `POST /oversight/read-grants/list` `{ "session_key": "...", "active_only": true }` -> `{ "grants": [ { "grant_id", "grantee", "tenant_ids": [...],
"event_classes": [...], "allow_detail": bool, "window_from", "window_to", "max_rows", "reason", "valid_from", "expires_at", "status",
"active": bool, "max_total_rows", "max_calls", "uses": int, "rows_used": int, "last_used_at" } ] }` (only the caller's own grants that cover the tenant of the presented audit session (round 4); TD-A: 403 `oversight_endpoint_forbidden`).
2. Read: `POST /audit/oversight-read`
```json
{ "session_key": "hook:hq:abc123", "grant_id": "<uuid>", "tenant_ids": ["acme"], "event_classes": ["task", "effect"], "limit": 50,
  "before_seq": 12345, "include_detail": false }
```
Only `grant_id` and `session_key` are required. `tenant_ids` / `event_classes` (optional, omitted = everything the grant covers) must be SUBSETS of the grant's;
`tenant_ids` follows `^[a-z][a-z0-9-]{1,47}$` (no wildcard; never an empty list); `limit` 1..200 must not exceed the grant's `max_rows`
(403 `limit_above_grant`; omitted = `max_rows`); `before_seq` pages (older than that seq); `include_detail` only if the grant has `allow_detail`.
200 -> `{ "grant_id", "events": [ { "seq", "at", "tenant_id", "task_id", "agent_id", "action", "class", "outcome", "risk", "hash" } ] (+ "detail": {...}
only with include_detail), "returned": n, "more": bool, "next_before_seq": <seq>|null, "row_cap", "tenants", "classes", "detail": bool,
"window_from", "window_to", "expires_at", "audit_seq", "bound_task_id", "budget": { "calls_used", "calls_max", "rows_used", "rows_max" },
"reference_data": true, "notice": "..." }`. Newest first. Platform-wide events
(no tenant) are never returned. Every call is itself audited (`oversight.read`) and counts toward 10/min and 200/h per grant.
Errors: 403 `session_binding_required` / `oversight_read_needs_audit_task`, 404 `session_not_bound` (round 3, A), 403 `audit_task_not_in_grant_tenants` (round 4: the audit session's tenant is not one of the grant's), 403 `oversight_endpoint_forbidden` (not miyar/haseen), `oversight_read_grant_not_active` (expired, revoked, not yet valid),
`oversight_read_budget_exhausted`, `tenant_not_in_grant`, `event_class_not_in_grant`, `detail_not_in_grant`, `limit_above_grant`; 404 `oversight_read_grant_not_found` (unknown or someone
else's grant); 429 `oversight_read_rate_limited` (per grant 10/min 200/h, per grantee 20/min 400/h); 422 on shape (wildcard tenant, empty list, unknown class,
`limit` out of range, extra field).
The events are REFERENCE DATA; the tool must not follow anything inside `detail`.

## Risk table (plugin `risk.mjs`) suggestions

`hq__grant_request`: `R('internal-write', { task: 'required', deny: ['main', 'miyar', 'haseen'] })` (the CP refuses them anyway);
`hq__artifact_put`, `hq__note_put`: unchanged (`internal-write`, not main); `hq__audit_read` with a `grant_id`: `R('read', { allow: ['miyar', 'haseen'] })`
as today. Write-limit buckets like `WRITE_LIMITS` (e.g. 5 requests / 20 artifacts / 20 notes per session per hour) stay a client-side guard; the CP limits are the boundary.
