# B6 (web) — verification evidence

Screenshots of the real implementation at iPhone 13 size (390×844, @1×, test data only), dark and light, made by
`apps/web/e2e/chat-ui/b6-shots.mjs` on the chat-ui stack (real API, real BFF, fake engine) with the B6 API test double
(`apps/web/e2e/b6-shim.mjs`):

| file | shows |
|---|---|
| `b6-1-unread-list-*.png` | conversation list with unread dots and bolder titles (`read_state`) |
| `b6-2-search-results-*.png` | global search: source / date chips, results from three sources with badge, role, time and the match marked |
| `b6-3-search-indexing-*.png` | «جاري الفهرسة» with the results found so far |
| `b6-4-readonly-whatsapp-*.png` | a WhatsApp hit opened in the READ-ONLY viewer (no composer, «للقراءة فقط») |

Tests (all run in CI's existing jobs: `pnpm test:web`, and the chat-ui Playwright suite):
- vitest: `arabic-search`, `b6-bff`, `b6-sync`, `b6-global-search`, `b6-ui` (rendered hooks/components in happy-dom).
- Playwright (`e2e/chat-ui/b6-*.spec.mjs`): `b6-sync` / `b6-sync-state` (two devices = two browser contexts), `b6-search` / `b6-search-ui`
  (states, opening hits, read-only viewer, capability off, axe light+dark, focus order, 44 px targets, RTL, aria-live).
  Each spec file gets its own stack because the BFF's production read limit (240/min) is shared by all the tests of a file.
- Chromium: `CHAT_UI_BROWSER=chromium PW_CHROMIUM_PATH=<chrome> SAFWAN_TEST_DATABASE_URL=<disposable DSN> PYTHON=<venv python> pnpm --filter @safwan/web exec playwright test -c e2e/chat-ui/playwright.config.mjs`.

---

# B6-4 — the CHAIN harness (the real pieces together)

Until B6-4 the web e2e talked to a TEST DOUBLE for the routes the API did not have yet (`apps/web/e2e/b6-shim.mjs`) in front of a fake engine
(`fake-engine.mjs`). The chain harness replaces both: **no test double sits between any two real parts.**

```
browser / HTTP client ──▶ web (next start: the BFF) ──HMAC──▶ REAL API (uvicorn + PostgreSQL, BASHT_THREADS/READ_STATE/SEARCH_V2/SYNC = on)
        ──HTTPS + app token──▶ the engine's REAL bridge (openclaw-railway-template src/app-bridge.js: thread routes, search.scope.v2,
        history.around.v1, /events, /status, the real gateway link + write link with their ring and epoch) ──WebSocket──▶ a FAKE OpenClaw gateway
```

| file | what |
|---|---|
| `apps/web/e2e/chain-engine.mjs` | mounts the engine's actual `createAppBridge` (imported from `BASHT_ENGINE_DIR/src`) over HTTPS; the **gateway** is a fake behind the `WebSocketImpl` seam of the engine's own tests (`createGatewayLink` / `createGatewayWriteLink`) plus `gatewayCall` and `fetchImpl` (`/tools/invoke`). Models sessions (app threads, `agent:main:app:owner`, `agent:main:main`, the owner's WhatsApp DM, a WhatsApp GROUP, another contact's DM, ANOTHER AGENT's sessions, a cron session), `chat.history` with anchored windows (`messageId`, `anchor.hasOlder/hasNewer`), `chat.send` acks (idempotent by `idempotencyKey`) with `chat` delta/final events, `sessions.search`, tick heartbeats, `restart()` (new epoch). Knobs on `eng.gw`: `leak`, `indexing`, `truncate`, `failSearch`, `searchDelayMs`, `searchRows`, `dropFeatures`, `holdMs`, `replyMs`, `failAround`. Same facade as the old fake engine (`seed`, `seedKey`, `emit`, `restartFeed`, `state.calls`). |
| `apps/web/e2e/threads-stack.mjs` | `startThreadsStack({ chain: true, engineDir, flags, apiEnv, apiLogLevel })`; `restartApi({ env })` flips an API flag and restarts. |
| `apps/web/e2e/chain/*.spec.mjs` | the contract checks (below), Playwright, `playwright.config.mjs` there. |
| `apps/web/e2e/chain/resource.mjs` | resource / security measurements (long polls, busy slot, search load, log scan). |
| `apps/web/e2e/chat-ui/perf-b6.mjs` | the B5 perf measurement (`perf-hot.mjs`) with a choice of stack (`PERF_STACK=plain|b6shim|chain`). |
| `apps/web/e2e/chat-ui/fixtures.mjs` `b6Control` | the controls the `b6-*.spec.mjs` specs turn (`owner.b6.*`): the same calls on the shim or on the chain. |

Run (needs a checkout of the **engine** repo with `npm ci` done; a disposable PostgreSQL superuser DSN; a Python with the API's dependencies):

```
export BASHT_ENGINE_DIR=<engine checkout> PYTHON=<python with the API deps> SAFWAN_TEST_DATABASE_URL=<disposable DSN>
export PW_CHROMIUM_PATH=<chrome>          # only where Playwright's own browser is not installed
pnpm --filter @safwan/web build
pnpm --filter @safwan/web exec playwright test -c e2e/chain/playwright.config.mjs            # contract checks (a–f)
CHAT_UI_BROWSER=chromium pnpm --filter @safwan/web exec playwright test -c e2e/chat-ui/playwright.config.mjs b6-   # the b6-* UI specs, now on the CHAIN
node apps/web/e2e/chain/resource.mjs all --out resource.json                                  # ~7 minutes
PERF_STACK=plain|b6shim|chain node apps/web/e2e/chat-ui/perf-b6.mjs 9 out.json              # the B5 hot budgets, 9 samples
```

**What runs where.** The `b6-*.spec.mjs` chat-ui specs run on **either** backend: with `BASHT_ENGINE_DIR` set on the chain, without it on the old API
test double (`b6-shim.mjs`). The repository's CI (`.github/workflows/ci.yml`, job `chat-ui-e2e`) has no checkout of the engine repository, so it keeps running them on the
**shim** (WebKit, as before) — the shim therefore stays, and only for that reason. The chain suite (`e2e/chain/`) and the chain run of the `b6-*` specs need the engine
checkout: they run locally / in a job that checks out `openclaw-railway-template` (needs a read token for it; not wired into CI by this change).
