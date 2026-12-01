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
