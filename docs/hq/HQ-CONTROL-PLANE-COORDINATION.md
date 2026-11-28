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
| Numbering | `0001..` — **owned by app batches** (B4 takes `0007`, then `0008`…) | `0001..` in its own sequence (today: `0001_hq_control_plane.sql`, `0002_hq_session_bindings_gateway_audit.sql`) |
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
HQ `0002` adds `session_bindings` (task ↔ hook session), `gateway_tool_events` (third append-only hash chain) and `limits`.
API: `/internal/v1/hq/*` (signed: owner = existing BFF HMAC; gateways TD-A/TD-B = `HQ_GATEWAY_TDA_SECRET` /
`HQ_GATEWAY_TDB_SECRET`). Tests: `services/api/tests/test_hq_*.py`.
