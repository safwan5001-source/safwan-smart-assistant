"""Service-to-service authentication for the BFF -> API hop (HMAC-SHA256, replay-protected, fail-closed).

Why: a private network (Railway `*.railway.internal`) or a Vercel Service Binding only makes the API *reachable* from the web
service; neither authenticates the caller, and anything else in the same project/network could also reach it.
Every call into /internal/* must therefore prove, per request:
  * it came from a holder of SERVICE_AUTH_SECRET            -> signature
  * it is fresh                                              -> timestamp within +-60s
  * it was not captured and re-sent                          -> single-use nonce (PostgreSQL, shared by all instances)
  * method, path+query, body and acting account are exactly what was signed -> canonical string

The wire contract is pinned by shared/service-signature-vectors.json, verified by pytest and vitest.
All authentication failures return the SAME 401 body (no oracle); the precise reason is only logged.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .browser_token import collides_with_service_secret
from .config import Settings, get_settings
from .db.connection import DatabaseUnavailable, connect_runtime

log = logging.getLogger("safwan.service_auth")

SKEW_SECONDS = 60
NONCE_TTL_SECONDS = 180          # must outlive the accepted timestamp window (2 x skew)
MAX_BODY_BYTES = 1_048_576
# The ONE larger body: a voice note for BASHT (/internal/v1/basht/transcribe), raw audio bytes, signed like every other body.
MAX_AUDIO_BODY_BYTES = 10 * 1024 * 1024
BODY_READ_DEADLINE_SECONDS = 10.0   # a slow-loris body must not keep an authentication attempt open
MIN_SECRET_BYTES = 32
CONTEXT = "safwan-svc-v1"
H_TS, H_NONCE, H_SIG, H_ACCT = "x-svc-ts", "x-svc-nonce", "x-svc-sig", "x-svc-acct"
H_CONTENT_SHA = "x-svc-content-sha256"  # B7: the declared (signed) body hash of the one streamed route
_NONCE_RE = re.compile(r"[A-Za-z0-9_-]{22,64}")  # used with fullmatch: `$` would also accept a trailing newline
_SIG_RE = re.compile(r"[0-9a-f]{64}")
_CL_RE = re.compile(r"[0-9]{1,12}")  # Content-Length: ASCII digits only ('²'.isdigit() is True and int() would then raise)
_TS_RE = re.compile(r"[0-9]{1,12}")  # ASCII only: str.isdigit() is True for e.g. '²', and int() then raises


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def canonical(method: str, target: str, ts: int, nonce: str, body_hash: str, account: str | None) -> bytes:
    return "\n".join([CONTEXT, method.upper(), target, str(ts), nonce, body_hash, account or "-"]).encode("utf-8")


def sign(secret: bytes, method: str, target: str, ts: int, nonce: str, body: bytes, account: str | None = None) -> str:
    return hmac.new(secret, canonical(method, target, ts, nonce, body_sha256(body), account), hashlib.sha256).hexdigest()


# ── nonce stores ────────────────────────────────────────────────────────────
class NonceStore(Protocol):
    def claim(self, nonce: str, ttl_seconds: int) -> bool: ...


class MemoryNonceStore:
    """Single-process only (tests / local dev). Never selectable in production."""

    def __init__(self, max_entries: int = 10_000) -> None:
        self._seen: dict[bytes, float] = {}
        self._lock = threading.Lock()
        self._max = max_entries

    def claim(self, nonce: str, ttl_seconds: int) -> bool:
        key, now = hashlib.sha256(nonce.encode()).digest(), time.monotonic()
        with self._lock:
            if len(self._seen) >= self._max:
                self._seen = {k: v for k, v in self._seen.items() if v > now}
                if len(self._seen) >= self._max:
                    raise DatabaseUnavailable("nonce store full")  # fail closed rather than forget nonces
            if self._seen.get(key, 0) > now:
                return False
            self._seen[key] = now + ttl_seconds
            return True


class PostgresNonceStore:
    def __init__(self, url: str, *, production: bool = True) -> None:
        self._url = url
        self._production = production

    def claim(self, nonce: str, ttl_seconds: int) -> bool:
        with connect_runtime(self._url, production=self._production, application_name="safwan-svc-auth", timeout=3) as conn:
            row = conn.execute(
                "SELECT auth_claim_nonce(%s, %s)", (hashlib.sha256(nonce.encode()).digest(), ttl_seconds)
            ).fetchone()
        return bool(row and row[0])


_memory_store = MemoryNonceStore()


def get_nonce_store(settings: Settings = Depends(get_settings)) -> NonceStore | None:
    if settings.service_nonce_store == "memory" and not settings.is_production:
        return _memory_store
    return PostgresNonceStore(settings.database_url, production=settings.is_production) if settings.database_url else None


# ── the dependency ──────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ServiceCall:
    account_id: UUID | None


def _deny(reason: str) -> HTTPException:
    log.warning("service auth denied: %s", reason)  # never log headers, signatures or secrets
    return HTTPException(status_code=401, detail={"code": "service_auth_failed"})


def _unavailable(reason: str, code: str) -> HTTPException:
    log.error("service auth unavailable: %s", reason)
    return HTTPException(status_code=503, detail={"code": code})


_TEMPLATE_PCT = re.compile(r"%[A-Za-z_][A-Za-z0-9_]*%")     # %VAR% (Windows / batch)
_TEMPLATE_DOLLAR = re.compile(r"\$[A-Za-z_]")                 # $NAME (shell)


def looks_unrendered(value: bytes | str) -> bool:
    """W3: a variable whose value is still a template (`${{ secret(64) }}`, `${{svc.VAR}}`, `${VAR}`, `$VAR`, `{{ .Values.x }}`,
    `<%= ENV['X'] %>`, `%VAR%`) is PUBLIC text, yet long enough to pass the length check. Railway renders `${{...}}` functions only
    for templates, not for service variables, so such a value must count as "not configured", never as a key.

    Deliberately broad (fails safe): after stripping, a value that starts with `$ % < {`, or contains `${`, `{{`, `}}`, `<%`, `%NAME%`
    or `$` followed by a letter/underscore anywhere is refused. Hex and base64 secrets never match; a symbol-bearing secret that
    happens to contain one of these forms (e.g. `}}`) is refused too: regenerate it as hex or base64."""
    v = (value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else value).strip()
    if not v:
        return False
    if v[0] in "$%<{":
        return True
    if any(t in v for t in ("${", "{{", "}}", "<%")):
        return True
    return bool(_TEMPLATE_PCT.search(v) or _TEMPLATE_DOLLAR.search(v))


SECRET_NAMES = ("SERVICE_AUTH_SECRET", "SERVICE_AUTH_SECRET_PREVIOUS")


def _unrendered_secret_names(settings: Settings) -> list[str]:
    return [n for n, v in zip(SECRET_NAMES, (settings.service_auth_secret, settings.service_auth_secret_previous)) if v
            and looks_unrendered(v)]


def _secrets(settings: Settings) -> list[bytes]:
    if _unrendered_secret_names(settings):        # W3: a template literal is public text, never a key (both slots refused)
        return []
    out = [s.encode("utf-8") for s in (settings.service_auth_secret, settings.service_auth_secret_previous) if s]
    return [s for s in out if len(s) >= MIN_SECRET_BYTES]


async def _read_body_limited(request: Request, limit: int = MAX_BODY_BYTES) -> bytes:
    """Read the body incrementally and stop as soon as the limit is exceeded. `request.body()` would buffer an entire
    chunked upload (no Content-Length) before any size check, letting an unsigned caller exhaust worker memory."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail={"code": "payload_too_large"})
        chunks.append(chunk)
    body = b"".join(chunks)
    request._body = body  # type: ignore[attr-defined]  # let the route handler read it again (Starlette's own cache slot)
    return body


async def require_service_call(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: NonceStore | None = Depends(get_nonce_store),
) -> ServiceCall:
    return await _verify(request, settings, store, MAX_BODY_BYTES)


async def require_service_call_audio(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: NonceStore | None = Depends(get_nonce_store),
) -> ServiceCall:
    """The same signature check, for the one route whose signed body is a voice note (up to MAX_AUDIO_BODY_BYTES)."""
    return await _verify(request, settings, store, MAX_AUDIO_BODY_BYTES)


def service_keys(settings: Settings) -> list[bytes]:
    """The keys that verify a BFF signature (current + previous), or the 503 the verifier answers when they are unusable.
    Shared by _verify and the HQ pre-auth gate (app/hq/auth.py precheck_signature): one source of truth for key selection."""
    unrendered = _unrendered_secret_names(settings)
    if unrendered:
        # the NAME only, never the value
        raise _unavailable(f"{', '.join(unrendered)} looks like an unrendered variable template", "service_auth_unconfigured")
    keys = _secrets(settings)
    if not keys or not settings.service_auth_secret or len(settings.service_auth_secret.encode()) < MIN_SECRET_BYTES:
        raise _unavailable("no valid SERVICE_AUTH_SECRET", "service_auth_unconfigured")
    # The browser worker holds BROWSER_SERVICE_TOKEN and renders untrusted content: if it equalled a signing secret it could forge
    # BFF calls (independent review IR-A3). Fail closed instead of letting the two mechanisms become interchangeable.
    if collides_with_service_secret():
        raise _unavailable("SERVICE_AUTH_SECRET equals BROWSER_SERVICE_TOKEN", "service_auth_unconfigured")
    return keys


def signature_matches(keys: list[bytes], method: str, target: str, ts: int, nonce: str, body_hash: str, account: str | None,
                      sig: str) -> bool:
    """Compare against every configured key without short-circuiting (rotation window). `account` is the lower-cased x-svc-acct."""
    message = canonical(method, target, ts, nonce, body_hash, account)
    matched = False
    for key in keys:
        matched |= hmac.compare_digest(hmac.new(key, message, hashlib.sha256).hexdigest(), sig)
    return matched


async def _verify(request: Request, settings: Settings, store: NonceStore | None, max_body: int, *, streamed: bool = False) -> ServiceCall:
    """`streamed` (B7, the ONE file-upload route only, see require_service_call_stream): the body is NOT read here. Its sha256 is taken
    from the signed header x-svc-content-sha256 instead, and the route itself must count and hash the body as it streams and refuse it
    (before anything is committed) unless both match the declared Content-Length and that hash."""
    keys = service_keys(settings)
    if store is None:
        raise _unavailable("no nonce store (APP_DATABASE_URL missing)", "service_auth_unavailable")

    h = request.headers
    # A repeated service header is ambiguous (this code reads the first value, some proxies the last). Never guess which copy
    # was signed: refuse. The BFF never sends duplicates, so a duplicate is always either a bug or an injection attempt.
    if any(len(h.getlist(name)) > 1 for name in (H_TS, H_NONCE, H_SIG, H_ACCT)):
        raise _deny("duplicate header")
    ts_raw, nonce, sig, acct = h.get(H_TS), h.get(H_NONCE), h.get(H_SIG), h.get(H_ACCT)
    if not ts_raw or not nonce or not sig:
        raise _deny("missing headers")
    if not _TS_RE.fullmatch(ts_raw) or not _NONCE_RE.fullmatch(nonce) or not _SIG_RE.fullmatch(sig):
        raise _deny("malformed headers")
    ts = int(ts_raw)
    if abs(time.time() - ts) > SKEW_SECONDS:
        raise _deny("timestamp outside window")
    account: UUID | None = None
    if acct is not None:
        try:
            account = UUID(acct)
        except ValueError:
            raise _deny("malformed account") from None
        if account.int == 0 or str(account) != acct.lower():
            raise _deny("malformed account")

    declared = request.headers.get("content-length")
    if declared and _CL_RE.fullmatch(declared) and int(declared) > max_body:
        raise HTTPException(status_code=413, detail={"code": "payload_too_large"})
    if streamed:
        # the hash is DECLARED (and signed): the body is verified against it by the route while it streams, never buffered here
        if len(h.getlist(H_CONTENT_SHA)) != 1 or not _SIG_RE.fullmatch(h.get(H_CONTENT_SHA) or ""):
            raise _deny("missing or malformed content hash")
        content_hash = h[H_CONTENT_SHA]
    else:
        try:
            async with asyncio.timeout(BODY_READ_DEADLINE_SECONDS):
                body = await _read_body_limited(request, max_body)
        except TimeoutError:
            raise HTTPException(status_code=408, detail={"code": "request_timeout"}) from None
        content_hash = body_sha256(body)

    target = request.url.path + (("?" + request.url.query) if request.url.query else "")
    if not signature_matches(keys, request.method, target, ts, nonce, content_hash, acct.lower() if acct else None, sig):
        raise _deny("bad signature")

    # Freshness must hold at the moment the nonce is claimed, not only when the headers arrived: otherwise a captured request
    # whose body is delivered slowly could outlive the nonce's retention (NONCE_TTL > 2 x SKEW) and be accepted twice.
    if abs(time.time() - ts) > SKEW_SECONDS:
        raise _deny("timestamp outside window at claim time")
    # Only authenticated requests may consume nonce storage (no unauthenticated write amplification).
    try:
        # psycopg is synchronous: never run it on the event loop (a slow DB must not stall unrelated requests).
        fresh = await run_in_threadpool(store.claim, nonce, NONCE_TTL_SECONDS)
    except (DatabaseUnavailable, Exception) as exc:  # noqa: BLE001 - any store failure must fail closed
        raise _unavailable(f"nonce store error: {type(exc).__name__}", "service_auth_unavailable") from None
    if not fresh:
        raise _deny("replayed nonce")
    return ServiceCall(account_id=account)


# BASHT photos (B2): the one JSON body that carries images for BASHT (/internal/v1/basht/send-media, base64 inside JSON), still
# signed like every other body. Matches the BodyLimitMiddleware entry for that path in main.py.
MAX_MEDIA_BODY_BYTES = 19 * 1024 * 1024


async def require_service_call_media(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: NonceStore | None = Depends(get_nonce_store),
) -> ServiceCall:
    """The same signature check, for the photo route (a body up to MAX_MEDIA_BODY_BYTES)."""
    return await _verify(request, settings, store, MAX_MEDIA_BODY_BYTES)


# B7 (documents): the ONE route whose body is streamed, never buffered: POST /internal/v1/basht/files (a raw file up to 15,000,000 bytes).
# The signature is the SAME canonical string as every other call; only the body hash comes from the signed header x-svc-content-sha256
# (the sha256 of the exact body the caller is about to send) instead of from a buffered body. The nonce is claimed before one body byte
# is read, so replay protection is unchanged. The route (app/basht_files.py) counts and hashes the body as it streams and holds back
# its LAST chunk from the engine until both the count (= Content-Length) and the hash (= the declared one) match: a body that differs
# from what was signed never reaches the engine whole, so it is never committed (the engine sees a short body and discards it).
MAX_FILE_BODY_BYTES = 15_000_000 + 64 * 1024


async def require_service_call_stream(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: NonceStore | None = Depends(get_nonce_store),
) -> ServiceCall:
    """The upload route's signature check. While BASHT_FILES (with BASHT_THREADS) is OFF it is exactly require_service_call (the body
    read and hashed, 1 MiB at most: the route then answers 404); ON, the streamed variant above."""
    if not settings.files_on:
        return await _verify(request, settings, store, MAX_BODY_BYTES)
    return await _verify(request, settings, store, MAX_FILE_BODY_BYTES, streamed=True)
