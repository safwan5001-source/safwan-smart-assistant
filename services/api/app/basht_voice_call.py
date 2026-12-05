"""BASHT B8-3: the native realtime voice call (a WebRTC call from the owner's browser straight to the realtime provider), behind the flag
BASHT_VOICE_CALL. This module is only the SIGNED door to the engine's call bridge; no audio ever passes through it.

    BFF (owner session) --HMAC--> /internal/v1/basht/voice-call/{start,tool,end} (this module) --BASHT_APP_TOKEN + bridge signature-->
        engine /app/v1/voice/call/{start,tool,end}

Rules (docs/hq/BASHT-B8-PLAN.md B8-3, docs/verification/b8/B8-1-REPORT.md §8-9):
- OFF unless BASHT_VOICE_CALL is exactly "on". Off, every route here is 404 right after the service signature: no engine call, no state,
  and every pre-existing route (and /engine-status) behaves exactly as before.
- Owner only: the same `owner_service_call` as every BASHT route (a signed call whose account, when given, is the approved owner).
- The engine must advertise `voice.call.v1` in its /status (cached 30 s, app/basht_chat.py); that, with this flag, is the `voice_call`
  capability of /engine-status (nothing is guessed: the app offers the call only when it is true).
- The ephemeral client secret passes through in the START response and nowhere else: it is not stored, not logged, not audited (not even its
  length) and not echoed by any error. Audits carry actions, statuses, character counts and durations only: never a transcript, a question,
  a tool result, a session id, a call id or a secret.
- Engine free text never reaches the app: every refusal is a fixed `code` plus an allowlisted `reason` (VOICE_CALL_REASONS).
- Bounded: payload caps on what is sent to the engine and on what is accepted back; rate limits per minute and per hour.

The engine contract (docs/B8-3-VOICE-CALL.md in the engine repo, src/app-bridge-voice-call.js) is isolated in the "engine contract" block
below (paths, field names, error codes, reasons). If it changes, change it there and in tests/test_basht_voice_call.py only.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import basht_chat as bc
from .audit import audit_log
from .auth.owner import owner_service_call
from .basht_signing import engine_request
from .config import Settings, get_settings
from .service_auth import ServiceCall

# ── the engine contract (one place) ────────────────────────────────────────────────────────────────────────────────────────────
FEATURE = "voice.call.v1"                 # advertised in the engine's /status `features` only while its BASHT_VOICE_CALL is on
PATH_START, PATH_TOOL, PATH_END = "/voice/call/start", "/voice/call/tool", "/voice/call/end"
TOOL_NAME = "openclaw_agent_consult"      # the ONLY provider tool the call may forward (B8-1 §9: consult, read-only, forced agent routing)
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,63}$")
VOICE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# Why a call could not start or continue, from a fixed list (anything else is dropped; engine text is never passed on). Additive to `code`.
VOICE_CALL_REASONS = ("disabled", "unconfigured", "provider_error", "timeout", "link_down", "busy", "per_minute", "daily_limit", "budget",
                      "session_unknown", "session_expired", "tool_failed", "engine_error", "bad_request", "guards_missing", "guard_failed", "token_missing")

# ── limits ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
START_PER_MINUTE = 5
START_PER_HOUR = 30
TOOL_PER_MINUTE = 30
END_PER_MINUTE = 20
START_TIMEOUT = 45.0          # the engine may spend up to 10 s connecting its gateway link + 30 s on the provider's create: this must outlast both,
                              # or a call the engine opened is left running with nobody holding its id (the BFF waits longer still)
TOOL_TIMEOUT = 100.0          # a consult can take 10-15 s and more (B8-1 §9); the engine bounds it itself
END_TIMEOUT = 10.0
MAX_ARGS_BYTES = 16 * 1024    # the provider's consult arguments are a short question; anything bigger is not one
MAX_RESULT_CHARS = 12_000     # what is handed back to the provider as the tool output (it is spoken, not read)
MAX_RESPONSE_BYTES = 64 * 1024
MAX_SECRET_CHARS = 4096
MAX_DURATION_SEC = 3600       # an upper bound on what the app accepts as `maxDurationSec` (the engine's own cap is what applies)
# the same shapes the engine accepts (VOICE_SESSION_ID_RE / TOOL_CALL_ID_RE in src/app-bridge-voice-call.js, src/gateway-voice-link.js)
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")          # a call (session) id
CALL_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")   # a provider tool-call id
END_SLACK_MS = 30_000         # clock skew allowed between the engine's `endsAt` and this service's clock
OFFER_HOST = "api.openai.com"             # the only host the page may send its SDP offer (and so the secret) to; re-checked by the BFF and the page
OFFER_HEADER_ALLOW = ("openai-beta",)     # the only provider header the engine may ask the page to add to the offer
# The engine's own reason words (docs/B8-3-VOICE-CALL.md) -> this app's fixed list. A word that is in neither is dropped.
ENGINE_REASONS = {
    "no_voice_link": "unconfigured", "signing_required": "unconfigured", "scopes_too_broad": "unconfigured", "scopes_not_granted": "unconfigured",
    "link_down": "link_down", "provider_error": "provider_error", "provider_mismatch": "provider_error", "timeout": "timeout",
    "daily_budget_exhausted": "daily_limit", "refused": "tool_failed", "no_run": "tool_failed", "error": "tool_failed", "aborted": "tool_failed",
    # the engine's activation guards (docs/B8-3-VOICE-CALL.md): not configured / not provable (a standing setup problem) vs a failed attempt
    "resume_guard_missing": "guards_missing", "taint_unavailable": "guards_missing", "owner_allow_from": "guards_missing", "config_unreadable": "guards_missing",
    "taint_failed": "guard_failed",
    # BASHT_VOICE_GATEWAY_TOKEN (the dedicated read+talk-only gateway credential) is mandatory in the engine: no fallback to the shared token
    "no_voice_token": "token_missing",
    "bad_session_id": "bad_request", "bad_tool_call_id": "bad_request", "unexpected_field": "bad_request",
}
SECRET_RE = re.compile(r"^[\x21-\x7e]{16,%d}$" % MAX_SECRET_CHARS)  # printable, no whitespace

router = APIRouter(prefix="/internal/v1/basht/voice-call", include_in_schema=False)

_lock = threading.Lock()
_starts_min: list[float] = []
_starts_hour: list[float] = []
_tools: list[float] = []
_ends: list[float] = []
_calls: dict[str, float] = {}   # session id -> started (monotonic): only to audit a duration, never required for tool/end to work


def reset_limits() -> None:
    with _lock:
        for b in (_starts_min, _starts_hour, _tools, _ends):
            b.clear()
        _calls.clear()


def _no(status: int, code: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, **extra})


def _allow(bucket: list[float], limit: int, window: float, now: float) -> bool:
    with _lock:
        bucket[:] = [t for t in bucket if now - t < window]
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True


def flag_on(settings: Settings) -> bool:
    return settings.basht_voice_call


def _require_on(settings: Settings = Depends(get_settings)) -> None:
    """Also a dependency of every route (listed right after the signature check): flag off = 404 BEFORE the body is validated, so an invalid
    body never gets a 422 that tells a caller more than 'not here'."""
    if not settings.basht_voice_call:
        raise _no(404, "voice_call_unavailable")


def advertised(raw: Any) -> bool:
    """The engine's (raw, cached) /status advertises the call feature. Pure; used by /engine-status and by the start route."""
    feats = raw.get("features") if isinstance(raw, dict) and isinstance(raw.get("features"), list) else []
    return FEATURE in feats


def capability(settings: Settings, engine_features: Any) -> bool:
    """`voice_call` in /engine-status `capabilities`: the flag AND the engine's feature. Each missing = false (never guessed)."""
    have = engine_features if isinstance(engine_features, (set, frozenset, list, tuple)) else ()
    return settings.basht_voice_call and FEATURE in have


# ── the engine ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class CallError(Exception):
    """A refusal or failure of the call bridge, already reduced to what the app may see."""

    def __init__(self, status: int, code: str, reason: str | None = None):
        super().__init__(code)
        self.status, self.code, self.reason = status, code, reason

    @property
    def detail(self) -> dict[str, str]:
        return {"code": self.code, **({"reason": self.reason} if self.reason else {})}


def _reason(v: Any) -> str | None:
    """The engine's `reason` word as one of this app's fixed reasons (or None). Engine text is never passed on."""
    if not isinstance(v, str):
        return None
    if v in ENGINE_REASONS:
        return ENGINE_REASONS[v]
    return v if v in VOICE_CALL_REASONS else None


def _map_refusal(status: int, code: Any, reason: Any, *, start: bool = False) -> CallError:
    """The engine's HTTP refusal ({ok:false, error, reason?}) -> (status, code, reason) the BFF can pass on. 4xx only for domain answers
    (the BFF reads a 4xx body; of a 5xx only a 502's), so 'cannot' answers are 400/409 and a broken or unreachable engine is 502."""
    r = _reason(reason)
    c = code if isinstance(code, str) else ""
    if c in ("unknown_session", "session_ended") or (status in (404, 410) and not start):
        return CallError(409, "session_ended", r or ("session_expired" if status == 410 else "session_unknown"))
    if c == "voice_call_unavailable" or (status == 404 and start):  # the call is off / has no gateway link there, or an older engine without the routes
        return CallError(400, "voice_call_unavailable", r or "unconfigured")
    if c in ("daily_budget_exhausted", "too_many_tool_calls"):
        return CallError(409, "limit_reached", r or ("daily_limit" if c == "daily_budget_exhausted" else "budget"))
    if c == "args_too_large" or status == 413:
        return CallError(413, "too_large")
    if c in ("bad_args", "bad_request", "tool_not_allowed", "tool_call_conflict") or status in (400, 403):
        return CallError(400, "bad_request", r or "bad_request")
    if c == "rate_limited" or c == "tool_busy" or status == 429:
        return CallError(429, "rate_limited", r or "per_minute")
    if c == "busy" or status == 409:
        return CallError(409, "busy", r or "busy")
    if c == "tool_timeout":
        return CallError(502, "basht_unavailable", "timeout")
    if c == "tool_failed":
        return CallError(502, "basht_unavailable", r or "tool_failed")
    if c == "voice_unavailable":  # the gateway link or the provider could not give a call right now (503 / 502)
        return CallError(502, "basht_unavailable", r or "link_down")
    return CallError(502, "basht_unavailable", r or ("engine_error" if status >= 500 else None))


def _engine_post(path: str, body: dict[str, Any], *, timeout: float) -> dict[str, Any]:  # noqa: C901
    """One signed POST to the engine's call bridge; the JSON answer (bounded). Raises CallError. The secret of a start answer is only
    ever in the returned dict: this function logs and audits nothing."""
    cfg = bc._config()  # noqa: SLF001 - one place that validates BASHT_CORE_URL / BASHT_APP_TOKEN
    if cfg is None:
        raise CallError(503, "basht_unconfigured")
    base, token = cfg
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    req = engine_request(base, path, method="POST", data=data,
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "basht-app/1",
                                  "Content-Type": "application/json"})
    try:
        with bc.urlopen(req, timeout) as res:  # noqa: S310 - https only, checked in _config; never follows redirects
            raw = res.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as e:
        code = reason = None
        try:
            j = json.loads(e.read(4096))
            if isinstance(j, dict):
                code, reason = j.get("error"), j.get("reason")
        except Exception:  # noqa: BLE001 - an unreadable body keeps the status mapping
            pass
        raise _map_refusal(e.code, code, reason, start=path == PATH_START) from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise CallError(502, "basht_unavailable") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise CallError(502, "basht_unavailable")
    try:
        j = json.loads(raw)
    except ValueError:
        raise CallError(502, "basht_unavailable") from None
    if not isinstance(j, dict):
        raise CallError(502, "basht_unavailable")
    return j


def _guard_http(e: CallError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=e.detail)


# ── routes ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _ends_at(v: Any, max_s: int) -> int | None:
    """The engine's `endsAt` (epoch ms, or seconds, or an ISO time) as epoch ms, only when it is within [now, now + maxDurationSec] (+ slack).
    Anything else is dropped (the page then counts maxDurationSec from the answer): a wrong value must never end a call early or late."""
    ms: float | None = None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        ms = float(v) * 1000 if 0 < v < 1e11 else float(v)
    elif isinstance(v, str) and 0 < len(v) <= 40:
        try:
            ms = datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return None
    if ms is None or ms != ms:
        return None
    now_ms = time.time() * 1000
    return int(ms) if now_ms - END_SLACK_MS <= ms <= now_ms + max_s * 1000 + END_SLACK_MS else None


def _session_id(v: Any) -> str | None:
    return v if isinstance(v, str) and ID_RE.fullmatch(v) else None


def _offer_url(v: Any) -> str | None:
    """https on the provider's own host, no credentials in it, a bounded plain URL; else None."""
    if not isinstance(v, str) or not (0 < len(v) <= 300) or not re.fullmatch(r"[\x21-\x7e]+", v):
        return None
    u = urlsplit(v)
    return v if u.scheme == "https" and u.hostname == OFFER_HOST and u.username is None and u.password is None and u.port is None and not u.fragment else None


def _start_view(j: dict[str, Any]) -> dict[str, Any] | None:
    """The engine's start answer -> the fixed shape. None = not a valid answer (the whole thing is refused, nothing half-passed)."""
    if j.get("ok") is not True:
        return None
    sid, secret = _session_id(j.get("sessionId")), j.get("clientSecret")
    exp, model, voice, maxd = j.get("expiresAt"), j.get("model"), j.get("voice"), j.get("maxDurationSec")
    if sid is None or not isinstance(secret, str) or not SECRET_RE.fullmatch(secret):
        return None
    if not isinstance(model, str) or not MODEL_RE.fullmatch(model) or not isinstance(voice, str) or not VOICE_RE.fullmatch(voice):
        return None
    if isinstance(maxd, bool) or not isinstance(maxd, int) or not (10 <= maxd <= MAX_DURATION_SEC):
        return None
    offer = _offer_url(j.get("offerUrl"))
    if offer is None:  # the secret is only ever sent to the provider's own host: a missing / foreign offer URL refuses the whole call
        return None
    out: dict[str, Any] = {"sessionId": sid, "clientSecret": secret, "offerUrl": offer, "model": model, "voice": voice, "maxDurationSec": maxd}
    oh = j.get("offerHeaders")
    if isinstance(oh, dict):
        hdrs = {k: v for k, v in oh.items() if isinstance(k, str) and k.lower() in OFFER_HEADER_ALLOW and isinstance(v, str) and 0 < len(v) <= 200
                and re.fullmatch(r"[\x20-\x7e]+", v)}
        if hdrs:
            out["offerHeaders"] = hdrs
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and 0 < exp < 10**14:
        out["expiresAt"] = exp
    elif isinstance(exp, str) and 0 < len(exp) <= 40 and re.fullmatch(r"[0-9TZ:+.\- ]+", exp):
        out["expiresAt"] = exp
    ends = _ends_at(j.get("endsAt"), maxd)
    if ends is not None:
        out["endsAt"] = ends
    return out


class StartBody(BaseModel):
    """No input is needed to start: the engine picks the model, voice, language and limits (the app cannot choose them, and the engine refuses
    any field in the start request). `language` is accepted for compatibility and is NOT forwarded."""
    language: str | None = Field(None, pattern=r"^[a-z]{2}$")


def _fail_start(e: CallError, started: float) -> HTTPException:
    audit_log.record("basht.voice_call_start", status=e.code, ms=int((time.monotonic() - started) * 1000), **({"reason": e.reason} if e.reason else {}))
    return _guard_http(e)


@router.post("/start")
async def start(body: StartBody, _: ServiceCall = Depends(owner_service_call), settings: Settings = Depends(get_settings), __: None = Depends(_require_on)):
    """Starts one call: the engine issues the one-shot ephemeral client secret. The secret is in THIS answer only."""
    _require_on(settings)
    now = time.monotonic()
    if not (_allow(_starts_min, START_PER_MINUTE, 60, now) and _allow(_starts_hour, START_PER_HOUR, 3600, now)):
        audit_log.record("basht.voice_call_start", status="rate_limited")
        raise _no(429, "rate_limited", reason="per_minute")
    if not bc.configured():
        raise _fail_start(CallError(503, "basht_unconfigured"), now)
    # the shared cached read (30 s); a miss is a blocking network read, so never on the event loop
    raw, failed, _fresh, _age = await run_in_threadpool(bc._engine_status_raw)  # noqa: SLF001
    if failed:
        raise _fail_start(CallError(502, "basht_unavailable"), now)
    if not advertised(raw):  # an engine without the call (or with its flag off): honest, before any call that could cost money
        raise _fail_start(CallError(400, "voice_call_unavailable", "disabled"), now)
    try:
        j = await run_in_threadpool(_engine_post, PATH_START, {}, timeout=START_TIMEOUT)
    except CallError as e:
        raise _fail_start(e, now) from None
    view = _start_view(j)
    if view is None:
        # the engine opened a call we will not hand out: hang it up (best effort) so its one slot and budget are not held until its deadline
        orphan = _session_id(j.get("sessionId"))
        if orphan is not None:
            try:
                await run_in_threadpool(_engine_post, PATH_END, {"sessionId": orphan}, timeout=END_TIMEOUT)
            except CallError:
                pass
        raise _fail_start(CallError(502, "basht_unavailable"), now)
    with _lock:
        if len(_calls) > 50:
            for k in sorted(_calls, key=_calls.__getitem__)[:25]:
                del _calls[k]
        _calls[view["sessionId"]] = now
    audit_log.record("basht.voice_call_start", status="ok", ms=int((time.monotonic() - now) * 1000), max_s=view["maxDurationSec"])
    # the secret is only in this body; never cached anywhere
    return JSONResponse(view, headers={"Cache-Control": "no-store", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"})


class ToolBody(BaseModel):
    sessionId: str = Field(pattern=ID_RE.pattern)
    callId: str = Field(pattern=CALL_ID_RE.pattern)
    name: str
    args: dict[str, Any] = Field(default_factory=dict)


@router.post("/tool")
async def tool(body: ToolBody, _: ServiceCall = Depends(owner_service_call), settings: Settings = Depends(get_settings), __: None = Depends(_require_on)):
    """Forwards the provider's `openclaw_agent_consult` call to the engine and returns its result text (what the provider speaks)."""
    _require_on(settings)
    if body.name != TOOL_NAME:  # only the one read-only consult tool is ever forwarded
        audit_log.record("basht.voice_call_tool", status="bad_tool")
        raise _no(400, "bad_request", reason="bad_request")
    args_bytes = len(json.dumps(body.args, ensure_ascii=False, separators=(",", ":")).encode())
    if args_bytes > MAX_ARGS_BYTES:
        audit_log.record("basht.voice_call_tool", status="too_large", bytes=args_bytes)
        raise _no(413, "too_large")
    now = time.monotonic()
    if not _allow(_tools, TOOL_PER_MINUTE, 60, now):
        audit_log.record("basht.voice_call_tool", status="rate_limited", bytes=args_bytes)
        raise _no(429, "rate_limited", reason="per_minute")
    try:
        j = await run_in_threadpool(_engine_post, PATH_TOOL, {"sessionId": body.sessionId, "toolCallId": body.callId, "name": body.name, "args": body.args},
                                    timeout=TOOL_TIMEOUT)
    except CallError as e:
        audit_log.record("basht.voice_call_tool", status=e.code, bytes=args_bytes, ms=int((time.monotonic() - now) * 1000), **({"reason": e.reason} if e.reason else {}))
        raise _guard_http(e) from None
    result = j.get("text")  # {ok:true, status:"final", text, truncated, durationMs, replayed?}
    if j.get("ok") is not True or not isinstance(result, str):
        audit_log.record("basht.voice_call_tool", status="basht_unavailable", bytes=args_bytes, ms=int((time.monotonic() - now) * 1000))
        raise _no(502, "basht_unavailable")
    text = result[:MAX_RESULT_CHARS]
    audit_log.record("basht.voice_call_tool", status="ok", bytes=args_bytes, chars=len(text), ms=int((time.monotonic() - now) * 1000))
    return JSONResponse({"result": text}, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


class EndBody(BaseModel):
    sessionId: str = Field(pattern=ID_RE.pattern)


@router.post("/end")
async def end(body: EndBody, _: ServiceCall = Depends(owner_service_call), settings: Settings = Depends(get_settings), __: None = Depends(_require_on)):
    """Ends the call on the engine (frees the one concurrent slot). Idempotent for the app: an already-ended session is `ok` too."""
    _require_on(settings)
    now = time.monotonic()
    if not _allow(_ends, END_PER_MINUTE, 60, now):
        audit_log.record("basht.voice_call_end", status="rate_limited")
        raise _no(429, "rate_limited", reason="per_minute")
    with _lock:
        began = _calls.pop(body.sessionId, None)
    dur_ms = int((now - began) * 1000) if began is not None else None
    try:
        await run_in_threadpool(_engine_post, PATH_END, {"sessionId": body.sessionId}, timeout=END_TIMEOUT)
    except CallError as e:
        if e.code == "session_ended":  # already over on the engine: the app's goal (no call) holds
            audit_log.record("basht.voice_call_end", status="ok", ms=int((time.monotonic() - now) * 1000), **({"call_ms": dur_ms} if dur_ms is not None else {}))
            return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
        audit_log.record("basht.voice_call_end", status=e.code, ms=int((time.monotonic() - now) * 1000), **({"reason": e.reason} if e.reason else {}),
                         **({"call_ms": dur_ms} if dur_ms is not None else {}))
        raise _guard_http(e) from None
    audit_log.record("basht.voice_call_end", status="ok", ms=int((time.monotonic() - now) * 1000), **({"call_ms": dur_ms} if dur_ms is not None else {}))
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
