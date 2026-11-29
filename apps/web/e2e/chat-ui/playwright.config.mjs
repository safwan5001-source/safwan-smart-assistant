// B5 chat-ui tests (D-B5-6): @playwright/test on the real B4 stack (fixtures.mjs), iPhone emulation at the three widths the owner
// named — SE 375×667, 13/14 390×844, 15 Pro Max 430×932 — as the installed app (the full screen is the viewport), Arabic RTL.
//
//   SAFWAN_TEST_DATABASE_URL=<disposable DSN> pnpm --filter @safwan/web exec playwright test -c e2e/chat-ui/playwright.config.mjs
//   CHAT_UI_BROWSER=chromium   runs the same tests in Chromium with the same iPhone emulation (WebKit is the default: Safari's engine)
//   --update-snapshots         rewrites the screenshot baselines (mock data only; review the images in the pull request)
//   CHAT_UI_SKIP_VISUAL=1      leaves visual.spec out (CI runs it as its own, non-blocking step until its baselines come from CI)
import { devices } from "@playwright/test";

const browserName = process.env.CHAT_UI_BROWSER === "chromium" ? "chromium" : "webkit";
const phone = (name, d, height) => ({
  name,
  use: { ...devices[d], browserName, viewport: { width: devices[d].viewport.width, height }, screen: { width: devices[d].viewport.width, height },
    deviceScaleFactor: 2, locale: "ar", timezoneId: "Asia/Riyadh", reducedMotion: "reduce",
    // a preinstalled Chromium (PW_CHROMIUM_PATH) where Playwright's own download is not available
    ...(browserName === "chromium" && process.env.PW_CHROMIUM_PATH ? { launchOptions: { executablePath: process.env.PW_CHROMIUM_PATH, args: ["--no-sandbox"] } } : {}) },
});

const config = {
  testDir: ".",
  testMatch: /.*\.spec\.mjs$/,
  ...(process.env.CHAT_UI_SKIP_VISUAL ? { testIgnore: /visual\.spec\.mjs$/ } : {}),
  timeout: 120_000,
  expect: { timeout: 15_000, toHaveScreenshot: { maxDiffPixelRatio: 0.002, animations: "disabled", caret: "hide", scale: "css" } },
  fullyParallel: false,
  workers: 1, // one stack per worker; the engine runs one turn at a time across conversations (B4's single-run cap)
  retries: process.env.CI ? 1 : 0,
  reporter: [["list"], ["html", { open: "never", outputFolder: "../../e2e-output/chat-ui-report" }]],
  outputDir: "../../e2e-output/chat-ui",
  snapshotPathTemplate: `{testDir}/__screenshots__/${browserName}/{projectName}/{arg}{ext}`,
  projects: [
    phone("iphone-13", "iPhone 13", 844),
    phone("iphone-se", "iPhone SE (3rd gen)", 667),
    phone("iphone-15-pro-max", "iPhone 15 Pro Max", 932),
  ],
};
export default config;
