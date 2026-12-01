// B6-4 CHAIN suite: web (next start) -> REAL API (uvicorn + PostgreSQL, B6 flags on) -> the REAL engine bridge (chain-engine.mjs) -> a fake gateway.
// No test double between any two real parts. See docs/verification/b6/README.md.
//
//   BASHT_ENGINE_DIR=<engine checkout> SAFWAN_TEST_DATABASE_URL=<disposable superuser DSN> PYTHON=<python with the API's deps> \
//     pnpm --filter @safwan/web exec playwright test -c e2e/chain/playwright.config.mjs
// A Chromium is only needed by the browser specs (PW_CHROMIUM_PATH points at a preinstalled one, as for chat-ui).
import { devices } from "@playwright/test";

const config = {
  testDir: ".",
  testMatch: /.*\.spec\.mjs$/,
  timeout: 240_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1, // one stack per worker, one stack per spec file
  retries: 0,
  reporter: [["list"], ["json", { outputFile: "../../e2e-output/chain-results.json" }]],
  outputDir: "../../e2e-output/chain",
  projects: [{
    name: "chain",
    use: { ...devices["iPhone 13"], browserName: "chromium", locale: "ar", timezoneId: "Asia/Riyadh", reducedMotion: "reduce",
      ...(process.env.PW_CHROMIUM_PATH ? { launchOptions: { executablePath: process.env.PW_CHROMIUM_PATH, args: ["--no-sandbox"] } } : {}) },
  }],
};
export default config;
