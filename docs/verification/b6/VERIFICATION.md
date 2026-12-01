# B6-4 — the four packages together: verification evidence

Status: development only; nothing here touched production, Railway or a push. Commit is local.
What was verified: web (`apps/web`, BFF + UI) → the **real** API (`services/api`, PostgreSQL, `BASHT_THREADS/READ_STATE/SEARCH_V2/SYNC=on`) → the engine's
**real** bridge (`openclaw-railway-template` `src/app-bridge.js`, branch `b6-vEng` @ `140538e`, with its real gateway link and write link) → a **fake gateway**.
No test double between any two real parts (the harness is described in `README.md`, section "B6-4 — the CHAIN harness").

Machine: 4 vCPU Linux VM, 16 GB, otherwise idle during the measurements (`uptime` load 0.6–1.9 while a benchmark ran, 0.0–0.3 between). PostgreSQL 16 for the
runs, API suite also on 18. Chromium 158 (iPhone 13 emulation); WebKit is not installed on this machine.

## 1. Evidence table

| # | Check | Result | How to rerun (from `apps/web`, env in `README.md`) |
|---|---|---|---|
| 2a | `/status` features → API `capabilities`: `search_v2`, `history_around`, `read_state`, `sync_v1` appear exactly when flag + engine feature say; each one off alone; all flags off; engine without the feature → API falls back (B4 body, apps only, ONE engine call, other sources dropped with no engine call, viewer route 404) | 9/9 | `e2e/chain/run.sh a-capabilities` |
| 2b | Search through the chain: `الأسبوع` finds `أسبوع`, `مستشفى` finds `المستشفى`, `على` stays one call and never becomes `علي`; typed query first, ≤ 4 engine queries, typed matches rank first; main / WhatsApp-owner / app labelled right; **group, another contact, another agent (also its owner-DM key), cron, a forged app tid and a "group dressed as direct" key never reach the browser even when the gateway returns them**, and are never even asked for; date filters; `indexing` / `truncated`; engine rate limit → 429 `rate_limited` + `Retry-After: 15`; secrets / tokens / `/data/…` paths planted in snippets are gone; gateway failure → clean 502 without engine text, a hung gateway is cut inside the API's budget, a failing later variant keeps what was found; the read route refuses the group and every other key | 9/9 | `e2e/chain/run.sh b-search` |
| 2c | History `around`: a hit at #3 of a 600-row thread = **one** gateway read, window starts at the first row; walking down with `later` reaches the newest row with no gap, in order (merged by id); a hit at #300 + up (`before=`) + down covers exactly the 600 rows; `found:false`; malformed / `around`+`before` = 400; engine without `history.around.v1` → 409 without calling the engine, paging back still works | 6/6 | `e2e/chain/run.sh c-around` |
| 2d | Read state: unread after the assistant's reply, same on a second device, clears on read (also from the other device), never moves back (`GREATEST`), a future mark is clamped; **a reply that nobody is polling still makes it unread (found a bug, fixed: §2 F1)**; unknown / bad ids; per-account isolation at the database as the API's runtime role (SELECT / UPDATE / INSERT / DELETE under another account and with no account); **backfill** when the flag is switched on (all existing conversations start read, only later activity is unread, idempotent over restarts) | 4/4 + 1/1 | `e2e/chain/run.sh d-readstate d2-backfill` |
| 2e | Sync, two browser contexts = two devices on the chain: a message answered on A appears on B within the poll window once, no reload; reading position kept; unread dot appears on B, clears on open, A sees it read; hidden tab stops polling and resumes; second concurrent poll = 429 `busy`, second tab does not poll (no busy loop); capability off = no poll, no dot; **engine restart (new epoch from the real link) → full re-read** | 7/7 | `CHAT_UI_BROWSER=chromium PW_CHROMIUM_PATH=… playwright test -c e2e/chat-ui/playwright.config.mjs b6-sync` (with `BASHT_ENGINE_DIR` = chain) |
| 2b/2c UI | Search UI + opening hits (app hit at its message via `around`, read-only viewer for main / WhatsApp, no composer), states, a11y (axe light + dark, 44 px, RTL), the search budget (7 chip taps = one request, 2 letters nothing, 429 = quiet note + one retry), `around` fallbacks (capability off, engine refuses) | 5 + 1 + 4 + 5 = 15/15 | same, `b6-search`, `b6-search-budget`, `b6-search-ui`, `b6-around` |
| 2f | `clientMsgId` idempotency: same id twice → stored answer, **one** `chat.send`, one user row, one run, one `chat.final`; two devices at once → one dispatch; resend of a received id refused; after an API restart and after an engine restart still not dispatched again | 4/4 | `e2e/chain/run.sh f-idempotency` |
| 3 | The `b6-*` chat-ui specs run on **either** backend (the chain with `BASHT_ENGINE_DIR`, the old shim without). They still pass on the shim, which CI keeps using | 22/22 on both | see README "What runs where" |
| 4a | 3 devices long-polling for 2 min (21 polls, all 200, median 20.0 s): PostgreSQL connections of the API role never `active` / `idle in transaction` (0 seen; the API opens one per request and closes it); ordinary API calls during the waits p50 20 ms / p95 37 ms / max 63 ms, 0 failures; **API worker threads: baseline 2 → 5 while 3 polls wait (one thread held per in-flight poll, F2)** | DB: not held. Threads: **held**, bounded | `node e2e/chain/resource.mjs poll` |
| 4b | Busy slot: 50 clients killed mid-poll (raw sockets destroyed) on 10 devices → 10/10 fresh polls accepted; control: a second concurrent poll of one device is refused (429 `busy`) and the slot is free after the first ends; a poll that times out on its own and a poll whose API was SIGKILLed mid-wait (BFF 503) free the slot too | no leak | `node e2e/chain/resource.mjs leak` |
| 4c | Search under load: 490 conversations in the gateway (the database caps visible conversations at 500), 20 searches / minute, each with typed query + Arabic variants: gateway answering at once p50 **53 ms** / p95 82 ms (20 searches); gateway taking 100 ms per call p50 **958 ms** / p95 1271 ms (40 searches, 2 min); 0 errors; per search 2.75 engine calls (2–4 variants) and 8.25 gateway `sessions.search` calls (≤ 200 keys each, 3 batches of the 490+ keys); 55 engine calls a minute against the engine's 120 | within limits | `node e2e/chain/resource.mjs search` |
| 4d | Logs: planted query marker, snippet marker, message marker, a conversation id, a `clientMsgId`, a snippet sentence and the owner code searched in the captured API (info level, incl. access lines: paths carry no ids and no query), web and engine-bridge logs | clean (0 hits) | `node e2e/chain/resource.mjs logs` |
| 5 | Performance (open-50, ×4 CPU throttle; streaming long tasks) on origin/main, B6 off, B6 on | see §3 | `PERF_STACK=plain\|b6shim\|chain node e2e/chat-ui/perf-b6.mjs 9 out.json` |
| — | Suites: web `tsc --noEmit` clean · `eslint` 0 errors · `vitest` 101 files / 1906 tests · API `pytest` (PG16 and PG18) · engine `npm test` | see the final report | — |

Raw numbers: `results/resource.json`, `results/perf.json`.

## 2. Findings

**F1 — bug, FIXED (API).** *A reply that landed with no page polling that run never showed as unread.* `last_activity_at` only moved when the owner SENT, when a page
READ the finished run, or when the engine's state was asked for (15 s cache). The web notes (item 5 of `BASHT-B6-WEB-CONTRACT-CHANGES.md`) assumed it advanced when the reply
lands and asked the API package to confirm; the old test double hid the gap because it took the activity straight from the fake engine. Found by the chain test
`d-readstate: a reply that NOBODY is polling…` (the owner sends and locks the phone). Fix, minimal: with `BASHT_READ_STATE` on, `POST /internal/v1/basht/events` moves
`last_activity_at` of the owner's own visible conversations forward to the event's own time for every `chat.final` / `chat.error` it carries (`GREATEST`, clamped to now, so a replayed
old event changes nothing; any failure writes nothing and never fails the feed; flag off = no write). Tests: four new in `tests/test_basht_read_state.py` (the first fails without
the fix), chain `d-readstate`, `d2-backfill`. Docs: `BASHT-B6-API.md` §2.

**F2 — measured, NOT changed (API, residual risk).** `POST /internal/v1/basht/events` is a synchronous endpoint: each in-flight long poll blocks **one anyio worker thread** of
the shared pool (default 40) for up to 25 s. PostgreSQL connections are not held (the contract's requirement is met), but the brief's "worker threads must not be held" is not. Bounded by the BFF
(one poll per device), so the owner's few devices cost a few threads (measured +3 for 3 devices, no latency effect on other calls); it would take ≈ 40 simultaneously polling devices to starve the
pool. Follow-up if devices multiply: serve `events` from a dedicated bounded limiter (`anyio.to_thread.run_sync(..., limiter=…)`) or an async client.

**F3 — observation.** `sources:["app"]` only reaches the engine as the B4 body (limit 20, no `source`), any mix with `main` / `whatsapp_owner` as the extended body (limit 25): the same query
returns up to 20 or 25 hits depending on the chips. By design (docs), worth knowing when reading result counts.

**F4 — observation.** Walking DOWN with `later` re-reads the previous window's half (each window is centred on the last row of the previous one): ≈ 2× the rows over the wire downward; the UI merges by id so nothing is duplicated or skipped.

**F5 — operational, check before enabling `BASHT_SEARCH_V2`.** The engine only searches `main` while its config proves it owner-only (DM scope per peer, or a WhatsApp allow-list of the owner); otherwise the «الرئيسية» chip is
silently empty (engine deviation 1). The harness uses the per-peer scope; verify the production engine's `session.dmScope`.

**F6 — test infrastructure, not product.** The BFF's production read budget (240 / min) is shared by all tests of a spec file; on the chain (more reads per page: unread, sync) the last test of
`b6-search.spec` hit it (429s on `models`, `state`, `history`, `search`). The search-budget test moved to its own file (`b6-search-budget.spec.mjs`), the repo's existing pattern.
Also: the fake gateway has to send heartbeats — the real link drops a connection that is silent for 2.5 tick intervals (a `gateway.down` / `gateway.up` flap every ~40 s otherwise).

## 3. Performance (task 5)

B5's budget: open-50 median ≤ 80 ms and 0 long tasks while streaming (the measurement is `perf-hot.mjs`: script time of opening a 50-message conversation, Chromium ×4 CPU throttle, 9 samples
per run; and long tasks > 50 ms during an ~8k-character streaming reply). The same script (`perf-b6.mjs`) ran on all builds, on this otherwise idle machine, in interleaved order.

| build | 9-sample runs: median (min – max) | pooled median | long tasks > 50 ms while streaming |
|---|---|---|---|
| (i) origin/main (`c095604`, B5) | 98 (57–190) · 80 (62–108) · 79 (62–113) | **89** (n = 67, incl. 40 samples of the open-only A/B) | 2 of 27 samples (89 ms, 52 ms) |
| (ii) B6 tip, capabilities OFF | 78 (58–108) · 95 (66–109) · 97 (81–145) | **85** (n = 67) | 1 of 27 (55 ms) |
| (iii) B6 tip, capabilities ON, real chain | 72 (55–126) · 98 (71–148) | 88 (n = 18) | **0 of 18** |
| (iii') B6 tip, capabilities ON, shim | 81 (71–117) · 93 (70–148) | 92 (n = 18) | 1 of 18 (53 ms) |

Reading: **the truth on this machine is that the B5 figure (58 ms) is not reproduced by origin/main itself** (median 79–98 per run, pooled 89): the B5 number came from another machine / load. What
the numbers do show is that (ii) is **not slower than (i)** (pooled 85 vs 89; Mann–Whitney P(main < B6) = 0.49) and that turning the capabilities ON (unread dots, the live poll, search code
present) costs nothing measurable (88–92). The run-to-run spread of the SAME build (72–98) is larger than any difference between builds, so a single run cannot be trusted either way; the budget of 80 ms is borderline on a
4-vCPU VM for main as well. Long tasks while streaming: no regression (B6 on the chain 0 / 18).

`next build` first-load JS per route (kB; main → B6 off): `/` 185 → 186 · `/chat` 293 → 297 (route 121 → 129) · `/files` 116 → 117 · `/hq` 130 → 130 · `/integrations` 118 → 119 · `/login` 115 → 115 ·
`/memory` 122 → 123 · `/more` 160 → 162 · `/notifications` 155 → 155 · `/reminders` 152 → 153 · `/settings` 188 → 189 · `/tasks` 164 → 165 · shared by all 103 → 104.
`/chat` first load in bytes: JS 943,824 → 956,468 raw (+12.6 kB, +1.3 %), 291,750 → 296,058 gzip (+4.3 kB); CSS +0.2 kB. The sync runner, the global search and the Arabic folding are lazy chunks and are not
loaded with the capabilities off. Because (ii) is not slower than (i), no profiling / fix was needed.

## 4. Could not be verified, and why

- **A real OpenClaw gateway.** The gateway is a fake modelled on the engine's own test fakes: the anchored `chat.history` window shape (`limit` rows centred on the anchor, `anchor.hasOlder/hasNewer`),
  `sessions.search` matching and its `indexing` flag, `agent.wait`, `sessions.describe` are assumptions the engine notes themselves list as unverified against a live OpenClaw (`BASHT_B6_ENGINE_CONTRACT_CHANGES.md` §10). Check once on a real engine before the API flags.
- **WebKit / Safari.** Not installed here: the browser runs of the chain are Chromium (iPhone 13 emulation). CI keeps its WebKit run on the shim.
- **Two owner accounts through the API.** Owner login is single-account; account isolation is proved at the database as the API's runtime role (and by the API's own pytest), not through two logins.
- **Production scale and latency.** 490 conversations, a gateway delay of 0 / 100 ms; real engine latencies, Railway networking and a real WhatsApp-owner corpus are not modelled.
- **CI.** The chain needs a checkout of the engine repository; no CI job was added (needs a read token for it).

## 5. Screenshots

None added: the chain renders the same screens as the shim-backed ones in this folder (the UI code is the same; the data path differs), so a new image would show nothing new.
