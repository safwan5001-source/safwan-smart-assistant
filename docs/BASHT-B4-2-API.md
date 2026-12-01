# BASHT batch 4, step P2-B4-2: the API for independent conversations, and migration 0007

Status: development only. Nothing in this step has been applied to production: no Railway change, no production database write,
no production configuration change. **Merging, applying 0007 and turning `BASHT_THREADS` on each need the owner's own approval.**

Sources: plan v2.2 (§3.5, §4, §5, §8, §10 P2-B4-2, §13), the independent reviews (P2-B4-0 ARCH REVIEW v1/v2 and the v2.1
confirmation), and the **engine contract** in `openclaw-railway-template` at **7fc95c5** (`docs/BASHT_APP_BRIDGE.md` "B4",
`src/app-bridge-threads.js`, `src/thread-keys.js`, `src/app-bridge-status.js`).

Code: `services/api/app/basht_threads.py` (new), `app/config.py` (`BASHT_THREADS`), `app/basht_chat.py` (thread capability ids,
shared history rows), `app/basht_live.py` (`thread` on approvals/events), `app/basht_media.py` (legacy `/new` refusal),
`app/main.py` (router, body limits), `app/db/smoke.py`, `migrations/0007_basht_threads.sql`, `scripts/backup-restore-rehearsal.sh`.
Tests: `tests/test_basht_threads_{db,api,concurrency,contract,flag_off}.py`, `tests/basht_threads_support.py`,
`tests/fixtures/basht-threads-contract.json` (+ its generator `tests/fixtures/gen_basht_threads_contract.mjs`).

## 1. The flag and what changes with it

| `BASHT_THREADS` (API) | Effect |
|---|---|
| unset, or anything but exactly `on` (default) | `/internal/v1/basht/threads/*` answers 401 unsigned (like every `/internal` route) and **404 `not_found` signed**, before any database or engine access. Every existing route is byte-for-byte what it was: `/engine-status` passes no thread capability id even if the engine advertises them, approvals and events carry no `thread`, legacy `/new` is not even preceded by an engine status read. Tested by `test_basht_threads_flag_off.py` (unset, `off`, `ON`, `1`, `true`, `on `). |
| `on` | The thread routes exist. `/engine-status` also passes `sessions.multi.v1`, `send.ws.v1`, `events.thread.v1`. Approvals, approval history and the event feed carry `thread` (`"legacy"`, a 32-hex tid, `"unknown"` or `null`), kept only for the calling account's own visible conversations (anything else becomes `"unknown"`); approvals add `thread_title`. The event feed's only caller, the web notify loop, sends no account: it is then filtered for the APPROVED OWNER (`basht_owner_account()`, the `auth_ensure_owner` rule, owner login configured) and never for any other account; no owner resolvable = every thread `"unknown"` (round-2 I-A). A lone UTF-16 surrogate in any JSON body is 400 `bad_request` (it was a 500 while rendering the 422). The pre-signature body ceiling of `/threads/send` and `/threads/sends/resend` is 19 MiB only now (flag off: the generic 1 MiB). Legacy `/new` is 503 `basht_unavailable` while the engine status cannot be read. **Legacy `/new` answers 409 `use_legacy_reset`** while the engine also has threads (F-I9; the owner resets the legacy context with `/threads/legacy/reset`); with an engine without threads `/new` works as before. |

`BASHT_THREAD_AUTO_TITLES=on` (default off) enables the opt-in excerpt titles of D-B4-8 (`patch {auto_title}`, never over a name
the owner gave). The engine has its own `BASHT_THREADS`; the app also needs `sessions.multi.v1` and `send.ws.v1` from the engine.

## 2. The contract (API side)

Every route is `POST /internal/v1/basht/threads/<route>` with a JSON body (fixed paths, no query strings, like the rest of the
BFF→API hop). Every thread route is for the APPROVED OWNER only (`basht_is_owner`, owner login configured): any other account is
404 (review M-8; the conversations live in the owner's engine agent). Order of checks, each before the next: service signature (401) → flag (404) → acting account `x-svc-acct` (403
`owner_session_required`) → body shape (400/422; tid is exactly `legacy` or 32 lowercase hex, client_msg_id a lowercase UUID,
**refused, never repaired**: braces, URNs, uppercase, spaces, `%2F` …) → engine capabilities from the cached `/status` (30 s):
without `sessions.multi.v1` + `send.ws.v1` = **404 `threads_unavailable`** (an older engine: its `/threads/*` are 404 too);
unreadable status = 503 for routes that call the engine (list/get/create/patch proceed) → ownership under RLS (another account's
or a hidden thread = **404**, never 403) → the engine.

| Route | Body | Answer |
|---|---|---|
| `list` | `tab: active\|archived\|hidden`, `cursor?`, `limit ≤ 50` | `{tab, threads[], next_cursor}`. DB only. Active: every pinned one first (`pinned_at ASC`, the legacy one included when pinned), then by `last_activity_at DESC, id`; opaque keyset cursor. Claims the legacy row for the owner on first use. |
| `get` | `tid` | `{thread}`; hidden: 404 `{code: not_found, hidden: true}` (for `?c=<tid>`) |
| `create` | `tid?` (idempotent retry), `title?` | `{thread, created}`; title «محادثة · <day> <month>» (Asia/Riyadh) unless named; **no engine call: the conversation starts on the engine default model**. Limits: 500 non-hidden (409 `thread_limit`), 30 per hour (429), `tid` of another account 409 `tid_taken` |
| `patch` | `tid`, `version?`, `title?`, `auto_title?`, `pinned?`, `archived?`, `hidden?`, `read?` | Title/archive/hide need `version` (409 `version_conflict {version}`); pin/unpin/read do not and are idempotent; 409 `pin_limit` with «يمكن تثبيت 5 محادثات كحد أقصى. ألغِ تثبيت إحداها أولًا»; archive and hide clear the pin, restore never re-pins; the legacy thread: 409 `legacy_not_hideable`. No delete exists. |
| `send` | `tid`, `client_msg_id`, `message`, `images?` (≤ 8, ≤ 6 MiB each, ≤ 14 MiB) | `{send}` (always 200 once a row exists; `existing: true` for a repeat). See §3. |
| `sends/status` | `tid`, `client_msg_id` | `{send, reconcile?}`; a stale reservation becomes `unknown`; an `unknown` one is reconciled read-only. (review b43 B1) An owned, visible conversation with NO record of that id answers 404 `{code: not_found, reason: no_send}` (also on resend/abandon) — the only answer from which the app may conclude "never reserved, so never sent"; a hidden/unknown conversation and the flag off stay a bare 404 |
| `sends/resend` | as `send` | the owner's «أرسل الآن» only: `{send, resent}` (for a refused send: the successor send) or 409 `resend_not_allowed {reason}` |
| `sends/abandon` | `tid`, `client_msg_id` | «تجاهل»: from `unknown`/`rejected`/`interrupted` |
| `sends/pending` | `limit ≤ 200` | (review b43, follow-up a) the account's `reserved`/`unknown`/`interrupted` sends in its own VISIBLE conversations, newest first; a stale reservation turns `unknown` first; no engine call, never a text |
| `run` / `stop` | `tid`, `run_id` | readable only through an owned `basht_sends` row of that thread (404 otherwise); the engine's run view (§3.3) + `state` |
| `history` | `tid`, `limit ≤ 100`, `before?` | rows as legacy `/history`, plus `runId` on replies and `resumed: true` on the engine-continued reply |
| `media` | `tid`, `msg`, `ref` | bytes (the legacy `/media` rules) |
| `state` | `tids[≤100]` | engine state of the caller's own visible tids only (`exists`, `archived`, `archive_reason`, `last_activity_at`, `has_active_run` or `unknown`), cached 15 s; moves `last_activity_at` forward (`GREATEST`, never past `now()`) |
| `search` | `q` | the API names the tids (own, not hidden, newest first, ≤ 500); hits outside them are dropped |
| `model/get`, `model/set`, `thinking`, `fast` | `tid`, value | per conversation; a new one is `started: false` on the default model; 409 `not_started`/`busy`, 400 refusals as the legacy routes |
| `restore` | `tid` | a conversation the ENGINE archived (30 days idle) back to active |
| `legacy/reset` | — | the explicit reset of the legacy conversation; 409 `unresolved_sends` while a legacy send is `reserved`/`unknown`/`interrupted` (plan §4.3 rule 4) |

Audit: `basht.thread.<action>` with the status, refusal code and thread kind (`legacy`|`t`) only. Never a title, text, tid or
client_msg_id (tested).

### 2.1 Contract-drift protection

`tests/fixtures/basht-threads-contract.json` is **generated from the engine code at 7fc95c5**, not typed from the docs: the
constants (`THREAD_FEATURES`, `DEFINITE_REFUSALS`, `ALREADY_SENT`, `NEVER_RESEND`, `STOP_CLASS`, the key patterns, the resend
window, the history limit) are imported from the engine's modules, and 71 `cases` are the real bridge router's answers
(`createAppBridge`, `BASHT_THREADS=on`, the engine's own fake links and real link validators, fixed clock) for every send answer
in the closed list, `already_sent`, every `outcome_unknown` reason, reconciliation, every resend refusal, every run-outcome shape
(running, done, truncated, error, `errorCode`, stopped, interrupted + resumed, textPending, incomplete, queued/located:false, 404),
history, state, search, model, restore, legacy reset, and the flag-off/old-engine 404. Its `source` records the commit and the
SHA-256 of the engine files it came from. (The engine moved to 2665ab7 meanwhile; regenerating against it gives identical cases.)

`test_basht_threads_contract.py` checks the API's constants against it, classifies every recorded send/resend answer, maps every
recorded run view, and fails on any field the engine adds that the API has not decided on. `test_basht_threads_api.py` also
replays every recorded send answer and run view through the real routes and the database. To re-check after an engine change:

```bash
node services/api/tests/fixtures/gen_basht_threads_contract.mjs /path/to/openclaw-railway-template > services/api/tests/fixtures/basht-threads-contract.json
cd services/api && uv run --frozen pytest -q tests/test_basht_threads_contract.py tests/test_basht_threads_api.py
```

## 3. The send state machine (A1)

```
send (POST, client_msg_id K)
  checks (shape, command filter, sizes)          -> 400/413, NO row
  txn 1 under pg_advisory_xact_lock(send, account):
    row for K exists                             -> its stored state (no engine call, ever, from this route); other body/thread -> 409 conflict
    thread archived (owner archive)              -> 409 thread_archived, no row
    another fresh `reserved` of this account     -> 409 busy {busy_thread}, no row
    INSERT ... ON CONFLICT DO NOTHING RETURNING  -> only the inserted row is dispatched
  COMMIT `reserved`
  ONE engine call  POST /threads/:tid/send {message, images?, clientMsgId: K}   (45 s, never retried, no redirects)
  txn 2: reserved -> accepted(run_id = K, engine_boot, engine_session_sha256) | rejected(code) | unknown
```

Classification (`classify_send`, the engine's closed list): **accepted** only for a 202 with `ok`, `runId == K`, `thread == tid`,
`ack ∈ {started, in_flight, ok}`, a 12-hex `boot`; **rejected(code)** only when the code AND its status are in the list: `busy` 409,
`busy_unknown` 503, `archived` 409, `conflict` 409, `cold` 409, `engine_starting` 503, `not_written` 503 (incl. `precheck_refused`,
`precheck_failed`), `bad_request` 400, `command_not_allowed` 400, `too_large` 413; **unknown for everything else**: no HTTP answer,
502 `outcome_unknown` (any reason), **409 `already_sent`** (the id may well have been sent), 404 (an engine rollback window; it also
drops the cached capabilities), any other status, body or a malformed 202. `unknown` is never retried automatically.

- **Stale reservation:** `reserved` older than 60 s (the worker died mid-call; the engine call times out at 45 s) becomes `unknown`
  on the next read, never "not sent".
- **Reconciliation** (`sends/status`, read-only): `GET /threads/:tid/sends/:K?since=<created_at ms>`; `found` with a valid boot ⇒
  `unknown → accepted` with the engine's CURRENT boot (N12). Not found or incomplete ⇒ stays `unknown`.
- **Resend** (`sends/resend`, the owner's button; review I-1/I-2/I-3). Common checks: same body (else 409 `conflict`), within
  24 h of `created_at`, never after `conflict`/`command_not_allowed`/`bad_request`/`too_large`, not an owner-archived conversation,
  under the send lock with the in-flight check, the legacy-reset lock and the shared 20/min send budget (per API worker, like every
  send path: a documented limit, not a guarantee across workers). Then, by the row's state:
  - **`rejected`** (a definite refusal: nothing reached the gateway) ⇒ a **new send**: a successor row with the id
    `uuid5(SUCCESSOR_NS, K)` and `supersedes = K` is reserved and committed together with `K → superseded` (final, shows
    `superseded_by`), then dispatched once through the ordinary `POST /threads/:tid/send`. Why not the engine's resend route: the
    API has no session hash for a refused send and the engine (no record of K after a gate refusal) answers `session_changed`
    for a conversation with turns (recorded: `review.resend_after_busy_null_hash`). A repeated click (or two devices) returns the
    same successor and never dispatches twice (unique index on `supersedes`, the lock, and the deterministic id).
  - **`unknown`** ⇒ the **same id** through `POST /threads/:tid/sends/:K/resend` (`originalAt`, `sessionSha256` when known); the
    row's `attempt` goes up by one and is committed first. A 202 ⇒ `accepted`. **Anything else leaves it `unknown`** ("may have
    been delivered"; the legacy reset stays blocked): a definite refusal of the resend is only reported (`resend_refusal`); an
    engine `resend_not_allowed` that is final for the id (`session_changed`, `window`, `refusal_final`, `other_thread`) sets
    `resend_closed` (never offered again, 409 `resend_not_allowed {reason: closed}` afterwards); `already_received` is settled by
    the read-only reconciliation (⇒ `accepted` when the engine finds `<K>:user`); `reconcile_incomplete`/`precheck_failed` leave
    it open.
  - **Late answers:** an outcome is written only for the attempt that made the call (`attempt` in the `WHERE`), and every
    send/resend call has an overall deadline (`SEND_DEADLINE` 50 s) below the 60 s staleness bound, so a stalled original call that
    finally answers can never overwrite a newer resend's reservation (test: the exact sequence).
- **Runs:** `done`/`error`/`stopped` ⇒ `done`/`failed`/`stopped`; `interrupted: true`, or `unknown` under a different engine
  boot ⇒ `interrupted` (terminal for K; a later terminal answer is still recorded; nothing is ever re-sent). The engine's
  `unknown` status is never terminal for the API. Every view field is explicit: `text_pending`, `located`, `truncated`,
  `incomplete`, `interrupted`, `resumed {run_id, text, text_pending}`, `error_code`.

**Atomicity guarantees (and their tests):** the reservation is committed before the engine is called (the fake engine reads the
row from another connection: `test_the_reservation_is_committed_before_the_engine_is_called`); a crash after the commit leaves
`reserved` → `unknown` with zero engine calls; concurrent identical sends make exactly one engine call (8 parallel requests on 8
connections; and again with the API lock removed, from the unique key alone); concurrent different sends dispatch exactly one
(2 and 6 parallel requests, forced to meet just before the INSERT: with the lock they cannot); concurrent resends make one call.
The database enforces the transitions too (trigger `basht_sends_transition`, all 72 moves tested, every role).

## 4. Migration 0007 (`migrations/0007_basht_threads.sql`)

Additive only: two new tables, their policies, grants, triggers, and one read-only `SECURITY DEFINER` predicate. No existing table,
column, policy, grant or function changes; no backfill (the legacy row is claimed at first use).

| Requirement | How |
|---|---|
| A send cannot reference another account's thread | `FOREIGN KEY (account_id, thread_id) REFERENCES basht_threads (account_id, id)` (FK checks bypass RLS; tested as superuser) |
| Globally unique thread id | `UNIQUE (id)` (the engine key carries no account) |
| One send per (account, client_msg_id), and across accounts | `PRIMARY KEY (account_id, client_msg_id)` + `UNIQUE (client_msg_id)` (the engine runId is K, global to the engine) |
| A single legacy row, the approved owner's only | fixed id `6c656761-6379-4000-8000-000000000000` with `CHECK (legacy = (id = …))`, global `UNIQUE INDEX … ((true)) WHERE legacy`, and a RESTRICTIVE INSERT policy `NOT legacy OR (account_id = app_account_id() AND basht_is_owner(account_id))`. `basht_is_owner()` is the same rule as `auth_ensure_owner()` (0005): the oldest non-disabled account (every owner login yields it). The API additionally requires owner login to be configured (`OWNER_ACCESS_CODE`). No owner ⇒ nobody (fail closed). |
| At most 500 visible conversations (create AND unhide) | the API under `pg_advisory_xact_lock(7710073, …)` and trigger `basht_threads_visible_limit` under the same lock |
| Pins: at most 5, legacy counts | trigger `basht_threads_pin_limit` under `pg_advisory_xact_lock(7710071, hashtext(account))`; `CHECK` pinned ⇒ not archived, not hidden |
| Hide with restore, no hard delete | `hidden_at`; no `DELETE` grant on either table; the legacy row `CHECK (NOT legacy OR hidden_at IS NULL)` |
| Column-level updates | `UPDATE (title, title_source, pinned_at, archived_at, hidden_at, last_activity_at, last_read_at, version)` on threads; `UPDATE (state, run_id, engine_boot, refusal, engine_session_sha256, updated_at)` on sends; `smoke.EXPECTED_UPDATABLE_COLUMNS` |
| RLS consistent with the existing tables | `ENABLE` + `FORCE`, `FOR ALL TO safwan_app USING/WITH CHECK (account_id = app_account_id())` as `sync_records` |
| States | `CHECK` on the state list (incl. `superseded`), run ⇔ accepted-family (an `abandoned` send may keep its run), refusal ⇔ rejected/superseded, `run_id = client_msg_id`, 12-hex boot, `attempt` 1..1000, `resend_closed`; the transition trigger on EVERY column (a refusal never changes on its own, `attempt` only +1 with a resend, `resend_closed` set once); a successor trigger (the superseded row must be the same account, thread and body); one successor per send (unique index) |
| Idempotent | `IF NOT EXISTS` / `OR REPLACE` / guarded policy creation; a final shape check refuses (and rolls back) a pre-existing table of the same name with another shape. Runner twice ⇒ `[]`; the file twice by hand ⇒ identical catalog (tested). A re-run takes no lock on any pre-existing table; it does briefly lock its own two tables (ENABLE/FORCE RLS, CREATE OR REPLACE TRIGGER) |
| No lock on existing tables | only a brief `SHARE ROW EXCLUSIVE` on `accounts` (creating the FKs; blocks account writes, never reads, for milliseconds); `SET LOCAL lock_timeout = '5s'` makes it fail fast instead of queueing (tested: observed locks, and a held `ROW EXCLUSIVE` lock makes it fail in < 15 s with nothing applied) |

Tested on PostgreSQL 16 and 18 (locally both, CI matrix both): `test_basht_threads_db.py` (isolation, FKs, uniqueness, legacy claim
and its race, pin limit and its race, all state moves, upgrade from 0006 with data in every existing table unchanged, idempotency,
locks), `test_smoke.py` (the smoke knows the new tables), and the backup/restore rehearsal (PG16 → fresh PG18: `REHEARSAL PASSED`,
including the legacy binding, the restrictive policy and the transition trigger after restore).

## 5. Manual production apply (owner-run)

**Important:** `safwan-db-job` watches `services/api/migrations/**` and runs `python -m app.db.migrate` on deploy, so **merging
0007 into `main` applies it automatically** unless its automatic deploy is paused first (docs/INDEPENDENT-SECURITY-REVIEW.md
IR-B1). Decide which one is "the apply" before merging.

1. **Quiet time**, outside 23:45–01:30 UTC, no app turn running (plan §11.3 steps 1 and 3 for an API deploy).
2. **Snapshot:** an encrypted Postgres snapshot / logical dump (`pg_dump --format=custom`), and a restore test into a scratch
   database (the rehearsal script's steps). Record the snapshot id and the restore result.
3. **Apply (owner):** either pause the `safwan-db-job` automatic deploy, merge, then run the job once by hand with its usual start
   command (`python -m app.db.migrate && python -m app.db.bootstrap runtime && python -m app.db.smoke`); or accept the
   merge-triggered run as the apply, at the quiet time chosen in step 1.
4. **Evidence:** the job output `applied: 0007` (a re-run says `nothing (up to date)`), `SMOKE PASSED` (it now checks the two
   tables' privileges, column grants, RLS/FORCE and policies), and the `schema_migrations` row for `0007`.
5. **Deploy the API with `BASHT_THREADS` unset** and verify nothing changed: `/api/health`, one legacy app turn, System Status.
6. The flag is turned on only in P2-B4-4, after the engine conditions (D-B4-9 guard, W1) — never in this step.

If the migration fails (e.g. `lock_timeout` because an account write was running), nothing is applied (one transaction); retry at a
quieter moment.

## 6. Rollback and compatibility

- **Flag:** unset `BASHT_THREADS` and redeploy the API: thread routes 404, existing routes as before. Rows stay; `unknown` sends stay
  `unknown` and are reconciled after re-enabling; nothing is retried in either direction.
- **Code:** Railway rollback of the API to the batch-3 deployment. The tables stay (expand only); the older code never reads them.
  An older build must not run `migrate` against a database that has 0007 (`migrate.py` refuses: "database has migrations missing
  from this build") — that refusal is the intended safety, not a fault.
- **Schema (only by an explicit owner decision, after a snapshot):** `DROP TABLE basht_sends; DROP TABLE basht_threads; DROP FUNCTION
  basht_sends_transition(), basht_threads_pin_limit(), basht_is_owner(uuid); DELETE FROM schema_migrations WHERE version = '0007';`
  This loses every conversation title/pin and send record; the engine keeps the conversations themselves.

| API ↓ / engine → | old engine (no threads) | new engine, flag off | new engine, flag on |
|---|---|---|---|
| old API (batch 3) | as today | as today | as today (no thread routes used; legacy `/send` gains the engine's global cap) |
| new API, flag off | as today | as today | as today (thread ids not passed on) |
| new API, flag on | 404 `threads_unavailable` before any call; `/new` works | same | threads work; legacy `/new` → 409 `use_legacy_reset` |

## 6.1 Review of the app step (b43-app): additive API changes

- `no_send` (above), `sends/pending` (above).
- Approvals and `approval.requested` events (flag on only) pass a plugin approval's `severity` (one of info/low/medium/warning/high/critical)
  and `tool_name` (identifier characters, ≤ 64); anything else is dropped. Flag off: the old shape.
- `/engine-status` (flag on only) passes `writeLinkProfile` (`A`|`B`) and `threads: {writeLink?, resumeGuard?: {configured: true|false|null}}`.
- No migration. Tests: `tests/test_basht_threads_review_b43.py` (PG16 and PG18).

## 6.2 Security campaign fixes (b4-sec): deploy order and rollback

No migration; every change is additive or a refusal of a non-owner account.

- **Owner-only doors.** The API's session lookup (`/internal/v1/auth/session` and every `/auth` route that resolves a session, the
  passkey login included) serves the approved owner only and answers `owner: true`; a call that acts for a non-owner account is
  404 on every BASHT route (approvals, decide, events, legacy chat, media, search, voice, model, the control routes) and on
  `/internal/v1/browser/tasks*`. A call without an account (the notify loop, a door on its own legacy code) is unchanged.
- **Deploy order: none required.** The web door refuses only an answer that says `owner: false`; an answer WITHOUT the field (an API
  from before this change) is still the owner's. So web-first, API-first, an API-only rollback or a web-only rollback all keep the
  owner signed in. During a window where the web is new and the API old, a non-owner session is let in exactly as before the fix
  (the product cannot create one); once the API is new it refuses such a session itself.
- **Rollback:** a Railway (API) or Vercel (web) rollback of these commits alone is safe in either order; no data changes.
- **Engine follow-ups (optional, detected at run time):** the thread run view's `sessionSha256` is stored on a send that had none
  (so a one-turn conversation's lost send can be resent with the same id); legacy search posts `{q}` to `POST /search` when the
  engine advertises `search.post.v1`, else uses the GET as before.

## 7. Deviations from the plan (with reasons)

1. **Legacy row bound to the approved owner**, not "the first account that asks" (plan §5 note): owner requirement; enforced by the
   database (restrictive policy + `basht_is_owner`) and the API.
2. **`UNIQUE (client_msg_id)` across accounts** in addition to the per-account key: the final engine contract requires a globally
   unique clientMsgId (its runId is K across all conversations).
3. **`engine_session_sha256` comes from the engine's 202** (`sessionSha256`), not from an API pre-check: in the final engine the
   bridge does the `describe` pre-check itself and returns the hash (null for a new conversation).
4. **`409 already_sent` is `unknown`**, per the engine contract (it is not in the closed list).
5. **API in-flight cap** (one fresh `reserved` per account, under a DB advisory lock) in addition to the engine's global cap: no
   double dispatch across API workers.
6. **Fixed legacy id + `CHECK`**, and the pin limit and state transitions also **enforced by triggers**: defence in depth behind the API.
7. **`interrupted → done|failed|stopped`** is allowed (a late terminal answer is recorded; nothing is re-sent), and the API marks
   `interrupted` when the engine says so or when `unknown` under another boot.
8. **An owner-archived thread refuses sends** (409 `thread_archived`) until unarchived; engine archive is `restore`.
9. **Two Codex P2 findings on WIP 2b012ed fixed**: abandoning an `interrupted` send failed the run CHECK (now allowed, keeping its
   run); archive + hide in one patch assigned `pinned_at` twice (assignments are now unique per column). Each has a regression test.
11. **Two Codex P2 findings on c404dcb fixed**: (a) unhiding a conversation now takes the create lock and enforces the 500-visible
   limit (409 `thread_limit`), and the database enforces it too for INSERT and unhide (trigger `basht_threads_visible_limit`, under
   the same per-account lock 7710073, like the pin limit); (b) the legacy reset's check and its engine call are one critical
   section: it holds a session-level advisory lock (7710074, wait bounded by `lock_timeout` 5 s, held at most `RESET_TIMEOUT`,
   no transaction open across the engine call) while a legacy send/resend takes it SHARED with a non-blocking try inside its
   reservation transaction: a send during a reset is 409 `busy` (legacy) at once with no row; a committed reservation makes the
   reset refuse `unresolved_sends`; a reservation in progress makes the reset wait (milliseconds) and then refuse.
13. **Round-2 review of 0091f66**: I-A (event feed filtered for the owner when the notify loop sends no account), I-B (a resend's
   outcome write is protected like send's: `recorded:false`, never 503), M-a (a successor keeps the original created_at: API and
   trigger), M-b (`successor_taken`), M-c/M-d (known limits above), M-e (the trigger's window refusal is 409 `window`), M-f (409
   `attempts`), M-g (`clock_timestamp()` for reservation times), M-h (a failed unlock never masks the reset's result), M-i
   (existing successor read with the stale rule; unhide limit after the version check; indexes in the shape check; deadline threads
   documented); a lone surrogate is 400 app-wide (this also changes the legacy routes' former 500 into a 400).
12. **Independent review of c404dcb**: I-1 (a refused send is resent as a superseding NEW send; an unknown one the engine cannot
   reconcile is closed for good), I-2 (a refused resend leaves an unknown send unknown), I-3 (`attempt` token + overall deadline),
   M-1 (`/new` 503 on an unreadable status), M-3 (crafted cursor 400), M-4 (trigger on every column), M-5 (lock wording), M-6 (19 MiB
   ceiling only with the flag on), M-7 (bare 400 `bad_request` is unknown), M-8 (owner-only thread routes; event `thread` ownership
   filter), M-9 (READ COMMITTED explicitly, `already_received` reconciled, history `bad_cursor` 400, per-worker budget documented).
   No engine change.
10. **Two Codex P2 findings on WIP 80bc2ae fixed**: a resend now refuses an owner-archived conversation (409 `thread_archived`,
   before reserving) and spends the shared 20/min send budget (429 `rate_limited`, before the reservation commits).

### 7.1 Known limits (documented, not fixed in this step)

- **A crash between a reservation and its dispatch** (the process dies after the COMMIT, before the engine call): the row turns
  `unknown` after 60 s and nothing was sent. For an ordinary send or a same-id resend the owner can resend it once the engine
  says it never saw it; a **successor** (the new send that replaced a refused one) that crashes this way ends `unknown` with no
  engine record and no session hash, so its own resend is closed by the engine (`session_changed` → `resend_closed`) and the
  owner sees "انسخ النص إلى المسودة" — the same pattern as any reserve/dispatch crash, never a duplicate (round-2 M-c).
- **No transaction-mode pooler.** `/threads/legacy/reset` holds a SESSION-level advisory lock across its engine call. Behind a
  transaction-mode pooler (PgBouncer `pool_mode=transaction`) that lock could stay on a server connection another client then
  uses, or be taken and released on different ones. The API must connect to Postgres directly (as today) or through a
  session-mode pooler; this is a hard constraint for the deferred PgBouncer work (round-2 M-d; `app/db/scope.py` says so too).
- **Deadline threads.** A send/resend call past `SEND_DEADLINE` is abandoned as "no answer" (unknown); its daemon thread keeps
  running until urllib's per-operation timeout and its answer is dropped. At most one such thread per stalled call.
- **The 20/min send budget is per API worker** (an in-process counter, as for every send path).

## 8. Left for later steps

BFF and client (P2-B4-3: pass `access.account`, `clientMsgId`, the thread routes; `lib/engine-status.ts` allowlist), UI and
enabling (P2-B4-4). `apps/web` is unchanged in this step. The engine-side conditions for enabling (D-B4-9 guard verified and on,
W1) are unchanged and still required.
