"""W3 (HQ foundation): the HQ-only public ingress guard.

Why: the control plane runs inside `safwan-api` (Railway project "Safwan Smart Assistant"), while its gateway clients - the
`basht-hq` plugin in OpenClaw and the Daftra broker - run in ANOTHER Railway project. Railway's private network does not cross
projects, so those clients can only reach the control plane over HTTPS through a public domain on `safwan-api`. A public domain
would otherwise expose EVERY route of the API (the BFF-signed /internal/* routes, /docs, /openapi.json) to the internet.

With HQ_PUBLIC_INGRESS=hq-only this ASGI middleware lets a request that did NOT come over the private network reach only:
  * `/internal/v1/hq/...`  (every route there is HMAC-signed with a nonce and a 60 s window: app/hq/auth.py), and
  * `GET|HEAD /health`     (Railway's healthcheck; public-safe payload).
Everything else answers 404 `not_found` before any body is read, any route runs or any database connection opens.

"Private" means BOTH: the Host header names a `*.railway.internal` service (how the web BFF, the browser worker and the dispatcher
call the API), AND none of the headers that Railway's edge proxy adds to an internet request is present. A forged Host alone is
therefore not enough, because the edge always adds its forwarding headers to what it relays. Unset (the default) or any other
value: the middleware is not installed at all (app/main.py) and the API behaves exactly as before.
"""
from __future__ import annotations

import json
import os

FLAG = "HQ_PUBLIC_INGRESS"
MODE_HQ_ONLY = "hq-only"
HQ_PREFIX = "/internal/v1/hq/"
PUBLIC_PATHS = frozenset({"/health"})
PRIVATE_HOST_SUFFIX = ".railway.internal"
# Headers an edge / reverse proxy adds. Any one of them marks the request as having come from outside the private network.
EDGE_HEADERS = frozenset({b"x-forwarded-for", b"x-real-ip", b"x-railway-edge", b"x-railway-request-id", b"x-forwarded-host",
                          b"x-forwarded-proto", b"forwarded", b"x-envoy-external-address"})
_NOT_FOUND = json.dumps({"detail": {"code": "not_found"}}).encode()


def mode() -> str | None:
    """'hq-only' when the guard is on, else None. Any other non-empty value is refused at startup (fail closed)."""
    raw = os.environ.get(FLAG, "").strip().lower()
    if not raw or raw in {"0", "off", "false", "no"}:
        return None
    if raw != MODE_HQ_ONLY:
        raise RuntimeError(f"{FLAG} must be '{MODE_HQ_ONLY}' or unset")
    return raw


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
