"""BASHT B8-3: the native realtime voice call (a WebRTC call from the owner's browser straight to the realtime provider), behind the flag
BASHT_VOICE_CALL. This module is only the SIGNED door to the engine's call bridge; no audio ever passes through it.

    BFF (owner session) --HMAC--> /internal/v1/basht/voice-call/{start,tool,end} (this module) --BASHT_APP_TOKEN + bridge signature-->
        engine /app/v1/voice-call/{start,tool,end}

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

The engine contract is isolated in `EngineCall` below (paths, field names, reasons). If the engine's final contract differs, change it there.
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError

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
PATH_START, PATH_TOOL, PATH_END = "/voice-call/start", "/voice-call/tool", "/voice-call/end"
TOOL_NAME = "openclaw_agent_consult"      # the ONLY provider tool the call may forward (B8-1 §9: consult, read-only, forced agent routing)
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,63}$")
VOICE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# Why a call could not start or continue, from a fixed list (anything else is dropped; engine text is never passed on). Additive to `code`.
VOICE_CALL_REASONS = ("disabled", "unconfigured", "provider_error", "timeout", "link_down", "busy", "per_minute", "daily_limit", "budget",
                      "session_unknown", "session_expired", "tool_failed", "engine_error", "bad_request")

# ── limits ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
START_PER_MINUTE = 5
START_PER_HOUR = 30
TOOL_PER_MINUTE = 30
END_PER_MINUTE = 20
START_TIMEOUT = 25.0          # the engine asks the provider for one ephemeral session
TOOL_TIMEOUT = 100.0          # a consult can take 10-15 s and more (B8-1 §9); the engine bounds it itself
END_TIMEOUT = 10.0
MAX_ARGS_BYTES = 16 * 1024    # the provider's consult arguments are a short question; anything bigger is not one
MAX_RESULT_CHARS = 12_000     # what is handed back to the provider as the tool output (it is spoken, not read)
MAX_RESPONSE_BYTES = 64 * 1024
MAX_SECRET_CHARS = 4096
MAX_DURATION_SEC = 3600       # an upper bound on what the app accepts as `maxDurationSec` (the engine's own cap is what applies)
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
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


def _require_on(settings: Settings) -> None:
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


def _map_refusal(status: int, code: Any, reason: Any, *, start: bool = False) -> CallError:
    """The engine's HTTP refusal -> (status, code, reason) the BFF can pass on. 4xx only for domain answers (the BFF reads a 4xx body;
    it reads nothing of a 5xx), so 'cannot' answers are 400/409 and only a genuinely broken engine is 502."""
    r = reason if isinstance(reason, str) and reason in VOICE_CALL_REASONS else None
    if status == 404 and (start or (r is None and code is None)):  # an engine without the routes (an older one, or the call is off there)
        return CallError(400, "voice_call_unavailable", "unconfigured")
    if status == 404 or (isinstance(code, str) and code in ("unknown_session", "session_unknown")):
        return CallError(409, "session_ended", r or "session_unknown")
    if status == 410 or (isinstance(code, str) and code in ("expired", "session_expired")):
        return CallError(409, "session_ended", r or "session_expired")
    if code in ("limit_reached", "budget_exceeded", "daily_limit"):
        return CallError(409, "limit_reached", r or ("budget" if code == "budget_exceeded" else "daily_limit"))
    if status == 409 or code == "busy":
        return CallError(409, "busy", r or "busy")
    if status == 429 or code == "rate_limited":
        return CallError(429, "rate_limited", r or "per_minute")
    if status == 400 or code == "bad_request":
        return CallError(400, "bad_request", r or "bad_request")
    if (status == 503 and code in ("voice_call_unavailable", "disabled", "not_available", "unavailable")) or code == "voice_call_unavailable":
        return CallError(400, "voice_call_unavailable", r or "disabled")
    return CallError(502, "basht_unavailable", r)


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
def _session_id(v: Any) -> str | None:
    return v if isinstance(v, str) and ID_RE.fullmatch(v) else None


def _start_view(j: dict[str, Any]) -> dict[str, Any] | None:
    """The engine's start answer -> the fixed shape. None = not a valid answer (the whole thing is refused, nothing half-passed)."""
    sid, secret = _session_id(j.get("sessionId")), j.get("clientSecret")
    exp, model, voice, maxd = j.get("expiresAt"), j.get("model"), j.get("voice"), j.get("maxDurationSec")
    if sid is None or not isinstance(secret, str) or not SECRET_RE.fullmatch(secret):
        return None
    if not isinstance(model, str) or not MODEL_RE.fullmatch(model) or not isinstance(voice, str) or not VOICE_RE.fullmatch(voice):
        return None
    if isinstance(maxd, bool) or not isinstance(maxd, int) or not (10 <= maxd <= MAX_DURATION_SEC):
        return None
    out: dict[str, Any] = {"sessionId": sid, "clientSecret": secret, "model": model, "voice": voice, "maxDurationSec": maxd}
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and 0 < exp < 10**14:
        out["expiresAt"] = exp
    elif isinstance(exp, str) and 0 < len(exp) <= 40 and re.fullmatch(r"[0-9TZ:+.\- ]+", exp):
        out["expiresAt"] = exp
    return out


class StartBody(BaseModel):
    """No input is needed to start: the engine picks the model, voice and limits (the app cannot choose them). `language` is a hint only."""
    language: str | None = Field(None, pattern=r"^[a-z]{2}$")


def _fail_start(e: CallError, started: float) -> HTTPException:
    audit_log.record("basht.voice_call_start", status=e.code, ms=int((time.monotonic() - started) * 1000), **({"reason": e.reason} if e.reason else {}))
    return _guard_http(e)


@router.post("/start")
async def start(body: StartBody, _: ServiceCall = Depends(owner_service_call), settings: Settings = Depends(get_settings)):
    """Starts one call: the engine issues the one-shot ephemeral client secret. The secret is in THIS answer only."""
    _require_on(settings)
    now = time.monotonic()
    if not (_allow(_starts_min, START_PER_MINUTE, 60, now) and _allow(_starts_hour, START_PER_HOUR, 3600, now)):
        audit_log.record("basht.voice_call_start", status="rate_limited")
        raise _no(429, "rate_limited", reason="per_minute")
    if not bc.configured():
        raise _fail_start(CallError(503, "basht_unconfigured"), now)
    raw, failed, _fresh, _age = bc._engine_status_raw()  # noqa: SLF001 - the shared cached read (30 s)
    if failed:
        raise _fail_start(CallError(502, "basht_unavailable"), now)
    if not advertised(raw):  # an engine without the call (or with its flag off): honest, before any call that could cost money
        raise _fail_start(CallError(400, "voice_call_unavailable", "disabled"), now)
    try:
        j = await run_in_threadpool(_engine_post, PATH_START, {"language": body.language} if body.language else {}, timeout=START_TIMEOUT)
    except CallError as e:
        raise _fail_start(e, now) from None
    view = _start_view(j)
    if view is None:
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
    callId: str = Field(pattern=ID_RE.pattern)
    name: str
    args: dict[str, Any] = Field(default_factory=dict)


@router.post("/tool")
async def tool(body: ToolBody, _: ServiceCall = Depends(owner_service_call), settings: Settings = Depends(get_settings)):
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
        j = await run_in_threadpool(_engine_post, PATH_TOOL, {"sessionId": body.sessionId, "callId": body.callId, "name": body.name, "args": body.args},
                                    timeout=TOOL_TIMEOUT)
    except CallError as e:
        audit_log.record("basht.voice_call_tool", status=e.code, bytes=args_bytes, ms=int((time.monotonic() - now) * 1000), **({"reason": e.reason} if e.reason else {}))
        raise _guard_http(e) from None
    result = j.get("result")
    if not isinstance(result, str):
        audit_log.record("basht.voice_call_tool", status="basht_unavailable", bytes=args_bytes, ms=int((time.monotonic() - now) * 1000))
        raise _no(502, "basht_unavailable")
    text = result[:MAX_RESULT_CHARS]
    audit_log.record("basht.voice_call_tool", status="ok", bytes=args_bytes, chars=len(text), ms=int((time.monotonic() - now) * 1000))
    return JSONResponse({"result": text}, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


class EndBody(BaseModel):
    sessionId: str = Field(pattern=ID_RE.pattern)


@router.post("/end")
async def end(body: EndBody, _: ServiceCall = Depends(owner_service_call), settings: Settings = Depends(get_settings)):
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
