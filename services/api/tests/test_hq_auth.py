"""HQ principals and the feature flag.

  * flag off (default): the router is not mounted, its module is not imported, and a mounted copy refuses with 404;
  * owner = the existing BFF signature + signed owner account; TD-A / TD-B = their own HMAC keys asserting an agentId;
  * TD-A can never assert miyar/haseen, TD-B can assert only them, nobody can assert `owner`; main never reaches oversight.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.hq import router as hq_router_module
from app.hq.auth import assertion_allowed, require_hq_principal
from app.service_auth import sign
from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, SVC_SECRET, TDA_SECRET, TDB_SECRET, code, ok, seed

API_DIR = Path(__file__).resolve().parents[1]


def _routes_with_flag(flag: str | None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("HQ_CONTROL_PLANE_ENABLED", "HQ_PUBLIC_INGRESS", "RAILWAY_PUBLIC_DOMAIN")}
    env["APP_ENV"] = "test"
    if flag is not None:
        env["HQ_CONTROL_PLANE_ENABLED"] = flag
        # W3 review finding 1: with HQ on, the API refuses to start unless HQ_PUBLIC_INGRESS is chosen explicitly. The opt-out keeps
        # the middleware stack as it was, so this test still compares routes only.
        env["HQ_PUBLIC_INGRESS"] = "unguarded"
    script = """
import json, sys
from fastapi.routing import APIRoute
from app.main import app

def flat(routes, prefix=""):  # include_router keeps routers behind a wrapper object (as in test_internal_auth_boundary)
    for r in routes:
        if isinstance(r, APIRoute):
            yield prefix + r.path
        elif hasattr(r, "original_router") and hasattr(r, "include_context"):
            yield from flat(r.original_router.routes, prefix + r.include_context.prefix)
        elif hasattr(r, "path"):
            yield r.path

paths = list(flat(app.routes))
print(json.dumps({"hq": sorted(p for p in paths if p.startswith("/internal/v1/hq")), "imported": "app.hq.router" in sys.modules,
                  "total": len(paths)}))
"""
    out = subprocess.run([sys.executable, "-c", script], cwd=API_DIR, env=env, capture_output=True, text=True, timeout=60, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_flag_off_by_default_means_no_route_and_no_import():
    for flag in (None, "", "0", "false", "off", "no", "enabled?"):
        state = _routes_with_flag(flag)
        assert state["hq"] == [] and state["imported"] is False, flag


def test_flag_on_mounts_the_router_and_changes_nothing_else():
    off, on = _routes_with_flag(None), _routes_with_flag("1")
    assert len(on["hq"]) == len(hq_router_module.router.routes) and on["imported"] is True
    assert on["total"] - off["total"] == len(on["hq"])


def test_a_mounted_router_refuses_when_the_flag_is_off_at_request_time(hq, monkeypatch):
    monkeypatch.delenv("HQ_CONTROL_PLANE_ENABLED")
    r = hq.owner(f"{P}/agents", method="GET")
    assert r.status_code == 404


def test_every_hq_route_requires_a_verified_principal_and_oversight_routes_exclude_td_a():
    for route in hq_router_module.router.routes:
        assert route.path.startswith("/internal/v1/hq/")
        calls = {d.call for d in route.dependant.dependencies}
        nested = {dd.call for d in route.dependant.dependencies for dd in d.dependencies}
        assert require_hq_principal in calls | nested, route.path
        if route.path.startswith(("/internal/v1/hq/oversight", "/internal/v1/hq/audit")):
            assert hq_router_module._no_td_a in calls, route.path  # noqa: SLF001


def test_static_binding_rules():
    assert assertion_allowed("TD-A", "main") and assertion_allowed("TD-A", "mizan")
    assert not assertion_allowed("TD-A", "miyar") and not assertion_allowed("TD-A", "haseen")
    assert assertion_allowed("TD-B", "miyar") and assertion_allowed("TD-B", "haseen")
    assert not assertion_allowed("TD-B", "main") and not assertion_allowed("TD-B", "mizan")
    assert not assertion_allowed("TD-A", "owner") and not assertion_allowed("TD-B", "owner")


# ── owner principal ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_owner_needs_the_bff_signature_and_an_owner_account(hq):
    assert ok(hq.owner(f"{P}/agents", method="GET"))["agents"]
    assert hq.owner(f"{P}/agents", method="GET", account=None).status_code == 401
    assert hq.c.get(f"{P}/agents").status_code == 401
    ts, nonce = int(time.time()), "n" * 30
    bad = sign(b"x" * 40, "GET", f"{P}/agents", ts, nonce, b"", "33333333-3333-4333-8333-333333333333")
    r = hq.c.get(f"{P}/agents", headers={"x-svc-ts": str(ts), "x-svc-nonce": nonce, "x-svc-sig": bad,
                                         "x-svc-acct": "33333333-3333-4333-8333-333333333333"})
    assert r.status_code == 401


# ── gateway principals ────────────────────────────────────────────────────────────────────────────────────────────────
def test_gateways_sign_for_their_own_domain_only(hq):
    seed(hq)
    assert ok(hq.agent("main", f"{P}/agents", method="GET"))
    assert ok(hq.agent("miyar", f"{P}/agents", method="GET"))
    for agent, gw in (("miyar", "TD-A"), ("haseen", "TD-A"), ("main", "TD-B"), ("mizan", "TD-B"), ("owner", "TD-A"), ("owner", "TD-B")):
        r = hq.agent(agent, f"{P}/agents", method="GET", gw=gw)
        assert r.status_code == 403 and code(r) == "agent_not_in_gateway_domain", (agent, gw)


def test_a_gateway_key_cannot_sign_for_the_other_gateway(hq):
    # claim TD-B (to assert miyar) but hold only the TD-A key
    r = hq.agent("miyar", f"{P}/agents", method="GET", gw="TD-B", secret=TDA_SECRET)
    assert r.status_code == 401
    r = hq.agent("main", f"{P}/agents", method="GET", gw="TD-A", secret=TDB_SECRET)
    assert r.status_code == 401
    r = hq.agent("main", f"{P}/agents", method="GET", gw="TD-A", secret=SVC_SECRET)  # the BFF key is not a gateway key
    assert r.status_code == 401


def test_registry_binding_refuses_agents_outside_any_domain(hq):
    r = hq.agent("masar", f"{P}/agents", method="GET", gw="TD-A")  # phase-2 target role: no trust domain yet
    assert r.status_code == 403 and code(r) == "agent_not_in_gateway_domain"


def test_gateway_replay_staleness_tamper_and_mixed_headers(hq):
    nonce = "replay-nonce-0123456789abcdef"
    assert hq.agent("main", f"{P}/agents", method="GET", nonce=nonce).status_code == 200
    assert hq.agent("main", f"{P}/agents", method="GET", nonce=nonce).status_code == 401           # replay
    assert hq.agent("main", f"{P}/agents", method="GET", ts=int(time.time()) - 120).status_code == 401  # stale
    # the asserted agent is inside the signature: changing it after signing fails
    from app.hq.auth import gw_sign
    ts, n = int(time.time()), "tamper-nonce-0123456789abcd"
    sig = gw_sign(TDA_SECRET.encode(), "TD-A", "GET", f"{P}/agents", ts, n, b"", "mizan")
    h = {"x-hq-gw": "TD-A", "x-hq-agent": "main", "x-hq-ts": str(ts), "x-hq-nonce": n, "x-hq-sig": sig}
    assert hq.c.get(f"{P}/agents", headers=h).status_code == 401
    # body tamper
    ts, n = int(time.time()), "tamper-body-0123456789abcde"
    body = json.dumps({"agent_id": "main"}).encode()
    sig = gw_sign(TDA_SECRET.encode(), "TD-A", "POST", f"{P}/budget/check", ts, n, body, "main")
    h = {"x-hq-gw": "TD-A", "x-hq-agent": "main", "x-hq-ts": str(ts), "x-hq-nonce": n, "x-hq-sig": sig, "content-type": "application/json"}
    assert hq.c.post(f"{P}/budget/check", content=json.dumps({"agent_id": "mizan"}).encode(), headers=h).status_code == 401
    # gateway + service headers together: refused, never guessed
    ts, n = int(time.time()), "mixed-nonce-0123456789abcdef"
    sig = gw_sign(TDA_SECRET.encode(), "TD-A", "GET", f"{P}/agents", ts, n, b"", "main")
    h = {"x-hq-gw": "TD-A", "x-hq-agent": "main", "x-hq-ts": str(ts), "x-hq-nonce": n, "x-hq-sig": sig, "x-svc-acct": "x"}
    assert hq.c.get(f"{P}/agents", headers=h).status_code == 401


@pytest.mark.parametrize("tda, tdb", [
    ("short", TDB_SECRET),          # too short
    (TDB_SECRET, TDB_SECRET),       # the two gateways share a key
    (SVC_SECRET, TDB_SECRET),       # a gateway key equals the BFF key
])
def test_misconfigured_gateway_keys_fail_closed(hq, monkeypatch, tda, tdb):
    monkeypatch.setenv("HQ_GATEWAY_TDA_SECRET", tda)
    monkeypatch.setenv("HQ_GATEWAY_TDB_SECRET", tdb)
    r = hq.agent("main", f"{P}/agents", method="GET", secret=tda if len(tda) >= 32 else TDA_SECRET)
    assert r.status_code == 503 and code(r) == "hq_gateway_unconfigured"


def test_gateway_key_rotation_accepts_the_previous_key(hq, monkeypatch):
    new = "hq-test-td-a-rotated-0123456789abcdef-0123456"
    monkeypatch.setenv("HQ_GATEWAY_TDA_SECRET", new)
    monkeypatch.setenv("HQ_GATEWAY_TDA_SECRET_PREVIOUS", TDA_SECRET)
    assert hq.agent("main", f"{P}/agents", method="GET").status_code == 200
    assert hq.agent("main", f"{P}/agents", method="GET", secret=new).status_code == 200
