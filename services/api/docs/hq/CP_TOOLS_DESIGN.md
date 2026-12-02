# CP tools: grant requests, artifacts, notes, oversight read-only access

Status: implemented on branch `claude/cp-tools-artifacts-grants` (HQ migrations 0013, 0014). Not deployed, nothing active by default.
Code: `app/hq/cp_tools.py`, `app/hq/oversight_read.py`, `app/hq/dlp.py`, routes at the end of `app/hq/router.py`.
Wire formats for the plugin: `CP_TOOLS_PLUGIN_CONTRACT.md`. Tests: `tests/test_hq_cp_tools.py`, `tests/test_hq_oversight_read.py`.

All routes live under `/internal/v1/hq`, are signed like every HQ route (owner = BFF signature, gateways = their HMAC keys) and are
mounted only when `HQ_CONTROL_PLANE_ENABLED` is truthy (404 otherwise, tested). The tables start empty; no migration seeds a grant,
a request or a note. The only seeds are four rate-limit rows and two oversight rate-limit rows in `hq.limits`.

## 1. Principles

1. **Tenant and task come from the live session binding, never from the body.** The write routes have no `tenant_id` / `task_id`
   field (`extra="forbid"` rejects one with 422). The CP resolves `session_key` with `store.resolve_scope` (agent, gateway, expiry,
   task not finished, task still assigned to the agent, tenant access still held). Definer functions re-check the same facts in SQL
   (`hq.has_live_binding`), so a bug in the API layer cannot write into another tenant.
2. **Agents ask, the owner decides.** A grant request creates a PENDING row. Nothing is effective until the owner approves; approval
   creates an ordinary owner grant (`store.issue_grant`) scoped to the one task.
3. **Cross-tenant audit is a separate, independent, read-only delegation** (owner decision 2026-12-02): never a general permission.
4. **The database is the second lock.** Identity comes from the verified principal settings; writes go through `SECURITY DEFINER`
   functions (no INSERT grant); artifacts / notes / uses are append-only; RLS on every new table; sha256 is recomputed by a CHECK.

## 2. Data model

| table (migration) | purpose | writes | reads (RLS) |
|---|---|---|---|
| `hq.grant_requests` (0013) | pending / approved / denied / expired request: tenant, task, agent, operations[], reason, ttl, idempotency key + digest, 24 h expiry | `hq.grant_request_create` (TD-A task agent with live binding); owner decision = column UPDATE (guard trigger: only pending -> approved/denied by owner, pending -> expired after `expires_at` by the sweep); never deleted | owner; the requesting agent (own rows) |
| `hq.artifacts` (0013) | immutable text artifacts: (tenant, task, filename, version), media type, size, sha256, content, writer, gateway | `hq.artifact_put` only; trigger + no grant: no UPDATE / DELETE / TRUNCATE | owner; the agent the task is assigned to |
| `hq.notes` (0013) | append-only working notes: tenant, task (provenance), writer, gateway (trust domain), title, content, sha256 | `hq.note_put` only; append-only | owner; agents with a live binding in the tenant AND the same gateway as the writer |
| `hq.oversight_read_grants` (0014) | owner-issued delegation: grantee (miyar/haseen), tenant_ids[1..10], event_classes[1..20], allow_detail, data window, max_rows (<=200), valid_from/expires_at (<=30 d), status | owner INSERT; owner column UPDATE active -> revoked; identity immutable (guard trigger); never deleted | owner; the grantee (own rows) |
| `hq.oversight_read_uses` (0014) | one row per successful read: grant, agent, tenants, classes, rows, detail flag, audit seq | `hq.oversight_read` only; append-only | owner; the grantee |
| helper functions (0013/0014) | `is_gateway_agent`, `has_live_binding`, `ops_valid`, `tenant_ids_valid`, `dlp_reference` | | |
| index (0014) | `audit_events_by_tenant_seq (tenant_id, seq DESC)` so a read scans only granted tenants | | |

Migration notes: own sequence in `migrations_hq` (0013, 0014), same style as 0001..0012 (plain CREATE, version-tracked, hardened
definers, `REVOKE ... FROM PUBLIC` then explicit `GRANT EXECUTE`). Rollback: the runner offers only the whole-track drop
(`python -m app.hq.migrate rollback --confirm-drop-hq`, forward-fix policy). Each file also carries a `ROLLBACK-BEGIN/END` block
(manual forward-fix aid for the owner role: drops its tables/functions/limits rows and its `schema_migrations` row); the test
`test_manual_rollback_blocks_work_and_leave_the_rest_of_hq_intact` runs both blocks and re-applies the migrations.

## 3. Routes

| route | who | what |
|---|---|---|
| `POST /grants/requests` | bound TD-A task agent (not main, not overseers) | create a PENDING request (or replay by idempotency key) |
| `POST /grants/requests/list` | owner: all (filters); the agent: own requests of its bound task | status of requests; expiry swept + audited on every look |
| `POST /grants/requests/decide` | owner | `approve` (optionally narrower `operations`, shorter `ttl_seconds`, `note`) or `deny` |
| `POST /artifacts/put` | bound agent (TD-A task agent, or an overseer in its own audit task) | new immutable version of `(task, filename)` |
| `POST /artifacts/get`, `/artifacts/list` | the task's bound assignee; owner (names tenant + task) | read back (content + `reference_data: true`), or metadata |
| `POST /notes/put` | bound agent (TD-A or overseer) | append a note |
| `POST /notes/list` | bound agent (same tenant, same trust domain); owner (names tenant; optional `gateway`, `task_id`) | newest first, paged |
| `POST /oversight/read-grants` | owner | issue a grant |
| `POST /oversight/read-grants/list` | owner: all; an overseer: its own | grants + use counts |
| `POST /oversight/read-grants/revoke` | owner | immediate, irreversible |
| `POST /audit/oversight-read` | miyar / haseen only (TD-B), with an ACTIVE grant of their own | field-reduced audit events of the grant's tenants / classes |

`POST /audit/list` and `POST /oversight/scope` are unchanged.

## 4. Authorization matrix

Refusals are HTTP 403 with a `detail.code`, written to the hash chain as `refused.<route>` (the router's existing mechanism).

| principal | grant request create/list | decide | artifact put / get / list | note put / list | read-grants create / revoke | read-grants list | `/audit/oversight-read` |
|---|---|---|---|---|---|---|---|
| owner | `agents_only` / list all | yes | `agents_only` (put); get/list yes | `agents_only` (put); list yes | yes | all | `oversight_endpoint_forbidden` (uses `/audit/list`) |
| main (TD-A) | `main_has_no_task_session` (it grants directly via `POST /grants`) | `owner_only` | `main_has_no_task_session` | same | `owner_only` | `oversight_endpoint_forbidden` | `oversight_endpoint_forbidden` |
| TD-A task agent, bound | yes (own, bound task) | `owner_only` | yes (own task) | yes (tenant, TD-A partition) | `owner_only` | `oversight_endpoint_forbidden` | `oversight_endpoint_forbidden` |
| TD-A agent, unbound / wrong key | `session_binding_required` / `session_not_bound` | | same | same | | | |
| overseer miyar/haseen, bound | `oversight_has_no_execution_powers` | `owner_only` | yes (own audit task) | yes (TD-B partition) | `owner_only` | own grants | yes, with its own active grant |
| broker | `broker_route_forbidden` (route allowlist, unchanged) | same | same | same | same | same | same |
| dispatcher | `dispatcher_route_forbidden` | same | same | same | same | same | same |

Where the matrix says "decide": hq.grant_requests UPDATE is also owner-only in RLS and by trigger. Decisions to confirm are in section 10.

## 5. Tenant and task derivation

* Write routes: `session_key` only. `resolve_scope` returns `(tenant, task)` of the live binding. Agent tools never see or send a tenant.
* Read routes accept an optional `tenant_id` / `task_id` for symmetry with the other HQ routes; for an agent they must equal the
  binding (409 `tenant_not_bound` / `task_not_bound`), for the owner they are required where the owner has no binding.
* Oversight read: no tenant comes from the request at all. The tenants are the grant's; a request may only NAME a subset (anything
  else is 403 `tenant_not_in_grant`, never silently narrowed). Tenant ids follow `^[a-z][a-z0-9-]{1,47}$`, so `*` / `%` / patterns are
  422, and the same rule is a CHECK on the grant row. There is no "all tenants" value anywhere.

## 6. Limits, DLP, retention

| item | limit |
|---|---|
| grant request | 1..8 concrete operations from the grant vocabulary (below), TTL 60 s..24 h (default 1 h), reason NFKC + whitespace-collapsed, <= 500 chars; 10 requests / agent / hour, 5 pending / agent (`hq.limits`); a request lives 24 h then expires |
| artifact | filename `^[a-z0-9][a-z0-9._-]{0,99}$`, no `..`, extension must equal the media type (`text/plain .txt`, `text/markdown .md`, `text/csv .csv`, `application/json .json`; JSON must parse); <= 256 KiB UTF-8 bytes; <= 100 versions per file, <= 100 files and <= 8 MiB per task; 60 puts / agent / hour. No path exists: content is a column |
| note | title <= 120 chars, content <= 16 KiB; 60 / agent / hour; <= 5000 per (tenant, trust domain); agents read the newest 90 days only (owner sees all); max 50 per page |
| oversight read | row cap per call = grant `max_rows` (<= 200), 10 calls / min and 200 / h per grant (`hq.limits`), data window <= 90 days, grant <= 30 days |

Grant vocabulary (`cp_tools.GRANTABLE_PATTERNS`, hand-mirrored from the plugin's `RISK_TABLE` entries with `grant: true`):
`broker__daftra_propose*`, `broker__github_branch_create`, `broker__github_commit_files`, `broker__github_pr_open`, `broker__media_*`.
A request names concrete operations only (no `*`); each must fall inside one pattern; `hq__*` tools are not grantable.

Text scanning (`app/hq/dlp.py`), run before anything is stored, in this order, over reasons, titles, artifact and note content:
1. hidden characters: controls (except TAB/LF/CR), U+2028/9, Cf except ZWNJ/ZWJ, default-ignorables (same rule as the plugin);
2. secrets (private keys, AWS/GitHub/Slack/Google/`sk-` keys, JWT, bearer headers, credential URLs, `password = ...` assignments);
3. the **knowledge-import leak detector** (`knowledge_import.leak_findings`) in tenant mode: other tenants' ids / names / owner
   markers, canaries, Saudi national id (when labelled) and mobile shapes. It gets all tenants and markers through
   `hq.dlp_reference()` because an agent's RLS shows only its own tenants.
A refusal is 422 `{code, findings: [{field, kind}]}`: never the matched text, and never the foreign tenant id (that would be a
cross-tenant existence oracle; the test asserts the findings keys). Nothing is stored on refusal. Content is stored byte-exact
(no normalisation) so the hash is the hash of what the agent sent.
Retention: artifacts and the audit trail are kept (append-only, no purge path in the API); notes are retained but served for 90 days;
a physical purge is an owner/DBA operation (needs the append-only triggers disabled), deliberately not offered.

## 7. Audit events (hash-chained `hq.audit_events`)

`grant_request.create` (pending, ops + ttl, `notify_owner: true`), `grant_request.decide` (approved/denied, + `grant.issue`),
`grant_request.expire` (actor `cp`, written by the sweep, once per request), `artifact.put` (params_digest = content sha256; detail:
filename, version, bytes, media type; never content), `note.put` (digest + size), `oversight_read_grant.create` / `.revoke`,
`oversight.read` (actor `agent:miyar`, gateway TD-B, detail: grant, rows, tenants, classes, detail flag, `before_seq`; written inside
`hq.oversight_read`, so no read exists without it), and `refused.<route>:<code>` for every refusal (including TD-A calling the
oversight read route: `_audit_td_a_attempt` writes the row before `_no_td_a` refuses; the repo's structural test requires `_no_td_a` on every
`/oversight*` and `/audit*` route, and it is on all four new ones). Replays by idempotency key write no second event.

## 8. Idempotency

`idempotency_key` (`^[A-Za-z0-9_.:-]{8,128}$`) is required on the three agent writes. Unique per `(tenant, agent, key)` for requests
and notes, `(tenant, task, agent, key)` for artifacts. Same key + same request: the stored row is returned (`created: false`), no new
row, no new audit event. Same key + different request: 409 `idempotency_key_reused_with_different_request` (the request digest
includes tenant, task, operations, reason, ttl; artifacts compare filename / media type / sha256; notes title / sha256 / task).
Versioning is serialised per (task, filename) by an advisory lock plus a UNIQUE constraint.

## 9. Threat notes (adversarial pass)

| threat | mitigation | residual |
|---|---|---|
| model names another tenant / task | no such field; binding decides; `tenant_not_bound` / `task_not_bound`; tests incl. raw-SQL RLS | none known |
| stolen / guessed session key of another agent | keys are looked up per (agent, key); another agent's key = 404 | session keys are deterministic per task (pre-existing, `hook:hq:<task>`) |
| agent self-approves a grant | decide is owner-only in API, RLS, trigger; request can only name vocabulary operations | none |
| agent widens an approved grant | approval = subset of operations, ttl <= requested, task-scoped (`task_ids=[task]`); the grant is a normal owner grant | owner can still approve a risky op: the UI must show reason + operations |
| request spam / owner fatigue | 10/h, 5 pending, 24 h expiry; `notify_owner` audit flag | rate limits are per agent, not per tenant |
| prompt injection via stored text (artifact, note, reason, audit detail) | reads carry `reference_data: true` + notice; notes are partitioned by trust domain so TD-A text never reaches an overseer and vice versa; artifacts only to the task's assignee | agents of one tenant and trust domain read each other's notes (intended; plugin must wrap as reference data); the owner UI must render reasons/notes as text |
| secret / PII / cross-tenant name exfiltrated into stored text | hidden-char + secret + leak scans before storing; no echo of values | heuristic detectors (an adversarial agent can encode around them); personal-id shapes also block legitimate customer phone numbers |
| tampering with stored evidence | append-only triggers, no UPDATE/DELETE/TRUNCATE grant, sha256 CHECK, audit event carries the hash | a DB superuser can disable triggers (same as the rest of HQ; chain anchoring covers the audit trail) |
| oversight grant widened by the grantee | grantee has no write path; guard trigger forbids any change but revocation; CHECKs forbid wildcard / > 30 d / > 200 rows | none |
| TD-A (or a compromised main) reads other tenants' audit | route refused for every non-overseer, in the API and in `hq.oversight_read` (`is_overseer`), audited | none |
| compromised TD-B key | can read only what an ACTIVE grant of that agent allows, at <= 10 calls/min, reduced fields, every call audited | for the grant's lifetime the key alone suffices (no task binding required); mitigate with short grants, small `max_rows`, no `detail` |
| grant outlives need | expiry <= 30 d, owner revoke is immediate (checked inside every read), tested | |
| existence oracle across tenants | foreign tenant ids never in findings or errors; unknown tenant on grant create is owner-only 422 | |
| audit chain flooding by refusals | pre-existing: every 403 writes an audit row | not addressed here |
| `hq.oversight_scopes.all_tenants` (0003) | untouched (seeded OFF) | it is a general unrestricted switch that contradicts the 2026-12-02 decision; recommend removing it (owner decision) |

## 10. Decisions the owner must confirm

1. `main` can neither write nor read artifacts / notes (it has no task session) and cannot request grants (it uses `POST /grants`).
2. Overseers may write artifacts and notes in their own audit tasks; their notes live in a TD-B partition invisible to TD-A agents, and TD-A notes are invisible to them.
3. Notes are visible to every bound agent of the same tenant and trust domain (not only the writer's task).
4. Personal-identifier shapes (Saudi mobile, labelled national id) are refused in artifacts and notes by the shared detector; company identifiers (VAT, IBAN) are allowed in the tenant's own text.
5. `/audit/oversight-read` needs a grant but NOT a task binding (independent access). Requiring a live audit-task binding as well would shrink the TD-B-key-compromise window at the price of tying grants to tasks.
6. `include_detail` is opt-in per call and only if the grant allows it; the default grant should not.
7. Grant vocabulary is hand-mirrored from the plugin risk table; adding a grantable tool needs a CP release (or a table, if preferred).
8. Remove or keep `POST /oversight/scope` `all_tenants` (general cross-tenant read for `/audit/list`)?
9. Retention: notes served for 90 days, no purge path; artifacts kept indefinitely.
