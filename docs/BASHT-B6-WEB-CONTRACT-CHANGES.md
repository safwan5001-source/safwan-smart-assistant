# B6 — web package (W): contract clarifications and deviations

Everything below is additive and gated; nothing changes while the three capabilities are absent. Each item says what the web side
assumed, so the API (A) and engine (E) packages can confirm or correct it at merge.

## Clarifications (the contract was silent on the exact wire)

1. **Capabilities on the wire.** The web reads them from the API's engine-status answer
   (`GET /internal/v1/basht/engine-status` → BFF `GET /api/basht/engine-status`) as a `capabilities` object that holds **only the ones that
   are on**, each an explicit `true`:
   `"capabilities": { "search_v2": true, "sync_v1": true, "read_state": true }`.
   Absent object / absent key / any other value = off. (A: add it in `_engine_status_view`.) The web keeps a 30 s-throttled read of this
   (the existing engine-status store), so a flag switched off takes effect on the next focus/visible read.
2. **`/api/basht/events` answer.** camelCase and minimal: `{ available, events: [{ id, type, at, thread }], epoch, latest, nextAfter, more, truncated }`.
   Only `chat.final | chat.error | chat.delta | chat.message | thread.* | gateway.up | gateway.down` records are forwarded (approval,
   automation and other records never reach this route), and `thread` is `"legacy"`, a 32-hex tid, `"unknown"` or null.
   The web treats `chat.final`, `chat.error`, `chat.message` and `thread.*` as "this conversation changed". `chat.delta` is **not** a
   refetch trigger (it would re-read the history on every chunk; other devices see the whole answer when the turn ends).
3. **Read-state events.** The feed has no "conversation was read" record, so a read mark made on device B reaches device A at A's next list
   refresh (focus / visible / any conversation event), not instantly. **Suggestion (A/E, optional):** emit a `thread.read` record on
   `threads/read`; the web already refreshes the list on any `thread.*` event, so it would then be instant with no web change.
4. **Which route classes the budget.** `POST events`, `POST threads/search`, `POST threads/read` and the POST form of the legacy `search` are
   counted in the door's READ budget (240/min), not the 30/min WRITE budget that guards sends; `events` has its own limits on top
   (one concurrent long poll per device = one session cookie → 429 `busy`; ≤ 6 polls/min/device → 429 `rate_limited`).
5. **`unread` semantics the UI relies on.** *(B6-4: confirmed WRONG on the real API and fixed there: `last_activity_at` did not advance when a reply landed with no page polling the run; it now advances from the `chat.final` / `chat.error` the feed carries — see BASHT-B6-API.md §2.)* `unread = last_activity_at > last_read_at`, where `last_activity_at` **must advance when the
   assistant's reply lands** (not only when the owner sends). If the API only bumps it on send, a reply that arrives on another device
   would not show as unread. (A: please confirm / test.) Observed on the current API (e2e): `last_activity_at` is also bumped when a
   device READS a finished run's result (a second or so after the reply, with no feed event). A device that already shows the
   conversation then keeps it unread until its next list refresh (focus / visible / next event). Harmless, but a `thread.*` event on
   that bump (or on `threads/read`) would make it exact.
6. **One read mark per conversation (not per device).** `basht_thread_reads` is keyed by `thread_id` (contract §2), so reading on one
   device marks it read for all of them. Consequence the UI embraces: the conversation that is **open on a visible page is being read**;
   a reply that lands there is marked read at once. Unread therefore shows for conversations that no visible page has open.

## Deviations / additions

7. **Search hits and `around` for app conversations.** The contract says a hit opens "with the existing `around` window". That window
   exists only for the legacy readable-key history route (`POST /internal/v1/basht/history { key, around }`). The thread history route
   (`POST /internal/v1/basht/threads/history { tid, limit, before }`) and the engine's thread history have **no `around`**.
   Web: the BFF forwards `around` (validated, never together with `before`) so that an API/engine that learns it works at once;
   until then the client reads back up to 8 earlier pages (50 rows each) until the message appears, keeping the rows it paged in.
   A hit older than ~400 rows of one conversation says "الرسالة في جزء أقدم…". **(A/E, optional):** accept `around` in
   `threads/history` (+ engine) to make this exact and one request.
   **E2 (done):** engine `GET /threads/:tid/history?around=` (`history.around.v1`) and API `threads/history { around }` (answer adds `later`,
   capability `history_around`) now exist. With `capabilities.history_around` the browser opens a hit with ONE `around` request; scrolling
   up continues with `earlier` (`before=`), scrolling down with `later` (`around=<later>`, appended and merged by message id, the log does
   not follow the new rows, no «new» count). Without the capability, or when that request fails (409 `not_supported`, an engine error),
   the old paging fallback runs unchanged. A hit that is `found:false` says «الرسالة لم تعد في هذه المحادثة». Also fixed there: a hit
   arriving together with a conversation switch first reads that conversation's own newest page (its cursor and rows), instead of the
   previous conversation's.
8. **Search hit ids.** The BFF/browser accept message ids matching `^[A-Za-z0-9_-]{6,100}$` only (the same pattern as the API's `around`
   field); a hit with another id shape is dropped, so the engine must hand out ids in that alphabet for main / WhatsApp rows.
9. **GET `?q=` compatibility shim kept (documented, deprecated).** `GET /api/basht/threads/search?q=` and `GET /api/basht/search?q=`
   still answer for a page cached before this release (answer shape unchanged; the second also sends `Deprecation: true`). The new client
   never uses them (POST body). Remove one release later. **Not changed:** `GET /api/basht/memory/search?q=` (B5-7 control route, not part of
   B6): it still carries the query in a URL.
10. **Read-only viewer key.** The browser never names an engine key. A hit's `source` (`main` | `whatsapp_owner`) is turned into a key by
    the web from the owner's own readable list (`GET /api/basht/sessions`): `main` = exactly `agent:main:main`; WhatsApp = the newest
    non-writable session whose channel is WhatsApp and whose key is not a group. If the list does not hold it, nothing opens.
11. **Test double in the web e2e (until the API ships B6).** *(B6-4: the API ships B6 now and `apps/web/e2e/chain-engine.mjs` runs the engine's REAL bridge behind it; the `b6-*` specs run on that chain whenever `BASHT_ENGINE_DIR` is set. The shim stays ONLY as the fallback of the repository's own CI, which has no checkout of the engine repository — see `docs/verification/b6/README.md`.)* `apps/web/e2e/b6-shim.mjs` stands between the BFF and the REAL API in the
    chat-ui stack and answers only the new contract routes (capabilities, `unread`/`last_read_at` on the list, `threads/read`,
    `threads/search` v2); everything else, including the `events` long poll, is the real API relaying the fake engine (whose `/events` is now
    a real long poll, with `eng.emit`, `eng.restartFeed(epoch)` and readable conversations incl. a WhatsApp GROUP that must never be found).
    When the API carries the B6 routes (and the fake engine speaks `search.scope.v2`), drop the shim: keep `b6: true` for the readable
    conversations and remove the `shim` start in `threads-stack.mjs`; the specs read `owner.shim.state` for a few switches (capabilities,
    indexing, failures), which then become API flags / engine fakes.
10. **Read-only viewer key — picked by the server.** The browser sends only the hit's `source` to `GET /api/basht/viewer?source=main|whatsapp_owner`
    (new BFF route, 404 unless the API's `search_v2` capability is on); the BFF reads the owner's readable list (`/internal/v1/basht/sessions`)
    and answers `{ source, key }`: `main` = exactly `agent:main:main` (must be in the list, non-writable); `whatsapp_owner` = the ONE readable,
    non-writable WhatsApp session that is not a group — if there are zero or several the answer is 404 (never "newest"). The viewer then uses
    the existing readable-key history route with `around`. **(A/E, optional, makes it exact):** flag the owner's direct chat in `/sessions`
    (e.g. `owner_dm: true`) so the BFF can name it without inference.
11. **Search budget.** The UI searches from 3 letters, after a 400 ms pause (chips: 300 ms trailing, so a burst of taps is one request), with at
    most one search in flight; the browser's abort reaches the API call of a search (and only of a search). A BFF 429 on search carries
    `Retry-After: 15`; the UI shows «تمهّل قليلًا ثم أعد البحث» and retries once by itself after it (cap 60 s).
12. **One polling tab per device.** Tabs elect a leader with Web Locks (`basht-sync`); followers do not poll, refresh when they become visible and
    on a BroadcastChannel nudge (`events-arrived`) from the leader; without Web Locks the old behaviour (quiet 429 `busy` handling) applies.
13. **Flags-off cost.** With the capabilities absent: no request to engine-status from the shell's search dialog unless BASHT chat is configured,
    no `/events`, no `/threads/read`; the sync runner, the search chunks and the Arabic folding are separate lazy chunks.
14. **Test double in the web e2e (until the API ships B6).** `apps/web/e2e/b6-shim.mjs` stands between the BFF and the REAL API in the
