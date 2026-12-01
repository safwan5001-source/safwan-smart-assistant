# BASHT batch 6: the API for search, sync and read state, and migration 0008

Status: development only. Nothing in this step has been applied to production: no Railway change, no production database write, no
production configuration change. **Merging, applying 0008 and turning each flag on need the owner's own approval.**
Contract: `scratchpad/b6/CONTRACT.md` §2 (the API side), §6 (migration numbering). Engine side (E1): `POST /app/v1/threads/search` with
`include`, feature `search.scope.v2`.

Code: `services/api/app/basht_threads.py` (`/read`, the list fields, the search route), `app/arabic_query.py` and `app/snippet_redact.py`
(new, pure), `app/basht_chat.py` (the `capabilities` object of `/engine-status`), `app/config.py` (three flags),
`app/db/smoke.py`, `migrations/0008_basht_thread_reads.sql`, `docs/MIGRATIONS.md` (the ledger) and
`tests/test_migration_ledger.py` (the guard, no database).

## 1. Flags and capabilities (all default OFF, exact value `on`)

Every B6 flag needs `BASHT_THREADS=on` as well. With a flag off the route or field does not exist and the answer is exactly what it was.

| Env on `safwan-api` | Enables | `capabilities.<name>` is true only when |
|---|---|---|
| `BASHT_READ_STATE` | `POST …/threads/read`, `unread` + effective `last_read_at` on every list item | the flag is on (the database is the only requirement: apply 0008 first) |
| `BASHT_SEARCH_V2` | sources, Arabic variants, date filters in `…/threads/search` | the flag is on **and** the engine's `/status` advertises `search.scope.v2` |
| `BASHT_SYNC` | announces that the live feed is enough for multi-device sync | the flag is on **and** the engine advertises `events.thread.v1` |

| (none: only used when the app asks for it) | `around` in `POST …/threads/history` (E2) | the engine's `/status` advertises `history.around.v1` (`capabilities.history_around`) |

`GET /internal/v1/basht/engine-status` gains `capabilities: {search_v2, sync_v1, read_state, history_around}` (booleans, `false` = not available) only
while `BASHT_THREADS` is on; with it off the view is byte-for-byte the old one. The app uses a feature only when its capability is true.

## 2. Routes (internal, signed call with an acting account, like every thread route)

- `POST /internal/v1/basht/threads/read {tid, upto_ms?}` -> `{tid, last_read_at, unread}`. `upto_ms` defaults to now and is clamped to
  the database's now. The mark only moves forward (`GREATEST` in the statement, and a trigger behind it), so an older or repeated call
  changes nothing. 404 `not_found` for another account's, a hidden or an unknown tid (nothing is written), 404 while
  `BASHT_READ_STATE` is off, **before** the body is validated (a 400/422 would reveal that the route exists). Audited as `basht.thread.read` with kind and status only.
- `POST …/threads/list` items gain `unread` and `last_read_at` (only with `BASHT_READ_STATE`; flag off: the old items). The effective
  read time is the later of `basht_thread_reads.last_read_at` and the older `basht_threads.last_read_at` (the PATCH `read: true` of B4).
  The first time read state is used for an account (its first list, or its first `/read`, whichever comes first; the account has no
  read row yet) every conversation it already has is **backfilled** as read up to its last activity, in one idempotent statement, so
  switching the flag on does not show every old conversation as unread; afterwards it is one index probe. A conversation created later
  has no row, so activity in it that the owner has not seen is unread until `/read`.
  `unread` = the conversation has activity past its creation **and** `last_activity_at` is later than the read time, compared in
  milliseconds (so a mark taken from the `last_activity_at` the app saw clears it). Never read + activity = unread; no activity = read.
  The legacy conversation is covered.
- `POST …/threads/search {q, sources?, from_ms?, to_ms?, limit?}` (all but `q` optional; the old body `{q}` is the same request):
  - Without search v2 (flag off, or the engine lacks `search.scope.v2`): the B4 route. One engine call, `{q, tids}`, apps only
    (`sources` other than `app` are dropped; none left = an empty answer without an engine call); `from_ms`/`to_ms`/`limit` still apply.
  - With search v2: `sources` default to `app`, `whatsapp_owner`, `main`; the engine gets `include` (never `app`, never a key: it builds
    the owner's WhatsApp and main keys itself) and, for `app`, the owner's own visible tids (<= 500); the query is tried as typed, then
    up to three Arabic variants **one after the other** within 4 s in total (the typed query always gets its normal timeout; a later
    variant is only started with 0.5 s left; no single call waits longer than min(what is left, 8 s), the typed query included, so a
    whole search never takes more than about 4 s); results are merged without duplicates on
    `(source, tid, message_id)`, ranked typed-query matches first then newest, filtered on `at` by `from_ms`/`to_ms`, cut to `limit`
    (<= 25). The answer: `{results: [{source, tid|null, message_id, role, at, snippet}], truncated, indexing}`. `truncated` is also set
    when the budget ran out, a later variant failed, timed out or was rate-limited by the engine, or the merge exceeded the limit.
    The typed query failing or timing out is a clean 502 `basht_unavailable`; the engine rate-limiting it is a 429 `rate_limited`;
    a later variant failing keeps what was found. A search makes up to 4 engine calls; the engine allows 120 per minute for the
    extended body (30 for the old one).
  - **Date filters narrow what the engine returned, they do not widen it.** The engine answers its best 25 (per call) for the query;
    `from_ms`/`to_ms` are applied by the API on those, so a narrow window can return few or no results while older matches exist.
    `truncated` is the only hint; the app should say "refine the search" rather than "nothing found" when it is true.
  - The B4 search path (v2 inactive) also sets `truncated` when it cut the answer to `limit`.
  - Every result must name a source that was asked for; an `app` result must name a tid that was sent; owner-side results carry no tid;
    anything else (a group, another agent, an unknown source) is dropped silently. Snippets are redacted again here
    (`snippet_redact.safe_snippet`: container paths, secret-looking material, controls, <= 300 characters) and a snippet with nothing
    left is dropped. The query, snippets, tids and message ids are never logged or audited (`variants` and counts only).
- **B6-4 (found by the chain verification): a reply that landed is activity.** With `BASHT_READ_STATE` on, a `chat.final` / `chat.error` that
  `POST …/events` carries for one of the owner's own visible conversations moves that conversation's `last_activity_at` forward to the event's own
  time (`GREATEST`, never into the future, so a replayed old event changes nothing), before the answer is returned. Before this, `last_activity_at`
  only moved when the owner SENT, when a page READ the finished run, or when the engine's state was asked for, so a reply that landed while no page
  polled that run (the phone was locked) never showed as `unread`. Flag off: nothing is written. Tests: `test_basht_read_state.py` (the last four),
  chain: `apps/web/e2e/chain/d-readstate.spec.mjs`.
- The live feed (`POST …/events`) and `/approvals` are otherwise unchanged: with `BASHT_THREADS` on every `chat.final`/`chat.error` already carries
  `thread` (the owner's visible conversation, else `unknown`/null) and `epoch` is passed through, so a new engine boot is visible.
  B6 only adds tests for this. There is no `chat.delta` type in this feed (the engine's ring does not emit one).
- `clientMsgId`: unchanged from B4 (reservation + `ON CONFLICT`); new explicit tests: the same id twice (or from two devices at once) is
  one engine dispatch with one run id, and sends keep their order.

Arabic variants (`app/arabic_query.py`, pure): at most 4 queries including the typed one: the typed query; its "light" form (tashkeel and
tatweel removed, whitespace collapsed) when it differs; then one word at a time with a prefix removed (longest of وبال وال بال لل ال و
ب ل, at least 3 letters must remain) or added (ال و وال ب بال ل لل, not to a word that already starts with the article), built from the
light form so **hamza and alef maqsura keep their correct spelling** (الأسبوع -> أسبوع, مستشفى -> المستشفى); the LAST slot is the
hamza-less normalised form (أ إ آ ٱ -> ا, ى -> ي), so it is never crowded out. Words under 3 letters, non-Arabic words and common
function words (على في من إلى عن and the list in `STOPWORDS`, also with a joining و/ف) are never prefixed, stripped or respelled
(على must not become the name علي). Deterministic order.

Snippet redaction (`app/snippet_redact.py`): only the first 4096 characters are examined and every pattern is linear or bounded, so no
input can stall a worker (200 KB adversarial inputs: tests, < 50 ms). It hides container paths after any non-word character
(`ملف:/data/x`), `NAME=value` and `NAME: value` for sensitive names (Arabic ones included), Bearer/Basic/Token credentials, URL
credentials up to the last `@`, key shapes and long hex/base64 runs.

### `POST /internal/v1/basht/threads/history` with `around` (E2)

`{tid, limit (1..100, default 50), around?: messageId}`. `around` is a message id (`[A-Za-z0-9_-]{6,100}`, else 400 `bad_request` /
`bad_cursor`), never together with `before` (400 `bad_request` / `around_and_before`). The answer is a window of `limit` rows centred on
that message (the same rows as paging back) plus both cursors: `{tid, messages, earlier, later, found}`. `earlier` continues upward (give
it as `before`), `later` is a plain message id to continue downward (give it as `around` again; the windows overlap and the caller drops
repeats by id), `null` at the newest end; `found: false` (no rows, both cursors null) when the id is not in the conversation. Without
`around` the answer is unchanged (no `later`). Ownership is checked first: another account's, a hidden or an unknown tid is 404 whatever
else the body holds. Only with `history.around.v1` on the engine (cached `/status`): otherwise **409 `not_supported`** and the engine is
not called; the app then keeps paging back with `before`. The engine's own errors map as for every history read (400 `bad_cursor`,
409 `link_down`, 502 otherwise; no engine text passes).

## 3. Migration 0008 (`migrations/0008_basht_thread_reads.sql`)

Additive only: one table `basht_thread_reads(account_id, thread_id, last_read_at, updated_at)`, primary key `thread_id`, the composite
key `(account_id, thread_id)` -> `basht_threads (account_id, id)` ON DELETE CASCADE (a row cannot point at another account's
conversation; FK checks bypass RLS), `account_id` -> `accounts` ON DELETE CASCADE, RLS `ENABLE` + `FORCE` with the same
`account_id = app_account_id()` policy as the other tenant tables, `GRANT SELECT, INSERT` and column-level `UPDATE (last_read_at,
updated_at)` to `safwan_app` (no DELETE), a trigger that keeps `last_read_at` from moving back and from claiming the future, `SET LOCAL
lock_timeout = '5s'`, idempotent, and a final shape check (columns, constraints, indexes) that refuses a same-named table of another
shape. Locks: a brief `SHARE ROW EXCLUSIVE` on `accounts` and `basht_threads` (milliseconds; blocks their writes, never reads).
No backfill. `docs/MIGRATIONS.md` records the number; `app/db/smoke.py` knows the table.

Apply it by the same procedure as 0007 (`docs/BASHT-B4-2-API.md` §5): merging into `main` triggers `safwan-db-job` automatically unless
its deploy is paused, so decide which is "the apply", take a snapshot first, and expect `applied: 0008` and `SMOKE PASSED`.
**Apply 0008 before turning `BASHT_READ_STATE` on**; with the flag off nothing reads the table.

## 4. Rollback

Turn the flags off (`BASHT_READ_STATE`, `BASHT_SEARCH_V2`, `BASHT_SYNC`): the routes answer 404, the list and search are the B4
shapes, `capabilities` goes false. The table stays and is harmless (nothing reads it). Deploy order: engine first (E1), then the API.

## 5. Tests

`test_migration_ledger.py` (guard + rules), `test_basht_thread_reads_db.py` (0008: twice, wrong shape, RLS between accounts, GREATEST,
cascade, locks, upgrade from 0007), `test_basht_read_state.py`, `test_arabic_query.py`, `test_snippet_redact.py`,
`test_basht_search_v2.py` (scope matrix, variants, merge/rank, dates, budget with a fake clock, failures, no logging of query/snippets/
tids), `test_basht_sync_v1.py`, `test_basht_history_around.py` (E2: capability, one request, 409 without the feature, bad id, around+before, another account, found:false, cursors sanitised, up/down walk). CI runs them with the rest (`pytest -q` on PostgreSQL 16 and 18).
