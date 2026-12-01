#!/usr/bin/env bash
# B6-4 chain runner: checks what the chain needs, then runs the Playwright chain suite (or whatever you pass after the config).
#   BASHT_ENGINE_DIR=<engine checkout, npm ci done> SAFWAN_TEST_DATABASE_URL=<disposable superuser DSN> PYTHON=<python with the API deps> e2e/chain/run.sh [playwright args]
set -euo pipefail
here="$(cd "$(dirname "$0")/../.." && pwd)"   # apps/web
: "${BASHT_ENGINE_DIR:?set BASHT_ENGINE_DIR to a checkout of the engine repo (openclaw-railway-template) with node_modules installed}"
: "${SAFWAN_TEST_DATABASE_URL:?set SAFWAN_TEST_DATABASE_URL to a DISPOSABLE PostgreSQL superuser DSN}"
[ -f "$BASHT_ENGINE_DIR/src/app-bridge.js" ] || { echo "BASHT_ENGINE_DIR has no src/app-bridge.js" >&2; exit 2; }
[ -d "$BASHT_ENGINE_DIR/node_modules/express" ] || { echo "run npm ci in $BASHT_ENGINE_DIR first" >&2; exit 2; }
[ -f "$here/.next/BUILD_ID" ] || { echo "run: pnpm --filter @safwan/web build" >&2; exit 2; }
cd "$here"
exec ./node_modules/.bin/playwright test -c e2e/chain/playwright.config.mjs "$@"
