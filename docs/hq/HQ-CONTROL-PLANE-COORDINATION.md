# HQ control plane ↔ app Phase-2 (P2-B4) coordination

**Status:** local, undeployed prototype. Everything described here is behind `HQ_CONTROL_PLANE_ENABLED` (off unless set to
`1/true/yes/on`). With the flag off the HQ router is not imported or mounted, and nothing runs the HQ migration track. No
Railway, CI, deploy-command or production setting was changed.

**Scope of this note:** how the HQ control plane (`services/api/app/hq`, `services/api/migrations_hq`) and the app's Phase-2
batch **P2-B4 / B02 "Independent conversations"** (`docs/BASHT-PHASE-2-ROADMAP.md` §4 B02, branch
`docs/basht-phase-2-roadmap`) share one database and one API without colliding.

---

## 1. The problem: one runner, one contiguous sequence

`services/api/app/db/migrate.py` (the **app track**) applies `services/api/migrations/NNNN_name.sql`. Its rules:

| Rule in `migrate.py` | Consequence for HQ |
|---|---|
| `discover()` requires versions **contiguous from 0001** (`0001..N`, no gaps) | A reserved range (e.g. `0900_hq_*.sql`) is rejected outright ("must be contiguous") |
| Any `*.sql` in `migrations/` must match `^\d{4}_[a-z0-9_]+\.sql$` | Nothing else can live in that directory |
| A database holding a version the build lacks is refused ("missing from this build") | If HQ took `0007` and B4 also took `0007` on another branch, whichever deploys second fails, and renumbering an applied file is impossible (checksums) |
| Applied files are checksum-locked | No "fix it later by renaming" |

B4 will very likely add `0007` (thread table, additive). HQ's draft (annex C7 §4) also said `0007_hq_control_plane.sql`.
**That would collide.** Changing the runner's semantics for existing migrations was ruled out.

## 2. Decision: a separate HQ track in its own schema

| | App track (unchanged) | HQ track (new) |
|---|---|---|
| Files | `services/api/migrations/NNNN_*.sql` | `services/api/migrations_hq/NNNN_*.sql` |
| Numbering | `0001..` — **owned by app batches** (B4 takes `0007`, then `0008`…) | `0001..` in its own sequence (today: `0001_hq_control_plane.sql`, `0002_hq_session_bindings_gateway_audit.sql`, `0003_hq_broker_bindings_r4_fixes.sql`) |
| Version table | `public.schema_migrations` | `hq.schema_migrations` |
| Objects | schema `public` | schema `hq` only |
| Runner | `python -m app.db.migrate` (not modified) | `python -m app.hq.migrate` (reuses `discover()`; same filename, contiguity and checksum rules) |
| Advisory lock | `7262024101` | `7262024102` (the runners never block or interleave each other) |
| Prerequisite | — | app `0001` applied (it creates the `safwan_app` role); the HQ runner refuses otherwise |
| Rollback | the app's own documented recovery | `python -m app.hq.migrate rollback --confirm-drop-hq` → `DROP SCHEMA hq CASCADE` |

Why this is safe for both:

* **No cross-track references.** No HQ object references `public` (tested: no `public.` and no `REFERENCES` outside `hq.` in
  the HQ SQL), and no app object may reference `hq`. Either track can therefore be rolled back without the other.
* **The app's security properties are unchanged.** All HQ SECURITY DEFINER functions live in `hq`, so the existing pin on the
  list of `public` definer functions still holds; HQ grants the runtime role `safwan_app` only `USAGE` on `hq` (no `CREATE`),
  adds no role and no membership, so the production guard `connect_runtime(production=True)` keeps accepting the real runtime
  login (tested).
* **Order-independent.** Tested both ways with a simulated B4 `0007`: B4 before HQ, and HQ before B4.

## 3. Rules both teams follow

1. **App batches own `services/api/migrations/`.** HQ never adds, renames or edits a file there. B4 takes the next free
   number (`0007`) without asking HQ.
2. **HQ owns `services/api/migrations_hq/`.** App batches never add files there.
3. **No foreign keys or views across schemas**, in either direction. If B4 needs to know about an HQ agent, it stores the
   agent id as text (validated by the shared grammar in §4), not a reference to `hq.agents`.
4. **Deploy order:** app track first, then (only when the owner turns HQ on) the HQ track:
   `python -m app.db.migrate && python -m app.hq.migrate`. Today nothing runs the second command; the Railway start/migrate
   commands are untouched.
5. **Rollback is per track.** B4 rolls back per its own recovery plan (its migration is additive, so recovery is "stop using the
   table"; never drop old history). HQ rolls back by dropping schema `hq` (HQ data only). Applied files are never edited
   (forward-fix with a new number in the same track).
6. **Merging:** whichever lands first, the other rebases with no renumbering. A reviewer only checks that no file was added to
   the other team's directory.

## 4. Shared session-key convention — aligned with what B4 shipped (P2 Track C)

**What B4 actually implemented** (origin/main `5809481` API + `0e03b24` app; engine `src/thread-keys.js`, sha256 `b9aea25e…`,
pinned in `tests/fixtures/basht-threads-contract.json`):

* The app and the API never handle an engine key. The API speaks **tids**: `legacy` or exactly 32 lowercase hex
  (`app/basht_threads.py` `LEGACY_TID` / `TID_RE`; the one legacy row has the fixed id `6c656761-6379-4000-8000-000000000000`).
* The engine bridge is the only builder of keys, in two forms, from a validated tid:

| tid | qualified (history, `sessions.*`, `models.list`) | unqualified (write link: `chat.send` / `chat.abort`) |
|---|---|---|
| `legacy` | `agent:main:app:owner` | `app:owner` |
| `<32 hex>` | `agent:main:app:owner:<32 hex>` | `app:owner:<32 hex>` |

R1's draft (`agent:<agentId>:app:<threadId>`, threadId a dashed UUID) **did not match** and was never deployed; it is withdrawn.
`services/api/app/hq/session_keys.py` now implements B4's format exactly (`build`, `unqualified`, `parse`, `thread_of_key`
= the engine's `threadKeys` / `threadOfKey`), and HQ uses the same shape for app conversations with other agents:

| Key | Meaning |
|---|---|
| `agent:main:app:owner` | B4's legacy owner conversation (never renamed or reused) |
| `agent:main:app:owner:<tid>` | a B4 independent conversation with BASHT |
| `agent:<agentId>:app:owner:<tid>` | (future, HQ) an app conversation of the owner with another agent; same tid grammar; `legacy` is main's only |

Rules (both tracks):
* the **server builds keys**, a client sends a tid; nothing is lowercased, trimmed or decoded (B4 lab E1: the engine merges
  unqualified keys case-insensitively and an uppercase qualified key hangs a request);
* `thread_of_key()` maps **only** main's keys back to a B4 tid: an HQ agent's app key is never mistaken for a B4 conversation;
* WhatsApp / channel keys (`agent:main:whatsapp:…`) and HQ hook keys (`hook:hq:…`, §4.1) are never produced or parsed as app keys;
* B4 owns its tables in `public` (`basht_threads`, `basht_sends`); HQ refers to a conversation only by its key text and never reads
  or references those tables (tested: no `basht_threads` / `basht_sends` / `public.` in the HQ SQL; no `hq.` in the app SQL).

Drift protection: `tests/test_hq_b4_alignment.py` checks `session_keys` against B4's API constants, against the contract fixture
(`legacyTid`, `tidPattern`) and against the engine's two key patterns pinned to the fixture's sha256 of `thread-keys.js`; a B4
regeneration from a changed `thread-keys.js` fails it.

### 4.1 Hook sessions (HQ wake-ups) are a separate namespace

When the control plane wakes an agent for a task through the gateway's `/hooks`, it chooses the session key
`hook:hq:<id>` (gateway config: `hooks.allowRequestSessionKey: true` restricted by `hooks.allowedSessionKeyPrefixes:
["hook:hq:"]`, still to be verified in the lab) and records the task binding (`POST /internal/v1/hq/sessions/bind`, HQ track
`0002`). Lookups accept the logical key and the agent-scoped stored form `agent:<agentId>:hook:hq:<id>`. These keys never use the
`:app:` segment, so they cannot collide with B4 threads, and B4 never writes or reads `hook:hq:` keys.

## 5. Checklist for the P2-B4 implementer — status after B4 merged

- [x] B4's migration is `services/api/migrations/0007_basht_threads.sql`; nothing under `migrations_hq/`.
- [x] No `REFERENCES hq.…`, no view over `hq` (tested on the real file).
- [x] Thread keys: B4's engine builds them (`threadKeys(tid)`); HQ's `session_keys` now mirrors that exactly (tested).
- [x] `tests/test_hq_migrations.py` applies the **real** 0007 before and after the HQ track (both orders), plus a simulated next app
      batch after HQ, and rolls HQ back with B4 rows in place (B4 data untouched).

### 5.1 Dependency and merge order (both tracks, concrete)

| Step | What | Depends on | Who |
|---|---|---|---|
| 1 | App `0001..0007` on `main` (B4-2 `5809481`, B4-3/4 `0e03b24`), `BASHT_THREADS` off | — | done (app) |
| 2 | Branch `hq-p2-controlplane` rebased on `0e03b24`; HQ track `0001..0004` (R1–R1.3) + `0005..0007` (P2 Track C) | step 1 | HQ (local, not pushed) |
| 3 | Review / PR of the HQ branch (after DEC-02: repos private) — merge **after** any app PR that is already open, rebasing HQ, never the other way | step 2 | owner |
| 4 | Next app migration: takes `0008` in `migrations/` with no HQ coordination needed (HQ owns only `migrations_hq/`) | — | app |
| 5 | Deploy: `python -m app.db.migrate` (app track, `safwan-db-job`, unchanged) **first**; then, only when the owner turns HQ on, `python -m app.hq.migrate` (nothing runs it today) | steps 3/4 | owner |
| 6 | `HQ_CONTROL_PLANE_ENABLED=1` on the API (never before step 5 for HQ); `BASHT_THREADS` is independent of it | step 5 | owner |
| 7 | Engine: broker `hq-cp-client` gets the P2 routes (§8); plugin sends `/usage/model-events` and `/budget/precheck` | step 6 | engine team |

Conflict rules: whichever lands first, the other rebases with **no renumbering**; a reviewer only checks that no file was added to
the other team's directory. Both tracks are independently re-runnable and independently roll back (§2, §3). The only shared file
edited by both is `tests/test_internal_auth_boundary.py` (route inventory): resolve a conflict there by keeping both lists.

## 6. What the HQ track contains (for reviewers)

Schema `hq`: `tenants`, `agents` (15 roles; readiness `target|lab|restricted|active|paused|degraded`), `agent_tenant_access`,
`tasks` (13 states, per-tenant idempotency key, delegation depth ≤ 2), `task_events`, `grants`, `approvals`
(digest-bound, single use), `effects` (at-most-once ledger), `budgets`, `usage_samples`, `kill_switch`, `knowledge_records`
(`global|tenant`), `oversight_holds`, `oversight_alerts` + `oversight_alert_acks` and `audit_events` (append-only hash chains);
HQ `0002` adds `session_bindings` (task ↔ hook session), `gateway_tool_events` (third append-only hash chain) and `limits`;
HQ `0003` (R1.2) adds the BROKER principal (`hq.is_broker()`), the `in_flight` effect state, `effects.action_class` with one
unresolved effect per (tenant, task, class), broker-only outcomes in `effects_guard`, advisory gateway usage, `oversight_scopes`
(all-tenants oversight, seeded off) with tenant-scoped oversight read policies, `tasks.kind` (overseers: evidence/remediation
requests only), per-agent audit-export quotas, `broker_event_append`, and `chain_heads()` / `chain_hash_at()` for anchoring.
HQ `0013`..`0015` (CP tools, `services/api/docs/hq/CP_TOOLS_DESIGN.md`): grant requests, artifacts, notes, owner-issued oversight read grants;
`0015` REMOVES the `oversight_scopes` all-tenants switch again (owner decision 2026-12-02: no general cross-tenant permission).
HQ `0004` (R1.3) adds `tasks_oversight_guard`: an overseer's evidence/remediation request leaves `proposed` only by an
**owner** decision, only the owner (re)assigns it, and afterwards only its assignee moves it (main has no coordinator powers over
it); TD-A agents, main included, insert `work` tasks only.
API: `/internal/v1/hq/*` (signed: owner = existing BFF HMAC; gateways TD-A/TD-B = `HQ_GATEWAY_TDA_SECRET` /
`HQ_GATEWAY_TDB_SECRET`; broker = `HQ_BROKER_SECRET`, §7). Tests: `services/api/tests/test_hq_*.py`.

---

## 7. BROKER principal contract (R1.2, HQ track `0003`) — for the engine team

**Status:** contract frozen for parallel implementation; local prototype, behind `HQ_CONTROL_PLANE_ENABLED` like everything
else. Source of truth: `services/api/app/hq/auth.py` (signing), `router.py` (`BROKER_ROUTES`), `store.py`, `migrations_hq/0003_*`.

### 7.1 Why

R4 M8: the broker held the TD-B key (it could assert miyar/haseen). R4 H4: agents could mark their own effects failed and retry.
From R1.2 the control plane knows **four** principals: owner (BFF), TD-A gateway, TD-B gateway, and **BROKER** (the executor
of external effects). The broker needs **only** `HQ_BROKER_SECRET`; it must not be configured with `HQ_GATEWAY_TDA_SECRET` or
`HQ_GATEWAY_TDB_SECRET` any more (remove `BROKER_HQ_CP_SECRET_TD_B` and the TD-A CP key from the broker's environment).

### 7.2 Signing (exact)

| Item | Value |
|---|---|
| Key (CP side) | env `HQ_BROKER_SECRET`, rotation `HQ_BROKER_SECRET_PREVIOUS`; ≥ 32 bytes. Refused with **503 `hq_broker_unconfigured`** if missing/short or equal to any of `HQ_GATEWAY_TDA_SECRET[_PREVIOUS]`, `HQ_GATEWAY_TDB_SECRET[_PREVIOUS]`, `SERVICE_AUTH_SECRET[_PREVIOUS]`, `BROWSER_SERVICE_TOKEN` (and a gateway key equal to the broker key makes the gateway fail closed too). Gateways keep working when `HQ_BROKER_SECRET` is unset. |
| Headers | `x-hq-gw: BROKER`, `x-hq-agent: <agentId>`, `x-hq-ts: <unix seconds>`, `x-hq-nonce: [A-Za-z0-9_-]{22,64}`, `x-hq-sig: <64 hex>` (each exactly once; mixing with `x-svc-*` headers = 401) |
| Canonical string | `"basht-hq-broker-v1\nBROKER\n<METHOD>\n<path?query>\n<ts>\n<nonce>\n<sha256hex(body)>\n<agentId>"` (UTF-8) |
| Signature | `x-hq-sig = hex(HMAC-SHA256(HQ_BROKER_SECRET, canonical))` |
| Freshness / replay | `|now - ts| ≤ 60 s`; nonce single-use (stored as `hq-broker:<nonce>`, separate from gateway and BFF nonces) |
| Auth failure | always **401 `service_auth_failed`** (no oracle) |
| `x-hq-agent` | the TD-A agent the broker executes for (`main`, `mizan`, `mimar`, `rawaj`, `ibdaa`; must be TD-A in `hq.agents`). `miyar`, `haseen`, `owner`, unregistered ids → **403 `agent_not_in_gateway_domain`**. The value must be the agent the broker correlated from the Gateway ledger/attestation, never model text. |

The engine's `hq-cp-client.mjs` works unchanged except: spec string `basht-hq-broker-v1` instead of `basht-hq-gw-v1`,
`gateway = 'BROKER'`, key env e.g. `BASHT_HQ_BROKER_SECRET`, and `assertionAllowed('BROKER', a)` = TD-A rule.

### 7.3 Route allowlist (everything else → 403 `broker_route_forbidden`, decided before body validation)

All routes are under `/internal/v1/hq`, `POST`, JSON body, `extra="forbid"` (unknown fields → 422).

| Route | Body | Reply |
|---|---|---|
| `/sessions/binding` | `{agent_id, session_key}` | `{agent_id, session_key, tenant_id, task_id, bound_at, expires_at, binding_id, gateway}` · 404 `session_not_bound` · 403 `binding_of_another_agent` |
| `/preflight` | `{agent_id, session_key, tenant_id?, task_id?, operation?}` | `{decision: allow\|deny, reasons: [...], tenant_id, task_id}` (tenant holds and tenant kill switch of the **bound** tenant are always evaluated) |
| `/effects/reserve` | `{session_key, step, payload_digest, action, approval_request_id?, lease_seconds? (30..3600, default 600), tenant_id?, task_id?}` | `{execute, effect}` · 422 `action_required` (broker without `action`, R1.3) · 409 `effect_unresolved {blocking_effect_id, blocking_state}` · 423 `effect_paused {reasons}` · 409 `task_not_executable_by_agent` |
| `/effects/in_flight` | `{session_key, effect_id, lease_seconds? (30..3600, default 300), tenant_id?}` | effect row (`state: in_flight`) · 409 `effect_not_pending` · 423 `effect_paused` |
| `/effects/confirm` | `{session_key, effect_id, effect_ref, tenant_id?}` | effect row (`confirmed`); idempotent for the same `effect_ref` |
| `/effects/unknown` | `{session_key, effect_id, error, tenant_id?}` | effect row (`unknown`) |
| `/effects/fail` | `{session_key, effect_id, error, tenant_id?}` | effect row (`failed`) |
| `/effects/retry` | `{session_key, effect_id, tenant_id?}` | `{execute: true, effect}` (state `pending`, attempt+1, max 3) — **only from `not_found`**, i.e. after the owner reconciled · 409 `effect_requires_owner_reconcile` |
| `/effects/get` | `{session_key, effect_id, tenant_id?}` | effect row |
| `/approvals/consume` | `{session_key, request_id, action, payload_digest, tenant_id?, task_id?}` | approval row (`used`) · 409 `approval_*` / `grant_inactive` |
| `/usage` | `{session_key, agent_id, cost_usd, tokens_in?, tokens_out?, tokens_cached?, tokens_cache_write?, tenant_id?, task_id?}` | budget status + `advisory: false` (broker-recorded usage is what budgets enforce) |
| `/broker/events` | `{session_key, event, outcome, effect_id?, params_digest?, risk?, tenant_id?}` (`session_key` as everywhere: optional only for unbound `main`) | `{seq}` — appended to the hash-chained audit trail as `broker.<event>`, actor `broker`; rate-limited per agent (`hq.limits.broker_events_per_agent_per_minute`, default 600) → 429 `broker_audit_rate_limited` |
| `/business/fingerprints/check` (P2-C) | `{session_key?, tenant_id?, business}` | `{kind, fingerprint, duplicate, blocking_state?, …}` (dry run) |
| `/business/fingerprints/reserve` (P2-C) | `{tenant_id (main unbound) \| session_key, proposal_ref, action, payload_digest, business}` | `{reserved, replay, fingerprint}` · 409 `duplicate_business_operation` |
| `/business/fingerprints/resolve` (P2-C) | `{…, fingerprint_id, outcome: confirmed\|failed\|unknown, effect_ref?}` | fingerprint row · 409 `fingerprint_requires_owner_reconcile` |
| `/egress/grants/check` (P2-C) | `{agent_id, domain, session_key?}` | `{allowed, via: category\|grant\|null, …}` |

Grammars: `session_key` `^[A-Za-z0-9:_.-]{1,200}$` (in practice `hook:hq:<id>` or `agent:<agentId>:hook:hq:<id>`);
`action` `^[a-z][a-z0-9_.:-]{1,79}$`; `step` `^[A-Za-z0-9_.:-]{1,80}$`; `event` `^[a-z][a-z0-9_.]{1,40}$`;
`outcome` `^[a-z][a-z0-9_:-]{0,59}$`; digests 64 lowercase hex; ids UUID.

### 7.4 Session rule (H3 / H2)

* Every broker call carries the acting agent's **host session key**. The CP resolves the agent's **live** binding
  (`hq.session_bindings`: not expired/revoked, task not finished, task still assigned to the agent, agent still has tenant
  access) and **derives `tenant_id` / `task_id` server-side**. A body `tenant_id`/`task_id` is optional; if present it must equal
  the binding (409 `tenant_not_bound` / `task_not_bound`); an `effect_id` must belong to the bound task (409 `effect_not_bound`).
* No `session_key` → **403 `session_binding_required`**; no live binding → **404 `session_not_bound`**.
* Only exception: `x-hq-agent: main` **without** a binding may omit `session_key` but must then send `tenant_id` (and `task_id`
  where the route needs one), and tenant holds / kill switch are evaluated for that tenant. A missing tenant → 422 `tenant_required`.
* The same rule applies to the TD-A/TD-B **gateway** principals on every tenant-data route (tasks, grants/check, approvals,
  effects, usage, preflight, knowledge, gateway/tool-events for TD-A non-main); see `store.resolve_scope`. Oversight routes
  (`/oversight/*`, `/audit/*`) are scoped by tenant access instead (R4 M4).

### 7.5 Effect protocol (H4) — what the broker MUST do

1. `reserve` (idempotent; `execute:true` only for the creator). `action` = the action class **derived from the broker route**
   (e.g. `daftra.invoice.create`), never from model text. It is **required** for the broker (R1.3, R5 N2: 422 `action_required`;
   the broker's class never falls back to the step). Only a gateway (plugin) reserve may omit it; the CP then uses `step` with a
   trailing `[_.:-]<digits>` removed. Concurrent **identical** reserves (same key) all get the replay `{execute:false}`, one
   executes, never 409 (R5 N1: reserves of one `(tenant, task, action)` are serialised on an advisory lock).
   While any effect of the same `(tenant, task, action)` is `pending`, `in_flight` or `unknown`, a reserve with a **different**
   payload or step is refused (409 `effect_unresolved`); the database enforces it with a partial unique index.
2. `in_flight` **immediately before sending**. This is the execute permission: exactly one caller wins `pending → in_flight`
   (whoever reserved it, plugin or broker); every other caller gets 409 and must not send. Send only after a 200.
3. After the provider call: `confirm {effect_ref}` · `fail {error}` only for a **definite** failure (provider refused, or the
   request provably never left) · `unknown {error}` for anything ambiguous (timeout, reset after send, 5xx after send).
4. `unknown` / `failed` leave only through the **owner** (`/effects/reconcile`: found → confirmed, not_found → not_found).
   Then, and only then, `retry` (from `not_found`) → back to step 2.
5. Lease expiry: `pending` or `in_flight` past `lease_until` becomes `unknown` (on the next reserve, or the owner sweep).
6. Gateway principals (the plugin) may still `reserve` and mark `unknown` (conservative), but `in_flight`, `confirm`, `fail` and
   `retry` are **broker-only** (403 `effect_outcome_broker_only`); `reconcile` is owner-only. The database trigger enforces the
   same split (`hq.is_broker()` / `hq.is_owner()`).

### 7.6 Residual risk (H2, design limit — stated precisely)

One TD-A gateway key lives on the TD-A host, where `main`'s `exec` can read it. With it, an attacker can still sign as any TD-A
agent. R1.2 narrows what that buys: every non-main TD-A call on tenant data must also present a **currently live binding** for
that agent (the CP creates bindings only for the task's assignee when it wakes the agent), so the forger is confined to tasks
that are bound right now, inside the bound tenant, and cannot record effect outcomes, retry, or move budgets (gateway usage is
advisory). What remains: (a) a bound session key is not a secret against a process that can read the gateway's state/logs, so
during a live binding the forger can act as that agent on that one task (read it, request approvals, reserve/mark unknown,
export audit events); (b) as `main` it keeps `main`'s own rights. The real fix stays DEC-05 (sandbox `main`'s exec away from the
state dir and secrets) plus the broker-side ledger correlation.


---

## 8. P2 Track C additions (HQ track `0005`–`0007`) — for the engine team

Everything below is behind `HQ_CONTROL_PLANE_ENABLED` like the rest; signing, session and refusal-audit rules are unchanged.

### 8.1 Cross-task duplicate external operations (`0005`, `app/hq/business.py`)

* `POST /effects/reserve` takes an optional `business` object. The CP computes the **business fingerprint** (never sent by a
  client) per family: `invoice` / `estimate` / `credit_note` = counterparty (`{id}` preferred, else `{name}`) + date + currency +
  total + hash of normalised lines; `payment` = target document + amount + date + currency; `journal` = date + currency +
  (account, debit, credit) lines; `generic` = canonical `payload` minus ids / notes / timestamps. Notes are always ignored (the
  broker writes the effect id into Daftra notes).
* A reserve whose fingerprint matches, within the family window (`hq.limits.business_fp_window_seconds_<kind>`, default 30 days;
  generic 24 h), an operation of the **same tenant** that is `pending` / `in_flight` / `confirmed` / `unknown` (legacy: `reserved`
  / `confirmed` / `unknown`) in **any** task, by **any** agent, is **409 `duplicate_business_operation`** `{kind, fingerprint,
  blocking_fingerprint_id, blocking_state, blocking_source, blocking_task_id, window_seconds}`. `failed` / `not_found` effects
  and `released` legacy rows do not block; `retry` re-checks.
* Exception: an **owner override** (`POST /business/overrides {tenant_id, kind, fingerprint, payload_digest, task_id?, reason,
  ttl_seconds ≤ 24 h}`), consumed atomically by the one reserve with exactly that digest (and task, if bound): single use.
* **Legacy path (main's broker console, no HQ task):** `POST /business/fingerprints/reserve` before executing, then
  `/business/fingerprints/resolve` (`confirmed` + `effect_ref` · `failed` = definite failure → released · `unknown`). `unknown`
  is resolved by the owner only. Broker only (`effect_outcome_broker_only` for a gateway).
* **Broker MUST** send `business` for every Daftra create route (invoice, estimate, credit note, payment, journal) and call the
  legacy pair on its legacy route. Owner decision: whether the CP should *require* `business` for broker classes `daftra.*`
  (today optional, so old brokers keep working).
* Serialisation: `pg_advisory_xact_lock(72620245, hashtext(tenant|kind|fingerprint))`, always taken after the (tenant, task,
  class) lock. Tested with 12 tasks / 2 agents and 6 effects + 6 legacy proposals released together: exactly one wins.

### 8.2 Usage meter → budget guard (`0006`, `app/hq/usage.py`)

| Route | Principal | Body | Reply |
|---|---|---|---|
| `/budget/precheck` | gateway (TD-A / TD-B) for itself | `{agent_id, provider, model, est_input_tokens, est_output_tokens (= max_tokens), est_cache_read_tokens?, est_cache_write_tokens?}` | `{decision, reasons, reservation_id, expires_at, estimated_cost_usd, price_version, budgets[{cap, spent, reserved, remaining, percent, period_start}], alert_level}` |
| `/usage/model-events` | gateway for itself | `{agent_id, provider, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, request_id, ts, reservation_id?, session_key?}` (no cost field: 422) | `{duplicate, event_id, cost_usd, price_version, reservation, key_scope, decision, budgets, crossed}` · 409 `usage_event_conflict` |
| `/budget/release` | gateway | `{reservation_id}` | the call never reached the provider |
| `/usage/summary` | owner (all + `*` global) / agent (itself) | `{agent_id?}` | per agent and global, day and month, in the budget zone |
| `/usage/prices`, `/usage/prices/list`, `/budget/settings` | owner (list: any) | versioned price row / `{timezone, reservation_ttl_seconds}` | |

Rules: idempotent by `(provider, request_id)`; cost = tokens × the price in force (newest `effective_from`), conservative `*`
default for unknown models; the seeded prices are **simulation** (`sim-2026-11`, flagged). Precheck denies when spent + reserved
≥ cap or spent + reserved + estimate > cap (global and per agent, day and month), under one advisory lock (`72620246`) shared
with the events; an unsettled reservation past its TTL (default 300 s) counts as spent at its estimate. Periods: calendar day /
month in `Asia/Riyadh` (owner-switchable), UTC stored. `hq.budget_status` (preflight, `/budget/check`) now reads the same ledger.
Plugin integration: precheck before every provider call, the event after (with the reservation id), release on a definite
pre-send failure.

### 8.3 Per-agent TD-A keys (`app/hq/auth.py`)

`HQ_TDA_KEY_MODE` = `domain` (default) · `optional` · `required`; keys `HQ_GATEWAY_TDA_SECRET_<AGENT>` (+ `_PREVIOUS`), ≥ 32 bytes,
all distinct; signature context `basht-hq-gw-agent-v1` (headers unchanged, `x-hq-gw: TD-A`). In `required` the domain key no
longer verifies TD-A calls. Recommended sequence: `optional` + one key per agent in the plugin's per-agent context → after
DEC-05 / Track S isolates main's exec from those keys → `required`.

### 8.4 Egress grants (`0007`, `app/hq/egress.py`)

Agents (overseers included; never `main`) `POST /egress/grants/request {agent_id, domain, include_subdomains?, reason,
ttl_seconds ≤ 7 d, session_key?}`; pre-approved when one of the agent's categories covers the domain (seeded from the engine's
R2.3 `official` / `research` lists and `DEFAULT_AGENT_EGRESS`), else `requested` until the owner `decide`s. The broker asks
`POST /egress/grants/check {agent_id, domain, session_key?}` and still applies its own allowlist / DLP / redirect rules; a
task-bound grant answers only inside that live binding. Requests are rate-limited (`egress_requests_per_agent_per_hour`, 20).

### 8.5 Knowledge seed import (`0007`, `app/hq/knowledge_import.py`)

Owner only: `POST /knowledge/import {label, records[≤200]: {seed_key, version, scope_kind, tenant_id?, domain, title, body, source,
confidence, sensitivity}}`, all or nothing, with the leak check (no tenant identifier / display name / registered identifier /
Saudi VAT-IBAN-ID-mobile shape in a global record; no other tenant's identifier in a tenant record; no canary anywhere) →
422 `knowledge_leak_detected {findings[index, field, kind, tenant_id?]}`. Versions per `(tenant, seed_key)`; a new version
retires the older. Leak markers: `POST /knowledge/leak-markers` (owner).

## 9. W3: public ingress for the control plane (`app/hq/ingress.py`)

The engine (OpenClaw `basht-hq` plugin) and the broker run in another Railway project, so they reach the control plane only through a
public domain on `safwan-api`. That domain is guarded; the rules below are the deployment contract and must hold before a domain
is generated.

### 9.1 Variables (names and non-secret values)

| Variable | Value | Effect |
|---|---|---|
| `HQ_PUBLIC_INGRESS` | `hq-only` | Requests that did not come over the private network reach only `/internal/v1/hq/*` and `GET`/`HEAD /health`; everything else gets the framework's own 404 (`{"detail":"Not Found"}`, byte-identical to an unknown route). |
| `HQ_PUBLIC_INGRESS` | `unguarded` | Explicit opt-out: no guard. Accepted only while the service has **no** public domain and **no** TCP proxy. |
| `HQ_PUBLIC_INGRESS` | unset / `0` / `off` / `false` / `no` | No guard (behaviour before W3). Accepted only while there is no public domain, no TCP proxy and `HQ_CONTROL_PLANE_ENABLED` is off. |
| `HQ_PUBLIC_INGRESS` | anything else (typos such as `hq_only`, `all`) | The API refuses to start. |

The API **refuses to start** (a `RuntimeError` naming the variable, never a value) when:
* `RAILWAY_PUBLIC_DOMAIN` is set (Railway injects it once the service has a public or custom domain) and the mode is not `hq-only`;
* `RAILWAY_TCP_PROXY_DOMAIN` or `RAILWAY_TCP_PROXY_PORT` is set, in **every** mode (see 9.3);
* `HQ_CONTROL_PLANE_ENABLED` is on and `HQ_PUBLIC_INGRESS` is unset/off (set `hq-only`, or the explicit `unguarded` opt-out).

Consequence for operations: remove a public domain **before** removing `HQ_PUBLIC_INGRESS=hq-only`; the other order makes the next
deployment fail to start (Railway keeps the previous deployment serving while the new one fails its healthcheck).

Independently of the origin of a request, `/docs`, `/redoc` and `/openapi.json` are not served in production (only with an
explicit `APP_ENV=development|test` outside Railway).

### 9.2 What an internet caller can observe on `/internal/v1/hq/*`

With the control plane on, `HQPreAuthMiddleware` sits in front of the HQ router (private and public callers alike):
* missing, duplicated, mixed (gateway + owner), malformed or stale (outside +-60 s) signature headers: the same
  `401 {"detail":{"code":"service_auth_failed"}}` as a bad signature, **before** any body is read or parsed (no 1 MiB JSON parse,
  no 400/422 parse answers);
* well-formed but unverified headers: any framework 400/404/405/422 is answered as that same 401, so routes and methods cannot be
  enumerated; only callers whose signature `require_hq_principal` verified see real validation/404/405 answers.

Not implemented in the app: a per-peer rate limit for unsigned or failed HQ requests. The codebase has no shared rate-limit store
(the owner-code limiter in `app/auth/owner.py` is specific to that route), and the peer address behind Railway's edge is only the
edge-supplied `X-Real-IP`. Rate limiting of the public domain belongs at the edge (Railway WAF/limits); every unsigned request is
already refused from headers alone, with no body read and no database access.

### 9.3 Known bypasses (never to be introduced)

The guard treats a request as private when its Host is `*.railway.internal` **and** it carries none of the edge's forwarding headers.
Header-free traffic is exactly what two things deliver, and both bypass the guard completely (every BFF route, and `/docs` outside
production):
* **A Railway TCP proxy on `safwan-api`.** It must never be added: `list-tcp-proxies` for `safwan-api` must stay empty. The API
  refuses to start while Railway's TCP proxy variables are present, but a proxy added to a running deployment is effective until the
  next restart, so check the list after every change to the service's networking.
* **Any SSRF-capable caller inside the same Railway project** (a service that fetches attacker-chosen URLs, such as a browser or a
  generic fetch proxy, reaching `http://safwan-api.railway.internal`). `safwan-browser` refuses `*.railway.internal`, private and
  metadata addresses (`services/browser/policy.mjs`, its tests) and must keep doing so; no new in-project service may fetch
  arbitrary URLs.

### 9.4 Unrendered templates are never keys

`looks_unrendered()` (`app/service_auth.py`, re-exported by `app/hq/auth.py`) refuses as "not configured" (503, the variable NAME is
logged, never the value) every HQ key **and** `SERVICE_AUTH_SECRET` / `SERVICE_AUTH_SECRET_PREVIOUS` whose value, after stripping,
starts with `$ % < {`, or contains `${`, `{{`, `}}`, `<%`, `%NAME%` or `$` followed by a letter/underscore. Hex and base64 secrets
(`openssl rand -hex 32`, `openssl rand -base64 32`) never match. A symbol-bearing secret that happens to contain one of these forms
(for example `}}`) is refused too (fails safe): regenerate it as hex or base64. While either `SERVICE_AUTH_SECRET` slot holds such a
value, every BFF-signed route answers 503 `service_auth_unconfigured`.
