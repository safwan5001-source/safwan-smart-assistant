"""Who is calling the HQ control plane. Exactly five principals, each with its own key:

  owner  the app BFF, with the EXISTING service signature (SERVICE_AUTH_SECRET, app/service_auth.py) and a signed acting account
         (`x-svc-acct`, i.e. a verified owner session). Nothing changes in that mechanism; it is reused as is.
  TD-A   the core gateway (main, mizan, mimar, rawaj, ibdaa), HMAC key HQ_GATEWAY_TDA_SECRET.
  TD-B   the assurance gateway (miyar, haseen only), HMAC key HQ_GATEWAY_TDB_SECRET.
  BROKER the executor of external effects (R1.2, R4 M8), HMAC key HQ_BROKER_SECRET, asserting the TD-A agent it executes for.
         Limited to the routes in app/hq/router.py BROKER_ROUTES (403 broker_route_forbidden elsewhere, decided here, before body
         validation). It needs neither gateway key.

DISPATCHER (Phase 4, M9) the control plane's wake-up dispatcher, HMAC key HQ_DISPATCHER_SECRET, x-hq-agent fixed to `dispatcher`.
         Limited to DISPATCHER_ROUTES (403 dispatcher_route_forbidden elsewhere); in SQL it is its own narrow principal (0011).

A gateway asserts the agentId that its own runtime resolved (never the model's text). The assertion is inside the signature, so a
key for one gateway can neither sign for the other gateway nor change the asserted agent. The binding rules are enforced here AND
again in SQL (registry trust_domain, CHECK constraints, SECURITY DEFINER functions reading the verified principal):

  * TD-A can never assert miyar/haseen; TD-B can assert ONLY miyar/haseen.
  * nobody can assert `owner`; the owner is never an agent.

Wire format (gateway): headers x-hq-gw (TD-A|TD-B), x-hq-agent, x-hq-ts, x-hq-nonce, x-hq-sig; signature
  hex(HMAC-SHA256(key, "basht-hq-gw-v1\\n<gw>\\n<METHOD>\\n<path?query>\\n<ts>\\n<nonce>\\n<sha256(body)>\\n<agent>"))
Broker: the same five headers with x-hq-gw: BROKER and the context string "basht-hq-broker-v1" instead of "basht-hq-gw-v1"
(docs/hq/HQ-CONTROL-PLANE-COORDINATION.md §7).
Same freshness window (+-60 s) and the same single-use nonce store as the BFF signature (domain-separated nonce). All failures are
the same 401 (no oracle); policy refusals after a valid signature are 403.

P2 Track C (item 4): optional per-agent TD-A sub-keys. HQ_TDA_KEY_MODE selects which TD-A keys verify a gateway call:
  domain    (default, unset) only the single TD-A key HQ_GATEWAY_TDA_SECRET (R1..R1.3 behaviour, unchanged);
  optional  an agent with its own key HQ_GATEWAY_TDA_SECRET_<AGENT> (e.g. _MIZAN; rotation _<AGENT>_PREVIOUS) may sign with it OR
            with the domain key; agents without one use the domain key;
  required  every TD-A agent (main included) must sign with its OWN key; the domain key no longer verifies any TD-A call, and an
            agent without a configured key is 503 hq_gateway_unconfigured (fail closed).
An agent key signs the same canonical string under the context "basht-hq-gw-agent-v1" (domain-separated from the domain key's
"basht-hq-gw-v1"), and verifies ONLY for the agent it is named after, so a holder of mizan's key cannot assert main. Every key must
be >= 32 bytes and distinct from every other principal's and agent's key (503 otherwise). The verified Principal records
key_scope = "agent" | "domain". Purpose: once main's exec is isolated from the plugin's secrets (DEC-05 / Track S), the identity a
TD-A gateway asserts is bound to a key only that agent's plugin context holds. Until then the residual of §7.6 is unchanged.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import enabled
from ..browser_token import collides_with_service_secret
from ..config import Settings, get_settings
from ..service_auth import (BODY_READ_DEADLINE_SECONDS, MAX_BODY_BYTES, MIN_SECRET_BYTES, NONCE_TTL_SECONDS, SKEW_SECONDS,
                            NonceStore, _read_body_limited, body_sha256, get_nonce_store, looks_unrendered,  # noqa: F401 (re-exported)
                            require_service_call, service_keys, signature_matches)

log = logging.getLogger("safwan.hq.auth")

# app/hq/ingress.py reads this scope key (kept here as a literal so this module does not import the ingress module)
AUTHENTICATED_SCOPE_KEY = "safwan.hq_authenticated"

GW_CONTEXT = "basht-hq-gw-v1"
GW_AGENT_CONTEXT = "basht-hq-gw-agent-v1"
TDA_KEY_MODE = "HQ_TDA_KEY_MODE"
TDA_KEY_MODES = ("domain", "optional", "required")
TDA_AGENT_KEY_PREFIX = "HQ_GATEWAY_TDA_SECRET_"
BROKER_CONTEXT = "basht-hq-broker-v1"
BROKER = "BROKER"
BROKER_SECRET = "HQ_BROKER_SECRET"
# Phase 4 (M9): the control plane's wake-up dispatcher has its OWN service identity instead of borrowing the owner's BFF
# signature. Key HQ_DISPATCHER_SECRET (>= 32 bytes, distinct from every other key), context "basht-hq-dispatcher-v1", header
# x-hq-gw: DISPATCHER with x-hq-agent: dispatcher, nonce domain "hq-dispatcher:". It may call ONLY the routes below; in the
# database it is hq.principal = 'dispatcher' (migrations_hq/0011): it reads pending dispatches and the tasks / agents they name,
# runs the wake-up gates, binds a hook:hq: session ONLY for a task that has a pending dispatch to that agent, marks dispatches and
# writes audit rows. It never reads tenant data, never creates / transitions / approves anything and never changes quota state.
DISPATCHER = "DISPATCHER"
DISPATCHER_AGENT = "dispatcher"
DISPATCHER_SECRET = "HQ_DISPATCHER_SECRET"
DISPATCHER_CONTEXT = "basht-hq-dispatcher-v1"
DISPATCHER_ROUTES = frozenset({"hq_task_dispatch"})
# The broker's route allowlist, by endpoint function name in app/hq/router.py (docs/hq/HQ-CONTROL-PLANE-COORDINATION.md §7.3).
# Every other HQ route refuses the broker with 403 broker_route_forbidden (tested route by route).
BROKER_ROUTES = frozenset({
    "hq_session_binding", "hq_preflight",
    "hq_effect_reserve", "hq_effect_in_flight", "hq_effect_confirm", "hq_effect_unknown", "hq_effect_fail", "hq_effect_retry",
    "hq_effect_get", "hq_approval_consume", "hq_usage", "hq_broker_event",
    # P2 Track C: business fingerprints (cross-task duplicates; the legacy proposal path) and egress grant checks
    "hq_business_check", "hq_business_legacy_reserve", "hq_business_legacy_resolve", "hq_egress_check",
    # Phase 3 (P2-R M7): the persistent search meter
    "hq_search_consume",
    # Phase 4 (track V2): the visual quality gate reads the APPROVED brand assets of the acted-for agent's tenant
    "hq_visual_asset_gate",
})
H_GW, H_AGENT, H_TS, H_NONCE, H_SIG = "x-hq-gw", "x-hq-agent", "x-hq-ts", "x-hq-nonce", "x-hq-sig"
GW_HEADERS = (H_GW, H_AGENT, H_TS, H_NONCE, H_SIG)
SVC_HEADERS = ("x-svc-ts", "x-svc-nonce", "x-svc-sig", "x-svc-acct")
GATEWAY_SECRETS = {"TD-A": "HQ_GATEWAY_TDA_SECRET", "TD-B": "HQ_GATEWAY_TDB_SECRET"}
OVERSIGHT_AGENTS = frozenset({"miyar", "haseen"})
_AGENT_RE = re.compile(r"[a-z][a-z0-9_-]{1,31}")
_NONCE_RE = re.compile(r"[A-Za-z0-9_-]{22,64}")
_SIG_RE = re.compile(r"[0-9a-f]{64}")
_TS_RE = re.compile(r"[0-9]{1,12}")


@dataclass(frozen=True)
class Principal:
    kind: str                      # "owner" | "agent" | "broker" | "dispatcher"
    gateway: str | None = None     # "TD-A" | "TD-B" for agents; "TD-A" (the acted-for agent's domain) for the broker
    agent_id: str | None = None    # agents: the asserted agent; broker: the TD-A agent it executes for
    account_id: UUID | None = None
    key_scope: str | None = None   # TD-A / TD-B gateway agents: "domain" (the gateway key) or "agent" (its own TD-A sub-key)

    @property
    def is_owner(self) -> bool:
        return self.kind == "owner"

    @property
    def is_broker(self) -> bool:
        return self.kind == "broker"

    @property
    def is_dispatcher(self) -> bool:
        return self.kind == "dispatcher"

    @property
    def is_gateway_agent(self) -> bool:
        return self.kind == "agent"

    @property
    def is_overseer(self) -> bool:
        return self.kind == "agent" and self.gateway == "TD-B" and self.agent_id in OVERSIGHT_AGENTS

    @property
    def ref(self) -> str:
        """Actor reference stored in rows (created_by, decided_by, ...)."""
        if self.is_broker:
            return "broker"
        if self.is_dispatcher:
            return "dispatcher"
        return f"owner:{self.account_id}" if self.is_owner else f"agent:{self.agent_id}"

    @property
    def short_ref(self) -> str:
        if self.is_broker:
            return "broker"
        if self.is_dispatcher:
            return "dispatcher"
        return "owner" if self.is_owner else f"agent:{self.agent_id}"

    @property
    def audit_gateway(self) -> str | None:
        return BROKER if self.is_broker else DISPATCHER if self.is_dispatcher else self.gateway


def gw_canonical(gw: str, method: str, target: str, ts: int, nonce: str, body_hash: str, agent: str) -> bytes:
    return "\n".join([GW_CONTEXT, gw, method.upper(), target, str(ts), nonce, body_hash, agent]).encode("utf-8")


def gw_sign(secret: bytes, gw: str, method: str, target: str, ts: int, nonce: str, body: bytes, agent: str) -> str:
    return hmac.new(secret, gw_canonical(gw, method, target, ts, nonce, body_sha256(body), agent), hashlib.sha256).hexdigest()


def gw_agent_canonical(method: str, target: str, ts: int, nonce: str, body_hash: str, agent: str) -> bytes:
    return "\n".join([GW_AGENT_CONTEXT, "TD-A", method.upper(), target, str(ts), nonce, body_hash, agent]).encode("utf-8")


def gw_agent_sign(secret: bytes, method: str, target: str, ts: int, nonce: str, body: bytes, agent: str) -> str:
    """A TD-A agent's own sub-key signature (HQ_GATEWAY_TDA_SECRET_<AGENT>); headers are the gateway's (x-hq-gw: TD-A)."""
    return hmac.new(secret, gw_agent_canonical(method, target, ts, nonce, body_sha256(body), agent), hashlib.sha256).hexdigest()


def broker_canonical(method: str, target: str, ts: int, nonce: str, body_hash: str, agent: str) -> bytes:
    return "\n".join([BROKER_CONTEXT, BROKER, method.upper(), target, str(ts), nonce, body_hash, agent]).encode("utf-8")


def broker_sign(secret: bytes, method: str, target: str, ts: int, nonce: str, body: bytes, agent: str) -> str:
    return hmac.new(secret, broker_canonical(method, target, ts, nonce, body_sha256(body), agent), hashlib.sha256).hexdigest()


def dispatcher_canonical(method: str, target: str, ts: int, nonce: str, body_hash: str, agent: str) -> bytes:
    return "\n".join([DISPATCHER_CONTEXT, DISPATCHER, method.upper(), target, str(ts), nonce, body_hash, agent]).encode("utf-8")


def dispatcher_sign(secret: bytes, method: str, target: str, ts: int, nonce: str, body: bytes, agent: str = DISPATCHER_AGENT) -> str:
    return hmac.new(secret, dispatcher_canonical(method, target, ts, nonce, body_sha256(body), agent), hashlib.sha256).hexdigest()


def assertion_allowed(gateway: str, agent_id: str) -> bool:
    """Static half of the binding rule (the registry half is checked in SQL by app/hq/db.py)."""
    if agent_id in ("owner", DISPATCHER_AGENT, "broker"):     # service identities are never agents
        return False
    if agent_id in OVERSIGHT_AGENTS:
        return gateway == "TD-B"
    return gateway == "TD-A"


def _deny(reason: str) -> HTTPException:
    log.warning("hq auth denied: %s", reason)  # never log headers, signatures or secrets
    return HTTPException(status_code=401, detail={"code": "service_auth_failed"})


def _unavailable(reason: str) -> HTTPException:
    log.error("hq auth unavailable: %s", reason)
    return HTTPException(status_code=503, detail={"code": "hq_gateway_unconfigured"})


_ALL_KEY_NAMES = (*GATEWAY_SECRETS.values(), BROKER_SECRET, DISPATCHER_SECRET)


def agent_key_name(agent_id: str) -> str:
    return TDA_AGENT_KEY_PREFIX + agent_id.upper().replace("-", "_")


def _agent_key_names() -> list[str]:
    """Every configured per-agent TD-A key name (current ones; `<name>_PREVIOUS` is read with each)."""
    domain_prev = GATEWAY_SECRETS["TD-A"] + "_PREVIOUS"
    return sorted(n for n in os.environ if n.startswith(TDA_AGENT_KEY_PREFIX) and n != domain_prev and not n.endswith("_PREVIOUS"))


def _principal_keys(name: str) -> list[bytes] | None:
    """Current + optional previous key (rotation) of `name`; None if missing/short, ValueError if equal to another principal's
    or another agent's key (per-agent TD-A sub-keys included)."""
    keys = [v.encode() for v in (os.environ.get(name), os.environ.get(name + "_PREVIOUS")) if v]
    if not keys or any(len(k) < MIN_SECRET_BYTES for k in keys):
        return None
    if any(looks_unrendered(k) for k in keys):
        log.error("hq auth: %s looks like an unrendered variable template, refused", name)   # the NAME only, never the value
        return None
    if len(set(keys)) != len(keys):
        raise ValueError(name)
    names = [n for n in (*_ALL_KEY_NAMES, *_agent_key_names()) if n != name]
    others = {v.encode() for n in names for v in (os.environ.get(n), os.environ.get(n + "_PREVIOUS")) if v}
    others |= {v.encode() for v in (os.environ.get("SERVICE_AUTH_SECRET"), os.environ.get("SERVICE_AUTH_SECRET_PREVIOUS"),
                                    os.environ.get("BROWSER_SERVICE_TOKEN")) if v}
    if any(k in others for k in keys):
        raise ValueError(name)
    return keys


def tda_key_mode() -> str:
    raw = os.environ.get(TDA_KEY_MODE, "").strip().lower() or "domain"
    if raw not in TDA_KEY_MODES:
        raise _unavailable(f"{TDA_KEY_MODE} is not one of {TDA_KEY_MODES}")
    return raw


def agent_keys(agent_id: str) -> list[bytes]:
    """The TD-A agent's own key(s); [] if none is configured; 503 if short or shared with any other key."""
    name = agent_key_name(agent_id)
    if not os.environ.get(name) and not os.environ.get(name + "_PREVIOUS"):
        return []
    try:
        keys = _principal_keys(name)
    except ValueError:
        raise _unavailable(f"{name} equals another key") from None
    if keys is None:
        raise _unavailable(f"{name} too short")
    return keys


def gateway_keys(gateway: str) -> list[bytes]:
    """Current + optional previous key (rotation). A key that is short, shared with the other gateway or the broker, or equal to
    the BFF or browser secret is refused: the principals must never be interchangeable."""
    name = GATEWAY_SECRETS[gateway]
    try:
        keys = _principal_keys(name)
    except ValueError:
        raise _unavailable(f"{name} equals another principal's secret") from None
    if keys is None:
        raise _unavailable(f"{name} missing or too short")
    return keys


def dispatcher_keys() -> list[bytes]:
    try:
        keys = _principal_keys(DISPATCHER_SECRET)
    except ValueError:
        keys = None
    if keys is None:
        log.error("hq auth unavailable: dispatcher key missing, short or shared")
        raise HTTPException(status_code=503, detail={"code": "hq_dispatcher_unconfigured"})
    return keys


def broker_keys() -> list[bytes]:
    try:
        keys = _principal_keys(BROKER_SECRET)
    except ValueError:
        keys = None
    if keys is None:
        log.error("hq auth unavailable: broker key missing, short or shared")
        raise HTTPException(status_code=503, detail={"code": "hq_broker_unconfigured"})
    return keys


def _endpoint_name(request: Request) -> str:
    ep = request.scope.get("endpoint")
    return getattr(ep, "__name__", "") if ep is not None else ""


def _gateway_headers(h) -> tuple[str, str, int, str, str]:
    """(gw, agent, ts, nonce, sig) of a gateway / broker / dispatcher call, or the uniform 401."""
    if any(len(h.getlist(name)) > 1 for name in GW_HEADERS):
        raise _deny("duplicate header")
    gw, agent, ts_raw, nonce, sig = (h.get(n) for n in GW_HEADERS)
    if not gw or not agent or not ts_raw or not nonce or not sig:
        raise _deny("missing headers")
    if (gw not in GATEWAY_SECRETS and gw not in (BROKER, DISPATCHER)) or not _AGENT_RE.fullmatch(agent) or not _TS_RE.fullmatch(ts_raw) \
            or not _NONCE_RE.fullmatch(nonce) or not _SIG_RE.fullmatch(sig):
        raise _deny("malformed headers")
    if gw == DISPATCHER and agent != DISPATCHER_AGENT:
        raise _deny("malformed headers")
    return gw, agent, int(ts_raw), nonce, sig


def _gateway_verifiers(gw: str, agent: str) -> list[tuple[list[bytes], str, str | None]]:
    """(key list, canonical builder, key scope) triples that may verify this call; 401 / 503 exactly as the verifier answers."""
    mode = tda_key_mode() if gw == "TD-A" else "domain"
    if gw == BROKER:
        verifiers = [(broker_keys(), "broker", None)]
    elif gw == DISPATCHER:
        verifiers = [(dispatcher_keys(), "dispatcher", None)]
    elif mode == "required":
        if not assertion_allowed("TD-A", agent):
            raise _deny("no TD-A key can sign for this agent")
        own = agent_keys(agent)
        if not own:
            raise _unavailable(f"{TDA_KEY_MODE}=required but the agent has no key of its own")
        verifiers = [(own, "agent", "agent")]
    else:
        verifiers = [(gateway_keys(gw), "domain", "domain")]
        if mode == "optional":
            own = agent_keys(agent)
            if own:
                verifiers.append((own, "agent", "agent"))
    if collides_with_service_secret():
        raise _unavailable("SERVICE_AUTH_SECRET equals BROWSER_SERVICE_TOKEN")
    return verifiers


def _gateway_match(verifiers, gw: str, method: str, target: str, ts: int, nonce: str, body_hash: str, agent: str,
                   sig: str) -> tuple[bool, str | None]:
    """(matched, key scope). Every candidate key is compared (no short-circuit)."""
    messages = {"broker": lambda: broker_canonical(method, target, ts, nonce, body_hash, agent),
                "dispatcher": lambda: dispatcher_canonical(method, target, ts, nonce, body_hash, agent),
                "domain": lambda: gw_canonical(gw, method, target, ts, nonce, body_hash, agent),
                "agent": lambda: gw_agent_canonical(method, target, ts, nonce, body_hash, agent)}
    matched, key_scope = False, None
    for keys, kind, scope in verifiers:
        message = messages[kind]()
        for key in keys:
            if hmac.compare_digest(hmac.new(key, message, hashlib.sha256).hexdigest(), sig):
                matched, key_scope = True, scope
    return matched, key_scope


def _target(request: Request) -> str:
    return request.url.path + (("?" + request.url.query) if request.url.query else "")


def precheck_signature(request: Request, body: bytes, settings: Settings) -> None:
    """D1 (final verification): the HQ pre-auth gate (app/hq/ingress.py) calls this with the buffered body BEFORE the application
    sees it, so a forged signature never reaches FastAPI's body parsing. Same key selection and canonical strings as the verifiers
    below (no second copy of the crypto); raises the same 401 / 503 they raise. It deliberately does NOT claim the nonce and does
    NOT apply route policy (403s): require_hq_principal still runs the full check, and replay protection stays there."""
    h = request.headers
    has_gw, has_svc = any(n in h for n in GW_HEADERS), any(n in h for n in SVC_HEADERS)
    if has_gw and has_svc:
        raise _deny("mixed principal headers")
    bh = body_sha256(body)
    if has_gw:
        gw, agent, ts, nonce, sig = _gateway_headers(h)
        matched, _ = _gateway_match(_gateway_verifiers(gw, agent), gw, request.method, _target(request), ts, nonce, bh, agent, sig)
    else:
        keys = service_keys(settings)
        ts_raw, nonce, sig, acct = (h.get(n) for n in SVC_HEADERS)
        if not ts_raw or not nonce or not sig or not acct or not _TS_RE.fullmatch(ts_raw):
            raise _deny("missing headers")
        matched = signature_matches(keys, request.method, _target(request), int(ts_raw), nonce, bh, acct.lower(), sig)
    if not matched:
        raise _deny("bad signature (pre-auth)")


async def _verify_gateway(request: Request, store: NonceStore | None) -> Principal:
    gw, agent, ts, nonce, sig = _gateway_headers(request.headers)
    is_broker = gw == BROKER
    is_dispatcher = gw == DISPATCHER
    verifiers = _gateway_verifiers(gw, agent)
    if store is None:
        raise HTTPException(status_code=503, detail={"code": "service_auth_unavailable"})
    if abs(time.time() - ts) > SKEW_SECONDS:
        raise _deny("timestamp outside window")
    try:
        async with asyncio.timeout(BODY_READ_DEADLINE_SECONDS):
            body = await _read_body_limited(request, MAX_BODY_BYTES)
    except TimeoutError:
        raise HTTPException(status_code=408, detail={"code": "request_timeout"}) from None
    matched, key_scope = _gateway_match(verifiers, gw, request.method, _target(request), ts, nonce, body_sha256(body), agent, sig)
    if not matched:
        raise _deny("bad signature")
    if abs(time.time() - ts) > SKEW_SECONDS:
        raise _deny("timestamp outside window at claim time")
    try:
        domain = "hq-broker:" if is_broker else "hq-dispatcher:" if is_dispatcher else "hq-gw:"
        fresh = await run_in_threadpool(store.claim, domain + nonce,
                                        NONCE_TTL_SECONDS)  # domain-separated from BFF nonces and from each other
    except Exception as exc:  # noqa: BLE001 - any store failure fails closed
        log.error("hq nonce store error: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail={"code": "service_auth_unavailable"}) from None
    if not fresh:
        raise _deny("replayed nonce")
    if is_dispatcher:
        if _endpoint_name(request) not in DISPATCHER_ROUTES:
            log.warning("hq dispatcher called a route outside its allowlist")
            raise HTTPException(status_code=403, detail={"code": "dispatcher_route_forbidden"})
        return Principal(kind="dispatcher", agent_id=DISPATCHER_AGENT)
    if is_broker:
        if not assertion_allowed("TD-A", agent):   # the broker executes for TD-A agents only: never miyar/haseen/owner
            log.warning("hq broker asserted an agent outside TD-A")
            raise HTTPException(status_code=403, detail={"code": "agent_not_in_gateway_domain"})
        if _endpoint_name(request) not in BROKER_ROUTES:
            log.warning("hq broker called a route outside its allowlist")
            raise HTTPException(status_code=403, detail={"code": "broker_route_forbidden"})
        return Principal(kind="broker", gateway="TD-A", agent_id=agent)
    if not assertion_allowed(gw, agent):
        # authenticated, but the gateway asserted an agent outside its trust domain: a policy refusal, not an auth failure
        log.warning("hq gateway %s asserted an agent outside its domain", gw)
        raise HTTPException(status_code=403, detail={"code": "agent_not_in_gateway_domain"})
    return Principal(kind="agent", gateway=gw, agent_id=agent, key_scope=key_scope)


async def require_hq_principal(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: NonceStore | None = Depends(get_nonce_store),
) -> Principal:
    if not enabled():
        raise HTTPException(status_code=404, detail={"code": "not_found"})  # double gate: the router is not mounted either
    has_gw = any(n in request.headers for n in GW_HEADERS)  # gateways and the broker share the header names
    has_svc = any(n in request.headers for n in SVC_HEADERS)
    if has_gw and has_svc:
        raise _deny("mixed principal headers")
    if has_gw:
        principal = await _verify_gateway(request, store)
    else:
        call = await require_service_call(request, settings, store)
        if call.account_id is None:
            raise _deny("owner calls must carry the signed owner account")
        principal = Principal(kind="owner", account_id=call.account_id)
    # The signature is verified: from here on, 400/404/405/422 answers are passed through by the pre-auth gate (app/hq/ingress.py).
    request.scope[AUTHENTICATED_SCOPE_KEY] = True
    return principal
