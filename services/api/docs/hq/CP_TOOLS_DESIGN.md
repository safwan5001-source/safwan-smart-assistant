# CP tools: grant requests, artifacts, notes, oversight read-only access

Status: implemented on branch `claude/cp-tools-artifacts-grants` (HQ migrations 0013..0018; revised after the independent review
`BASHT_HQ_Lab/p5/reviews/cp_tools_review_opus.json`, all 13 findings addressed, section 11, after the owner decisions of 2026-12-02,
section 12: audit-task binding for oversight reads, task-tree scope, cross-tenant delegation gate, no capability on unenforced caps, and after
the independent security review of round 3, section 13, and after the owner decisions of round 5, section 14: main's top-level tasks with
independent caps (replaces open decision 11) and explicit note / artifact shares (replaces open decision 3)). Not deployed, nothing active by default.

**Reset note (lab / staging only):** 0013 and 0014 were revised IN PLACE in round 4 (this branch is unmerged and nothing of the HQ track is
deployed). A database that applied the earlier text of 0013 / 0014 from this branch must be reset (drop the HQ track with
`python -m app.hq.migrate rollback --confirm-drop-hq` and re-apply); it would otherwise keep the old functions while recording the versions as applied.
Likewise 0018 was revised IN PLACE after the independent review of round 5 (section 14 A; never applied outside the lab): reset the same way.
Code: `app/hq/cp_tools.py`, `app/hq/oversight_read.py`, `app/hq/dlp.py`, routes at the end of `app/hq/router.py`.
Wire formats for the plugin: `CP_TOOLS_PLUGIN_CONTRACT.md`. Tests: `tests/test_hq_cp_tools.py`, `tests/test_hq_oversight_read.py`,
`tests/test_hq_cross_tenant_delegation.py`, `tests/test_hq_round5_owner_decisions.py`.

All routes live under `/internal/v1/hq`, are signed like every HQ route (owner = BFF signature, gateways = their HMAC keys) and are
mounted only when `HQ_CONTROL_PLANE_ENABLED` is truthy (404 otherwise, tested). The tables start empty; no migration seeds a grant,
a request or a note. The only seeds are rate-limit / quota rows in `hq.limits` and the five rows of the grant vocabulary table.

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
| `hq.grant_requests` (0013) | pending / approved / denied / expired request: tenant, task, agent, operations[], reason, ttl, idempotency key + digest, 24 h expiry | `hq.grant_request_create` (TD-A task agent with live binding; also writes the audit event); owner decision = column UPDATE (guard trigger: only pending -> approved/denied by owner, pending -> expired after `expires_at` by the sweep); never deleted | owner; the requesting agent (own rows) |
| `hq.grantable_operations` (0013) | the grant vocabulary: pattern (exact or `prefix*`), description, `default_caps`, `caps_enforced` (all false: section 12 D). Since 0017 it also gates `hq.grants` itself: no grant row may name an operation that overlaps a row with `caps_enforced = false` (trigger `grants_caps_gate`) | migration / owner SQL only (runtime role: SELECT) | everyone authenticated |
| `hq.artifacts` (0013) | immutable text artifacts: (tenant, task, filename, version), media type, size, sha256, content, writer, gateway | `hq.artifact_put` only (also writes the audit event); trigger + no grant: no UPDATE / DELETE / TRUNCATE | owner; the agent the task is assigned to |
| `hq.notes` (0013) | append-only working notes: tenant, task (provenance), writer, gateway (trust domain), title, content, sha256 | `hq.note_put` only (also writes the audit event); append-only | owner; agents with a live binding in the tenant AND the same gateway as the writer |
| `hq.dlp_refusals` (0013) | one row per content refusal: agent, route, kind (secret / leak / hidden), tenant | `hq.dlp_refusal_record` (written by the router in its own transaction); append-only | owner only |
| `hq.oversight_read_grants` (0014) | owner-issued delegation: grantee (miyar/haseen), tenant_ids[1..10], event_classes[1..20], allow_detail, data window, `max_rows` per call (<=200), `max_total_rows` (<=100000) and `max_calls` (<=1000) for the grant's life, valid_from/expires_at (<=30 d), status | owner INSERT; owner column UPDATE active -> revoked; identity immutable (guard trigger); never deleted | owner; the grantee (own rows) |
| `hq.oversight_read_uses` (0014) | one row per successful read: grant, agent, tenants, classes, rows, detail flag, audit seq, the bound audit task (`task_tenant`, `task_id`) | `hq.oversight_read` only; append-only | owner; the grantee |
| helper functions | `is_gateway_agent`, `has_live_binding` (STABLE, for RLS), `lock_live_binding` (FOR SHARE, for the write definers), `operation_grantable`, `ops_valid`, `tenant_ids_valid`, `dlp_reference`, `dlp_gate`, `dlp_refusal_record` | | |
| index (0014) | `audit_events_by_tenant_seq (tenant_id, seq DESC)` so a read scans only granted tenants | | |
| 0016 | `hq.tasks.owner_gate` / `origin_tenant_id` / `origin_task_id` + guard trigger: cross-tenant delegations are `proposed` and owner-accepted only (section 12 C); limit row `delegations_without_parent_per_main_per_hour` (renamed by 0017) | | |
| 0017 | `hq.task_dispatches.wake_nonce` (random, per dispatch; not readable by the runtime role, nor is `session_key`: column privileges), `hq.dispatch_key_of` / `hq.dispatch_session_key` (dispatcher / owner only), trigger `session_bindings_dispatcher_guard` (a dispatcher binding needs the dispatch's own key and a task that is not `proposed`), the `woken` guard on the nonce key, `hq.operation_caps_unenforced` + trigger `grants_caps_gate` on `hq.grants`, limit row renamed `main_task_creations_per_hour` (section 13) | | |
| 0015 | `hq.oversight_can_see()` loses its `all_tenants` branch; table `hq.oversight_scopes` and `POST /oversight/scope` are dropped | | |
| 0018 | (1) `hq.tasks.origin` (`main_top_level` / `main_top_level_tree`, computed, immutable), `hq.top_level_caps` (per tenant or `*`: `open_max`, `per_hour`; seeded `*` 10 / 5), `hq.top_level_caps_of`, `hq.set_top_level_caps` (owner only), `hq.main_creation_held` (internal), triggers `tasks_main_creation_guard` (BEFORE INSERT / UPDATE) and `tasks_main_creation_digest` (AFTER INSERT) on `hq.tasks`, `hq.task_chain_blocker` (owner / dispatcher); (2) `share_task_id` on `hq.notes` / `hq.artifacts` (FK to the task, append-only), `hq.share_target_valid`, `hq.task_scope_visible(tenant, task, share)`, policies `notes_read` / `artifacts_read` replaced, new signatures `hq.note_put(..., p_share)` / `hq.artifact_put(..., p_share)` (the 0013 signatures lose EXECUTE) (section 14) | `hq.top_level_caps`: `hq.set_top_level_caps` only (runtime role: SELECT) | caps: the owner; main (`*` and tenants it may read) |

Migration notes: own sequence in `migrations_hq` (0013..0018; 0013/0014 were reworked IN PLACE for the review, the round-3 owner decisions and again in round 4 (section 13) because they were never applied anywhere outside the lab: see the reset note at the top), same style as 0001..0012 (plain CREATE, version-tracked, hardened
definers, `REVOKE ... FROM PUBLIC` then explicit `GRANT EXECUTE`). Rollback: the runner offers only the whole-track drop
(`python -m app.hq.migrate rollback --confirm-drop-hq`, forward-fix policy). Each file also carries a `ROLLBACK-BEGIN/END` block
(manual forward-fix aid for the owner role: drops its tables/functions/limits rows and its `schema_migrations` row; 0015's block restores the
0003 `all_tenants` table, policies and function so 0014/0013 can be rolled back after it); 0017's block restores 0012's `task_dispatches_update_guard` and the column-wide SELECT grant; 0018's block restores 0013's `notes_read` / `artifacts_read`
policies verbatim and re-grants the 0013 put signatures); the test
`test_manual_rollback_blocks_work_and_leave_the_rest_of_hq_intact` runs the six blocks in reverse order (0018, 0017, 0016, 0015, 0014, 0013) and re-applies the migrations.

## 3. Routes

| route | who | what |
|---|---|---|
| `POST /grants/requests` | bound TD-A task agent (not main, not overseers) | create a PENDING request (or replay by idempotency key) |
| `POST /grants/requests/list` | owner: all (filters); the agent: own requests of its bound task | status of requests; expiry swept + audited on every look |
| `POST /grants/requests/decide` | owner | `approve` (optionally narrower `operations`, shorter `ttl_seconds`, explicit `caps`, `note`; default caps = the vocabulary's) or `deny` |
| `POST /artifacts/put` | bound agent (TD-A task agent, or an overseer in its own audit task) | new immutable version of `(task, filename)`; optional `share_task_id` (section 14 B) |
| `POST /artifacts/get`, `/artifacts/list` | the agent bound to the writing task or to a task of its parent / child chain (section 12 B); owner (names tenant + task) | read back (content + `reference_data: true`), or metadata |
| `POST /notes/put` | bound agent (TD-A or overseer) | append a note; optional `share_task_id` (section 14 B) |
| `POST /tasks/top-level-caps`, `/tasks/top-level-caps/list` | owner | set (0 = revoke) / read the caps on main's top-level tasks per tenant, with current usage (section 14 A) |
| `POST /notes/list` | bound agent (own task + its parent / child chain, same trust domain); owner (names tenant; optional `gateway`, `task_id`) | newest first, paged |
| `POST /oversight/read-grants` | owner | issue a grant |
| `POST /oversight/read-grants/list` | owner: all; an overseer: its own grants that cover the tenant of its bound audit task (section 13) | grants + use counts |
| `POST /oversight/read-grants/revoke` | owner | immediate, irreversible |
| `POST /audit/oversight-read` | miyar / haseen only (TD-B), with an ACTIVE grant of their own AND a live binding to an audit task (section 12 A) | field-reduced audit events of the grant's tenants / classes |
| `POST /grants/vocabulary/list` | every authenticated principal but broker / dispatcher | the vocabulary with `caps_enforced` / `enabled` (section 12 D) |
| `POST /dlp/refusals/list` | owner | which scan refused what, for whom (agents only ever see `content_refused`) |

`POST /audit/list` is unchanged for overseers EXCEPT that it is now strictly per tenant: `POST /oversight/scope` (the `all_tenants` switch) is
removed (owner decision 2026-12-02, migration 0015). The oversight-read grant is the only cross-tenant path.

## 4. Authorization matrix

Refusals are HTTP 403 with a `detail.code`, written to the hash chain as `refused.<route>` (the router's existing mechanism).

| principal | grant request create/list | decide | artifact put / get / list | note put / list | read-grants create / revoke | read-grants list | `/audit/oversight-read` |
|---|---|---|---|---|---|---|---|
| owner | `agents_only` / list all | yes | `agents_only` (put); get/list yes | `agents_only` (put); list yes | yes | all | `oversight_endpoint_forbidden` (uses `/audit/list`) |
| main (TD-A) | `main_has_no_task_session` (it grants directly via `POST /grants`) | `owner_only` | `main_has_no_task_session` | same | `owner_only` | `oversight_endpoint_forbidden` | `oversight_endpoint_forbidden` |
| TD-A task agent, bound | yes (own, bound task; today every operation is refused: `operation_caps_not_enforced`) | `owner_only` | yes (own task tree) | yes (own task tree, TD-A partition) | `owner_only` | `oversight_endpoint_forbidden` | `oversight_endpoint_forbidden` |
| TD-A agent, unbound / wrong key | `session_binding_required` / `session_not_bound` | | same | same | | | |
| overseer miyar/haseen, bound | `oversight_has_no_execution_powers` | `owner_only` | yes (own audit tree) | yes (TD-B partition, own audit tree) | `owner_only` | own grants, only from an audit-task session | yes, with its own active grant AND an audit-task session (else `session_binding_required` / `oversight_read_needs_audit_task`) |
| broker | `broker_route_forbidden` (route allowlist, unchanged) | same | same | same | same | same | same |
| dispatcher | `dispatcher_route_forbidden` | same | same | same | same | same | same |

Where the matrix says "decide": hq.grant_requests UPDATE is also owner-only in RLS and by trigger. Decisions to confirm are in section 10.

## 5. Tenant and task derivation

* Write routes: `session_key` only. `resolve_scope` returns `(tenant, task)` of the live binding. Agent tools never see or send a tenant.
* Read routes accept an optional `tenant_id` / `task_id` for symmetry with the other HQ routes; for an agent they must equal the
  binding (409 `tenant_not_bound` / `task_not_bound`), for the owner they are required where the owner has no binding.
* Notes / artifacts (owner decision B): the reader's PRESENTED session fixes `(tenant, task)`; what it may read is that task and its parent / child
  chain (`hq.task_chain` / `hq.task_related`, recursive over `parent_task_id`, depth <= 8); the same predicate runs in the API and in RLS
  (`hq.task_scope_visible`, which looks at the agent's live bindings).
* Oversight read: no tenant comes from the request at all. The tenants are the grant's; a request may only NAME a subset (anything
  else is 403 `tenant_not_in_grant`, never silently narrowed). Tenant ids follow `^[a-z][a-z0-9-]{1,47}$`, so `*` / `%` / patterns are
  422, and the same rule is a CHECK on the grant row. There is no "all tenants" value anywhere. The CALL itself must come from a live session
  binding of the overseer to an audit task (section 12 A); since round 4 that task's tenant MUST be one of the grant's tenants (section 13).

## 6. Limits, DLP, retention

| item | limit (all owner-tunable in `hq.limits` where named) |
|---|---|
| grant request | 1..8 concrete operations from the vocabulary table, TTL 60 s..24 h (default 1 h), reason NFKC + whitespace-collapsed, <= 500 chars; 10 requests / agent / hour (`grant_requests_per_agent_per_hour`), 5 / (agent, tenant) / hour, 5 pending / agent; a request lives 24 h then expires |
| artifact | filename `^[a-z0-9][a-z0-9._-]{0,99}$`, no `..`, extension must equal the media type (`text/plain .txt`, `text/markdown .md`, `text/csv .csv`, `application/json .json`; JSON must parse); <= 256 KiB UTF-8 bytes; <= 100 versions per file, <= 100 files per task, `artifact_task_bytes_max` (8 MiB) per task; 60 puts / agent / hour. No path exists: content is a column |
| note | title <= 120 chars, content <= 16 KiB; 60 / agent / hour; quotas count ONLY the 90-day served window: `notes_per_tenant_gateway_max` 5000 per (tenant, trust domain) and `notes_per_agent_tenant_max` 1000 per (agent, tenant), counted under advisory locks (exact under concurrency); agents read the newest 90 days only (owner sees all); max 50 per page |
| content refusals | `dlp_refusals_per_agent_per_hour` 10 and `dlp_refusals_per_agent_per_day` 25 secret / leak refusals, checked BEFORE the scan (429 `content_refusal_rate_limited`); `dlp_leak_alert_per_agent_per_day` 3 leak refusals raise a `dlp.leak_alert` audit event flagged `notify_owner` |
| main's top-level tasks (0018) | per tenant: `open_max` open main-rooted tasks (default 10) and `per_hour` (default 5), `hq.top_level_caps` (owner route `POST /tasks/top-level-caps`, 0 = revoked); global `main_task_creations_per_hour` 20; WRITE access; DLP on title + brief of every task main creates (API only); hourly caps count every task created in the hour, cancelled ones included (section 14 A) |
| oversight read | per call: grant `max_rows` (<= 200), a larger `limit` is REFUSED; per grant life: `max_total_rows` and `max_calls`; per grant 10 / min and 200 / h; per grantee (all its grants together) 20 / min and 400 / h; data window <= 90 days, grant <= 30 days |

Grant vocabulary (`hq.grantable_operations`, enforced by `hq.operation_grantable` / `hq.operation_enabled` inside `hq.grant_request_create` AND by the router):
`broker__daftra_propose*` (`max_uses` 10), `broker__github_branch_create` (5), `broker__github_commit_files` (20), `broker__github_pr_open` (3),
`broker__media_*` (`max_uses` 10, `max_usd` 5). Mirrors the plugin's `RISK_TABLE` entries with `grant: true`. The risk table has NO numbers, so the
default caps are the CP's own proposal. **All five rows are `caps_enforced = false` (owner decision 2026-12-02, D): the protection of each
depends on caps that no broker enforces today, so none of them can be requested or approved; the default caps are what an approval WOULD
carry once the row is enabled** (section 12 D).
A request names concrete operations only (no `*`); `hq__*` tools are not grantable.

Text scanning (`app/hq/dlp.py`), in this order, over reasons, titles, artifact and note content:
0. `hq.dlp_gate()`: refuses (429) an agent over its refusal limit BEFORE anything is scanned or loaded, and holds a per-agent advisory lock
   until the request's transaction ends, so an agent's scans run one at a time; the refusal is committed by the API on a connection of its
   own (`hq.dlp_refusal_record`) BEFORE the 422 is answered (the refused request itself rolls back). Parallel probes therefore cannot all
   pass the gate: 14 parallel probes get exactly 10 refusals and 4 x 429 (test);
1. hidden characters: controls (except TAB/LF/CR), U+2028/9, surrogates, private use, every unassigned code point (Cn), the whole
   Default_Ignorable_Code_Point property, every other Cf character; ZWNJ / ZWJ only between two letters of a joining script;
2. secrets (private keys, AWS/GitHub/Slack/Google/`sk-` keys, JWT, bearer headers, credential URLs, `password = ...` assignments);
3. the **knowledge-import leak detector** (`knowledge_import.leak_findings`) in tenant mode: other tenants' ids / names / owner markers,
   canaries, Saudi national id (when labelled) and mobile shapes. It gets all tenants and markers through `hq.dlp_reference()`.
Steps 2 and 3 run on the raw text AND on a **detection view** (NFKC, ignorables and combining marks removed, Arabic letters folded, every
Unicode digit to ASCII, Cyrillic / Greek look-alikes folded; the same folding as the plugin's DLP), so full-width, accented, homoglyph and
Arabic-Indic variants are caught. A secret and a leak give the SAME response (`422 content_refused`, byte-identical, no findings);
the kind is recorded in `hq.dlp_refusals` for the owner. The `hidden_characters_refused` code is separate because it depends on the text
alone. Nothing is stored on refusal; content is stored byte-exact so the hash is the hash of what the agent sent.
Retention: artifacts and the audit trail are kept (append-only, no purge path in the API); notes are retained but served for 90 days and
their quotas count only that window, so old notes can never lock a tenant out; a physical purge is an owner/DBA operation.

## 7. Audit events (hash-chained `hq.audit_events`)

`grant_request.create` (pending, ops + ttl, `notify_owner: true`; written by the definer), `grant_request.decide` (approved/denied, + `grant.issue`, carries the caps),
`grant_request.expire` (actor `cp`, written by the sweep, once per request), `artifact.put` (params_digest = content sha256; detail:
filename, version, bytes, media type; never content; written by `hq.artifact_put`), `note.put` (digest + size; written by `hq.note_put`), `oversight_read_grant.create` / `.revoke`,
`oversight.read` (actor `agent:miyar`, gateway TD-B; one aggregate event without tenant: grant, rows, tenants, classes, detail flag,
`before_seq`, PLUS one event per tenant read WITH `tenant_id` set and its row count, so each tenant's own trail shows the read; all written inside
`hq.oversight_read`, so no read exists without them), `dlp.leak_alert` (owner alert after repeated leak refusals), and `refused.<route>:<code>` for every refusal (including TD-A calling the
oversight read route: `_audit_td_a_attempt` writes the row before `_no_td_a` refuses; the repo's structural test requires `_no_td_a` on every
`/oversight*` and `/audit*` route, and it is on all four new ones). Replays by idempotency key write no second event. **Atomicity:** the router runs each request in ONE transaction (`hq_transaction`) and the
three creating definers write their own audit event, so there is no row without its event and no event without its row (tested by making the
audit insert fail: nothing is stored); `decide_request` runs the sweep, `issue_grant`, the request UPDATE and both audit events in that same
transaction (a failing UPDATE leaves no effective grant).

## 8. Idempotency

`idempotency_key` (`^[A-Za-z0-9_.:-]{8,128}$`) is required on the three agent writes. Unique per `(tenant, agent, key)` for requests
and notes, `(tenant, task, agent, key)` for artifacts. Same key + same request: the stored row is returned (`created: false`), no new
row, no new audit event. Same key + different request: 409 `idempotency_key_reused_with_different_request` (the request digest
includes tenant, task, operations, reason, ttl; artifacts compare filename / media type / sha256; notes title / sha256 / task).
Versioning is serialised per (task, filename) by an advisory lock plus a UNIQUE constraint.

## 9. Threat notes (adversarial pass, revised after the independent review)

| threat | mitigation | residual |
|---|---|---|
| model names another tenant / task | no such field; binding decides; `tenant_not_bound` / `task_not_bound`; tests incl. raw-SQL RLS; refusals are attributed to the BOUND tenant (an agent cannot write `refused.*` rows into another tenant's trail) | none known |
| stolen / guessed session key of another agent | keys are looked up per (agent, key); another agent's key = 404; the dispatcher's keys carry a random per-dispatch nonce (0017), so knowing the task id does not give the key | owner-bound keys are whatever the owner chose |
| agent self-approves a grant | decide is owner-only in API, RLS, trigger; request can only name vocabulary operations (checked in SQL too) | none |
| agent widens an approved grant | approval = subset of operations, ttl <= requested, task-scoped (`task_ids=[task]`), default caps from the vocabulary; a normal owner grant | owner can still approve a risky op: the UI must show reason + operations + caps; caps are stored, enforcement is the broker's |
| request spam / owner fatigue | 10/h per agent, 5/h per (agent, tenant), 5 pending, 24 h expiry; `notify_owner` audit flag | |
| prompt injection via stored text (artifact, note, reason, audit detail) | reads carry `reference_data: true` + notice; notes and artifacts are scoped to the task tree (never the whole tenant) and partitioned by trust domain; siblings only through an explicit share by the writer (section 14 B) | agents of one task chain read each other's notes, and a subtree reads what a writer explicitly shared with it (intended; plugin must wrap as reference data); the owner UI must render reasons/notes as text |
| **existence oracle: "is this name another tenant's?" through the refusal** | one generic `content_refused` for secrets AND leaks (byte-identical), no findings; refusals counted per agent BEFORE the scan (10/h, 25/day, then 429 even for clean writes); owner alert after 3 leak refusals / day; `dlp_reference` is loaded only after the gate | the stored / refused yes-no remains, throttled to <= 25 bits per agent per day and visible to the owner (`/dlp/refusals/list`); a compromised agent can still probe slowly |
| hidden / split tokens (ZWJ, ZWNJ, tag block, Cn, full-width, homoglyphs) | the whole default-ignorable property and Cn refused; ZWJ/ZWNJ only between joining-script letters; scans also run on a detection view (NFKC, marks and ignorables removed, Arabic / digit / homoglyph folding) | encodings the folding does not know (e.g. base64, rot13, leetspeak, reversed text) are not caught: heuristic by nature; personal-id shapes also block legitimate customer phone numbers |
| tampering with stored evidence | append-only triggers, no UPDATE/DELETE/TRUNCATE grant, sha256 CHECK, audit event carries the hash | a DB superuser can disable triggers or set `session_replication_role = replica` (the tests do, to move clocks); chain anchoring covers the audit trail |
| oversight grant widened by the grantee | grantee has no write path; guard trigger forbids any change but revocation; CHECKs forbid wildcard / > 30 d / > 200 rows | none |
| TD-A (or a compromised main) reads other tenants' audit | `/audit/oversight-read` refused for every non-overseer in the API (`_no_td_a`, TD-A attempts audited) and in `hq.oversight_read`; `/audit/list` is per tenant only since 0015 | none |
| compromised TD-B key | reads only what an ACTIVE grant of that agent allows: reduced fields, <= `max_rows` per call, **`max_total_rows` and `max_calls` for the grant's whole life**, 10/min per grant and 20/min per grantee, every call audited in the aggregate AND in each tenant's trail | the key alone is NOT enough any more (section 12 A: a live audit-task binding is required, made only by the owner / dispatcher); with a binding, a stolen key can pull at most the grant's total budget; keep it small |
| revoke races a running read | the read holds the grant row FOR SHARE: a revoke that arrives mid-read waits for it, every read that starts after the revoke commits is refused (tested with two connections) | a read already running completes ("immediate" = no NEW read after the commit) |
| write races an unbind / task transition | write definers hold the binding and task rows FOR SHARE until commit | none |
| quota races / lock-out | note quotas count only the 90-day window, per agent and per tenant, under advisory locks; task artifact bytes under a task lock; budgets and rate limits under grant / grantee locks (tests: exact counts with 6-10 concurrent connections) | |
| existence oracle through a tenant the caller typed | list routes ignore the typed tenant for attribution and answer a foreign real tenant and an invented one byte-identically | |
| audit chain flooding by refusals | pre-existing: every 403 writes an audit row | not addressed here |
| a stolen overseer key used from outside an audit session | every read and the grants list need `session_key` of a LIVE audit-task binding (re-checked and locked in SQL), tested: no key, unknown key, other agent's key, ordinary task, finished task, unbound -> nothing | an attacker who also controls the overseer's wake-up session (the gateway host) is the overseer |
| BASHT delegating across tenants on its own | a parent of another tenant makes the task `proposed` + owner-gated (0016, DB trigger); the dispatcher neither wakes nor binds it (0017 trigger), a binding to a proposed task is not live; every task main creates or delegates counts against one hourly limit; since round 5 a parentless (main-rooted) task additionally needs WRITE access, no hold / kill switch, room under per-tenant OPEN and hourly caps (owner-set, 0 = revoked), a clean DLP scan of title + brief (API only), and is flagged `origin` + audited `notify_owner` (0018 triggers, section 14 A); a parent must be live (no child of an unaccepted proposal or a finished task) | a compromised main can still create up to the caps in tenants where it holds write access (and up to the global counter under live owner-created parents); the owner sees each main-rooted one (digest) and can revoke per tenant at once; raw SQL as the runtime role skips DLP only |
| a capability on caps nothing enforces | `caps_enforced = false` on every vocabulary row: not requestable, not approvable, and since 0017 not grantable through `POST /grants` either (owner or main; DB trigger), and an older grant on such an operation is dead in `check_grant` / preflight | none: operations outside the vocabulary (plain tool allowances) stay grantable by design |
| `hq.oversight_scopes.all_tenants` (0003) | REMOVED by 0015 (table, route, function branch) | none: owner decision 2026-12-02 |

## 10. Decisions the owner must confirm

1. `main` can neither write nor read artifacts / notes (it has no task session) and cannot request grants (it uses `POST /grants`).
2. Overseers may write artifacts and notes in their own audit tasks; their notes live in a TD-B partition invisible to TD-A agents, and TD-A notes are invisible to them.
3. **DECIDED (round 5, section 14 B):** notes / artifacts stay ISOLATED BY DEFAULT along the parent / child chain (siblings excluded; a parent reads both). Sharing is possible only EXPLICITLY: the writer names `share_task_id` (its own task or an ancestor, same tenant, same trust domain) and the row becomes visible to that task's whole subtree; never across trees, tenants or trust domains.
4. Personal-identifier shapes (Saudi mobile, labelled national id) are refused in artifacts and notes by the shared detector (as `content_refused`); company identifiers (VAT, IBAN) are allowed in the tenant's own text.
5. ~~The audit task an overseer reads from may belong to any tenant it can read.~~ Changed in round 4 (section 13): the audit task must belong to one of the grant's tenants, so a live audit task of one tenant opens only the grants that cover it; the grant still fixes WHAT may be read. The defaults (`max_total_rows` 1000, `max_calls` 50 when the owner omits them) bound the volume.
6. `include_detail` is opt-in per call and only if the grant allows it; the default grant should not.
7. The grant vocabulary and its default caps (the numbers in section 6 are the CP's own proposal: the risk table has none) are owner-reviewed table content; changing them is a migration. Which broker enforces which cap, and when, decides when a row is switched on.
8. Refusal throttle values (10/h, 25/day, alert at 3 leaks) and per-grantee read limits are defaults in `hq.limits`.
9. Retention: notes served for 90 days (quotas count that window only), no purge path; artifacts kept indefinitely.
10. `all_tenants` removal (done, 0015): the rollback block restores it, seeded OFF.
11. **DECIDED (round 5, section 14 A):** BASHT (`main`) may create top-level tasks WITHOUT a parent task, within its approved permissions, and the hourly limit is NOT the only control. A main-rooted task (no parent, or under a main-rooted parent) needs WRITE access to the tenant, no hold / kill switch on main or the tenant, room under a per-tenant cap on OPEN main-rooted tasks (default 10) and a per-tenant hourly cap (default 5) in addition to the global 20 / hour, passes the DLP scan, is flagged `origin = 'main_top_level'` and audited `notify_owner`. After the round-5 review every task main creates is main-rooted unless it is a cross-tenant proposal or sits under a live owner-created parent, holds / kill switches and DLP bind every task main creates, and a parent must be live. The owner revokes per tenant (or for all, `*`) by setting the caps to 0. The database (0018 triggers) enforces everything except DLP, which only the API applies (section 14 A lists both sides). Cross-tenant delegation (section 12 C) is unchanged: a parent in another tenant still makes the task an owner-gated proposal.
12. **REVERSED (round 4).** It said: `POST /grants` (owner) and main's own short grants are outside the vocabulary / `caps_enforced` gate. The owner's rule "no capability activated on stored-but-unenforced caps" wins: an operation that overlaps a vocabulary row with `caps_enforced = false` is not grantable at all, by the owner or by main, until its caps are enforced (0017 trigger `grants_caps_gate`, API 422 `operation_caps_not_enforced`), and `check_grant` / preflight treat such an operation as not granted even under an older grant. Operations outside the vocabulary (plain tool allowances) keep working through `POST /grants` as before.

## 11. Review findings (cp_tools_review_opus.json) and where each is fixed

| # | finding | fix |
|---|---|---|
| H1 | refusal oracle, unthrottled | generic `content_refused`; `hq.dlp_gate` before the scan; `hq.dlp_refusals` + owner alert; `tests: test_refusals_are_throttled...`, `test_the_refusal_is_byte_identical...` |
| M2 | ZWJ/ZWNJ, Cn, full-width, homoglyph bypasses | `dlp.hidden_characters`, `dlp.detection_view`; parametrised bypass tests |
| M3 | per-call cap is not a volume bound | `max_total_rows`, `max_calls` under the grant lock; tests incl. 8 concurrent reads |
| M4 | notes quota lock-out | 90-day window, per-agent cap, tenant advisory lock; concurrency test |
| M5 | `list_notes` used the typed tenant | bound tenant; `store.resolve_scope` fixed the same way; test |
| M6 | audit outside the data transaction | definers write the audit events; `decide_request` one transaction; tests make the audit / update fail |
| M7 | `limit` narrowed, empty list = everything | HQ422 `limit_above_grant`, empty list refused in SQL, `is not None` in Python; direct-SQL tests |
| L8 | revoke / unbind TOCTOU | `FOR SHARE` on the grant row and on binding + task rows; two-connection tests |
| L9 | read audited without tenant | one `oversight.read` event per tenant, tenant set |
| L10 | vocabulary only in Python | `hq.grantable_operations` + `hq.operation_grantable` in `hq.grant_request_create` |
| L11 | limits per grant / agent only | per-grantee aggregate read limit; per (agent, tenant) request limit |
| L12 | weak tests | direct definer calls, real concurrency, oracle test, revocation test reworded (a superuser can disable triggers) |
| L13 | approval with `caps={}` | explicit `caps` accepted; default caps from the vocabulary |

## 12. Owner decisions of 2026-12-02 (round 3)

### A. Oversight reads need a live audit-task binding

`POST /audit/oversight-read` (and, for an overseer, `POST /oversight/read-grants/list`) take `session_key`. The API resolves it with
`resolve_scope` (404 `session_not_bound` for an unknown / expired / other agent's key; 403 `session_binding_required` without one) and
refuses a session whose task is not of kind `audit_request` / `evidence_request` (403 `oversight_read_needs_audit_task`). `hq.oversight_read`
re-checks in SQL (`lock_live_binding`, `HQ401` otherwise: no binding, binding of another agent, wrong kind) and holds the binding and task
rows `FOR SHARE` until commit. The bound task is stored in `hq.oversight_read_uses` (`task_tenant`, `task_id`) and on the aggregate and every
per-tenant `oversight.read` event (`task_id` and `detail.bound_task`). RLS on the grants and uses tables for an overseer additionally
requires `hq.has_audit_binding(tenant_ids)`. A stolen overseer key alone therefore reads nothing and lists nothing. Round 4 (section 13):
the dispatcher's key of the audit session is not derivable from the task id any more, and the bound audit task must belong to one of the grant's tenants. Tests:
`test_a_stolen_overseer_key_alone_reads_nothing`, `test_the_binding_is_enforced_by_the_database_too`, `test_every_event_of_a_read_records_the_bound_audit_task`.

### B. Notes and artifacts follow the task tree

Visibility of a note / artifact row N to an agent: the agent holds a LIVE binding (same rule as for writes) to a task R in the same tenant, R is N's
task or an ancestor or a descendant of it (`hq.task_related`, `parent_task_id` chain, depth <= 8), the agent's trust domain equals the row's
gateway, and the agent still has tenant access. Siblings, other trees, other tenants, other trust domains: no. The owner reads everything.
Enforced in RLS (`hq.task_scope_visible`: any live binding of the agent) AND in the API, where the PRESENTED session's task is the anchor
(`hq.task_related(tenant, presented task, row task)`), so an agent that holds bindings to two trees only reads the tree of the session it
presents. Out-of-scope answers are indistinguishable from "not there": `artifacts/get` -> 404 `artifact_not_found` (byte-identical to a missing
file or task), `artifacts/list` -> `{"artifacts": []}`; a note list simply omits them. Tests: `test_notes_follow_the_task_tree_not_the_tenant`,
`test_notes_visible_by_binding_only_in_raw_sql`, `test_artifacts_follow_the_task_tree_and_out_of_scope_looks_like_not_there`.

### C. Cross-tenant delegation needs the owner (migration 0016)

BASHT (`main`) has no session binding, so its "context" is the `parent_task_id` of `POST /tasks/delegate`. Precisely:
* parent in the SAME tenant as `tenant_id`: unchanged (assigned, dispatched);
* parent in ANOTHER tenant main can read (the parent is looked up by id among the tenants main can read): CROSS-TENANT. The task is created in the
  target tenant WITHOUT a parent link (the tenant-composite FK cannot span tenants), `state = 'proposed'`, `owner_gate = 'cross_tenant'`,
  `origin_tenant_id` / `origin_task_id` set (CHECK: origin differs from the tenant). The dispatch row exists (brief kept, `pending`, reason `awaiting_owner_acceptance`) but the
  dispatcher's sweep does not select it at all while the task is `proposed` (round 4: no re-marking, no starvation of the batch), the database
  refuses a dispatcher binding to it, and an owner binding to a proposed task is not a live binding. Only the OWNER can move it out of `proposed` or change its assignee (API:
  403 `cross_tenant_task_needs_owner_acceptance`; trigger `hq.tasks_owner_gate_guard`; the gate columns are immutable). After the owner accepts,
  the next sweep wakes it normally;
* audited: `task.delegate` (outcome `proposed`) and `task.delegate_cross_tenant` in BOTH tenants' trails (`proposed` in the target tenant,
  `proposed_outbound` in the origin tenant, detail with both tenants, parent, assignee, `notify_owner: true`);
* parent that main cannot read or that does not exist: 404 `parent_not_found` (as before);
* owner-requested tasks: unchanged (the owner decides anyway; a cross-tenant parent is still `parent_not_found`: no link across tenants);
* a cross-tenant `audit_request` (an audit is created `assigned`, never an owner-gated proposal): 422 `cross_tenant_audit_request_not_allowed`
  before anything is written (round 4);
* **top-level delegation (no parent) stays allowed** for any tenant main can write to: audited (`task.delegate` with `top_level: true`).
  Round 4: EVERY task main creates or delegates, in any tenant, with or without a parent, and every `POST /tasks` of main, counts against ONE
  hourly limit (`main_task_creations_per_hour`, default 20, 429 `delegation_rate_limited`), checked AFTER the idempotency lookup (an exact
  replay at the limit returns the existing task). Before, main could create an `assigned` anchor task in the target tenant with `POST /tasks`
  (unlimited) and delegate under it as a same-tenant parent: neither gated nor counted.
  **What this gate is and is not:** it stops an honest-but-careless main from moving work across tenants by accident; it does NOT stop a
  compromised main, which can always delegate without a parent to any tenant it can write to. Round 5 (owner decision 1, section 14 A):
  parentless delegation stays allowed, and it now has its own independent controls (write access, holds, per-tenant open and hourly caps,
  DLP, owner digest, revocation), all but DLP enforced by the database as well (section 14 A says exactly which).
Tests: `tests/test_hq_cross_tenant_delegation.py`.

### D. No capability on caps that nothing enforces

`hq.grantable_operations.caps_enforced boolean NOT NULL DEFAULT false`. `hq.operation_grantable(op)` = in the vocabulary;
`hq.operation_enabled(op)` = in the vocabulary AND `caps_enforced`. `hq.grant_request_create` raises `HQ422 operation caps not enforced`
(API: 422 `operation_caps_not_enforced`) for a vocabulary operation that is not enabled, `operation_not_grantable` for one outside the
vocabulary; `decide_request` refuses to issue a grant for a pending request that names a non-enabled operation (same code; the owner can still deny).
All five rows ship `false` (the plugin risk table gives these tools a `grant: true` gate but no executor enforces the spend / call caps),
so today NO operation can be requested or approved through this flow. To enable one once its executor enforces the caps:
`UPDATE hq.grantable_operations SET caps_enforced = true WHERE pattern = '<pattern>'` as a migration (the runtime role cannot), after which
requests, approvals and the caps stored on the grant work as in section 6 with no code change. `POST /grants/vocabulary/list` shows the state.
Round 4 (decision 12 reversed): `POST /grants` (owner or main) cannot issue such an operation either (section 13), and `check_grant` /
preflight answer not-granted (`operation_caps_not_enforced`) for a vocabulary operation that is not enabled, whatever grant exists.
Tests: `test_shipped_vocabulary_grants_nothing_and_the_owner_cannot_issue_it_either`, `test_the_migration_seeds_every_operation_disabled`.

## 13. Independent security review of round 3 (round 4 fixes)

| # | finding | fix | tests |
|---|---|---|---|
| 1 HIGH | D bypassed by `POST /grants`: owner or main could grant a vocabulary operation with `caps_enforced = false` (any caps, e.g. `max_usd` 999999) and preflight answered allow | 0017: `hq.operation_caps_unenforced(op)` (exact names, `prefix*` patterns and wildcard grants such as `broker__*` that reach into a disabled row) + `BEFORE INSERT OR UPDATE OF operations` trigger `grants_caps_gate` on `hq.grants` (binds every role, the table owner included); `store.issue_grant` maps it to 422 `operation_caps_not_enforced`; `check_grant` requires `hq.operation_enabled` for vocabulary operations, so older grants go dead (preflight reason `operation_caps_not_enforced`). Decision 12 reversed (section 10). Operations outside the vocabulary are unaffected | `test_post_grants_cannot_issue_an_operation_whose_caps_are_not_enforced` (owner, main, direct SQL as main and as table owner), `test_a_grant_on_a_vocabulary_operation_is_dead_while_its_caps_are_not_enforced` |
| 2 MEDIUM | A: the dispatcher's audit session key was `hook:hq:` + 20 hex of the task id (derivable), and any live audit task anywhere opened every grant | (a) every dispatch row has a random `wake_nonce` (122 bits); the dispatcher binds and records ONLY `hook:hq:<20 hex of the task id>-<32 hex nonce>` (trigger `session_bindings_dispatcher_guard`, `woken` guard); the nonce and the recorded key are not SELECTable by the runtime role (column privileges), the dispatcher gets the key from `hq.dispatch_session_key` (dispatcher / owner only). (b) Minimal design chosen: **the bound audit task's tenant must be one of the grant's tenants** (`hq.oversight_read` HQ403 -> 403 `audit_task_not_in_grant_tenants`; RLS `hq.has_audit_binding(tenant_ids)`; the overseer's grant list shows only grants covering the bound tenant). A per-grant explicit task binding was rejected as heavier (the owner would have to create the audit task before the grant) for little gain over the tenant rule | `test_knowing_the_task_id_and_the_overseer_key_is_not_enough` (real dispatcher path: derivable key, stored form, wrong nonce -> 404; the woken key reads; main / miyar cannot SELECT the nonce or key; the dispatcher cannot bind the derivable key), `test_a_live_audit_task_opens_only_the_grants_of_its_tenant` (API, definer, RLS), `test_second_review_dispatcher_cannot_forge_woken_or_cancel_a_live_dispatch` |
| 3 MEDIUM | C avoidable via an `assigned` anchor task (`POST /tasks`, unlimited) used as a same-tenant parent | one hourly counter for every task main creates or delegates (`store.main_creation_gate`, called by `create_task` for main after the idempotency lookup); limit row renamed `main_task_creations_per_hour`. Section 12 C states plainly that the gate stops an honest-but-careless main, not a compromised one | `test_every_task_main_creates_or_delegates_is_rate_limited`, `test_an_anchor_task_does_not_avoid_the_limit`, `test_an_exact_replay_at_the_limit_returns_the_existing_task` |
| 4 LOW-MEDIUM | `hq.bind_session` bound `proposed` tasks; `has_live_binding` / `lock_live_binding` treated them as live | 0017 trigger: a dispatcher binding of a `proposed` task is refused; `has_live_binding`, `lock_live_binding`, `task_scope_visible`, `has_audit_binding` (0013 / 0014, in place) and the API's `_LIVE_BINDING` exclude `proposed`. Owner binds stay possible but are not live until the owner accepts the task. Nothing legitimate relied on it (the whole HQ suite passes) | `test_a_proposed_task_is_never_bound_by_the_dispatcher_nor_live` |
| 5 LOW | cross-tenant `audit_request` by main: bare 403 `forbidden` | 422 `cross_tenant_audit_request_not_allowed` before the insert | `test_a_cross_tenant_audit_request_is_refused_explicitly` |
| 6 LOW | `hq.task_chain` / `hq.task_related` (definers) answered for any tenant | both return empty / false unless `hq.agent_can_access(p_tenant, 'read')` (true for the owner); still SECURITY DEFINER (the RLS and API callers keep working) | `test_task_chain_and_task_related_answer_only_for_a_readable_tenant` + the task-tree tests of section 12 B |
| 7 LOW | gated `proposed` dispatches re-marked every sweep (starvation of the 20-row batch) | the sweep selects `t.state <> 'proposed'`; the delegation stores reason `awaiting_owner_acceptance`; the first sweep after the owner accepts wakes it | `test_gated_dispatches_do_not_starve_the_sweep_and_are_picked_up_after_acceptance` |
| minor | `/grants/vocabulary/list` had no body model | `VocabularyListIn` (`extra="forbid"`, body `{}`) | existing vocabulary test |

Session key format change (for the plugin / gateway): dispatcher-created sessions are now `hook:hq:<first 20 hex of the task id, dashes removed>-<32 lowercase hex>`
(logical form, 61 characters; stored by the gateway as `agent:<agent>:hook:hq:...`). It matches the plugin's accepted shapes
(`HOOK_KEY_RE`, `HOOK_SESSION_RE`) unchanged; the plugin must never construct or derive a key, only forward `toolContext.sessionKey`.


## 14. Owner decisions of round 5 (migration 0018)

### A. BASHT may create top-level tasks; the hourly limit is not the only control (replaces open decision 11)

Owner decision: "Allow BASHT (`main`) to create top-level tasks WITHOUT a parent task, within its approved permissions, and do NOT rely on
the 20-tasks-per-hour limit as the only security control." Parentless delegation by main stays allowed with no owner gate (the round-3
owner gate for a parent in ANOTHER tenant is unchanged). The minimal set of independent controls:

**Which tasks.** A task main creates is MAIN-ROOTED unless it is an owner-gated cross-tenant proposal (section 12 C) or its parent is a
LIVE task the OWNER created outside a main-rooted tree: without a parent `origin = 'main_top_level'`, under any other parent
`origin = 'main_top_level_tree'` (a main-rooted anchor, an accepted cross-tenant proposal main created, a task a specialist created). This
closes the anchor path of round 4 (a parentless anchor made with `POST /tasks` and the delegations under it all count) and, after the
round-5 review, the proposal anchor (H1: a child of an unaccepted cross-tenant proposal had `origin` NULL and skipped every control).
`origin` is computed by the trigger on every insert (a value sent by any caller, the owner included, is overwritten) and immutable
afterwards (trigger, every role; no UPDATE grant). Work by other principals under a main-rooted parent inherits `main_top_level_tree`
(not counted: the counters count `created_by = 'agent:main'` only).

**Upgrade backfill** (Codex review of PR #78): on a database that already holds tasks, 0018 sets `origin` with the same rule BEFORE the
immutable-origin guard exists (user triggers off for that one UPDATE): main's parentless non-proposal tasks become `main_top_level`, a child
of a main-rooted task or a child main created under anything but an owner-created task outside a main-rooted tree becomes
`main_top_level_tree`. Main's earlier tasks therefore count against the open and hourly caps from the first insert after the upgrade.

**Live parents** (API and database; second review round C3 / C4 / C5): a `parent_task_id` (and the origin task of a cross-tenant
proposal) that is `proposed` is refused for EVERY principal; one that is `done`, `failed` or `cancelled` is refused for MAIN's `work` only
(409 `parent_not_live`; SQL: HQ409 `parent task not live`). An unaccepted proposal is no anchor for anybody; a finished task is no anchor
for main's work (review H1 / M4). The owner's follow-ups under a finished task and the overseers' evidence / remediation requests under a
failed one stay allowed. Main's `audit_request` under a finished owner task is allowed but main-rooted (the anchor is not live), so the
caps apply. The trigger locks the parent (and the origin task) `FOR SHARE`, so an owner's cancel that is in flight is waited for and then
seen (the FK alone takes KEY SHARE, which does not conflict with it); the API's earlier check only gives the clean code, the database is
authoritative. For the origin task of a cross-tenant proposal the caller must be able to read its tenant and the task must exist; a
missing, unreadable, proposed or finished origin task gets the same refusal (no oracle on another tenant). An exact replay of an existing
key is answered with the existing task, never refused by this. The dispatcher (`hq.task_chain_blocker`, owner / dispatcher only) leaves
pending any task with a `proposed` ancestor (belt and braces), and BLOCKS for good (dispatch status `blocked`, reason `parent_not_live`,
audited `task.dispatch` / `blocked`) the pending dispatch of a `work` task MAIN created, or of any `work` task whose wake-up MAIN
requested (`requested_by = 'agent:main'`), whose ancestor has finished (the mirror of the creation rule: main's audit request under a
finished task is allowed and is woken). Third review: main can no longer attach a wake-up to a task it did not create:
the `task_dispatches` insert policy (0010, narrowed in 0018) lets main insert only for a task with `created_by = 'agent:main'`, and
`POST /tasks/delegate` answers a replay whose existing task the caller did not create (e.g. main reusing the owner's idempotency key)
with 409 `idempotency_conflict`, attaching nothing. In short: the owner ending the anchor
stops main's work under it before it is woken. (The task row itself is left as it is: the dispatcher has no task write; the owner cancels
it if wanted. The owner's own work under a finished task is woken normally.)

**Controls**, checked by the API (`store.main_creation_gate`, after the idempotency lookup) AND, except DLP, by the database (BEFORE INSERT
trigger `hq.tasks_main_creation_guard`, which binds every INSERT through any route or raw SQL as the runtime role, under the same advisory
lock as the API):

| # | applies to | control | refusal |
|---|---|---|---|
| e | every task main creates | the global counter of round 4 (`main_task_creations_per_hour`, 20) | 429 `delegation_rate_limited` (SQL: HQ429) |
| b | every task main creates (also a cross-tenant proposal and work under an owner's parent) | no active kill switch (`*`, `agent:main`, `tenant:<t>`) and no live oversight hold on main, on the tenant or on the PARENT task; the API reads `hq.preflight('main', tenant, parent)`, the database `hq.main_creation_held(tenant, parent)`: the same scope | 423 `held` with `reasons` (SQL: HQ423) |
| a | main-rooted | main holds WRITE access to the target tenant (`draft` is enough only under a live owner-created parent, and for a cross-tenant proposal) | 403 `top_level_needs_write_access` (SQL: insufficient_privilege) |
| c | main-rooted | fewer than `open_max` OPEN (not done / failed / cancelled) main-rooted tasks of main in the tenant | 409 `open_top_level_cap` with `open_max` (SQL: HQ409) |
| d | main-rooted | fewer than `per_hour` main-rooted tasks of main created in the tenant in the last hour, WHATEVER their state now (cancelling a task frees the open cap, never the hourly one) | 429 `top_level_rate_limited` with `per_hour` (SQL: HQ429) |
| f | every task main creates, API only | title (and the brief of a delegation) pass the CP's DLP scan: hidden characters, secrets, another tenant's names / markers, canaries, personal identifiers; refusals counted and throttled like every other agent write (`route = task_top_level` for a main-rooted task, `task_main` otherwise, in `hq.dlp_refusals`) | 422 `hidden_characters_refused` / `content_refused`, 429 `content_refusal_rate_limited` |
| g | API | field sizes: title <= 300, brief <= 4000 (unchanged body models), idempotency key pattern | 422 |

Order (API): replay, parent live, (e), (b), then for a main-rooted task (a), (c), (d), and (f) last. The database checks the same order
without (f). **Integrity of the counted rows** (review H2 / H3), database only, every principal: `created_by` must be the inserting principal
(`owner` / `agent:<id>`; otherwise insufficient_privilege `created_by must be the inserting principal`), and `created_at` / `updated_at`
are set to the database clock at the insert (`clock_timestamp()`, also used for every one-hour window: neither a backdated value nor the
start time of a long transaction can move a row out of the window). **READ COMMITTED only** (second round C1): every owner / agent
insert into `hq.tasks` under REPEATABLE READ or SERIALIZABLE is refused (`task creation requires READ COMMITTED`, SQLSTATE 25000):
there the guard's counts, holds and parent states would be read from the snapshot taken before main's advisory lock (six parallel
inserts all passed a cap of 2; a kill switch turned on after the snapshot was not seen). The API always runs READ COMMITTED. **An exact replay** (same tenant + idempotency key) is never
counted or refused: the API returns the existing task (`created: false`), the trigger lets `ON CONFLICT` answer. Caps live in
`hq.top_level_caps` (`scope` = a tenant id or `*`; a tenant's own row wins; seeded `*` = 10 open, 5 per hour; NO row at all = 0, fail
closed). Only the owner (every row) and main (`*` and tenants it may read) can read it; `hq.top_level_caps_of` is SECURITY INVOKER (the
caller's read policy applies). The owner sets it through `POST /tasks/top-level-caps {scope, open_max, per_hour}` (definer
`hq.set_top_level_caps`, owner principal only, audited `task.top_level_caps` with `revoked` when a cap is 0). **Revocation** = caps 0 for a
tenant, or for `*`. `hq.main_creation_held` and the two trigger functions are not executable by the runtime role (review L6: the helper
was an oracle on other tenants' kill switches and holds).

**Owner visibility (no new channel).** EVERY task main creates writes exactly ONE audit event (actor `agent:main`, outcome `created`):
`task.main_top_level` for a main-rooted task, `task.main_created` for the others (a cross-tenant proposal, work under a live owner-created
task; second round C6). Detail: origin, `rooted`, parent, `owner_gate`, assignee, kind, `via`, `open` / `open_max`, `last_hour` /
`per_hour` (the tenant's main-rooted counts after the insert), `main_per_hour` (the global limit; main's global count is NOT in the
event, since each tenant's trail may be read by an overseer of that tenant alone; the owner reads main's per-tenant usage in the owner-only
`POST /tasks/top-level-caps/list`), `notify_owner: true`. `via` is INFORMATIONAL ONLY: the API sets the transaction setting `hq.create_via` to `tasks` / `delegate`, any other insert says
`sql`, and a raw-SQL caller can set the setting itself, so it proves nothing (C7). The event is written by the
database's AFTER INSERT trigger `hq.tasks_main_creation_digest` in the same transaction, so a raw-SQL insert produces it too (review M5) and
the API does not write its own. It sits next to the API's `task.create` / `task.delegate` (`top_level: true`) events: the same
`notify_owner` flag the owner's digest already shows for cross-tenant delegations, grant requests and leak alerts.
`POST /tasks/top-level-caps/list` gives the configured caps and, per tenant, main's current open and last-hour counts against the caps that
apply. Task objects carry `origin` (null for everything else).

**What the database enforces and what only the API does.** Database (binds raw SQL as the runtime role): live parent, `created_by`,
`created_at`, `origin`, the global counter, holds / kill switches, write access, the open and hourly caps, and the digest event. API only:
DLP (hidden characters, secrets, leak / canary / personal-identifier detection: a Python detector with per-tenant reference data, not
reproducible robustly in PL/pgSQL), field sizes, and the cross-tenant routing of `parent_task_id`. A runtime-role connection that bypasses
the API can therefore store un-scanned free text in a task title (and, as before round 5, in a `hq.task_dispatches` brief: main's
runtime-role principal may insert one for a task of a tenant it may draft); it cannot exceed any cap, hide the creation from the owner's digest, or create while held.

**Work under an owner's anchor (decided, C6).** Main's tasks under a LIVE task the owner created are not main-rooted: `draft` access is
enough and the per-tenant open / hourly caps do NOT apply. They stay governed by the global hourly counter (20), holds / kill switches
(main, tenant, the anchor itself), DLP, the live-anchor rule (the owner ending the anchor blocks their wake-ups) and the owner's digest
(`task.main_created` for each). The owner created the anchor, so the work under it is the owner's context; the per-tenant caps govern what
main starts on its own. Residual: within a live owner anchor main can add up to 20 tasks per hour (no standing cap), each visible in the
digest.

**What this is and is not.** The hourly counters bound the rate, the open cap bounds the standing amount of work main can put in a tenant
without the owner, write access confines it to tenants the owner trusted main with, holds and kill switches stop it at once, DLP keeps other
tenants' data out of the text (API), and every task main creates reaches the owner's digest. A compromised main can still create up to the
caps in tenants it can write to, and up to the global counter under live owner-created parents; it cannot exceed them by any route (API,
anchor, proposal anchor, finished owner task, forged creator, backdated row, replay, raw SQL as the runtime role). Not done: an owner
approval for every top-level task (the decision explicitly allows them without a gate); DLP in the database (see above).
Tests: `tests/test_hq_round5_owner_decisions.py` (decision 1 part: per-tenant caps, open cap freed by completion, anchor and children,
replay at the cap via API and raw SQL, caps 0 revoke and owner-only caps, write access, holds and kill switches, DLP, the database copy
of every check and the immutable `origin`; round-5 review regressions: children of an unaccepted proposal and of finished owner tasks
refused, the dispatcher never wakes a task under a proposed parent, forged `created_by`, backdated `created_at`, holds and DLP under an
owner's parent, a hold on the parent task, one digest event per row for API and raw SQL, cancelled tasks still count in the hourly cap,
no helper oracle for other agents; second round: REPEATABLE READ / SERIALIZABLE refused (6 parallel RR inserts), `created_at` is the
insert time, a concurrent cancel of the parent is waited for and seen, owners' follow-ups and overseers' requests under finished tasks,
main's audit request under a finished owner task is capped, no origin-task oracle, `task.main_created` and blocked wake-ups under an ended
owner anchor, the 0018 rollback block restores the 0017 schema exactly (pg_dump), the upgrade backfill).

### B. Notes and artifacts: isolated by default, shared only explicitly (replaces open decision 3)

Owner decision: "Notes between agents stay ISOLATED BY DEFAULT; sharing is possible only EXPLICITLY, within the scope of a shared task and
the authorized permissions." The round-3 rule (section 12 B: writer, ancestors, descendants, same trust domain, owner; siblings excluded) is
the default and is not widened.

* `POST /notes/put` and `POST /artifacts/put` take an optional `share_task_id`. The writer must hold a live binding (as for every write);
  the target must be the writer's OWN task or one of its ANCESTORS (`hq.task_chain`, same tenant by construction) and, if the target has an
  assignee, that assignee must be in the writer's trust domain (`hq.share_target_valid`). A sibling, a child, another tree, another tenant's
  task, a task across trust domains or an id that does not exist all answer the SAME `404 share_task_not_found` (byte-identical, no
  existence oracle; the refusal is audited against the bound tenant only), checked in the API and again in the definer (HQ404).
* A shared row is visible to every agent with a live binding to a task in the SUBTREE of the target (the target is in the reader's ancestor
  chain), in the row's trust domain: e.g. siblings under a common parent share by writing with `share_task_id = <parent>`. Never across
  trees, tenants or trust domains (the gateway filter of the policy is unchanged; a TD-B overseer under the same parent reads nothing of TD-A).
* Enforced in RLS (`hq.task_scope_visible(tenant, task, share)`, which also re-asserts that the target is in the row's own chain) and in the
  API (the PRESENTED session's task is the anchor, as in section 12 B). Out-of-scope reads are unchanged: `artifacts/get` 404
  `artifact_not_found`, `artifacts/list` `[]`, `notes/list` omits them. A share is PER ROW: for artifacts, per version (an unshared newer
  version stays private; the sibling's `get` without `version` returns the newest version it may see, `list` lists that one).
  **Accepted minor leak (round-5 review L7):** versions are numbered per (task, filename) across shared and private rows, so the
  `version` of a shared row tells a reader of the share how many versions of that filename existed before it (e.g. a sibling that sees
  only `plan.md` version 4 learns that versions 1..3 exist and are private to it; it never learns their content, size, digest or later
  versions, and a later private version is not revealed by anything the sibling can read). Numbering shared rows separately would change
  the identity of `(task, filename, version)` used by `get` / the idempotency rules; not done. Writers who want no such hint share under
  a fresh filename.
* The target is stored on the row (`share_task_id`, FK to the task), immutable (append-only trigger for every role, no UPDATE grant),
  part of the idempotency comparison (same key with another target = 409), recorded in the `note.put` / `artifact.put` audit event
  (`detail.share_task`) and returned by every note / artifact object (`share_task_id`, null = not shared).
* The 0013 signatures of `hq.note_put` / `hq.artifact_put` stay in the database but lose EXECUTE for the runtime role (the API calls the
  0018 signatures with the share target last).

Tests: `tests/test_hq_round5_owner_decisions.py` (decision 2 part: default isolation unchanged, share to the parent reaches the sibling and
only the shared version, refusals byte-identical for sibling / other tree / other tenant / unknown id / child, trust domains, raw-SQL RLS
with and without the parent binding, definer refusal, old signature not executable, immutability for the table owner, idempotency) and the
rollback test (0018 down to 0013 and back).
