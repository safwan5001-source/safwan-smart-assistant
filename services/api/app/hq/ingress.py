"""W3 (HQ foundation): the HQ-only public ingress guard.

Why: the control plane runs inside `safwan-api` (Railway project "Safwan Smart Assistant"), while its gateway clients - the
`basht-hq` plugin in OpenClaw and the Daftra broker - run in ANOTHER Railway project. Railway's private network does not cross
projects, so those clients can only reach the control plane over HTTPS through a public domain on `safwan-api`. A public domain
would otherwise expose EVERY route of the API (the BFF-signed /internal/* routes, /docs, /openapi.json) to the internet.

With HQ_PUBLIC_INGRESS=hq-only this ASGI middleware lets a request that did NOT come over the private network reach only:
  * `/internal/v1/hq/...`  (every route there is HMAC-signed with a nonce and a 60 s window: app/hq/auth.py), and
  * `GET|HEAD /health`     (Railway's healthcheck; public-safe payload).
Everything else answers 404 before any body is read, any route runs or any database connection opens. The 404 is byte-identical to
the framework's own unknown-route answer (`{"detail":"Not Found"}`), so a guarded path cannot be told apart from a missing one.

"Private" means BOTH: the Host header names a `*.railway.internal` service (how the web BFF, the browser worker and the dispatcher
call the API), AND none of the headers that Railway's edge proxy adds to an internet request is present. A forged Host alone is
therefore not enough, because the edge always adds its forwarding headers to what it relays.

LIMIT (by design, never to be relaxed by configuration): header-free traffic with a `*.railway.internal` Host is treated as private.
Two things deliver exactly that from outside the trusted callers and therefore BYPASS this guard:
  * a Railway TCP proxy on `safwan-api` (raw TCP, no edge headers): one must NEVER be added (`list-tcp-proxies` stays empty; the API
    also refuses to start while RAILWAY_TCP_PROXY_DOMAIN / RAILWAY_TCP_PROXY_PORT are set, see startup_mode());
  * any service in the same Railway project that can be made to fetch an attacker-chosen URL (SSRF). No such service may exist.

Startup (fail closed, startup_mode()): the API refuses to start when
  * HQ_PUBLIC_INGRESS has any value other than unset / 0 / off / false / no / `hq-only` / `unguarded`;
  * the service is publicly exposed (RAILWAY_PUBLIC_DOMAIN or a TCP proxy variable is set) and the mode is not `hq-only`
    (a TCP proxy is refused in every mode: the guard cannot see it);
  * HQ_CONTROL_PLANE_ENABLED is on and the flag is unset/off, unless it is explicitly `unguarded` (the loud opt-out, accepted only
    while the service has no public domain and no TCP proxy).
`unguarded` and unset/off install no middleware (app/main.py); the API then behaves exactly as before W3.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

from . import FLAG as _HQ_FLAG, enabled as _hq_enabled

log = logging.getLogger("safwan.hq.ingress")

FLAG = "HQ_PUBLIC_INGRESS"
MODE_HQ_ONLY = "hq-only"
MODE_UNGUARDED = "unguarded"
_OFF = frozenset({"", "0", "off", "false", "no"})
# Railway-provided variables (docs.railway.com/variables/reference#railway-provided-variables): the public service/custom domain, and
# the TCP proxy endpoint. Either one means the container is reachable from the internet.
PUBLIC_DOMAIN_VARS = ("RAILWAY_PUBLIC_DOMAIN",)
TCP_PROXY_VARS = ("RAILWAY_TCP_PROXY_DOMAIN", "RAILWAY_TCP_PROXY_PORT")
HQ_PREFIX = "/internal/v1/hq/"
PUBLIC_PATHS = frozenset({"/health"})
PRIVATE_HOST_SUFFIX = ".railway.internal"
# Headers an edge / reverse proxy adds. Any one of them marks the request as having come from outside the private network.
EDGE_HEADERS = frozenset({b"x-forwarded-for", b"x-real-ip", b"x-railway-edge", b"x-railway-request-id", b"x-forwarded-host",
                          b"x-forwarded-proto", b"forwarded", b"x-envoy-external-address"})
# Exactly what Starlette's router answers for an unknown path (JSONResponse rendering), so the two are indistinguishable.
_NOT_FOUND = json.dumps({"detail": "Not Found"}, separators=(",", ":")).encode()


def _raw_flag() -> str:
    return os.environ.get(FLAG, "").strip().lower()


def mode() -> str | None:
    """'hq-only' when the guard is on, else None. Any value other than off / `hq-only` / `unguarded` raises (fail closed)."""
    raw = _raw_flag()
    if raw in _OFF or raw == MODE_UNGUARDED:
        return None
    if raw != MODE_HQ_ONLY:
        raise RuntimeError(f"{FLAG} must be '{MODE_HQ_ONLY}', '{MODE_UNGUARDED}' or unset")
    return raw


def startup_mode() -> str | None:
    """mode(), plus the exposure checks of the module docstring. Raises RuntimeError naming the variable (never a value)."""
    m = mode()
    tcp = [n for n in TCP_PROXY_VARS if os.environ.get(n, "").strip()]
    if tcp:
        raise RuntimeError(f"{tcp[0]} is set: a Railway TCP proxy bypasses the {FLAG} guard and must never be attached to this "
                           "service; remove it")
    public = [n for n in PUBLIC_DOMAIN_VARS if os.environ.get(n, "").strip()]
    if public and m != MODE_HQ_ONLY:
        raise RuntimeError(f"{public[0]} is set (the service has a public domain) but {FLAG} is not '{MODE_HQ_ONLY}': refusing to "
                           "expose every route to the internet")
    if _hq_enabled() and m is None and _raw_flag() != MODE_UNGUARDED:
        raise RuntimeError(f"{_HQ_FLAG} is on but {FLAG} is unset: set {FLAG}={MODE_HQ_ONLY} (or, only for a service with no "
                           f"public domain, the explicit opt-out {FLAG}={MODE_UNGUARDED})")
    return m


def _host(headers: list[tuple[bytes, bytes]]) -> str:
    for k, v in headers:
        if k == b"host":
            h = v.decode("latin-1").strip().lower()
            if h.startswith("["):                       # [ipv6]:port
                return h.split("]")[0] + "]"
            return h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    return ""


def is_private(headers: list[tuple[bytes, bytes]]) -> bool:
    if any(k.lower() in EDGE_HEADERS for k, _ in headers):
        return False
    host = _host(headers)
    return host.endswith(PRIVATE_HOST_SUFFIX) and len(host) > len(PRIVATE_HOST_SUFFIX)


def public_allowed(method: str, path: str) -> bool:
    if path.startswith(HQ_PREFIX):
        return True
    return path in PUBLIC_PATHS and method in ("GET", "HEAD")


class HQPublicIngressMiddleware:
    """Pure ASGI (no body buffering): decides from the request line and headers only."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = list(scope.get("headers") or [])
        if is_private(headers):
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET") if scope["type"] == "http" else "WEBSOCKET"
        # raw_path is what was sent; `path` is percent-decoded. Both must pass so an encoded prefix cannot smuggle another route.
        raw = scope.get("raw_path")
        raw_path = raw.decode("latin-1").split("?", 1)[0] if isinstance(raw, (bytes, bytearray)) else scope.get("path", "")
        path = scope.get("path", "")
        if scope["type"] == "http" and public_allowed(method, path) and public_allowed(method, raw_path) and ".." not in raw_path \
                and "%" not in raw_path:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send({"type": "http.response.start", "status": 404,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(_NOT_FOUND)).encode())]})
        await send({"type": "http.response.body", "body": _NOT_FOUND})


# ── HQ pre-authentication gate (finding 4) ────────────────────────────────────────────────────────────────────────────────
# Installed in front of the HQ router whenever HQ_CONTROL_PLANE_ENABLED is on (app/main.py), for private AND public callers.
# 1. A request to /internal/v1/hq/* whose signature headers are absent, duplicated, mixed (gateway + owner), malformed or outside the
#    +-60 s window gets the same 401 as a bad signature (app/hq/auth.py _deny) BEFORE any body is read or parsed: an unsigned caller
#    can no longer make the server parse up to 1 MiB of JSON, nor learn anything from 400 / 422 parse answers.
# 2. For a request that passed (1) but whose signature has not been VERIFIED by require_hq_principal (which marks the scope), any
#    400 / 404 / 405 / 422 the framework produces is answered as that same 401, so unknown routes and wrong methods cannot be
#    enumerated with well-formed but forged headers. The same holds for EVERY 3xx: Starlette's trailing-slash redirect
#    (`/agents/` -> 307 to `/agents`, produced by the app router before any route or dependency runs) would otherwise reveal which
#    routes exist. Redirects stay on for the rest of the API (redirect_slashes is app-wide); on the HQ surface a slash variant is
#    simply a 401, for signed callers too (no route ran, so no signature was verified). Answers after a verified signature are
#    untouched.
# This is not the authentication: app/hq/auth.py still verifies every request in full. It only refuses earlier and more uniformly.
AUTHENTICATED_SCOPE_KEY = "safwan.hq_authenticated"
_DENIED = json.dumps({"detail": {"code": "service_auth_failed"}}, separators=(",", ":")).encode()
_DENIED_HEADERS = [(b"content-type", b"application/json"), (b"content-length", str(len(_DENIED)).encode())]
_REWRITE = frozenset({400, 404, 405, 422})
_GW = (b"x-hq-gw", b"x-hq-agent", b"x-hq-ts", b"x-hq-nonce", b"x-hq-sig")
_SVC = (b"x-svc-ts", b"x-svc-nonce", b"x-svc-sig", b"x-svc-acct")
_GW_NAMES = frozenset({b"TD-A", b"TD-B", b"BROKER", b"DISPATCHER"})
_AGENT_RE = re.compile(rb"[a-z][a-z0-9_-]{1,31}")
_NONCE_RE = re.compile(rb"[A-Za-z0-9_-]{22,64}")
_SIG_RE = re.compile(rb"[0-9a-f]{64}")
_TS_RE = re.compile(rb"[0-9]{1,12}")
_UUID_RE = re.compile(rb"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_SKEW = 60


def _hq_path(scope) -> bool:
    raw = scope.get("raw_path")
    raw_path = raw.decode("latin-1").split("?", 1)[0] if isinstance(raw, (bytes, bytearray)) else ""
    return scope.get("path", "").startswith(HQ_PREFIX) or raw_path.startswith(HQ_PREFIX)


def signature_headers_problem(headers: list[tuple[bytes, bytes]], now: float | None = None) -> str | None:
    """None when the request carries exactly one well-formed, fresh set of HQ signature headers; else the (loggable) reason."""
    seen: dict[bytes, list[bytes]] = {}
    for k, v in headers:
        k = k.lower()
        if k in _GW or k in _SVC:
            seen.setdefault(k, []).append(v)
    if any(len(v) > 1 for v in seen.values()):
        return "duplicate header"
    got = {k: v[0] for k, v in seen.items()}
    has_gw, has_svc = any(k in got for k in _GW), any(k in got for k in _SVC)
    if has_gw and has_svc:
        return "mixed principal headers"
    if has_gw:
        if any(k not in got for k in _GW):
            return "missing headers"
        gw, agent, ts, nonce, sig = (got[k] for k in _GW)
        if gw not in _GW_NAMES or not _AGENT_RE.fullmatch(agent):
            return "malformed headers"
    elif has_svc:
        if any(k not in got for k in _SVC):          # an HQ owner call always carries the signed acting account
            return "missing headers"
        ts, nonce, sig, acct = (got[k] for k in _SVC)
        if not _UUID_RE.fullmatch(acct) or acct.strip(b"0-") == b"":
            return "malformed headers"
    else:
        return "missing headers"
    if not _TS_RE.fullmatch(ts) or not _NONCE_RE.fullmatch(nonce) or not _SIG_RE.fullmatch(sig):
        return "malformed headers"
    if abs((time.time() if now is None else now) - int(ts)) > _SKEW:
        return "timestamp outside window"
    return None


async def _send_denied(send) -> None:
    await send({"type": "http.response.start", "status": 401, "headers": _DENIED_HEADERS})
    await send({"type": "http.response.body", "body": _DENIED})


class HQPreAuthMiddleware:
    """Pure ASGI, decides from the request line and headers only (never reads the body)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not _hq_path(scope):
            await self.app(scope, receive, send)
            return
        problem = signature_headers_problem(list(scope.get("headers") or []))
        if problem:
            log.warning("hq pre-auth denied: %s", problem)        # never headers, signatures or secrets
            await _send_denied(send)
            return
        state = {"rewriting": False}

        async def guarded_send(message) -> None:
            if message["type"] == "http.response.start":
                status = message["status"]
                if (status in _REWRITE or 300 <= status < 400) and not scope.get(AUTHENTICATED_SCOPE_KEY):
                    log.warning("hq pre-auth denied: %d before a verified signature", status)
                    state["rewriting"] = True
                    await _send_denied(send)
                    return
            elif message["type"] == "http.response.body" and state["rewriting"]:
                return                                            # the original body is dropped
            await send(message)

        await self.app(scope, receive, guarded_send)
