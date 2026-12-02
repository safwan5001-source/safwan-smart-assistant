// The B4 end-to-end stack with REAL processes: a disposable PostgreSQL database (migrations as its owner, the API on a
// restricted runtime role), uvicorn API with BASHT_THREADS=on and owner login, `next start` (the BFF), and the fake engine
// (fake-engine.mjs) over HTTPS. Only the engine is a stand-in. Throw-away secrets, test data only; never a real service.
//
//   const s = await startThreadsStack({ dsn });   s.web · s.api · s.engine · s.login() · s.stop()
// Needs: a superuser DSN of a DISPOSABLE PostgreSQL (SAFWAN_TEST_DATABASE_URL), services/api/.venv (or PYTHON), a built web
// app (pnpm build:web), openssl.
import { spawn, execFileSync } from "node:child_process";
import { createServer as createNetServer } from "node:net";
import { randomBytes } from "node:crypto";
import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { startFakeEngine } from "./fake-engine.mjs";
import { startChainEngine } from "./chain-engine.mjs";

const here = dirname(fileURLToPath(import.meta.url));
export const root = join(here, "..", "..", "..");
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const freePort = () => new Promise((res) => { const s = createNetServer(); s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => res(p)); }); });
const secret = () => randomBytes(36).toString("base64url");

async function waitHttp(url, label, ms = 60_000) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) { try { const r = await fetch(url); if (r.status < 500) return; } catch { /* not yet */ } await tick(250); }
  throw new Error(`${label} did not start`);
}

/** `rich` (B5): the fake engine's rich mode (fake-engine.mjs). `b6` (B6): the readable conversations in the fake engine + the B6 API test double
 *  (b6-shim.mjs: capabilities, unread, search v2) between the BFF and the real API. `webEnv`: extra environment for `next start` (non-secret).
 *  `chain` (B6-4, wins over `b6`): NO test double at all. The engine is the REAL bridge (chain-engine.mjs, from `engineDir` / BASHT_ENGINE_DIR) in front of a fake
 *  gateway, the API carries the B6 flags (`flags`: BASHT_READ_STATE / BASHT_SEARCH_V2 / BASHT_SYNC, on unless a test says otherwise) and the BFF talks to the API directly.
 *  `apiEnv`: extra (non-secret) environment of the API process, also kept over restartApi. */
/** `b7` (B7): the fake engine's document store (files.v1, search.scope.v2) and the REAL API with BASHT_FILES (+ the B6 flags) — no
 *  test double between the BFF and the API. The API comes from `apiDir` / B7_API_DIR (another checkout's services/api, e.g. the API
 *  package's worktree before the merge), else this repository's; `apiHasFiles()` says whether that API has the B7 routes. */
export const apiDirOf = (dir) => dir ?? (process.env.B7_API_DIR ? join(process.env.B7_API_DIR, "services", "api") : join(root, "services", "api"));
export const apiHasFiles = (dir) => existsSync(join(apiDirOf(dir), "app", "basht_files.py"));
export async function startThreadsStack({ dsn, threads = true, apiThreads = true, rich = false, b6 = false, b7 = false, apiDir: apiDirArg, chain = false, engineDir, flags = {}, apiEnv: extraApiEnv = {}, apiLogLevel = "warning", webEnv: extraWebEnv = {} }) {
  if (!existsSync(join(here, "..", ".next", "BUILD_ID"))) throw new Error("run `pnpm build:web` first");
  const py = process.env.PYTHON ?? join(root, "services", "api", ".venv", "bin", "python");
  const children = [], cleanups = [];
  const start = (label, cmd, args, opts) => {
    const c = spawn(cmd, args, { ...opts, stdio: ["ignore", "pipe", "pipe"] });
    let log = ""; c.stdout.on("data", (d) => (log += d)); c.stderr.on("data", (d) => (log += d));
    c.logOf = () => log; c.label = label; children.push(c);
    return c;
  };
  const apiDir = apiDirOf(apiDirArg);
  const pyRun = (code) => execFileSync(py, ["-I", "-c", code], { encoding: "utf8", cwd: apiDir }).trim();
  const tmp = mkdtempSync(join(tmpdir(), "b4-threads-e2e-")); cleanups.push(() => rmSync(tmp, { recursive: true, force: true }));

  // ── a disposable database: migrations as its owner, a LOGIN role that is only a member of safwan_app (as production) ──
  const rand = randomBytes(4).toString("hex");
  const db = `safwan_b4e2e_${rand}`, role = `safwan_b4e2e_login_${rand}`;
  const ownerDsn = pyRun(`import psycopg\nfrom psycopg.conninfo import make_conninfo\npsycopg.connect(${JSON.stringify(dsn)}, autocommit=True).execute('CREATE DATABASE "${db}"')\nprint(make_conninfo(${JSON.stringify(dsn)}, dbname="${db}"))`);
  cleanups.push(() => { try { pyRun(`import psycopg\nc=psycopg.connect(${JSON.stringify(dsn)}, autocommit=True)\nc.execute('DROP DATABASE IF EXISTS "${db}" WITH (FORCE)')\nc.execute('DROP ROLE IF EXISTS ${role}')`); } catch { /* best effort */ } });
  execFileSync(py, ["-m", "app.db.migrate"], { cwd: apiDir, env: { PATH: process.env.PATH, HOME: process.env.HOME, MIGRATION_DATABASE_URL: ownerDsn }, stdio: "ignore" });
  const runtimeDsn = pyRun(`import psycopg\nfrom psycopg.conninfo import make_conninfo\nc=psycopg.connect(${JSON.stringify(ownerDsn)}, autocommit=True)\nc.execute("CREATE ROLE ${role} LOGIN PASSWORD 'e2e' IN ROLE safwan_app NOSUPERUSER NOBYPASSRLS")\nprint(make_conninfo(${JSON.stringify(ownerDsn)}, user="${role}", password="e2e"))`);
  const sql = (q) => pyRun(`import psycopg, json\nr=psycopg.connect(${JSON.stringify(ownerDsn)}).execute(${JSON.stringify(q)}).fetchall()\nprint(json.dumps([list(map(str, x)) for x in r]))`);

  // ── the fake engine ──
  const TOKEN = secret(), SERVICE_SECRET = secret(), OWNER_CODE = secret() + "-Owner-Code-0123456789";
  const engine = chain ? await startChainEngine({ certDir: tmp, token: TOKEN, threads, engineDir, env: b7 ? { BASHT_FILES: "on" } : {} }) : await startFakeEngine({ certDir: tmp, token: TOKEN, threads, rich, extraSessions: b6, files: b7 });
  cleanups.push(() => engine.stop());

  // ── API: development mode (memory nonce store), runtime role, owner login, flag on; no proxy variables at all ──
  const apiPort = await freePort();
  const apiEnv = { PATH: process.env.PATH, HOME: process.env.HOME, APP_ENV: "development", SERVICE_NONCE_STORE: "memory", SERVICE_AUTH_SECRET: SERVICE_SECRET,
    APP_DATABASE_URL: runtimeDsn, OWNER_ACCESS_CODE: OWNER_CODE, BASHT_CORE_URL: engine.url, BASHT_APP_TOKEN: TOKEN, SSL_CERT_FILE: engine.caFile,
    ...(apiThreads ? { BASHT_THREADS: "on" } : {}),
    ...(chain && apiThreads ? { BASHT_READ_STATE: "on", BASHT_SEARCH_V2: "on", BASHT_SYNC: "on" } : {}),
    ...(b7 && apiThreads ? { BASHT_FILES: "on", BASHT_READ_STATE: "on", BASHT_SEARCH_V2: "on", BASHT_SYNC: "on" } : {}), ...extraApiEnv };
  for (const [k, v] of Object.entries(flags)) { if (v === false || v === "off") delete apiEnv[k]; else apiEnv[k] = v === true ? "on" : v; }
  const startApi = (env) => start("api", py, ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(apiPort), "--log-level", apiLogLevel], { cwd: apiDir, env });
  let apiProc = startApi(apiEnv);
  const api = `http://127.0.0.1:${apiPort}`;
  await waitHttp(`${api}/health`, "API");
  /** Restarts the API with the flag on or off (a rollback of BASHT_THREADS), same database and secrets. `env`: variables to set (a value of null removes it):
   *  `restartApi({ env: { BASHT_SEARCH_V2: null } })` is the search flag rolled back. The change stays for the next restarts. */
  const restartApi = async ({ threads: on = apiEnv.BASHT_THREADS === "on", env: change = {} } = {}) => {
    if (apiProc.exitCode === null && apiProc.signalCode === null) { apiProc.kill("SIGTERM"); await new Promise((r) => apiProc.once("exit", r)); } // (already gone: a test killed it)
    for (const [k, v] of Object.entries(change)) { if (v === null) delete apiEnv[k]; else apiEnv[k] = v; }
    if (on) apiEnv.BASHT_THREADS = "on"; else delete apiEnv.BASHT_THREADS;
    const env = { ...apiEnv };
    apiProc = startApi(env);
    await waitHttp(`${api}/health`, "API (restarted)");
  };

  // ── B6: the test double of the API's new routes sits in front of the real API ──
  let shim = null;
  if (b6 && !chain && !b7) {
    const { startB6Shim } = await import("./b6-shim.mjs");
    shim = await startB6Shim({ api, engine });
    cleanups.push(() => shim.stop());
  }

  // ── web (BFF): next start, unified owner login on ──
  const webPort = await freePort();
  const webEnv = { PATH: process.env.PATH, HOME: process.env.HOME, BACKEND_URL: shim ? shim.url : api, SERVICE_AUTH_SECRET: SERVICE_SECRET, OWNER_AUTH: "on", HEALTH_CACHE_MS: "0", ...extraWebEnv };
  start("web", join(root, "apps", "web", "node_modules", ".bin", "next"), ["start", "-p", String(webPort), "-H", "127.0.0.1"], { cwd: join(root, "apps", "web"), env: webEnv });
  const web = `http://127.0.0.1:${webPort}`;
  await waitHttp(`${web}/api/health`, "web");

  /** Signs in through the BFF (the owner code) and returns the session cookie for direct requests. */
  const login = async () => {
    const r = await fetch(`${web}/api/auth/login/code`, { method: "POST", headers: { "content-type": "application/json", origin: web, "sec-fetch-site": "same-origin" }, body: JSON.stringify({ code: OWNER_CODE, remember: true }) });
    const c = (r.headers.getSetCookie?.() ?? []).find((x) => x.startsWith("safwan_session="));
    if (r.status !== 200 || !c) throw new Error(`login failed: ${r.status}`);
    return c.split(";")[0];
  };
  const stop = async () => {
    for (const c of children) c.kill("SIGTERM");
    await tick(300);
    for (const f of cleanups.reverse()) { try { await f(); } catch { /* best effort */ } }
  };
  /** every captured process log, whole (the chain's no-leak check greps these for planted markers) */
  const fullLogs = () => Object.fromEntries(children.map((c) => [c.label, c.logOf()]));
  return { web, api, engine, shim, webPid: () => children.find((c) => c.label === "web")?.pid, chain, ownerDsn, runtimeDsn, apiPid: () => apiProc.pid, fullLogs, login, sql, restartApi, ownerCode: OWNER_CODE, logs: () => Object.fromEntries(children.map((c) => [c.label, c.logOf().slice(-4000)])), stop };
}
