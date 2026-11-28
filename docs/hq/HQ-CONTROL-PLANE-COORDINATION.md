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

## 4. Shared session-key convention: `agent:<agentId>:app:<threadId>`

B4 threads and HQ multi-agent sessions use **one** mapping, implemented once in `services/api/app/hq/session_keys.py`
(`build()` / `parse()`, pure functions with no dependency on the HQ flag or database):

| Key | Meaning |
|---|---|
| `agent:main:app:owner` | the existing owner app session — the **legacy thread**, never renamed or reused |
| `agent:main:app:<threadId>` | a B4 independent conversation with BASHT |
| `agent:<agentId>:app:<threadId>` | an app thread with another agent (HQ), same shape |

Grammar: `agentId` = `[a-z][a-z0-9_-]{1,31}` (the HQ registry id grammar; `owner` is never an agent);
`threadId` = `[a-z0-9][a-z0-9-]{2,63}` (a lowercase UUID fits). `owner` as a thread id is reserved for agent `main`. Every key
built this way also matches the existing engine-key validator `basht_chat._KEY_RE` (tested).

Rules:
* The **server builds keys**; a client never sends a free-form key (B02: "no broad arbitrary session IDs").
* B4 owns the thread table (in `public`, its own `0007`); it stores `agent_id` + `thread_id` and derives the key with the same
  grammar (the B4 simulation in `tests/test_hq_migrations.py` uses a generated column for exactly that). HQ refers to an app
  thread only by its key text.
* WhatsApp and other channel sessions (`agent:main:whatsapp:…`) are never produced or parsed as app keys, and their mappings
  are not altered.
* Recommended for B4: import `app.hq.session_keys` (it is flag-independent) or mirror its grammar with the same tests.

### 4.1 Hook sessions (HQ wake-ups) are a separate namespace

When the control plane wakes an agent for a task through the gateway's `/hooks`, it chooses the session key
`hook:hq:<id>` (gateway config: `hooks.allowRequestSessionKey: true` restricted by `hooks.allowedSessionKeyPrefixes:
["hook:hq:"]`, still to be verified in the lab) and records the task binding (`POST /internal/v1/hq/sessions/bind`, HQ track
`0002`). Lookups accept the logical key and the agent-scoped stored form `agent:<agentId>:hook:hq:<id>`. These keys never use the
`:app:` segment, so they cannot collide with B4 threads, and B4 never writes or reads `hook:hq:` keys.

## 5. Checklist for the P2-B4 implementer

- [ ] Your migration is `services/api/migrations/0007_<name>.sql` (or the next free number); nothing under `migrations_hq/`.
- [ ] No `REFERENCES hq.…`, no view over `hq`.
- [ ] Thread keys are built with `session_keys.build(agent_id, thread_id)`; the legacy `agent:main:app:owner` stays readable.
- [ ] `tests/test_hq_migrations.py` still passes (it applies a B4-like `0007` before and after the HQ track).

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
