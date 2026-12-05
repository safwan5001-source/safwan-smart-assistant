# B8-3 — Native realtime voice call: API + BFF + Web (implementation record)

Status: **built, default OFF, not deployed, not enabled.** نُفِّذ خلف علم `BASHT_VOICE_CALL` (الافتراضي مُطفأ). لا نشر ولا تفعيل.
Branch `claude/b8-3-voice-call`. Plan: `docs/hq/BASHT-B8-PLAN.md` (B8-3). Evidence base: `docs/verification/b8/B8-1-REPORT.md` §8-9.
Engine side (separate repo, branch `claude/b8-3-voice-call`): `src/app-bridge-voice-call.js`, `src/gateway-voice-link.js`.

## 1. What was built

```
browser ──owner session──▶ BFF /api/basht/voice-call/{start,tool,end}
                              │  (owner gate, same-origin, rate limit, validation)
                              ▼  HMAC service call
                           API /internal/v1/basht/voice-call/{start,tool,end}   (flag BASHT_VOICE_CALL)
                              ▼  BASHT_APP_TOKEN + "basht-bridge-v1" signature
                           engine /app/v1/voice/call/{start,tool,end}
browser ◀──WebRTC audio + data channel "oai-events"──▶ OpenAI Realtime   (no audio passes through our servers)
```

| Area | Files |
|---|---|
| API | `services/api/app/basht_voice_call.py` (new), `config.py` (flag), `basht_chat.py` (`voice_call` capability), `main.py` (router) |
| BFF | `apps/web/server/basht-voice-call.ts` (new), `server/basht-chat.ts` (route + limiter), `lib/engine-status.ts` (`b8Caps().voiceCall`) |
| UI | `apps/web/lib/voice-call.ts` (controller), `features/call/call-screen.tsx`, `app/chat/call/page.tsx`, `globals.css`, entry point in `features/calls/calls-screen.tsx` + `features/chat/chat-screen.tsx` |
| CSP | `apps/web/next.config.ts`: the call page only (`/chat/call`) gets `connect-src … https://api.openai.com` |
| Tests | `services/api/tests/test_basht_voice_call.py`, `test_internal_auth_boundary.py`; `apps/web/tests/b8-3-{bff,call,ui}.test.ts` |

Behaviour:

- **API** (owner-authenticated, signed): `start` asks the engine for one ephemeral Realtime session and returns it once; `tool` forwards
  `openclaw_agent_consult` only (any other name is refused before the engine); `end` frees the call and is idempotent. Rate limits
  (start 5/min and 30/h, tool 30/min, end 20/min; best-effort only, see §3), payload caps (args 16 KiB, result 12 000 chars, engine answer 64 KiB), honest error mapping
  to fixed codes + an allowlisted `reason` (engine text never reaches the app). `start` first checks that the engine advertises `voice.call.v1`.
- **UI** (`/chat/call`, RTL Arabic): states connecting, listening, thinking, speaking, ended, error. End button, timer (with a near-limit
  warning and an automatic end at the maximum duration), mute, transcript strip. The microphone is requested inside the tap, before the engine
  is asked for a session. Voice Cedar (the panel says plainly that this voice is OpenAI's, not BASHT's approved voice). The data-channel
  handler answers `openclaw_agent_consult`: tool call → BFF → `function_call_output` + `response.create`; a failed tool sends a fixed
  Arabic failure output; an unknown tool name is answered with a refusal and never forwarded. Honest fallback link to the existing B8-2
  turn-by-turn voice loop (`/chat?voice=1`) for every failure that is not a refused microphone.
- **Entry point**: the "مكالمة فورية (تجريبية)" button exists only when the voice panel is open **and** `/engine-status` says
  `capabilities.voice_call === true` (an explicit `true`; anything else is false).

## 2. Flags and capability

| Flag | Where | Default | Effect |
|---|---|---|---|
| `BASHT_VOICE_CALL=on` (exact value) | API (and, separately, the engine) | off | on: routes exist, `voice_call` capability can be true |

Capability `voice_call` = API flag on **and** the engine's `/status` features contains `voice.call.v1` (the engine adds it only while a
call could start now: its flag on, gateway voice link configured, signing active, no standing scope problem, budget left). Both are required.
Nothing is guessed. No new environment variables were set anywhere; none are needed to merge (activation needs the engine variables in §9).

## 3. Security properties (and where they are enforced)

- **Secret**: the ephemeral `clientSecret` is in the `start` response only. API and BFF never log, store, cache (`no-store`) or audit it —
  not even its length; audits carry status, durations, byte/char counts, and a fixed reason. The page keeps it in a local variable and
  clears it right after the SDP exchange. Tested: secret absent from audit log, logs and errors.
- **Where the secret may go**: validated three times (API, BFF, page) to be `https://api.openai.com`, no credentials/port/fragment; a
  foreign `offerUrl` refuses the whole call before the secret leaves the server. Only the `openai-beta` offer header is allowed.
- **No browser choice**: the browser sends nothing to `start` (model, voice, language, limits are fixed by the engine, which refuses any
  field). The `tool` call carries only ids, the fixed tool name and the question.
- **Read-only agent access** (B8-1 §9): only `openclaw_agent_consult`; the engine uses its own gateway connection with `read` + `talk`
  scopes only and fails closed on a wider grant (an owner/write scope would open owner tools). Approvals stay in text cards, never voice.
- **CSP**: the call page alone is loosened to `connect-src … https://api.openai.com`; every other route's policy is unchanged (tested: no other
  route contains `openai`).
- **Bounded**: one call at a time, a hard maximum duration, a daily budget and the start rate limit: **the engine is the real limiter**.
  The API and BFF rate limits (in-memory, per process) are only a courtesy against accidental loops: with more than one replica each has its
  own counters, and a restart clears them, so they are **not** a protection and must not be relied on. The BFF gives `end` its own bucket so tool traffic can never block a hang-up.
- **No orphan calls**: if the engine opens a call whose answer the API refuses (bad shape, foreign offer URL), the API hangs that call up
  (`/voice/call/end`, best effort) before answering the error. `start` waits 45 s in the API and 50 s in the BFF (the engine may spend 10 s
  linking + 30 s creating); a consult `tool` waits up to 100 s (API) / 105 s (BFF). Both services run on Railway (long-lived processes, no
  per-function duration cap); see §9.1 for the proxy limit.
- **Hang-up time**: the page fixes it when the engine answers (`min(endsAt, now + maxDurationSec)`, `endsAt` forwarded only when inside the call
  window, else ignored), not when the data channel opens; a tool answer `session_ended` closes the peer connection and microphone locally.

## 4. Rollback

Flag off = rollback. Unset `BASHT_VOICE_CALL` on the API (and the engine): every `/voice-call` route is 404 immediately after the
signature, `/engine-status` is byte-identical to before (no `voice_call` key), the entry button disappears, an existing call is simply
ended by the engine's own deadline. No migration, no stored state in the API (in-memory counters only). The web build can stay deployed:
with the capability false there is no way to reach the call page except typing the URL, and its page shows the honest "unavailable" state.

## 5. Zero behaviour change with the flag OFF (proof in tests)

- API: all three routes answer 404 without any engine call; `/engine-status` is byte-identical even when the engine advertises `voice.call.v1`.
- Web: the capability is read only from an explicit `true`; `VoicePanel` without `onCall` renders no call button; nothing else links to
  `/chat/call`; no other route's CSP mentions `openai`; existing BFF routes untouched.
- Full suites (below) show no change in any pre-existing test.

## 6. Test evidence

| Suite | Result |
|---|---|
| API `uv run --frozen pytest -q` | see the PR (skips = PostgreSQL-only tests); `test_basht_voice_call.py` has 109 tests |
| Web `vitest run` | all pass; B8-3 files: `b8-3-bff`, `b8-3-call`, `b8-3-ui` (counts in the PR) |
| Web `tsc --noEmit` | clean |
| Web `eslint` | 0 errors (3 pre-existing warnings in other files) |
| Web `pnpm build` | OK |

Engine side is mocked everywhere (`bc.urlopen` seam on the API; injected `callBackend`/`fetch`/WebRTC fakes on the web). No test touches
the network, a real microphone, or a real secret. An end-to-end smoke was not added (it needs a live engine and a real OpenAI session: see §8).

## 7. Engine contract (isolated in `basht_voice_call.py`, "engine contract" block, and nowhere else)

Paths `/app/v1/voice/call/{start,tool,end}` (+ `GET /status`, not used by the app: the capability comes from `/status` features).
`start` takes `{}` and answers `{ok, sessionId, clientSecret, expiresAt(ms), offerUrl, offerHeaders?, model, voice, maxDurationSec, …}`;
`tool` takes `{sessionId, toolCallId, name, args:{question,context?,responseStyle?}}` and answers `{ok, text, truncated, …}`; `end` takes
`{sessionId}`. Errors are `{ok:false, error, reason?}` (`busy`, `rate_limited`, `daily_budget_exhausted`, `voice_unavailable`,
`voice_call_unavailable`, `session_ended`, `unknown_session`, `tool_*`, `bad_args`, `args_too_large`, `engine_error`). The engine's reason
words are translated to this app's fixed reason list (`ENGINE_REASONS`); anything else is dropped.

Deviations from my first assumptions (corrected in commit `fix(api,web): align B8-3 door…`): path `/voice/call/*` not `/voice-call/*`;
field `toolCallId` (the page's `callId` is mapped) and result field `text`; the start request must be empty; the offer URL/headers come
from the engine (re-validated). The engine's `daily_budget_exhausted` is a 429 and maps to the app's `limit_reached`.

## 8. What remains before activation (not done here)

1. **Independent security review** of API, BFF, page and the engine bridge (the scope-grant proof: a real gateway answer for `read`+`talk` only,
   consultRouting `force-agent-consult`, and an owner/write scope refused).
2. **iPhone test list** (Safari/PWA): microphone permission inside the tap; echo and speaker routing; autoplay-resume tap; background/lock
   ends the call cleanly; Bluetooth headset; RTL layout; timer; mute; fallback link; 60 s secret expiry on a slow network.
3. **Canary**: owner-only, short maximum duration and a small daily budget on the engine, watch cost and the audit lines
   (durations only), VAD tuning (barge-in / false triggers), the cost cap decision.
4. **Owner acceptance**, including the voice difference (Cedar is not BASHT's approved voice: decision D-B8-2) and an end-to-end approvals
   test (a consult that needs an approval must answer by pointing to the text card, never approve by voice).
5. Setting `BASHT_VOICE_CALL=on` on the engine **and** the API, only after items 1-4; the web needs no variable.

## 9. Before activation: the independent review's prerequisites (NOT done; listed so nobody assumes they are)

1. **Real-browser CSP check** (Playwright, a real document load): `/chat` → tap the call entry → `/chat/call` loads with the call-page CSP and the SDP
   request to `api.openai.com` is allowed; after leaving the page `/chat` has its original CSP again. Unit tests only prove the header rules and
   that the entry/exits are full navigations.
2. **Canary on the exact production configuration**: `commands.ownerAllowFrom` must **not** contain `gateway-client`; the voice link uses the
   **dedicated `read` + `talk`-only `BASHT_VOICE_GATEWAY_TOKEN`, which is a HARD prerequisite**: the engine has no fallback to the shared gateway
   token and reports `no_voice_token` (shown as the fixed reason `token_missing`) while it is missing; it also fails closed on a wider grant: prove it on the real gateway.
3. **Taint / exfiltration** (owner decisions): sticky taint is approved ON; `web_fetch` / `web_search` / `x_search` stay blocked or approval-gated in
   calls unless the approval guard is proven on the live canary; `consultRouting: force-agent-consult` is approved (HQ applies it in the gateway
   config). Still to be proven on the canary, not assumed.
4. **OpenAI project spend cap** set on the project that owns the realtime key (the engine's daily budget limits seconds, not money).
5. **B8-1 approvals end-to-end test**: a consult that needs an approval answers by pointing to the text card; nothing is approved by voice.
6. **iPhone test list** (see §8).

(The earlier hosting-platform item was dropped: hosting is Railway only.)

### 9.1 Deploy-time checks and known limitations (reviewer notes)

- **Hosting: Railway only** (owner decision). The web (`@safwan/web`) and the API (`safwan-api`) run as Railway services deploying from `main`; there
  is no per-function duration limit and no `maxDuration` export (an earlier draft had one; it was removed as inert here). Railway's HTTP
  proxy has its own request limit; the longest calls here (start 45-50 s, tool 100-105 s) are conservatively far below it. HQ verifies it on the Railway canary.
- The engine's tool timeout (`BASHT_VOICE_CALL_TOOL_TIMEOUT_SEC`) can be configured **up to 300 s**, while the API and BFF cut a tool call at
  100 s / 105 s (the page then tells the provider the truth: it could not reach BASHT). The default of 60 s is fine; do not raise it without raising these.
- **Chrome off on `/chat/call`**: the app shell (tabs, brand, settings: all soft links) is not rendered on the call page, and the page's own exits are
  full document loads, so its call-page CSP never outlives the call document. Not covered by an automated browser test here (it needs a signed-in session
  and a live engine status): part of item 1 above.
- **Known limitation, orphan on early unload**: a page that is closed or reloaded while `start` is still pending never learns the session id, so the
  engine slot is held until `maxDurationSec` (the daily budget is charged for it). The engine contract has **no "end the active call without an id"**
  route and none was invented. Mitigations: the single concurrent slot, the maximum duration, the daily budget; a follow-up on the engine side
  (an id-less end, or an end by owner) would close it.
- Engine activation-guard reasons (`resume_guard_missing`, `taint_unavailable`, `owner_allow_from`, `config_unreadable`, `taint_failed`) are shown as
  the fixed reasons `guards_missing` / `guard_failed`, and the engine's `no_voice_token` as `token_missing`; the engine's text is never relayed.
